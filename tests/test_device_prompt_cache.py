"""A local HTTP stand-in behind the real signed device, managed child and Unix peer."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from hashlib import sha256
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import aiohttp
from aiohttp import web
import pytest
from sqlalchemy import select

from config import paths
from config.v2_config import V2Config
from core.audio_asr import AudioAsrService
from core.bots import BotService
from core.control_requests import new_request
from core.handlers import device_prompt_cache as cache
from core.handlers.device_voice import VoiceUpstreamFailure, cloud_audio, handle_device_voice
from storage.models import message_deliveries
from tests.test_device_host_compatibility import _capture, _drain, _durable_rows, _host_observer, _pair, _pending_window, _wake
from tests.test_device_idle_link_e2e import (
    MULTI, NOTICE, await_commit, begin_work, clocked, expect_badge, expect_notification, idle_hello,
    no_wire, playback, ready, use_result,
)
from tests.test_device_session_receipts import receipt_owner  # noqa: F401
from tests.test_device_session_e2e import (  # noqa: F401 - managed fixture dependencies
    _until, device_codec, device_home, device_runtime, published, voice_codec,
)
from tests.test_device_voice import audio, site
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed listener")]
HEADER = "X-Avibe-Speech-Config"
FIRST = "v1:" + "a" * 64
SECOND = "v1:" + "b" * 64
_RESOLVE_RUNTIME = AudioAsrService._runtime_config


@pytest.fixture
async def cloud(device_runtime, monkeypatch):
    runtime = device_runtime
    pairing = runtime.controller.config.remote_access.vibe_cloud
    pairing.enabled = True
    pairing.instance_id = "fixture-instance"
    pairing.instance_secret = "fixture-secret"
    fake = SimpleNamespace(requests=[], digest=FIRST, text="", delay=0, override=None, syntheses=0, pairing=pairing)

    async def transcribe(request):
        assert await request.read()
        return web.json_response({"text": fake.text})

    async def speech(request):
        assert request.headers["X-Vibe-Instance-Id"] == pairing.instance_id
        assert request.headers["X-Vibe-Device-Secret"] == pairing.instance_secret
        assert "Authorization" not in request.headers
        assert "X-Avibe-Speech-Use" not in request.headers
        assert request.headers.get("Accept") != "audio/mpeg"
        body = await request.json()
        sent = request.headers.getall(HEADER, [])
        fake.requests.append((body, sent))
        if fake.override:
            return fake.override(body, sent)
        if sent == [fake.digest]:
            return web.Response(status=204, headers={HEADER: fake.digest})
        fake.syntheses += 1
        await asyncio.sleep(fake.delay)
        return web.Response(body=audio(silent=fake.digest == SECOND), content_type="audio/wav",
                            headers={HEADER: fake.digest} if fake.digest else {})

    app = web.Application()
    app.router.add_post("/v1/audio/transcriptions", transcribe)
    app.router.add_post("/v1/audio/speech", speech)
    runner, port = await site(app)
    pairing.backend_url = f"http://127.0.0.1:{port}"
    monkeypatch.setattr("core.handlers.device_voice.cloud_audio", cloud_audio)
    # Replace the inherited fixed runtime stub with the real plaintext resolver.
    monkeypatch.setattr(AudioAsrService, "_runtime_config", _RESOLVE_RUNTIME)
    # The voice service reads current settings even without a chat dispatch.
    runtime.controller.config.audio_asr.enabled = True
    runtime.controller.config.save()
    fake.observed = _host_observer(monkeypatch)
    fake.cache = paths.get_state_dir() / "device-prompt-cache/v1"
    assert fake.cache.is_relative_to(runtime.home)
    try:
        async with aiohttp.ClientSession(trust_env=False) as client:
            board, base, pin = await _pair(client, voicebox_settings.state_dir())
            fake.connect = lambda: client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin)
            yield fake
    finally:
        await runner.cleanup()


async def speak(cloud, runtime, *, fail=False):
    async with cloud.connect() as ws:
        await _wake(ws)
        started = time.monotonic()
        await _capture(ws)
        if fail:
            assert (await ws.receive(timeout=8)).type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        else:
            await _drain(ws)
        elapsed = time.monotonic() - started
    await _until(lambda: not runtime.controller.device_sessions.conversations, "managed peer closed")
    return elapsed


async def test_fixed_prompt_one_post_per_turn_and_current_voice(cloud, device_runtime):
    runtime = device_runtime
    cloud.delay = .25
    cold = await speak(cloud, runtime)
    warm = await speak(cloud, runtime)
    assert [sent for _, sent in cloud.requests] == [[], [FIRST]]
    assert cloud.syntheses == 1
    assert cloud.requests[0][0] == cloud.requests[1][0]
    assert not _durable_rows(runtime)[1]
    assert len([1 for _, args, _, _ in cloud.observed["calls"] if args.get("phase") == "drained"]) == 2
    print(f"Synthetic 250 ms synthesis, capture through matched drain: cold={cold:.3f}s warm={warm:.3f}s")
    cloud.digest = SECOND
    await speak(cloud, runtime)
    await speak(cloud, runtime)
    assert [sent for _, sent in cloud.requests[-2:]] == [[FIRST], [SECOND]]
    assert cloud.syntheses == 2
    rendered = [payload["audio"] for _, args, _, payload in cloud.observed["calls"] if args["action"] == "speech"]
    assert [base64.b64decode(wav) for wav in rendered] == [audio()] * 2 + [audio(silent=True)] * 2
    with BotService() as service:
        service.update_bot("main", voice="xunanchuan_v3.1")
    await speak(cloud, runtime)
    assert cloud.requests[-1][1] == [] and cloud.requests[-1][0]["voice"] == "xunanchuan_v3.1"
    runtime.controller.config.language = "zh"
    await speak(cloud, runtime)
    assert cloud.requests[-1][1] == []
    cloud.pairing.instance_id = "different-instance"
    runtime.controller.config.save()
    await speak(cloud, runtime)
    assert cloud.requests[-1][1] == []
    assert all(b"fixture-secret" not in path.read_bytes() for path in cloud.cache.iterdir())


async def test_same_instance_repair_has_its_own_cache(cloud, device_runtime):
    assert cloud.pairing.instance_secret_generation is None
    await speak(cloud, device_runtime)
    await speak(cloud, device_runtime)
    cloud.pairing.instance_secret = "replacement-fixture-secret"
    device_runtime.controller.config.save()
    await speak(cloud, device_runtime)
    await speak(cloud, device_runtime)
    assert [sent for _, sent in cloud.requests] == [[], [FIRST], [], [FIRST]]
    assert cloud.syntheses == 2
    assert len(list(cloud.cache.iterdir())) == 2
    assert [args["phase"] for _, args, _, _ in cloud.observed["calls"] if args["action"] == "playback"] == [
        "started", "drained",
    ] * 4
    assert not _durable_rows(device_runtime)[1]


@pytest.mark.parametrize("body", [MULTI, NOTICE])
async def test_idle_notice_versus_identical_result(cloud, device_runtime, monkeypatch, body):
    runtime = device_runtime
    cloud.text = "Check the files."
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, body)
    async with cloud.connect() as ws:
        sid = await idle_hello(ws)
        rid, end = await begin_work(ws, sid, runtime)
        await await_commit(runtime, clock, completed)
        await ws.send_json(end)
        await expect_badge(ws, sid, 1)
        offer = await expect_notification(ws, sid)
        await ready(ws, offer)
        await playback(ws, notify_id=offer["notify_id"])
        if body == MULTI:
            await no_wire(ws)
        else:
            await expect_badge(ws, sid, 0)
        assert bool(_pending_window(runtime)["requests"][rid]["settled"]) == (body == NOTICE)
    assert [request["text"] for request, _ in cloud.requests] == ["I'll ask Vibey to handle it.", NOTICE]
    assert len(list(cloud.cache.iterdir())) == (2 if body == MULTI else 1)
    assert len(_durable_rows(runtime)[1]) == 1
    assert ["prompt_ref" in args for _, args, _, _ in cloud.observed["calls"] if args["action"] == "speech"] == [
        True, body == MULTI,
    ]


async def test_generic_idle_notice_survives_rename_without_settling_result(cloud, device_runtime, monkeypatch):
    runtime = device_runtime
    cloud.text = "Check the files."
    clock, completed = clocked(runtime, monkeypatch, zone="UTC", completed_at="2026-12-29T12:00:00", seconds=15)
    use_result(runtime, MULTI)
    with BotService() as bots:
        bots.update_bot("main", display_name="Dr. Who")
    async with cloud.connect() as ws:
        sid = await idle_hello(ws)
        rid, end = await begin_work(ws, sid, runtime)
        await await_commit(runtime, clock, completed)
        await ws.send_json(end)
        await expect_badge(ws, sid, 1)
        offer = await expect_notification(ws, sid)
        assert [request["text"] for request, _ in cloud.requests] == ["I've passed that along.", "Your partner is done."]
        with BotService() as bots:
            bots.update_bot("main", display_name="Renamed")
        await ready(ws, offer)
        await playback(ws, notify_id=offer["notify_id"])
        await no_wire(ws)
        assert not _pending_window(runtime)["requests"][rid]["settled"]
        assert len(_durable_rows(runtime)[1]) == 1


@asynccontextmanager
async def provider(handler):
    paths.get_state_dir().mkdir(parents=True, exist_ok=True)
    app = web.Application()
    app.router.add_post("/v1/audio/speech", handler)
    runner, port = await site(app)
    try:
        yield SimpleNamespace(base_url=f"http://127.0.0.1:{port}", instance_id="test", device_secret="test")
    finally:
        await runner.cleanup()


async def synth(runtime, *, key="a" * 64):
    result = await cloud_audio(V2Config.default(), "speech", "Fixed.", voice="voice", prompt_key=key, runtime=runtime)
    return base64.b64decode(result["audio"])


@pytest.mark.parametrize("headers", [[], [(HEADER, FIRST), (HEADER, FIRST)], [(HEADER, FIRST + "x")],
                                      [(HEADER, "v1:" + "A" * 64)], [(HEADER, FIRST + "," + FIRST)]])
async def test_old_or_invalid_200_speaks_without_caching(headers):
    sent = []

    async def reply(request):
        sent.append(request.headers.get(HEADER))
        return web.Response(body=audio(), content_type="audio/wav", headers=headers)

    async with provider(reply) as runtime:
        assert await synth(runtime) == await synth(runtime) == audio()
    assert sent == [None, None]
    assert not list((paths.get_state_dir() / "device-prompt-cache/v1").iterdir())


@pytest.mark.parametrize("status,headers", [
    (204, []), (204, [(HEADER, SECOND)]), (204, [(HEADER, FIRST), (HEADER, FIRST)]),
    (401, [(HEADER, FIRST)]), (409, [(HEADER, FIRST)]), (429, [(HEADER, FIRST)]), (503, [(HEADER, FIRST)]),
])
async def test_only_a_current_exact_echo_authorizes_reuse(status, headers):
    sent = []

    async def reply(request):
        sent.append(request.headers.get(HEADER))
        return web.Response(status=status, headers=headers)

    async with provider(reply) as runtime:
        await cache.save("a" * 64, FIRST, audio())
        with pytest.raises(VoiceUpstreamFailure) as failure:
            await synth(runtime)
        assert failure.value.detail == status
    assert sent == [FIRST]


async def test_unsolicited_204_and_422_retry_never_promote_a_fallback():
    requests = []

    async def reply(request):
        body = await request.json()
        requests.append((body, request.headers.get(HEADER)))
        if len(requests) == 1:
            return web.Response(status=204, headers={HEADER: FIRST})
        if "voice" in body:
            return web.Response(status=422)
        return web.Response(body=audio(silent=True), content_type="audio/wav", headers={HEADER: SECOND})

    async with provider(reply) as runtime:
        with pytest.raises(VoiceUpstreamFailure):
            await synth(runtime)
        await cache.save("a" * 64, FIRST, audio())
        assert await synth(runtime) == audio(silent=True)
        assert await cache.load("a" * 64) == (FIRST, audio())
    assert requests == [({"text": "Fixed.", "voice": "voice"}, None),
                        ({"text": "Fixed.", "voice": "voice"}, FIRST), ({"text": "Fixed."}, None)]


@pytest.mark.parametrize("use,mp3,kind,body", [
    ("read-aloud", False, "audio/wav", audio(silent=True)),
    (None, True, "audio/mpeg", b"ID3" + bytes(400)),
    ("read-aloud", True, "audio/mpeg", b"ID3" + bytes(400)),
    ("read-aloud", True, "audio/wav", audio(silent=True)),  # WAV fallback is still read-aloud.
])
async def test_other_speech_uses_never_promote_or_send_a_prompt_validator(use, mp3, kind, body):
    key = "a" * 64
    calls = []

    async def reply(request):
        payload = await request.json()
        calls.append((payload, request.headers.get(HEADER), request.headers.get("X-Avibe-Speech-Use"),
                      request.headers.get("Accept")))
        if "voice" in payload:
            return web.Response(status=422)
        return web.Response(body=body, content_type=kind, headers={HEADER: SECOND})

    async with provider(reply) as runtime:
        await cache.save(key, FIRST, audio())
        options = dict(use=use, mp3=mp3, prompt_key=key, runtime=runtime)
        spoken = await cloud_audio(V2Config.default(), "speech", "Fixed.", voice="voice", **options)
        assert base64.b64decode(spoken["audio"]) == body
        assert spoken.get("type", "audio/wav") == kind
        assert await cache.load(key) == (FIRST, audio())
        # A valid validator on the first 200 is ignored too, without a retry.
        assert base64.b64decode((await cloud_audio(V2Config.default(), "speech", "Fixed.", **options))["audio"]) == body
        assert await cache.load(key) == (FIRST, audio())
        assert [sent for _, sent, _, _ in calls] == [None, None, None]
        assert [purpose for _, _, purpose, _ in calls] == [use] * 3
        assert [accept for _, _, _, accept in calls] == ["audio/mpeg" if mp3 else "*/*"] * 3
        assert [payload for payload, *_ in calls] == [{"text": "Fixed.", "voice": "voice"},
                                                       {"text": "Fixed."}, {"text": "Fixed."}]


@pytest.mark.parametrize("status,error,reason", [
    (503, {"error": "tts_not_configured", "code": "model_service_not_configured"}, "voice_not_configured"),
    (429, {"error": "model_quota_exhausted", "code": "model_quota_exhausted"}, "voice_quota_exhausted"),
])
async def test_fixed_prompt_retry_reports_the_final_typed_error(status, error, reason):
    key = "a" * 64
    calls = []

    async def reply(request):
        payload = await request.json()
        calls.append((payload, request.headers.get(HEADER)))
        if "voice" in payload:
            return web.Response(status=422)
        return web.json_response(error, status=status, headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        await cache.save(key, FIRST, audio())
        with pytest.raises(VoiceUpstreamFailure, match=reason) as failure:
            await synth(runtime)
        assert failure.value.detail == status
        assert await cache.load(key) == (FIRST, audio())
    assert calls == [({"text": "Fixed.", "voice": "voice"}, FIRST), ({"text": "Fixed."}, None)]


@pytest.mark.parametrize("text", ["never mind", "不用了", "没事了", "没啥了", "没什么了"])
async def test_quiet_handoff_still_admits_original_text_without_a_prompt(receipt_owner, text):
    h = receipt_owner
    request_id, answer = await h.answer(text)
    assert answer == {"request_id": request_id, "outcome": "silent"}
    assert not h.events and h.conversation.envelope is None
    state, _ = h.read(request_id)
    assert state["state"] == "reserved"
    with h.engine.connect() as conn:
        assert conn.execute(select(message_deliveries.c.dispatch_text)).scalars().all() == [text]


async def test_damaged_records_never_send_a_validator_and_repair_on_success():
    sent = []

    async def reply(request):
        sent.append(request.headers.get(HEADER))
        if sent[-1]:
            return web.Response(status=204, headers={HEADER: FIRST})
        return web.Response(body=audio(), content_type="audio/wav", headers={HEADER: FIRST})

    key = "a" * 64
    path = paths.get_state_dir() / "device-prompt-cache/v1" / key
    async with provider(reply) as runtime:
        await synth(runtime)
        record = path.read_bytes()
        invalid_wav = FIRST.encode() + b"not a WAV"
        for corrupt in (record[:-1], record[:-1] + bytes([record[-1] ^ 1]),
                        sha256(key.encode() + invalid_wav).digest() + invalid_wav):
            path.write_bytes(corrupt)
            assert await synth(runtime) == audio()
            assert path.read_bytes() == record
        assert await synth(runtime) == audio()
    assert sent == [None] * 4 + [FIRST]


@pytest.mark.parametrize("linked", ["parent", "entry", "hardlink"])
async def test_untrusted_filesystem_is_a_miss_without_touching_the_target(tmp_path, linked):
    root = paths.get_state_dir() / "device-prompt-cache"
    assert root.is_relative_to(tmp_path)
    root.parent.mkdir(exist_ok=True, parents=True)
    target = tmp_path / "outside"
    if linked == "parent":
        target.mkdir()
        root.symlink_to(target)
    else:
        target.write_bytes(b"outside")
        (root / "v1").mkdir(mode=0o700, parents=True)
        root.chmod(0o700)
        entry = root / "v1" / ("a" * 64)
        if linked == "entry":
            entry.symlink_to(target)
        else:
            os.link(target, entry)

    async def reply(request):
        assert HEADER not in request.headers
        return web.Response(body=audio(), content_type="audio/wav", headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        assert await synth(runtime) == audio()
    if linked == "parent":
        assert not list(target.iterdir())
    else:
        assert target.read_bytes() == b"outside"


@pytest.mark.parametrize("entry", [".DS_Store", "foreign", "symlink", "hardlink"])
async def test_only_regular_finder_metadata_is_ignored(tmp_path, entry):
    root = paths.get_state_dir() / "device-prompt-cache/v1"
    assert root.is_relative_to(tmp_path)
    root.parent.mkdir(mode=0o700, parents=True)
    root.mkdir(mode=0o700)
    metadata = root / ("other" if entry == "foreign" else ".DS_Store")
    target = tmp_path / "outside"
    target.write_bytes(b"metadata")
    if entry == "symlink":
        metadata.symlink_to(target)
    elif entry == "hardlink":
        os.link(target, metadata)
    else:
        metadata.write_bytes(b"metadata")
        metadata.chmod(0o644 if entry == ".DS_Store" else 0o600)
    key = "a" * 64
    await cache.save(key, FIRST, audio())
    assert metadata.read_bytes() == target.read_bytes() == b"metadata"
    assert await cache.load(key) == ((FIRST, audio()) if entry == ".DS_Store" else None)


async def test_concurrent_writers_keep_both_limits_and_private_records(monkeypatch):
    root = paths.get_state_dir() / "device-prompt-cache/v1"
    paths.get_state_dir().mkdir(parents=True, exist_ok=True)
    wav = audio()
    root.parent.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    (root / ".DS_Store").write_bytes(b"finder")
    for count_limit, byte_limit in [(4, 1_000_000), (32, 2 * (len(wav) + 99))]:
        monkeypatch.setattr(cache, "MAX_ENTRIES", count_limit)
        monkeypatch.setattr(cache, "MAX_BYTES", byte_limit)
        await asyncio.gather(*(cache.save(f"{i:064x}", FIRST, wav) for i in range(12)))
        files = [item for item in root.iterdir() if item.name != ".DS_Store"]
        assert len(files) == min(count_limit, byte_limit // (len(wav) + 99))
        assert sum(item.stat().st_size for item in files) <= byte_limit
        assert all(item.stat().st_mode & 0o777 == 0o600 for item in files)
        for item in files:
            assert await cache.load(item.name) == (FIRST, wav)
    assert root.stat().st_mode & 0o777 == 0o700


async def test_cancelled_validation_never_plays_the_old_wav():
    entered, release = asyncio.Event(), asyncio.Event()

    async def reply(request):
        assert request.headers.get(HEADER) == FIRST
        entered.set()
        await release.wait()
        return web.Response(status=204, headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        await cache.save("a" * 64, FIRST, audio())
        task = asyncio.create_task(synth(runtime))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()


@pytest.fixture
def prompt_owner(receipt_owner):
    # The provider supplies the transport credential; the controller owns the binding.
    config = receipt_owner.controller.config
    config.remote_access = V2Config.default().remote_access
    cloud = config.remote_access.vibe_cloud
    cloud.enabled, cloud.instance_id, cloud.instance_secret = True, "test", "original-binding"
    return receipt_owner


@pytest.mark.parametrize("kind", ["sessionNotHeard", "sessionHandoffGeneric"])
async def test_unnamed_prompt_survives_rename_and_reuses_the_same_record(prompt_owner, monkeypatch, kind):
    h = prompt_owner
    sent = []

    async def reply(request):
        sent.append((await request.json(), request.headers.get(HEADER)))
        if sent[-1][1] == FIRST:
            return web.Response(status=204, headers={HEADER: FIRST})
        return web.Response(body=audio(), content_type="audio/wav", headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: runtime)
        before = h.counts()
        with BotService() as bots:
            bots.update_bot("main", display_name="Dr. First")
        for name in ("Dr. Who", "Vibey!", "Third"):
            if name == "Third":  # Same prompt and speech credential, new binding.
                h.controller.config.remote_access.vibe_cloud.instance_secret = "replacement-binding"
            rid = str(uuid4())
            if kind == "sessionNotHeard":
                h.conversation.unheard_request = rid
                await h.answer(rid=rid)
            else:
                await h.answer("Check the build.", rid=rid)
            assert h.conversation.envelope.prompt.kind == kind
            assert h.conversation.envelope.prompt.name is None
            result = await h.owner.prompt_speech(h.peer, h.events[0]["prompt_ref"], h.speech[0])
            assert base64.b64decode(result["audio"]) == audio()
            with BotService() as bots:
                bots.update_bot("main", display_name=name)
            await h.drain()
            assert h.conversation.envelope is None
            await h.owner.close(h.peer, h.conversation.id)
            await h.open()
        assert sent[0][0] == sent[1][0] == sent[2][0] and [value for _, value in sent] == [None, FIRST, None]
        assert len(list((paths.get_state_dir() / "device-prompt-cache/v1").iterdir())) == 2
        if kind == "sessionNotHeard":
            assert h.counts() == before
        else:
            assert all(not request["settled"] for request in h.pending_entries.values())


async def test_reference_is_owned_by_the_current_envelope_and_display_name(prompt_owner, monkeypatch):
    h = prompt_owner
    sent = []

    async def reply(request):
        sent.append((await request.json(), request.headers.get(HEADER)))
        return web.Response(body=audio(), content_type="audio/wav", headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: runtime)
        await h.answer("Check the files.")
        event = h.events[0]
        ref, text = event["prompt_ref"], event["text"]
        with pytest.raises(ValueError, match="speech_withheld"):
            await h.owner.prompt_speech(h.peer, ref, text + " ")
        await h.owner.prompt_speech(h.peer, ref, text)
        with BotService() as service:
            service.update_bot("main", display_name="New name")
        with pytest.raises(ValueError, match="speech_withheld"):
            await h.drain()
        assert h.conversation.envelope is None
        await h.owner.close(h.peer, h.conversation.id)
        await h.open()
        await h.answer("Check the other files.")
        with pytest.raises(ValueError, match="speech_withheld"):
            await h.owner.prompt_speech(h.peer, ref, text)
        await h.owner.prompt_speech(h.peer, h.events[0]["prompt_ref"], h.speech[0])
        assert [body["text"] for body, _ in sent] == [text, "I'll ask New name to handle it."]
        assert [value for _, value in sent] == [None, None]


async def test_revoked_or_mismatched_hit_never_reaches_the_board(cloud, device_runtime):
    runtime = device_runtime
    await speak(cloud, runtime)
    for status, digest in [(401, FIRST), (204, SECOND), (429, FIRST), (503, FIRST)]:
        cloud.override = lambda body, sent: web.Response(status=status, headers={HEADER: digest})
        await speak(cloud, runtime, fail=True)
    assert [sent for _, sent in cloud.requests] == [[], [FIRST], [FIRST], [FIRST], [FIRST]]
    assert [args["phase"] for _, args, _, _ in cloud.observed["calls"] if args["action"] == "playback"] == [
        "started", "drained",
    ]
    assert not _durable_rows(runtime)[1]


@pytest.mark.parametrize("change", ["voice", "same_instance_repair"])
async def test_change_after_cloud_confirmation_refuses_prepared_audio(cloud, device_runtime, monkeypatch, change):
    runtime = device_runtime
    await speak(cloud, runtime)
    owner = runtime.controller.device_sessions
    original = owner.playback

    async def change_before_playback(*args, **kwargs):
        if kwargs.get("phase") == "started":
            if change == "voice":
                with BotService() as bots:
                    bots.update_bot("main", voice="xunanchuan_v3.1")
            else:
                # The controller is still the one that prepared this answer.
                replacement = V2Config.load()
                replacement.remote_access.vibe_cloud.instance_secret = "replacement-fixture-secret"
                replacement.save()
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, "playback", change_before_playback)
    await speak(cloud, runtime, fail=True)
    assert cloud.requests[-1][1] == [FIRST]
    assert [payload.get("reason") for _, args, _, payload in cloud.observed["calls"]
            if args["action"] == "playback"] == [None, None, "speech_withheld"]
    assert not _durable_rows(runtime)[1]


async def test_old_listener_synthesizes_even_when_the_host_has_a_fixed_prompt(prompt_owner, monkeypatch):
    h = prompt_owner
    sent = []

    async def reply(request):
        sent.append(request.headers.get(HEADER))
        return web.Response(body=audio(), content_type="audio/wav", headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: runtime)
        await h.answer("Check the files.")
        await h.owner.prompt_speech(h.peer, h.events[0]["prompt_ref"], h.speech[0])
        request = new_request("device.voice", {"action": "speech", "text": h.speech[0]})
        payload = (await handle_device_voice(h.controller, request, peer=h.peer))["payload"]
        assert payload["ok"] and base64.b64decode(payload["audio"]) == audio()
        assert sent == [None, None]


@pytest.mark.parametrize("framing", ["Content-Length: 3", "Transfer-Encoding: chunked"])
async def test_bodyless_204_with_invalid_framing_is_not_a_hit(framing):
    requests = []

    async def reply(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(f"HTTP/1.1 204 No Content\r\n{HEADER}: {FIRST}\r\n{framing}\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    paths.get_state_dir().mkdir(parents=True, exist_ok=True)
    await cache.save("a" * 64, FIRST, audio())
    server = await asyncio.start_server(reply, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        runtime = SimpleNamespace(base_url=f"http://127.0.0.1:{port}", instance_id="test", device_secret="test")
        with pytest.raises(VoiceUpstreamFailure, match="voice_upstream_unavailable") as failure:
            await synth(runtime)
    assert failure.value.detail == 204
    assert len(requests) == 1
    assert f"{HEADER}: {FIRST}\r\n".encode() in requests[0]


async def test_unpair_during_validation_cannot_release_or_reuse_the_previous_binding(prompt_owner, monkeypatch):
    h = prompt_owner
    sent = []

    async def reply(request):
        sent.append(request.headers.get(HEADER))
        if sent[-1]:
            await asyncio.to_thread(h.store.unpair, h.bound["binding_id"])
            return web.Response(status=204, headers={HEADER: FIRST})
        return web.Response(body=audio(), content_type="audio/wav", headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: runtime)
        for turn in range(3):
            await h.answer("Check the files.")
            ref = h.events[0]["prompt_ref"]
            if turn == 1:
                with pytest.raises(ValueError, match="device_session_unavailable"):
                    await h.owner.prompt_speech(h.peer, ref, h.speech[0])
                await h.owner.close(h.peer, h.conversation.id)
                h.pair()
                await h.open()
            else:
                await h.owner.prompt_speech(h.peer, ref, h.speech[0])
                await h.drain()
    assert sent == [None, FIRST, None]


async def test_provider_timeout_cannot_promote_local_audio(monkeypatch):
    release = asyncio.Event()
    calls = []

    async def reply(request):
        calls.append(request.headers.get(HEADER))
        await release.wait()
        return web.Response(status=204, headers={HEADER: FIRST})

    async with provider(reply) as runtime:
        await cache.save("a" * 64, FIRST, audio())
        timeout = aiohttp.ClientTimeout(total=.25)
        monkeypatch.setattr("core.handlers.device_voice.aiohttp.ClientTimeout", lambda **_: timeout)
        try:
            with pytest.raises(VoiceUpstreamFailure) as failure:
                await synth(runtime)
            assert failure.value.detail == "timeout"
        finally:
            release.set()
    assert calls == [FIRST]
