"""Dispatch-to-receipt integration; a synthetic engine, real Hub and SQLite Turn/Delivery authorities."""

from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from dataclasses import replace
from functools import wraps
import json
from types import SimpleNamespace
from uuid import uuid4

import aiohttp
import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from config.paths import get_state_dir
from core.handlers.model_hub.native_refusal import NativeRefusal
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway, SETTLED_BY_TERMINAL_RESULT
from modules.agents.model_hub import ModelHubRuntimeRouter, resolve_model_hub_launch
from storage import message_deliveries as deliveries
from storage.settings_service import upsert_scope
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_vibey_agent import NOW, _context, _insert_session, engine  # noqa: F401
from vibe.model_hub_runtime import supervisor as supervisor_module
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineConnection
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor

MODEL = "shared-model"


def wire_module():
    from vibe.model_hub_runtime import native_responses_wire

    return native_responses_wire


MANIFEST = "a" * 64
ENGINE_VERSION = "fixture-engine.1"


def claim(db, session, turn, actor="u1", *, platform="telegram", source="user", metadata=None):
    with db.begin() as conn:
        scope = upsert_scope(conn, platform=platform, scope_type="channel", native_id="C1", now=NOW)
        from storage.models import agent_sessions

        if conn.execute(agent_sessions.select().where(agent_sessions.c.id == session)).first() is None:
            _insert_session(conn, session, scope)
        delivery = deliveries.insert_delivery(
            conn,
            delivery_id="dlv_" + turn,
            session_id=session,
            priority="p3",
            state="reserved",
            dispatch_text=turn,
            snapshot=deliveries.message_snapshot(
                scope_id=scope,
                session_id=session,
                platform=platform,
                author="user",
                author_id=actor,
                source=source,
                metadata=metadata,
                message_type="user",
                text=turn,
            ),
        )
        deliveries.claim_start_batch(
            conn, turn_id=turn, session_id=session, backend="vibey", deliveries=[delivery], dispatch_text=turn
        )
    ctx = _context(platform, session, turn_id=turn, delivery_id="dlv_" + turn)
    ctx.user_id = actor
    return ctx


def accept(db, turn):
    with db.begin() as conn:
        assert deliveries.bind_native_start(
            conn,
            turn,
            expected_version=deliveries.get_turn(conn, turn)["version"],
            runtime_key="fixture",
            runtime_turn_id=turn,
            native_turn_id=turn,
        )
        assert deliveries.materialize_start_acceptance(conn, turn_id=turn, evidence={"kind": "test"})


async def settle(db, router, turn):
    with db.begin() as conn:
        assert deliveries.terminalize_turn(
            conn, turn, outcome="completed", settled_by=SETTLED_BY_TERMINAL_RESULT, evidence_kind="test"
        )["changed"]
    completion = router.settle_turn(turn, settled_by=SETTLED_BY_TERMINAL_RESULT, ts=NOW)
    if completion is not None:
        await completion


@asynccontextmanager
async def fixture_hub(tmp, monkeypatch, *, mode="ok", with_alternate=False, protocol="responses.native.v2", ready_frame=None,
                      relay=False):
    frames = []
    connections = []
    monkeypatch.setattr(supervisor_module, "SEND_ONLY_WHAT_IS_NEW", True)
    store = EngineStateStore(tmp / "engine-state")
    source = _source("src_native001", "Fixture")
    source.credential_ref = store.store_api_key("synthetic-only", vendor="openai", protocol="openai_responses")
    sources = [source]
    if with_alternate:
        alternate = _source("src_ordinary002", "Ordinary HTTP fixture")
        alternate.credential_ref = store.store_api_key("synthetic-alternate", vendor="openai", protocol="openai_responses")
        sources.append(alternate)
    if relay:
        source.models = [replace(source.models[0], id=f"{MODEL}-{level}") for level in ("medium", "high")]
    service = _vibey_service(tmp, sources)
    if relay:
        agent = service.store.config.agents["vibey"]
        agent.models[0].id = MODEL
        agent.routes = {}
    installed = service.adapter.ensure_installed  # Synthetic package boundary shared with the ordinary HTTP fixture.
    get_state_dir().mkdir(parents=True, exist_ok=True)  # same per-test instance as the Turn/Delivery SQLite fixture
    supervisor = EngineSupervisor(installer=object(), state_store=store)
    adapter = CLIProxyEngineAdapter(supervisor=supervisor)
    service.adapter = adapter
    monkeypatch.setattr(adapter, "ensure_installed", installed)
    await service._ensure_engine_synced()
    record = store.get_source(source.id)
    assert record is not None
    routed = f"{record.prefix}/{MODEL}" + ("-high" if relay else "")

    async def strict_peer(sock):
        connections.append(sock)
        assert sock.request.path == "/v1/responses"
        assert sock.request.headers["Authorization"] == "Bearer synthetic-loopback"
        assert sock.request.headers["X-Responses-Prefix"] == record.prefix
        assert sock.request.headers["X-Responses-Model"] == routed
        binding = dict(
            generation=str(uuid4()),
            auth_index="fixture-principal",
            model=routed,
            registration_epoch=1,
            credential_version=1,
        )
        if mode == "invalid_ready":
            await sock.send('{"type":"native.ready"}')
            await sock.wait_closed()
            return
        ready = {"type": "native.ready", **binding}
        if sock.subprotocol != "responses.native.v1":
            ready.update(capability="responses.native.v2", engine_version=ENGINE_VERSION)
        if sock.subprotocol is None:
            # Even a valid v2 READY cannot substitute for WS selection. Don't let a READY timeout pass this test.
            try:
                await sock.send(json.dumps(ready))
                frames.append(json.loads(await sock.recv()))
            except ConnectionClosed:
                pass  # Correct client: closed before any create.
            return
        await sock.send(json.dumps(ready) if ready_frame is None else ready_frame(ready))
        remembered = None
        async for raw in sock:
            frame = json.loads(raw)
            frames.append(frame)
            assert frame["type"] == "response.create" and frame["model"] == routed
            event = frame["event_id"]
            response = f"resp_{len(frames)}"
            if callable(mode) and await mode(sock, event):
                return
            if mode == "consumer" and len(frames) == 5:
                await sock.send(json.dumps({"type":"native.rejected", "disposition":"parent_rejected", "event_id":event}))
                await sock.close(code=1008)
                return
            if mode == "drop":
                await sock.close()
                return
            if mode == "reject":
                await sock.send(json.dumps({"type": "native.rejected", "disposition": "not_sent", "event_id": event}))
                return
            if mode in ("not_begun", "not_begun_after_output"):
                if mode == "not_begun_after_output":
                    await sock.send(json.dumps({"type": "native.event", "event_id": event, "event": {
                        "type": "response.created", "response": {"id": response, "status": "in_progress"}}}))
                await sock.send(json.dumps({"type": "native.rejected", "disposition": "not_begun", "event_id": event}))
                return
            if mode == "embedded":
                await sock.send(
                    json.dumps({"type": "native.event", "event_id": event, "event": {"type": "native.committed"}})
                )
                return
            if mode == "consumer":
                if 'previous_response_id' not in frame:
                    first = frame['input'][0]['content'][0]['text']
                    remembered = first.removeprefix('remember ') if first.startswith('remember ') else None
                await sock.send(json.dumps({"type":"native.event", "event_id":event, "event":{
                    "type":"response.output_item.added", "output_index":0, "item":{"type":"message", "id":"msg"}}}))
                await sock.send(json.dumps({"type":"native.event", "event_id":event, "event":{
                    "type":"response.output_text.delta", "output_index":0, "delta":remembered or "missing"}}))
            await sock.send(
                json.dumps(
                    {
                        "type": "native.event",
                        "event_id": event,
                        "event": {
                            "type": "response.completed",
                            "response": {
                                "id": response,
                                "status": "completed",
                                **({"output": [{"type":"message", "content":[{"type":"output_text", "text":remembered or "missing"}]}]} if mode == "consumer" else {}),
                                "usage": {"input_tokens": 3, "output_tokens": 1},
                            },
                        },
                    }
                )
            )
            # Synthetic provider boundary for byte-accounting only; not evidence about the CPA implementation.
            provider_frame = frame.copy()
            if sock.subprotocol == "responses.native.v2":
                del provider_frame['event_id']
            provider_bytes = json.dumps(provider_frame, ensure_ascii=False, separators=(',', ':')).encode()
            await sock.send(
                json.dumps(
                    {
                        "type": "native.committed",
                        "event_id": event,
                        "response_id": response,
                        "frame_bytes": len(provider_bytes),
                        **binding,
                        **({"registration_epoch": 2} if mode == "changed_epoch" else {}),
                    }
                )
            )

    offers = []

    def select_protocol(_sock, offered):
        offers.append(tuple(offered))
        return protocol if protocol in offered else None

    async with serve(strict_peer, "127.0.0.1", 0, subprotocols=[protocol], select_subprotocol=select_protocol) as server:
        port = server.sockets[0].getsockname()[1]
        # Attach the simulated live engine at the supervisor process boundary, never inject a Hub route or grant.
        supervisor._connection = EngineConnection(f"http://127.0.0.1:{port}", "synthetic-mgmt", "synthetic-loopback")
        supervisor._generation = SimpleNamespace(manifest_sha256=MANIFEST, runtime_version=ENGINE_VERSION)
        supervisor._process = SimpleNamespace(poll=lambda: None)
        supervisor._native_launch = "synthetic-process"
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        try:
            yield SimpleNamespace(
                controller=SimpleNamespace(model_hub_runtime=router),
                gateway=gateway,
                offers=offers,
                frames=frames,
                sockets=connections,
                service=service,
                supervisor=supervisor,
            )
        finally:
            await gateway.close()


async def resolved_launch(hub, ctx):
    turn = ctx.platform_specific["turn_token"]
    session = ctx.platform_specific["agent_session_id"]
    return await resolve_model_hub_launch(
        hub.controller, "vibey", "menu-alias", process_scope=f"vibey:{session}", context=ctx, turn_id=turn
    )


async def launch(hub, ctx):
    result = await resolved_launch(hub, ctx)
    hop = result.to_hop_resolution()
    assert "native_responses_grant" not in hop["request_headers"]
    return hop


def assert_http_handback(row, disposition="not_sent"):
    assert set(row) == {"disposition", "require_fresh_grant", "http_handback"}
    assert row["disposition"] == disposition and row["require_fresh_grant"] is True
    marker = row["http_handback"]
    assert isinstance(marker, str) and len(marker) == 32 and set(marker) <= set("0123456789abcdef")
    return marker


async def exchange(client, hop, parent=None, items=("first",), *, grant=None):
    headers = {
        "Authorization": "Bearer " + hop["token"],
        **hop["request_headers"],
        "x-avibe-responses-grant": grant if grant is not None else hop["native_responses_grant"],
    }
    async with client.post(
        hop["base_url"] + "/responses/native",
        headers=headers,
        json={
            "parent": parent,
            "request": {"model": hop["runtime_model"], "input": list(items), "store": False, "stream": True},
        },
    ) as response:
        assert response.status == 200, (response.status, await response.text())
        return [json.loads(line) for line in (await response.read()).splitlines()]


@pytest.mark.asyncio
async def test_native_admission_and_commit_recheck_the_selected_relay_member(engine, tmp_path, monkeypatch):
    from vibe import system_secrets

    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
    async with fixture_hub(tmp_path, monkeypatch, relay=True) as hub, aiohttp.ClientSession() as client:
        ctx = claim(engine, "session_relay", "turn_relay")
        selected = await resolve_model_hub_launch(
            hub.controller, "vibey", MODEL, process_scope="vibey:session_relay", context=ctx,
            turn_id="turn_relay", reasoning_effort="high",
        )
        assert selected.target_model == "shared-model-high" and selected.native_responses_grant
        accept(engine, "turn_relay")
        _, result = await exchange(client, selected.to_hop_resolution())
        assert result["disposition"] == "committed"


@pytest.mark.asyncio
async def test_native_io_does_not_own_hub_locks_and_transports_drain_before_reentry(engine, tmp_path, monkeypatch):
    """Assert lock/lease order at actual request boundaries; no timing or deliberately stalled peers."""
    from core.handlers.model_hub import native_gateway
    from vibe.model_hub_runtime import native_responses_wire as wire

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        service = hub.service
        adapter = service.adapter

        class DrainableLock(asyncio.Lock):
            async def acquire(self):
                assert adapter._active_transports == 0, "a transport owner cannot wait on a drain lock"
                return await super().acquire()

        for owner, attr in ((service, "_mutation_lock"), (adapter, "_routing_lock")):
            monkeypatch.setattr(owner, attr, DrainableLock())

        def assert_unlocked():
            assert not service._mutation_lock.locked() and not adapter._routing_lock.locked()

        read = native_gateway.read_witness

        @wraps(read)
        def observed_witness(*args):
            assert_unlocked()
            return read(*args)

        monkeypatch.setattr(native_gateway, "read_witness", observed_witness)

        visited = set()

        def observed(fn):
            @wraps(fn)
            async def call(*args, **kwargs):
                assert_unlocked()
                visited.add(fn.__name__)
                return await fn(*args, **kwargs)

            return call

        for name in ("dial", "negotiate", "submit", "observe"):
            monkeypatch.setattr(wire, name, observed(getattr(wire, name)))
        hop = await launch(hub, claim(engine, "session_ownership", "turn_ownership"))
        accept(engine, "turn_ownership")
        _, result = await exchange(client, hop)
        assert result["disposition"] == "committed" and visited == {"dial", "negotiate", "submit", "observe"}
        assert adapter._transports_idle.is_set() and not adapter._engine_admission.leases


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["ready", "commit"])
async def test_changed_projection_at_a_native_boundary_never_mints_parent(engine, tmp_path, monkeypatch, stage):
    from vibe.model_hub_runtime import native_responses_wire as wire

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "session_fence", "turn_fence"))
        accept(engine, "turn_fence")

        def rotate():
            with hub.supervisor._lock:
                hub.supervisor._next_generation_locked()

        if stage == "ready":
            negotiate = wire.negotiate

            async def changed(*args):
                ready = await negotiate(*args)
                rotate()
                return ready

            monkeypatch.setattr(wire, "negotiate", changed)
        else:
            observe = wire.observe

            async def changed(work, event_id, ready, parent, emit, check, **more):
                async def after_receipt():
                    rotate()
                    await check()

                return await observe(work, event_id, ready, parent, emit, after_receipt, **more)

            monkeypatch.setattr(wire, "observe", changed)
        result = (await exchange(client, hop))[-1]
        if stage == "ready":
            assert_http_handback(result)
        else:  # The answer is whole and is kept. Nothing may build on it.
            assert result["disposition"] == "committed" and result["reusable"] is False
        assert not hub.gateway._native.pool._entries
        assert len(hub.frames) == (0 if stage == "ready" else 1)
        assert hub.service.adapter._transports_idle.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["supervisor", "mutation"])
@pytest.mark.parametrize("call", [1, 2, 3])
async def test_two_requests_that_meet_wait_for_each_other(engine, tmp_path, monkeypatch, held, call):
    """Another chat reads or settles the same for some milliseconds: at the admission, before the connection, before the
    write. That said "not current", and a conversation of a megabyte went whole, or an answer was asked for twice."""
    import threading

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        current, calls = hub.supervisor.native_route_current, []

        def another_reads():
            has_it = threading.Event()

            def read():
                with hub.supervisor._lock:
                    has_it.set()
                    threading.Event().wait(0.05)

            threading.Thread(target=read, daemon=True).start()
            assert has_it.wait(2)

        async def another_settles(has_it):
            async with hub.service._mutation_lock:
                has_it.set()
                await asyncio.sleep(0.05)

        def met(route):
            calls.append(route)
            if len(calls) == call and held == "supervisor":
                another_reads()
            return current(route)

        monkeypatch.setattr(hub.supervisor, "native_route_current", met)
        if held == "mutation":
            submit = wire_module().submit

            async def busy(*args):
                has_it = asyncio.Event()
                task = asyncio.create_task(another_settles(has_it))
                await has_it.wait()
                try:
                    return await submit(*args)
                finally:
                    await task

            monkeypatch.setattr(wire_module(), "submit", busy)
        parent = None
        for n in (1, 2):  # And the conversation goes on with only what is new.
            hop = await launch(hub, claim(engine, "ses_met", f"turn_met_{n}"))
            accept(engine, f"turn_met_{n}")
            last = (await exchange(client, hop, parent))[-1]
            assert last["disposition"] == "committed" and "reusable" not in last
            parent = last["parent"]
            await settle(engine, hub.controller.model_hub_runtime, f"turn_met_{n}")
        assert len(hub.frames) == 2 and hub.frames[1]["previous_response_id"] and not hub.gateway._native.resting


@pytest.mark.asyncio
async def test_many_chats_at_once_all_send_only_what_is_new(engine, tmp_path, monkeypatch):
    """Each call looks its route up three times under one lock, on a disk that takes its time. Of 120 calls 3 went this road."""
    import time

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        read = hub.supervisor.state_store.get_source

        def slow_disk(source):
            time.sleep(0.002)
            return read(source)

        monkeypatch.setattr(hub.supervisor.state_store, "get_source", slow_disk)

        async def chat(n):
            parent = None
            for k in range(3):
                hop = await launch(hub, claim(engine, f"ses_many_{n}", f"turn_many_{n}_{k}"))
                accept(engine, f"turn_many_{n}_{k}")
                last = (await exchange(client, hop, parent))[-1]
                assert last["disposition"] == "committed" and "reusable" not in last
                parent = last["parent"]
                await settle(engine, hub.controller.model_hub_runtime, f"turn_many_{n}_{k}")

        await asyncio.gather(*(chat(n) for n in range(10)))
        assert len(hub.frames) == 30 and sum("previous_response_id" in frame for frame in hub.frames) == 20


@pytest.mark.asyncio
async def test_nobody_stands_behind_an_engine_that_is_being_replaced(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "ses_drain", "turn_drain"))
        accept(engine, "turn_drain")
        monkeypatch.setattr(hub.supervisor, "native_route_current", lambda _route: None)
        (only,) = await asyncio.wait_for(exchange(client, hop), 3)
        assert_http_handback(only)
        assert not hub.frames and not hub.gateway._native.resting


@pytest.mark.asyncio
async def test_a_line_that_is_cut_once_is_one_failure(engine, tmp_path, monkeypatch, caplog):
    """Four chats were answered as the line broke. The rest went from one minute to six hours in the same second."""
    caplog.set_level("INFO", logger="core.handlers.model_hub.native_gateway")
    everybody = asyncio.Barrier(4)

    async def cut(sock, event):
        await asyncio.wait_for(everybody.wait(), 5)
        await sock.close()
        return True

    async with fixture_hub(tmp_path, monkeypatch, mode=cut) as hub, aiohttp.ClientSession() as client:
        hops = []
        for n in range(4):
            hops.append(await launch(hub, claim(engine, f"ses_cut_{n}", f"turn_cut_{n}")))
            accept(engine, f"turn_cut_{n}")
        await asyncio.gather(*(exchange(client, hop) for hop in hops))
        assert len(hub.frames) == 4 and [failures for failures, _ in hub.gateway._native.resting.values()] == [1]
        assert [r.args[0] for r in caplog.records if "whole conversations" in r.message] == [60]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["dial", "ready"])
async def test_asyncio_timeout_before_write_returns_native_not_sent(engine, tmp_path, monkeypatch, stage):
    from vibe.model_hub_runtime import native_responses_wire as wire

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "session_timeout", "turn_timeout"))
        accept(engine, "turn_timeout")
        if stage == "dial":

            async def timeout(*args, **kwargs):
                raise asyncio.TimeoutError()

            monkeypatch.setattr(wire, "_NoRedirect", timeout)
        else:
            from websockets.asyncio.client import ClientConnection

            async def timeout(*args, **kwargs):
                raise asyncio.TimeoutError()

            monkeypatch.setattr(ClientConnection, "recv", timeout)
        first, = await exchange(client, hop)
        assert_http_handback(first)
        assert await exchange(client, hop) == [{"disposition": "not_sent", "require_fresh_grant": True}]
        assert not hub.frames and not hub.service.adapter._engine_admission.leases


@pytest.mark.asyncio
async def test_half_open_native_probe_continues_but_other_session_cannot_share_its_claim(engine, tmp_path, monkeypatch):
    from vibe.model_hub_runtime import native_responses_wire as wire

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        first = await launch(hub, claim(engine, "ses_owner", "turn_owner"))
        second = await launch(hub, claim(engine, "ses_other", "turn_other"))
        accept(engine, "turn_owner")
        accept(engine, "turn_other")
        recovery = hub.service.recovery
        source = hub.service.store.load().sources[0]
        now = recovery.monotonic()
        _, recorded = recovery.failed(source, "network", model_id=source.models[0].id, generation=0)
        assert recorded
        monkeypatch.setattr(recovery, "monotonic", lambda: now + 3600)
        submit = wire.submit
        refused = []

        async def check_other(*args, **kwargs):
            assert recovery.annotations(hub.service.store.load())[source.id, source.models[0].id].in_flight
            refused.extend(await exchange(client, second))
            return await submit(*args, **kwargs)

        monkeypatch.setattr(wire, "submit", check_other)
        result = (await exchange(client, first))[-1]
        assert result["disposition"] == "committed"
        assert len(refused) == 1
        assert_http_handback(refused[0])
        assert len(hub.frames) == len(hub.sockets) == 1
        assert (source.id, source.models[0].id) not in recovery.annotations(hub.service.store.load())


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["config", "revocations"])
async def test_native_authority_read_yields_controller_to_another_session(engine, tmp_path, monkeypatch, reader):
    import threading

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "ses_disk", "turn_disk"))
        other = await launch(hub, claim(engine, "ses_otherdisk", "turn_otherdisk"))
        accept(engine, "turn_disk")
        accept(engine, "turn_otherdisk")
        owner, name = (hub.service.store, "load") if reader == "config" else (hub.service.revocations, "list")
        original = getattr(owner, name)
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered, release = asyncio.Event(), threading.Event()

        def measured():
            # Never stall even a failing implementation on the controller thread.
            assert threading.get_ident() != loop_thread
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
            return original()

        monkeypatch.setattr(owner, name, measured)
        pending = asyncio.create_task(exchange(client, hop))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert (await exchange(client, other, grant="absent"))[-1]["disposition"] == "not_sent"
            assert not pending.done()
        finally:
            release.set()
            result = await pending
        assert result[-1]["disposition"] == "committed"


@pytest.mark.asyncio
async def test_duplicate_while_native_owner_is_writing_never_offers_http(engine, tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def held(sock, event):
        entered.set()
        await release.wait()
        return False

    async with fixture_hub(tmp_path, monkeypatch, mode=held) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "ses_held", "turn_held"))
        accept(engine, "turn_held")
        owner = asyncio.create_task(exchange(client, hop))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert await exchange(client, hop) == [{"disposition": "not_sent"}]
        finally:
            release.set()
            result = await owner
        assert result[-1]["disposition"] == "committed" and len(hub.frames) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("with_parent", [False, True], ids=["seed", "continuation"])
async def test_closed_engine_admission_refuses_before_write_and_requires_fresh_launch(
    engine, tmp_path, monkeypatch, with_parent
):
    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        ctx = claim(engine, "ses_draining", "turn_draining")
        hop = await launch(hub, ctx)
        accept(engine, "turn_draining")
        parent = None
        if with_parent:
            parent = (await exchange(client, hop))[-1]["parent"]
        baseline = len(hub.sockets), len(hub.frames)
        admission = hub.service.adapter._engine_admission
        admission.close("engine_withdrawn")
        try:
            refusal, = await exchange(client, hop, parent)
            assert_http_handback(refusal)
        finally:
            admission.reopen()
        assert await exchange(client, hop, parent) == [{"disposition": "not_sent", "require_fresh_grant": True}]
        assert (len(hub.sockets), len(hub.frames)) == baseline
        assert not admission.leases and hub.service.adapter._transports_idle.is_set()
        fresh = await launch(hub, ctx)
        assert fresh["native_responses_grant"] != hop["native_responses_grant"]
        assert (await exchange(client, fresh))[-1]["disposition"] == "committed"


@pytest.mark.asyncio
async def test_dispatch_two_claimed_turns_keep_one_socket_only_after_verified_commit(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        ctx = claim(engine, "ses_native", "turn_first")
        first = await launch(hub, ctx)
        assert first.get("native_responses_grant")
        accept(engine, "turn_first")
        event, result = await exchange(client, first)
        assert event["event"]["response"]["id"] == "resp_1"
        assert result["disposition"] == "committed" and result["frame_bytes"] > 0
        await settle(engine, hub.controller.model_hub_runtime, "turn_first")
        second = await launch(hub, claim(engine, "ses_native", "turn_second"))
        accept(engine, "turn_second")
        assert second["native_responses_grant"] != first["native_responses_grant"]
        assert await exchange(client, second, result["parent"], grant=first["native_responses_grant"]) == [
            {"disposition": "not_sent", "require_fresh_grant": True}
        ]
        _, next_result = await exchange(client, second, result["parent"], ["new"])
        assert next_result["disposition"] == "committed"
        assert next_result["parent"] == {**result["parent"], "response": "resp_2"}
        assert len(hub.sockets) == 1
        assert [(f["input"], f.get("previous_response_id")) for f in hub.frames] == [
            (["first"], None),
            (["new"], "resp_1"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "disposition", "writes"),
    [
        ("invalid_ready", "not_sent", 0),
        ("reject", "not_sent", 1),
        ("not_begun", "not_begun", 1),
        ("not_begun_after_output", "unknown", 1),
        ("drop", "unknown", 1),
        ("embedded", "unknown", 1),
        ("changed_epoch", "unknown", 1),
    ],
)
async def test_engine_evidence_is_independent_and_no_ambiguous_replay(
    engine, tmp_path, monkeypatch, mode, disposition, writes
):
    async with fixture_hub(tmp_path, monkeypatch, mode=mode) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "session_evidence", "turn_evidence"))
        accept(engine, "turn_evidence")
        result = (await exchange(client, hop))[-1]
        assert result["disposition"] == disposition and "parent" not in result
        if disposition in ("not_sent", "not_begun"):
            assert_http_handback(result, disposition)
            assert await exchange(client, hop) == [{"disposition": "not_sent", "require_fresh_grant": True}]
        assert len(hub.frames) == writes and len(hub.sockets) == 1
        assert not hub.service.adapter._engine_admission.leases


@pytest.mark.asyncio
async def test_an_older_engine_is_never_offered_native(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        hub.supervisor._generation.asset_release_tag, older = "the one in use", {"the one in use"}
        hub.supervisor.lifecycle = SimpleNamespace(is_older=older.__contains__)
        result = await resolved_launch(hub, claim(engine, "session_old", "turn_old"))
        assert result.native_responses_refusal is NativeRefusal.NO_GENERATION
        assert result.pending_first_bind is result.native_responses_grant is None
        assert not hub.sockets and not hub.frames
        older.clear()  # The packaged engine has taken over.
        assert (await launch(hub, claim(engine, "session_new", "turn_new"))).get("native_responses_grant")
        hub.supervisor.lifecycle = None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["reject", "not_begun", "drop"])
async def test_a_source_that_does_not_take_this_road_rests(engine, tmp_path, monkeypatch, mode, caplog):
    """A relay without WebSocket is asked after 1 min, 10 min, 1 h and then every 6 h, not at every request."""
    caplog.set_level("INFO", logger="core.handlers.model_hub.native_gateway")
    async with fixture_hub(tmp_path, monkeypatch, mode=mode, with_alternate=True) as hub, aiohttp.ClientSession() as client:
        now = [1000.0]
        monkeypatch.setattr(hub.service.recovery, "monotonic", lambda: now[0])
        for n, seconds in enumerate((60, 600, 3600, 21600, 21600)):
            hop = await launch(hub, claim(engine, f"ses_rest_{n}", f"turn_rest_{n}"))
            assert hop.get("native_responses_grant")
            accept(engine, f"turn_rest_{n}")
            await exchange(client, hop)
            await settle(engine, hub.controller.model_hub_runtime, f"turn_rest_{n}")
            now[0] += seconds - 1
            resting = await resolved_launch(hub, claim(engine, f"ses_calm_{n}", f"turn_calm_{n}"))
            assert resting.native_responses_refusal is NativeRefusal.RESTING and resting.native_responses_grant is None
            now[0] += 1
        assert len(hub.frames) == 5
        assert [r.args[0] for r in caplog.records if "whole conversations" in r.message] == [60, 600, 3600, 21600, 21600]


@pytest.mark.asyncio
async def test_a_source_that_takes_the_connection_and_stays_silent_holds_nobody_for_long(engine, tmp_path, monkeypatch):
    from core.handlers.model_hub import native_gateway

    async def silent(sock, event):
        if len(hub.frames) == 1:
            return False  # The first answer comes.
        await sock.wait_closed()
        return True

    monkeypatch.setattr(native_gateway, "_FIRST_SIGN_SECONDS", 0.3)
    async with fixture_hub(tmp_path, monkeypatch, mode=silent) as hub, aiohttp.ClientSession() as client:
        native = hub.gateway._native
        for n in range(2):
            hop = await launch(hub, claim(engine, f"ses_silent_{n}", f"turn_silent_{n}"))
            accept(engine, f"turn_silent_{n}")
            answer = asyncio.create_task(exchange(client, hop))
            if n == 0:
                assert (await answer)[-1]["disposition"] == "committed" and len(native.proven) == 1
            else:  # Once proven it has the ordinary time: a long thought is no fault.
                assert not (await asyncio.wait({answer}, timeout=1))[0]
                native.pool.invalidate("ses_silent_1")
                await asyncio.gather(answer, return_exceptions=True)
            await settle(engine, hub.controller.model_hub_runtime, f"turn_silent_{n}")
        assert not native.resting
        native.proven.clear()
        hop = await launch(hub, claim(engine, "ses_silent_2", "turn_silent_2"))
        accept(engine, "turn_silent_2")
        assert await asyncio.wait_for(exchange(client, hop), 5) == [{"disposition": "unknown"}]
        assert [failures for failures, _ in native.resting.values()] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["stop", "engine"])
async def test_an_answer_cut_off_on_this_machine_rests_no_source(engine, tmp_path, monkeypatch, ended_by):
    async def peer(sock, event):
        if ended_by == "stop":
            hub.gateway._native.finish("turn_cut", True)
        else:
            hub.supervisor._config_generation += 1  # Another configuration or another engine.
            await sock.close()
        return True

    async with fixture_hub(tmp_path, monkeypatch, mode=peer) as hub, aiohttp.ClientSession() as client:
        hop = await launch(hub, claim(engine, "ses_cut", "turn_cut"))
        accept(engine, "turn_cut")
        if ended_by == "stop":
            with pytest.raises(aiohttp.ClientError):  # The request itself is ended.
                await exchange(client, hop)
        else:
            assert await exchange(client, hop) == [{"disposition": "unknown"}]
        assert len(hub.frames) == 1 and not hub.gateway._native.resting


@pytest.mark.asyncio
async def test_an_answer_ends_the_rest_and_an_ended_parent_begins_none(engine, tmp_path, monkeypatch, caplog):
    async def refuse_the_second(sock, event):
        if len(hub.frames) != 2:
            return False
        await sock.send(json.dumps({"type": "native.rejected", "disposition": "not_sent", "event_id": event}))
        return True

    caplog.set_level("INFO", logger="core.handlers.model_hub.native_gateway")
    async with fixture_hub(tmp_path, monkeypatch, mode=refuse_the_second) as hub, aiohttp.ClientSession() as client:
        native = hub.gateway._native
        ctx = claim(engine, "ses_parent", "turn_a")
        first = await launch(hub, ctx)
        native.resting[native.launches["turn_a"].identity] = (3, 0.0)
        accept(engine, "turn_a")
        _, committed = await exchange(client, first)
        assert not native.resting
        await settle(engine, hub.controller.model_hub_runtime, "turn_a")
        second = await launch(hub, claim(engine, "ses_parent", "turn_b"))
        accept(engine, "turn_b")
        (refused,) = await exchange(client, second, committed["parent"], ["new"])
        assert refused["disposition"] == "not_sent" and not native.resting
        assert "sent only what is new" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,reason", [
    ("config_io", "config_read_failed"), ("config_value", "config_invalid"),
    ("journal_io", "revocation_journal_read_failed"), ("bad_bytes", "revocation_journal_invalid"),
    ("bad_schema", "revocation_journal_invalid"), ("pending", "revocation_pending"),
])
async def test_authority_refusal_of_resolved_launch(engine, tmp_path, monkeypatch, fault, reason):
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        journal = hub.service.revocations
        admit = hub.gateway.admit_native_launch

        async def fault_at_admission(*args):
            # Resolve the real route first. The ordinary resolve and native authority read are independent.
            with monkeypatch.context() as patch:
                if fault.startswith("config_"):
                    def failed_load():
                        raise (OSError if fault == "config_io" else ValueError)("private fixture text")
                    patch.setattr(hub.service.store, "load", failed_load)
                    patch.setattr(journal, "list", lambda: pytest.fail("journal read after config refusal"))
                elif fault == "journal_io":
                    journal.path.mkdir(parents=True)  # read_text fails on a directory
                elif fault == "pending":
                    journal.add("unrelated", "fixture-ref")
                else:
                    journal.path.parent.mkdir(parents=True, exist_ok=True)
                    journal.path.write_bytes(b"\xff" if fault == "bad_bytes" else b"{}")
                return await admit(*args)

        monkeypatch.setattr(hub.gateway, "admit_native_launch", fault_at_admission)
        selected = await resolved_launch(hub, claim(engine, "ses_authority_fault", "turn_authority_fault"))
        assert selected.native_responses_refusal.value == reason
        assert selected.native_responses_grant is selected.pending_first_bind is None
        assert not hub.gateway._native.launches and not hub.sockets


@pytest.mark.asyncio
async def test_local_web_and_harness_continue_the_same_sessions_committed_parent(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        parent = None
        for index, (actor, source) in enumerate((("local", "user"), ("scheduler", "harness"), ("local", "user"))):
            turn = f"turn_owned_{index}"
            hop = await launch(hub, claim(engine, "ses_owned", turn, actor, platform="avibe", source=source))
            assert hop.get("native_responses_grant"), (actor, source)
            accept(engine, turn)
            result = (await exchange(client, hop, parent, [str(index)]))[-1]
            assert result["disposition"] == "committed"
            parent = result["parent"]
            await settle(engine, hub.controller.model_hub_runtime, turn)
        assert len(hub.sockets) == 1
        assert [frame.get("previous_response_id") for frame in hub.frames] == [None, "resp_1", "resp_2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no-session", "remote-missing", "remote-mismatch", "delegated", "nested-delegated"])
async def test_no_grant_without_owned_session_and_current_external_access(engine, tmp_path, monkeypatch, case):
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY as key
    from core.handlers.model_hub import native_turn_authority as authority

    # A formerly valid external authority no longer resolves on this instance. Owning a
    # dispatched Turn does not turn that refusal into local owner authority.
    monkeypatch.setattr(authority, "resource_user_context_from_metadata", lambda _: None)
    remote = case.startswith("remote-")
    metadata = {key: {"sub": "other"}}
    if case in ("no-session", "remote-missing"):
        metadata = {}
    elif case == "nested-delegated":
        metadata = {"scheduled_provenance": {"platform_specific": {"message_metadata": metadata}}}
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        ctx = claim(engine, "ses_authority", "turn_authority", "remote:owner" if remote else "task",
                    platform="avibe", source="user" if remote else "harness", metadata=metadata)
        if case == "no-session":
            ctx.platform_specific["agent_session_id"] = "ses_absent"
        assert "native_responses_grant" not in await launch(hub, ctx)
        assert not hub.frames and not hub.gateway._native.launches


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["cut", "actor", "credential", "revoked", "generation", "session"])
async def test_new_authority_never_inherits_old_parent(engine, tmp_path, monkeypatch, change):
    from sqlalchemy import update
    from storage.models import agent_sessions, messages

    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        one = await launch(hub, claim(engine, "ses_one", "turn_one"))
        accept(engine, "turn_one")
        _, result = await exchange(client, one)
        await settle(engine, hub.controller.model_hub_runtime, "turn_one")
        two = await launch(hub, claim(engine, "ses_two" if change == "session" else "ses_one", "turn_two"))
        accept(engine, "turn_two")
        if change == "credential":
            source = hub.service.store.config.sources[0]
            source.credential_ref = hub.supervisor.state_store.store_api_key(
                "synthetic-replaced", vendor="openai", protocol="openai_responses"
            )
        elif change == "revoked":
            source = hub.service.store.load().sources[0]
            hub.service.revocations.add(source.id, source.credential_ref)
        elif change == "generation":
            with hub.supervisor._lock:
                hub.supervisor._next_generation_locked()
        elif change == "cut":
            with engine.begin() as conn:
                conn.execute(
                    update(agent_sessions).where(agent_sessions.c.id == "ses_one").values(session_anchor="new-cut")
                )
        elif change == "actor":
            with engine.begin() as conn:
                row = deliveries.get_delivery(conn, "dlv_turn_two")
                conn.execute(
                    update(messages).where(messages.c.id == row["message_id"]).values(author_id="another-actor")
                )
        refused = (await exchange(client, two, result["parent"]))[-1]
        assert refused["disposition"] in ("not_sent", "parent_rejected") and "parent" not in refused
        assert len(hub.frames) == len(hub.sockets) == 1
