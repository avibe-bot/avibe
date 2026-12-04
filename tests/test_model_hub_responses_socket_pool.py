"""The pool owns sockets, not identity or receipt parsing. Loopback peers are NOT CPA conformance evidence."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from vibe.model_hub_runtime.native_responses_wire import Ready

from core.handlers.model_hub.responses_sockets import (
    AmbiguousWrite,
    AuthorizedTurn,
    Binding,
    CommittedResponse,
    NotSent,
    ResponsesSocketPool,
)


SCOPE = Binding(
    "session-a", "branch-a", "source-a", "credential-a", "auth-a", "version-a", "model-a", "route/model-a"
)
TURN = AuthorizedTurn("turn-1", SCOPE)
FULL = {"type": "response.create", "model": "route/model-a", "input": ["first", "second"]}
READY = Ready("5f32754d-6604-4b82-ae94-702a5ec25603", "auth-a", 2, 3, SCOPE.routed_model)
RECEIPT = CommittedResponse(READY.auth_index, READY.model, READY.generation, "response-a")


@asynccontextmanager
async def peer(protocol="responses.native.v2"):
    frames = []
    connected = asyncio.Queue()

    async def handle(socket):
        await connected.put(socket)
        async for data in socket:
            frames.append(json.loads(data))
            await socket.send("ack")

    async with serve(handle, "127.0.0.1", 0, subprotocols=[protocol] if protocol else None) as server:
        port = server.sockets[0].getsockname()[1]

        async def dial():
            return await connect(f"ws://127.0.0.1:{port}", subprotocols=["responses.native.v2"], proxy=None)

        yield dial, connected, frames


async def seed(pool, dial, grant=TURN):
    with pool.turn(lambda: grant) as work:
        work.attach(await dial())
        work.bind_ready(READY)
        await work.send_create(FULL)
        assert await work.receive() == "ack"
        return work.commit("response-a", RECEIPT)


@pytest.mark.asyncio
async def test_only_exact_authorized_owner_latest_parent_and_receipt_keep_original_connection():
    pool = ResponsesSocketPool()
    async with peer() as (dial, connected, frames):
        try:
            parent = await seed(pool, dial)
            # A client handle and parent ID name a resource; neither grants access.
            for field in (
                "session",
                "branch",
                "source",
                "credential_generation",
                "engine_generation",
                "engine_version",
                "model",
                "routed_model",
            ):
                with pytest.raises(NotSent):
                    with pool.turn(lambda: AuthorizedTurn("turn-2", replace(SCOPE, **{field: "other"}), TURN.turn), parent):
                        pytest.fail("cross-boundary use")
            for wrong in (replace(parent, association="other"), replace(parent, response="other")):
                with pytest.raises(NotSent), pool.turn(lambda: TURN, wrong):
                    pytest.fail("stale handle admitted")
            with pytest.raises(NotSent), pool.turn(lambda: AuthorizedTurn("turn-3", SCOPE, "intervening"), parent):
                pytest.fail("parent from before an intervening turn admitted")
            turn = AuthorizedTurn("turn-2", SCOPE, TURN.turn)
            with pool.turn(lambda: turn, parent) as work:
                await work.send_create({**FULL, "input": ["delta"], "previous_response_id": "response-a"})
                assert await work.receive() == "ack"
                next_parent = work.commit("response-b", replace(RECEIPT, response="response-b"))
            assert next_parent.association == parent.association
            with pytest.raises(NotSent), pool.turn(lambda: turn, parent):
                pytest.fail("old parent reused")
            assert connected.qsize() == 1
            assert [(len(f["input"]), f.get("previous_response_id")) for f in frames] == [(2, None), (1, "response-a")]
        finally:
            pool.close()


@pytest.mark.asyncio
async def test_legacy_negotiation_change_of_live_grant_and_parented_first_frame_send_nothing():
    pool = ResponsesSocketPool()
    try:
        async with peer(None) as (dial, _, frames):
            with pytest.raises(NotSent), pool.turn(lambda: TURN) as work:
                work.attach(await dial())
            assert not frames
        async with peer() as (dial, _, frames):
            for frame, revoke in (
                ({**FULL, "previous_response_id": "stale"}, False),
                ({**FULL, "type": "response.append"}, False),
                ({k: v for k, v in FULL.items() if k != "type"}, False),
                ({**FULL, "model": "other/route"}, False),
                (FULL, True),
            ):
                grant = TURN
                with pytest.raises(NotSent), pool.turn(lambda: grant) as work:
                    work.attach(await dial())
                    work.bind_ready(READY)
                    if revoke:
                        grant = None
                    await work.send_create(frame)
            assert not frames
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_mismatched_receipt_abandons_socket_without_model_replay():
    pool = ResponsesSocketPool()
    async with peer() as (dial, _, frames):
        try:
            for field in ("auth_index", "model", "generation", "response"):
                parent = await seed(pool, dial)
                with pool.turn(lambda: TURN, parent) as work:
                    await work.send_create({**FULL, "previous_response_id": parent.response})
                    assert await work.receive() == "ack"
                    receipt = replace(replace(RECEIPT, response="response-b"), **{field: "other"})
                    assert work.commit("response-b", receipt) is None
                with pytest.raises(NotSent), pool.turn(lambda: TURN, parent):
                    pytest.fail("uncommitted parent still live")
            assert len(frames) == 8
        finally:
            pool.close()


@pytest.mark.asyncio
async def test_busy_slots_include_opening_and_release_on_cancel_idle_eviction_ttl_and_disconnect():
    pool = ResponsesSocketPool(capacity=1, idle_seconds=0.1)
    async with peer() as (dial, connected, frames):
        try:
            waiting = asyncio.Event()

            async def opening():
                with pool.turn(lambda: TURN):
                    waiting.set()
                    await asyncio.Future()

            task = asyncio.create_task(opening())
            await waiting.wait()
            for other in (TURN, replace(TURN, binding=replace(SCOPE, session="b"))):
                with pytest.raises(NotSent), pool.turn(lambda: other):
                    pytest.fail("busy connection evicted or queued")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            parent = await seed(pool, dial)
            first = await connected.get()
            other = replace(TURN, binding=replace(SCOPE, session="b"))
            await seed(pool, dial, other)
            second = await connected.get()
            await asyncio.wait_for(first.wait_closed(), 1)  # evicted
            await asyncio.wait_for(second.wait_closed(), 1)  # idle expiry without a new checkout
            with pytest.raises(NotSent), pool.turn(lambda: TURN, parent):
                pytest.fail("reusing evicted generation")
            last_parent = await seed(pool, dial)
            third = await connected.get()
            await third.close()
            with pytest.raises(NotSent), pool.turn(lambda: TURN, last_parent):
                pytest.fail("closed peer admitted")
            assert len(frames) == 3
        finally:
            pool.close()


@pytest.mark.asyncio
async def test_active_socket_uses_http_silence_budget_per_read_not_per_turn(monkeypatch):
    """Four 180s thinking gaps succeed on one write; one uninterrupted 601s gap cannot hold the slot."""
    pool = ResponsesSocketPool(capacity=1)
    loop = asyncio.get_running_loop()
    real_clock, elapsed = loop.time, 0
    monkeypatch.setattr(loop, "time", lambda: real_clock() + elapsed)
    connected, reading = asyncio.Queue(), asyncio.Queue()

    async def hold(socket):
        assert json.loads(await socket.recv()) == FULL
        await connected.put(socket)
        await socket.wait_closed()

    async with serve(hold, "127.0.0.1", 0, subprotocols=["responses.native.v2"], ping_interval=None) as server:
        port = server.sockets[0].getsockname()[1]

        async def owner():
            with pool.turn(lambda: TURN) as work:
                work.attach(await connect(f"ws://127.0.0.1:{port}", subprotocols=["responses.native.v2"],
                                          ping_interval=None, proxy=None))
                work.bind_ready(READY)
                await work.send_create(FULL)
                for index in range(4):
                    reading.put_nowait(index)
                    assert await work.receive() == str(index)
                reading.put_nowait(4)
                with pytest.raises(AmbiguousWrite):
                    await work.receive()

        task = asyncio.create_task(owner())
        try:
            socket = await asyncio.wait_for(connected.get(), 2)
            for index in range(4):
                assert await asyncio.wait_for(reading.get(), 2) == index
                elapsed += 180
                await asyncio.sleep(0)
                await socket.send(str(index))
            assert await asyncio.wait_for(reading.get(), 2) == 4
            elapsed += 601
            assert (await asyncio.wait({task}, timeout=1))[0], "silent peer kept an active lease indefinitely"
            await task
            assert not pool._entries
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pool.close()


@pytest.mark.asyncio
async def test_lost_ack_after_attempt_never_replays_on_a_new_connection():
    pool = ResponsesSocketPool()
    frames = []

    async def lose_ack(socket):
        frames.append(json.loads(await socket.recv()))
        await socket.close()

    try:
        async with serve(lose_ack, "127.0.0.1", 0, subprotocols=["responses.native.v2"]) as server:
            port = server.sockets[0].getsockname()[1]
            with pytest.raises(AmbiguousWrite), pool.turn(lambda: TURN) as work:
                work.attach(await connect(f"ws://127.0.0.1:{port}", subprotocols=["responses.native.v2"], proxy=None))
                work.bind_ready(READY)
                await work.send_create(FULL)
                await work.receive()
            assert frames == [FULL]
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_retire_before_write_and_cancel_do_not_leave_an_owner_or_usable_parent():
    pool = ResponsesSocketPool(capacity=1)
    async with peer() as (dial, _, frames):
        try:
            parent = await seed(pool, dial)
            pool.invalidate(SCOPE.session)
            with pytest.raises(NotSent), pool.turn(lambda: TURN, parent):
                pytest.fail("failover left a usable parent")
            with pytest.raises(NotSent), pool.turn(lambda: TURN) as work:
                work.attach(await dial())
                work.bind_ready(READY)
                pool.invalidate(SCOPE.session)
                await work.send_create(FULL)

            opened = asyncio.Event()

            async def hung_open():
                with pool.turn(lambda: TURN):
                    opened.set()
                    await asyncio.Future()

            active = asyncio.create_task(hung_open())
            await opened.wait()
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
            with pytest.raises(NotSent), pool.turn(lambda: replace(TURN, binding=replace(SCOPE, session=""))):
                pytest.fail("unowned Session admitted")
            with pool.turn(lambda: TURN) as work:
                work.attach(await dial())
                work.bind_ready(READY)
                await work.send_create(FULL)
                assert await work.receive() == "ack"
                # A provider terminal with no separate engine commit seeds nothing.
            assert frames == [FULL, FULL]
            pool.close()
            with pytest.raises(NotSent), pool.turn(lambda: TURN):
                pytest.fail("shutdown gateway reopened a pool")
        finally:
            pool.close()
