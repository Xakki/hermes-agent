"""A TUI's shell epilogue belongs to that launch, not to the most recently active terminal."""
import json

import pytest

from hermes_cli.main import _resolve_last_session
from hermes_cli.main_tui_launch import _print_tui_exit_summary
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope
from storage_user_copy import unsaved_exit_notice
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.mark.parametrize('attached', [True, False], ids=['attached', 'quit-before-attach'])
def test_exit_never_borrows_another_terminals_session(tmp_path, monkeypatch, capsys, attached):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    current, other = 'local-' + 'a' * 64, 'local-' + 'b' * 64
    active = tmp_path / 'active.json'
    active.touch()  # The launcher hands Ink an empty file before the first snapshot arrives.
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, current, 'tui', title='This terminal')
        seed_messages(store, current, {'role': 'user', 'content': 'first prompt', 'timestamp': 100})
        if attached:
            active.write_text(json.dumps({'session_id': current}), encoding='utf-8')
        seed_session(store, other, 'tui', title='Other terminal')
        seed_messages(store, other, {'role': 'user', 'content': 'second prompt', 'timestamp': 200})
    assert _resolve_last_session(source='tui') == other

    _print_tui_exit_summary(None, str(active))
    out = capsys.readouterr().out
    with open_persistence_reader(tmp_path) as reader:
        for sid, title, prompt in [(current, 'This terminal', 'first prompt'), (other, 'Other terminal', 'second prompt')]:
            assert reader.sessions.get_title(sid) == title
            assert [row.as_wire_row()['content'] for row in reader.messages.read_transcript(sid)] == [prompt]

    if attached:
        assert f'hermes --tui --resume {current[:22]}' in out
        assert f'Session:        {current[:22]}' in out
        assert 'Title:          This terminal' in out
        assert other[:22] not in out and 'Other terminal' not in out
    else:
        assert out == ''


@pytest.mark.parametrize('unsaved', [None, 'disk'])
def test_switch_supersedes_explicit_resume_on_exit(tmp_path, monkeypatch, capsys, unsaved):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for sid in ('original', 'switched'):
            seed_session(store, sid, 'tui', title=f'{sid} chat')
            seed_messages(store, sid, {'role': 'user', 'content': 'hello'})
    active = tmp_path / 'active.json'
    marker = {'session_id': 'switched'}
    if unsaved:
        marker['unsaved'] = unsaved
    active.write_text(json.dumps(marker), encoding='utf-8')

    _print_tui_exit_summary('original', str(active))
    out = capsys.readouterr().out
    assert 'Session:        switched' in out and 'Title:          switched chat' in out
    assert 'original' not in out
    if unsaved:
        assert unsaved_exit_notice(unsaved) in out
        assert '--resume' not in out and 'hermes --tui -c' not in out
    else:
        assert 'hermes --tui --resume switched' in out
        assert 'hermes --tui -c "switched chat"' in out
