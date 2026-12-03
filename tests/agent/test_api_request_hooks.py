"""Request hook failures are safe to observe without exposing credentials."""

import logging

from agent.api_request_hooks import ApiRequestHooksMixin
from agent.credential_pool import CredentialPool, PooledCredential


def test_request_identity_matches_the_selected_credential_and_runtime_key():
    entry = PooledCredential(
        provider="openrouter", id="entry-id", label="fixture account", auth_type="api_key",
        priority=0, source="manual", access_token="fixture-runtime-key",
    )
    pool = CredentialPool("openrouter", [entry])
    assert pool.identity_for_entry_id("entry-id", "fixture-runtime-key") == {
        "credential_id": "entry-id", "account_name": "fixture account",
    }
    assert pool.identity_for_entry_id("entry-id", "different-runtime-key") is None
    assert pool.identity_for_entry_id("other-entry-id", "fixture-runtime-key") is None


def test_request_hook_failures_keep_the_fallbacks_and_omit_error_details(monkeypatch, caplog):
    from agent import redact

    def fail(*_args, **_kwargs):
        raise ValueError("FIXTURE_PRIVATE_DETAIL")

    monkeypatch.setattr(redact, "redact_sensitive_text", fail)
    hooks = ApiRequestHooksMixin()
    pool = CredentialPool("openrouter", [])
    monkeypatch.setattr(pool, "identity_for_entry_id", fail)
    monkeypatch.setattr(hooks, "_credential_pool", pool, raising=False)
    with caplog.at_level(logging.DEBUG, logger="agent.api_request_hooks"):
        assert hooks._credential_identity_for_api_request() == {}
        assert hooks._redact_hook_value("fixture-input") == "<redaction failed>"

    assert "credential lookup failed" in caplog.text
    assert "redaction failed" in caplog.text
    assert "FIXTURE_PRIVATE_DETAIL" not in caplog.text
