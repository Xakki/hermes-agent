"""Defaults for native user interaction and the clarify wait."""

INTERACTION_DEFAULTS = {
    "clarify_timeout_policy": "none",
    "next_action_enabled": False,
    "show_countdown": True,
    "menu": [],
}

# Max seconds any surface (CLI, TUI/Desktop, messaging gateway) blocks an agent awaiting a
# clarify-tool reply; then it unblocks with "[user did not respond within Xm]". 0 or less =
# unlimited. Resolved by approval/clarify_gateway.py::resolve_clarify_timeout (a legacy
# top-level ``clarify.timeout`` still wins when explicitly set).
# 90s: an unanswered question must not hold the turn (and the chat) for long. A user who
# writes anything instead of answering cancels the question at once and their message runs.
CLARIFY_TIMEOUT_DEFAULT = 90
