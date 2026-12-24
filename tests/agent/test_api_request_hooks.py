"""The request-options hook must not copy private provider inputs.

The request-scoped per-call firing test is split out of
``tests/agent/test_run_agent.py`` (code-health size ratchet); shares its fixtures.
"""

from unittest.mock import MagicMock, patch

from agent.api_request_hooks import ApiRequestHooksMixin

from tests.agent import test_run_agent as _base
from tests.agent.test_run_agent import _mock_response, _mock_tool_call

# Reuse the facade's fixtures by name (an import would shadow-redefine ``agent`` — F811).
agent = _base.agent
_mock_plugin_discovery = _base._mock_plugin_discovery


def test_request_hook_options_do_not_copy_private_request_fields():
    hooks = ApiRequestHooksMixin()
    request = {
        "max_tokens": 240, "temperature": 0.3, "top_p": "a private string",
        "headers": {"example": "internal"}, "tools": [{"description": "private"}],
        "messages": [{"role": "user", "content": "private"}],
    }
    assert hooks._api_request_options_for_hook(request) == {"max_tokens": 240, "temperature": 0.3}
    assert hooks._api_request_payload_for_hook(request)["body"]["headers"] == "<redacted>"


def test_request_scoped_api_hooks_fire_for_each_api_call(agent):
    # TestRunConversation._setup_agent inlined: importing the class would make
    # pytest collect it here a second time.
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    agent._credential_pool_entry_id = "abc123"
    agent._credential_pool = MagicMock(entry_id_for_api_key=MagicMock(return_value="abc123"))
    tc = _mock_tool_call(name="web_search", arguments="{}", call_id="c1")
    resp1 = _mock_response(content="", finish_reason="tool_calls", tool_calls=[tc])
    resp2 = _mock_response(content="Done searching", finish_reason="stop")
    agent.client.chat.completions.create.side_effect = [resp1, resp2]

    hook_calls = []

    def _record_hook(name, **kwargs):
        hook_calls.append((name, kwargs))
        return []

    with (
        patch("tools.calls.handle_function_call", return_value="search result"),
        patch(
            "hermes_cli.lifecycle.has_hook",
            side_effect=lambda name: name in {"pre_api_request", "post_api_request"},
        ),
        patch("hermes_cli.lifecycle.invoke_hook", side_effect=_record_hook),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search something")

    assert result["final_response"] == "Done searching"
    pre_request_calls = [kw for name, kw in hook_calls if name == "pre_api_request"]
    post_request_calls = [kw for name, kw in hook_calls if name == "post_api_request"]
    assert len(pre_request_calls) == 2
    assert len(post_request_calls) == 2
    assert [call["api_call_count"] for call in pre_request_calls] == [1, 2]
    assert [call["retry_count"] for call in pre_request_calls] == [0, 0]
    assert [call["api_call_count"] for call in post_request_calls] == [1, 2]
    assert all(call["session_id"] == agent.session_id for call in pre_request_calls)
    assert all(call["turn_id"] == pre_request_calls[0]["turn_id"] for call in pre_request_calls + post_request_calls)
    assert [call["api_request_id"] for call in pre_request_calls] == [
        call["api_request_id"] for call in post_request_calls
    ]
    assert all("message_count" in c and isinstance(c.get("request_messages"), list) for c in pre_request_calls)
    assert all("request" in c and "messages" in c["request"]["body"] for c in pre_request_calls)
    assert any(msg.get("role") == "user" and msg.get("content") == "search something" for msg in pre_request_calls[0]["request_messages"])
    assert all("usage" in c and "response" in c for c in post_request_calls)
    assert all("assistant_message" in c["response"] for c in post_request_calls)
    assert all(c["credential_id"] == "abc123" and "account_name" not in c
               for c in pre_request_calls + post_request_calls)
