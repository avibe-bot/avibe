"""What a failed or stopped Turn accepted is handled by a Turn, once.

A message another Session, a Task or a Watch sends joins the running Turn. When that
Turn dies on a model error or is stopped, the message used to end with it: its
sender waited, or resent it by hand.
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, messages_service
from storage.models import agent_runs, messages, session_turns
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401

STOP_LINE = (
    "The user stopped the previous Turn. The messages below arrived during it. "
    "Do not resume the stopped work unless one of them asks for it."
)
UNATTRIBUTED_STOP_LINE = STOP_LINE.replace("The user stopped the previous Turn.", "The previous Turn was stopped.")
FAILED_LINE = "An earlier Turn ended with an error. The messages below may already have been handled."


def _merge(manager, text, *, harness=True):
    """One input accepted into the running Turn: a report from elsewhere, or the person's own."""
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    source = {"source": "harness", "author": "harness", "message_type": "harness"} if harness else {}
    accepted = asyncio.run(manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p1", content=text, **source), context=_context(),
    ))
    assert accepted.state == "accepted"
    return str(accepted.delivery_id)


@pytest.mark.parametrize("backend", ["claude", "codex", "vibey", "opencode"])
def test_archive_retires_a_joined_report_returned_to_the_queue_at_restart(managers, backend, monkeypatch):
    """A crash before Stop must neither replay a joined report nor block restore forever."""
    from core.controller import Controller
    from storage import workbench_sessions_service as sessions
    from storage.models import agent_sessions, session_turns
    from tests.test_session_delivery_fsm import _seed_session

    first, restarted, engine, _, starts = managers
    tid, _ = asyncio.run(_activate(first, text="long work"))
    _merge(first, "a report")
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(backend=backend))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_fsm").values(agent_backend=backend))
        sessions.archive_session(conn, "ses_fsm")
    controller = Controller.__new__(Controller)
    controller.session_turns = restarted
    restarted._active_identity = lambda *_args, **_kwargs: None

    if backend == "opencode":
        # Let a wrongly scheduled queue resume claim the report before the archive sweep.
        settle = restarted.fail_restored_backend_turn_async

        async def slow_cleanup(*args, **kwargs):
            result = await settle(*args, **kwargs)
            await asyncio.sleep(0.05)
            return result

        monkeypatch.setattr(restarted, "fail_restored_backend_turn_async", slow_cleanup)

    async def restart():
        await restarted.recover_durable_delivery_state(service_restart=True)
        _seed_session(engine, "ses_control")
        with engine.begin() as conn:
            store.enqueue_queued(conn, scope_id=None, session_id="ses_control", text="still wanted")
        await controller._settle_archived_orphans()
        with engine.begin() as conn:
            assert [item["dispatch_text"] for item in store.list_queued(conn, "ses_control")] == ["still wanted"]
            assert list(conn.scalars(select(session_turns.c.id).where(session_turns.c.session_id == "ses_fsm"))) == [tid]
            assert sessions.restore_session(conn, "ses_fsm")["status"] == "active"
        await restarted._resume_post_terminal("ses_fsm")

    asyncio.run(restart())
    assert [text for _, text in starts] == ["long work"]


def test_archived_queue_recovery_rolls_back_only_the_failing_chat(managers, monkeypatch, caplog):
    from core.controller import Controller
    from storage import session_reclaim, workbench_sessions_service as sessions
    from tests.test_session_delivery_fsm import _seed_session

    _, restarted, engine, _, _ = managers
    _seed_session(engine, "ses_other")
    with engine.begin() as conn:
        for sid in ("ses_fsm", "ses_other"):
            sessions.archive_session(conn, sid)
            store.enqueue_queued(conn, scope_id=None, session_id=sid, text="returned report")
    retire = session_reclaim.retire_session_delivery_owners
    attempted = []

    def fail_first(conn, sid):
        attempted.append(sid)
        retire(conn, sid)
        if len(attempted) == 1:
            raise RuntimeError("queue cleanup failed")

    monkeypatch.setattr(session_reclaim, "retire_session_delivery_owners", fail_first)
    controller = Controller.__new__(Controller)
    controller.session_turns = restarted
    asyncio.run(controller._settle_archived_orphans())
    assert "queue cleanup failed" in caplog.text
    failed, recovered = attempted
    with engine.connect() as conn:
        assert store.list_queued(conn, failed)
        assert not store.list_queued(conn, recovered)


def _run(engine, run_id, delivery_id, **values):
    now = store.utc_now_iso()
    with engine.begin() as conn:
        conn.execute(agent_runs.insert().values(**{
            "id": run_id, "run_type": "agent_run", "session_id": "ses_fsm", "status": "running",
            "created_at": now, "updated_at": now, "delivery_id": delivery_id, "cancel_requested": 0,
            "metadata_json": "{}", **values,
        }))


def _notice(conn, turn_id):
    return messages_service.append(
        conn, session_id="ses_fsm", scope_id=None, platform="avibe", author="agent", source="agent",
        message_type="notify", text="Backend interrupted",
        metadata={"event": "backend_failure", "backend": "codex", "turn_id": turn_id, "failure_id": f"turn:{turn_id}"},
    )


def _end(conn, turn_id, *, kind=None, stopped=False, notice=True):
    if notice and not stopped:
        _notice(conn, turn_id)
    return store.terminalize_turn(
        conn, turn_id, outcome="canceled" if stopped else "failed",
        settled_by="stopped" if stopped else "terminal_result", evidence_kind="terminal_result",
        evidence={"output_provenance": {"error_kind": kind, "turn_id": turn_id}, "settles_run": True},
    )


def _texts(conn):
    return [row["dispatch_text"] for row in store.list_queued(conn, "ses_fsm")]


def _run_delivery(conn, run_id):
    return conn.execute(select(agent_runs.c.delivery_id).where(agent_runs.c.id == run_id)).scalar_one()


def _start_next(conn):
    """The queue's next Turn takes everything waiting, as a drain would."""
    from core.session_turns import _segment_dispatch_text

    payloads = store.list_queued(conn, "ses_fsm")
    queue = [store.get_delivery(conn, row["id"]) for row in payloads]
    turn_id = store.new_turn_id()
    store.claim_start_batch(
        conn, turn_id=turn_id, session_id="ses_fsm", backend="codex", deliveries=queue,
        dispatch_text=_segment_dispatch_text(payloads),
    )
    turn = store.get_turn(conn, turn_id)
    store.bind_native_start(
        conn, turn_id, expected_version=turn["version"], runtime_key="next", runtime_turn_id="next",
        native_turn_id="next",
    )
    store.materialize_start_acceptance(conn, turn_id=turn_id, evidence={})
    return turn_id


@pytest.mark.parametrize(('ending', 'cancel_one'), [
    ('stopped', False), ('stopped', True), ('adapter_not_active', False), ('terminal_result', False),
])
def test_manager_stop_dispatches_surviving_reports_once(managers, ending, cancel_one):
    """Even a Stop that finds a dead adapter hands joined inputs to one successor."""
    from core.session_turns import Turn

    manager, _, engine, _, starts = managers
    hints = []
    original_run = manager._run

    async def capture(session_id, context, text, **kwargs):
        hints.append(list((context.platform_specific or {}).get("harness_hints") or []))
        await original_run(session_id, context, text, **kwargs)

    manager._run = capture

    async def exercise():
        turn_id, ctx = await _activate(manager, text="long work")
        manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
        joined = {}
        for name in ("first", "second"):
            accepted = await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p1", content=name, source="harness", author="harness", message_type="harness",
            ), context=_context())
            assert accepted.state == 'accepted'
            joined[name] = accepted.delivery_id
            _run(engine, name, accepted.delivery_id)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)
        try:
            if ending == 'adapter_not_active':
                async def dead_adapter(stop_context):
                    stop_context.platform_specific['stop_failure_reason'] = 'not_active'
                    return False

                manager.controller.command_handler.handle_stop = dead_adapter
                stopped = await manager.cancel('ses_fsm', person_stop=True)
                assert stopped['ok'] and stopped['status'] == 'stale_released'
                # The receipt starts the successor now. Bind the captured launch
                # before the extra resume below: fake_run installs no projection.
                from tests.test_quota_retry_completion import _accept
                assert len(starts) == 2
                with engine.begin() as conn:
                    _accept(conn, starts[1][0])
            elif ending == 'terminal_result':
                with engine.begin() as conn:
                    _end(conn, turn_id)
            else:
                stopped = await manager.cancel("ses_fsm", **({"agent_run_id": "first"} if cancel_one else {}))
                assert stopped["ok"], stopped
                manager._terminalize_durable_turn(turn_id, "canceled", settled_by="stopped", evidence_kind="terminal_result")
            with engine.connect() as conn:
                ended = store.get_turn(conn, turn_id)
                assert ended['settled_by'] == ending
                assert ended['terminal_outcome'] == ('failed' if ending == 'terminal_result' else 'canceled')
            assert not manager._terminalize_durable_turn(turn_id, "completed", settled_by="terminal_result", evidence_kind="terminal_result")["changed"]
        finally:
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
            manager.in_flight.pop("ses_fsm", None)
        await manager._resume_post_terminal("ses_fsm")
        # A Run cancellation can already have scheduled the owning runner.
        # Join its dispatch rather than closing the test loop underneath it.
        for _ in range(30):
            if len(starts) > 1:
                break
            await asyncio.sleep(0.01)
        return joined

    joined = asyncio.run(exercise())
    expected = "second" if cancel_one else "first\nsecond"
    with engine.connect() as conn:
        observed = [(r.id, r.status, r.cancel_requested, r.delivery_id) for r in conn.execute(select(agent_runs))]
        queue = store.list_queued(conn, "ses_fsm")
    # The reports' own text, once; the approved line comes first among the Harness lines.
    assert [text for _, text in starts] == ["long work", expected], (observed, queue)
    assert not queue
    carried = {rid: (status, did) for rid, status, _, did in observed if rid in expected.splitlines()}
    assert carried == {name: ('running', joined[name] + '~carry') for name in expected.splitlines()}
    if ending == 'stopped':
        assert hints[-1][0] == UNATTRIBUTED_STOP_LINE


def test_pending_failed_steer_only_enters_recovery_context_on_its_own_admission(managers):
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.test_agent_transcript import COMPACTION, _user

    manager, _, engine, _, _ = managers
    sid = "ses_fsm"
    transcript = SQLiteTranscriptStore(engine)
    failed, _ = asyncio.run(_activate(manager, text="independent request"))
    ids = [_merge(manager, name) for name in ("report A", "report B")]
    for row, name in zip(ids, ("report A", "report B")):
        asyncio.run(transcript.consume_input(sid, row, _user(name)))
    # A released checkpoint can keep an unchecked model-authored summary of the old inputs.
    # Load it once to leave a warm derived capsule on disk before creating the actual carry.
    stale = asyncio.run(transcript.append_payload(sid, "compaction", {
        **COMPACTION, "first_kept_seq": 2, "summarized_to_seq": 1, "checkpoint": "report B",
    }))
    assert stale in asyncio.run(transcript.load_for_run(sid)).entries
    with engine.begin() as conn:
        _end(conn, failed, kind="server")
    transcript = SQLiteTranscriptStore(engine)  # A restart must not trust the pre-upgrade capsule.
    epoch = None
    for index, (row, name) in enumerate(zip(ids, ("report A", "report B"))):
        carried = row + "~carry"
        with engine.begin() as conn:
            turn = store.new_turn_id()
            store.claim_start_batch(conn, turn_id=turn, session_id=sid, backend="vibey",
                                    deliveries=[store.get_delivery(conn, carried)], dispatch_text=name)
            current = store.get_turn(conn, turn)
            store.bind_native_start(conn, turn, expected_version=current["version"], runtime_key=turn,
                                    runtime_turn_id=turn, native_turn_id=turn)
            store.materialize_start_acceptance(conn, turn_id=turn, evidence={})
        asyncio.run(transcript.consume_input(sid, carried, _user(name)))
        runtime = asyncio.run(transcript.load_for_run(sid))
        assert runtime == asyncio.run(transcript.load_for_preview(sid))
        assert stale.row_id not in {entry.row_id for entry in runtime.entries}
        assert runtime.carry_projection and epoch in (None, runtime.carry_projection)
        epoch = runtime.carry_projection
        visible = [entry.row_id for entry in runtime.entries if entry.kind == "input"]
        assert visible == [item + "~carry" for item in ids[:index + 1]]
        with engine.begin() as conn:
            store.terminalize_turn(conn, turn, outcome="completed", settled_by="terminal_result",
                                   evidence_kind="terminal_result")
            assert [item["id"] for item in store.list_queued(conn, sid)] == [item + "~carry" for item in ids[index + 1:]]


def test_repeated_carry_suppresses_occurrences_not_matching_text_or_future_fork_work(managers):
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.carry_projection import fork_mask, read_projection
    from tests.test_agent_transcript import _session, _user
    from storage.models import agent_sessions

    manager, _, engine, _, _ = managers
    sid = "ses_fsm"
    transcript = SQLiteTranscriptStore(engine)
    failed, _ = asyncio.run(_activate(manager, text="human request"))
    unrelated = _merge(manager, "same", harness=False)
    report = _merge(manager, "same")
    for mid in (unrelated, report):
        asyncio.run(transcript.consume_input(sid, mid, _user("same")))
    with engine.begin() as conn:
        # A self-fork taken before settlement must not retroactively change later.
        bound = 2
        scope = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == sid)).scalar_one()
        _session(conn, "child_frozen", scope, {"fork_source_session_id": sid, "fork_source_context_seq": bound,
                 "fork_source_carry_mask": fork_mask(conn, sid, bound)})
        _end(conn, failed, kind="server")
        next_turn = _start_next(conn)
    asyncio.run(transcript.consume_input(sid, report + "~carry", _user("same")))
    with engine.begin() as conn:
        _end(conn, next_turn, kind="server")
        assert fork_mask(conn, sid, 3) == sorted([report, report + "~carry"])
        assert read_projection(conn, [(sid, None)]).identity
    assert [r.row_id for r in asyncio.run(transcript.load_for_preview(sid)).entries] == [unrelated]
    assert [r.row_id for r in asyncio.run(transcript.load_for_preview("child_frozen")).entries] == [unrelated, report]
    with engine.begin() as conn:
        _session(conn, "child_after", scope, {"fork_source_session_id": sid, "fork_source_context_seq": 3,
                 "fork_source_carry_mask": fork_mask(conn, sid, 3)})
    # The old cut remains addressable even though both its final occurrences are suppressed.
    for child, cut, expected in [("child_frozen", 2, [unrelated, report]), ("child_after", 3, [unrelated])]:
        runtime = asyncio.run(transcript.load_for_preview(child, context_seq=cut))
        assert [r.row_id for r in runtime.entries] == expected


def test_new_carry_invalidates_only_usage_anchors_measured_on_a_different_prefix(managers):
    from core.agent_core.harness.context import last_anchor
    from core.agent_core.harness.projection import context_view
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.test_agent_transcript import _assistant, _user

    manager, _, engine, _, _ = managers
    sid = "ses_fsm"
    transcript = SQLiteTranscriptStore(engine)
    failed, _ = asyncio.run(_activate(manager, text="ask"))
    report = _merge(manager, "large report")
    asyncio.run(transcript.consume_input(sid, report, _user("large report")))
    response = asyncio.run(transcript.append_response(sid, _assistant("noted"), final=False, request={"tokens": 5000}))
    with engine.begin() as conn:
        _end(conn, failed, kind="server")
    runtime = asyncio.run(transcript.load_for_run(sid))
    assert response.row_id in {r.row_id for r in runtime.entries}
    assert last_anchor(runtime.entries, context_view(runtime.entries)) is None
    stored = asyncio.run(transcript.append_response(sid, _assistant("fresh"), final=True,
                request={"tokens": 35, "carry_projection": runtime.carry_projection}))
    with engine.connect() as conn:
        content, meta = conn.execute(select(messages.c.content_json, messages.c.metadata_json).where(messages.c.id == stored.row_id)).one()
        # Released v1 reader requires exactly this request-facts shape.
        assert json.loads(content)["model"]["request"] == {"tokens": 35}
        assert json.loads(meta)["carry_projection"] == runtime.carry_projection
    fresh = asyncio.run(transcript.load_for_run(sid)).entries
    assert last_anchor(fresh, context_view(fresh)) is not None


def test_input_render_receipt_survives_without_changing_downgrade_payload(managers):
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.carry_members import RenderedInput
    from tests.test_agent_transcript import _user

    manager, _, engine, _, _ = managers
    asyncio.run(_activate(manager, text="ask"))
    mid = _merge(manager, "report")
    store = SQLiteTranscriptStore(engine)
    ordinary = _user("switch: report")
    stamped = RenderedInput(ordinary.content, handoff_chars=8)
    first = asyncio.run(store.consume_input("ses_fsm", mid, stamped))
    with engine.connect() as conn:
        content, meta = conn.execute(select(messages.c.content_json, messages.c.metadata_json).where(messages.c.id == mid)).one()
        assert set(json.loads(content)["model"]) == {"version", "message"}
        assert json.loads(meta)["carry_render"] == {"handoff_chars": 8}
    assert asyncio.run(store.consume_input("ses_fsm", mid, ordinary)).payload == first.payload


def test_clean_checkpoint_does_not_reconstruct_historical_carried_inputs(managers, monkeypatch):
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.carry_projection import CarryProjection
    from tests.test_agent_transcript import COMPACTION, _user

    manager, _, engine, _, _ = managers
    sid = "ses_fsm"
    transcript = SQLiteTranscriptStore(engine)
    failed, _ = asyncio.run(_activate(manager, text="ask"))
    report = _merge(manager, "historical bytes")
    asyncio.run(transcript.consume_input(sid, report, _user("historical bytes")))
    with engine.begin() as conn:
        _end(conn, failed, kind="server")
    epoch = asyncio.run(transcript.load_for_preview(sid)).carry_projection
    old_payload = {**COMPACTION, "first_kept_seq": 2, "summarized_to_seq": 1}
    checkpoint = asyncio.run(transcript.append_payload(sid, "compaction", {**old_payload, "carry_projection": epoch}))
    from storage.models import agent_events
    with engine.connect() as conn:
        content, meta = conn.execute(select(agent_events.c.content_json, agent_events.c.metadata_json).where(agent_events.c.id == checkpoint.row_id)).one()
        assert json.loads(content) == old_payload  # released v1 fixture, no new payload keys
        assert json.loads(meta)["carry_projection"] == epoch
    cut = asyncio.run(transcript.load_for_preview(sid, context_seq=checkpoint.context_seq))
    assert any(row.payload.get("carry_projection") == epoch for row in cut.entries)
    asyncio.run(transcript.load_for_run(sid))  # Certify once.
    monkeypatch.setattr(CarryProjection, "_survivor", lambda *a: pytest.fail("discarded payload reloaded"))
    assert asyncio.run(transcript.load_for_preview(sid)).carry_projection == epoch


def test_late_acceptance_of_report_after_stop_starts_it_once(managers):
    """The Turn and its last queue drain are over; the carried report still starts (#4010 review)."""
    manager, other, engine, _, starts = managers

    async def exercise():
        turn_id, _ = await _activate(manager)
        entered, release = asyncio.Event(), asyncio.Event()

        async def accept(*_):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        manager._steer = accept
        receipt = asyncio.create_task(manager.deliver(DeliveryRequest(
            session_id="ses_fsm", priority="p1", content="late report", source="harness", author="harness", message_type="harness",
        ), context=_context()))
        await entered.wait()
        other._terminalize_durable_turn(turn_id, "canceled", settled_by="stopped", evidence_kind="terminal_result", resume_successors=False)
        release.set()
        assert (await receipt).state == "accepted"
        for _ in range(50):
            if starts[-1][1] == "late report":
                break
            await asyncio.sleep(0.01)

    asyncio.run(exercise())
    assert [text for _, text in starts].count("late report") == 1


@pytest.fixture
def vibey_managers(managers):
    from storage.models import agent_sessions

    with managers[2].begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_fsm').values(
            agent_backend='vibey', agent_variant='vibey', agent_name='vibey',
        ))
    return managers


@pytest.mark.parametrize('sender', ['person', 'page', 'im', 'letter', 'letter_at_deadline'])
async def test_fresh_input_does_not_wait_for_a_backlog_of_unread_letters(vibey_managers, monkeypatch, sender):
    """A slow receipt for each old letter used to block the person's first claim indefinitely."""
    import threading

    manager, _, engine, _, _ = vibey_managers
    await _activate(manager)
    harness = dict(source='harness', author='harness', message_type='harness')
    with engine.begin() as conn:
        for index in range(12):
            body = f'old letter {index}'
            store.insert_delivery(
                conn, delivery_id=f'old-{index}', session_id='ses_fsm', priority='p1', state='queued',
                snapshot=store.message_snapshot(scope_id=None, session_id='ses_fsm', platform='avibe', text=body,
                                                native_message_id=f'origin-{index}', **harness),
                dispatch_text=body, history_event={'kind': store.TURN_CARRY_HISTORY_KIND, 'unread': True},
            )
    loop, release = asyncio.get_running_loop(), threading.Event()
    first = loop.create_future()
    persist = store.materialize_steer_acceptance

    def slow_store(conn, *, leader_delivery_id, **kwargs):
        if not release.is_set():
            loop.call_soon_threadsafe(first.set_result, leader_delivery_id)
            assert release.wait(5)
        return persist(conn, leader_delivery_id=leader_delivery_id, **kwargs)

    monkeypatch.setattr(store, 'materialize_steer_acceptance', slow_store)
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    if sender == 'page':
        harness['author_name'] = 'show_intent'
    elif sender == 'im':
        harness['metadata'] = {'scheduled_provenance': {'platform_specific': {'im_origin': 'room'}}}
    elif sender == 'letter_at_deadline':
        manager.INPUT_ORDER_SECONDS = 0
    request = DeliveryRequest(session_id='ses_fsm', priority='p1', content='new', delivery_id='new',
                              **({} if sender == 'person' else harness))
    sending = asyncio.create_task(manager.deliver(request, context=_context()))
    try:
        claimed = await asyncio.wait_for(first, 3)
        assert claimed.startswith('old-') if sender == 'letter' else claimed == 'new'
    finally:
        release.set()
        result = await asyncio.wait_for(sending, 5)
    assert result.state == 'accepted'


async def test_unread_interrupting_letter_returns_as_a_claimable_input(vibey_managers):
    """P0 is an interrupt command, not a priority the queue can dispatch."""
    manager, _, engine, _, _ = vibey_managers
    result = await manager.deliver(DeliveryRequest(
        session_id='ses_fsm', priority='p0', content='urgent', source='harness', author='harness', message_type='harness',
    ), context=_context())
    tid = result.turn_id
    with engine.begin() as conn:
        turn = store.get_turn(conn, tid)
        assert turn['backend'] == 'vibey'
        store.bind_native_start(conn, tid, expected_version=turn['version'], runtime_key=tid, runtime_turn_id=tid, native_turn_id=tid)
        store.materialize_start_acceptance(conn, turn_id=tid, evidence={})
        original = store.get_delivery(conn, result.delivery_id)
        assert original['priority'] == 'p0' and original['state'] == 'accepted'
        store.terminalize_turn(conn, tid, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result',
                               evidence={'output_provenance': {'error_kind': 'network', 'read_through': 0}})
        head = store.claimable_fifo_head(conn, 'ses_fsm')
        assert head and head['priority'] == 'p1' and head['submitted_at'] == original['submitted_at']
        assert head['dispatch_text'] == 'urgent' and store.turn_carry(head)['unread']


async def test_vibey_can_record_a_start_after_identity_lookup_failed(vibey_managers):
    from modules.agents.base import AGENT_RUNTIME_TURN_KEY, AGENT_RUNTIME_TURN_TOKEN

    manager, _, engine, _, starts = vibey_managers
    context = _context()
    result = await manager.deliver(DeliveryRequest(session_id='ses_fsm', priority='p1', content='first'), context=context)
    tid = result.turn_id
    context.platform_specific.update({'turn_token': tid, AGENT_RUNTIME_TURN_KEY: 'key', AGENT_RUNTIME_TURN_TOKEN: 'runtime'})

    def unavailable(*args):
        raise RuntimeError('identity temporarily unavailable')

    manager._active_identity = unavailable
    assert manager.schedule_native_start(context, backend='vibey', runtime_key='key', runtime_turn_id='runtime') is None
    manager._active_identity = lambda *_: (tid, 'native')
    manager.retry_vibey_start_receipt(context)
    await manager._join_session_native_start('ses_fsm')
    with engine.connect() as conn:
        assert store.get_delivery(conn, result.delivery_id)['state'] == 'accepted'
    assert len(starts) == 1


@pytest.mark.parametrize('outcome', ['failed', 'canceled'])
async def test_late_unread_letter_joins_the_running_successor_once(managers, outcome):
    """A late receipt used to leave the unread report behind every new steer, or lose it on success."""
    manager, other, engine, _, starts = managers
    origin, _ = await _activate(manager)
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def accept(backend, request):
        if request.expected_logical_turn_id == origin:
            entered.set()
            await release.wait()
        else:
            seen.append((request.expected_logical_turn_id, request.text))
        return steer_result(SteerOutcome.ACCEPTED)

    manager._steer = other._steer = accept
    letter = asyncio.create_task(manager.deliver(DeliveryRequest(
        session_id='ses_fsm', priority='p1', content='late report', source='harness', author='harness', message_type='harness',
    ), context=_context()))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        with engine.begin() as conn:
            conn.execute(session_turns.update().where(session_turns.c.id == origin).values(backend='vibey'))
            store.terminalize_turn(conn, origin, outcome=outcome, evidence_kind='terminal_result',
                                   settled_by='stopped' if outcome == 'canceled' else 'terminal_result')
        successor, _ = await _activate(other, text='already working', priority='p1')
        with engine.begin() as conn:
            conn.execute(session_turns.update().where(session_turns.c.id == successor).values(backend='vibey'))
    finally:
        release.set()
        result = await letter
    assert result.state == 'accepted'
    await asyncio.gather(manager._resume_post_terminal('ses_fsm'), other._resume_post_terminal('ses_fsm'))
    # The receipt also woke an independent drainer. Wait for the winning
    # writer, not the two losing admissions, to commit its receipt.
    async def accepted():
        while True:
            with engine.connect() as conn:
                copy = store.get_delivery(conn, result.delivery_id + '~carry')
            if copy and copy['state'] == 'accepted':
                return copy
            await asyncio.sleep(0.01)

    copy = await asyncio.wait_for(accepted(), 3)
    with engine.connect() as conn:
        assert copy and copy['priority'] == 'p1' and copy['submitted_at'] == store.get_delivery(conn, result.delivery_id)['submitted_at']
        assert copy['turn_id'] == successor and copy['state'] == 'accepted'
    assert seen == [(successor, 'late report')]
    assert len(starts) == 2


def _complete(conn, turn_id):
    turn = store.get_turn(conn, turn_id)
    store.bind_native_start(conn, turn_id, expected_version=turn["version"], runtime_key=turn_id,
                            runtime_turn_id=turn_id, native_turn_id=turn_id)
    store.materialize_start_acceptance(conn, turn_id=turn_id, evidence={})
    store.terminalize_turn(conn, turn_id, outcome="completed", settled_by="terminal_result",
                           evidence_kind="terminal_result")


def test_claude_clear_takes_over_unanswered_stop_and_carries_the_report(managers):
    from types import SimpleNamespace

    from core.session_turns import Turn
    from modules.agents.claude_agent import ClaudeAgent
    from tests.test_claude_agent_sessions import _StubController

    manager, _, engine, _, _ = managers
    turn_id, ctx = asyncio.run(_activate(manager))
    report = _merge(manager, "joined report")
    _run(engine, "report", report)
    key = "wechat_o9:/tmp/work"
    controller = _StubController()
    agent = ClaudeAgent(controller)
    entered = asyncio.Event()

    async def interrupt():
        entered.set()
        await asyncio.Event().wait()

    async def signal(context):
        request = SimpleNamespace(context=context, composite_session_id=key, stop_failure_reason=None)
        handled = await agent.handle_stop(request)
        context.platform_specific["stop_failure_reason"] = request.stop_failure_reason
        return handled

    async def emit(context, kind, text, **options):
        manager.on_terminal_result(context, is_error=False, settled_by=options["output"].settled_by)
        manager.on_terminal_delivery_complete(context)

    controller.emit_agent_message = AsyncMock(side_effect=emit)
    client = controller.claude_sessions[key] = SimpleNamespace(interrupt=interrupt, disconnect=AsyncMock())
    agent._pending_requests[key] = [SimpleNamespace(context=ctx)]
    agent._remove_ack_reaction = AsyncMock()
    agent._remove_specific_pending_reaction = AsyncMock()
    manager.controller.command_handler.handle_stop = signal

    async def exercise():
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(task=holder, context=ctx, logical_turn_id=turn_id)
        stopping = asyncio.create_task(manager.cancel("ses_fsm", person_stop=True, wait_for_interrupt=True))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert await asyncio.wait_for(agent.clear_sessions("wechat-user"), 2) == 1
            result = await asyncio.wait_for(stopping, 2)
            assert result["ok"] and not result.get("joined_existing_interrupt")
            await manager._join_session_terminal("ses_fsm")
        finally:
            stopping.cancel()
            holder.cancel()
            await asyncio.gather(stopping, holder, return_exceptions=True)
            manager.in_flight.pop("ses_fsm", None)

    asyncio.run(exercise())
    client.disconnect.assert_awaited_once()
    controller.emit_agent_message.assert_awaited_once()
    call = controller.emit_agent_message.await_args
    assert (call.args[1], call.kwargs["level"], call.kwargs["output"].settled_by) == ("result", "silent", "stopped")
    with engine.connect() as conn:
        assert store.get_turn(conn, turn_id)["settled_by"] == "stopped"
        assert _run_delivery(conn, "report") == report + "~carry"


@pytest.mark.parametrize("by_person", [True, False])
def test_a_stopped_turn_carries_what_other_sessions_sent_and_nothing_else(managers, by_person):
    """Only a person's recorded Stop is told as the user's; an Agent can cancel a Run too."""
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="selected work"))
    if by_person:
        with engine.begin() as conn:
            conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(
                control_mode="stop_only", control_state="waiting_terminal", control_receipt_outcome="accepted",
                control_receipt_json='{"origin":"person_stop","kind":"stop_receipt"}',
            ))
    first = _merge(manager, "first report")
    _merge(manager, "the person's own note", harness=False)
    _merge(manager, "second report")
    _run(engine, "run-first", first)
    for _ in range(2):  # a repeated terminal write carries nothing twice
        with engine.begin() as conn:
            _end(conn, turn_id, stopped=True)
    with engine.begin() as conn:
        assert _texts(conn) == ["first report", "second report"]
        carried = store.list_queued(conn, "ses_fsm")
        # The sender's Run goes on with the carried input, and the original keeps its Turn.
        assert _run_delivery(conn, "run-first") == carried[0]["id"]
        assert all(row["state"] == "accepted" for row in store.deliveries_for_turn(conn, turn_id))
        successor = _start_next(conn)
        shown = conn.execute(
            select(messages.c.content_text, messages.c.metadata_json)
            .where(messages.c.id == store.get_turn(conn, successor)["initial_delivery_id"])
        ).one()
        sent = store.get_turn(conn, successor)["dispatch_text"]
    # The person sees the reports once, labelled as a carry in their language by the Web
    # (``turn_carry``); the Agent reads the approved line as a Harness line. Nothing
    # rewrites the inputs' text, and the stopped work is in neither.
    assert shown.content_text == "first report\nsecond report"
    assert json.loads(shown.metadata_json)["turn_carry"] == ("stopped" if by_person else "stopped_unattributed")
    assert sent == "first report\nsecond report"
    line = store.turn_carry_line([{"metadata": json.loads(shown.metadata_json)}])
    assert line == (STOP_LINE if by_person else UNATTRIBUTED_STOP_LINE)


@pytest.mark.parametrize("kind", ["auth", "rate_limit", "context_overflow", "invalid_request", None])
def test_a_failure_that_will_repeat_carries_the_reports_and_not_its_request(managers, kind):
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="initial request"))
    _merge(manager, "collateral report")
    _merge(manager, "the person's own note", harness=False)
    with engine.begin() as conn:
        assert "automatic_retry_delivery_id" not in _end(conn, turn_id, kind=kind)
        assert _texts(conn) == ["collateral report"]
        assert store.turn_carry_line(store.list_queued(conn, "ses_fsm")) == (
            "An earlier Turn ended with an error. The user's last message and the messages below "
            "may already have been handled."
        )
        successor = _start_next(conn)
        assert store.get_turn(conn, successor)["dispatch_text"] == "collateral report"
        # The carried input had its one replay: a second failure sends nothing again.
        _end(conn, successor, kind=kind)
        assert _texts(conn) == []


def test_run_outage_wait_is_a_read_only_lookup_of_the_current_delivery(managers):
    """A retained Delivery can outlive a Run; reading the hold cannot wake either Session."""
    from sqlalchemy import event

    _, _, engine, reader, _ = managers
    for run_id, values in (
        ("active", {"status": "processing"}), ("done", {"status": "succeeded"}), ("canceling", {"cancel_requested": 1}),
    ):
        with engine.begin() as conn:
            held = store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text="retained")
            store.park_outage_action_delivery(conn, held["id"], ("codex", "model"), state="queued")
        _run(engine, run_id, held["id"], **values)
    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        assert statement.lstrip().upper().startswith("SELECT")
        plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    with reader.connect() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        assert store.run_waits_for_outage_recovery(conn, "active")
        for run_id in ("done", "canceling", "missing"):
            assert not store.run_waits_for_outage_recovery(conn, run_id)
    for table in ("agent_runs", "message_deliveries", "agent_sessions"):
        assert any(f"SEARCH {table} " in plan and "id=?" in plan for plan in plans), plans
    assert not any("SCAN " in plan or "TEMP B-TREE" in plan for plan in plans), plans


@pytest.mark.parametrize("kind", ["server", "network", "overloaded", "stalled"])
def test_provider_failure_parks_after_three_successors_without_losing_sender_run(managers, kind):
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    original = _merge(manager, "report")
    _run(engine, "run-report", original)
    with engine.begin() as conn:
        for attempt in range(4):
            _end(conn, turn_id, kind=kind)
            queue = store.list_queued(conn, "ses_fsm")
            assert len(queue) == 1
            carried = store.get_delivery(conn, queue[0]["id"])
            assert _run_delivery(conn, "run-report") == carried["id"]
            assert store.turn_carry(carried)["original_id"] == original
            assert store.can_start_carried_batch(conn, "ses_fsm", [carried]) == (attempt < 3)
            if attempt < 3:
                turn_id = _start_next(conn)
        assert not store.run_waits_for_outage_recovery(conn, "run-report"), "generic parking needs fresh input"
        # New work starts first and releases the parked report into the next Turn;
        # a parked report never wakes the Session itself.
        assert store.claimable_fifo_head(conn, "ses_fsm") is None
        store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text="new work")
        head = store.get_delivery(conn, store.claimable_fifo_head(conn, "ses_fsm")["id"])
        assert head["dispatch_text"] == "new work"
        assert not store.can_start_carried_batch(conn, "ses_fsm", [carried])
        fresh = store.new_turn_id()
        store.claim_start_batch(conn, turn_id=fresh, session_id="ses_fsm", backend="codex",
                                deliveries=[head], dispatch_text="new work")
        _complete(conn, fresh)
        carried = store.get_delivery(conn, carried["id"])
        assert store.can_start_carried_batch(conn, "ses_fsm", [carried])
        nxt = store.new_turn_id()
        store.claim_start_batch(conn, turn_id=nxt, session_id="ses_fsm", backend="codex",
                                deliveries=[carried], dispatch_text="report")
        turn = store.get_turn(conn, nxt)
        store.bind_native_start(conn, nxt, expected_version=turn["version"], runtime_key="renew",
                                runtime_turn_id="renew", native_turn_id="renew")
        store.materialize_start_acceptance(conn, turn_id=nxt, evidence={})
        _end(conn, nxt, kind=kind)
        # Parked again, waiting for the next new work: no loop on the old wake.
        assert store.claimable_fifo_head(conn, "ses_fsm") is None
        assert _run_delivery(conn, "run-report") == store.list_queued(conn, "ses_fsm")[0]["id"]


def test_new_work_sent_straight_into_an_idle_session_releases_parked_inputs(managers):
    """A message that starts a Turn without waiting in the queue (P1 into an idle
    Session, a replacement) releases parked inputs too (#4010 review)."""
    manager, _, engine, _, starts = managers
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    _merge(manager, "report")
    with engine.begin() as conn:
        for attempt in range(4):
            _end(conn, turn_id, kind="network")
            if attempt < 3:
                turn_id = _start_next(conn)
        assert store.claimable_fifo_head(conn, "ses_fsm") is None
    asyncio.run(manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p1", content="fresh"), context=_context()))
    with engine.connect() as conn:
        parked = store.list_queued(conn, "ses_fsm")
        assert [row["dispatch_text"] for row in parked] == ["report"]
        assert store.can_start_carried_batch(conn, "ses_fsm", [store.get_delivery(conn, parked[0]["id"])])


@pytest.mark.parametrize("kind,carried", [("overloaded", {"run-report"}), ("auth", {"run-report"})])
def test_the_failing_turn_does_not_settle_a_run_that_goes_on(managers, kind, carried):
    from storage.background import SQLiteBackgroundTaskStore

    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="initial request"))
    report = _merge(manager, "collateral report")
    with engine.begin() as conn:
        initial = store.get_turn(conn, turn_id)["initial_delivery_id"]
    _run(engine, "run-initial", initial)
    _run(engine, "run-report", report)
    background = SQLiteBackgroundTaskStore(Path(engine.url.database))
    provenance = {"turn_id": turn_id, "error_kind": kind}

    def record():
        background.record_turn_terminal_outputs(
            ["run-initial", "run-report"], output_id="terminal", text="failed", terminal_status="failed",
            provenance=provenance,
        )
        with engine.connect() as conn:
            return {
                row.id for row in conn.execute(select(agent_runs.c.id, agent_runs.c.status)) if row.status == "running"
            }

    try:
        # The failure is recorded before the Turn ends, and may be recorded again after.
        assert record() == carried
        with engine.begin() as conn:
            _end(conn, turn_id, kind=kind)
        assert record() == carried
    finally:
        background.close()


def _fail_through_manager(manager, turn_id, kind):
    with manager._sqlite_engine().begin() as conn:
        _notice(conn, turn_id)
    return manager._terminalize_durable_turn(
        turn_id, "failed", settled_by="terminal_result", evidence_kind="terminal_result",
        evidence={"output_provenance": {"error_kind": kind, "turn_id": turn_id}, "settles_run": True},
        resume_successors=False,
    )


@pytest.mark.parametrize("sender", [
    {"callback_session_id": "ses_sender", "source_kind": "agent", "source_actor": "ses_sender"},
    # A report that arrived as another Session's callback names its sender in metadata only.
    {"source_kind": "callback", "source_actor": "parent", "metadata_json": '{"source_session_id": "ses_sender"}'},
])
def test_a_parked_input_tells_its_sender_once_not_to_resend(managers, sender):
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_sender")
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    original = _merge(manager, "report")
    _run(engine, "run-report", original, **sender)
    notices = []
    for attempt in range(5):
        assert _fail_through_manager(manager, turn_id, "overloaded")["changed"]
        with engine.begin() as conn:
            notices.append(conn.execute(
                select(agent_runs.c.prompt, agent_runs.c.session_id).where(agent_runs.c.parent_run_id == "run-report")
            ).all())
            if attempt < 4:
                if attempt == 3:  # parked: new work starts a Turn and releases it
                    store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text="new work")
                    head = store.get_delivery(conn, store.claimable_fifo_head(conn, "ses_fsm")["id"])
                    assert head["dispatch_text"] == "new work"
                    fresh = store.new_turn_id()
                    store.claim_start_batch(conn, turn_id=fresh, session_id="ses_fsm", backend="codex",
                                            deliveries=[head], dispatch_text="new work")
                    _complete(conn, fresh)
                payloads = [p for p in store.list_queued(conn, "ses_fsm") if p["dispatch_text"] == "report"]
                assert store.claimable_fifo_head(conn, "ses_fsm")["id"] == payloads[0]["id"]
                turn_id = store.new_turn_id()
                store.claim_start_batch(conn, turn_id=turn_id, session_id="ses_fsm", backend="codex",
                                        deliveries=[store.get_delivery(conn, payloads[0]["id"])], dispatch_text="report")
                turn = store.get_turn(conn, turn_id)
                store.bind_native_start(conn, turn_id, expected_version=turn["version"], runtime_key="r",
                                        runtime_turn_id="r", native_turn_id="r")
                store.materialize_start_acceptance(conn, turn_id=turn_id, evidence={})
    # Nothing for the three successors, one notice at parking, none when it parks again.
    assert [len(rows) for rows in notices] == [0, 0, 0, 1, 1]
    # The approved sentence, then the sender's own input, by its original id.
    assert notices[-1] == [(f"{store.TURN_CARRY_PARKED_NOTICE}\n{original}", "ses_sender")]
    with engine.connect() as conn:
        assert conn.execute(select(agent_runs.c.status).where(agent_runs.c.id == "run-report")).scalar_one() == "running"


def _notices_to(engine, session_id):
    with engine.connect() as conn:
        return conn.execute(
            select(agent_runs.c.prompt, agent_runs.c.source_actor)
            .where(agent_runs.c.session_id == session_id, agent_runs.c.source_actor.like("%:turn-carry-%"))
        ).all()


@pytest.mark.parametrize('outage', [True, False])
def test_cold_sender_does_not_undo_other_settlement_and_gets_one_retry(managers, outage):
    from tests.test_archive_reads import AT, freeze
    from tests.test_read_only_query_recall import _message
    from tests.test_session_delivery_fsm import _seed_session

    manager, restarted, engine, _, _ = managers
    senders = ['ses_cold', 'ses_hot']
    turn, _ = asyncio.run(_activate(manager, text='human request'))
    for sender in senders:
        _seed_session(engine, sender)
        _run(engine, 'run-' + sender, _merge(manager, 'report from ' + sender),
             callback_session_id=sender, callback_status='pending')
    with engine.begin() as conn:
        _message(conn.connection.driver_connection, 'old', 'ses_cold', 'user', 'user', 'prior context', AT)
    cold = freeze(Path(engine.url.database), 'ses_cold')
    parked = cold.rename(cold.with_suffix('.away'))
    if outage:
        with engine.begin() as conn:
            manager._record_outage_action_summary(conn, 'ses_fsm', turn, run_ids=['run-' + sid for sid in senders])
        assert manager.flush_outage_action_summaries()
    else:
        _fail_through_manager(manager, turn, 'auth')
        with engine.begin() as conn:
            successor = _start_next(conn)
        _fail_through_manager(manager, successor, 'auth')

    def callbacks():
        with engine.connect() as conn:
            return conn.execute(select(agent_runs.c.session_id, agent_runs.c.parent_run_id)
                                .where(agent_runs.c.source_kind == 'callback').order_by(agent_runs.c.session_id)).all()

    assert callbacks() == [('ses_hot', 'run-ses_hot')]
    assert not manager.flush_outage_action_summaries()
    parked.rename(cold)
    assert restarted.has_ready_outage_action_summaries()
    assert restarted.flush_outage_action_summaries()
    assert not restarted.flush_outage_action_summaries()
    assert callbacks() == [(sid, 'run-' + sid) for sid in senders]
    with engine.connect() as conn:
        assert conn.scalar(select(messages.c.content_text).where(messages.c.id == 'old')) == 'prior context'


def test_a_second_failure_routes_harness_input_to_sender_callback_with_no_chat_notice(managers):
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_sender")
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    report = _merge(manager, "FYI: rc3 froze at deb40297")
    _run(engine, "run-report", report, callback_session_id="ses_sender", callback_status="pending")
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    with engine.connect() as conn:
        rows = conn.execute(select(messages.c.content_text, messages.c.metadata_json).where(messages.c.type == "notify")).all()
        parent = conn.execute(
            select(agent_runs.c.callback_status, agent_runs.c.callback_run_id)
            .where(agent_runs.c.id == "run-report")
        ).one()
    owner = [row for row in rows if json.loads(row.metadata_json).get("event") == "turn_carry_exhausted"]
    # Harness input with a sender Session gets no line in the person's chat.
    assert owner == []
    # The sender gets its own failure callback once, naming the first words and never the raw id.
    notices = _notices_to(engine, "ses_sender")
    assert notices == [
        (
            store.TURN_CARRY_EXHAUSTED_NOTICE.format(inputs='"FYI: rc3 froze at deb40297"'),
            "run-report:turn-carry-exhausted",
        ),
    ]
    assert report not in notices[0][0]
    assert parent.callback_status == "sent" and parent.callback_run_id


def test_exhausted_carry_chat_notice_names_sender_and_first_words_never_raw_id(managers):
    """When an exhausted input cannot route back to a sender Session (e.g. an IM user or
    deleted/unresolved sender), the chat notice names who sent it and its opening words,
    never a raw id, and does not ask the person to resend someone else's message."""
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    im_delivery = str(asyncio.run(manager.deliver(DeliveryRequest(
        session_id="ses_fsm",
        priority="p1",
        content="Please check the latest release notes and let me know if anything is missing from the changelog",
        source="harness",
        author="harness",
        message_type="harness",
        metadata={
            "scheduled_provenance": {
                "platform_specific": {
                    "im_origin": {
                        "platform": "lark",
                        "room": "lark::channel::oc_123",
                        "channel_id": "oc_123",
                        "message_id": "om_999",
                        "sender_id": "ou_abc123",
                        "sender_name": "Alice",
                        "role": "member",
                        "is_reply": False,
                        "body_chars": 95,
                    }
                }
            }
        },
    ), context=_context())).delivery_id)
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    with engine.connect() as conn:
        rows = conn.execute(select(messages.c.content_text, messages.c.metadata_json).where(messages.c.type == "notify")).all()
    owner = [row for row in rows if json.loads(row.metadata_json).get("event") == "turn_carry_exhausted"]
    assert len(owner) == 1
    text = owner[0].content_text
    assert "Alice" in text
    assert "Please check the latest release notes" in text
    assert "…" in text
    assert im_delivery not in text
    assert "ou_abc123" not in text
    assert "resend" not in text.lower()
    assert "send them again" not in text.lower()
    assert json.loads(owner[0].metadata_json)["input_ids"] == [im_delivery]


def test_exhausted_carry_chat_notice_asks_resend_only_for_owners_own_messages(managers):
    """Owner's own carried input asks to resend; mixed asks to resend only their own;
    Harness/other input without a sender Session never asks the owner to resend it."""
    from core.session_turns import SessionTurnManager

    manager, _, engine, _, _ = managers
    with engine.begin() as conn:
        # Owner-only input (e.g. a show_intent or user-authored snapshot)
        owner_snap = json.dumps({
            "source": "user",
            "author": "user",
            "type": "user",
            "content_text": "Ship the hotfix before dinner",
            "metadata_json": "{}",
            "content_json": "{}",
        })
        other_snap = json.dumps({
            "source": "harness",
            "author": "harness",
            "type": "harness",
            "content_text": "Scheduled build finished with warnings",
            "metadata_json": json.dumps({
                "scheduled_provenance": {
                    "platform_specific": {
                        "task_trigger_kind": "scheduled",
                        "task_definition_name": "Nightly check",
                    }
                }
            }),
            "content_json": "{}",
        })
        manager._record_turn_carry_notices(
            conn, "ses_fsm", "trn_owner_only",
            {
                "exhausted_input_ids": ["msg_00662owner0001"],
                "exhausted_inputs": {
                    "msg_00662owner0001": {
                        "input": "msg_00662owner0001",
                        "snapshot_json": owner_snap,
                        "dispatch_text": "Ship the hotfix before dinner",
                        "run_ids": [],
                    }
                },
                "exhausted_runs": {},
                "parked_runs": {},
                "outage_runs": {},
            },
        )
        manager._record_turn_carry_notices(
            conn, "ses_fsm", "trn_mixed",
            {
                "exhausted_input_ids": ["msg_00662owner0002", "msg_00662other0002"],
                "exhausted_inputs": {
                    "msg_00662owner0002": {
                        "input": "msg_00662owner0002",
                        "snapshot_json": owner_snap,
                        "dispatch_text": "Ship the hotfix before dinner",
                        "run_ids": [],
                    },
                    "msg_00662other0002": {
                        "input": "msg_00662other0002",
                        "snapshot_json": other_snap,
                        "dispatch_text": "Scheduled build finished with warnings",
                        "run_ids": [],
                    },
                },
                "exhausted_runs": {},
                "parked_runs": {},
                "outage_runs": {},
            },
        )
        rows = conn.execute(
            select(messages.c.content_text, messages.c.metadata_json)
            .where(messages.c.type == "notify")
            .order_by(messages.c.created_at, messages.c.id)
        ).all()
    by_turn = {
        json.loads(row.metadata_json).get("turn_id"): row.content_text
        for row in rows
        if json.loads(row.metadata_json).get("event") == "turn_carry_exhausted"
    }
    owner_only_text = by_turn["trn_owner_only"]
    assert "You" in owner_only_text and "Ship the hotfix before dinner" in owner_only_text
    assert "resend your message" in owner_only_text
    assert "msg_00662owner0001" not in owner_only_text

    mixed_text = by_turn["trn_mixed"]
    assert "You" in mixed_text and "Nightly check" in mixed_text
    assert "resend your own message" in mixed_text
    assert "msg_00662owner0002" not in mixed_text and "msg_00662other0002" not in mixed_text
    assert isinstance(SessionTurnManager._carry_notice_snippet("a\nb\tc"), str)


def test_exhausted_carry_with_archived_sender_leaves_no_chat_notice_and_no_callback(managers):
    """A Harness input from another Session never leaves a line in the person's chat
    even if its sender Session was archived before the carry exhausted."""
    from storage.models import agent_sessions
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_archived_sender")
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "ses_archived_sender")
            .values(status="archived", title="IM Release Lead")
        )
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    report = _merge(manager, "FYI: rc3 froze at deb40297")
    _run(engine, "run-archived", report, callback_session_id="ses_archived_sender")
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    with engine.connect() as conn:
        rows = conn.execute(select(messages.c.content_text, messages.c.metadata_json).where(messages.c.type == "notify")).all()
    owner = [row for row in rows if json.loads(row.metadata_json).get("event") == "turn_carry_exhausted"]
    assert owner == []
    assert _notices_to(engine, "ses_archived_sender") == []


def test_exhausted_carry_for_self_owned_task_stays_in_chat_with_label_and_no_id(managers):
    """A Task created in and targeting the same Session has no separate sender Session to
    receive a callback; when its carry is spent, the chat notice names the Task and its
    opening words, never a raw id, and does not ask the person to resend it."""
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="human request"))
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    report = str(asyncio.run(manager.deliver(DeliveryRequest(
        session_id="ses_fsm",
        priority="p1",
        content="Check nightly backup status and alert on errors",
        source="harness",
        author="harness",
        message_type="harness",
        metadata={
            "scheduled_provenance": {
                "platform_specific": {
                    "task_trigger_kind": "scheduled",
                    "task_definition_name": "Nightly backup",
                }
            }
        },
    ), context=_context())).delivery_id)
    _run(
        engine,
        "run-self-task",
        report,
        run_type="scheduled",
        source_kind="scheduler",
        source_actor="task_self",
        metadata_json=json.dumps({"created_by": {"kind": "caller_context", "caller": {"session_id": "ses_fsm"}}}),
    )
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    with engine.connect() as conn:
        rows = conn.execute(select(messages.c.content_text, messages.c.metadata_json).where(messages.c.type == "notify")).all()
    owner = [row for row in rows if json.loads(row.metadata_json).get("event") == "turn_carry_exhausted"]
    assert len(owner) == 1
    text = owner[0].content_text
    assert "Scheduled task (Nightly backup)" in text
    assert "Check nightly backup status" in text
    assert report not in text
    assert "ses_fsm" not in text
    assert "resend" not in text.lower()
    assert _notices_to(engine, "ses_fsm") == []


def test_exhausted_carry_chat_notice_zh_names_sender_and_first_words_without_ids(managers):
    """Chinese localization matches the same rules: names sender and first words, never raw ids,
    and asks to resend only the person's own message."""
    manager, _, engine, _, _ = managers
    manager._controller_language = lambda: "zh"
    with engine.begin() as conn:
        im_snap = json.dumps({
            "source": "harness",
            "author": "harness",
            "type": "harness",
            "content_text": "请帮忙确认一下最新的发布说明是否已经补齐",
            "metadata_json": json.dumps({
                "scheduled_provenance": {
                    "platform_specific": {
                        "im_origin": {
                            "platform": "lark",
                            "room": "lark::channel::oc_123",
                            "channel_id": "oc_123",
                            "message_id": "om_999",
                            "sender_id": "ou_abc123",
                            "sender_name": "张三",
                            "role": "member",
                            "is_reply": False,
                            "body_chars": 20,
                        }
                    }
                }
            }),
            "content_json": "{}",
        })
        manager._record_turn_carry_notices(
            conn, "ses_fsm", "trn_zh_im",
            {
                "exhausted_input_ids": ["msg_00662zh00001"],
                "exhausted_inputs": {
                    "msg_00662zh00001": {
                        "input": "msg_00662zh00001",
                        "snapshot_json": im_snap,
                        "dispatch_text": "> 请帮忙确认一下最新的发布说明是否已经补齐",
                        "run_ids": [],
                    }
                },
                "exhausted_runs": {},
                "parked_runs": {},
                "outage_runs": {},
            },
        )
        rows = conn.execute(
            select(messages.c.content_text, messages.c.metadata_json)
            .where(messages.c.type == "notify")
        ).all()
    owner = [row for row in rows if json.loads(row.metadata_json).get("event") == "turn_carry_exhausted"]
    assert len(owner) == 1
    text = owner[0].content_text
    assert "张三" in text
    assert "请帮忙确认一下最新的发布说明是否已经补齐" in text
    assert "msg_00662zh00001" not in text
    assert "ou_abc123" not in text
    assert "请重新发送" not in text


def test_a_retry_press_is_not_blocked_or_made_stale_by_parked_inputs(managers):
    from core.backend_failure_retry import _validate_boundary, admission_denial
    from tests.backend_failure_retry_helpers import reserve_failure_retry

    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager, text="request"))
    _merge(manager, "report")
    with engine.begin() as conn:
        for _attempt in range(4):
            _end(conn, turn_id, kind="network")
            if _attempt < 3:
                turn_id = _start_next(conn)
        notice = conn.execute(select(messages).where(
            messages.c.type == "notify", messages.c.metadata_json.like(f"%{turn_id}%"),
        )).mappings().one()
        notice = messages_service.get_message(conn, notice["id"])
        assert _validate_boundary(conn, notice, exclude_ids=set())["id"] == turn_id
        retry = reserve_failure_retry(conn, notice)
        # Admission queues the press, as ``_admit_p3`` does.
        retry = store.cas_delivery(conn, retry["id"], expected_version=retry["version"],
                                   expected_states=("reserved",), values={"state": "queued"},
                                   history_event={"kind": "queue", "reason": "p3_admission"})
        assert admission_denial(conn, retry) is None
        # The press starts first and releases the parked report into the next Turn.
        assert store.claimable_fifo_head(conn, "ses_fsm")["id"] == retry["id"]
        pressed = store.new_turn_id()
        store.claim_start_batch(conn, turn_id=pressed, session_id="ses_fsm", backend="codex",
                                deliveries=[store.get_delivery(conn, retry["id"])], dispatch_text="continue")
        carried = store.get_delivery(conn, store.claimable_fifo_head(conn, "ses_fsm")["id"])
        assert store.turn_carry(carried)
        _complete(conn, pressed)
        # The report runs next, in its own Turn; the press already counted.
        assert store.claimable_fifo_head(conn, "ses_fsm")["id"] == carried["id"]


def test_the_stopped_runner_does_not_cancel_the_runs_it_carried_on(managers):
    """The runner settles every Run its context names as ``canceled`` after a Stop
    (``_settle_turn_owned_agent_runs``); a carried report's Run is not its to end."""
    from storage.background import SQLiteBackgroundTaskStore
    from types import SimpleNamespace

    manager, _, engine, _, _ = managers
    turn_id, ctx = asyncio.run(_activate(manager, text="long work"))
    report = _merge(manager, "report")
    with engine.begin() as conn:
        initial = store.get_turn(conn, turn_id)["initial_delivery_id"]
    _run(engine, "run-work", initial)
    _run(engine, "run-report", report)
    background = SQLiteBackgroundTaskStore(Path(engine.url.database))
    settled = []

    def settle(run_ids, settled_by, **_options):
        settled.append(sorted(run_ids))
        return []

    manager.controller.scheduled_task_service = SimpleNamespace(settle_agent_runs_without_result=settle)
    try:
        with engine.begin() as conn:
            _end(conn, turn_id, stopped=True)
        ctx.platform_specific["turn_token"] = turn_id
        ctx.platform_specific["accepted_agent_run_ids"] = ["run-work", "run-report"]
        manager._settle_turn_owned_agent_runs(ctx, "stopped")
    finally:
        background.close()
    assert settled == [["run-work"]]


def test_a_carried_input_does_not_merge_with_a_fresh_one_from_the_same_sender():
    """The line says these arrived during the stopped Turn; a later report did not."""
    base = {"platform": "avibe", "author": "harness", "type": "harness", "source": "harness", "author_name": "agent_run"}
    carried = {**base, "metadata": {"turn_carry": "stopped"}}
    assert store.message_merge_identity(carried) != store.message_merge_identity({**base, "metadata": {}})
    assert store.message_merge_identity(carried) == store.message_merge_identity({**base, "metadata": {"turn_carry": "stopped"}})


# ----- #4010 review -----

def _record(engine, run_ids, turn_id, status, kind=None):
    from storage.background import SQLiteBackgroundTaskStore

    background = SQLiteBackgroundTaskStore(Path(engine.url.database))
    try:
        background.record_turn_terminal_outputs(
            run_ids, output_id=f"terminal:{turn_id}", text="", terminal_status=status,
            provenance={"turn_id": turn_id, **({"error_kind": kind} if kind else {})},
        )
    finally:
        background.close()
    with engine.connect() as conn:
        return dict(conn.execute(select(agent_runs.c.id, agent_runs.c.status).where(agent_runs.c.id.in_(run_ids))).all())


def test_a_late_stop_settlement_does_not_cancel_the_carried_run(managers):
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    _run(engine, "run-report", _merge(manager, "report"))
    with engine.begin() as conn:
        _end(conn, turn_id, stopped=True)
    # The steer receipt path settles its pre-carry Run list from the stopped Turn.
    assert _record(engine, ["run-report"], turn_id, "canceled") == {"run-report": "running"}


def test_an_older_turn_output_cannot_settle_a_run_two_carries_on(managers):
    manager, _, engine, _, _ = managers
    t0, _ = asyncio.run(_activate(manager))
    _run(engine, "run-report", _merge(manager, "report"))
    with engine.begin() as conn:
        _end(conn, t0, kind="network")
        t1 = _start_next(conn)
        _end(conn, t1, kind="network")
    assert _record(engine, ["run-report"], t0, "failed", "network") == {"run-report": "running"}
    assert _record(engine, ["run-report"], t1, "failed", "network") == {"run-report": "running"}


@pytest.mark.parametrize("evidence_kind", ["restart_runtime_missing", "native_terminal"])
def test_failures_recorded_without_a_terminal_result_carry_too(managers, evidence_kind):
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    _merge(manager, "report")
    with engine.begin() as conn:
        store.terminalize_turn(conn, turn_id, outcome="failed", settled_by="restarted", evidence_kind=evidence_kind)
        assert _texts(conn) == ["report"]


def test_a_person_steering_into_a_carried_turn_makes_the_old_retry_stale(managers):
    from core.backend_failure_retry import RetryUnavailable, _validate_boundary

    manager, _, engine, _, _ = managers
    t0, _ = asyncio.run(_activate(manager, text="request"))
    _merge(manager, "report")
    with engine.begin() as conn:
        _end(conn, t0, kind="auth")
        notice_id = conn.execute(select(messages.c.id).where(messages.c.type == "notify")).scalar_one()
        notice = messages_service.get_message(conn, notice_id)
        t1 = _start_next(conn)
    manager._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    _merge(manager, "a new question", harness=False)
    with engine.begin() as conn:
        _complete_started(conn, t1)
        with pytest.raises(RetryUnavailable):
            _validate_boundary(conn, notice, exclude_ids=set())


def _complete_started(conn, turn_id):
    store.terminalize_turn(conn, turn_id, outcome="completed", settled_by="terminal_result",
                           evidence_kind="terminal_result")


def test_provider_count_starts_at_the_first_provider_failure(managers):
    """A report carried after a Stop gets its three provider successors in full."""
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    _merge(manager, "report")
    with engine.begin() as conn:
        _end(conn, turn_id, stopped=True)
        for attempt in range(4):
            turn_id = _start_next(conn)
            _end(conn, turn_id, kind="overloaded")
            carried = store.get_delivery(conn, store.list_queued(conn, "ses_fsm")[0]["id"])
            assert store.waiting_for_external_input(carried) == (attempt == 3)


def test_one_sender_gets_one_notice_naming_all_its_inputs(managers):
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_sender")
    turn_id, _ = asyncio.run(_activate(manager))
    first, second = _merge(manager, "first report"), _merge(manager, "second report")
    _run(engine, "run-1", first, callback_session_id="ses_sender")
    _run(engine, "run-2", second, callback_session_id="ses_sender")
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    [(prompt, _actor)] = _notices_to(engine, "ses_sender")
    assert prompt == store.TURN_CARRY_EXHAUSTED_NOTICE_PLURAL.format(inputs='"first report", "second report"')
    assert first not in prompt and second not in prompt


def test_the_carry_line_never_touches_the_input_text(managers):
    """``reviewer: …`` still routes, and ``12:30 UTC`` or a URL stays intact (#4010 review)."""
    from core.session_turns import _segment_dispatch_text

    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    _merge(manager, "reviewer: inspect https://example.org/x at 12:30 UTC")
    with engine.begin() as conn:
        _end(conn, turn_id, kind="auth")
        queue = store.list_queued(conn, "ses_fsm")
    assert _segment_dispatch_text(queue) == "reviewer: inspect https://example.org/x at 12:30 UTC"
    assert store.turn_carry_line(queue) == store.TURN_CARRY_LINES["failed_user"]


def test_a_successful_output_from_an_older_turn_cannot_settle_a_carried_run(managers):
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    _run(engine, "run-report", _merge(manager, "report"))
    with engine.begin() as conn:
        _end(conn, turn_id, stopped=True)
    assert _record(engine, ["run-report"], turn_id, "succeeded") == {"run-report": "running"}


def test_a_cancel_request_does_not_let_an_older_turn_settle_a_carried_run(managers):
    manager, _, engine, _, _ = managers
    t0, _ = asyncio.run(_activate(manager))
    _run(engine, "run-report", _merge(manager, "report"))
    with engine.begin() as conn:
        _end(conn, t0, kind="network")
        _start_next(conn)
        conn.execute(agent_runs.update().where(agent_runs.c.id == "run-report").values(cancel_requested=1))
    assert _record(engine, ["run-report"], t0, "failed", "network") == {"run-report": "running"}


def test_a_live_carried_turn_still_makes_the_old_retry_busy(managers):
    from core.backend_failure_retry import RetryUnavailable, _validate_boundary

    manager, _, engine, _, _ = managers
    t0, _ = asyncio.run(_activate(manager, text="request"))
    _merge(manager, "report")
    with engine.begin() as conn:
        _end(conn, t0, kind="auth")
        notice = messages_service.get_message(
            conn, conn.execute(select(messages.c.id).where(messages.c.type == "notify")).scalar_one()
        )
        t1 = _start_next(conn)
        with pytest.raises(RetryUnavailable):
            _validate_boundary(conn, notice, exclude_ids=set())
        _complete_started(conn, t1)
        assert _validate_boundary(conn, notice, exclude_ids=set())["id"] == t0


@pytest.mark.parametrize("actor", ["ses_sender:turn-carry-parked", "failed-run:notice:failed"])
def test_notices_never_cause_notices_or_wake_parked_inputs(managers, actor):
    """Two Sessions whose models both fail must not keep each other busy (#4010 review)."""
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_sender")
    turn_id, _ = asyncio.run(_activate(manager))
    _merge(manager, "report")
    with engine.begin() as conn:
        for attempt in range(4):
            _end(conn, turn_id, kind="network")
            if attempt < 3:
                turn_id = _start_next(conn)
        parked = store.list_queued(conn, "ses_fsm")[0]["id"]
    # A notice from another Session arrives; it is carried like any report, but it
    # neither releases the parked report nor produces a notice of its own.
    notice = _merge_into_idle(manager, engine, "Not handled yet: ...", actor)
    with engine.connect() as conn:
        assert store.waiting_for_external_input(store.get_delivery(conn, parked))
        assert not store._is_new_work(conn, store.get_delivery(conn, notice))


def _merge_into_idle(manager, engine, text, actor):
    with engine.begin() as conn:
        row = store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text=text)
    _run(engine, f"run-{actor}", row["id"], source_kind="callback", source_actor=actor)
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=store.new_turn_id(), session_id="ses_fsm", backend="codex",
                                deliveries=[store.get_delivery(conn, row["id"])], dispatch_text=text)
    return row["id"]


def test_a_newer_turn_whose_inputs_left_it_still_makes_the_retry_stale(managers):
    """A Turn stopped before its write retires its input; it was still newer work."""
    from core.backend_failure_retry import RetryUnavailable, _validate_boundary

    manager, _, engine, _, _ = managers
    t0, _ = asyncio.run(_activate(manager, text="request"))
    with engine.begin() as conn:
        _end(conn, t0, kind="auth")
        notice = messages_service.get_message(
            conn, conn.execute(select(messages.c.id).where(messages.c.type == "notify")).scalar_one()
        )
        row = store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text="newer")
        newer = store.new_turn_id()
        store.claim_start_batch(conn, turn_id=newer, session_id="ses_fsm", backend="codex",
                                deliveries=[store.get_delivery(conn, row["id"])], dispatch_text="newer")
        store.terminalize_turn(conn, newer, outcome="not_written", settled_by="stopped", evidence_kind="prewrite")
        conn.execute(store.message_deliveries.update().where(store.message_deliveries.c.id == row["id"]).values(
            state="retired", turn_id=None, turn_role=None, turn_position=None, retired_at=store.utc_now_iso(),
        ))
        with pytest.raises(RetryUnavailable):
            _validate_boundary(conn, notice, exclude_ids=set())


def test_a_retry_that_reuses_a_carried_input_releases_the_parked_ones(managers):
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    _merge(manager, "report")
    with engine.begin() as conn:
        for attempt in range(4):
            _end(conn, turn_id, kind="network")
            if attempt < 3:
                turn_id = _start_next(conn)
        parked = store.get_delivery(conn, store.list_queued(conn, "ses_fsm")[0]["id"])
        other = store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text="other carried")
        other = store.cas_delivery(conn, other["id"], expected_version=other["version"], expected_states=("queued",),
                                   values={}, history_event={"kind": store.TURN_CARRY_HISTORY_KIND, "source_turn_id": "x"})
        other = store.cas_delivery(conn, other["id"], expected_version=other["version"], expected_states=("queued",),
                                   values={}, history_event={"kind": store.FAILURE_RETRY_HISTORY_KIND, "notice_id": "n",
                                                             "source_turn_id": "x", "delivery_ids": [other["id"]]})
        store.claim_start_batch(conn, turn_id=store.new_turn_id(), session_id="ses_fsm", backend="codex",
                                deliveries=[other], dispatch_text="other carried")
        assert not store.waiting_for_external_input(store.get_delivery(conn, parked["id"]))



def test_notices_split_by_authority_and_skip_internal_notices(managers):
    """Two reports from one Session with different authority get separate notices,
    each with its own Run's authority; an internal notice is named to nobody."""
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_sender")
    turn_id, _ = asyncio.run(_activate(manager))
    local, remote = _merge(manager, "local report"), _merge(manager, "remote report")
    internal = _merge(manager, "Not handled yet: ...")
    _run(engine, "run-local", local, callback_session_id="ses_sender")
    _run(engine, "run-remote", remote, callback_session_id="ses_sender",
         metadata_json=json.dumps({"resource_user_context": {"user_key": "remote:u1"}}))
    _run(engine, "run-internal", internal, source_kind="callback", source_actor="x:notice:failed",
         metadata_json=json.dumps({"source_session_id": "ses_sender"}))
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    with engine.connect() as conn:
        notices = conn.execute(
            select(agent_runs.c.prompt, agent_runs.c.metadata_json)
            .where(agent_runs.c.session_id == "ses_sender", agent_runs.c.source_actor.like("%:turn-carry-%"))
        ).all()
        owner = conn.execute(select(messages.c.metadata_json).where(messages.c.type == "notify")).scalars().all()
    by_input = {
        prompt.rsplit(": ", 1)[-1]: json.loads(metadata).get("resource_user_context") for prompt, metadata in notices
    }
    assert by_input == {'"local report"': None, '"remote report"': {"user_key": "remote:u1"}}
    # Routed Harness inputs and internal notices leave no turn_carry_exhausted line in the person's chat.
    exhausted = [json.loads(m) for m in owner if json.loads(m).get("event") == "turn_carry_exhausted"]
    assert exhausted == []


def test_a_task_from_another_session_tells_its_creator(managers):
    from tests.test_session_delivery_fsm import _seed_session

    manager, _, engine, _, _ = managers
    _seed_session(engine, "ses_creator")
    turn_id, _ = asyncio.run(_activate(manager))
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    report = str(asyncio.run(manager.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p1", content="task output", source="harness", author="harness",
        message_type="harness",
    ), context=_context())).delivery_id)
    _run(engine, "run-task", report, run_type="scheduled", source_kind="scheduler", source_actor="task_1",
         metadata_json=json.dumps({"created_by": {"kind": "caller_context", "caller": {"session_id": "ses_creator"}}}))
    _fail_through_manager(manager, turn_id, "auth")
    with engine.begin() as conn:
        successor = _start_next(conn)
    _fail_through_manager(manager, successor, "auth")
    assert _notices_to(engine, "ses_creator") == [
        (store.TURN_CARRY_EXHAUSTED_NOTICE.format(inputs='"task output"'), "run-task:turn-carry-exhausted"),
    ]
    with engine.connect() as conn:
        owner = conn.execute(select(messages.c.metadata_json).where(messages.c.type == "notify")).scalars().all()
    assert [json.loads(m) for m in owner if json.loads(m).get("event") == "turn_carry_exhausted"] == []
    with engine.connect() as conn:
        metadata = conn.execute(
            select(agent_runs.c.metadata_json).where(agent_runs.c.source_actor == "run-task:turn-carry-exhausted")
        ).scalar_one()
    assert "resource_user_context" not in json.loads(metadata)  # The owner's own; another person's Task has its own Turn.



def test_a_carried_message_gets_its_own_native_identity(managers):
    """Found live on Incus: a carried ``agent_run:<id>`` input collided with its first
    Message's native identity, so the successor could not accept it (#4010 review)."""
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    report = asyncio.run(manager.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p1", content="report", source="harness", author="harness",
        message_type="harness", native_message_id="agent_run:run_x",
    ), context=_context()))
    with engine.begin() as conn:
        _end(conn, turn_id, stopped=True)
        successor = _start_next(conn)
        accepted = store.get_turn(conn, successor)["initial_delivery_id"]
        rows = conn.execute(
            select(messages.c.id, messages.c.native_message_id, messages.c.metadata_json)
            .where(messages.c.content_text == "report").order_by(messages.c.created_at)
        ).all()
    assert [row.id for row in rows] == [report.delivery_id, accepted]
    assert rows[0].native_message_id == "agent_run:run_x"
    # No synthetic identity that could be read as a Run id or a reaction target.
    assert rows[1].native_message_id is None
    assert json.loads(rows[1].metadata_json)["carried_native_message_id"] == "agent_run:run_x"



def test_a_late_receipt_during_shutdown_leaves_the_carry_for_startup(managers):
    manager, other, engine, _, starts = managers
    manager.controller.shutdown_requested = True

    async def exercise():
        turn_id, _ = await _activate(manager)
        entered, release = asyncio.Event(), asyncio.Event()

        async def accept(*_):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        manager._steer = accept
        receipt = asyncio.create_task(manager.deliver(DeliveryRequest(
            session_id="ses_fsm", priority="p1", content="late report", source="harness", author="harness",
            message_type="harness",
        ), context=_context()))
        await entered.wait()
        other._terminalize_durable_turn(turn_id, "failed", settled_by="service_shutdown",
                                        evidence_kind="service_shutdown", resume_successors=False)
        release.set()
        await receipt
        await asyncio.sleep(0.2)

    asyncio.run(exercise())
    assert [text for _, text in starts].count("late report") == 0
    with engine.connect() as conn:
        assert _texts(conn) == ["late report"]


def test_resubmitting_a_carried_agent_run_reports_its_carry_not_a_duplicate(managers):
    """Ingress idempotency: replaying ``agent_run:R`` finds the first Delivery, but R lives
    on in its carry; answering "duplicate" would let the executor settle R (#4010 review)."""
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    report = _merge(manager, "report")
    _run(engine, "run-r", report)
    with engine.begin() as conn:
        _end(conn, turn_id, stopped=True)
        carry = store.list_queued(conn, "ses_fsm")[0]
        assert store.turn_carry(store.get_delivery(conn, carry["id"]))["original_id"] == report
        assert _run_delivery(conn, "run-r") == carry["id"]



def test_a_late_receipt_without_runs_still_releases_the_queue_behind_it(managers):
    """A person's steer accepted after its Turn ended carries nothing, but it was the
    fence: work queued behind it must start without waiting for more input (#4010 review)."""
    manager, other, engine, _, starts = managers

    async def exercise():
        turn_id, _ = await _activate(manager)
        entered, release = asyncio.Event(), asyncio.Event()

        async def accept(*_):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        manager._steer = accept
        receipt = asyncio.create_task(manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="my own steer"), context=_context(),
        ))
        await entered.wait()
        with engine.begin() as conn:
            store.enqueue_queued(conn, scope_id=None, session_id="ses_fsm", text="work behind the fence")
        other._terminalize_durable_turn(turn_id, "completed", settled_by="terminal_result",
                                        evidence_kind="terminal_result")
        release.set()
        await receipt
        for _ in range(50):
            if starts[-1][1] == "work behind the fence":
                break
            await asyncio.sleep(0.01)

    asyncio.run(exercise())
    assert [text for _, text in starts].count("work behind the fence") == 1
