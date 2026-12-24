"""Private LOCAL owner review via the normal request phases, without generic tool execution."""

from copy import deepcopy
import json
import logging
import time

from agent import relay_llm
from agent.model_metadata import strip_codex_context_variant_suffix
from agent.prompt_cache_lifecycle import session_totals_lock
from agent.turn_api_call import perform_api_call
from agent.turn_api_request import build_api_request
from agent.turn_request_assembly import assemble_api_request
from agent.turn_retry_state import TurnRetryState
from agent.turn_usage import add_session_usage
from agent.usage_pricing import normalize_usage
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)


_PRIVATE_DELEGATE_REVIEW_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'delegate_task',
        'description': 'List the one pending detached child request, or deny that exact request. Never grants execution.',
        'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['action'], 'properties': {
            'action': {'type': 'string', 'enum': ['list', 'review']},
            'request_id': {'type': 'string', 'description': 'For review, the exact request_id from list.'},
            'child_session_id': {'type': 'string', 'description': 'For review, the exact child_session_id from list.'},
            'choice': {'type': 'string', 'enum': ['deny'], 'description': 'Required for review; never grants execution.'},
        }},
    },
}


def _scope_private_review_request(agent, kwargs, note, dispatch, list_replay, *, codex):
    if codex:
        items = kwargs.get('input')
        if (type(items) is not list or kwargs.get('model') != strip_codex_context_variant_suffix(agent.model)
                or kwargs.get('store') is not False or kwargs.get('previous_response_id') is not None
                or any(key in (kwargs.get('extra_body') or {}) for key in (
                    'model', 'input', 'tools', 'tool_choice', 'parallel_tool_calls', 'store', 'stream', 'previous_response_id',
                ))):
            return False
        # Responses drops chat developer rows. Insert only our checked note after the normal
        # history codec, before the ephemeral list pair if this is the second request.
        at = len(items)
        if list_replay:
            if len(items) < 2 or [item.get('type') for item in items[-2:]] != ['function_call', 'function_call_output']:
                return False
            at -= 2
        kwargs['input'] = [*items[:at], {'type': 'message', 'role': 'developer', 'content': [
            {'type': 'input_text', 'text': note['content']},
        ]}, *items[at:]]
    elif not kwargs.get('messages') or kwargs['messages'][-1] != note:
        return False

    if dispatch is not None:
        if not any((tool.get('name') if codex else tool.get('function', {}).get('name')) == 'delegate_task'
                   for tool in kwargs.get('tools', [])):
            return False
        scoped_tools = [deepcopy(_PRIVATE_DELEGATE_REVIEW_SCHEMA)]
        if codex:
            kwargs['tools'] = agent._get_transport().convert_tools(scoped_tools)
            kwargs['tool_choice'] = {'type': 'function', 'name': 'delegate_task'}
            kwargs['parallel_tool_calls'] = False
        else:
            kwargs['tools'] = scoped_tools
            kwargs['tool_choice'] = {'type': 'function', 'function': {'name': 'delegate_task'}}
            if list_replay:
                kwargs['messages'] = [*kwargs['messages'], *list_replay]
    elif kwargs.get('tools'):
        kwargs['tool_choice'] = 'none'
    return True


def _record_private_usage(agent, response):
    if (usage := getattr(response, 'usage', None)) is None:
        return
    usage = normalize_usage(usage, provider=agent.provider, api_mode=agent.api_mode)
    # The private wire note has no durable position: do not create a history usage anchor for it.
    with session_totals_lock(agent):
        add_session_usage(agent, usage, prompt_tokens=usage.prompt_tokens,
                          completion_tokens=usage.output_tokens, total_tokens=usage.total_tokens)


def _dispatch_private_review(response, dispatch, list_replay):
    if response.finish_reason != 'tool_calls' or len(response.tool_calls) != 1:
        return None
    call = response.tool_calls[0]
    if (call.name != 'delegate_task' or type(call.id) is not str or not 1 <= len(call.id) <= 256
            or type(call.arguments) is not str or len(call.arguments) > 2048):
        return None
    args = json.loads(call.arguments)
    if type(args) is not dict or (list_replay and args.get('action') != 'review'):
        return None
    receipt = dispatch(args)
    return None if receipt is None else (call.id, args, receipt)


def _private_review_supported(agent, blocked, codex):
    return not (blocked or not (agent.api_mode == 'chat_completions' or codex)
                or agent.provider == 'moa' or agent._interrupt_requested)


def run_private_approval_iteration(agent, state, marker, validate, dispatch, blocked: bool,
                                   *, run_phase, list_replay=None) -> dict:
    """Use the normal request phases, with at most one transient list result and one exact decision."""
    result = {'final_response': '', 'messages': state.messages, 'api_calls': 0, 'completed': False, 'failed': True,
              'turn_exit_reason': 'private_approval_input_refused'}
    codex = agent.api_mode == 'codex_responses' and agent.provider == 'openai-codex' and agent._is_codex_backend()
    if not _private_review_supported(agent, blocked, codex):
        return result
    if agent._has_pending_redirect() or not agent.iteration_budget.consume():
        return result
    request_id = None
    try:
        state.request_logger = getattr(agent, 'logger', None) or logger
        run_phase(assemble_api_request, agent, state)
        limit = getattr(agent, 'context_length', 0)
        if limit and state.request_pressure_tokens >= limit:
            return result
        state.api_call_count = agent._api_call_count = 2 if list_replay else 1
        request_id = state.api_request_id = agent._current_api_request_id = f'{state.turn_id}:api:{state.api_call_count}'
        state.api_start_time, state._retry, state.max_retries = time.time(), TurnRetryState(), 1
        note = marker.wire_note()
        if not state.api_messages or state.api_messages[-1] != note:
            return result
        if codex and list_replay:
            state.api_messages = [*state.api_messages, *list_replay]
        run_phase(build_api_request, agent, state)
        if not _scope_private_review_request(agent, state.api_kwargs, note, dispatch, list_replay, codex=codex):
            return result
        validate()
        if agent._interrupt_requested or agent._has_pending_redirect():
            return result
        result['api_calls'] = state.api_call_count
        if run_phase(perform_api_call, agent, state).action == 'break':
            return result
        response = agent._get_transport().normalize_response(state.response)
        _record_private_usage(agent, state.response)
        validate()
        if dispatch is not None:
            if (decision := _dispatch_private_review(response, dispatch, list_replay)) is None:
                return result
            call_id, args, receipt = decision
            if args == {'action': 'list'}:
                replay = [
                    {'role': 'assistant', 'content': None, 'tool_calls': [{'id': call_id, 'type': 'function',
                        'function': {'name': 'delegate_task', 'arguments': '{"action":"list"}'}}]},
                    {'role': 'tool', 'tool_call_id': call_id, 'content': json.dumps(receipt)},
                ]
                relay_llm.complete_logical_call(request_id, outcome='success')
                request_id = None
                followup = run_private_approval_iteration(agent, state, marker, validate, dispatch, blocked,
                                                          run_phase=run_phase, list_replay=replay)
                followup['api_calls'] = max(result['api_calls'], followup['api_calls'])
                return followup
            if receipt.get('outcome') == 'model_denied':
                result.update(completed=True, failed=False, turn_exit_reason='private_approval_input_completed')
            return result
        if response.tool_calls or response.finish_reason != 'stop' or not isinstance(response.content, str):
            return result
        result.update(completed=True, failed=False, final_response=response.content,
                      turn_exit_reason='private_approval_input_completed')
        return result
    except AuthorityRefusal:
        return result  # The lease or its claim can disappear between phases.
    except Exception as exc:
        # Keep the stack, not provider error text that can include private request data.
        logger.exception('Detached approval review stopped (%s)', type(exc).__name__,
                         exc_info=(RuntimeError, RuntimeError('private review failed'), exc.__traceback__))
        return result
    finally:
        if request_id and result['api_calls']:
            relay_llm.complete_logical_call(request_id, outcome='success' if result['completed'] else 'failed')
