"""Managed restart: online queue admission and dispatch of the original Turn."""

import asyncio

import pytest

from core.session_turns import DeliveryRequest, Turn
from storage import message_deliveries as deliveries
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_ui_session_stream import isolated_state  # noqa: F401
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401


@pytest.mark.anyio
async def test_online_restart_drains_existing_work_but_keeps_new_messages(managers):
    manager, successor, engine, _, starts = managers
    session_id = 'ses_fsm'
    context = _context(session_id)

    async def send(body, priority='p3'):
        return await manager.deliver(DeliveryRequest(session_id=session_id, priority=priority, content=body),
                                     context=context)

    first = await send('original')
    assert first.turn_id
    with engine.begin() as conn:
        turn = deliveries.get_turn(conn, first.turn_id)
        assert deliveries.bind_native_start(conn, first.turn_id, expected_version=turn['version'],
                                           runtime_key='owner', runtime_turn_id='original', native_turn_id=None)
        assert deliveries.materialize_start_acceptance(conn, turn_id=first.turn_id, evidence={'kind': 'test'})
    runner = asyncio.create_task(asyncio.Event().wait())
    manager.in_flight[session_id] = Turn(task=runner, context=context, logical_turn_id=first.turn_id)
    draining = asyncio.create_task(manager.prepare_managed_restart('job'))
    try:
        await asyncio.sleep(0)
        for body, priority in [('one', 'p1'), ('two', 'p0'), ('three', 'p3')]:
            response = await send(body, priority)
            assert response.state == 'queued'
        assert not draining.done()
        with engine.connect() as conn:
            assert [row['dispatch_text'] for row in deliveries.claimable_fifo_prefix(conn, session_id)] == [
                'one', 'two', 'three',
            ]
        with engine.begin() as conn:
            deliveries.terminalize_turn(conn, first.turn_id, outcome='completed', settled_by='terminal_result',
                                        evidence_kind='test')
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        assert await asyncio.wait_for(draining, 2)
        assert len(starts) == 1
        await successor.drain_delivery_queue(session_id)
        assert len(starts) == 2
        assert starts[-1][1].index('one') < starts[-1][1].index('two') < starts[-1][1].index('three')
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        if not draining.done():
            draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)


@pytest.mark.anyio
async def test_a_queued_start_held_at_startup_does_not_dispatch_after_drain(managers, monkeypatch):
    """MESSAGE-DELIVERY-359: a queued first start still belongs to the successor."""
    from core.services.dispatch import TurnDispatchOutcome
    from tests.hang_guard import until

    manager, successor, engine, _, successor_starts = managers
    session_id = "ses_fsm"
    old_starts = []

    async def dispatch(_controller, _context, body, **kwargs):
        old_starts.append(body)
        return TurnDispatchOutcome(None, None, True)

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
    monkeypatch.setattr(manager, "MANAGED_RESTART_GRACE", 0)
    del manager._run  # Keep the real startup and dispatch gates in the outgoing controller.
    manager.hold_startup_dispatches()
    first = await manager.deliver(
        DeliveryRequest(session_id=session_id, priority="p3", content="queued input"),
        context=_context(session_id),
    )
    runner = manager.in_flight[session_id]
    try:
        await until(lambda: first.turn_id in manager._startup_gated_turns, "startup to park the queued input")
        assert await manager.prepare_managed_restart("job")
        manager.release_startup_dispatches()
        await asyncio.wait_for(runner.task, 2)
        assert old_starts == []
        with engine.connect() as conn:
            saved = deliveries.get_turn(conn, first.turn_id)
            assert saved["state"] == "starting" and saved["start_receipt_outcome"] is None
        await successor.recover_durable_delivery_state(session_id, service_restart=True)
        # Ordinary start recovery may prefix its existing uncertainty advisory.
        assert [body.rsplit("\n\n", 1)[-1] for _, body in successor_starts] == ["queued input"]
    finally:
        manager.release_startup_dispatches()
        await manager.abort_managed_restart("job")
        tasks = list(manager._restart_recovery_retries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _accepted_vibey_turn(engine, tmp_path):
    from core.agent_core.messages import UserMessage, text
    from tests.test_vibey_agent import _Harness, _turn

    seed = _Harness(engine, tmp_path, "avibe", [])
    request = seed.request("original")
    seed.controller._native_start(request.context)
    await seed.agent.store.consume_input(
        SESSION, request.context.platform_specific["delivery_id"], UserMessage((text("original"),)),
    )
    return _turn(request.context)


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("failure", ["context", "process", "offline"])
async def test_vacant_resume_can_retry_until_a_runner_takes_over(engine, session, tmp_path, monkeypatch, failure):
    """MESSAGE-DELIVERY-360: A vacant generation survives a lost launch and transport wait."""
    import json

    from core import restart_resume
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.restart_resume import resume_dispatch
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service

    turn_id = await _accepted_vibey_turn(engine, tmp_path)
    src = _source("src_handoff", "Model", protocol="openai_chat")
    outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=src.id)
    chats = []

    def successor():
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[
            LiveInvokeHandle(outcome, (_body("openai_chat", True),)),
            LiveInvokeHandle(outcome, (_body("openai_chat", True),)),
        ]))
        chats.append(chat)
        return chat

    chat = successor()
    try:
        assert (await chat.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p3", content="next"), context=chat.context(),
        )).state == "queued"
        if failure == "offline":
            with monkeypatch.context() as scope:
                scope.setattr(chat.turns, "_transport_can_deliver", lambda _platform: False)
                await chat.turns.recover_durable_delivery_state(service_restart=True)
                assert not chat.starts and not chat.turns.in_flight and chat.turns._reruns_awaiting_transport
                assert await asyncio.wait_for(chat.turns.prepare_managed_restart("offline"), 0.5)
            with engine.connect() as conn:
                assert resume_dispatch(conn, deliveries.get_turn(conn, turn_id)) is None
            chat = successor()
        else:
            with engine.begin() as conn:
                turn = deliveries.get_turn(conn, turn_id)
                receipt = json.loads(turn["start_receipt_json"])
                receipt.update(restart_streak=1, restart_process="older", restart_response_seq=None)
                assert deliveries.cas_turn(
                    conn, turn_id, expected_version=turn["version"], expected_states=("active",),
                    values={"start_receipt_json": json.dumps(receipt)},
                )

            async def interrupted_launch(*_args, **_kwargs):
                raise asyncio.CancelledError

            resolve = chat.turns._delivery_context
            lookups = 0

            def fail_to_resolve(session_id):
                nonlocal lookups
                lookups += 1
                if lookups == 2:
                    raise OSError("temporary context lookup failure after rotation")
                return resolve(session_id)

            with monkeypatch.context() as scope:
                if failure == "process":
                    scope.setattr(chat.turns, "_rerun_turn", interrupted_launch)
                    with pytest.raises(asyncio.CancelledError):
                        await chat.turns.recover_durable_delivery_state(service_restart=True)
                else:
                    scope.setattr(chat.turns, "_delivery_context", fail_to_resolve)
                    await chat.turns.recover_durable_delivery_state(service_restart=True)
                    assert lookups >= 2
            assert not chat.starts
            with engine.connect() as conn:
                turn = deliveries.get_turn(conn, turn_id)
                assert turn["runtime_turn_id"] is None and resume_dispatch(conn, turn)["phase"] == "ready"
                assert deliveries.restart_receipt(turn)["restart_streak"] == 2
            if failure == "process":
                monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "replacement-process")
                chat = successor()
        await chat.turns.recover_durable_delivery_state(service_restart=True)
        await chat.settled()
        assert chat.starts == ["", "next"]
        with engine.connect() as conn:
            assert deliveries.get_turn(conn, turn_id)["terminal_outcome"] == "completed"
    finally:
        for chat in chats:
            if handoff := chat.turns._managed_restart:
                await chat.turns.abort_managed_restart(handoff.token)
            await chat.gateway.close()


@pytest.mark.parametrize("boundary", [
    "status", "startup-gate", "dispatch-guard", "claim", "claim-timeout", "claim-commit-timeout", "withdraw-refused",
])
@pytest.mark.usefixtures("the_old_way")
async def test_second_restart_fences_a_resume_before_it_can_dispatch(engine, session, tmp_path, monkeypatch, boundary):
    """MESSAGE-DELIVERY-360: Drained never precedes a late dispatch or an unconfirmed proof withdrawal."""
    import threading

    from sqlalchemy import event

    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.restart_resume import resume_dispatch
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service
    from tests.test_vibey_agent import _until

    src = _source("src_second_restart", "Model", protocol="openai_chat")
    outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=src.id)
    forbidden_stream = BlockingLiveInvokeHandle(outcome)
    first = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[]))
    middle = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[forbidden_stream]))
    latest = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[
        LiveInvokeHandle(outcome, (_body("openai_chat", True),)),
        LiveInvokeHandle(outcome, (_body("openai_chat", True),)),
    ]))
    first.turns.MANAGED_RESTART_GRACE = middle.turns.MANAGED_RESTART_GRACE = 0
    timed_out = boundary.endswith("timeout")
    if timed_out:
        middle.turns.MANAGED_RESTART_PROOF_TIMEOUT = 0.05
    entered, release, released_thread = asyncio.Event(), asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    tasks = []
    old_settlements = []
    old_guards = []
    old_status_writes = []
    worker = threading.local()

    def block_claim_commit(_conn):
        if getattr(worker, "claiming", False):
            loop.call_soon_threadsafe(entered.set)
            assert released_thread.wait(5), "the test did not release the SQLite commit"

    monkeypatch.setattr(middle.turns, "_settle_model_hub_turn", lambda *args: old_settlements.append(args))
    try:
        turn_id = await _accepted_vibey_turn(engine, tmp_path)
        assert await first.turns.prepare_managed_restart("first")
        assert (await first.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p3", content="next"), context=first.context(),
        )).state == "queued"

        if boundary == "status":
            write = middle.turns._set_agent_status_async

            async def pause_status(session_id, status):
                if status == "running":
                    entered.set()
                    await release.wait()
                return await write(session_id, status)

            monkeypatch.setattr(middle.turns, "_set_agent_status_async", pause_status)
        elif boundary == "startup-gate":
            middle.turns.hold_startup_dispatches()
            guard = middle.turns._run_dispatch_allowed

            async def observe_guard(*args):
                old_guards.append(args)
                return await guard(*args)

            async def observe_status(*args):
                old_status_writes.append(args)

            monkeypatch.setattr(middle.turns, "_run_dispatch_allowed", observe_guard)
            monkeypatch.setattr(middle.turns, "_set_agent_status_async", observe_status)
        elif boundary == "dispatch-guard":
            async def pause_guard(*args):
                entered.set()
                await release.wait()
                return False  # Even a guard refusal must not settle on the losing side.

            monkeypatch.setattr(middle.turns, "_run_dispatch_allowed", pause_guard)
        else:
            claim = middle.turns._claim_managed_resume

            def pause_claim(*args, **kwargs):
                if kwargs.get("withdraw"):
                    return False if boundary == "withdraw-refused" else claim(*args, **kwargs)
                if boundary == "claim-commit-timeout":
                    worker.claiming = True
                    try:
                        return claim(*args, **kwargs)
                    finally:
                        worker.claiming = False
                claimed = claim(*args, **kwargs)
                loop.call_soon_threadsafe(entered.set)
                assert released_thread.wait(5), "the test did not release the SQLite completion"
                return claimed

            if boundary == "claim-commit-timeout":
                event.listen(engine, "commit", block_claim_commit)
            monkeypatch.setattr(middle.turns, "_claim_managed_resume", pause_claim)

        # Startup batches its status writes; exercise the individual write on
        # the per-Session recovery path as well as the global startup gate.
        target = SESSION if boundary == "status" else None
        recovery = asyncio.create_task(middle.turns.recover_durable_delivery_state(target, service_restart=True))
        tasks.append(recovery)
        if boundary == "startup-gate":
            await _until(lambda: turn_id in middle.turns._startup_gated_turns, "the startup gate did not park the runner")
        else:
            await asyncio.wait_for(entered.wait(), 3)
        with engine.connect() as conn:
            cut = resume_dispatch(conn, deliveries.get_turn(conn, turn_id))
            before_commit = boundary in ("status", "startup-gate", "dispatch-guard", "claim-commit-timeout")
            assert cut["phase"] == ("ready" if before_commit else "consumed")
            expected = {**cut, "phase": "ready"}
        draining = asyncio.create_task(middle.turns.prepare_managed_restart("second"))
        tasks.append(draining)
        await _until(lambda: middle.turns._managed_restart is not None, "restart did not install its fence")
        await asyncio.sleep(0)  # Let the zero-grace drain run to its first wait.
        if boundary in ("claim", "withdraw-refused"):
            assert not draining.done(), "drained lost track of the committed claim"
            released_thread.set()
        assert (await asyncio.wait_for(draining, 3)) is (not timed_out and boundary != "withdraw-refused")
        if boundary == "claim-timeout":
            # The live supervisor withdraws a refused handoff before the writer
            # necessarily returns. Only a fresh recovery pass may then dispatch.
            monkeypatch.setattr(middle.turns, "_transport_can_deliver", lambda _platform: False)
            assert await middle.turns.abort_managed_restart("second")
        release.set()
        released_thread.set()
        middle.turns.release_startup_dispatches()
        await asyncio.wait_for(recovery, 3)
        await _until(lambda: not middle.turns.in_flight or forbidden_stream.started.is_set(),
                     "the interrupted resume did not give back ownership")
        assert not middle.starts and not forbidden_stream.started.is_set() and not old_settlements
        assert not old_guards and not old_status_writes
        with engine.connect() as conn:
            turn = deliveries.get_turn(conn, turn_id)
            assert turn["state"] == "active"
            assert resume_dispatch(conn, turn) == (cut if boundary == "withdraw-refused" else expected)
        if boundary != "withdraw-refused":
            await latest.turns.recover_durable_delivery_state(service_restart=True)
            await latest.settled()
            assert latest.starts == ["", "next"]
    finally:
        release.set()
        released_thread.set()
        forbidden_stream.release()
        middle.turns.release_startup_dispatches()
        await asyncio.gather(*tasks, return_exceptions=True)
        if event.contains(engine, "commit", block_claim_commit):
            event.remove(engine, "commit", block_claim_commit)
        for chat in (first, middle, latest):
            if handoff := chat.turns._managed_restart:
                await chat.turns.abort_managed_restart(handoff.token)
            await chat.gateway.close()


async def test_web_stays_online_and_durable_until_managed_supervisor_handoff(isolated_state, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-359: Authenticated private handoff, real Web read/send, durable FIFO."""
    import os

    import httpx

    from core import internal_server
    from storage.db import create_sqlite_engine
    from tests.test_internal_server import _bind_test_native_start, _build_controller_double
    from tests.test_ui_session_stream import _make_session
    from vibe import ui_server

    _, sid = _make_session(tmp_path)
    db = create_sqlite_engine()
    old = _build_controller_double()
    server = internal_server.create_app(old, instance_id='controller-1', bearer_token='test-control')
    gate = old.session_turns
    gate._engine = db
    starts = []

    async def capture(sid, context, body, **kwargs):
        starts.append((sid, body))
        _bind_test_native_start(db, context)

    gate._run = capture
    original = await gate.deliver(DeliveryRequest(session_id=sid, priority='p3', content='original'))
    assert original.turn_id and starts == [(sid, 'original')]
    headers = {'Authorization': 'Bearer test-control'}
    token = {'token': 'handoff', 'operation': 'prepare', 'expected_pid': os.getpid()}
    path = '/internal/restart/drain'
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url='http://localhost') as control,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url='http://localhost') as web,
    ):
        async def dispatch(payload):
            response = await control.post('/internal/dispatch_async', json=payload, headers=headers)
            return {'status_code': response.status_code, 'body': response.json()}

        monkeypatch.setattr('vibe.internal_client.dispatch_async', dispatch)
        assert (await control.post(path, json=token)).status_code == 401
        assert (await control.post(path, json={**token, 'expected_pid': os.getpid() + 1}, headers=headers)).status_code == 409
        runner = asyncio.create_task(asyncio.Event().wait())
        gate.in_flight[sid] = Turn(task=runner, context=gate._delivery_context(sid), logical_turn_id=original.turn_id)
        pending = asyncio.create_task(control.post(path, json=token, headers=headers))
        try:
            for _ in range(100):
                if gate._managed_restart:
                    break
                await asyncio.sleep(0.001)
            assert gate._managed_restart and not pending.done()
            csrf = (await web.get('/api/csrf-token')).json()['csrf_token']
            write_headers = {'Origin': 'http://localhost', 'X-Vibe-CSRF-Token': csrf,
                             'Cookie': f'vibe_csrf_token={csrf}'}
            for message in ('first while online', 'next while online'):
                url = f'/api/sessions/{sid}/messages'
                assert (await web.get(url)).status_code == 200
                resp = await web.post(url, headers=write_headers, json={'text': message})
                assert resp.status_code in {201, 202}, resp.text
                assert resp.json()['state'] == 'queued', resp.text
            assert not pending.done()
            assert starts == [(sid, 'original')]
            gate._terminalize_durable_turn(original.turn_id, 'completed', settled_by='terminal_result',
                                           evidence_kind='terminal_result')
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            assert (await asyncio.wait_for(pending, 2)).json() == {'ok': True}
            assert starts == [(sid, 'original')]
        finally:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            await gate.abort_managed_restart(token['token'])
            await asyncio.gather(pending, return_exceptions=True)
    new = _build_controller_double()
    internal_server.create_app(new)
    new.session_turns._engine = db
    new.session_turns._run = capture
    await new.session_turns.recover_durable_delivery_state(service_restart=True)
    assert len(starts) == 2
    assert starts[-1][1].index('first while online') < starts[-1][1].index('next while online')


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.reap_processes
@pytest.mark.parametrize('state', ['running', 'watch', 'nonzero', 'lost-receipt'])
async def test_managed_restart_uses_the_existing_shell_recovery(engine, session, tmp_path, state):
    """MESSAGE-DELIVERY-360: A managed restart continues the same Turn and never restarts its original shell call."""
    import os
    import signal
    from datetime import datetime, timedelta, timezone

    from core.agent_core.messages import ToolCallBlock, UserMessage, text
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from modules.agents.vibey.tools import local_tool_suite
    from tests.agent_core.fakes import assistant
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service
    from tests.test_vibey_agent import _Harness, _instance, _real_job, _turn, _until

    if os.name == 'nt':
        pytest.skip('the test uses a real POSIX shell and process group')
    source = _source('src_rc50_shell', 'Model', protocol='openai_chat')
    outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id)
    old = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source], handles=[]))
    new = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source], handles=[
        LiveInvokeHandle(outcome, (_body('openai_chat', True),)),
        LiveInvokeHandle(outcome, (_body('openai_chat', True),)),
    ]))
    jobs_dir = str(tmp_path / 'original-jobs')
    suite = local_tool_suite(jobs_dir)
    new.controller.agent_service.agents['vibey']._tool_suite = local_tool_suite(jobs_dir)
    seed = _Harness(engine, tmp_path, 'avibe', [], suite=suite)
    request = seed.request('write once')
    turn_id = _turn(request.context)
    seed.controller._native_start(request.context)
    await seed.agent.store.consume_input(
        SESSION, request.context.platform_specific['delivery_id'], UserMessage((text('write once'),)),
    )
    command = 'printf x >> effect; ' + (
        'exit 7' if state == 'nonzero' else 'while [ ! -e release ]; do sleep 0.05; done'
    )
    call = ToolCallBlock('call_shell', 'bash', {'command': command})
    response = await seed.agent.store.append_response(SESSION, assistant('', calls=(call,)), final=False)
    job = await _real_job(suite, command, call=_instance(response, call.id), cwd=tmp_path)
    runner = asyncio.create_task(asyncio.Event().wait())
    context = old.context()
    context.platform_specific['agent_session_target'] = {'agent_backend': 'vibey'}
    old.turns.in_flight[SESSION] = Turn(task=runner, context=context, logical_turn_id=turn_id)
    old.turns.MANAGED_RESTART_GRACE = 0
    release = tmp_path / 'release'
    sentinel = tmp_path / 'effect'
    try:
        await _until(sentinel.exists, 'the original shell never performed its effect')
        if state == 'nonzero':
            await _until(lambda: suite.jobs.status(job).state == 'exited', 'shell did not exit')
        if state == 'lost-receipt':
            pgid = suite.jobs.meta(job)['process']['pgid']
            assert os.getpgid(pgid) == pgid != os.getpgrp()
            os.killpg(pgid, signal.SIGKILL)
            await _until(lambda: suite.jobs.status(job).state == 'gone', 'test job group did not exit')
            assert suite.jobs.stop_reason(job) is None
        if state == 'watch':
            meta = suite.jobs.meta(job)
            meta['created_at'] = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
            suite.jobs._write_meta(job, meta)
        assert await old.turns.prepare_managed_restart('handoff')
        assert (await old.turns.deliver(DeliveryRequest(session_id=SESSION, priority='p3', content='next'),
                                        context=old.context())).state == 'queued'
        if state in {'running', 'watch'}:
            assert suite.jobs.status(job).state == 'running'
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await new.turns.recover_durable_delivery_state(service_restart=True)
        if state == 'running':
            await _until(lambda: bool(new.starts), 'the original Turn did not resume')
            assert not new.service.adapter.requests  # The successor waits for the same foreground job.
            release.touch()
        await new.settled()
        assert new.starts == ['', 'next'] and sentinel.read_text() == 'x'
        [result] = [row for row in await seed.context_rows() if row.kind == 'tool_result']
        details = result.payload['details']
        assert details['job_id'] == job
        if state == 'watch':
            assert details['watch_id'] and suite.jobs.status(job).state == 'running'
        elif state == 'lost-receipt':
            assert result.message.is_error
            assert result.message.content == (text(
                '[command cut off; no result recorded. It may already have taken effect, in part or whole: check before running it again]'
            ),)
        else:
            assert details['exit_code'] == (7 if state == 'nonzero' else 0)
    finally:
        release.touch()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await old.turns.abort_managed_restart('handoff')
        if suite.jobs.status(job).state == 'running':
            await suite.jobs.wait(job, deadline_s=1)
            if suite.jobs.status(job).state == 'running':
                await suite.jobs.kill(job)
        await old.gateway.close()
        await new.gateway.close()
