"""Negotiated idle playback quiet-hours, timezone, and badge-policy tests over the real managed TLS child and kernel UDS."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os

import aiohttp
import pytest

from storage import message_deliveries as deliveries
from tests.device_idle_link_helpers import (
    LONG, MULTI, NOTICE, SHORT, await_commit, begin_work, clocked, expect_badge, expect_notification,
    idle_hello, no_wire, playback, ready, use_result, wake,
)
from tests.test_device_host_compatibility import _capture, _pair, _pending_window
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]


@pytest.mark.parametrize("recent", [False, True])
async def test_notify_ready_rechecks_quiet_boundary(device_runtime, monkeypatch, recent):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T21:59:00", seconds=15 if recent else 1800)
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
            assert runtime.speech_texts[-1] == (SHORT if recent else NOTICE)
            clock[0] = datetime(2026, 12, 29, 22, tzinfo=timezone.utc)
            await ready(ws, offer)
            cancel = await ws.receive_json(timeout=8)
            assert cancel == {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
            await ws.send_json({**cancel, "state": "cancelled"})
            await no_wire(ws)
            assert not _pending_window(runtime)["requests"][rid]["settled"]


@pytest.mark.parametrize("change", ["expiry", "off", "unpair", "aba"])
async def test_live_badge_expires_or_is_invalidated_without_replaying_work(device_runtime, monkeypatch, change):
    from avibe_device import v2_service
    from avibe_device.v2 import Store
    from core.bots import BotService
    from storage import voice_hardware_setting

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=1800)
    use_result(runtime, LONG)  # Web-only news also obeys the 24-hour lifetime.
    root = voicebox_settings.state_dir()
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            await no_wire(ws)
            owner = runtime.controller.device_sessions
            [conversation] = owner.conversations.values()
            if change == "expiry":
                clock[0] = completed + timedelta(hours=24) - timedelta(microseconds=1)
                conversation.signal.set()
                await no_wire(ws, .3)
                clock[0] = completed + timedelta(hours=24)
                await expect_badge(ws, sid, 0)  # Expiry itself schedules the scan.
                assert not _pending_window(runtime)["requests"][rid]["settled"]
            elif change == "off":
                with runtime.engine.begin() as conn:
                    voice_hardware_setting.set_enabled(conn, False)
                conversation.signal.set()
                assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                assert not _pending_window(runtime)
                with runtime.engine.begin() as conn:
                    voice_hardware_setting.set_enabled(conn, True)
            elif change == "unpair":
                await asyncio.to_thread(Store(root).unpair, conversation.binding.binding_id)
                assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
                with pytest.raises(aiohttp.WSServerHandshakeError) as refusal:
                    await client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin)
                assert refusal.value.status == 401
                board, base, pin = await _pair(client, root)
            else:
                # Exercise the real public target operation with the isolated
                # listener stopped, including both target commits in the ABA.
                listeners = runtime.controller.device_listeners
                child = listeners._launches[voicebox_settings.DEFAULT_MODEL][1]
                await asyncio.to_thread(v2_service.stop, root)
                await asyncio.to_thread(child.wait, timeout=5)
                with BotService() as bots:
                    other = bots.create_bot(display_name="Other", handle="other")
                    bots.store.update(other.agent.name, model="test-model")
                await asyncio.to_thread(v2_service.target, root, bot="other")
                await asyncio.to_thread(v2_service.target, root, bot="main")
                await listeners.ensure_async(voicebox_settings.DEFAULT_MODEL)
                address = v2_service.status(root)["listener"]
                base = f'https://127.0.0.1:{address["port"]}/device/v2'
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
            newer = await idle_hello(new, 0)
            await no_wire(new)
            await wake(new, newer)
            await _capture(new, silent=True)
            end = await new.receive_json(timeout=8)
            assert end == {"type": "conversation", "state": "end", "session_id": newer}
            await new.send_json(end)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
        assert len(runtime.tool.calls) == 1


async def test_localized_notice_stage_timing_and_nonsettling_drain(device_runtime, monkeypatch):
    """The simulated chime ready is measured separately from actual host TTS and first frame."""
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, MULTI)
    root = voicebox_settings.state_dir()
    log_path = root / "plugin.log"

    def notification_log():
        return next((row for line in log_path.read_text().splitlines() if (row := json.loads(line)).get("action") == "notify"), None)

    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, root)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            runtime.controller.config.language = "zh"
            await ws.send_json(end)
            await await_commit(runtime, clock, completed)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await asyncio.sleep(.2)  # Simulated board chime and drain, not acoustic evidence.
            await ready(ws, offer)
            await playback(ws, notify_id=offer["notify_id"])
            await _until(lambda: notification_log() is not None, "actual child notification diagnostics")
            row = notification_log()
            stages = ["selection_ms", "first_audio_validated_ms", "notify_start_ms", "notify_ready_ms", "playback_started_ms", "first_frame_ms"]
            assert row["kind"] == "notice" and row["outcome"] == "ok"
            assert [row[key] for key in stages] == sorted(row[key] for key in stages)
            print("Actual managed commit-to-notice stage milliseconds (fake TTS, simulated chime):", {key: row[key] for key in stages})
            assert runtime.speech_texts[-1] == "歪比办好了。"
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            await no_wire(ws, .3)


@pytest.mark.parametrize("reconnect_before_commit", [True, False])
async def test_quiet_recent_same_device_uses_epoch_that_spans_commit(device_runtime, monkeypatch, reconnect_before_commit):
    """A new live epoch can hear future work; reconnect never replays a completed offer."""
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T23:00:00", seconds=15)
    use_result(runtime, SHORT)
    owner = runtime.controller.device_sessions
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as old:
            earlier = await idle_hello(old)
            rid, _ = await begin_work(old, earlier, runtime)
        await _until(lambda: not owner.conversations, "old epoch retired before reconnect")
        if not reconnect_before_commit:
            await await_commit(runtime, clock, completed)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as new:
            later = await idle_hello(new, 0 if reconnect_before_commit else 1)
            assert later != earlier
            if reconnect_before_commit:
                original, turn = await await_commit(runtime, clock, completed)
                original_at = datetime.fromisoformat(deliveries.initial_delivery_event(original)["at"])
                assert (datetime.fromisoformat(turn["terminal_at"]) - original_at).total_seconds() == 15
                await expect_badge(new, later, 1)
                offer = await expect_notification(new, later)
                await ready(new, offer)
                receipt = await playback(new, notify_id=offer["notify_id"], drain=False)
                assert not _pending_window(runtime)["requests"][rid]["settled"]
                await new.send_json(receipt)
            else:
                await no_wire(new, .5)
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                await wake(new, later)
                await _capture(new, silent=True)
                await playback(new)
            await expect_badge(new, later, 0)
            assert len(_pending_window(runtime)["requests"][rid]["settled"]) == 1
            assert runtime.speech_texts[-1] == SHORT
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("point,recent", [("prepared", False), ("ready", False), ("ready", True)])
async def test_host_zone_change_is_checked_before_notify_and_after_ready(device_runtime, monkeypatch, point, recent):
    import tzlocal.unix
    from core.handlers import device_voice

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=None, completed_at="2026-12-29T14:00:00", seconds=15 if recent else 600)
    # Exercise the real tzlocal public reload, without altering the host zone or
    # leaving its process-local test cache behind for other tests.
    monkeypatch.setattr(tzlocal.unix, "_cache_tz", tzlocal.unix._cache_tz)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz_name", tzlocal.unix._cache_tz_name)
    monkeypatch.setenv("TZ", "UTC")
    use_result(runtime, SHORT)
    preparing, release = asyncio.Event(), asyncio.Event()
    actual = device_voice.cloud_audio
    expected = SHORT if recent else NOTICE

    async def held(config, action, value, **_):
        if action == "speech" and value == expected and point == "prepared":
            preparing.set()
            await release.wait()
        return await actual(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", held)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if point == "prepared":
                try:
                    await asyncio.wait_for(preparing.wait(), 3)
                    monkeypatch.setenv("TZ", "Asia/Tokyo")  # 14 UTC is 23 local.
                finally:
                    release.set()
            else:
                offer = await expect_notification(ws, sid)
                assert runtime.speech_texts[-1] == expected
                monkeypatch.setenv("TZ", "Asia/Tokyo")
                await ready(ws, offer)
                cancel = await ws.receive_json(timeout=4)
                assert cancel == {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
                await ws.send_json({**cancel, "state": "cancelled"})
            [owner] = runtime.controller.device_sessions.conversations.values()
            await _until(lambda: owner.envelope is None, "old zone's offer retired without playback")
            await no_wire(ws, .4)
            assert runtime.speech_texts[-1] == expected
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            clock[0] = datetime(2026, 12, 29, 23, tzinfo=timezone.utc)  # 08:00 in Tokyo.
            owner.signal.set()
            await no_wire(ws, .5)


async def test_valid_quiet_settings_recover_on_same_connection(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="invalid/zone", completed_at="2026-12-29T12:00:00", seconds=600)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            [owner] = runtime.controller.device_sessions.conversations.values()
            assert owner.quiet_policy is None
            runtime.controller.config.runtime.voice_hardware_timezone = "UTC"
            await _until(lambda: owner.quiet_policy is not None, "idle worker reloads the changed quiet settings", timeout=7)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            await ready(ws, offer)
            await playback(ws, notify_id=offer["notify_id"])
            await no_wire(ws, .4)
            assert runtime.speech_texts[-1] == NOTICE
            assert not _pending_window(runtime)["requests"][rid]["settled"]


async def test_quiet_policy_worker_cannot_send_after_voice_off_commits(device_runtime, monkeypatch):
    import threading
    import tzlocal.unix
    from core.handlers import device_session
    from storage import voice_hardware_setting

    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone=None, completed_at="2026-12-29T14:00:00", seconds=15)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz", tzlocal.unix._cache_tz)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz_name", tzlocal.unix._cache_tz_name)
    monkeypatch.setenv("TZ", "UTC")
    use_result(runtime, SHORT)
    loop = asyncio.get_running_loop()
    resolving, release = asyncio.Event(), threading.Event()
    armed = False
    resolve = device_session.resolve_quiet_hours

    def blocked(settings):
        if armed:
            loop.call_soon_threadsafe(resolving.set)
            assert release.wait(4)
        return resolve(settings)

    monkeypatch.setattr(device_session, "resolve_quiet_hours", blocked)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            _, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            armed = True
            await ready(ws, offer)
            try:
                await asyncio.wait_for(resolving.wait(), 3)
                with runtime.engine.begin() as conn:
                    voice_hardware_setting.set_enabled(conn, False)
            finally:
                release.set()
            reply = await ws.receive(timeout=5)
            if reply.type == aiohttp.WSMsgType.TEXT:
                cancel = {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
                assert json.loads(reply.data) == cancel
                await ws.send_json({**cancel, "state": "cancelled"})
                reply = await ws.receive(timeout=5)
            assert reply.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            assert not _pending_window(runtime)
