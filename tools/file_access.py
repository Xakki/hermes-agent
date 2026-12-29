"""Per-invocation file tool policy. Never alter other file safety consumers."""
import contextlib
from dataclasses import dataclass
from fnmatch import fnmatchcase
import os
from pathlib import Path

from agent import file_safety
from agent.file_safety import deny_key, get_nt_namespace_error, get_read_block_error, is_project_env_basename
from hermes_cli import config_backend, config_effective, managed_scope
from terminal_backends.workspace_paths import _expand_tilde, _host_text, _resolve_base_dir
from tools import file_approval

_TOOLS = {"read_file", "search_files", "write_file", "patch"}
_INVALID = "Access denied: invalid or unavailable security.file_access policy."
_DENIED = "Access denied by security.file_access."


def _patterns(values):
    if not isinstance(values, list):
        raise ValueError
    for value in values:
        if (type(value) is not str or not value.strip() or value != value.strip()
                or "\x00" in value or "\\" in value or "//" in value
                or value.startswith("~") and not value.startswith("~/")):
            raise ValueError
        for segment in value.removeprefix("~/").removeprefix("/").removeprefix("./").split("/"):
            if segment in ("", ".", "..") or ("**" in segment and segment != "**"):
                raise ValueError
    return tuple(values)


def _parse(config):
    security = config.get("security", {})
    if not isinstance(security, dict):
        raise ValueError
    section = security.get("file_access", {})
    if not isinstance(section, dict) or section.keys() - (_TOOLS | {"all"}):
        raise ValueError
    parsed = {}
    for key, rules in section.items():
        fields = {"deny", "ask"} if key == "all" else {"allow", "deny", "ask"}
        if not isinstance(rules, dict) or rules.keys() - fields:
            raise ValueError
        parsed[key] = {field: _patterns(values) for field, values in rules.items()}
    return parsed


def _matches(pattern, path, root):
    if "/" not in pattern:
        return fnmatchcase(path.name, pattern)
    if pattern.startswith("~/"):
        root, pattern = Path(_expand_tilde("~")), pattern[2:]
    elif pattern.startswith("/"):
        root, pattern = Path(path.anchor), pattern[1:]
    if not path.is_relative_to(root):
        return False
    parts = path.relative_to(root).parts
    # Reachable segment offsets avoid exponential backtracking on repeated **.
    offsets = {0}
    for segment in pattern.removeprefix("./").split("/"):
        if not offsets:
            return False
        if segment == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {i + 1 for i in offsets if i < len(parts) and fnmatchcase(parts[i], segment)}
    return len(parts) in offsets


@dataclass(frozen=True)
class Policy:
    root: Path
    tool: str
    task_id: str
    deny: tuple[str, ...]
    ask: tuple[str, ...]
    local_deny: tuple[str, ...]
    local_ask: tuple[str, ...]
    allow: tuple[str, ...]
    project_env: bool

    def candidate(self, raw):
        return self.root / _host_text(raw, False, self.task_id)

    def _paths(self, raw):
        candidate = self.candidate(raw)
        return Path(os.path.normpath(candidate)), candidate.resolve()

    def _matches_any(self, patterns, path):
        return any(_matches(deny_key(p), Path(deny_key(path)), Path(deny_key(self.root))) for p in patterns)

    def _exempt(self, path):
        return any(_matches(p, path, self.root) for p in self.allow)

    def refusal(self, raw):
        if get_nt_namespace_error(raw):
            return _DENIED
        for path in set(self._paths(raw)):
            if get_read_block_error(str(path), project_env=False) or self._matches_any(self.deny, path):
                return _DENIED
            if not self._exempt(path) and (self._matches_any(self.local_deny, path)
                                           or self.project_env and is_project_env_basename(path.name)):
                return _DENIED
        return None

    def _needs_human(self, raw):
        return any(self._matches_any(self.ask, path) or
                   (self._matches_any(self.local_ask, path) and not self._exempt(path))
                   for path in set(self._paths(raw)))

    def _snapshot(self, paths):
        targets = []
        identities = []
        for raw in paths:
            lexical, resolved = self._paths(raw)
            if self.refusal(raw):
                raise ValueError
            targets.append([str(lexical)] if lexical == resolved else [str(lexical), str(resolved)])
            try:
                info = resolved.stat()
            except FileNotFoundError:
                identities.append(None)
            else:
                identities.append((info.st_dev, info.st_ino, info.st_mode))
        return targets, identities

    def approve(self, paths, operation, *, trigger=()):
        """One human decision over a fixed set; never cache or widen the grant."""
        if not (self.ask or self.local_ask):
            return None
        with contextlib.suppress(Exception):
            if not any(self._needs_human(raw) for raw in (*trigger, *paths)):
                return None
            targets, identities = self._snapshot(paths)
            if not targets:
                return _DENIED
            if refusal := file_approval.request_once(operation, targets):
                return refusal
            if load_policy(self.tool, self.task_id) != self or self._snapshot(paths) != (targets, identities):
                return "security.file_access: policy or target changed during approval."
            return None
        return _INVALID


def load_policy(tool, task_id):
    with contextlib.suppress(config_backend.ConfigBackendUnavailable, Exception):
        rules = _parse(config_effective.load_policy_config())
        common = rules.get("all", {})
        local = rules.get(tool, {})
        if not common and not local:
            return None
        # Keep administrator rules outside user exemptions even when they are
        # pinned at a tool leaf rather than at all.deny or all.ask.
        managed = _parse(managed_scope.apply_managed_overlay({}, strict=True)).get(tool, {})
        root = _resolve_base_dir(task_id)
        if not isinstance(root, Path):
            raise ValueError  # a remote namespace cannot be realpath-checked here
        return Policy(root, tool, task_id, common.get("deny", ()) + managed.get("deny", ()),
                      common.get("ask", ()) + managed.get("ask", ()), local.get("deny", ()),
                      local.get("ask", ()), local.get("allow", ()),
                      tool in {"read_file", "search_files"} and "deny" not in local)
    # Never pass parser diagnostics (which can include YAML values) to the model.
    raise ValueError(_INVALID) from None


def edit_refusal(tool, paths, task_id, *, operation=None):
    try:
        policy = load_policy(tool, task_id)
        if policy:
            if not paths or any(policy.refusal(path) for path in paths):
                return _DENIED
            if operation:
                for path in paths:
                    if error := file_safety.get_write_denied_error(str(policy.candidate(path).resolve())):
                        return error
                return policy.approve(paths, operation)
    except (OSError, ValueError, RuntimeError):
        return _INVALID
    return None
