"""Request hooks correlate provider attempts without exposing credentials."""

import logging
from unittest.mock import MagicMock, patch

from agent.api_request_hooks import ApiRequestHooksMixin
from agent.credential_pool import CredentialPool, PooledCredential
from agent.turn_api_error import handle_api_error
from agent.turn_retry_state import RouteAttemptTally, TurnRetryState

from tests.agent import test_run_agent as _base
from tests.agent.test_run_agent import _mock_response, _mock_tool_call

# Reuse the facade's fixtures by name (an import would shadow-redefine ``agent`` — F811).
agent = _base.agent
_mock_plugin_discovery = _base._mock_plugin_discovery


def test_request_identity_matches_the_selected_credential_and_runtime_key():
    entry = PooledCredential(
        provider="openrouter", id="abc123", label="fixture account", auth_type="api_key",
        priority=0, source="manual", access_token="fixture-runtime-key",
    )
    hooks = ApiRequestHooksMixin()
    hooks._credential_pool = CredentialPool("openrouter", [entry])
    hooks._credential_pool_entry_id = entry.id
    hooks.api_key = entry.runtime_api_key
    assert hooks._credential_identity_for_api_request() == {"credential_id": "abc123"}
    hooks.api_key = "different-runtime-key"
    assert hooks._credential_identity_for_api_request() == {}
    hooks.api_key = entry.runtime_api_key
    hooks._credential_pool_entry_id = "def456"
    assert hooks._credential_identity_for_api_request() == {}


def test_request_hook_failures_keep_the_fallbacks_and_omit_error_details(monkeypatch, caplog):
    from agent import redact

    def fail(*_args, **_kwargs):
        raise ValueError("FIXTURE_PRIVATE_DETAIL")

    monkeypatch.setattr(redact, "redact_sensitive_text", fail)
    hooks = ApiRequestHooksMixin()
    hooks._credential_pool = CredentialPool("openrouter", [])
    hooks._credential_pool_entry_id = "abc123"
    hooks.api_key = "fixture-runtime-key"
    monkeypatch.setattr(hooks._credential_pool, "entry_id_for_api_key", fail)
    with caplog.at_level(logging.DEBUG, logger="agent.api_request_hooks"):
        assert hooks._credential_identity_for_api_request() == {}
        assert hooks._redact_hook_value("fixture-input") == "<redaction failed>"

    assert "credential lookup failed" in caplog.text
    assert "redaction failed" in caplog.text
    assert "FIXTURE_PRIVATE_DETAIL" not in caplog.text
    assert "fixture-runtime-key" not in caplog.text
    assert "fixture-input" not in caplog.text


def test_recovery_reports_one_failed_attempt_without_private_inputs(agent, caplog):
    tally = RouteAttemptTally()
    agent.base_url = "https://user:fixture-password@example.invalid/v1"
    mode = agent.api_mode

    def recover(*args, **kwargs):
        agent.api_mode = "next-mode"
        return True, "prompt"

    with (
        patch("agent.turn_api_error.recover_before_classification", side_effect=recover),
        patch("hermes_cli.lifecycle.has_hook", return_value=True),
        patch("hermes_cli.lifecycle.invoke_hook") as emit,
        caplog.at_level(logging.DEBUG),
    ):
        verdict = handle_api_error(
            agent, api_error=RuntimeError("fixture-exception"), _retry=TurnRetryState(),
            thinking_spinner=None, messages=[], api_messages=[], api_kwargs={"input": "fixture-body"},
            system_message=None, active_system_prompt="prompt", conversation_history=[],
            approx_tokens=0, retry_count=1, max_retries=3, compression_attempts=0,
            max_compression_attempts=1, api_call_count=2, api_request_id="request",
            api_start_time=0, effective_task_id="task", turn_id="turn", route_attempts=tally,
            credential_identity={"credential_id": "abc123"},
        )
    assert verdict.action == "continue" and tally.count == 1
    emit.assert_called_once()
    assert emit.call_args.args == ("api_request_error",)
    event = emit.call_args.kwargs
    assert event["reason"] == "pre_classification_recovery" and event["api_mode"] == mode
    assert event["credential_id"] == "abc123" and "account_name" not in event
    assert event["request"]["body"] == {}
    for private in ("fixture-password", "fixture-exception", "fixture-body"):
        assert private not in repr(event) and private not in caplog.text


def test_request_hook_options_do_not_copy_private_request_fields():
    hooks = ApiRequestHooksMixin()
    request = {
        "max_tokens": 240, "temperature": 0.3, "top_p": "a private string",
        "top_k": True, "unknown": 123,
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
