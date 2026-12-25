"""Legacy session.list projects the stored tip and lazily fills missing Git metadata."""

from contextlib import closing
from types import SimpleNamespace

import pytest

from persistence_assembly import open_persistence, open_persistence_reader, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tui_gateway import server


def _list(**params):
    reply = server.handle_request({"id": "list", "method": "session.list", "params": params})
    assert "result" in reply, reply
    return reply["result"]["sessions"]


@pytest.fixture
def store(tmp_path, monkeypatch):
    with closing(open_persistence(profile_scope(home=tmp_path / "launch"))) as db:
        monkeypatch.setattr(server, "_get_db", lambda: db)
        yield db


@pytest.fixture
def probes(monkeypatch, tmp_path):
    paths = []
    thread = server.threading.Thread

    def immediate_git_thread(*args, **kwargs):
        if kwargs.get("name") == "git-meta":
            return SimpleNamespace(start=kwargs["target"])
        return thread(*args, **kwargs)

    monkeypatch.setattr(server.threading, "Thread", immediate_git_thread)
    monkeypatch.setattr(server.git_probe, "branch", lambda cwd: paths.append(cwd) or "topic")
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda cwd: str(tmp_path))
    return paths


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("by_title", [False, True])
def test_list_enriches_only_the_missing_tip(store, probes, tmp_path, stored, by_title):
    cwd = str(tmp_path / "worktree")
    seed_session(store, "root", "cli", title="Original", cwd=str(tmp_path))
    seed_messages(store, "root", {"role": "user", "content": "before"})
    store.sessions.end("root", "compression")
    seed_session(store, "tip", "cli", parent_session_id="root", cwd=cwd)
    seed_messages(store, "tip", {"role": "user", "content": "after"})
    store.sessions.touch_activity("tip")
    if stored:
        store.sessions.update_cwd("tip", cwd, "saved", str(tmp_path))
    params = {"title": "Original"} if by_title else {}
    first, = _list(**params)
    second, = _list(**params)
    assert first.get("git_branch") == ("saved" if stored else None)
    assert second.get("git_branch") == ("saved" if stored else "topic")
    assert second["git_repo_root"] == str(tmp_path)
    assert probes == ([] if stored else [cwd])
    assert store.sessions.get("root").git_metadata_generation == 0
    tip = store.sessions.get("tip")
    assert tip.git_metadata_generation == 1
    assert tip.git_branch == second["git_branch"]
    for row in (first, second):
        assert row["cwd"] == cwd
        assert row["source"] == "cli"
        assert row["message_count"] == tip.message_count
        if by_title:
            assert (row["id"], row["resolved_id"]) == ("root", "tip")
            assert row["live_message_count"] == store.messages.display_count("tip")
            assert row["last_activity_at"] == tip.last_activity_at
        else:
            assert (row["id"], row["_lineage_root_id"]) == ("tip", "root")
            assert "live_message_count" not in row


def test_list_respects_profile_and_inflight_cwd_generation(store, probes, tmp_path, monkeypatch):
    other = tmp_path / "profiles" / "other"
    other.mkdir(parents=True)
    monkeypatch.setattr(server, "_profile_home", lambda name: other if name == "other" else None)
    cwd = str(tmp_path / "project")
    with closing(open_persistence(profile_scope(home=other))) as foreign:
        for db in (store, foreign):
            seed_session(db, "same", "cli", cwd=cwd)
            seed_messages(db, "same", {"role": "user", "content": "hello"})
        assert _list(profile="other")[0]["id"] == "same"
        assert not probes
        assert foreign.sessions.get("same").git_metadata_generation == 0
        assert store.sessions.get("same").git_metadata_generation == 0

    generation = store.sessions.update_cwd("same", cwd)

    def move_during_probe(path):
        probes.append(path)
        store.sessions.update_cwd("same", str(tmp_path / "new"), "current", str(tmp_path))
        return "stale"

    monkeypatch.setattr(server.git_probe, "branch", move_during_probe)
    assert _list()[0].get("git_branch") is None
    assert _list()[0].get("git_branch") == "current"
    assert probes == [cwd]
    assert store.sessions.get("same").git_metadata_generation == generation + 1


@pytest.mark.parametrize("move_back", [False, True])
def test_list_preserves_writer_at_first_git_write(store, probes, tmp_path, monkeypatch, move_back):
    cwd, new = str(tmp_path / "old"), str(tmp_path / "new")
    seed_session(store, "race", "cli", cwd=cwd)
    seed_messages(store, "race", {"role": "user", "content": "hello"})
    assert store.sessions.get("race").git_metadata_generation == 0
    holder = raw_holder(store)
    execute_write = holder._execute_write
    completed = []

    def interleave(*args, **kwargs):
        if not probes:
            return execute_write(*args, **kwargs)
        # After the worker's last read, just before its BEGIN IMMEDIATE.
        monkeypatch.setattr(holder, "_execute_write", execute_write)
        generation = store.sessions.update_cwd("race", new, "current", new)
        if move_back:
            generation = store.sessions.update_cwd("race", cwd, "current", cwd)
        result = execute_write(*args, **kwargs)
        completed.append(generation)
        return result

    monkeypatch.setattr(holder, "_execute_write", interleave)
    assert _list()[0]["cwd"] == cwd
    assert probes == [cwd]
    assert completed == [2 if move_back else 1]
    with open_persistence_reader(store.scope.profile_dir) as reader:
        row = reader.sessions.get("race")
    expected = cwd if move_back else new
    assert (row.cwd, row.git_metadata_generation, row.git_branch, row.git_repo_root) == (
        expected, completed[0], "current", expected)


def test_list_does_not_reprobe_or_rewrite_non_repo_rows(store, probes, tmp_path, monkeypatch):
    cwd = str(tmp_path / "not-git")
    monkeypatch.setattr(server.git_probe, "branch", lambda path: probes.append(path) or "")
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda path: "")
    for key in ("one", "two"):
        seed_session(store, key, "cli", cwd=cwd)
        seed_messages(store, key, {"role": "user", "content": "hello"})
    assert len(_list()) == len(_list()) == 2
    assert probes == [cwd]
    assert all(store.sessions.get(key).git_metadata_generation == 0 for key in ("one", "two"))
