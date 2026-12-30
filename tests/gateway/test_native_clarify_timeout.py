"""Exercise the owner deadline, replay and the clarify tool's actual answer."""
import json
from types import SimpleNamespace

import pytest

from gateway import session_clarify_batch, session_policy, session_server_requests as requests
from gateway.session_events import SessionEvents
from hermes_constants import get_hermes_home
from tools.clarify_tool import clarify_tool


@pytest.mark.parametrize(('policy', 'choices', 'multi', 'manual', 'auto_select', 'expected'), [
    ('recommended', ['Text', 'Table'], False, False, None, 'Text'),
    ('recommended', ['Text', 'Table'], False, True, None, 'Text'),
    (None, ['Text', 'Table'], False, False, None, None),
    ('first', ['Text', 'Table'], True, False, None, None),
    ('first', None, False, False, None, None),
    ('first', ['Text', 'Text'], False, False, None, None),
    ('recommended', ['Text'], False, False, True, 'Summary'),
    ('recommended', ['Text'], False, False, False, None),
])
def test_ink_native_deadline(monkeypatch, policy, choices, multi, manual, auto_select, expected):
    interaction = {'clarify_timeout_policy': policy} if policy is not None else {}
    if auto_select is not None:
        interaction['menu'] = [{'question_key': 'Format?', 'handler': 'prompt',
                                'id': 'summary', 'label': 'Summary', 'prompt': 'Give a brief summary.',
                                'recommended': True, 'auto_select': auto_select}]
    (get_hermes_home() / 'config.yaml').write_text(json.dumps({
        'agent': {'clarify_timeout': 10}, 'interaction': interaction,
    }))
    monkeypatch.setattr(session_policy, 'active_policy', lambda: SimpleNamespace(source='tui'))
    now = [100.0]
    monkeypatch.setattr(requests, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1000.0), raising=False)
    events = SessionEvents()
    authority = SimpleNamespace(sessions={'s1': SimpleNamespace(event_stream=events)})
    turn = SimpleNamespace(_approval_owner=(authority, 's1', 1), _ctx=SimpleNamespace(agent_holder=[]))
    observed = {}

    class Peer:
        def close(self):
            pass

        def write(self, obj: dict) -> bool:
            frame = obj
            if frame.get('method') == 'clarify':
                observed['frame'] = frame
                now[0] += 9 if manual else 10
                observed['replay'] = requests.open_requests(events, 's1')
                option_id = frame['params']['questions'][0].get('option_ids', [None])[0]
                observed['lock'] = requests.lock_answer(frame['id'], 'q0', None, option_id=option_id,
                                                       session_ok=lambda *_: True)
            return True

    def ask(questions):
        reply = session_clarify_batch.ask_clarify_batch(turn, questions)
        observed['owner_reply'] = reply
        return reply

    events.fanout.attach(Peer())
    result = json.loads(clarify_tool([{'question': 'Format?', 'choices': choices, 'multi_select': multi}],
                                    callback=ask))
    frame = observed['frame']
    assert frame['params'].get('deadline_ms') == 1010000
    if manual:
        assert observed['replay'] == [{key: frame[key] for key in ('id', 'method', 'params')}]
    else:
        assert observed['replay'] == []
    assert observed['lock'] == ([] if manual else None)
    assert result['responses'][0]['user_response'] == expected
    assert result['outcome'] == ('submitted' if expected else 'timed_out')
    assert 'origin' not in result['responses'][0]
    if expected:
        option_id = 'summary' if expected == 'Summary' else 'q0:0'
        assert observed['owner_reply']['decisions'] == {
            'q0': {'label': expected, 'option_id': option_id, 'origin': 'manual' if manual else 'timeout'},
        }
    else:
        assert 'decisions' not in observed['owner_reply']
    if expected == 'Summary':
        assert result['responses'][0]['configured_instruction'] == 'Give a brief summary.'
    else:
        assert 'configured_instruction' not in result['responses'][0]
    assert requests.open_requests(events, 's1') == []
