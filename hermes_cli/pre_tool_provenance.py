"""Private evidence for a tool call's original policy dispatch; never a grant."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
import hashlib
import json


class PreToolState(Enum):
    CLEAR = "clear"
    HUMAN_ESCROW = "human_escrow"
    VETO = "veto"
    INCOMPLETE = "incomplete"


@dataclass
class HookDelivery:
    tool: str
    call_id: str
    turn_id: str
    started: bool = False
    complete: bool = False

    def matches(self, tool, call_id, turn_id):
        return bool(self.call_id and self.turn_id) and (self.tool, self.call_id, self.turn_id) == (tool, call_id, turn_id)


tracked_delivery: ContextVar[HookDelivery | None] = ContextVar("pre_tool_hook_delivery", default=None)


def args_fingerprint(args: dict) -> str | None:
    try:
        raw = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class PreToolEvidence:
    state: PreToolState
    tool: str
    session_id: str
    turn_id: str
    call_id: str
    args_digest: str | None
    args_changed: bool = False

    def matches(self, tool, args, *, session_id, turn_id, call_id):
        return (bool(self.args_digest and session_id and turn_id and call_id)
                and (self.tool, self.session_id, self.turn_id, self.call_id) == (tool, session_id, turn_id, call_id)
                and args_fingerprint(args) == self.args_digest)


original_pre_tool: ContextVar[PreToolEvidence | None] = ContextVar("original_pre_tool", default=None)
terminal_pre_tool: ContextVar[PreToolEvidence | None] = ContextVar("terminal_pre_tool", default=None)


@contextmanager
def pre_tool_scope(evidence: PreToolEvidence | None):
    token = original_pre_tool.set(evidence)
    try:
        yield
    finally:
        original_pre_tool.reset(token)


@contextmanager
def terminal_pre_tool_scope(evidence: PreToolEvidence | None):
    token = terminal_pre_tool.set(evidence)
    try:
        yield
    finally:
        terminal_pre_tool.reset(token)
