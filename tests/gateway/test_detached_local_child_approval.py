"""Synthetic canonical viewer control vs late native background approval; never executes a command."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from agent.subagents import background
from approval import gate
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority
from gateway.session_controls import AuthorityConnection
from gateway.session_local import LocalSessionAdapter
from gateway.turn_context import TurnContext
from tests.fixtures.storage_seed import settle_claim
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.waiting import async_wait_until


# Input to the approval classifier only; never passed to terminal or any executor.
COMMAND = 'rm -rf synthetic-marker-never-created'


@pytest.mark.asyncio
@pytest.mark.usefixtures("authority_cwd_in_tmp")
@pytest.mark.parametrize('decision', ['deny', 'once', 'timeout', 'cancel', 'no_viewer'])
async def test_local_child_approval_after_parent_turn(tmp_path, monkeypatch, decision):
    path = tmp_path
    monkeypatch.setenv('HERMES_GATEWAY_SESSION', '1')
    monkeypatch.setattr(gate.approval_context, '_get_approval_mode', lambda: 'manual')
    monkeypatch.setattr(gate.approval_context, '_get_approval_timeout', lambda: 3 if decision == 'timeout' else 8)
    with storage_handle(path) as db:

        epoch = db.runtime.begin_epoch(instance_id='synthetic')
        runner = object.__new__(GatewayRunner)
        runner._draining = False
        runner.hooks = None
        runner.config = GatewayConfig()
        runner.session_store = SessionStore(path / 'sessions', runner.config)
        runner._consume_pending_native_image_paths = lambda _: []
        authority = SessionAuthority(runner, profile_id='synthetic', instance_id='synthetic', persistence=db, epoch=epoch)
        runner.session_authority = authority
        adapter = LocalSessionAdapter(authority)
        runner.adapters = {Platform.LOCAL: adapter}
        frames = []
        viewer = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: not frames.append(frame)),
                                     {'user_id': 'owner'})
        created = await viewer.dispatch({'id': 1, 'method': 'session.create', 'params':
            {'source': 'tui', 'request_id': 'synthetic-create', 'cwd': str(path), 'toolsets': []}})
        assert 'result' in created, created
        SID = created['result']['session_id']
        live = authority.sessions[SID]
        source, ROUTE = live.source, live.route
        foreign = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True),
                                      {'user_id': 'other'}, operator=True)
        seq = 1

        async def rpc(method, *, connection=viewer, **params):
            nonlocal seq
            seq += 1
            return await connection.dispatch({'id': seq, 'method': method, 'params': {'session_id': SID, **params}})

        async def prompts():
            result = await rpc('approval.pending')
            assert 'result' in result, result
            return result['result']['approvals']

        async def await_prompt_or_done(done):
            async def ready():
                queued = await prompts()
                return (queued,) if queued or done.is_set() else None
            return (await async_wait_until(ready, timeout=6, what='approval or finished waiter'))[0]

        loop = asyncio.get_running_loop()
        ask, done = threading.Event(), threading.Event()
        result = {}

        def child():
            assert ask.wait(6), 'child was not released'
            token = gate.approval_context.set_current_session_key(ROUTE)
            try:
                result['child'] = gate.check_all_command_guards(COMMAND, 'local')
            finally:
                gate.approval_context.reset_current_session_key(token)
                done.set()
            return {'status': 'completed'}

        try:
            attached = await rpc('session.resume')
            assert 'result' in attached, attached
            db.admissions.admit(epoch=epoch, principal_id='owner', session_id=SID, request_id='synthetic', payload={'text': 'synthetic'})
            claim = db.admissions.claim(epoch=epoch, session_id=SID)
            authority.executing[SID] = claim.generation
            ctx = TurnContext(source=source, session_key=ROUTE, session_id=SID, user_config={}, message='synthetic')
            ctx.bind_status_adapter(lambda: adapter)
            ctx._status_chat_id, ctx._loop_for_step = SID, loop
            turn = TurnRunner(runner, ctx)
            assert turn._approval_owner == (authority, SID, claim.generation), turn._approval_owner
            active_done = threading.Event()

            def parent_provider(_message, **_kwargs):
                result['dispatch'] = background.dispatch_async_delegation(goal='synthetic', context=None, toolsets=None,
                                                                         role='leaf', model=None, session_key=ROUTE, runner=child)
                try:
                    result['active'] = gate.check_all_command_guards(COMMAND, 'local')
                finally:
                    active_done.set()
                return {'final_response': 'synthetic'}

            task = asyncio.create_task(asyncio.to_thread(turn._run_conversation_with_approval,
                SimpleNamespace(run_conversation=parent_provider), [], None, None, None))
            queued = await await_prompt_or_done(active_done)
            assert len(queued) == 1, (queued, result)
            reply = await rpc('approval.respond', choice='deny', prompt_id=queued[0]['request_id'],
                              execution_generation=claim.generation)
            assert reply.get('result', {}).get('status') == 'resolved', reply
            await asyncio.wait_for(task, 6)
            assert result['active']['approved'] is False, result
            assert result['dispatch']['status'] == 'dispatched', result
            assert gate._gateway_notify_cb(ROUTE) is None
            authority.executing.pop(SID)
            settle_claim(db, claim)
            assert not await prompts()
            if decision == 'no_viewer':
                live.event_stream.fanout.detach(viewer.transport)
                ask.set()
                assert await await_prompt_or_done(done) == []
                assert result['child']['outcome'] == 'notify_failed'
                assert not gate.has_blocking_approval(ROUTE)
                return
            ask.set()
            queued = await await_prompt_or_done(done)
            assert len(queued) == 1, (queued, result)
            request_id = queued[0]['request_id']
            assert queued[0]['choices'] == ['once', 'deny'], queued
            params = {'prompt_id': request_id, 'execution_generation': claim.generation}
            assert not gate.resolve_gateway_approval(ROUTE, 'once', request_id=request_id)
            assert not gate.resolve_gateway_approval(ROUTE, 'always', resolve_all=True)
            if decision == 'timeout':
                expected = 'timeout'
            elif decision == 'cancel':
                background.interrupt_all()
                expected = 'cancelled'
            else:
                await async_wait_until(lambda: any(f['params']['type'] == 'approval.request'
                    and f['params']['payload']['prompt_id'] == request_id for f in frames), what='native approval event')
                if decision == 'once':
                    db.admissions.admit(epoch=epoch, principal_id='owner', session_id=SID,
                                        request_id='successor', payload={'text': 'synthetic'})
                    subsequent = db.admissions.claim(epoch=epoch, session_id=SID)
                    settle_claim(db, subsequent)
                    assert subsequent.generation > claim.generation
                resumed = await rpc('session.resume')
                assert [p['prompt_id'] for p in resumed['result']['prompts']] == [request_id]
                await rpc('session.resume', connection=foreign)
                wrong = await rpc('approval.respond', connection=foreign, choice='once', **params)
                assert wrong['error']['data']['reason'] == 'permission_denied', wrong
                wrong = await rpc('approval.respond', choice='once', **{**params, 'execution_generation': claim.generation + 1})
                assert wrong['error']['data']['reason'] == 'stale_generation', wrong
                wrong = await rpc('approval.respond', choice='always', **params)
                assert wrong['error']['data']['reason'] == 'invalid_params', wrong
                reply = await rpc('approval.respond', choice=decision, **params)
                assert reply.get('result', {}).get('status') == 'resolved', reply
                expected = 'denied'
            assert await asyncio.to_thread(done.wait, 6)
            if decision == 'once':
                assert result['child']['approved'] is True and result['child']['user_approved'] is True, result
            else:
                assert result['child']['approved'] is False and result['child']['outcome'] == expected, result
            assert not await prompts()
            assert not gate.has_blocking_approval(ROUTE)
            late = await rpc('approval.respond', choice='once', **params)
            assert late['error']['data']['reason'] == 'stale_generation', late
            events = await rpc('session.events.since', replay_epoch=live.event_stream.epoch, last_sequence=0)
            matched = [f['type'] for f in events['result']['events'] if f.get('payload', {}).get('prompt_id') == request_id]
            assert matched == ['approval.request', 'approval.settled'], matched
        finally:
            ask.set()
            background.interrupt_all()
            await asyncio.to_thread(done.wait, 6)
            await foreign.close()
            await viewer.close()
