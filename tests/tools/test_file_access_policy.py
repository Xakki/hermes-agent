"""Synthetic project and isolated profile only."""
import json

import pytest
from hermes_constants import get_hermes_home
from tools.builtin.files import tool as tools


def configure(policy):
    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(json.dumps({"security": {"file_access": policy}}))


def test_read_override_is_local(tmp_path):
    from agent.file_safety import get_read_block_error
    project = tmp_path / ".env"
    project.write_text("synthetic fixture")
    assert "error" in json.loads(tools.read_file_tool(str(project)))
    configure({"read_file": {"deny": []}})
    assert "error" not in json.loads(tools.read_file_tool(str(project)))
    assert get_read_block_error(str(project))
    assert "error" in json.loads(tools.search_tool("fixture", path=str(project)))
    assert "error" in json.loads(tools.read_file_tool(str(get_hermes_home() / ".env")))


@pytest.mark.parametrize("bad", [None, [], {"all": {"allow": []}}, {"typo": {}},
                                  {"patch": {"deny": [1]}}, {"read_file": {"allow": ["../x"]}}])
def test_invalid_policy_blocks_every_tool(tmp_path, bad):
    configure(bad)
    path = tmp_path / "sample.txt"
    assert "error" in json.loads(tools.write_file_tool(str(path), "fixture"))
    assert not path.exists()


def test_all_patch_paths_checked_before_edit(tmp_path):
    configure({"patch": {"deny": ["blocked*"]}})
    first = tmp_path / "first"
    blocked = tmp_path / "blocked"
    patch = f"*** Begin Patch\n*** Add File: {first}\n+fixture\n*** Move File: {first} -> {blocked}\n*** End Patch"
    assert "file_access" in tools.patch_tool(patch=patch)
    assert not first.exists()
    assert "file_access" in tools.patch_tool(path=str(blocked), old_string="a", new_string="b")


def test_search_filters_before_content(tmp_path, monkeypatch):
    configure({"all": {"deny": ["blocked*"]}, "search_files": {"deny": ["*.log"], "allow": ["*.txt"]}})
    tmp_path = tmp_path / "project"
    tmp_path.mkdir()
    for name in ("visible.txt", "blocked.txt", "other.log"):
        (tmp_path / name).write_text("needle")
    ops = tools._get_file_ops("default")
    original = ops.searcher._run_search_pipeline
    calls = []

    def observe(parts, *args, **kwargs):
        calls.append(parts[parts.index("--") + 1:])
        return original(parts, *args, **kwargs)

    monkeypatch.setattr(ops.searcher, "_run_search_pipeline", observe)
    monkeypatch.setattr(ops, "hidden_match_counts", lambda *a: pytest.fail("unfiltered probe"))
    result = json.loads(tools.search_tool("needle", path=str(tmp_path)))
    assert result.get("total_count") == 1, result
    assert len(calls) == 1 and len(calls[0]) == 1 and "visible.txt" in calls[0][0]


def test_workspace_segments_and_aliases(tmp_path, monkeypatch):
    from tools.file_access import load_policy
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "docs"
    root.mkdir()
    outside = tmp_path / "other.txt"
    outside.write_text("fixture")
    (root / "alias.txt").symlink_to(outside)
    (tmp_path / "alias.txt").symlink_to(root / "ok.txt")
    configure({"read_file": {"deny": ["docs/*/secret.txt", "other.txt", "./alias.txt", "other/**"]}})
    access = load_policy("read_file", "default")
    assert access is not None
    assert not access.refusal("docs/ok.txt")
    assert not access.refusal("docs/a/b/secret.txt")
    assert access.refusal("docs/a/secret.txt")
    assert access.refusal("docs/alias.txt")
    assert access.refusal("alias.txt")
    assert access.refusal("other/docs/ok.txt")


def test_managed_deny_survives_user_override(tmp_path, monkeypatch):
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    (managed / "config.yaml").write_text('security: {file_access: {all: {deny: [restricted]}}}')
    configure({"all": {"deny": []}, "write_file": {"allow": ["*"]}})
    path = tmp_path / "restricted"
    assert "file_access" in tools.write_file_tool(str(path), "fixture")
    assert not path.exists()
    (managed / "config.yaml").write_text("security: [broken")
    assert "file_access" in tools.write_file_tool(str(tmp_path / "next"), "fixture")


def test_synthetic_env_search_masks_and_preserves_read_default(tmp_path):
    path = tmp_path / ".env"
    value = "sk-" + "x" * 44
    path.write_text("OPENAI_API_KEY=" + value)
    configure({"search_files": {"deny": []}})
    result = tools.search_tool("OPENAI_API_KEY", path=str(path))
    assert json.loads(result).get("total_count") == 1, result
    assert value not in result
    assert "error" in json.loads(tools.read_file_tool(str(path)))


def test_broken_yaml_does_not_restore_permissive_previous_policy(tmp_path):
    path = tmp_path / "fixture.txt"
    path.write_text("synthetic")
    configure({"read_file": {"deny": []}})
    assert "error" not in json.loads(tools.read_file_tool(str(path)))
    (get_hermes_home() / "config.yaml").write_text("security: [broken")
    assert "file_access" in tools.read_file_tool(str(path))


def test_anchored_patterns_and_deny_precedence(tmp_path, monkeypatch):
    from tools.file_access import load_policy
    monkeypatch.setattr("tools.file_access._expand_tilde", lambda path: str(tmp_path))
    configure({"all": {"deny": ["~/private/**", str(tmp_path / "absolute")]},
               "patch": {"allow": ["*"]}, "write_file": {"deny": ["*"]}})
    policy = load_policy("patch", "default")
    assert policy is not None
    assert policy.refusal(str(tmp_path / "private" / "item"))
    assert policy.refusal(str(tmp_path / "absolute"))
    assert not policy.refusal(str(tmp_path / "more" / "absolute"))
    assert "file_access" in tools.write_file_tool(str(tmp_path / "new"), "fixture")


@pytest.mark.parametrize("mode", ["count", "files_only", "content"])
def test_search_output_modes(tmp_path, mode):
    configure({"search_files": {"deny": ["excluded.txt"]}})
    for name in ("included.txt", "excluded.txt", "other.log"):
        (tmp_path / name).write_text("probe")
    result = tools.search_tool("probe", path=str(tmp_path), file_glob="*.txt", output_mode=mode)
    assert "included.txt" in result and "excluded.txt" not in result and "other.log" not in result
    assert json.loads(result)["total_count"] == 1


@pytest.fixture
def panel(monkeypatch):
    from tools.file_approval import bind_panel, release_panel
    monkeypatch.setattr("approval.context._no_user_can_answer", lambda: False)
    state = {"answer": "deny", "calls": []}

    def callback(command, description, **options):
        state["calls"].append((command, description, options))
        if "during" in state:
            state["during"]()
        return state["answer"]

    token = bind_panel(callback)
    try:
        yield state
    finally:
        release_panel(token)


@pytest.mark.parametrize("answer", ["deny", "timeout", "session", "always", "cancelled"])
def test_ask_requires_once_before_read(tmp_path, panel, answer, monkeypatch):
    configure({"all": {"ask": ["*"]}, "read_file": {"allow": ["*"]}})
    path = tmp_path / "sample.txt"
    path.write_text("private payload")
    panel["answer"] = answer
    monkeypatch.setattr(tools._get_file_ops(), "read_file", lambda *a: pytest.fail("premature read"))
    assert "error" in json.loads(tools.read_file_tool(str(path)))
    [(command, description, options)] = panel["calls"]
    assert "read_file" in command and str(path) in command
    assert "private payload" not in command + description
    assert not options["allow_permanent"] and not options["allow_session"]


def test_ask_write_once_and_exemption(tmp_path, panel):
    configure({"write_file": {"ask": ["*"], "deny": ["safe"], "allow": ["safe"]}})
    path = tmp_path / "new"
    assert "error" in json.loads(tools.write_file_tool(str(path), "private payload"))
    assert not path.exists()
    panel["answer"] = "once"
    tools.write_file_tool(str(path), "private payload")
    assert path.read_text() == "private payload"
    tools.write_file_tool(str(tmp_path / "safe"), "ok")
    assert (tmp_path / "safe").read_text() == "ok"
    assert len(panel["calls"]) == 2 and "private payload" not in str(panel["calls"])


def test_ask_patch_binds_all_endpoints(tmp_path, panel):
    configure({"patch": {"ask": ["destination"]}})
    source, dest, add = (tmp_path / name for name in ("source", "destination", "extra"))
    source.write_text("fixture")
    patch = f"*** Begin Patch\n*** Add File: {add}\n+payload\n*** Move File: {source} -> {dest}\n*** End Patch"
    assert "error" in json.loads(tools.patch_tool(patch=patch))
    [(command, _, _)] = panel["calls"]
    assert all(str(path) in command for path in (source, dest, add)) and "payload" not in command
    assert not dest.exists() and not add.exists() and source.read_text() == "fixture"


def test_ask_rechecks_alias(tmp_path, panel):
    configure({"read_file": {"ask": ["alias"]}})
    one, two, alias = (tmp_path / name for name in ("one", "two", "alias"))
    one.write_text("first")
    two.write_text("second")
    alias.symlink_to(one)
    def swap():
        alias.rename(tmp_path / "previous")
        alias.symlink_to(two)
    panel.update(answer="once", during=swap)
    assert "error" in json.loads(tools.read_file_tool(str(alias)))
    assert str(one) in panel["calls"][0][0]


def test_search_single_human_decision(tmp_path, panel, monkeypatch):
    configure({"search_files": {"ask": ["one"], "deny": ["hidden"]}})
    tmp_path = tmp_path / "project"
    tmp_path.mkdir()
    for name in ("one", "two", "hidden"):
        (tmp_path / name).write_text("needle")
    ops = tools._get_file_ops()
    original = ops.searcher._run_search_pipeline
    monkeypatch.setattr(ops.searcher, "_run_search_pipeline", lambda *a, **k: pytest.fail("premature search"))
    assert "error" in json.loads(tools.search_tool("needle", path=str(tmp_path)))
    [(command, _, _)] = panel["calls"]
    assert "one" in command and "two" in command and "hidden" not in command and "needle" not in command
    monkeypatch.setattr(ops.searcher, "_run_search_pipeline", original)
    panel["answer"] = "once"
    assert json.loads(tools.search_tool("needle", path=str(tmp_path)))["total_count"] == 2
    assert len(panel["calls"]) == 2


def test_no_panel_never_uses_worker_auto_approval(tmp_path, monkeypatch):
    from agent.subagents.config import _subagent_auto_approve
    monkeypatch.setattr("tools.terminal_tool._get_approval_callback", lambda: _subagent_auto_approve)
    configure({"write_file": {"ask": ["*"]}})
    path = tmp_path / "new"
    assert "error" in json.loads(tools.write_file_tool(str(path), "fixture"))
    assert not path.exists()


def test_worker_context_inherits_human_panel(tmp_path, panel):
    import contextvars
    from concurrent.futures import ThreadPoolExecutor
    from agent.subagents.config import _subagent_auto_approve
    from tools.terminal_tool import set_approval_callback
    configure({"read_file": {"ask": ["*"]}})
    path = tmp_path / "sample.txt"
    path.write_text("fixture")
    with ThreadPoolExecutor(1, initializer=set_approval_callback, initargs=(_subagent_auto_approve,)) as executor:
        result = executor.submit(contextvars.copy_context().run, tools.read_file_tool, str(path)).result()
    assert "error" in json.loads(result) and len(panel["calls"]) == 1


def test_detached_gateway_lease_native_queue(tmp_path):
    from approval import context, gate, notify_lease
    key = "file-access-test-child"
    token = context.set_current_session_key(key)
    calls = []
    path = tmp_path / "sample.txt"
    path.write_text("fixture")
    configure({"read_file": {"ask": ["*"]}})

    def foreground(data):
        pytest.fail("must use child transport")

    def background(data):
        calls.append(data)
        gate.resolve_gateway_approval(key, "once", request_id=data["request_id"])

    foreground.background_notify = background
    gate.register_gateway_notify(key, foreground)
    lease = notify_lease.acquire(key)
    gate.unregister_gateway_notify(key)
    try:
        result = notify_lease.run(lease, lambda: tools.read_file_tool(str(path)))
        assert "fixture" in result and len(calls) == 1
        assert not calls[0]["allow_session"] and not calls[0]["allow_permanent"]
        assert "fixture" not in calls[0]["command"]
    finally:
        lease.release()
        context.reset_current_session_key(token)


def test_managed_ask_and_deny_win(tmp_path, panel, monkeypatch):
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    rules = {"write_file": {"ask": ["*"], "deny": ["restricted"]}}
    (managed / "config.yaml").write_text(json.dumps({"security": {"file_access": rules}}))
    configure({"write_file": {"allow": ["*"]}})
    assert "error" in json.loads(tools.write_file_tool(str(tmp_path / "restricted"), "sample"))
    assert not panel["calls"]
    assert "error" in json.loads(tools.write_file_tool(str(tmp_path / "other"), "sample"))
    assert len(panel["calls"]) == 1


def test_search_oversize_prompt_never_scans(tmp_path, panel, monkeypatch):
    configure({"search_files": {"ask": ["*"]}})
    root = tmp_path / "project"
    root.mkdir()
    for i in range(33):
        (root / str(i)).write_text("probe")
    ops = tools._get_file_ops()
    monkeypatch.setattr(ops.searcher, "_run_search_pipeline", lambda *a, **k: pytest.fail("unapproved scan"))
    assert "too large" in tools.search_tool("probe", path=str(root))
    assert not panel["calls"]


def test_policy_changed_while_waiting(tmp_path, panel):
    configure({"write_file": {"ask": ["*"]}})
    panel.update(answer="once", during=lambda: configure({"all": {"deny": ["*"]}}))
    path = tmp_path / "sample.txt"
    assert "error" in json.loads(tools.write_file_tool(str(path), "sample"))
    assert not path.exists()


def test_ask_rechecks_file_identity(tmp_path, panel):
    configure({"read_file": {"ask": ["*"]}})
    path = tmp_path / "sample.txt"
    path.write_text("first")

    def swap():
        path.rename(tmp_path / "previous")
        path.write_text("replacement")

    panel.update(answer="once", during=swap)
    assert "error" in json.loads(tools.read_file_tool(str(path)))


@pytest.mark.parametrize(("ask", "answer", "allowed"), [
    (False, None, True), (False, "deny", True), (True, None, False),
    (True, "once", True), (True, "deny", False),
])
def test_cli_turn_native_file_panel(tmp_path, monkeypatch, ask, answer, allowed):
    import threading
    from types import SimpleNamespace
    import cli
    from tools.terminal_tool import _get_approval_callback

    monkeypatch.setattr("approval.context._no_user_can_answer", lambda: False)
    if ask:
        configure({"read_file": {"ask": ["*"]}})
    path = tmp_path / "sample.txt"
    path.write_text("turn fixture")
    app = cli.HermesCLI.__new__(cli.HermesCLI)
    app.session_id = "file-policy-turn"
    app.conversation_history = [{"role": "user", "content": "read"}]
    app._flush_credit_notices = lambda: None
    app._approval_lock = threading.Lock()
    app._ring_bell = lambda prompt=False, context="", detail="": None
    app._paint_now = lambda: None
    app._persist_prompt_summary = lambda icon, label, detail, outcome: None
    prompts = []
    results = []

    def poll(response_queue, deadline_attr, *, refresh=1.0, paint=None, settled=None):
        prompts.append(app._approval_state)
        return answer

    def run_conversation(**kwargs):
        results.append(json.loads(tools.read_file_tool(str(path), task_id=app.session_id)))
        return {"final_response": "done"}

    app._poll_modal_queue = poll
    if answer is None:
        monkeypatch.setattr(cli, "set_approval_callback", lambda callback: None)
    app.agent = SimpleNamespace(run_conversation=run_conversation)
    turn = cli._ChatTurn()
    app._chat_run_agent(turn, "read")
    assert turn.result == {"final_response": "done"}
    assert _get_approval_callback() is None
    assert ("turn fixture" in results[0].get("content", "")) is allowed
    if ask and answer is not None:
        [prompt] = prompts
        assert prompt["choices"][:2] == ["once", "deny"]
        assert not {"session", "always"}.intersection(prompt["choices"])
        assert str(path) in prompt["command"]
    else:
        assert not prompts


def test_unrelated_policy_keeps_standard_search(tmp_path, monkeypatch):
    configure({"write_file": {"ask": ["*"]}, "patch": {"deny": ["*"]}})
    root = tmp_path / "project"
    root.mkdir()
    (root / "example.txt").write_text("needle")
    ops = tools._get_file_ops()
    monkeypatch.setattr(ops.searcher, "search_admitted", lambda *a, **k: pytest.fail("unexpected scoped search"))
    result = json.loads(tools.search_tool("needle", path=str(root)))
    assert result.get("total_count") == 1, result
