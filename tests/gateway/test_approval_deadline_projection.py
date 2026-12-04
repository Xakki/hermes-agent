"""The native approval deadline is replayable display metadata, not an answer."""
from threading import Event
from types import SimpleNamespace

import pytest

from approval import gateway_wait
from gateway import run
from gateway.session_events import SessionEvents
from gateway.session_pending_controls import PendingControls
from tui_gateway import server, server_requests


@pytest.mark.parametrize('mode', ['canonical', 'legacy', 'compute-host'])
def test_approval_deadline_starts_after_delivery_and_expiry_never_allows(monkeypatch, mode):
    monkeypatch.setattr(run, '_redact_approval_command', lambda text: text)
    clock = [100.0]
    monkeypatch.setattr(gateway_wait, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                            time=lambda: 1000.0 + clock[0]))
    monkeypatch.setattr(gateway_wait._ctx, '_get_approval_timeout', lambda: 5)

    class SyntheticApprovalEvent(Event):
        def wait(self, timeout=None):
            clock[0] += timeout or 0
            return self.is_set()

    monkeypatch.setattr(gateway_wait, 'threading', SimpleNamespace(Event=SyntheticApprovalEvent))
    events = SessionEvents()
    controls = PendingControls(events)
    projected, replay, before, sent = [], [], [], []

    def observe(payload):
        projected.append(payload)
        clock[0] += 5

    if mode == 'canonical':
        def snapshot():
            return list(controls.snapshot('session', 2))

        def on_frame(frame):
            if frame['params']['type'] == 'approval.deadline':
                replay.extend(snapshot())
                observe(frame['params']['payload'])

        events.observers.add(on_frame)
    else:
        monkeypatch.setitem(server._sessions, 'session', {'session_key': 'route'})
        monkeypatch.setattr(server, 'write_json', sent.append)
        monkeypatch.setattr(server_requests, '_answerable', lambda _: True)
        monkeypatch.setattr(server_requests, '_write', lambda frame: (
            server._relay_compute_host_rpc(frame) if mode == 'compute-host' else sent.append(frame)))

        def snapshot():
            if mode == 'compute-host':
                mirror = server._sessions['session'].get('_compute_host_open_request')
                return [mirror['params']] if mirror else []
            return [req['params'] for req in server._open_requests('session')]

        def emit(kind, sid, payload):
            if mode == 'compute-host':
                server._relay_compute_host_rpc({'method': 'event', 'params': {
                    'session_id': sid, 'type': kind, 'payload': payload}})
            if kind == 'request.deadline':
                replay.extend(snapshot())
                observe(payload)

        monkeypatch.setattr(server_requests, '_emit', emit)

    def notify(data):
        if mode == 'canonical':
            controls.register('session', 'route', 2, data, timeout_s=5)
        else:
            server._emit_approval_request('session', data)
        before.extend(snapshot())
        clock[0] += 20

    result = gateway_wait._await_gateway_decision('route', notify, {'request_id': 'approval-fixture'})
    assert len(before) == 1 and 'deadline_ms' not in before[0]
    expected = ({'prompt_id': 'approval-fixture', 'execution_generation': 2} if mode == 'canonical'
                else {'id': sent[0]['id'], 'method': 'approval'})
    assert projected == [{**expected, 'deadline_ms': 1125000}]
    assert replay == [{**before[0], 'deadline_ms': 1125000}]
    assert result['resolved'] is False and result['choice'] is None
    assert snapshot() == []


def test_managed_approval_deadline_only_updates_the_matching_open_generation(monkeypatch):
    from gateway.session_managed_worker import _prompt_frame

    monkeypatch.setattr(run, '_redact_approval_command', lambda text: text)
    controls = PendingControls(SessionEvents())
    live = SimpleNamespace(controls=controls, event_stream=controls.events, route='route')
    authority = SimpleNamespace(sessions={'session': live}, register_approval=(
        lambda sid, generation, route, data: controls.register(sid, route, generation, data)))
    ref, row = SimpleNamespace(session_id='session'), {'generation': 2}
    replies = []
    worker = SimpleNamespace(respond=lambda *args: replies.append(args))
    assert _prompt_frame(authority, ref, row, worker,
                         {'type': 'approval', 'data': {'request_id': 'worker-fixture'}})
    deadline = {'type': 'prompt_deadline', 'prompt_id': 'worker-fixture', 'deadline_ms': 1125000}
    assert _prompt_frame(authority, ref, {'generation': 1}, worker, deadline)
    assert 'deadline_ms' not in controls.snapshot('session', 2)[0]
    assert _prompt_frame(authority, ref, row, worker, deadline)
    assert controls.snapshot('session', 2)[0]['deadline_ms'] == 1125000
    assert _prompt_frame(authority, ref, row, worker, {'type': 'prompt_settled', 'prompt_id': 'worker-fixture'})
    assert _prompt_frame(authority, ref, row, worker, deadline)
    assert controls.snapshot('session', 2) == ()
    assert replies == []
