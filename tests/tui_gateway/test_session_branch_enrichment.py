"""Regression test: _session_row_summary enriches git_branch when missing on first render."""

from __future__ import annotations

import contextlib
import types

from tui_gateway import server
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session


class _ImmediateThread:
    """Mock threading.Thread that runs target immediately (for test determinism)."""

    def __init__(self, *, target, **_kwargs):
        self._target = target

    def start(self):
        self._target()


def _make_persistence_with_row(db, key, cwd, git_branch=None, git_repo_root=None):
    """Seed a session row with specified git metadata."""
    from persistence.conversation.sessions import SessionRecord
    row = SessionRecord(
        id=key,
        title="Test session",
        cwd=cwd,
        git_branch=git_branch,
        git_repo_root=git_repo_root,
        source="desktop",
    )
    db.session_add(row)
    return row


def test_session_row_summary_enriches_missing_git_branch(monkeypatch, tmp_path):
    """_session_row_summary triggers git probe when tip_row lacks git_branch/git_repo_root.

    This ensures that rows persisted before the enrichment probe ran, or rows on first
    resume before the daemon thread completes, still get their git fields populated
    for the session list UI.
    """
    db = open_persistence(tmp_path)
    seed_session(db, "test-branch-session", "desktop", model="test-model", cwd=str(tmp_path / "myrepo"))
    repo = tmp_path / "myrepo"
    repo.mkdir()

    # Seed without git_branch so enrichment must occur
    _make_persistence_with_row(db, "test-branch-session", str(repo), git_branch=None, git_repo_root=None)

    # Monkeypatch Thread to immediate execution
    monkeypatch.setattr(server.threading, "Thread", _ImmediateThread)

    # Monkeypatch git_probe to return real values
    monkeypatch.setattr(server.git_probe, "branch", lambda cwd: "feature/session-branch")
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda cwd: str(repo))

    # Build a mock tip_row without git metadata (simulates first-render state)
    tip_row = {
        "id": "test-branch-session",
        "cwd": str(repo),
        "git_branch": None,
        "git_repo_root": None,
    }

    # Build a row dict as _session_row_summary would receive it
    row = {
        "id": "test-branch-session",
        "title": "Test session",
        "cwd": str(repo),
        "profile_home": str(tmp_path),
    }

    # Call _session_row_summary (this is the function under test)
    from tui_gateway.methods_session import _session_row_summary
    result = _session_row_summary(row, tip_row=tip_row, persistence=None)

    # The function should have triggered enrichment and the result should now have git_branch
    assert result["git_branch"] == "feature/session-branch", (
        f"Expected git_branch to be populated by enrichment, got: {result['git_branch']!r}"
    )
    assert result["git_repo_root"] == str(repo), (
        f"Expected git_repo_root to be populated, got: {result['git_repo_root']!r}"
    )

    db.close()


def test_session_row_summary_keeps_existing_git_branch(monkeypatch):
    """_session_row_summary preserves already-populated git_branch (no enrichment needed)."""
    from tui_gateway.methods_session import _session_row_summary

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

    result = _session_row_summary(row, tip_row=tip_row, persistence=None)

    # Should preserve existing values, not overwrite
    assert result["git_branch"] == "existing/branch", (
        f"Expected existing git_branch preserved, got: {result['git_branch']!r}"
    )
    assert result["git_repo_root"] == "/some/repo", (
        f"Expected existing git_repo_root preserved, got: {result['git_repo_root']!r}"
    )
