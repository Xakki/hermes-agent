"""One-shot native file prompts. Never inherit a worker's automatic terminal decision."""
from contextvars import ContextVar
from dataclasses import dataclass
import json
from typing import Callable


@dataclass
class _Panel:
    callback: Callable | None


_panel: ContextVar[_Panel | None] = ContextVar("file_approval_panel", default=None)


def bind_panel(callback):
    # Delegation copies context, not thread-local state. Revoking the shared handle also
    # disconnects late children instead of delivering a prompt to a subsequent turn.
    return _panel.set(_Panel(callback))


def release_panel(token):
    panel = _panel.get()
    if panel is not None:
        panel.callback = None
    _panel.reset(token)


def request_once(operation, targets):
    from approval.context import _fire_approval_hook, _no_user_can_answer, get_current_session_key
    from approval.gate import _gateway_notify_cb
    from approval.gateway_wait import _await_gateway_decision
    from approval.prompt import prompt_dangerous_approval

    display = operation + " " + json.dumps(targets, ensure_ascii=True, separators=(",", ":"))
    if len(targets) > 32 or len(display) > 1800:
        return "security.file_access: approval target set too large. Narrow the operation."
    key = get_current_session_key()
    description = "Allow this file operation once? Paths include resolved destinations where different."
    data = dict(command=display, description=description, pattern_key="file_access",
                pattern_keys=["file_access"], allow_session=False, allow_permanent=False)
    notify = _gateway_notify_cb(key)  # includes the native detached-child notify lease
    if notify is not None:
        response = _await_gateway_decision(key, notify, data, surface="gateway", identity=display)
        if (response.get("resolved") is not True or response.get("cancelled") or response.get("notify_failed")):
            return "security.file_access: no human decision received."
        choice = response.get("choice")
    else:
        panel = _panel.get()
        callback = panel.callback if panel else None
        if panel is None or callback is None or _no_user_can_answer():
            return "security.file_access: human approval unavailable."
        hook = dict(command=display, description=description, pattern_key="file_access",
                    pattern_keys=["file_access"], session_key=key, surface="cli")
        _fire_approval_hook("pre_approval_request", **hook)
        choice = prompt_dangerous_approval(display, description, allow_session=False,
                                            allow_permanent=False, approval_callback=callback)
        _fire_approval_hook("post_approval_response", **hook, choice=choice)
        if panel.callback is None:
            return "security.file_access: approval channel closed."
    if choice != "once":
        return "security.file_access: operation denied or approval timed out."
    return None
