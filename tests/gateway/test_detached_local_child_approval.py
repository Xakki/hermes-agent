"""Synthetic canonical viewer control vs late native background approval; never executes a command."""
import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
from openai import OpenAI
import pytest

from agent.delegation_context import delegated_child_context
from agent.subagents import background
from agent import tool_executor
from approval import gate, notify_lease
from approval.floors import DenyState, native_deny_evidence
from hermes_cli.config_policy import read_native_deny_rules
from approval.gateway_wait import _identity_digest
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority, admission_row
from gateway.session_contract import SessionRef
from gateway.session_controls import AuthorityConnection
from gateway.session_ingress import owner_viewer_input, owner_viewer_turn
from gateway.session_local import LocalSessionAdapter
from gateway.turn_context import TurnContext
from hermes_cli import managed_scope, plugins
from hermes_cli.pre_tool_provenance import PreToolState
from run_agent import AIAgent
from terminal_backends.local import LocalEnvironment
from tests.fixtures.storage_seed import seed_messages, settle_claim
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.waiting import async_wait_until
from tools import terminal_tool as terminal
from agent.turn_identity_projection import _DetachedApprovalInput
from persistence.conversation.messages import TranscriptRead
from persistence.core.errors import AuthorityRefusal
from gateway import session_automation
from gateway.session_ingress import execute_admission
from gateway.session_runtime_workers import mutation_tasks
from gateway.run_turn_runner_approval_transport import _schedule_detached_review


# Input to the approval classifier only; never passed to terminal or any executor.
COMMAND = 'rm -rf synthetic-marker-never-created'
SHELL_FIXTURE = "bash -c 'printf synthetic-marker'"
SUDO_FIXTURE = "bash -c 'sudo -n true'"  # Classifier input only.
HARDLINE_FIXTURE = 'rm -rf /'  # Classifier input only.
OWNER_MESSAGE = 'Synthetic owner is reviewing the exact pending request.'
IDLE_OWNER_WAKE = 'yolo_idle_owner_wake'
CODEX_OWNER_WAKE = 'yolo_idle_owner_codex_wake'
CODEX_REFUSALS = {
    'yolo_idle_owner_codex_wake_once': ('delegate_task', {'choice': 'once'}),
    'yolo_idle_owner_codex_wake_foreign_child': ('delegate_task', {'child_session_id': 'foreign-child'}),
    'yolo_idle_owner_codex_wake_terminal': ('terminal', {}),
}
CODEX_CASES = (CODEX_OWNER_WAKE, *CODEX_REFUSALS)
CODEX_MODEL = 'gpt-5.3-codex'
CODEX_URL = 'https://chatgpt.com/backend-api/codex'
HUMAN_BEFORE_CLAIM = 'yolo_idle_owner_human_before_claim'
REVOKED_DURING_VERDICT = 'yolo_idle_owner_revoked_during_verdict'
AUTO_WAKE_CASES = (IDLE_OWNER_WAKE, *CODEX_CASES, HUMAN_BEFORE_CLAIM, REVOKED_DURING_VERDICT)
IDLE_OWNER_ADMISSION = 'yolo_idle_owner_private_admission'
REVOKED_OWNER_ADMISSION = 'yolo_idle_owner_private_admission_revoked'
IDLE_OWNER_NON_USER = 'yolo_idle_owner_non_user_boundary'
IDLE_OWNER_NON_USER_ERROR = 'yolo_idle_owner_non_user_boundary_error'
PROVENANCE_CASES = {'yolo_provenance_clear', 'yolo_provenance_escrow', 'yolo_provenance_veto',
                    'yolo_provenance_error', 'yolo_provenance_read_error', 'yolo_provenance_rewrite'}
@pytest.mark.parametrize(('rules', 'state'), [(['*synthetic-marker*'], DenyState.MATCH),
                                             ([None], DenyState.READ_ERROR), ([], DenyState.CLEAR)])
def test_native_deny_policy_reads_the_effective_managed_layer(monkeypatch, rules, state):
    def managed(*, strict=False):
        assert strict
        return {'approvals': {'deny': rules}}

    monkeypatch.setattr(managed_scope, 'load_managed_config', managed)
    evidence = native_deny_evidence(SHELL_FIXTURE, read_native_deny_rules())
    assert evidence.state is state
    assert evidence.pattern == (rules[0] if state is DenyState.MATCH else None)


def _review_agent(monkeypatch, sid, request_id, decision, requests, *, toolset='delegation', persistence=None,
                  wire_trace=None, allow_review=None, verdict_barrier=None):
    codex = decision in CODEX_CASES
    model = CODEX_MODEL if codex else 'fixture-parent'
    exact = {'action': 'review', 'request_id': request_id, 'child_session_id': 'synthetic-child', 'choice': 'deny'}
    actions = [{'action': 'list'}, exact] if decision in AUTO_WAKE_CASES else []

    def provider(request):
        if allow_review is not None:
            assert allow_review.wait(6), 'canonical detached request not observed'
        wire = json.loads(request.content)
        if codex:
            step = len(requests)
            requests.append(wire)
            assert request.url.host == 'chatgpt.com' and request.url.path == '/backend-api/codex/responses'
            assert wire['model'] == model and wire['stream'] is True and wire['store'] is False
            items = wire['input']
            note = json.dumps({'kind': 'detached-approval-review', 'request_id': request_id}, separators=(',', ':'))
            expected = [('user', OWNER_MESSAGE), ('assistant', 'Fixture parent is now idle.'), ('developer', note)]
            observed = [(item['role'], ''.join(part['text'] for part in item['content']))
                        for item in items if item.get('role')]
            assert observed[-3:] == expected and [text for role, text in observed if role == 'user'] == [OWNER_MESSAGE]
            assert step < 2 and wire['tool_choice'] == {'type': 'function', 'name': 'delegate_task'}
            [tool] = wire['tools']
            assert tool['name'] == 'delegate_task' and tool['parameters']['properties']['choice']['enum'] == ['deny']
            if step:
                call, output = items[-2:]
                assert call['type'] == 'function_call' and output['type'] == 'function_call_output'
                assert call['call_id'] == output['call_id'] == 'call_fixture_0'
                assert json.loads(call['arguments']) == {'action': 'list'}
                listed = json.loads(output['output'])
                assert (listed['request_id'], listed['child_session_id']) == (request_id, 'synthetic-child')
            name, override = CODEX_REFUSALS.get(decision, ('delegate_task', {})) if step else ('delegate_task', {})
            args = {**actions[step], **override} if name == 'delegate_task' else {}
            item = {'type': 'function_call', 'id': f'fc_fixture_{step}', 'call_id': f'call_fixture_{step}',
                    'status': 'completed', 'name': name, 'arguments': json.dumps(args)}
            response = {'object': 'response', 'id': f'resp_fixture_{step}', 'created_at': 1,
                        'status': 'completed', 'model': model, 'output': [item]}
            events = [{'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                      {'type': 'response.completed', 'response': response}]
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=''.join(
                f'data: {json.dumps(event)}\n\n' for event in events) + 'data: [DONE]\n\n')
        if wire_trace is not None:
            messages = wire['messages']
            roles = [m['role'] for m in messages]
            expected_roles = ['user', 'assistant', 'developer'] + (['assistant', 'tool'] if requests else [])
            checks = (
                ('endpoint', request.url.path == '/v1/chat/completions'),
                ('owner_history', [m['content'] for m in messages if m['role'] == 'user'] == [OWNER_MESSAGE]),
                ('role_order', [role for role in roles if role != 'system'] == expected_roles),
                ('tool_choice', wire.get('tool_choice') == {'type': 'function', 'function': {'name': 'delegate_task'}}),
                ('developer_request', any(m.get('content') == json.dumps({
                    'kind': 'detached-approval-review', 'request_id': request_id,
                }, separators=(',', ':')) for m in messages if m['role'] == 'developer')),
            )
            wire_trace.append({'roles': roles, 'first_failure': next((name for name, ok in checks if not ok), None)})
            assert wire_trace[-1]['first_failure'] is None, wire_trace[-1]
        assert request.url.path == '/v1/chat/completions'
        assert any(m.get('content') == OWNER_MESSAGE for m in wire['messages'])
        [tool] = [t['function'] for t in wire['tools'] if t['function']['name'] == 'delegate_task']
        params = tool['parameters']['properties']
        if decision in AUTO_WAKE_CASES:
            assert len(wire['tools']) == 1 and params['action']['enum'] == ['list', 'review']
            assert params['choice']['enum'] == ['deny']
        else:
            assert 'review' not in params['action']['enum']
        step = len(requests)
        requests.append(wire)
        if decision == IDLE_OWNER_NON_USER_ERROR:
            return httpx.Response(400, json={'error': {'message': 'Synthetic provider refusal'}})

        if step:
            assert step == 1 and decision in AUTO_WAKE_CASES
            data = json.loads([m for m in wire['messages'] if m['role'] == 'tool'][-1]['content'])
            assert data['request_id'] == request_id and data['child_session_id'] == 'synthetic-child'
        msg = {'role': 'assistant', 'content': 'Fixture turn complete.'}
        if step < len(actions):
            msg = {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': f'call_{step}', 'type': 'function', 'function': {'name': 'delegate_task',
                                                                      'arguments': json.dumps(actions[step])}}]}
        if step == 1 and verdict_barrier is not None:
            arrived, release, sent = verdict_barrier
            arrived.set()
            assert release.wait(6), 'provider verdict not released'
            assert actions[step] == exact and exact['choice'] == 'deny'
            sent.set()
        return httpx.Response(200, json={'object': 'chat.completion', 'id': f'fixture-{step}', 'created': 0,
            'model': model, 'choices': [{'index': 0, 'message': msg,
                                        'finish_reason': 'tool_calls' if step < len(actions) else 'stop'}]})

    def sdk_client(**kwargs):
        kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(provider))
        return OpenAI(**kwargs)

    monkeypatch.setattr('agent.process_bootstrap.OpenAI', sdk_client)
    monkeypatch.setattr('agent.compaction.context_compressor.get_model_context_length', lambda *_a, **_kw: 128000)
    monkeypatch.setattr('agent.model_metadata.fetch_endpoint_model_metadata', lambda *_a, **_kw: {})
    monkeypatch.setattr('agent.usage_pricing.fetch_endpoint_model_metadata', lambda *_a, **_kw: {})
    monkeypatch.setattr('httpx.HTTPTransport.handle_request', lambda *_a, **_kw: pytest.fail('non-fixture HTTP request'))
    parent = AIAgent(model=model, api_key='synthetic', base_url=CODEX_URL if codex else 'https://synthetic.invalid/v1',
                     provider='openai-codex' if codex else 'custom',
                     api_mode='codex_responses' if codex else 'chat_completions', session_id=sid, platform='local',
                     enabled_toolsets=[toolset], quiet_mode=True, max_iterations=8,
                     skip_memory=True, skip_context_files=True, persistence=persistence)
    assert parent.api_mode == ('codex_responses' if codex else 'chat_completions')
    if not codex:
        parent._disable_streaming = True
    return parent


def _install_provenance_fixture(monkeypatch, decision, result):
    manager = plugins.PluginManager()
    calls = []

    def policy(tool_name, args):
        if tool_name != 'terminal':
            return None
        calls.append(dict(args))
        if decision == 'yolo_provenance_error':
            raise RuntimeError('synthetic callback error')
        if decision == 'yolo_provenance_veto':
            return {'action': 'block', 'message': 'synthetic native veto'}
        if decision == 'yolo_provenance_escrow':
            return {'action': 'approve', 'message': 'synthetic explicit human escrow'}
        if decision == 'yolo_provenance_rewrite':
            return {'action': 'modify', 'args': {'timeout': 9}}
        return None

    manager._hooks['pre_tool_call'] = [policy]
    monkeypatch.setattr(plugins, '_delivery_manager', lambda: manager)
    original = tool_executor._pre_tool_block

    def record(*args):
        outcome = original(*args)
        if outcome[2] is not None:
            result['pre_tool'] = outcome[2]
        return outcome

    monkeypatch.setattr(tool_executor, '_pre_tool_block', record)
    if decision == 'yolo_provenance_read_error':
        load_managed = managed_scope.load_managed_config

        def faulty_managed(*, strict=False):
            if strict:
                raise OSError('synthetic managed-policy read error')
            return load_managed()

        monkeypatch.setattr(managed_scope, 'load_managed_config', faulty_managed)
    return calls


async def _build_local_gateway(path, db, decision):
    epoch = db.runtime.begin_epoch(instance_id='synthetic')
    config = GatewayConfig(sessions_dir=path / 'sessions')
    runner = GatewayRunner(config) if decision in AUTO_WAKE_CASES else object.__new__(GatewayRunner)
    runner._draining = False
    runner.config = config
    runner.session_store = SessionStore(path / 'sessions', runner.config)
    runner._consume_pending_native_image_paths = lambda _: []
    authority = SessionAuthority(runner, profile_id='synthetic', instance_id='synthetic', persistence=db, epoch=epoch)
    runner.session_authority = authority
    adapter = LocalSessionAdapter(authority)
    runner.adapters = {Platform.LOCAL: adapter}
    frames = []
    viewer = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: not frames.append(frame)),
                                 {'user_id': 'owner'})
    created = await viewer.dispatch({'id': 1, 'method': 'session.create', 'params':
        {'source': 'tui', 'request_id': 'synthetic-create', 'cwd': str(path), 'toolsets': []}})
    assert 'result' in created, created
    SID = created['result']['session_id']
    live = authority.sessions[SID]
    source, ROUTE = live.source, live.route
    foreign = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True),
                                  {'user_id': 'other'}, operator=True)
    seq = 1

    async def rpc(method, *, connection=viewer, **params):
        nonlocal seq
        seq += 1
        return await connection.dispatch({'id': seq, 'method': method, 'params': {'session_id': SID, **params}})

    async def prompts():
        result = await rpc('approval.pending')
        assert 'result' in result, result
        return result['result']['approvals']

    async def await_prompt_or_done(done):
        async def ready():
            queued = await prompts()
            return (queued,) if queued or done.is_set() else None
        return (await async_wait_until(ready, timeout=6, what='approval or finished waiter'))[0]
    return (runner, authority, adapter, frames, viewer, foreign, SID, live, source, ROUTE, rpc, prompts,
            await_prompt_or_done)


def _install_wake_fixture(monkeypatch, decision, db, runner, SID, live, *, admission_started,
                          admission_allowed, wake_admission_ids, wake_history, wake_generations,
                          wake_requests, wire_trace, allow_review, verdict_barrier):
    if decision in (*AUTO_WAKE_CASES, REVOKED_OWNER_ADMISSION):

        admit_review = session_automation.admit_detached_approval_review

        async def observe_admit(*args):
            admission_started.set()
            if decision == REVOKED_OWNER_ADMISSION:
                await asyncio.wait_for(admission_allowed.wait(), timeout=6)
            receipt = await admit_review(*args)
            wake_admission_ids.append(receipt.admission_id)
            return receipt

        monkeypatch.setattr(session_automation, 'admit_detached_approval_review', observe_admit)
    if decision in AUTO_WAKE_CASES:
        # The authority's fixture handle is not the SessionStore's ambient profile database.
        runner.session_store._db = db

        codex = decision in CODEX_CASES

        def build_parent(turn, turn_route, *_args):
            ticket = session_automation.detached_review_turn.get()
            ctx = turn._ctx
            assert ticket is not None and owner_viewer_turn.get() is None and ctx.message is None
            assert ctx.session_id == SID and ctx.source is live.source
            assert [(m['role'], m['content']) for m in ctx.history] == wake_history
            wake_generations.append(ticket.generation)
            parent = _review_agent(monkeypatch, SID, ticket.request_id, decision, wake_requests, persistence=db,
                                   wire_trace=wire_trace, allow_review=allow_review,
                                   verdict_barrier=verdict_barrier if decision == REVOKED_DURING_VERDICT else None)
            assert (parent.model, parent.provider, parent.api_mode, parent.base_url.rstrip('/')) == (
                turn_route['model'], turn_route['runtime']['provider'], turn_route['runtime']['api_mode'],
                turn_route['runtime']['base_url'].rstrip('/'),
            )
            return parent, False

        monkeypatch.setattr(TurnRunner, '_resolve_turn_agent', build_parent)
        monkeypatch.setattr(runner, '_resolve_session_agent_runtime', lambda **_: (CODEX_MODEL if codex else 'fixture-parent', {
            'provider': 'openai-codex' if codex else 'custom', 'api_mode': 'codex_responses' if codex else 'chat_completions',
            'base_url': CODEX_URL if codex else 'https://synthetic.invalid/v1',
            'api_key': 'synthetic',
        }))
    elif decision != REVOKED_OWNER_ADMISSION:
        monkeypatch.setattr('gateway.run_turn_runner_approval_transport._schedule_detached_review', lambda *_: None)


def _build_detached_child(monkeypatch, decision, path, command, ROUTE, ask, done, result, inert_executor_calls):
    use_terminal_plan = decision in (*AUTO_WAKE_CASES, IDLE_OWNER_ADMISSION, REVOKED_OWNER_ADMISSION,
                                      IDLE_OWNER_NON_USER, IDLE_OWNER_NON_USER_ERROR, *PROVENANCE_CASES,
                                      'yolo_owner_only', 'yolo_sudo_human', 'yolo_cwd_alias')
    workdir = str(path.resolve())
    backend = object.__new__(LocalEnvironment)  # Actual backend type; no shell-session bootstrap.
    backend.cwd = workdir
    if use_terminal_plan:
        if decision == 'yolo_cwd_alias':
            alias = path / 'cwd-alias'
            alias.symlink_to(workdir, target_is_directory=True)
            workdir = str(alias)
        original_check = terminal._check_all_guards_impl

        def capture_guard(*args, **kwargs):
            result['child'] = original_check(*args, **kwargs)
            return result['child']

        monkeypatch.setenv('TERMINAL_ENV', 'local')
        monkeypatch.setattr(terminal, '_acquire_env', lambda *_a, **_kw: backend)
        monkeypatch.setattr(terminal, '_check_all_guards_impl', capture_guard)
        monkeypatch.setattr(terminal, '_run_foreground',
                            lambda *_a, **_kw: inert_executor_calls.append(command) or '{}')
    child_agent, hook_calls = None, []
    if decision in PROVENANCE_CASES:
        hook_calls = _install_provenance_fixture(monkeypatch, decision, result)
        child_agent = _review_agent(monkeypatch, 'synthetic-child', '', decision, [], toolset='terminal')
        child_agent._current_turn_id = 'child-provenance-turn'

    def child():
        assert ask.wait(6), 'child was not released'
        token = gate.approval_context.set_current_session_key(ROUTE)
        try:
            with delegated_child_context('synthetic-child'):
                result['lease'] = notify_lease.current(ROUTE)
                if decision == 'yolo_revoked_lease':
                    assert result['lease'] is not None
                    result['lease'].release()
                if child_agent is not None:
                    ref = tool_executor._ToolCallRef('terminal', {'command': command, 'workdir': workdir},
                                                     'synthetic-child', 'child-provenance-call', [])
                    dispatch = tool_executor._resolve_sequential_dispatch(child_agent, ref, [])
                    managed = tool_executor._run_agent_tool_execution_middleware(
                        child_agent, **ref.middleware_kwargs(), execute=dispatch.execute)
                    result['terminal'] = json.loads(managed.result)
                elif use_terminal_plan:
                    result['terminal'] = json.loads(terminal.terminal_tool(command, workdir=workdir, task_id='synthetic-child'))
                else:
                    result['child'] = (gate.request_tool_approval('terminal', 'Synthetic plugin requires a human')
                                       if decision == 'yolo_plugin_human' else gate.check_all_command_guards(command, 'local'))
                    if result['child']['approved']:
                        inert_executor_calls.append(command)
        finally:
            gate.approval_context.reset_current_session_key(token)
            done.set()
        return {'status': 'completed'}
    return child, backend, workdir, hook_calls, use_terminal_plan


async def _start_parent_dispatch(monkeypatch, db, epoch, runner, authority, adapter, viewer, SID, live,
                                 source, ROUTE, loop, rpc, prompts, await_prompt_or_done, child, result):
    attached = await rpc('session.resume')
    assert 'result' in attached, attached
    # Keep only execution under fixture control; the real RPC commits the owner principal.
    with monkeypatch.context() as scoped:
        scoped.setattr(authority, '_schedule', lambda _ref: None)
        submitted = await rpc('prompt.submit', input_id='synthetic', text='synthetic')
    assert 'result' in submitted, submitted
    claim = db.admissions.claim(epoch=epoch, session_id=SID)
    assert claim.principal_id == viewer.actor.subject
    authority.executing[SID] = claim.generation
    ctx = TurnContext(source=source, session_key=ROUTE, session_id=SID, user_config={}, message='synthetic')
    ctx.bind_status_adapter(lambda: adapter)
    ctx._status_chat_id, ctx._loop_for_step = SID, loop
    turn = TurnRunner(runner, ctx)
    assert turn._approval_owner == (authority, SID, claim.generation), turn._approval_owner
    active_done = threading.Event()

    def parent_provider(_message, **_kwargs):
        result['dispatch'] = background.dispatch_async_delegation(goal='synthetic', context=None, toolsets=None,
                                                                 role='leaf', model=None, session_key=ROUTE, runner=child)
        try:
            result['active'] = gate.check_all_command_guards(COMMAND, 'local')
        finally:
            active_done.set()
        return {'final_response': 'synthetic'}

    dispatch_owner = owner_viewer_input(live, admission_row(claim))
    assert dispatch_owner == (live, live.source.user_id, claim.generation)
    owner_token = owner_viewer_turn.set(dispatch_owner)
    try:
        task = asyncio.create_task(asyncio.to_thread(turn._run_conversation_with_approval,
            SimpleNamespace(run_conversation=parent_provider), [], None, None, None))
    finally:
        owner_viewer_turn.reset(owner_token)
    queued = await await_prompt_or_done(active_done)
    assert len(queued) == 1, (queued, result)
    reply = await rpc('approval.respond', choice='deny', prompt_id=queued[0]['request_id'],
                      execution_generation=claim.generation)
    assert reply.get('result', {}).get('status') == 'resolved', reply
    await asyncio.wait_for(task, 6)
    assert result['active']['approved'] is False, result
    assert result['dispatch']['status'] == 'dispatched', result
    assert gate._gateway_notify_cb(ROUTE) is None
    authority.executing.pop(SID)
    settle_claim(db, claim)
    assert not await prompts()
    return claim


def _assert_exact_pending(queued, result, decision, command, ROUTE, done, backend, path, workdir, hook_calls):
    assert len(queued) == 1, (queued, result)
    request_id = queued[0]['request_id']
    assert queued[0]['choices'] == ['once', 'deny'], queued
    with gate._lock:
        entry = gate._entry_for_request(ROUTE, request_id)
        operation = '<terminal> (plugin approval rule)' if decision == 'yolo_plugin_human' else command
        assert entry is not None and entry.owner is result['lease'] and entry.identity == _identity_digest(operation)
        assert entry.canonical_pending() and not done.is_set()
        if command == SHELL_FIXTURE and decision not in ('yolo_scope_unbound', 'yolo_cwd_alias',
                                                         'yolo_provenance_escrow', 'yolo_provenance_read_error',
                                                         'yolo_provenance_rewrite'):
            assert entry.native_review_candidate and entry.data['pattern_key'] in entry.native_review_candidate
            target = entry.terminal_target
            assert target is not None and target.command_digest == entry.identity and target.backend is backend
            assert target.lease is entry.owner
            info = path.stat()
            assert target.cwd == workdir and target.cwd_identity == (info.st_dev, info.st_ino)
        else:
            assert entry.native_review_candidate is None
        if decision in PROVENANCE_CASES:
            target = entry.terminal_target
            assert target is not None and target.pre_tool == result['pre_tool'] and target.pre_tool is not None
            state = PreToolState.HUMAN_ESCROW if decision.endswith('escrow') else PreToolState.CLEAR
            assert len(hook_calls) == 1 and target.pre_tool.state is state
            assert target.pre_tool.args_changed == decision.endswith('rewrite')
            accepted = {**hook_calls[0], **({'timeout': 9} if decision.endswith('rewrite') else {})}
            assert target.pre_tool.matches('terminal', accepted, session_id='synthetic-child',
                                           turn_id='child-provenance-turn', call_id='child-provenance-call')
            assert target.deny_policy is not None
            assert target.deny_policy.state is (DenyState.READ_ERROR if decision.endswith('read_error') else DenyState.CLEAR)
    assert 'native_review_candidate' not in queued[0]
    return request_id, entry


async def _assert_non_user_boundary(monkeypatch, decision, db, SID, request_id, source, ROUTE, adapter,
                                    loop, runner, entry, inert_executor_calls):

    notice = json.dumps({'kind': 'detached-approval-review', 'request_id': request_id}, separators=(',', ':'))
    history = [{'role': 'user', 'content': OWNER_MESSAGE},
               {'role': 'assistant', 'content': 'Fixture parent is now idle.'}]
    seed_messages(db, SID, *history)
    requests, write_inputs = [], []
    parent = _review_agent(monkeypatch, SID, request_id, decision, requests, persistence=db)
    persist = parent._persist_session

    def capture_write(messages, conversation_history=None):
        write_inputs.append([(m['role'], m.get('content')) for m in messages if m['role'] == 'user'])
        return persist(messages, conversation_history)

    monkeypatch.setattr(parent, '_persist_session', capture_write)
    ctx = TurnContext(source=source, session_key=ROUTE, session_id=SID, message=None)
    ctx.bind_status_adapter(lambda: adapter)
    ctx._status_chat_id, ctx._loop_for_step = SID, loop
    turn = TurnRunner(runner, ctx)
    marker = _DetachedApprovalInput(request_id)

    async def run_private():
        return await asyncio.wait_for(asyncio.to_thread(turn._run_conversation_with_approval,
            parent, history, None, None, None, private_review_input=marker), 14)

    reply = await run_private()
    assert len(requests) == 1 and requests[0]['tool_choice'] == 'none' and not requests[0].get('stream'), reply
    if decision == IDLE_OWNER_NON_USER_ERROR:
        assert reply['failed'] and not reply['completed'] and not reply['final_response']
    else:
        assert reply['completed'] and reply['final_response'] == 'Fixture turn complete.'
    assert write_inputs and gate.is_pending_lease_approval(entry.owner, request_id) and not inert_executor_calls
    wire = [(m['role'], m.get('content')) for m in requests[0]['messages'] if m['role'] in ('user', 'developer')]
    expected_wire = [('user', OWNER_MESSAGE), ('developer', notice)]
    durable = [(row.role, row.content) for row in db.messages.read_transcript(SID, TranscriptRead()) if row.role == 'user']
    assert (wire, write_inputs[0], durable) == (expected_wire, [('user', OWNER_MESSAGE)], [('user', OWNER_MESSAGE)]), {
        'provider_roles': [role for role, _ in wire],
        'staged_user_rows': write_inputs[0],
        'durable_user_rows': durable,
    }
    assert [(row.role, row.content) for row in db.messages.read_transcript(SID, TranscriptRead())] == [
        (message['role'], message['content']) for message in history]
    assert [(m['role'], m['content']) for m in requests[0]['messages'][-3:]] == [
        *[(message['role'], message['content']) for message in history], ('developer', notice)]
    entry.owner.release()
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        await run_private()
    assert len(requests) == 1 and not inert_executor_calls


async def _assert_private_admission(monkeypatch, decision, authority, live, SID, entry, request_id,
                                    admission_started, admission_allowed, wake_admission_ids,
                                    db, inert_executor_calls, ROUTE):

    ref = SessionRef(authority.profile_id, SID)
    producer_args = (authority, ref, live, entry.owner, request_id)
    if decision == REVOKED_OWNER_ADMISSION:
        await asyncio.wait_for(admission_started.wait(), timeout=6)
        entry.owner.release()
        admission_allowed.set()
        async with asyncio.timeout(6):
            while pending := mutation_tasks(authority):
                await asyncio.shield(asyncio.gather(*pending))
        assert not wake_admission_ids
        assert len(db.admissions.list(session_id=SID, pending_only=False)) == 1
        assert live.task is None and not inert_executor_calls
        return
    with delegated_child_context('synthetic-child'), pytest.raises(AuthorityRefusal):
        await session_automation.admit_detached_approval_review(*producer_args)
    assert len(db.admissions.list(session_id=SID, pending_only=False)) == 1
    scheduled = []
    with monkeypatch.context() as scoped:
        # Check deduplication and revoke the live binding before any claim.
        scoped.setattr(authority, '_schedule', scheduled.append)
        original = await session_automation.admit_detached_approval_review(*producer_args)
        replay = await session_automation.admit_detached_approval_review(*producer_args)
    assert scheduled == [ref]
    assert original.admission_id == replay.admission_id
    rows = db.admissions.list(session_id=SID, pending_only=False)
    [row] = [row for row in rows if row.admission_id == original.admission_id]
    assert len(rows) == 2 and row.status == 'queued'
    assert row.payload == {'detached_approval_review_v1': {'request_id': request_id}}
    serialized = admission_row(row)
    assert owner_viewer_input(live, serialized) is None
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        await execute_admission(authority, ref, serialized)
    assert gate.is_pending_lease_approval(entry.owner, request_id)
    entry.owner.release()
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        await authority._claim_next(ref, live)
    assert await authority._claim_with_retry(ref, live) == (None, None)
    assert db.admissions.get(admission_id=row.admission_id).outcome == 'cancelled'
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        await session_automation.admit_detached_approval_review(*producer_args)
    assert len(db.admissions.list(session_id=SID, pending_only=False)) == 2
    assert not inert_executor_calls


async def _assert_automatic_wake(decision, frames, request_id, wake_admission_ids, loop, authority, SID, live,
                                 entry, db, wake_generations, rpc, claim, done, prompts, held_claim,
                                 allow_review, verdict_barrier, wire_trace, wake_requests, inert_executor_calls,
                                 result, ROUTE, wake_history):
    await async_wait_until(lambda: any(
        frame['params']['type'] == 'approval.request'
        and frame['params']['payload']['prompt_id'] == request_id for frame in frames
    ), what='canonical detached approval card')
    await async_wait_until(lambda: wake_admission_ids, timeout=6, what='first private admission')
    admission_id = wake_admission_ids[0]
    expected = 'model_denied'
    if decision == IDLE_OWNER_WAKE:
        _schedule_detached_review(loop, authority, SID, live, entry.owner, request_id)
        await async_wait_until(lambda: len(wake_admission_ids) == 2, timeout=6,
                               what='duplicate private admission receipt')
        assert wake_admission_ids[1] == admission_id
    elif decision == HUMAN_BEFORE_CLAIM:
        assert db.admissions.get(admission_id=admission_id).status == 'queued'
        assert SID not in authority.executing and not wake_generations
        reply = await rpc('approval.respond', choice='deny', prompt_id=request_id,
                          execution_generation=claim.generation)
        assert reply['result']['status'] == 'resolved', reply
        assert await asyncio.to_thread(done.wait, 6)
        assert not await prompts()
        expected = 'denied'
        live.claim_gate.release()
        held_claim.clear()
    allow_review.set()
    if decision == REVOKED_DURING_VERDICT:
        arrived, release, sent = verdict_barrier
        assert await asyncio.to_thread(arrived.wait, 6), wire_trace
        started = db.admissions.get(admission_id=admission_id)
        assert started.status == 'started' and started.generation > claim.generation
        assert authority.executing[SID] == started.generation == wake_generations[0]
        assert gate.is_pending_lease_approval(entry.owner, request_id) and not done.is_set()
        entry.owner.release()
        assert await asyncio.to_thread(done.wait, 6)
        assert not await prompts() and not sent.is_set()
        expected = 'cancelled'
        release.set()

    def terminal_admission():
        rows = [row for row in db.admissions.list(session_id=SID, pending_only=False)
                if row.request_id == 'detached-approval-review:' + request_id]
        assert len(rows) <= 1
        return rows[0] if rows and rows[0].status == 'terminal' else None

    settled = await async_wait_until(terminal_admission, timeout=10, what='automatic private FIFO settlement')
    assert settled is not None
    assert settled.admission_id == admission_id
    if decision == CODEX_OWNER_WAKE:
        assert settled.outcome == 'completed' and len(wake_requests) == 2, {
            'route': 'openai-codex/codex_responses', 'generation': settled.generation,
            'claimed_runtime_generations': wake_generations, 'wire_calls': len(wake_requests),
            'admission_outcome': settled.outcome,
        }
    if decision in CODEX_REFUSALS:
        assert settled.outcome == 'failed' and len(wake_requests) == 2
        assert entry.parent_denial_generation is None and entry.result is None and not done.is_set()
        assert [p['prompt_id'] for p in (await rpc('session.resume'))['result']['prompts']] == [request_id]
        reply = await rpc('approval.respond', choice='deny', prompt_id=request_id,
                          execution_generation=claim.generation)
        assert reply['result']['status'] == 'resolved', reply
        expected = 'denied'
    await _assert_automatic_outcome(decision, done, settled, wake_generations, wake_requests, entry,
                                    wire_trace, verdict_barrier, inert_executor_calls, result, expected,
                                    prompts, ROUTE, db, SID, wake_history, rpc, live, request_id)


async def _assert_automatic_outcome(decision, done, settled, wake_generations, wake_requests, entry,
                                    wire_trace, verdict_barrier, inert_executor_calls, result, expected,
                                    prompts, ROUTE, db, SID, wake_history, rpc, live, request_id):
    assert await asyncio.to_thread(done.wait, 6)
    if decision == HUMAN_BEFORE_CLAIM:
        assert settled.outcome == 'cancelled' and not wake_generations and not wake_requests
        assert entry.parent_denial_generation is None
    else:
        assert wake_generations == [settled.generation] and len(wake_requests) == 2, wire_trace
        if decision == REVOKED_DURING_VERDICT:
            assert settled.outcome == 'failed' and verdict_barrier[2].is_set()
            assert entry.parent_denial_generation is None
        elif decision in CODEX_REFUSALS:
            assert entry.parent_denial_generation is None
        else:
            assert settled.outcome == 'completed' and entry.parent_denial_generation == settled.generation
    assert not inert_executor_calls
    terminal_result = result['terminal']
    assert terminal_result['status'] == 'blocked'
    if decision in (IDLE_OWNER_WAKE, CODEX_OWNER_WAKE):
        assert terminal_result['approval_outcome'] == expected and terminal_result['user_consent'] is False
    else:
        # Only model denial adds attribution to the terminal envelope; native refusals
        # preserve the ordinary human-facing summary and never claim consent.
        assert terminal_result['user_summary'] == gate._user_summary(expected)
        assert 'approval_outcome' not in terminal_result and 'approval_provenance' not in terminal_result
        assert not terminal_result.get('user_consent')
        if decision == HUMAN_BEFORE_CLAIM or decision in CODEX_REFUSALS:
            assert entry.result == 'deny' and not entry.cancelled
        else:
            assert entry.result is None and entry.cancelled == 'background task ended'
    assert not await prompts()
    assert not gate.has_blocking_approval(ROUTE)
    assert [(row.role, row.content) for row in db.messages.read_transcript(SID, TranscriptRead())] == wake_history
    events = await rpc('session.events.since', replay_epoch=live.event_stream.epoch, last_sequence=0)
    assert [f['type'] for f in events['result']['events'] if f.get('payload', {}).get('prompt_id') == request_id
            ] == ['approval.request', 'approval.settled']


async def _assert_human_outcome(decision, request_id, claim, ROUTE, frames, db, epoch, SID, rpc, foreign,
                                done, use_terminal_plan, result, inert_executor_calls, prompts, live):
    params = {'prompt_id': request_id, 'execution_generation': claim.generation}
    assert not gate.resolve_gateway_approval(ROUTE, 'once', request_id=request_id)
    assert not gate.resolve_gateway_approval(ROUTE, 'always', resolve_all=True)
    if decision == 'timeout':
        expected = 'timeout'
    elif decision == 'cancel':
        background.interrupt_all()
        expected = 'cancelled'
    else:
        await async_wait_until(lambda: any(f['params']['type'] == 'approval.request'
            and f['params']['payload']['prompt_id'] == request_id for f in frames), what='native approval event')
        if decision == 'once':
            db.admissions.admit(epoch=epoch, principal_id='owner', session_id=SID,
                                request_id='successor', payload={'text': 'synthetic'})
            subsequent = db.admissions.claim(epoch=epoch, session_id=SID)
            settle_claim(db, subsequent)
            assert subsequent.generation > claim.generation
        resumed = await rpc('session.resume')
        assert [p['prompt_id'] for p in resumed['result']['prompts']] == [request_id]
        await rpc('session.resume', connection=foreign)
        wrong = await rpc('approval.respond', connection=foreign, choice='once', **params)
        assert wrong['error']['data']['reason'] == 'permission_denied', wrong
        wrong = await rpc('approval.respond', choice='once', **{**params, 'execution_generation': claim.generation + 1})
        assert wrong['error']['data']['reason'] == 'stale_generation', wrong
        wrong = await rpc('approval.respond', choice='always', **params)
        assert wrong['error']['data']['reason'] == 'invalid_params', wrong
        reply = await rpc('approval.respond', choice='deny' if decision.startswith('yolo_') else decision, **params)
        assert reply.get('result', {}).get('status') == 'resolved', reply
        expected = 'denied'
    assert await asyncio.to_thread(done.wait, 6)
    if use_terminal_plan:
        assert result['terminal']['status'] == 'blocked'
    if decision == 'once':
        assert result['child']['approved'] is True and result['child']['user_approved'] is True, result
    else:
        assert result['child']['approved'] is False and result['child']['outcome'] == expected, result
        assert inert_executor_calls == []
    assert not await prompts()
    assert not gate.has_blocking_approval(ROUTE)
    late = await rpc('approval.respond', choice='once', **params)
    assert late['error']['data']['reason'] == 'stale_generation', late
    events = await rpc('session.events.since', replay_epoch=live.event_stream.epoch, last_sequence=0)
    matched = [f['type'] for f in events['result']['events'] if f.get('payload', {}).get('prompt_id') == request_id]
    assert matched == ['approval.request', 'approval.settled'], matched


@pytest.mark.asyncio
@pytest.mark.usefixtures("authority_cwd_in_tmp")
@pytest.mark.parametrize('decision', [
    'deny', 'once', 'timeout', 'cancel', 'no_viewer', 'yolo_owner_only', 'yolo_native_deny',
    'yolo_plugin_human', 'yolo_sudo_human', 'yolo_hardline', 'yolo_revoked_lease',
    'yolo_scope_unbound', 'yolo_cwd_alias',
    *AUTO_WAKE_CASES, IDLE_OWNER_ADMISSION, REVOKED_OWNER_ADMISSION, IDLE_OWNER_NON_USER, IDLE_OWNER_NON_USER_ERROR,
    *sorted(PROVENANCE_CASES),
])
async def test_local_child_approval_after_parent_turn(tmp_path, monkeypatch, decision):
    path = tmp_path
    monkeypatch.setenv('HERMES_GATEWAY_SESSION', '1')
    monkeypatch.setattr(gate.approval_context, '_get_approval_mode', lambda: 'manual')
    monkeypatch.setattr(gate.approval_context, '_get_approval_timeout', lambda: 3 if decision == 'timeout' else 24)
    command = {'yolo_owner_only': COMMAND, 'yolo_plugin_human': COMMAND, 'yolo_sudo_human': SUDO_FIXTURE,
               'yolo_hardline': HARDLINE_FIXTURE}.get(
        decision, SHELL_FIXTURE if decision.startswith('yolo_') else COMMAND)
    if decision == 'yolo_native_deny':
        monkeypatch.setattr(gate.approval_context, '_get_approval_config', lambda: {'deny': [SHELL_FIXTURE]})
    with storage_handle(path) as db:

        gateway = await _build_local_gateway(path, db, decision)
        (runner, authority, adapter, frames, viewer, foreign, SID, live, source, ROUTE, rpc, prompts,
         await_prompt_or_done) = gateway
        epoch = authority.epoch
        loop = asyncio.get_running_loop()
        ask, done = threading.Event(), threading.Event()
        result = {}
        inert_executor_calls = []
        allow_review = threading.Event()
        verdict_barrier = tuple(threading.Event() for _ in range(3))
        held_claim = threading.Event()
        wake_generations = []
        wake_requests = []
        wire_trace = []
        wake_history = [('user', OWNER_MESSAGE), ('assistant', 'Fixture parent is now idle.')]
        admission_started = asyncio.Event()
        admission_allowed = asyncio.Event()
        wake_admission_ids = []
        _install_wake_fixture(monkeypatch, decision, db, runner, SID, live, admission_started=admission_started,
                              admission_allowed=admission_allowed, wake_admission_ids=wake_admission_ids,
                              wake_history=wake_history, wake_generations=wake_generations,
                              wake_requests=wake_requests, wire_trace=wire_trace, allow_review=allow_review,
                              verdict_barrier=verdict_barrier)
        child, backend, workdir, hook_calls, use_terminal_plan = _build_detached_child(
            monkeypatch, decision, path, command, ROUTE, ask, done, result, inert_executor_calls)

        try:
            claim = await _start_parent_dispatch(
                monkeypatch, db, epoch, runner, authority, adapter, viewer, SID, live, source, ROUTE,
                loop, rpc, prompts, await_prompt_or_done, child, result)
            if decision == 'no_viewer':
                live.event_stream.fanout.detach(viewer.transport)
                ask.set()
                assert await await_prompt_or_done(done) == []
                assert result['child']['outcome'] == 'notify_failed'
                assert not gate.has_blocking_approval(ROUTE)
                return
            if decision.startswith('yolo_'):
                toggled = await rpc('config.set', key='yolo', value='on')
                assert toggled.get('result', {}).get('scope') == 'session', toggled
                assert gate.is_session_yolo_enabled(ROUTE)
            if decision in AUTO_WAKE_CASES:
                assert SID not in authority.executing and live.task is None
                seed_messages(db, SID, *({'role': role, 'content': content} for role, content in wake_history))
                assert authority.physical_target(SessionRef(authority.profile_id, SID)) == SID
                assert [(m['role'], m['content']) for m in runner.session_store.load_transcript(SID)] == wake_history
                if decision == HUMAN_BEFORE_CLAIM:
                    await live.claim_gate.acquire()
                    held_claim.set()
            ask.set()
            queued = await await_prompt_or_done(done)
            if decision in ('yolo_provenance_error', 'yolo_provenance_veto'):
                assert not queued and 'error' in result['terminal'] and result['terminal']['error']
                assert result['pre_tool'].state is (PreToolState.INCOMPLETE if decision.endswith('error') else PreToolState.VETO)
                assert len(hook_calls) == 1 and inert_executor_calls == []
                return
            if decision == 'yolo_provenance_escrow':
                [human] = queued
                receipt = await rpc('approval.respond', choice='once', prompt_id=human['request_id'],
                                    execution_generation=claim.generation)
                assert receipt['result']['status'] == 'resolved'
                queued = await await_prompt_or_done(done)
                assert queued[0]['request_id'] != human['request_id']
            if decision == 'yolo_revoked_lease':
                assert not queued and result['child']['outcome'] == 'notify_failed'
                assert not gate.has_blocking_approval(ROUTE) and inert_executor_calls == []
                return
            if decision in ('yolo_native_deny', 'yolo_hardline'):
                assert not queued and not result['child']['approved']
                assert result['child']['hardline' if decision == 'yolo_hardline' else 'user_deny']
                assert not gate.has_blocking_approval(ROUTE) and inert_executor_calls == []
                return
            request_id, entry = _assert_exact_pending(
                queued, result, decision, command, ROUTE, done, backend, path, workdir, hook_calls)
            if decision in (IDLE_OWNER_NON_USER, IDLE_OWNER_NON_USER_ERROR):
                await _assert_non_user_boundary(monkeypatch, decision, db, SID, request_id, source, ROUTE,
                                                adapter, loop, runner, entry, inert_executor_calls)
                return
            if decision in (IDLE_OWNER_ADMISSION, REVOKED_OWNER_ADMISSION):
                await _assert_private_admission(monkeypatch, decision, authority, live, SID, entry, request_id,
                                                admission_started, admission_allowed, wake_admission_ids,
                                                db, inert_executor_calls, ROUTE)
                return
            if decision in AUTO_WAKE_CASES:
                await _assert_automatic_wake(decision, frames, request_id, wake_admission_ids, loop, authority,
                                             SID, live, entry, db, wake_generations, rpc, claim, done, prompts,
                                             held_claim, allow_review, verdict_barrier, wire_trace, wake_requests,
                                             inert_executor_calls, result, ROUTE, wake_history)
                return
            await _assert_human_outcome(decision, request_id, claim, ROUTE, frames, db, epoch, SID, rpc, foreign,
                                        done, use_terminal_plan, result, inert_executor_calls, prompts, live)
        finally:
            ask.set()
            allow_review.set()
            admission_allowed.set()
            verdict_barrier[1].set()
            if held_claim.is_set():
                live.claim_gate.release()
            background.interrupt_all()
            await asyncio.to_thread(done.wait, 6)
            if decision in (*AUTO_WAKE_CASES, REVOKED_OWNER_ADMISSION):
                if decision in AUTO_WAKE_CASES:
                    (path / 'private-ticket-wire-trace.json').write_text(json.dumps(wire_trace), encoding='utf-8')
                async with asyncio.timeout(6):
                    if live.task is not None:
                        await asyncio.shield(live.task)
                    while pending := mutation_tasks(authority):
                        await asyncio.shield(asyncio.gather(*pending))
                if decision in AUTO_WAKE_CASES:
                    await asyncio.to_thread(runner._shutdown_executor, 2)
            gate.disable_session_yolo(ROUTE)
            await foreign.close()
            await viewer.close()
