"""Managed restart: live acceptance, bounded wait and the original Turn's proof."""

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


@pytest.mark.parametrize('boundary', [
    'model', 'committed-file', 'open-shell', 'recovered-shell', 'stop-during-drain', 'abort-model',
])
async def test_managed_cut_reuses_the_turn_only_with_join_and_effect_evidence(
    engine, session, tmp_path, boundary,
):
    """MESSAGE-DELIVERY-360: Only an exact joined owner resumes, and an unknown effect waits for Stop."""
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.restart_resume import managed_cut
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.agent_core.fakes import assistant
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service
    from tests.test_vibey_agent import _until

    source = _source('src_managed', 'Model', protocol='openai_chat')
    result = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id)
    stream = BlockingLiveInvokeHandle(result)
    old = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source], handles=[
        stream, LiveInvokeHandle(result, (_body('openai_chat', True),)),
        LiveInvokeHandle(result, (_body('openai_chat', True),)),
    ]))
    old.turns.MANAGED_RESTART_GRACE = 0
    new = None
    try:
        admitted = await old.turns.deliver(DeliveryRequest(session_id=SESSION, priority='p3', content='original'),
                                          context=old.context())
        await asyncio.wait_for(stream.started.wait(), 3)
        await old.turns._join_pending_native_start(admitted.turn_id)
        def current():
            with engine.connect() as conn:
                turn = deliveries.get_turn(conn, admitted.turn_id)
                return turn, managed_cut(conn, turn)

        assert current()[0]['start_receipt_outcome'] == 'accepted'
        if boundary in {'committed-file', 'open-shell', 'recovered-shell'}:
            transcript = SQLiteTranscriptStore(engine)
            name = 'write' if boundary == 'committed-file' else 'bash'
            call = ToolCallBlock('call_1', name, {})
            await transcript.append_response(SESSION, assistant('', calls=(call,)), final=False, turn_id=admitted.turn_id)
            if boundary != 'open-shell':
                result_message = ToolResultMessage(call.id, call.name, (text('recorded outcome'),))
                await transcript.append_tool_result(SESSION, result_message, turn_id=admitted.turn_id,
                                                    details={'recovered': boundary == 'recovered-shell'})
        assert await old.turns.prepare_managed_restart('handoff')
        assert stream.cancelled.is_set()
        turn, proof = current()
        safe = boundary not in {'open-shell', 'recovered-shell'}
        assert turn['state'] == 'active', turn
        assert proof['phase'] == ('joined' if safe else 'pending')
        assert old.turns.in_flight == {}
        follower = await old.turns.deliver(DeliveryRequest(session_id=SESSION, priority='p1', content='next'),
                                          context=old.context())
        assert follower.state == 'queued'
        if boundary == 'abort-model':
            assert await old.turns.abort_managed_restart('handoff')
            await _until(lambda: len(old.starts) >= 2, 'the withdrawn restart did not return its joined Turn')
            await old.settled()
            assert old.starts == ['original', '', 'next']
            assert current()[0]['state'] == 'terminal'
            return
        if boundary == 'stop-during-drain':
            assert (await old.turns.cancel(SESSION, person_stop=True))['ok']
            assert current()[0]['terminal_outcome'] == 'canceled'
            assert old.starts == ['original']  # The owner released now; the gate still keeps the FIFO.
        service = _vibey_service(tmp_path, [source], handles=[
            LiveInvokeHandle(result, (_body('openai_chat', True),)),
            LiveInvokeHandle(result, (_body('openai_chat', True),)),
        ])
        new = _Chat(engine, tmp_path, service)
        await new.turns.recover_durable_delivery_state(service_restart=True)
        if safe:
            await new.settled()
            assert new.starts == (['next'] if boundary == 'stop-during-drain' else ['', 'next'])
            assert current()[0]['state'] == 'terminal'
        else:
            pending_notices = tuple(new.turns._owner_notices)
            await asyncio.gather(*pending_notices)
            assert current()[0]['state'] == 'active'
            assert not new.starts and not service.adapter.requests
            assert any('could not confirm' in row['content_text'] for row in new.notices())
            # Repeated startup also must not cross the persisted hold.
            await new.turns.recover_durable_delivery_state(service_restart=True)
            assert not service.adapter.requests
            assert (await new.turns.cancel(SESSION, person_stop=True))['ok']
            await new.settled()
            assert new.starts == ['next']
            assert current()[0]['terminal_outcome'] == 'canceled'
    finally:
        await old.turns.abort_managed_restart('handoff')
        await old.gateway.close()
        if new is not None:
            await new.gateway.close()


async def test_managed_unknown_start_cannot_launch_from_delivery_recovery(engine, session, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-360: Both startup and background delivery recovery honor the same hold."""
    from core.restart_resume import managed_cut_identity, record_managed_cut
    from tests.test_model_hub_needs_person_launch import _Chat, SessionDeliveryRecoveryHandler
    from tests.test_model_hub_vibey_consumer import _vibey_service
    from tests.test_vibey_agent import _until

    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, [], handles=[]))
    launches = []

    async def capture(*args, **kwargs):
        launches.append(kwargs["logical_turn_id"])

    monkeypatch.setattr(chat.turns, "_run", capture)
    original = await chat.turns.deliver(
        DeliveryRequest(session_id=SESSION, priority="p3", content="must not replay"), context=chat.context(),
    )
    assert launches == [original.turn_id]
    launches.clear()
    try:
        # An earlier recovery passed its first check before the hold landed.
        async with chat.turns._session_launch_lock(SESSION):
            earlier = asyncio.create_task(chat.turns._start_persisted_turn(original.turn_id))
            await _until(lambda: bool(chat.turns._dispatching_starts), "the earlier start never reached the launch lock")
            with engine.begin() as conn:
                turn = deliveries.get_turn(conn, original.turn_id)
                turn = deliveries.mark_start_unknown(conn, original.turn_id, expected_version=turn["version"], receipt={})
                record_managed_cut(conn, turn, {"phase": "pending", "owner": managed_cut_identity(turn), "token": "old"})
        assert not await earlier and not launches
        await chat.turns.recover_durable_delivery_state(service_restart=True)
        await asyncio.gather(*chat.turns._owner_notices)
        assert any("could not confirm" in row["content_text"] for row in chat.notices())
        recovery = SessionDeliveryRecoveryHandler(chat.turns)
        for item in recovery.scan(limit=8, occupied=frozenset())[0]:
            if not item.cursor_only:
                await recovery.process(item)
        assert not launches
        assert (await chat.turns.cancel(SESSION, person_stop=True))["ok"]
        with engine.connect() as conn:
            assert deliveries.get_turn(conn, original.turn_id)["state"] == "terminal"
    finally:
        await chat.gateway.close()


@pytest.mark.parametrize("failure", ["context", "process", "offline", "offline-legacy", "second-managed-cut"])
async def test_a_joined_turn_can_retry_until_its_runner_actually_takes_over(engine, session, tmp_path, monkeypatch, failure):
    """MESSAGE-DELIVERY-360: A prepared generation survives a lost launch and transport wait."""
    import json

    from core import restart_resume
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.restart_resume import managed_cut, record_managed_cut
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service

    src = _source("src_handoff", "Model", protocol="openai_chat")
    outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=src.id)
    stream = BlockingLiveInvokeHandle(outcome)
    old = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[stream]))
    old.turns.MANAGED_RESTART_GRACE = 0
    chats = [old]

    def successor(answer=None):
        answer = answer or LiveInvokeHandle(outcome, (_body("openai_chat", True),))
        follower = LiveInvokeHandle(outcome, (_body("openai_chat", True),))
        chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[answer, follower]))
        chats.append(chat)
        return chat

    try:
        original = await old.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p3", content="original"), context=old.context(),
        )
        await asyncio.wait_for(stream.started.wait(), 3)
        await old.turns._join_pending_native_start(original.turn_id)
        if failure == "process":
            # One earlier real interruption consumed part of the restart budget.
            with engine.begin() as conn:
                turn = deliveries.get_turn(conn, original.turn_id)
                receipt = json.loads(turn["start_receipt_json"])
                receipt.update(restart_streak=1, restart_process="older", restart_response_seq=None)
                assert deliveries.cas_turn(
                    conn, original.turn_id, expected_version=turn["version"], expected_states=("active",),
                    values={"start_receipt_json": json.dumps(receipt)},
                )
        assert await old.turns.prepare_managed_restart("first")
        assert (await old.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p3", content="next"), context=old.context(),
        )).state == "queued"
        if failure == "second-managed-cut":
            second_stream = BlockingLiveInvokeHandle(outcome)
            chat = successor(second_stream)
            await chat.turns.recover_durable_delivery_state(service_restart=True)
            await asyncio.wait_for(second_stream.started.wait(), 3)
            await chat.turns._join_pending_native_start(original.turn_id)
            with engine.connect() as conn:
                turn = deliveries.get_turn(conn, original.turn_id)
                assert turn["runtime_turn_id"] and managed_cut(conn, turn)["phase"] == "consumed"
            chat.turns.MANAGED_RESTART_GRACE = 0
            old_recoveries = []
            adapter = chat.controller.agent_service.agents["vibey"]

            async def settle(_session):
                old_recoveries.append("settlement")

            with monkeypatch.context() as scope:
                scope.setattr(adapter, "_schedule_recovery", lambda: old_recoveries.append("scheduled"))
                scope.setattr(chat.turns, "_settle_vibey_session", settle)
                assert await chat.turns.prepare_managed_restart("second")
            assert not old_recoveries
            assert second_stream.cancelled.is_set()
            with engine.connect() as conn:
                assert managed_cut(conn, deliveries.get_turn(conn, original.turn_id))["phase"] == "joined"
            chat = successor()
        elif failure in {"offline", "offline-legacy"}:
            if failure == "offline-legacy":
                # Model the same lost runtime from a prior ordinary restart.
                with engine.begin() as conn:
                    turn = deliveries.get_turn(conn, original.turn_id)
                    record_managed_cut(conn, turn, None)
            chat = successor()
            with monkeypatch.context() as scope:
                scope.setattr(chat.turns, "_transport_can_deliver", lambda _platform: False)
                await chat.turns.recover_durable_delivery_state(service_restart=True)
                assert not chat.starts and not chat.turns.in_flight and chat.turns._reruns_awaiting_transport
                # No task is making progress during the grace. A second handoff is immediate.
                assert await asyncio.wait_for(chat.turns.prepare_managed_restart("offline"), 0.5)
            with engine.connect() as conn:
                cut = managed_cut(conn, deliveries.get_turn(conn, original.turn_id))
                assert cut is None if failure == "offline-legacy" else cut["phase"] == "joined"
            chat = successor()
        else:
            chat = successor()
            async def interrupted_launch(*args, **kwargs):
                raise asyncio.CancelledError

            resolve = chat.turns._delivery_context
            lookups = 0

            def fail_to_resolve(session_id):
                nonlocal lookups
                lookups += 1
                if lookups == 2:  # After rotation, while preparing the new runner.
                    raise OSError("temporary context lookup failure")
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
                turn = deliveries.get_turn(conn, original.turn_id)
                assert turn["runtime_turn_id"] is None and managed_cut(conn, turn)["phase"] == "ready"
            if failure == "process":
                assert deliveries.restart_receipt(turn)["restart_streak"] == 2
                monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "replacement-process")
                chat = successor()
        await chat.turns.recover_durable_delivery_state(service_restart=True)
        await chat.settled()
        assert chat.starts == ["", "next"]
        with engine.connect() as conn:
            assert deliveries.get_turn(conn, original.turn_id)["terminal_outcome"] == "completed"
    finally:
        for chat in chats:
            if handoff := chat.turns._managed_restart:
                await chat.turns.abort_managed_restart(handoff.token)
            await chat.gateway.close()


async def test_managed_cut_leaves_followup_behind_the_open_hosted_search(engine, session, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-360: The old runner must not insert a user row into a deferred search exchange."""
    from core.agent_core.messages import AssistantMessage, HostedAction, HostedNative, HostedRecord, HostedSummary, HostedToolBlock
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.agent_core.ai.test_anthropic_deferred import USE
    from tests.agent_core.fakes import ORIGIN
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _vibey_service

    source = _source("src_deferred", "Model", protocol="openai_chat")
    stream = BlockingLiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id))
    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source], handles=[stream]))
    chat.turns.MANAGED_RESTART_GRACE = 0
    adapter = chat.controller.agent_service.agents["vibey"]
    try:
        original = await chat.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p3", content="search"), context=chat.context(),
        )
        await asyncio.wait_for(stream.started.wait(), 3)
        await chat.turns._join_pending_native_start(original.turn_id)
        # The persisted shape is a native Anthropic search waiting on its next
        # request. Keep control of that next request at the real model read.
        exchange = AssistantMessage(
            (HostedToolBlock(id=USE["id"], tool="web_search", action=HostedAction(type="search", queries=("search",)),
                             record=HostedRecord(status="pending"),
                             native=HostedNative(source_id=source.id, payload=(USE,))),),
            origin=ORIGIN, stop_reason="tool_use", hosted_summary=HostedSummary(),
        )
        await SQLiteTranscriptStore(engine).append_response(SESSION, exchange, final=False, turn_id=original.turn_id)
        assert await adapter._deferred_continuation_open(SESSION)
        followup = await chat.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p1", content="follow-up"), context=chat.context(),
        )
        with engine.connect() as conn:
            added = deliveries.get_delivery(conn, followup.delivery_id)
            assert added["state"] == "accepted" and added["turn_id"] == original.turn_id
        old_recovery = []
        monkeypatch.setattr(adapter, "_schedule_recovery", lambda: old_recovery.append("scheduled"))
        assert await chat.turns.prepare_managed_restart("handoff")
        assert stream.cancelled.is_set()
        assert await adapter._deferred_continuation_open(SESSION)
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT context_seq FROM messages WHERE id=?", (added["message_id"],),
            ).scalar_one() is None
        assert not old_recovery
    finally:
        await chat.turns.abort_managed_restart("handoff")
        await chat.gateway.close()


@pytest.mark.parametrize("boundary", [
    "status", "dispatch-guard", "claim", "claim-timeout", "claim-commit-timeout", "withdraw-refused",
])
async def test_second_restart_fences_a_resume_before_it_can_dispatch(engine, session, tmp_path, monkeypatch, boundary):
    """MESSAGE-DELIVERY-360: Drained never precedes a late dispatch or an unconfirmed proof withdrawal."""
    import threading

    from sqlalchemy import event

    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.restart_resume import managed_cut
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service
    from tests.test_vibey_agent import _until

    src = _source("src_second_restart", "Model", protocol="openai_chat")
    outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=src.id)
    first_stream, forbidden_stream = BlockingLiveInvokeHandle(outcome), BlockingLiveInvokeHandle(outcome)
    first = _Chat(engine, tmp_path, _vibey_service(tmp_path, [src], handles=[first_stream]))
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
    worker = threading.local()

    def block_claim_commit(_conn):
        if getattr(worker, "claiming", False):
            loop.call_soon_threadsafe(entered.set)
            assert released_thread.wait(5), "the test did not release the SQLite commit"

    monkeypatch.setattr(middle.turns, "_settle_model_hub_turn", lambda *args: old_settlements.append(args))
    try:
        original = await first.turns.deliver(
            DeliveryRequest(session_id=SESSION, priority="p3", content="original"), context=first.context(),
        )
        await asyncio.wait_for(first_stream.started.wait(), 3)
        await first.turns._join_pending_native_start(original.turn_id)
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

        recovery = asyncio.create_task(middle.turns.recover_durable_delivery_state(service_restart=True))
        tasks.append(recovery)
        await asyncio.wait_for(entered.wait(), 3)
        with engine.connect() as conn:
            cut = managed_cut(conn, deliveries.get_turn(conn, original.turn_id))
            before_commit = boundary in ("status", "dispatch-guard", "claim-commit-timeout")
            assert cut["phase"] == ("ready" if before_commit else "consumed")
            expected = {**cut, "phase": "ready"}
        draining = asyncio.create_task(middle.turns.prepare_managed_restart("second"))
        tasks.append(draining)
        await _until(lambda: middle.turns.managed_restart_pause() is not None, "restart did not reach cutoff")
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
        await asyncio.wait_for(recovery, 3)
        await _until(lambda: not middle.turns.in_flight or forbidden_stream.started.is_set(),
                     "the interrupted resume did not give back ownership")
        assert not middle.starts and not forbidden_stream.started.is_set() and not old_settlements
        with engine.connect() as conn:
            turn = deliveries.get_turn(conn, original.turn_id)
            assert turn["state"] == "active"
            assert managed_cut(conn, turn) == (cut if boundary == "withdraw-refused" else expected)
        if boundary != "withdraw-refused":
            await latest.turns.recover_durable_delivery_state(service_restart=True)
            await latest.settled()
            assert latest.starts == ["", "next"]
    finally:
        release.set()
        released_thread.set()
        forbidden_stream.release()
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


@pytest.mark.reap_processes
@pytest.mark.parametrize('shell_boundary', ['running', 'before-deadline', 'during-join', 'group-exiting', 'group-lingers'])
async def test_managed_cut_never_kills_foreground_shell_and_resumes_after_proved_exit(
    engine, session, tmp_path, shell_boundary, monkeypatch,
):
    """MESSAGE-DELIVERY-360: A real shell's effects happen once, whether it is joined or unconfirmed."""
    import json
    import os
    import shlex

    from core.agent_core.tools import jobs as job_runtime
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.restart_resume import managed_cut
    from modules.agents.vibey.tools import local_tool_suite
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_needs_person_launch import _Chat
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service
    from tests.test_vibey_agent import _until

    if os.name == 'nt':
        pytest.skip('the fixture command is POSIX shell')
    sentinel = tmp_path / 'effect'
    release = tmp_path / 'release'
    command = f'printf x >> {shlex.quote(str(sentinel))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.05; done'
    call = json.dumps({'choices': [{'index': 0, 'delta': {'tool_calls': [{
        'index': 0, 'id': 'call_shell', 'type': 'function',
        'function': {'name': 'bash', 'arguments': json.dumps({'command': command})},
    }]}, 'finish_reason': None}]})
    chunks = (f'data: {call}\n\n'.encode(),
              b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
              b'data: [DONE]\n\n')
    source = _source('src_managed_shell', 'Model', protocol='openai_chat')
    response = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id)
    next_model = BlockingLiveInvokeHandle(response)
    old = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source], handles=[
        LiveInvokeHandle(response, chunks), next_model,
    ]))
    jobs_dir = tmp_path / 'managed-jobs'
    suite = local_tool_suite(str(jobs_dir))
    old.controller.agent_service.agents['vibey']._tool_suite = suite
    old.turns.MANAGED_RESTART_GRACE = 0
    new = None
    probes = []
    try:
        admitted = await old.turns.deliver(DeliveryRequest(session_id=SESSION, priority='p3', content='write once'),
                                          context=old.context())
        await _until(sentinel.exists, 'the original shell never performed its effect')
        (job,) = [path for path in jobs_dir.iterdir() if (path / 'meta.json').is_file()]
        original_task = old.turns.in_flight[SESSION].task
        if shell_boundary in {'before-deadline', 'group-exiting', 'group-lingers'}:
            release.touch()
            await asyncio.wait_for(next_model.started.wait(), 5)
            await _until(lambda: suite.jobs.exited_without_group(job.name), 'the wrapper process group did not exit')
        if shell_boundary in {'group-exiting', 'group-lingers'}:
            pgid = suite.jobs.meta(job.name)['process']['pgid']
            group_exists = job_runtime._group_exists

            def pending_exit(probed):
                if probed != pgid:
                    return group_exists(probed)
                probes.append(probed)
                if shell_boundary == 'group-exiting':
                    # A probe must not hold the same SQLite writer used to
                    # accept messages while the service is still online.
                    with engine.connect() as conn:
                        conn.exec_driver_sql("PRAGMA busy_timeout=0")
                        conn.exec_driver_sql("BEGIN IMMEDIATE")
                        conn.rollback()
                        conn.exec_driver_sql("PRAGMA busy_timeout=5000")
                return shell_boundary == 'group-lingers' or len(probes) <= 2

            monkeypatch.setattr(job_runtime, '_group_exists', pending_exit)
        drain = asyncio.create_task(old.turns.prepare_managed_restart('handoff'))
        if shell_boundary == 'during-join':
            await _until(lambda: old.turns.managed_restart_pause() is not None, 'restart did not enter proof window')
            release.touch()
        assert await drain
        shell_completed = shell_boundary != 'running'
        with engine.connect() as conn:
            turn = deliveries.get_turn(conn, admitted.turn_id)
            assert managed_cut(conn, turn)['phase'] == (
                'joined' if shell_completed and shell_boundary != 'group-lingers' else 'pending'
            )
        assert sentinel.read_text() == 'x'
        if shell_boundary == 'group-lingers':
            assert original_task.cancelled() and len(probes) >= 2
            return
        if shell_boundary == 'group-exiting':
            assert len(probes) >= 3
        if not shell_completed:
            assert not original_task.done()
            assert suite.jobs.status(job.name).state == 'running'
            release.touch()
            await _until(lambda: suite.jobs.status(job.name).state == 'exited', 'shell should exit normally')
            assert suite.jobs.stop_reason(job.name) is None
            assert not next_model.started.is_set()
            assert await old.turns.abort_managed_restart('handoff')
            with engine.connect() as conn:
                assert managed_cut(conn, deliveries.get_turn(conn, admitted.turn_id)) is None
            await asyncio.wait_for(next_model.started.wait(), 5)
            return
        assert original_task.cancelled()
        service = _vibey_service(tmp_path, [source], handles=[LiveInvokeHandle(response, (_body('openai_chat', True),))])
        new = _Chat(engine, tmp_path, service)
        new.controller.agent_service.agents['vibey']._tool_suite = suite
        await new.turns.recover_durable_delivery_state(service_restart=True)
        await new.settled()
        assert new.starts == [''] and sentinel.read_text() == 'x'
    finally:
        release.touch()
        await old.turns.abort_managed_restart('handoff')
        next_model.release()
        await old.gateway.close()
        if new is not None:
            await new.gateway.close()
