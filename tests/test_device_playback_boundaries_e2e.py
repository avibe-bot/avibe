"""Managed WSS proof of prepared offers, legacy recovery and full receipts."""
from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import hashlib
import json
import os

import aiohttp
import pytest
from sqlalchemy import select

from core.handlers import device_voice
from storage.models import mail_friends, messages
from tests.test_device_host_compatibility import _capture, _drain, _host_observer, _pair, _pending_window, _wake
from tests.test_device_idle_link_e2e import (
    LONG, NOTICE, SHORT, await_commit, begin_work, clocked, expect_badge, expect_notification, idle_hello, no_wire, playback,
    ready, use_result, wake,
)
from tests.test_device_idle_scan_concurrency import seed_window
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_voice import audio
from tests.test_mail_mentions import _patch_mail_env, _seed_contacts
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]
CLOSED = (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)


@pytest.mark.parametrize("response", ["wake", "no_detect", "wrong_id", "duplicate"])
async def test_chime_abandonment_before_ready_returns_to_normal_idle(device_runtime, monkeypatch, response):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=600)
    use_result(runtime, LONG)  # The badge stays; the over-budget result will not speak on a silent wake.
    observed = _host_observer(monkeypatch)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            terminal = {"type": "notify", "state": "abandoned", "session_id": sid,
                        "notify_id": "other" if response == "wrong_id" else offer["notify_id"]}
            assert runtime.speech_texts[-1] == NOTICE
            await ws.send_json(terminal)
            if response == "duplicate":
                await ws.send_json(terminal)
            if response in {"wrong_id", "duplicate"}:
                assert (await ws.receive(timeout=5)).type in CLOSED
            else:
                if response == "wake":
                    await wake(ws, sid)
                    await _capture(ws, silent=True)
                    end = await ws.receive_json(timeout=5)
                    assert end == {"type": "conversation", "state": "end", "session_id": sid}
                    await ws.send_json(end)
                await no_wire(ws, 1.25)
                await ws.ping(b"idle")
                pong = await ws.receive(timeout=2)
                assert pong.type == aiohttp.WSMsgType.PONG and pong.data == b"idle"
                releases = [args for _, args, _, reply in observed["calls"]
                            if args["action"] == "idle_release" and reply["ok"]]
                assert [(args["request_id"], args["retire"]) for args in releases] == [(offer["notify_id"], True)]
                actions = [args for _, args, _, _ in observed["calls"]]
                assert sum(args["action"] == "idle_begin" for args in actions) == (2 if response == "wake" else 1)
                assert not any(args["action"] == "idle_retry" or
                               args["action"] == "playback" and args["request_id"] == offer["notify_id"]
                               for args in actions)
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize("order", [
    "detect_then_abandoned", "abandoned_then_detect", "cross_cancel", "cancelled_after_detect", "wrong_id", "duplicate",
])
async def test_ready_wake_waits_for_exact_terminal_then_captures_once(device_runtime, monkeypatch, order):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T21:59:00", seconds=600)
    use_result(runtime, LONG)  # The selected notice and the Web-only wake cannot settle a result.
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            terminal = {"type": "notify", "state": "abandoned", "session_id": sid, "notify_id": offer["notify_id"]}
            assert runtime.speech_texts[-1] == NOTICE
            if order in {"detect_then_abandoned", "abandoned_then_detect"}:
                owner = runtime.controller.device_sessions
                validate = owner.idle_validate
                entered, resume = asyncio.Event(), asyncio.Event()

                async def delayed(*args):
                    entered.set()
                    await resume.wait()
                    return await validate(*args)

                monkeypatch.setattr(owner, "idle_validate", delayed)
                await ready(ws, offer)
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    if order == "abandoned_then_detect":
                        await ws.send_json(terminal)
                    await wake(ws, sid)
                    if order == "detect_then_abandoned":
                        await ws.send_json(terminal)
                    # PONG follows receipt of the crossing controls; the Controller is still gated.
                    await ws.ping(b"queued")
                    pong = await ws.receive(timeout=2)
                    assert pong.type == aiohttp.WSMsgType.PONG and pong.data == b"queued"
                finally:
                    resume.set()
            else:
                clock[0] = completed + timedelta(minutes=1)
                await ready(ws, offer)
                assert await ws.receive_json(timeout=5) == {**terminal, "state": "cancel"}
                await wake(ws, sid)
                if order == "duplicate":
                    await wake(ws, sid)
                await ws.send_json({**terminal,
                                    "state": "cancelled" if order == "cancelled_after_detect" else "abandoned",
                                    "notify_id": "other" if order == "wrong_id" else terminal["notify_id"]})
            if order in {"wrong_id", "duplicate"}:
                assert (await ws.receive(timeout=5)).type in CLOSED
            else:
                await _capture(ws, silent=True)
                end = await ws.receive_json(timeout=5)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                await ws.send_json(end)
                log = (voicebox_settings.state_dir() / "plugin.log").read_text().splitlines()
                assert sum(row.get("action") == "conversation" and row.get("trigger") == "wake"
                           for row in map(json.loads, log)) == 2
            assert not _pending_window(runtime)["requests"][rid]["settled"]


async def test_legacy_reconnect_skips_only_the_proven_oversize_rendering(device_runtime, monkeypatch):
    runtime = device_runtime
    oversized, small, edited = "The first result is ready.", "The second result is ready.", "The edited result is ready."
    original_audio = device_voice.cloud_audio

    async def provider(config, action, value, **_):
        if action == "speech" and value == oversized:
            runtime.speech_texts.append(value)
            return {"audio": base64.b64encode(audio(seconds=30.06)).decode()}
        return await original_audio(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", provider)
    observed = _host_observer(monkeypatch)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, (first_output, second_output) = await seed_window(client, runtime, (oversized, small))
        first, second = _pending_window(runtime)["requests"]
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, silent=True)
            assert (await ws.receive(timeout=8)).type in CLOSED
        assert runtime.speech_texts == [oversized]
        [(args, reply)] = [(args, reply) for _, args, _, reply in observed["calls"] if args["action"] == "playback_unavailable"]
        assert args["reason"] == "audio_too_long" and args["segment_ids"] == ["s1"] and reply["ok"]
        entry = _pending_window(runtime)["requests"][first]
        assert not entry["settled"] and len(entry["audio_too_long"]) == 64
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, silent=True)
            await _drain(ws)
        assert runtime.speech_texts == [oversized, small]
        window = _pending_window(runtime)["requests"]
        assert not window[first]["settled"]
        assert window[second]["settled"] == {second_output: hashlib.sha256(small.encode()).hexdigest()}
        with runtime.engine.begin() as conn:
            conn.execute(messages.update().where(messages.c.id == first_output).values(content_text=edited))
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, silent=True)
            await _drain(ws)
        assert runtime.speech_texts == [oversized, small, edited]
        assert _pending_window(runtime)["requests"][first]["settled"] == {
            first_output: hashlib.sha256(edited.encode()).hexdigest()}
        assert not runtime.tool.calls


@pytest.mark.parametrize("path", ["wake", "notify"])
async def test_oversize_audio_for_edited_result_keeps_idle_link(device_runtime, monkeypatch, path):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, SHORT)
    edited = "The revised check passed."
    original_audio = device_voice.cloud_audio
    observed = _host_observer(monkeypatch)
    if path == "wake":
        # A lost post-commit signal leaves the recent result awaiting wake.
        monkeypatch.setattr(runtime.controller.device_sessions, "after_terminal", lambda *_: None)

    def edit(output, text):
        with runtime.engine.begin() as conn:
            assert conn.execute(messages.update().where(messages.c.id == output).values(content_text=text)).rowcount == 1

    async def provider(config, action, value, **_):
        if action == "speech" and value == SHORT:
            runtime.speech_texts.append(value)
            # Commit the edit after the original projection reached the speech
            # worker but before the listener can report its real Opus overage.
            edit(output, edited if path == "wake" else "https://example.test/result")
            return {"audio": base64.b64encode(audio(seconds=30.06)).decode()}
        return await original_audio(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", provider)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            with runtime.engine.connect() as conn:
                output = conn.execute(select(messages.c.id).where(messages.c.content_text == SHORT)).scalar_one()
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if path == "wake":
                await wake(ws, sid)
                await _capture(ws, silent=True)
                end = await ws.receive_json(timeout=8)
                assert end == {"type": "conversation", "state": "end", "session_id": sid}
                await ws.send_json(end)
            else:
                # The replacement is initially web-only. No notify/start or
                # tts/start can precede this badge refresh for the updated row.
                await expect_badge(ws, sid, 0)
                edit(output, edited)
            [(feedback, reply)] = [(args, reply) for _, args, _, reply in observed["calls"]
                                   if args["action"] == "playback_unavailable"]
            assert feedback["reason"] == "audio_too_long" and feedback["segment_ids"] == ["s1"] and reply["ok"]
            assert not any(args["action"] in {"idle_retry", "playback"} and args["request_id"] == feedback["request_id"]
                           for _, args, _, _ in observed["calls"])
            entry = _pending_window(runtime)["requests"][rid]
            assert set(entry) == {"delivery", "settled"} and not entry["settled"]
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]
            await wake(ws, sid)
            await _capture(ws, silent=True)
            receipt = await playback(ws)
            assert receipt["session_id"] == sid
            await _until(lambda: _pending_window(runtime)["requests"][rid]["settled"], "edited revision drained")
            assert _pending_window(runtime)["requests"][rid]["settled"] == {
                output: hashlib.sha256(edited.encode()).hexdigest()}
            assert runtime.speech_texts[-1] == edited
            assert len(runtime.tool.calls) == 1


async def test_idempotent_settings_on_keeps_result_across_reconnect(device_runtime):
    from vibe.ui_server import _voicebox_switch

    runtime = device_runtime
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, (output,) = await seed_window(client, runtime, (SHORT,))
        [rid] = _pending_window(runtime)["requests"]
        await asyncio.to_thread(_voicebox_switch, True)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws, 1)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            await playback(ws)
            await expect_badge(ws, sid, 0)
        assert _pending_window(runtime)["requests"][rid]["settled"] == {output: hashlib.sha256(SHORT.encode()).hexdigest()}
        assert runtime.speech_texts == [SHORT] and not runtime.tool.calls


async def test_wake_result_expiring_during_tts_never_starts_wire_playback(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=600)
    clock[0] = completed
    original_audio = device_voice.cloud_audio

    async def provider(config, action, value, **_):
        if action == "speech" and value == SHORT:
            clock[0] = completed + timedelta(hours=24)
        return await original_audio(config, action, value)

    monkeypatch.setattr(device_voice, "cloud_audio", provider)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, _ = await seed_window(client, runtime, (SHORT,))
        [rid] = _pending_window(runtime)["requests"]
        clock[0] += timedelta(hours=24, seconds=-1)
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            await _wake(ws)
            await _capture(ws, silent=True)
            assert (await ws.receive(timeout=8)).type in CLOSED
        assert runtime.speech_texts == [SHORT] and not runtime.tool.calls
        assert not _pending_window(runtime)["requests"][rid]["settled"]


@pytest.mark.parametrize("who", ["bot", "contact"])
async def test_full_drain_uses_played_revision_when_new_display_name_would_exceed_budget(device_runtime, monkeypatch, who):
    from core.bots import BotService

    runtime = device_runtime
    if who == "contact":
        _patch_mail_env(monkeypatch)
        with runtime.engine.begin() as conn:
            _seed_contacts(conn, "https://avibe.bot", "inst_local")
    label = "@<bot:main>" if who == "bot" else "@<mail:pm@example>"
    body = f"{label} checked {'x' * 100}."
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin, (output,) = await seed_window(client, runtime, (body,))
        [rid] = _pending_window(runtime)["requests"]
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws, 1)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            receipt = await playback(ws, drain=False)
            expected = "Vibey" if who == "bot" else "Sam"
            assert runtime.speech_texts == [body.replace(label, expected)]
            assert not _pending_window(runtime)["requests"][rid]["settled"]
            long_name = "Long " + "name " * 8
            if who == "bot":
                with BotService() as bots:
                    bots.update_bot("main", display_name=long_name)
            else:
                with runtime.engine.begin() as conn:
                    conn.execute(mail_friends.update().where(mail_friends.c.entry_id == "fr_sam").values(nickname=long_name))
            await ws.send_json(receipt)
            await expect_badge(ws, sid, 0)
        assert _pending_window(runtime)["requests"][rid]["settled"] == {output: hashlib.sha256(body.encode()).hexdigest()}


async def test_contact_name_is_used_in_live_offer_and_rechecked_after_ready(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T14:00:00", seconds=15)
    _patch_mail_env(monkeypatch)
    with runtime.engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
    label = "@<mail:pm@example>"
    body = f"{label} checked {'x' * 40}."
    expected = body.replace(label, "Sam")
    long_name = "Long " + "name " * 18
    assert len(expected) == 53 and len(body.replace(label, long_name.strip())) > 120
    use_result(runtime, body)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            speech_before_ready = runtime.speech_texts.copy()
            assert speech_before_ready[-1] == expected
            with runtime.engine.begin() as conn:
                conn.execute(mail_friends.update().where(mail_friends.c.entry_id == "fr_sam")
                             .values(nickname=long_name))
            await ready(ws, offer)
            cancel = await ws.receive_json(timeout=6)
            assert cancel == {"type": "notify", "state": "cancel", "session_id": sid, "notify_id": offer["notify_id"]}
            await ws.send_json({**cancel, "state": "cancelled"})
            await wake(ws, sid)
            await _capture(ws, silent=True)
            end = await ws.receive_json(timeout=6)
            assert end == {"type": "conversation", "state": "end", "session_id": sid}
            await ws.send_json(end)
            assert runtime.speech_texts == speech_before_ready
            assert not _pending_window(runtime)["requests"][rid]["settled"]
