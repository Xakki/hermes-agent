"""The owner consumes one explicit idle-session action before its own deadline."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import session_commands, session_next_action as next_action
from gateway.config import Platform
from gateway.session_contract import SessionActor, SessionRef, Submission
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def owner(tmp_path, monkeypatch):
    ref = SessionRef(str(tmp_path), 'owned')
    actor = SessionActor('author', ref.profile_id, frozenset({'session:respond', 'session:submit'}), 'viewer')
    live = SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL, user_id=actor.subject),
                           next_action_candidate=None, next_action_offer=None, subscribers={'viewer': actor},
                           hold_stops=3, hold_successors={},
                           mutation_lock=asyncio.Lock(), event_stream=SimpleNamespace(publish=Mock()))
    handle = SimpleNamespace(execution_state='idle', execution_generation=3, revision=7)
    authority = SimpleNamespace(sessions={ref.session_id: live}, profile_id=ref.profile_id,
                                authorize=Mock(), _handle=lambda _: handle, _pending_rows=lambda _: [],
                                _submit=AsyncMock())
    conn = SimpleNamespace(authority=authority, actor=actor, subscriptions={ref.session_id: 'viewer'},
                           submission=lambda target, p: Submission(p.pop('submission_id'), target, p, 'queue'))
    clock = SimpleNamespace(now=10)
    monkeypatch.setattr(next_action, 'time', SimpleNamespace(monotonic=lambda: clock.now, time=lambda: 1_000))
    (tmp_path / 'config.yaml').write_text(r'''interaction:
  next_action_enabled: true
  show_countdown: false
  menu:
    - {id: summarize, label: Summarize, description: Outline changes, enabled: true, handler: prompt, prompt: 'Summarize the changes; mention /diff without running it.'}
    - {id: continue, label: Spoof, handler: prompt, prompt: Wrong}
    - {id: shell, label: Shell, handler: exec, prompt: Wrong}
    - {id: slash, label: Slash, handler: prompt, prompt: '  /new'}
    - {id: bang, label: Bang, handler: prompt, prompt: '!printf nope'}
    - {id: disguised, label: Disguised, handler: prompt, prompt: "@file:/example\n\n/new"}
''')
    return conn, ref, live, handle, clock


def run_idle(owner):
    conn, ref, live, _, _ = owner
    next_action.candidate(live, {'payload': {'text': 'request', 'cli_turn_v1': {'clarify_batch': True}},
                                 'request_id': 'request', 'principal_id': conn.actor.subject, 'generation': 3},
                          {'outcome': 'completed'}, 'answer')
    next_action.offer_idle(conn.authority, ref, live)


def issue(owner):
    _, _, live, _, _ = owner
    run_idle(owner)
    _, event = live.event_stream.publish.call_args
    assert event['event_type'] == 'interaction.next_action'
    return live.event_stream.publish.call_args.args[1]


@pytest.mark.parametrize('config', [
    {},
    {'interaction': {'show_countdown': True,
                     'menu': [{'id': 'format', 'label': 'Format', 'question_key': 'Format?',
                               'handler': 'prompt', 'prompt': 'Format how?'}]}},
    {'interaction': {'next_action_enabled': False}},
    {'interaction': {'next_action_enabled': 'false'}},
], ids=['empty', 'question_menu_without_opt_in', 'explicit_false', 'string_false'])
def test_idle_offer_requires_explicit_opt_in(owner, tmp_path, config):
    conn, _, live, _, _ = owner
    (tmp_path / 'config.yaml').write_text(json.dumps(config))
    run_idle(owner)
    live.event_stream.publish.assert_not_called()
    assert live.next_action_offer is None
    assert live.next_action_candidate is None
    conn.authority._submit.assert_not_awaited()


def choose(owner, offer, name):
    conn, ref, *_ = owner
    return asyncio.run(next_action.handlers(conn)['interaction.next_action.respond'](
        ref, {'offer_id': offer['id'], 'action_id': name}))


@pytest.mark.parametrize('scope, mixed, expected', [
    ({}, False, ['summary']),
    ({'question_key': 'Format?'}, False, []),
    ({'question_key': None}, False, []),
    ({'question_key': 'Format?'}, True, ['details']),
])
def test_idle_offer_excludes_question_choices(owner, tmp_path, scope, mixed, expected):
    conn, *_ = owner
    menu = [{'id': 'summary', 'label': 'Summary', 'handler': 'prompt', 'prompt': 'Summarize', **scope}]
    if mixed:
        menu.append({'id': 'details', 'label': 'Details', 'handler': 'prompt', 'prompt': 'Explain'})
    (tmp_path / 'config.yaml').write_text(json.dumps({'interaction': {'next_action_enabled': True, 'menu': menu}}))
    card = issue(owner)
    assert [action['id'] for action in card['actions']] == ['continue', 'review_changes', *expected, 'close']
    if scope:
        with pytest.raises(AuthorityRefusal, match='invalid_params'):
            choose(owner, card, 'summary')
        conn.authority._submit.assert_not_awaited()


def test_profile_menu_only_admits_the_selected_text_once(owner, monkeypatch):
    conn, ref, live, _, _ = owner
    slash = AsyncMock(side_effect=AssertionError('text reached the slash dispatcher'))
    monkeypatch.setattr(session_commands, 'execute_command', slash)
    card = issue(owner)
    assert card['deadline_ms'] == 1_600_000 and card['show_countdown'] is False
    assert [option['id'] for option in card['actions']] == ['continue', 'review_changes', 'summarize', 'close']
    assert all('prompt' not in option for option in card['actions'])
    next_action.offer_idle(conn.authority, ref, live)
    assert live.event_stream.publish.call_count == 1
    assert choose(owner, card, 'summarize') == {}
    conn.authority._submit.assert_awaited_once_with(conn.actor, Submission(
        f"next-action:{card['id']}", ref,
        {'text': 'Summarize the changes; mention /diff without running it.', 'clarify_batch': True}, 'queue'), stops=3)
    with pytest.raises(AuthorityRefusal, match='stale_generation'):
        choose(owner, card, 'continue')
    slash.assert_not_awaited()


@pytest.mark.parametrize('invalid', ['exact_deadline', 'late', 'detached', 'foreign_offer', 'wrong_owner', 'new_revision'])
def test_refused_selection_never_runs_an_action(owner, invalid):
    conn, ref, live, handle, clock = owner
    card = issue(owner)

    def replace_offer_id():
        nonlocal card
        card = {**card, 'id': 'belongs-to-another-session'}

    def replace_owner():
        conn.actor = SessionActor('other', ref.profile_id, conn.actor.capabilities, 'second-viewer')

    arrange = {
        'exact_deadline': lambda: setattr(clock, 'now', live.next_action_offer.deadline),
        'late': lambda: setattr(clock, 'now', live.next_action_offer.deadline + 1),
        'new_revision': lambda: setattr(handle, 'revision', handle.revision + 1),
        'foreign_offer': replace_offer_id,
        'wrong_owner': replace_owner,
        'detached': conn.subscriptions.clear,
    }
    arrange[invalid]()
    reason = 'permission_denied' if invalid in {'wrong_owner', 'detached'} else 'stale_generation'
    with pytest.raises(AuthorityRefusal, match=reason):
        choose(owner, card, 'continue')
    conn.authority._submit.assert_not_awaited()
    assert live.event_stream.publish.call_count == 1


def test_close_does_nothing_and_show_changes_uses_fixed_diff(owner, monkeypatch):
    conn, ref, live, _, _ = owner
    slash = AsyncMock(return_value={'type': 'exec', 'output': 'changes'})
    monkeypatch.setattr(session_commands, 'execute_command', slash)
    assert choose(owner, issue(owner), 'close') == {}
    assert live.next_action_offer is None
    slash.assert_not_awaited()
    assert choose(owner, issue(owner), 'review_changes') == {'output': 'changes'}
    slash.assert_awaited_once_with(conn, ref, {'command': 'diff'})
    conn.authority._submit.assert_not_awaited()
