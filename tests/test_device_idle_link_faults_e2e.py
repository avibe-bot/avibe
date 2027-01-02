"""Negotiated idle playback epochs, handover faults, retries, and soak over the real managed TLS child and kernel UDS."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os

import aiohttp
import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock
from storage import message_deliveries as deliveries
from storage.models import message_deliveries
from tests.agent_core.fakes import assistant
from tests.device_idle_link_helpers import (
    NOTICE, SHORT, await_commit, begin_work, clocked, expect_badge, expect_notification,
    idle_hello, no_wire, playback, ready, use_result, wake,
)
from tests.test_device_host_compatibility import _capture, _drain, _pair, _pending_window
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


async def test_new_signed_epoch_revokes_old_playback_and_only_recovers_badge(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            old_sid = await idle_hello(old)
            rid, end = await begin_work(old, old_sid, runtime)
            await await_commit(runtime, clock, completed)
            await old.send_json(end)
            await expect_badge(old, old_sid, 1)
            offer = await expect_notification(old, old_sid)
            await ready(old, offer)
            receipt = await playback(old, notify_id=offer["notify_id"], drain=False)
            [old_owner] = runtime.controller.device_sessions.conversations.values()
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
                sid = await idle_hello(new, 1)
                assert sid != old_sid and old_owner.closed
                # A real old wire receipt after takeover cannot settle the new
                # epoch's result, even if the close frame is racing it.
                if not old.closed:
                    try:
                        await old.send_json(receipt)
                    except (ConnectionError, RuntimeError):
                        pass
                closed = await old.receive(timeout=8)
                assert closed.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING}
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await no_wire(new)
                assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]
                await wake(new, sid)
                await _capture(new, silent=True)
                await playback(new)
                await expect_badge(new, sid, 0)
                following = await new.receive_json(timeout=8)
                assert runtime.speech_texts[-1] == SHORT
                assert _pending_window(runtime)["requests"][rid]["settled"]
                await _capture(new, silent=True, start=following)
                finish = await new.receive_json(timeout=8)
                assert finish == {"type": "conversation", "state": "end", "session_id": sid}
                await new.send_json(finish)
                assert len(runtime.tool.calls) == 1


async def test_out_of_order_and_failed_handshake_preserve_current_link(device_runtime):
    from avibe_device.server import AUDIO

    runtime = device_runtime
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        # Older admission completes first but its valid hello is delayed.
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as older:
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as current:
                sid = await idle_hello(current)
                [owner] = runtime.controller.device_sessions.conversations.values()
                await older.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1, "avibe_voice_idle": 1}, "audio_params": AUDIO})
                assert (await older.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as bad:
                    await bad.send_json({"type": "hello", "version": 1, "features": {}})
                    assert (await bad.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert runtime.controller.device_sessions.conversations == {owner.id: owner}
                assert not owner.closed and owner.online
                await wake(current, sid)
                await _capture(current, silent=True)
                end = await current.receive_json(timeout=8)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                await current.send_json(end)
                await no_wire(current)
                assert not runtime.tool.calls and not runtime.speech_texts


@pytest.mark.parametrize("loss", ["offline", "tick", "restart"])
async def test_unproven_completion_signal_is_badge_only_after_reconnect(device_runtime, monkeypatch, loss):
    from avibe_device import v2_service

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            sid = await idle_hello(old)
            rid, end = await begin_work(old, sid, runtime)
            owner = runtime.controller.device_sessions
            if loss == "tick":
                monkeypatch.setattr(owner, "after_terminal", lambda *args: None)
                await await_commit(runtime, clock, completed)
                await old.send_json(end)
                await expect_badge(old, sid, 1)
                await no_wire(old)
            else:
                await old.close()
                await _until(lambda: not owner.conversations, "old owner closed")
                await await_commit(runtime, clock, completed)
        if loss == "restart":
            manager = runtime.controller.device_listeners
            child = manager._launches[voicebox_settings.DEFAULT_MODEL][1]
            await asyncio.to_thread(v2_service.stop, root)
            await asyncio.to_thread(child.wait, timeout=5)
            from core.handlers.device_session import DeviceSessions
            runtime.controller.device_sessions = DeviceSessions(runtime.controller, manager, owner.wakes)
            await manager.ensure_async(voicebox_settings.DEFAULT_MODEL)
            address = v2_service.status(root)["listener"]
            base = f'https://127.0.0.1:{address["port"]}/device/v2'
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
            sid = await idle_hello(new, 1)
            await no_wire(new)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await wake(new, sid)
            await _capture(new, silent=True)
            await playback(new)
            await expect_badge(new, sid, 0)
            assert runtime.speech_texts[-1] == SHORT
            assert _pending_window(runtime)["requests"][rid]["settled"]
        assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("fault", ["busy", "premature_drain", "missing_ready", "missing_cancel", "abandoned"])
async def test_notification_phase_failures_preserve_result_or_require_matching_drain(device_runtime, monkeypatch, fault):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T21:59:00",
                              seconds=1800 if fault == "missing_cancel" else 15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            assert runtime.speech_texts[-1] == (NOTICE if fault == "missing_cancel" else SHORT)
            if fault == "busy":
                await wake(ws, sid)
                await ws.send_json({"type": "notify", "state": "busy", "session_id": sid, "notify_id": offer["notify_id"]})
                await _capture(ws, silent=True)
                await playback(ws)  # Device wake, never the refused notify.
                await expect_badge(ws, sid, 0)
                assert _pending_window(runtime)["requests"][rid]["settled"]
                log = (voicebox_settings.state_dir() / "plugin.log").read_text().splitlines()
                assert sum(row.get("action") == "conversation" and row.get("trigger") == "wake"
                           for row in map(json.loads, log)) == 2  # Original capture, then the crossing wake.
                return
            if fault == "missing_cancel":
                clock[0] = datetime(2026, 12, 29, 22, tzinfo=timezone.utc)
                await ready(ws, offer)
                assert (await ws.receive_json(timeout=8))["state"] == "cancel"
            elif fault == "premature_drain":
                await ready(ws, offer)
                tts = await ws.receive_json(timeout=8)
                assert tts["type"] == "tts" and tts["state"] == "start"
                # Claimed queue drain before even acknowledging tts/start.
                await ws.send_json({**tts, "type": "playback", "state": "drained",
                                    "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})
            elif fault == "abandoned":
                owner = runtime.controller.device_sessions
                actual = owner.idle_validate
                marker = asyncio.Event()
                release = asyncio.Event()

                async def slow(*args):
                    marker.set()
                    await release.wait()
                    return await actual(*args)

                monkeypatch.setattr(owner, "idle_validate", slow)
                try:
                    await ready(ws, offer)
                    await asyncio.wait_for(marker.wait(), 2)
                    # The device abandons when the host misses its real ready
                    # deadline, using the same notify id. No tts/start was sent.
                    await asyncio.sleep(5)
                    await ws.send_json({"type": "notify", "state": "abandoned", "session_id": sid, "notify_id": offer["notify_id"]})
                    await no_wire(ws, .25)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                finally:
                    release.set()
                return
            packet = await ws.receive(timeout=8)
            assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            assert not _pending_window(runtime)["requests"][rid]["settled"]


async def test_wake_during_notification_tts_preparation_is_not_delayed_by_provider(device_runtime, monkeypatch):
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    actual = device_voice.cloud_audio
    entered, cancelled = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def slow(config, action, value, **_):
        nonlocal attempts
        if action == "speech" and value == SHORT:
            attempts += 1
            if attempts == 1:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
        return await actual(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", slow)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            await asyncio.wait_for(entered.wait(), 4)
            await wake(ws, sid)
            start = await ws.receive_json(timeout=2)
            assert start["type"] == "listen" and start["state"] == "start"
            await asyncio.wait_for(cancelled.wait(), 2)
            await _capture(ws, silent=True, start=start)
            await playback(ws)
            await expect_badge(ws, sid, 0)
            assert _pending_window(runtime)["requests"][rid]["settled"]


async def test_real_lost_open_and_close_responses_fence_only_failed_candidate(device_runtime, monkeypatch):
    """The real managed peer closes its unfinished candidate, even if replies are lost."""
    import threading
    from contextlib import suppress
    from avibe_device.server import AUDIO
    from avibe_device.v2 import Store
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            sid = await idle_hello(old)
            rid, end = await begin_work(old, sid, runtime)
            await await_commit(runtime, clock, completed)
            await old.send_json(end)
            await expect_badge(old, sid, 1)
            offer = await expect_notification(old, sid)
            await ready(old, offer)
            stale_receipt = await playback(old, notify_id=offer["notify_id"], drain=False)
            owner = runtime.controller.device_sessions
            [current] = owner.conversations.values()
            entered, closed, answered = (asyncio.Event() for _ in range(3))
            unblock_read = threading.Event()
            unblock_close_response = asyncio.Event()
            loop = asyncio.get_running_loop()
            display_name = owner._display_name
            handle = device_voice.handle_device_voice
            pending = []
            held = True

            def blocked(*args):
                nonlocal held
                if held:
                    held = False
                    loop.call_soon_threadsafe(entered.set)
                    assert unblock_read.wait(5)
                return display_name(*args)

            async def route(controller, request, **kwargs):
                action = request.arguments.get("action")
                if action == "open" and not pending:
                    # A disconnected IPC waiter cannot be relied upon to cancel
                    # the owner worker before the separate close is admitted.
                    task = asyncio.create_task(handle(controller, request, **kwargs))
                    pending.append(task)
                    task.add_done_callback(lambda _: answered.set())
                    return await asyncio.shield(task)
                result = await handle(controller, request, **kwargs)
                if action == "close_epoch":
                    assert result["payload"]["ok"]
                    closed.set()
                    # The actual close mutation has happened; discard its reply
                    # until the real listener's bounded cleanup has timed out.
                    await unblock_close_response.wait()
                return result

            monkeypatch.setattr(owner, "_display_name", blocked)
            monkeypatch.setattr(device_voice, "handle_device_voice", route)
            failed = await client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin)
            try:
                await failed.send_json({"type": "hello", "version": 2,
                                        "features": {"avibe_voice": 1, "avibe_voice_idle": 1}, "audio_params": AUDIO})
                await asyncio.wait_for(entered.wait(), 3)
                # Close while the authenticated worker still holds Store flock.
                closing = asyncio.create_task(failed.close())
                await asyncio.wait_for(closed.wait(), 3)
                assert owner.conversations == {current.id: current} and not current.closed
                unblock_read.set()
                await asyncio.wait_for(answered.wait(), 3)
                assert not (await pending[0])["payload"]["ok"]
                await asyncio.wait_for(closing, 5)
                assert Store(root).active(current.binding.binding_id, current.binding.generation, current.epoch)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                # A subsequent successful acquisition, unlike the failed one,
                # revokes the old playback epoch at the actual Store commit.
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
                    newer = await idle_hello(new, 1)
                    with suppress(ConnectionError, RuntimeError):
                        await old.send_json(stale_receipt)
                    await no_wire(new)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                    await wake(new, newer)
                    await _capture(new, silent=True)
                    await playback(new)
                    await expect_badge(new, newer, 0)
                    assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            finally:
                unblock_read.set()
                unblock_close_response.set()
                await failed.close()
                await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize("address_device", [False, True])
async def test_real_partner_admission_order_and_shared_turn_attribution(device_runtime, monkeypatch, address_device):
    """The later hardware wake joins the older Web input without borrowing its speech."""
    from types import SimpleNamespace
    from core.handlers import device_idle
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from storage import room_numbers
    from storage.models import messages

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=15)
    # Age the reservation on the same fixture clock that stamped its admission.
    monkeypatch.setattr(deliveries, "datetime", device_idle.datetime)
    manager = runtime.controller.session_turns
    service = runtime.controller.agent_service
    # This fixture substitutes the AgentService shell. Expose its actual Vibey
    # run to the production steering adapter, as a normal runtime gate does.
    native_start = service.mark_runtime_turn_started
    service._turn_gates = {}

    def started(context, **kwargs):
        token = context.platform_specific.setdefault("agent_runtime_turn_token", context.platform_specific["turn_token"])
        service._turn_gates[runtime.session_id] = SimpleNamespace(
            backend="vibey", token=token, runtime_started=True, context=context, agent=runtime.harness.agent)
        return native_start(context, **kwargs)

    service.mark_runtime_turn_started = started
    with runtime.engine.begin() as conn:
        older = admit_input(conn, InputEnvelope(session_id=runtime.session_id, scope_id=None,
            sender=InputSender("user"), kind="user", provenance=InputProvenance(source="web_composer"),
            dispatch_text="Earlier Web question", text="Earlier Web question", to_bot=True),
            delivery_id=deliveries.new_delivery_id()).delivery

    def device_delivery():
        with runtime.engine.connect() as conn:
            return conn.execute(select(message_deliveries).where(
                message_deliveries.c.session_id == runtime.session_id,
                message_deliveries.c.id != older["id"])).mappings().first()

    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            await wake(ws, sid)
            rid = await _capture(ws)
            # The later hardware handoff is awakened first. The actual P1
            # admission must wait for the previous durable partner reservation.
            await _until(lambda: older["id"] in manager._input_waiters, "hardware waits for older Web admission")
            assert not runtime.entered.is_set()
            newer = device_delivery()
            assert newer["state"] == "reserved"
            assert runtime.controller.device_sessions.wakes.submit(runtime.session_id, older["id"])
            await asyncio.wait_for(runtime.entered.wait(), 5)
            await _until(lambda: device_delivery()["state"] == "accepted", "actual Vibey steer accepted")
            with runtime.engine.connect() as conn:
                first = deliveries.get_delivery(conn, older["id"])
                second = deliveries.get_delivery(conn, newer["id"])
                turn = deliveries.get_turn(conn, first["turn_id"])
                assert first["state"] == second["state"] == "accepted"
                assert turn["initial_delivery_id"] == first["id"] and first["turn_id"] == second["turn_id"]
                first_number = room_numbers.number_for(conn, runtime.session_id, first["message_id"])
                second_number = room_numbers.number_for(conn, runtime.session_id, second["message_id"])
                assert first_number < second_number
                original_at = deliveries.initial_delivery_event(second)["at"]
            # The real foreground reply command writes the attribution. Shared
            # speech (and speech explicitly addressed to the earlier input)
            # cannot be counted or consumed by the CoreS3 steer.
            replies = [ToolCallBlock(id="send_web", name="bash", arguments={"message": "Web answer.", "address": f"main/{first_number}"}),
                       ToolCallBlock(id="send_shared", name="bash", arguments={"message": "Shared answer."})]
            if address_device:
                replies.append(ToolCallBlock(id="send_device", name="bash", arguments={"message": SHORT, "address": f"main/{second_number}"}))
            assert len(runtime.harness.provider.scripts) == 2  # Held tool consumed the first script.
            runtime.harness.provider.scripts[0] = [Done(assistant("", calls=tuple(replies)))]
            following = await _drain(ws)
            await _capture(ws, silent=True, start=following)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            # submitted_at is not the original admission clock. Introduce a
            # later changed presentation time; it may not alter the exception.
            with runtime.engine.begin() as conn:
                conn.execute(message_deliveries.update().where(message_deliveries.c.id == second["id"]).values(
                    submitted_at=(completed + timedelta(hours=1)).isoformat()))
            clock[0] = completed
            runtime.release.set()
            await asyncio.wait_for(runtime.finished.wait(), 3)
            await _until(lambda: runtime.session_id not in manager.in_flight, "shared terminal committed", timeout=5)
            from core.agent_core.messages import UserMessage

            seen_hardware = False
            for request in runtime.harness.provider.requests:
                inputs = [m for m in request.messages if isinstance(m, UserMessage)]
                assert request.reasoning_effort is None
                assert "Earlier Web question" in str(inputs[0]) and "one short spoken sentence" not in str(inputs[0])
                if len(inputs) > 1:
                    assert len(inputs) == 2 and str(inputs[1]).count("one short spoken sentence") == 1
                    seen_hardware = True
            assert seen_hardware
            with runtime.engine.connect() as conn:
                terminal = deliveries.get_turn(conn, turn["id"])
                assert terminal["terminal_outcome"] == "completed"
                assert deliveries.initial_delivery_event(deliveries.get_delivery(conn, second["id"]))["at"] == original_at
                rows = conn.execute(select(messages).where(messages.c.session_id == runtime.session_id,
                    messages.c.type == "result")).mappings().all()
                assert {row["content_text"] for row in rows} >= {"Web answer.", "Shared answer."}
                addressed_ids = {row["id"] for row in rows if json.loads(row["metadata_json"]).get("answer_to") == second["message_id"]}
            await ws.send_json(end)
            if address_device:
                await expect_badge(ws, sid, 1)
                offer = await expect_notification(ws, sid)
                await ready(ws, offer)
                await playback(ws, notify_id=offer["notify_id"])
                await expect_badge(ws, sid, 0)
                assert runtime.speech_texts[-1] == SHORT
                assert set(_pending_window(runtime)["requests"][rid]["settled"]) == addressed_ids and len(addressed_ids) == 1
            else:
                await no_wire(ws, .5)
                assert not addressed_ids and not _pending_window(runtime)["requests"][rid]["settled"]
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]


@pytest.mark.skipif(not os.getenv("CORES3_IDLE_SOAK_SECONDS"), reason="Opt-in real-duration managed link soak")
async def test_real_managed_idle_link_soak(device_runtime):
    """Wall-clock acceptance; no shortened heartbeat, timer or mock connection."""
    import time

    runtime = device_runtime
    seconds = int(os.environ["CORES3_IDLE_SOAK_SECONDS"])
    assert seconds >= 60
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            started = last = time.monotonic()
            arrivals = []
            while time.monotonic() - started < seconds:
                event = await ws.receive_json(timeout=30)
                now = time.monotonic()
                assert event == {"type": "link", "state": "alive", "session_id": sid}
                arrivals.append(now - last)
                last = now
            assert max(arrivals) <= 30 and len(arrivals) >= seconds // 30
            print(f"Managed idle soak: {last - started:.1f}s, {len(arrivals)} alive frames, max interval {max(arrivals):.3f}s")
            await wake(ws, sid)
            await _capture(ws, silent=True)
            end = await ws.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            await ws.send_json(end)
            [current] = runtime.controller.device_sessions.conversations.values()
            await _until(lambda: current.idle, "same negotiated connection returns to idle")
            assert current.epoch == sid and not current.closed and not runtime.tool.calls


async def test_real_commit_callback_cannot_transfer_opportunity_to_new_epoch(device_runtime, monkeypatch):
    import threading

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    owner = runtime.controller.device_sessions
    observed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    after = owner.after_terminal

    def delayed(token, turn_id):
        # The real writer has already committed. Pause just the optional
        # callback, not the authoritative write or a notification worker.
        with runtime.engine.connect() as conn:
            assert deliveries.get_turn(conn, turn_id)["terminal_outcome"] == "completed"
        loop.call_soon_threadsafe(observed.set)
        assert release.wait(6)
        after(token, turn_id)

    monkeypatch.setattr(owner, "after_terminal", delayed)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            sid = await idle_hello(old)
            rid, _ = await begin_work(old, sid, runtime)
            clock[0] = completed
            runtime.release.set()
            try:
                await asyncio.wait_for(observed.wait(), 3)
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
                    newer = await idle_hello(new, 1)
                    release.set()
                    await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight, "late commit callback finished")
                    assert newer != sid
                    await no_wire(new, .5)
                    assert not _pending_window(runtime)["requests"][rid]["settled"]
                    await wake(new, newer)
                    await _capture(new, silent=True)
                    await playback(new)
                    await expect_badge(new, newer, 0)
                    assert _pending_window(runtime)["requests"][rid]["settled"]
            finally:
                release.set()


@pytest.mark.parametrize("response", ["ready", "busy", "stale_ready"])
async def test_busy_without_wake_retries_once_with_its_own_ack(device_runtime, monkeypatch, response):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            first = await expect_notification(ws, sid)
            await ws.send_json({k: v for k, v in {**first, "state": "busy"}.items() if k != "mode"})
            await no_wire(ws, .25)  # Neither audio nor a tight retry.
            retry = await expect_notification(ws, sid)
            assert retry["notify_id"] != first["notify_id"]
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]  # Reuse prepared audio.
            if response == "ready":
                await ready(ws, retry)
                await playback(ws, notify_id=retry["notify_id"])
                await expect_badge(ws, sid, 0)
            elif response == "busy":
                await ws.send_json({k: v for k, v in {**retry, "state": "busy"}.items() if k != "mode"})
                await no_wire(ws, 1.25)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await wake(ws, sid)
                await _capture(ws, silent=True)
                await playback(ws)
                await expect_badge(ws, sid, 0)
            else:
                await ready(ws, first)
                frame = await ws.receive(timeout=4)
                assert frame.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                return
            assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            assert len(runtime.tool.calls) == 1
