"""The process-wide change watcher can first import member activity during test teardown."""

import threading

from tests.conftest import _reset_hosted_room_task_progress
from tests.held_import import held_import


def test_progress_teardown_waits_for_import_and_clears_under_lock():
    lock = threading.Lock()

    class Progress(dict):
        def clear(self):
            assert lock.locked()
            super().clear()

    progress = Progress({("owner", "room", "task"): {"generation": 2}})
    reset = _reset_hosted_room_task_progress.__wrapped__()
    next(reset)
    with held_import("tui_gateway.hosted_room_member_activity", _progress_lock=lock, _progress=progress) as held:
        held.run_during_import(lambda: next(reset, None))

    assert progress == {}
    assert not lock.locked()
