"""MESSAGE-DELIVERY-353/354: keep the old inbox out of the next delivery."""

import asyncio
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from sqlalchemy import update

from config.v2_sessions import SessionsStore
from modules.agents.base import AgentRequest
from modules.agents.opencode.session import OpenCodeSessionManager
from modules.sessions_facade import SessionsFacade
from storage import message_deliveries as deliveries
from storage.models import agent_sessions
from tests.fake_pid_helpers import fake_pid
from tests.test_opencode_v2_recovery_f3_f6 import (
    _build_restore_harness,
    _claim_start,
    _human_message,
    _loopback_v2_client,
    _make_poll,
)
from tests.test_session_delivery_fsm import (
    _context,
    _fsm_schema_template,
    _seed_session,
    managers,
)

pytestmark = pytest.mark.asyncio
SID = "ses_fsm"
OLD = "oc_old"
TID = "turn_old"


@pytest.fixture
def chat(managers, tmp_path, monkeypatch, request):
    turns, restarted, _, _, starts = managers
    store = SessionsStore(tmp_path / "sessions.json")
    sessions = SessionsFacade(store)
    engine = store._service.engine
    turns._engine = restarted._engine = engine
    _seed_session(engine)
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == SID)
            .values(
                agent_name="opencode",
                agent_backend="opencode",
                native_session_id=OLD,
                workdir=str(tmp_path),
            )
        )
        _claim_start(conn, turns, SID, TID, "initial", "old request", workdir=str(tmp_path))
        turn = deliveries.get_turn(conn, TID)
        if "unaccepted" not in request.fixturenames:
            deliveries.bind_native_start(
                conn,
                TID,
                expected_version=turn["version"],
                runtime_key=OLD,
                runtime_turn_id="old",
                native_turn_id=f"opencode:{OLD}:expected",
            )
            deliveries.materialize_start_acceptance(conn, turn_id=TID, evidence={"kind": "native_start"})
        deliveries.insert_delivery(
            conn,
            delivery_id="next",
            session_id=SID,
            priority="p3",
            state="queued",
            snapshot=_human_message(SID, "new request", None),
            dispatch_text="new request",
        )
    turns._write_turn_resume_checkpoint(
        {
            "turn_id": TID,
            "session_id": SID,
            "backend": "opencode",
            "native_session_id": OLD,
            "native_turn_id": f"opencode:{OLD}:expected",
        }
    )
    poll = _make_poll(
        opencode_session_id=OLD,
        base_session_id=SID,
        working_path=str(tmp_path),
        logical_turn_id=TID,
        generation_id="observed",
        attempt_id=turn["start_attempt_id"],
    )
    poll.processing_indicator["opencode_protocol"] = "v2"
    store.add_active_poll(poll)
    notices = []
    for manager in (turns, restarted):
        monkeypatch.setattr(
            manager,
            "_report_interrupted_turn",
            AsyncMock(side_effect=lambda *args, **kw: notices.append(kw["message_key"]) or True),
        )

    def attach(client, manager=turns):
        harness = _build_restore_harness({}, client, monkeypatch, session_turns=manager)
        harness.agent.sessions = sessions
        manager.controller.agent_service = SimpleNamespace(
            get=lambda _: harness.agent, agents={"opencode": harness.agent}
        )
        return harness.agent

    try:
        yield SimpleNamespace(
            turns=turns,
            restarted=restarted,
            sessions=sessions,
            poll=poll,
            starts=starts,
            notices=notices,
            attach=attach,
            engine=engine,
        )
    finally:
        store.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_stop_isolates_pending_work_and_next_prompt_runs_alone(chat, legacy):
    """MESSAGE-DELIVERY-354."""
    if legacy:
        del chat.poll.processing_indicator["opencode_generation_id"]
        chat.sessions.sessions_store.update_active_poll(chat.poll)
    pending = defaultdict(list, {OLD: ["old request"]})
    ran, interrupts = [], []
    directory = chat.poll.working_path

    async def active(_):
        return web.json_response({"data": {}})

    async def inbox(request):
        return web.json_response({"data": [{"id": "item_old"} for _ in pending[request.match_info["sid"]]]})

    async def interrupt(request):
        interrupts.append(request.match_info["sid"])
        return web.Response(status=204)

    async def create(_):
        return web.json_response({"data": {"id": "oc_new", "location": {"directory": directory}}})

    async def get_session(request):
        return web.json_response({"data": {"id": request.match_info["sid"], "location": {"directory": directory}}})

    async def prompt(request):
        sid = request.match_info["sid"]
        ran.extend(pending.pop(sid, []))
        ran.append((await request.json())["text"])
        return web.Response(status=204)

    routes = [
        ("GET", "/api/session/active", active),
        ("GET", "/api/session/{sid}", get_session),
        ("GET", "/api/session/{sid}/inbox", inbox),
        ("POST", "/api/session/{sid}/interrupt", interrupt),
        ("POST", "/api/session", create),
        ("POST", "/api/session/{sid}/prompt", prompt),
    ]
    async with _loopback_v2_client(routes, generation_id="observed") as client:
        agent = chat.attach(client)
        assert await agent.restore_active_polls() == 0
        assert not chat.starts and not interrupts
        sent = asyncio.Event()
        manager = OpenCodeSessionManager(chat.sessions, "opencode")

        async def dispatch(session_id, context, text, **kwargs):
            chat.starts.append((kwargs["logical_turn_id"], text))
            request = AgentRequest(context, text, text, directory, session_id, session_id, f"avibe::{SID}")
            native = await manager.get_or_create_session_id(request, client)
            await client.prompt_async(
                native, directory, text, attempt_id=context.platform_specific["delivery_start_attempt_id"]
            )
            sent.set()

        chat.turns._run = dispatch
        assert (await chat.turns.cancel(SID, person_stop=True))["ok"]
        await asyncio.wait_for(sent.wait(), 2)
        assert interrupts == ([] if legacy else [OLD])
        assert chat.notices == ["turn.interrupted.ownerWaiting", "turn.interrupted.ownerAbandoned"]
        assert chat.sessions.get_active_poll(OLD) is None
        assert chat.sessions.is_abandoned_opencode_session(OLD)
        assert [text for _, text in chat.starts] == ["new request"]
        assert ran == ["new request"]
        assert pending[OLD] == ["old request"]
        with pytest.raises(ValueError, match="Abandoned"):
            chat.sessions.bind_agent_session_by_id(SID, OLD)
        assert chat.sessions.get_agent_session_by_id(SID)["native_session_id"] == "oc_new"
        # A delayed snapshot and an old reserved context must not revive the abandoned id.
        chat.sessions.sessions_store.save()
        assert not chat.sessions.get_active_poll(OLD)
        stale = _context()
        stale.platform_specific["agent_session_target"].update(agent_backend="opencode", native_session_id=OLD)
        request = AgentRequest(stale, "newer", "newer", directory, SID, SID, f"avibe::{SID}")
        assert await manager.get_or_create_session_id(request, client) == "oc_new"


async def test_wait_observes_only_and_resumes_on_empty_inbox_after_restart(chat):
    """MESSAGE-DELIVERY-353."""
    server = SimpleNamespace(
        generation_id="observed",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "idle"}),
        list_pending_inbox_items=AsyncMock(return_value=[{"id": "item_old"}]),
        abort_session=AsyncMock(),
    )
    agent = chat.attach(server)
    assert await agent.restore_active_polls() == 0
    assert await agent.restore_active_polls() == 0
    await chat.turns.recover_durable_delivery_state(SID, service_restart=True)
    await asyncio.gather(*chat.turns._owner_notices)
    await chat.turns.release_for_service_shutdown()
    assert not chat.turns._owner_observers and not chat.starts
    server.list_pending_inbox_items.return_value = []
    await chat.attach(server, chat.restarted).restore_active_polls()
    await asyncio.wait_for(chat.restarted._owner_observers[TID], 2)
    assert chat.notices == ["turn.interrupted.ownerWaiting"]
    assert [text for _, text in chat.starts] == ["new request"]
    assert not chat.sessions.get_active_poll(OLD)
    server.abort_session.assert_not_called()


@pytest.mark.parametrize("state", ["busy", "unreadable", "stalled", "missing-generation", "idle"])
async def test_stop_wins_over_read_only_observation_without_waiting_for_it(chat, state):
    """MESSAGE-DELIVERY-353."""
    entered = asyncio.Event()
    stalled = asyncio.Event()

    async def status(*_):
        entered.set()
        if state == "stalled":
            await stalled.wait()
        if state == "unreadable":
            raise OSError("lost status")
        return {"type": "busy" if state == "busy" else "idle"}

    server = SimpleNamespace(
        generation_id="observed",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=status,
        list_pending_inbox_items=AsyncMock(return_value=[]),
        abort_session=AsyncMock(),
    )
    agent = chat.attach(server)
    if state == "missing-generation":
        agent._runtime.adopted = False
    assert await agent.restore_active_polls() == 0
    if state == "idle":
        await asyncio.wait_for(chat.turns._owner_observers[TID], 2)
        assert not chat.sessions.is_abandoned_opencode_session(OLD)
        assert [text for _, text in chat.starts] == ["new request"]
        server.abort_session.assert_not_called()
        return
    if state != "missing-generation":
        await asyncio.wait_for(entered.wait(), 2)
    assert not chat.starts
    server.abort_session.assert_not_called()
    assert await chat.turns.release_for_backend_refresh(backend="opencode", base_session_ids={SID}) == 0
    assert not await chat.turns.terminalize_turn(TID, outcome="failed")
    result = await asyncio.wait_for(chat.turns.cancel(SID, person_stop=True), 4)
    assert result["ok"]
    assert chat.sessions.is_abandoned_opencode_session(OLD)
    assert [text for _, text in chat.starts] == ["new request"]
    assert server.abort_session.await_count == (0 if state == "missing-generation" else 1)
    assert not chat.turns._owner_observers


@pytest.mark.parametrize("unaccepted", [True])
async def test_refused_start_cannot_replay_before_stop(chat, unaccepted):
    """MESSAGE-DELIVERY-354."""
    server = SimpleNamespace(
        generation_id="observed",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "busy"}),
        abort_session=AsyncMock(),
    )
    await chat.attach(server).restore_active_polls()
    assert not await chat.turns._start_persisted_turn(TID)
    await chat.turns.recover_durable_delivery_state(SID, service_restart=True)
    assert not chat.starts
    assert (await chat.turns.cancel(SID, person_stop=True))["ok"]
    assert [text for _, text in chat.starts] == ["new request"]


async def test_lost_generation_does_not_prove_a_shared_v2_inbox_empty(chat, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    from modules.agents.opencode import agent as opencode
    from storage.opencode_owner import poll_owner

    server = SimpleNamespace(
        generation_id="replacement",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "idle"}),
        list_pending_inbox_items=AsyncMock(side_effect=[OSError("unreadable"), [{"id": "old"}], []]),
        abort_session=AsyncMock(),
    )
    agent = chat.attach(server)
    owner = poll_owner(chat.poll.to_dict())
    for state in ("unknown", "absent"):
        monkeypatch.setattr(opencode, "recorded_generation_process_state", lambda _: state)
        assert not await agent.observe_restart_owner(owner)
    server.list_pending_inbox_items.assert_not_called()
    monkeypatch.setattr(opencode, "recorded_generation_process_state", lambda _: "gone")
    with pytest.raises(OSError):
        await agent.observe_restart_owner(owner)
    assert not await agent.observe_restart_owner(owner)
    server.get_session_status.assert_not_called()
    server.get_session_status.return_value = {"type": "busy"}
    assert not await agent.observe_restart_owner(owner)
    server.list_pending_inbox_items.return_value = []
    server.list_pending_inbox_items.side_effect = None
    server.get_session_status.return_value = {"type": "idle"}
    assert await agent.observe_restart_owner(owner)
    server.abort_session.assert_not_called()
    assert not agent._runtime.bindings and not agent._runtime.specs


async def test_stop_joins_observer_already_committing_and_preserves_successor(chat, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    import threading

    entered = threading.Event()
    release = threading.Event()
    original = chat.turns._run_terminalize_transaction

    def pause_commit(**kwargs):
        if kwargs["evidence_kind"] == "opencode_owner_ended":
            entered.set()
            assert release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(chat.turns, "_run_terminalize_transaction", pause_commit)
    server = SimpleNamespace(
        generation_id="observed",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "idle"}),
        list_pending_inbox_items=AsyncMock(return_value=[]),
        abort_session=AsyncMock(),
    )
    await chat.attach(server).restore_active_polls()
    assert await asyncio.to_thread(entered.wait, 2)
    try:
        # Stop has already pinned the exact owner before the observer enters its writer.
        with chat.engine.connect() as conn:
            pinned = deliveries.get_turn(conn, TID)
        stop = asyncio.create_task(chat.turns._stop_opencode_owner(pinned))
        await asyncio.sleep(0.05)
        assert not stop.done()
    finally:
        release.set()
    assert (await asyncio.wait_for(stop, 2))["ok"]
    assert [text for _, text in chat.starts] == ["new request"]
    server.abort_session.assert_not_called()
    assert not chat.sessions.is_abandoned_opencode_session(OLD)


async def test_slow_notice_does_not_block_restore_or_stop(chat, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def send(*args, **kwargs):
        entered.set()
        await blocked.wait()

    monkeypatch.setattr(chat.turns, "_report_interrupted_turn", send)
    server = SimpleNamespace(
        generation_id="observed",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "busy"}),
        abort_session=AsyncMock(),
    )
    agent = chat.attach(server)
    assert await asyncio.wait_for(agent.restore_active_polls(), 1) == 0
    await asyncio.wait_for(entered.wait(), 1)
    assert (await asyncio.wait_for(chat.turns.cancel(SID, person_stop=True), 1))["ok"]
    assert [text for _, text in chat.starts] == ["new request"]
    await chat.turns.release_for_service_shutdown()
    assert not chat.turns._owner_notices


async def test_disable_is_explicit_release_while_refresh_keeps_waiting(chat):
    """MESSAGE-DELIVERY-354."""
    from core.run_settlement import SETTLED_BY_BACKEND_DISABLED

    server = SimpleNamespace(
        generation_id="observed",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "busy"}),
        abort_session=AsyncMock(),
    )
    await chat.attach(server).restore_active_polls()
    turns = chat.turns
    turns.begin_backend_drain("opencode")
    assert await turns.release_for_backend_refresh(backend="opencode", base_session_ids={SID}) == 0
    assert not chat.sessions.is_abandoned_opencode_session(OLD)
    assert (
        await turns.release_for_backend_refresh(
            backend="opencode",
            base_session_ids={SID},
            settled_by=SETTLED_BY_BACKEND_DISABLED,
        )
        == 1
    )
    await asyncio.sleep(0)
    assert chat.sessions.is_abandoned_opencode_session(OLD)
    assert not chat.sessions.get_active_poll(OLD)
    assert chat.notices == ["turn.interrupted.ownerWaiting", "turn.interrupted.ownerAbandoned"]
    assert not chat.starts and not turns._owner_observers
    server.abort_session.assert_not_called()
    await turns.end_backend_drain("opencode")
    assert [text for _, text in chat.starts] == ["new request"]


@pytest.mark.parametrize("clean", [True, False])
async def test_shutdown_proof_is_generation_specific_and_crash_waits_for_stop(chat, monkeypatch, tmp_path, clean):
    """MESSAGE-DELIVERY-353."""
    from modules.agents.opencode import server as processes
    from storage.opencode_owner import poll_owner

    records = tmp_path / "generations"
    monkeypatch.setattr(processes, "generation_records_dir", lambda: records)
    monkeypatch.setattr(processes, "terminate_pid_tree_sync", lambda pid: True)
    monkeypatch.setattr(processes, "_OWNED_HERE", {})
    monkeypatch.setattr(processes, "_CHILDREN_HERE", {})
    child = SimpleNamespace(returncode=None, wait=AsyncMock(return_value=0))
    old = processes.OpenCodeGeneration(
        generation_id="observed",
        pid=fake_pid(87654),
        port=56789,
        spec_digest="old",
        process_created_at=1,
        process=child,
        protocol="v2",
        active_run_sessions=[OLD],
    )
    old.write_record()
    if clean:
        await processes.stop_generation(old)
    else:
        old.record_path.unlink()
        await old.close_http_session()
    assert not old.record_path.exists()
    server = SimpleNamespace(
        generation_id="replacement",
        protocol="v2",
        active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "idle"}),
        list_pending_inbox_items=AsyncMock(return_value=[]),
        abort_session=AsyncMock(),
    )
    agent = chat.attach(server)
    assert await agent.restore_active_polls() == 0
    if clean:
        await asyncio.wait_for(chat.turns._owner_observers[TID], 2)
        assert not chat.sessions.is_abandoned_opencode_session(OLD)
        assert server.list_pending_inbox_items.await_count == 1
        assert processes.recorded_generation_process_state("observed") == "gone"
        assert processes.recorded_generation_process_state("new-generation") == "absent"
    else:
        assert not await agent.observe_restart_owner(poll_owner(chat.poll.to_dict()))
        assert not chat.starts
        server.list_pending_inbox_items.assert_not_called()
        assert (await chat.turns.cancel(SID, person_stop=True))["ok"]
        assert chat.sessions.is_abandoned_opencode_session(OLD)
    assert [text for _, text in chat.starts] == ["new request"]
    server.abort_session.assert_not_called()


@pytest.mark.parametrize("case", ["observe", "stop", "replacement", "ambiguous", "no-auth", "other-home"])
async def test_cold_controller_observes_recorded_server_without_adoption(chat, tmp_path, monkeypatch, case):
    """MESSAGE-DELIVERY-353."""
    from modules.agents.opencode import server as processes
    from modules.agents.opencode.v2_client import write_generation_auth_secret

    from storage.opencode_owner import poll_owner

    reads = []
    interrupts = []

    async def interrupt(request):
        interrupts.append(request.path)
        return web.json_response({"data": {}})

    async def status(request):
        reads.append(request.path)
        return web.json_response({"data": {}})

    async def inbox(request):
        reads.append(request.path)
        return web.json_response({"data": []})

    async def history(request):
        reads.append(request.path)
        return web.json_response({"data": [], "cursor": {}})

    routes = [
        ("GET", "/api/session/active", status),
        ("GET", f"/api/session/{OLD}/inbox", inbox),
        ("GET", f"/api/session/{OLD}/message", history),
        ("POST", f"/api/session/{OLD}/interrupt", interrupt),
    ]
    records = tmp_path / "generations"
    monkeypatch.setattr(processes, "generation_records_dir", lambda: records)
    monkeypatch.setattr(processes, "legacy_pid_file", lambda: tmp_path / "legacy.json")
    monkeypatch.setattr(processes._ProcessIdentity, "names_live_process", lambda _: True)
    monkeypatch.setattr(processes, "_pid_exists", lambda _: True)
    monkeypatch.setattr(processes, "pid_belongs_to_another_home", lambda _: case == "other-home")
    monkeypatch.setattr(processes, "desktop_caller_provenance", lambda: frozenset())
    replacement = case in {"replacement", "ambiguous"}
    name = "replacement" if replacement else "observed"
    async with _loopback_v2_client(routes, generation_id=name) as client:
        generation = processes.OpenCodeGeneration(
            generation_id=name,
            pid=fake_pid(44),
            port=int(client.base_url.rsplit(":", 1)[1]),
            spec_digest="test",
            process_created_at=1,
            protocol="v2",
            active_run_sessions=[OLD],
        )
        monkeypatch.setattr(processes, "_get_pid_command", lambda _: f"opencode serve --port={generation.port}")
        generation.write_record()
        if case != "no-auth":
            write_generation_auth_secret(records, name, "test-secret")
        if replacement:
            processes._record_stopped(records / "observed.json", [OLD])
        if case == "ambiguous":
            other = processes.OpenCodeGeneration(
                generation_id="other", pid=fake_pid(45), port=generation.port,
                spec_digest="test", process_created_at=1, protocol="v2",
            )
            other.write_record()
            await other.close_http_session()
        before = generation.record_path.read_bytes()
        agent = chat.attach(client)
        agent._runtime.server = None
        agent._runtime.adopted = False
        agent._runtime.ensure_adopted = AsyncMock()
        if case == "observe":
            assert await agent.restore_active_polls() == 0
            await asyncio.wait_for(chat.turns._owner_observers[TID], 2)
            assert [text for _, text in chat.starts] == ["new request"]
        else:
            confirmed = bool(await agent.observe_restart_owner(poll_owner(chat.poll.to_dict()), stop=True))
            assert confirmed is (case in {"stop", "replacement"})
        assert interrupts == ([f"/api/session/{OLD}/interrupt"] if case == "stop" else [])
        expected = [f"/api/session/{OLD}/inbox", "/api/session/active"]
        if case == "observe":
            expected.append(f"/api/session/{OLD}/message")
        assert reads == (expected if case in {"observe", "stop", "replacement"} else [])
        assert generation.record_path.read_bytes() == before
        agent._runtime.ensure_adopted.assert_not_called()
        assert not agent._runtime.specs and not agent._runtime.bindings
        await generation.close_http_session()


async def test_inbox_drains_into_busy_session_before_proof(chat):
    """MESSAGE-DELIVERY-353."""
    from storage.opencode_owner import poll_owner

    busy = False

    async def inbox(*_):
        nonlocal busy
        busy = True
        return []

    async def status(*_):
        return {"type": "busy" if busy else "idle"}

    agent = chat.attach(SimpleNamespace(
        generation_id="observed", protocol="v2", active_run_sessions=set(),
        get_session_status=status, list_pending_inbox_items=inbox,
    ))
    assert not await agent.observe_restart_owner(poll_owner(chat.poll.to_dict()))


@pytest.mark.parametrize("native", [f"opencode:{OLD}:123456789", f"opencode:{OLD}:observed", ""])
async def test_matching_restore_needs_no_writer_or_wait_for_legacy_task_identity(chat, monkeypatch, native):
    """MESSAGE-DELIVERY-353."""
    from core import session_turns
    from storage.opencode_owner import poll_owner

    chat.turns._write_turn_resume_checkpoint({
        "turn_id": TID, "session_id": SID, "backend": "opencode",
        "native_session_id": OLD, "native_turn_id": native,
    })
    writes = []
    monkeypatch.setattr(session_turns, "reserve_write_lock", lambda conn: writes.append(conn))
    adapter = SimpleNamespace(observe_restart_owner=AsyncMock(return_value=False))
    try:
        assert not await chat.turns.gate_opencode_restore(poll_owner(chat.poll.to_dict()), adapter)
        assert not writes
    finally:
        await chat.turns.release_for_service_shutdown()


async def test_restart_retries_wait_notice_interrupted_before_delivery(chat, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    entered = asyncio.Event()

    async def interrupted(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(chat.turns, "_report_interrupted_turn", interrupted)
    server = SimpleNamespace(
        generation_id="observed", protocol="v2", active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "busy"}),
        list_pending_inbox_items=AsyncMock(return_value=[]),
    )
    await chat.attach(server).restore_active_polls()
    await asyncio.wait_for(entered.wait(), 1)
    await chat.turns.release_for_service_shutdown()
    await chat.attach(server, chat.restarted).restore_active_polls()
    await chat.restarted.recover_durable_delivery_state(SID, service_restart=True)
    await asyncio.gather(*chat.restarted._owner_notices)
    assert chat.notices == ["turn.interrupted.ownerWaiting"]
    await chat.restarted.release_for_service_shutdown()


@pytest.mark.parametrize("inbox", ["empty", "pending", "missing"])
async def test_proven_exit_reads_shared_v2_inbox_without_starting_a_server(chat, tmp_path, monkeypatch, inbox):
    """MESSAGE-DELIVERY-353."""
    import json
    import sqlite3
    from modules.agents.opencode import agent as opencode
    from modules.agents.opencode.server import native_message_id_for_attempt
    from storage.opencode_owner import poll_owner

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db = tmp_path / "opencode" / "opencode.db"
    db.parent.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE session_v2(id TEXT PRIMARY KEY, directory TEXT)")
        conn.execute("INSERT INTO session_v2 VALUES (?, ?)", (OLD, str(tmp_path)))
        conn.execute("CREATE TABLE session_message(session_id TEXT, seq INTEGER, id TEXT, type TEXT, data TEXT)")
        start = native_message_id_for_attempt(chat.poll.processing_indicator["delivery_start_attempt_id"])
        conn.execute("INSERT INTO session_message VALUES (?, 1, ?, 'user', '{}')", (OLD, start))
        data = {"time": {"completed": 1}, "finish": "stop", "content": [{"type": "text", "text": "offline reply"}]}
        conn.execute("INSERT INTO session_message VALUES (?, 2, 'msg_final', 'assistant', ?)", (OLD, json.dumps(data)))
        if inbox != "missing":
            # OpenCode v2.0.32: 20260812181746_session_inbox, trimmed to the
            # columns used by this reader and its queued input fixture.
            conn.execute("""CREATE TABLE session_inbox(
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                payload TEXT NOT NULL, delivery TEXT NOT NULL, enqueued_seq INTEGER NOT NULL,
                time_created INTEGER NOT NULL
            )""")
            conn.execute("INSERT INTO session_inbox VALUES ('unrelated', 'other', 'user', '{}', 'queue', 1, 1)")
            if inbox == "pending":
                conn.execute("INSERT INTO session_inbox VALUES ('pending', ?, 'user', '{}', 'queue', 1, 1)", (OLD,))
    monkeypatch.setattr(opencode, "recorded_generation_process_state", lambda _: "gone")
    monkeypatch.setattr(opencode, "recorded_observation_target", lambda _: None)
    agent = chat.attach(SimpleNamespace(generation_id="replacement", active_run_sessions=set()))
    agent._runtime.adopted = False
    agent._runtime.server = None
    agent._runtime.ensure_adopted = AsyncMock()
    end = await agent.observe_restart_owner(poll_owner(chat.poll.to_dict()))
    assert bool(end) is (inbox == "empty")
    if end:
        assert end.text == "offline reply"
    agent._runtime.ensure_adopted.assert_not_called()


@pytest.mark.parametrize("control", ["archive", "run", "unrelated"])
async def test_explicit_archive_and_owned_run_cancel_release_wait(chat, control):
    """MESSAGE-DELIVERY-354."""
    from tests.test_runtime_ownership import _run

    server = SimpleNamespace(
        generation_id="observed", protocol="v2", active_run_sessions=set(),
        get_session_status=AsyncMock(return_value={"type": "busy"}),
        list_pending_inbox_items=AsyncMock(return_value=[]), abort_session=AsyncMock(),
    )
    with chat.engine.begin() as conn:
        if control == "archive":
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == SID).values(status="archived"))
        else:
            _run(conn, "run-old", status="running", backend="opencode", session_id=SID, delivery_id="initial")
    await chat.attach(server).restore_active_polls()
    try:
        if control == "archive":
            result = await chat.turns.cancel(SID, reset_turn_id=TID)
        else:
            result = await chat.turns.cancel(SID, agent_run_id="run-old" if control == "run" else "other")
        assert chat.sessions.is_abandoned_opencode_session(OLD) is (control != "unrelated")
        if control != "unrelated":
            assert result["ok"]
            with chat.engine.connect() as conn:
                assert deliveries.get_turn(conn, TID)["state"] == "terminal"
        if control != "run":
            assert not chat.starts
        if control == "unrelated":
            from storage.opencode_owner import waiting

            server.abort_session.assert_not_called()
            with chat.engine.connect() as conn:
                assert waiting(deliveries.get_turn(conn, TID))
            assert not chat.turns._owner_observers[TID].done()
    finally:
        await chat.turns.release_for_service_shutdown()


@pytest.mark.parametrize("case", ["matched", "different", "later-user", "incomplete", "wrong-poll", "slow-send"])
async def test_completed_answer_requires_exact_request_before_releasing_queue(chat, case, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    from modules.agents.opencode.server import native_message_id_for_attempt
    from tests.test_opencode_v2_recovery_f3_f6 import _idle_routes, _reply

    attempt = chat.poll.processing_indicator["delivery_start_attempt_id"]
    if case == "wrong-poll":
        attempt = "atm_" + "f" * 32
        chat.poll.processing_indicator["delivery_start_attempt_id"] = attempt
        chat.sessions.update_active_poll_state(OLD, processing_indicator=chat.poll.processing_indicator)
    start = {"type": "user", "id": native_message_id_for_attempt(attempt), "text": "old request"}
    answer = _reply("msg_answer", "recovered answer", 100)
    rows = [answer, start]
    if case == "different":
        start["id"] = "msg_other"
    elif case == "later-user":
        rows.insert(0, {"type": "user", "id": "msg_later", "text": "old request"})
    elif case == "incomplete":
        answer["finish"] = "tool-calls"
    sent = []
    started = asyncio.Event()

    async def emit(context, kind, text, **options):
        if case == "slow-send":
            started.set()
            await asyncio.Event().wait()
        sent.append((kind, text, len(chat.starts)))
        return "delivered"

    monkeypatch.setattr(chat.turns.controller, "emit_agent_message", emit, raising=False)
    async with _loopback_v2_client(_idle_routes(OLD, rows), generation_id="observed") as server:
        await chat.attach(server).restore_active_polls()
        if case == "slow-send":
            await asyncio.wait_for(started.wait(), 1)
            try:
                assert (await asyncio.wait_for(chat.turns.cancel(SID, person_stop=True), 2))["ok"]
            finally:
                await chat.turns.release_for_service_shutdown()
        else:
            await asyncio.wait_for(chat.turns._owner_observers[TID], 2)
    assert sent == ([('result', 'recovered answer', 0)] if case == "matched" else [])
    assert [text for _, text in chat.starts] == ["new request"]


async def test_observer_wait_check_is_off_controller_loop(chat, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    import threading

    loop_thread = threading.get_ident()
    touched = asyncio.Event()
    loop = asyncio.get_running_loop()
    reads = []
    get = deliveries.get_turn

    def read(*args, **kwargs):
        reads.append(threading.get_ident())
        loop.call_soon_threadsafe(touched.set)
        return get(*args, **kwargs)

    async def wait(_):
        monkeypatch.setattr(deliveries, "get_turn", read)
        return False

    from storage.opencode_owner import poll_owner
    try:
        await chat.turns.gate_opencode_restore(poll_owner(chat.poll.to_dict()), SimpleNamespace(observe_restart_owner=wait))
        await asyncio.wait_for(touched.wait(), 1)
        assert loop_thread not in reads
    finally:
        await chat.turns.release_for_service_shutdown()


def test_isolation_notice_explains_lost_native_context():
    """MESSAGE-DELIVERY-354."""
    import json
    from pathlib import Path

    for lang, phrase in [("en", "no longer remembers"), ("zh", "不记得前面聊过什么")]:
        catalog = json.loads((Path(__file__).parents[1] / "vibe" / "i18n" / f"{lang}.json").read_text())
        assert phrase in catalog["turn"]["interrupted"]["ownerAbandoned"]


async def test_recovered_result_settles_owning_run_and_wakes_callback_once(chat, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-353."""
    from pathlib import Path
    from unittest.mock import Mock

    from sqlalchemy import select

    from core.scheduled_tasks import ScheduledTaskService, TaskExecutionStore
    from modules.agents.opencode.server import native_message_id_for_attempt
    from storage.background import SQLiteBackgroundTaskStore
    from storage.models import agent_runs
    from tests.test_opencode_v2_recovery_f3_f6 import _idle_routes, _reply
    from tests.test_runtime_ownership import _run

    with chat.engine.begin() as conn:
        _run(conn, "run-old", status="running", backend="opencode", session_id=SID, delivery_id="initial")
        conn.execute(update(agent_runs).where(agent_runs.c.id == "run-old").values(
            callback_session_id="ses_callback", callback_status="pending",
        ))
    store = SQLiteBackgroundTaskStore(Path(chat.engine.url.database))
    service = ScheduledTaskService.__new__(ScheduledTaskService)
    service.controller = chat.turns.controller
    service.request_store = TaskExecutionStore(root=tmp_path / "unused-file-store")
    service.request_store._sqlite = store
    service._wake_runtime_work = Mock()
    chat.turns.controller.scheduled_task_service = service
    monkeypatch.setattr(chat.turns.controller, "emit_agent_message", AsyncMock(return_value="delivered"), raising=False)
    prompt = native_message_id_for_attempt(chat.poll.processing_indicator["delivery_start_attempt_id"])
    rows = [_reply("msg_done", "recovered answer", 100), {"id": prompt, "type": "user", "text": "old request"}]
    try:
        async with _loopback_v2_client(_idle_routes(OLD, rows), generation_id="observed") as server:
            await chat.attach(server).restore_active_polls()
            await asyncio.wait_for(chat.turns._owner_observers[TID], 2)
        with chat.engine.connect() as conn:
            run = conn.execute(select(agent_runs).where(agent_runs.c.id == "run-old")).mappings().one()
            terminal = deliveries.get_turn(conn, TID)
        assert (run["status"], run["result_text"]) == ("succeeded", "recovered answer")
        chat.turns._settle_agent_run_ids_from_terminal_turn(["run-old"], terminal)
        service._wake_runtime_work.assert_called_once()
    finally:
        store.close()
