"""Regression test: _session_row_summary enriches git_branch when missing on first render.

The enrichment is asynchronous by design: the first summary call claims a probe generation and
schedules the git probe on a daemon thread; the probe persists git_branch/git_repo_root to the
session row, and the NEXT summary call picks them up. These tests follow the canonical fake
pattern of test_session_git_metadata_generation.py.
"""

from __future__ import annotations

import contextlib
import types

from tui_gateway import server


class _ImmediateThread:
    """Mock threading.Thread that runs target immediately (for test determinism)."""

    def __init__(self, *, target, **_kwargs):
        self._target = target

    def start(self):
        self._target()


def _enrich_env(monkeypatch, events, row_db_cwd):
    class Sessions:
        def get(self, session_id):
            return types.SimpleNamespace(id=session_id, cwd=row_db_cwd, profile_home=None)

        def update_cwd(self, session_id, cwd):
            events.append(("claim", session_id, cwd))
            return 17

        def publish_git_metadata(self, session_id, cwd, generation, branch, root):
            events.append(("publish", session_id, cwd, generation, branch, root))
            return True

    persistence = types.SimpleNamespace(sessions=Sessions())
    monkeypatch.setattr(server, "_get_db", lambda: object())
    monkeypatch.setattr(server, "_persistence_for", lambda _db: contextlib.nullcontext(persistence))
    monkeypatch.setattr(server, "_resumable_stored_cwd", lambda cwd, home: cwd)
    monkeypatch.setattr(server.threading, "Thread", _ImmediateThread)
    monkeypatch.setattr(
        server.git_probe,
        "branch",
        lambda cwd: events.append(("probe", cwd)) or "feature/session-branch",
    )
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda _cwd: "/repo")


def test_session_row_summary_enriches_missing_git_branch(monkeypatch, tmp_path):
    """_session_row_summary triggers lazy git probe enrichment when tip_row lacks git metadata.

    The first call schedules the probe and persists the fields (claim -> probe -> publish);
    the current summary still returns None for git_branch (the design picks it up on the
    next call, when session.list re-reads the persisted row).
    """
    events = []
    _enrich_env(monkeypatch, events, str(tmp_path / "myrepo"))

    tip_row = {
        "id": "test-branch-session",
        "cwd": str(tmp_path / "myrepo"),
        "git_branch": None,
        "git_repo_root": None,
    }
    row = {
        "id": "test-branch-session",
        "title": "Test session",
        "cwd": str(tmp_path / "myrepo"),
        "profile_home": str(tmp_path),
    }

    result = server._session_row_summary(row, tip_row=tip_row, persistence=None)

    # First call: enrichment scheduled, but the current summary still shows None.
    assert result["git_branch"] is None
    # The enrichment claimed a generation, probed git, and persisted the metadata.
    assert events == [
        ("claim", "test-branch-session", str(tmp_path / "myrepo")),
        ("probe", str(tmp_path / "myrepo")),
        ("publish", "test-branch-session", str(tmp_path / "myrepo"), 17,
         "feature/session-branch", "/repo"),
    ]


def test_session_row_summary_keeps_existing_git_branch(monkeypatch):
    """_session_row_summary preserves already-populated git_branch (no enrichment needed)."""
    events = []
    _enrich_env(monkeypatch, events, "/some/path")

    tip_row = {
        "id": "existing-session",
        "cwd": "/some/path",
        "git_branch": "existing/branch",
        "git_repo_root": "/some/repo",
    }
    row = {
        "id": "existing-session",
        "title": "Existing session",
        "cwd": "/some/path",
    }

    result = server._session_row_summary(row, tip_row=tip_row, persistence=None)

    # Should preserve existing values, not overwrite
    assert result["git_branch"] == "existing/branch", (
        f"Expected existing git_branch preserved, got: {result['git_branch']!r}"
    )
    assert result["git_repo_root"] == "/some/repo", (
        f"Expected existing git_repo_root preserved, got: {result['git_repo_root']!r}"
    )
    # No enrichment when the tip row already has git metadata.
    assert events == []
