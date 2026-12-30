"""Signed managed WSS proof of time-sensitive playback and stable receipts."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import os

import aiohttp
import pytest

from core.handlers import device_voice
from tests.test_device_host_compatibility import _capture, _drain, _pair, _pending_window, _wake
from tests.test_device_idle_link_e2e import (
    MULTI, NOTICE, SHORT, await_commit, begin_work, clocked, expect_badge, expect_notification, idle_hello,
    no_wire, playback, ready, use_result, wake,
)
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == 'nt', reason='POSIX managed listener')]


def settled(runtime, rid):
    return _pending_window(runtime)['requests'][rid]['settled']


def exact_result(runtime, rid):
    return list(settled(runtime, rid).values()) == [hashlib.sha256(SHORT.encode()).hexdigest()]


@pytest.mark.parametrize('path', ['silent_then_explicit', 'explicit', 'legacy'])
async def test_six_hour_old_fast_completion(device_runtime, monkeypatch, path):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at='2026-12-29T09:00:15', seconds=15)
    use_result(runtime, SHORT)
    speaking_read = False
    base_audio = device_voice.cloud_audio

    async def audio(config, action, value, **_):
        response = await base_audio(config, action, value)
        return {'text': '读一下。'} if speaking_read and action == 'transcribe' else response

    monkeypatch.setattr(device_voice, 'cloud_audio', audio)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as old:
            earlier = await idle_hello(old)
            rid, _ = await begin_work(old, earlier, runtime)
        await _until(lambda: not runtime.controller.device_sessions.conversations, 'old epoch retired')
        await await_commit(runtime, clock, completed)
        clock[0] = completed - timedelta(seconds=15) + timedelta(hours=6)
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            if path == 'legacy':
                await _wake(ws)
                await _capture(ws, silent=True)
                await _drain(ws)
            else:
                sid = await idle_hello(ws, 1)
                assert sid != earlier
                await no_wire(ws, .25)  # Completion while offline cannot offer a chime.
                if path == 'silent_then_explicit':
                    await wake(ws, sid)
                    await _capture(ws, silent=True)
                    actual = await ws.receive_json(timeout=8)
                    assert not settled(runtime, rid)
                    assert actual == {'type': 'conversation', 'state': 'end', 'session_id': sid}
                    await ws.send_json(actual)
                    assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                speaking_read = True
                await wake(ws, sid)
                await _capture(ws)
                receipt = await playback(ws, drain=False)
                assert receipt['session_id'] == sid and not settled(runtime, rid)
                await ws.send_json(receipt)
                await expect_badge(ws, sid, 0)
            assert exact_result(runtime, rid)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT]
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize('late', ['selection', 'preparation'])
async def test_late_quiet_opportunity_stays_badge_only(device_runtime, monkeypatch, late):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at='2026-12-29T23:00:15', seconds=15)
    use_result(runtime, SHORT)
    base_audio = device_voice.cloud_audio
    if late == 'preparation':
        async def slow_audio(config, action, value, **_):
            response = await base_audio(config, action, value)
            if action == 'speech' and value == SHORT:
                clock[0] = completed + timedelta(seconds=165, microseconds=1)
            return response
        monkeypatch.setattr(device_voice, 'cloud_audio', slow_audio)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            if late == 'selection':
                # The original epoch is still in the active conversation.
                # Ending it at 23:20 does not give a fresh playback window.
                clock[0] = completed - timedelta(seconds=15) + timedelta(minutes=20)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            try:
                crossing = await ws.receive_json(timeout=.75)
            except TimeoutError:
                crossing = None
            assert not settled(runtime, rid)
            assert crossing is None, crossing
            assert len(runtime.tool.calls) == 1


@pytest.mark.parametrize('completed_at,before,after', [
    ('2026-12-29T12:00:15', 164, 165.000001),
    ('2026-12-29T21:57:15', 164, 165.000001),
    ('2026-12-29T21:59:15', 44, 46),  # Still recent; the daytime chime crosses 22:00.
])
async def test_late_ready_cannot_start_prepared_body(device_runtime, monkeypatch, completed_at, before, after):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at=completed_at, seconds=15)
    use_result(runtime, SHORT)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            clock[0] = completed + timedelta(seconds=before)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            assert runtime.speech_texts[-1] == SHORT
            clock[0] = completed + timedelta(seconds=after)
            await ready(ws, offer)
            first = await ws.receive_json(timeout=8)
            assert not settled(runtime, rid)
            cancel = {'type': 'notify', 'state': 'cancel', 'session_id': sid, 'notify_id': offer['notify_id']}
            assert first == cancel
            await ws.send_json({**cancel, 'state': 'cancelled'})
            await no_wire(ws, .35)  # The cancelled chime cannot start a second notice.
            assert not settled(runtime, rid)


@pytest.mark.parametrize('completed_at,crossing', [
    ('2026-12-29T21:59:15', 'still_recent'),
    ('2026-12-29T21:56:15', 'already_old'),
    ('2026-12-29T21:57:15', 'expires_before_ready'),
    ('2026-12-29T21:57:15', 'expires_before_first_frame'),
])
async def test_fixed_notice_crossing_quiet_boundary(device_runtime, monkeypatch, completed_at, crossing):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at=completed_at, seconds=15)
    daytime = completed.replace(hour=21, minute=59, second=59)
    quiet = daytime + timedelta(seconds=2)
    use_result(runtime, MULTI)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            clock[0] = daytime
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", NOTICE]

            if crossing != 'expires_before_first_frame':
                clock[0] = quiet
            await ready(ws, offer)
            if crossing == 'still_recent':
                receipt = await playback(ws, notify_id=offer['notify_id'], drain=False)
                assert receipt['session_id'] == sid and not settled(runtime, rid)
                [conversation] = runtime.controller.device_sessions.conversations.values()
                await ws.send_json(receipt)
                await _until(lambda: conversation.envelope is None, 'notice drain consumed')
                await no_wire(ws)
            elif crossing == 'expires_before_first_frame':
                tts = await ws.receive_json(timeout=8)
                assert tts['type'] == 'tts' and tts['state'] == 'start'
                assert tts['session_id'] == sid and tts['request_id'] == offer['notify_id']
                clock[0] = quiet
                await ws.send_json({**tts, 'type': 'playback', 'state': 'started'})
                packet = await ws.receive(timeout=8)
                assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
            else:
                cancel = {'type': 'notify', 'state': 'cancel', 'session_id': sid, 'notify_id': offer['notify_id']}
                assert await ws.receive_json(timeout=8) == cancel
                await ws.send_json({**cancel, 'state': 'cancelled'})
                await no_wire(ws)
            assert not settled(runtime, rid)
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as new:
            assert await idle_hello(new, 1) != sid
            await no_wire(new)
            assert not settled(runtime, rid) and len(runtime.tool.calls) == 1


@pytest.mark.parametrize('path', ['notify', 'wake'])
async def test_started_in_time_drain_remains_valid_after_three_minutes(device_runtime, monkeypatch, path):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at='2026-12-29T21:59:15', seconds=15)
    use_result(runtime, SHORT)
    if path == 'wake':
        monkeypatch.setattr(runtime.controller.device_sessions, 'after_terminal', lambda *_: None)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            clock[0] = completed + timedelta(seconds=46)  # 22:00:01, only 61 seconds after admission.
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if path == 'notify':
                offer = await expect_notification(ws, sid)
                await ready(ws, offer)
                receipt = await playback(ws, notify_id=offer['notify_id'], drain=False)
            else:
                await wake(ws, sid)
                await _capture(ws, silent=True)
                receipt = await playback(ws, drain=False)
            assert not settled(runtime, rid) and runtime.speech_texts[-1] == SHORT
            clock[0] = completed + timedelta(seconds=166)
            await ws.send_json(receipt)
            await expect_badge(ws, sid, 0)
            assert exact_result(runtime, rid) and len(runtime.tool.calls) == 1


async def test_late_daytime_preparation_replaces_first_offer_with_notice(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at='2026-12-29T12:00:15', seconds=15)
    use_result(runtime, SHORT)
    base_audio = device_voice.cloud_audio

    async def slow_audio(config, action, value, **_):
        response = await base_audio(config, action, value)
        if action == 'speech' and value == SHORT:
            clock[0] = completed + timedelta(seconds=165, microseconds=1)
        return response

    monkeypatch.setattr(device_voice, 'cloud_audio', slow_audio)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            offer = await expect_notification(ws, sid)
            assert runtime.speech_texts == ["I'll ask Vibey to handle it.", SHORT, NOTICE]
            await ready(ws, offer)
            await playback(ws, notify_id=offer['notify_id'])
            await no_wire(ws, .35)
            assert not settled(runtime, rid) and len(runtime.tool.calls) == 1


async def test_silent_wake_crossing_deadline_during_tts_ends_normally(device_runtime, monkeypatch):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at='2026-12-29T12:00:15', seconds=15)
    use_result(runtime, SHORT)
    monkeypatch.setattr(runtime.controller.device_sessions, 'after_terminal', lambda *_: None)
    base_audio = device_voice.cloud_audio

    async def slow_audio(config, action, value, **_):
        response = await base_audio(config, action, value)
        if action == 'speech' and value == SHORT:
            clock[0] = completed + timedelta(seconds=165, microseconds=1)
        return response

    monkeypatch.setattr(device_voice, 'cloud_audio', slow_audio)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            clock[0] = completed + timedelta(seconds=164)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            await wake(ws, sid)
            await _capture(ws, silent=True)
            assert await ws.receive_json(timeout=8) == end
            await ws.send_json(end)
            await no_wire(ws, .35)
            assert runtime.speech_texts[-1] == SHORT  # TTS prepared it, but none reached the wire.
            assert not settled(runtime, rid) and len(runtime.tool.calls) == 1


@pytest.mark.parametrize('path', ['notify', 'wake'])
async def test_late_started_ack_cannot_release_first_audio_frame(device_runtime, monkeypatch, path):
    runtime = device_runtime
    clock, completed = clocked(runtime, monkeypatch, zone='UTC', completed_at='2026-12-29T23:00:15', seconds=15)
    use_result(runtime, SHORT)
    if path == 'wake':
        monkeypatch.setattr(runtime.controller.device_sessions, 'after_terminal', lambda *_: None)
    async with aiohttp.ClientSession(trust_env=False) as client:
        board, base, pin = await _pair(client, voicebox_settings.state_dir())
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as ws:
            sid = await idle_hello(ws)
            rid, end = await begin_work(ws, sid, runtime)
            await await_commit(runtime, clock, completed)
            clock[0] = completed + timedelta(seconds=164)
            await ws.send_json(end)
            await expect_badge(ws, sid, 1)
            if path == 'notify':
                offer = await expect_notification(ws, sid)
                await ready(ws, offer)
            else:
                await wake(ws, sid)
                await _capture(ws, silent=True)
            tts = await ws.receive_json(timeout=8)
            assert tts['type'] == 'tts' and tts['state'] == 'start'
            clock[0] = completed + timedelta(seconds=165, microseconds=1)
            await ws.send_json({**tts, 'type': 'playback', 'state': 'started'})
            packet = await ws.receive(timeout=8)
            assert not settled(runtime, rid)
            assert packet.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        async with client.ws_connect(base + '/ws', headers=board.ws_headers(), ssl=pin, autoping=False) as new:
            assert await idle_hello(new, 1) != sid
            await no_wire(new, .35)
            assert not settled(runtime, rid) and len(runtime.tool.calls) == 1
