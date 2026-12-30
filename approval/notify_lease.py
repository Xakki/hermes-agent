"""Dispatch-owned approval transport; never extends a completed turn's stream lifetime.

A background child takes a lease at dispatch (``agent.subagents.background``). Its prompts go through the
``background_notify`` the gateway turn runner published for the chat
(``gateway/run_turn_runner_approval_transport.py``), before and after the parent turn ends, so ending
the parent never withdraws or strands them (#133514). A surface that publishes none keeps main's
behaviour while a turn runs and fails closed once none does, instead of parking an approval nobody can
see.
"""
from contextvars import ContextVar
from weakref import WeakSet

from agent.delegation_context import is_delegated_child_context
from hermes_constants import hermes_home_key

_current = ContextVar("approval_notify_lease", default=None)
_leases = WeakSet()  # Guarded by approval._lock; does not keep completed workers alive.


class NotifyLease:
    def __init__(self, session_key, callback, *, canonical_only=False, local_owner=None):
        self.session_key = session_key
        self.callback = callback
        self.canonical_only = canonical_only
        self.local_owner = local_owner
        self.dispatch_home = hermes_home_key() if local_owner is not None else None
        self.active = True

    def owns_local_review(self):
        if not self.canonical_only or self.local_owner is None or hermes_home_key() != self.dispatch_home:
            return False
        authority, live, principal = self.local_owner
        return (authority.sessions.get(live.source.chat_id) is live and live.source.user_id == principal
                and live.route == self.session_key)

    def _target_locked(self):
        """The lease's own transport. A surface that published none (CLI, TUI, ACP) keeps main's
        behaviour: the session's notifier while one is registered, else nothing (fail closed).

        The lease transport is used even while the dispatching turn still runs: that turn's notifier
        projects onto its canonical execution generation, which can settle mid-send. A child prompt
        must outlive the parent, so it never borrows the parent's generation, typing or stream."""
        from approval import gate as approval
        if not self.active:
            return None
        if self.canonical_only:
            return self.callback
        return self.callback or approval._gateway_notify_cbs.get(self.session_key)

    def deliverable(self):
        """False only while the lease is live but nothing could show its prompt."""
        from approval import gate as approval
        with approval._lock:
            return not self.active or self._target_locked() is not None

    def notify(self, data):
        from approval import gate as approval
        with approval._lock:
            target = self._target_locked()
        if target is None:
            raise RuntimeError("Approval notification unavailable: background task ended or transport missing")
        target(data)

    def release(self):
        from approval import gate as approval
        with approval._lock:
            self.active = False
            self.callback = None
            _leases.discard(self)
            queue = approval._gateway_queues.get(self.session_key, [])
            for entry in list(queue):
                if entry.owner is self:
                    queue.remove(entry)
                    entry.cancelled = "background task ended"
                    entry.event.set()
            if not queue:
                approval._gateway_queues.pop(self.session_key, None)


def acquire(session_key):
    from approval import gate as approval
    with approval._lock:
        # Only a transport built to outlive its turn is kept; a turn-scoped callback is not.
        notify = approval._gateway_notify_cbs.get(session_key)
        lease = NotifyLease(session_key, getattr(notify, "background_notify", None),
                            canonical_only=getattr(notify, "canonical_background", False) is True,
                            local_owner=getattr(notify, "local_background_owner", None))
        _leases.add(lease)
        return lease


def revoke_session_locked(session_key):
    """Called by clear_session under approval._lock before waking pending waits."""
    for lease in list(_leases):
        if lease.session_key == session_key:
            lease.active = False
            lease.callback = None
            _leases.discard(lease)


def stranded_denial(session_key, is_gateway, noun, pattern_key, description):
    """The fail-closed result for a background child's request no chat can show (its dispatching
    turn ended and its surface left it no transport), else None. ``pending_approval`` there would be
    a prompt nobody can see or ``/approve``."""
    lease = current(session_key)
    if not is_gateway or lease is None or lease.deliverable():
        return None
    from approval.gate import _denied
    return _denied(
        "BLOCKED: no approval channel is available to ask the user — the gateway turn "
        f"that delivers approval prompts has ended, so this {noun} did not run "
        "and no prompt can be answered from this context. Do NOT retry or rephrase; "
        "run it from an interactive turn instead.",
        pattern_key=pattern_key, description=description, outcome="notify_failed", noun=noun)


def current(session_key):
    lease = _current.get()
    return lease if lease is not None and lease.session_key == session_key else None


def is_local_review_child(session_key):
    lease = current(session_key)
    # Once enrolled at dispatch, loss of the owner must not restore the implicit bypass.
    return is_delegated_child_context() and lease is not None and lease.canonical_only and lease.local_owner is not None


def run(lease, fn):
    token = _current.set(lease)
    try:
        return fn()
    finally:
        _current.reset(token)
        lease.release()
