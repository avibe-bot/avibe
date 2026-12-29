"""The persisted source is not the model rendition. Test at the actual outgoing wire."""
import asyncio
import base64
import io
import json
import os
import threading
import time

import pytest
from PIL import Image

from core.agent_core.ai import _common, image_limits
from core.agent_core.cancel import CancelToken
from core.agent_core.ai.image_recovery import _pictures
from core.agent_core.messages import ImageBlock, UserMessage
from modules.agents.vibey.media import SWEEP_GRACE_S, MediaSnapshots
from tests.agent_core.ai.test_image_recovery import PROTOCOLS, GOOD, media, picture, run  # noqa: F401
from tests.agent_core.ai.test_lossless_webp import _apng, _noise_png, _png_16bit_rgb, _ui_png
from tests.agent_core.fakes import InMemoryTranscriptStore, assistant
from tests.test_transcript_store_contract import SESSION


async def wire(media, block, protocol="anthropic", errors=()):
    bodies, reason = await run(protocol, media, InMemoryTranscriptStore(), errors, blocks=(block,))
    assert reason == "completed"
    return bodies


def only_picture(body):
    (_, mime, data), = _pictures(body)
    return mime, base64.b64decode(data)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_new_model_copy_survives_cold_replay_without_changing_the_original(media, tmp_path, monkeypatch, protocol):
    source = tmp_path / "screen.png"
    raw = _noise_png()
    source.write_bytes(raw)
    block = await media.snapshot_file(str(source), "image/png", session_id=SESSION)
    source.unlink()
    assert await media.load(block.media_token) == (raw, "image/png")
    assert block.name == "screen.png" and block.mime_type == "image/png"
    mime, sent = only_picture((await wire(media, block, protocol))[0])
    assert mime == "image/webp" and len(sent) < len(raw) * .9
    assert Image.open(io.BytesIO(sent)).size == (240, 240)
    copy, = media._root.glob("*.webp")
    assert copy.read_bytes() == sent
    old = time.time() - 2 * SWEEP_GRACE_S
    os.utime(copy, (old, old))
    assert media.sweep() == (0, 0)
    fresh = MediaSnapshots(media._engine, media._root)
    monkeypatch.setattr(image_limits, "_DOWNSCALES", image_limits._Downscales(0))
    monkeypatch.setattr(Image.Image, "save", lambda *a, **k: pytest.fail("encoded again"))
    assert await fresh.image_sink(SESSION)(raw, "image/png", "again.png") == block.media_token
    assert only_picture((await wire(fresh, block, protocol))[0]) == (mime, sent)


async def test_first_encoding_is_cancellable_and_never_in_input_admission(media, monkeypatch):
    from modules.agents.vibey import media as snapshots

    raw = _noise_png()
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    original = snapshots.png_upload

    def hold(data):
        entered.set()
        try:
            assert release.wait(5)
            return original(data)
        finally:
            done.set()

    monkeypatch.setattr(snapshots, "png_upload", hold)
    try:
        token = await media.snapshot(raw, "image/png", session_id=SESSION)
        assert not entered.is_set(), "input admission waited for the encoder"
        block = ImageBlock("image/png", token)
        cancel = CancelToken()
        task = asyncio.create_task(_common.load_images((UserMessage((block,)),), media, cancel))
        assert await asyncio.to_thread(entered.wait, 3)
        cancel.cancel()
        with pytest.raises(_common._CancelledDependency):
            await asyncio.wait_for(task, 1)
        assert not done.is_set()
    finally:
        release.set()
    assert await asyncio.to_thread(done.wait, 3)
    fresh = MediaSnapshots(media._engine, media._root)
    assert only_picture((await wire(fresh, block))[0])[0] == "image/webp"


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("both", [False, True])
async def test_copy_refusal_tries_png_before_omission_and_remembers_per_source(media, protocol, both):
    raw = _noise_png()
    block = ImageBlock("image/png", await media.snapshot(raw, "image/png", session_id=SESSION))
    bodies = await wire(media, block, protocol, ["unsupported image format"] * (2 if both else 1))
    assert len(bodies) == (3 if both else 2)
    assert only_picture(bodies[0])[0] == "image/webp"
    assert only_picture(bodies[1]) == ("image/png", raw)
    if both:
        assert not list(_pictures(bodies[2]))
    fresh = MediaSnapshots(media._engine, media._root)
    replay, = await wire(fresh, block, protocol)
    if both:
        assert not list(_pictures(replay))
    else:
        assert only_picture(replay) == ("image/png", raw)
    other, _ = await run(protocol, fresh, InMemoryTranscriptStore(), [], identity="other", blocks=(block,))
    assert only_picture(other[0]) == only_picture(bodies[0])


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("old", ["unreadable", "copy", "lossless"])
async def test_switch_to_ordinary_fit_leaves_both_omissions_available(media, protocol, old):
    store = InMemoryTranscriptStore()
    raw = {"unreadable": lambda: GOOD, "copy": lambda: _noise_png((200, 220)), "lossless": _ui_png}[old]()
    previous = await picture(media, raw)
    await store.consume_input(SESSION, "history", UserMessage((previous,)))
    await store.append_response(SESSION, assistant(), final=True)
    new = await picture(media, _noise_png((250, 230)))

    def refuse(body):
        for _, mime, data in _pictures(body):
            if old == "unreadable" and base64.b64decode(data) == GOOD:
                return "Could not process image"
            if old != "unreadable" and mime == "image/webp":
                return "unsupported image format"

    bodies, reason = await run(protocol, media, store, refuse, blocks=(new,))
    assert reason == "completed"
    assert [len(list(_pictures(body))) for body in bodies] == ([2, 2] if old == "copy" else [2, 2, 1, 0])
    assert list(_pictures(bodies[1]))[-1][1] == "image/png"
    if old != "copy":
        # The switch alone didn't work. A healthy copy must not be blamed for the other picture.
        assert not any(key.startswith("copy:") for key in media.refused_images("first"))


async def test_switch_reverts_all_three_copies_even_when_only_one_is_named(media):
    originals = [_noise_png((width, 200)) for width in (170, 210, 250)]
    blocks = tuple([await picture(media, raw) for raw in originals])

    def refuse(body):
        for path, mime, _ in _pictures(body):
            if mime == "image/webp":
                return f"{path}: unsupported image format"

    bodies, reason = await run("anthropic", media, InMemoryTranscriptStore(), refuse, blocks=blocks)
    assert reason == "completed" and len(bodies) == 2
    assert len({data for _, mime, data in _pictures(bodies[0]) if mime == "image/webp"}) == 3
    assert [base64.b64decode(data) for _, _, data in _pictures(bodies[1])] == originals


async def test_named_noncopy_does_not_switch_other_images(media):
    blocks = (await picture(media, GOOD), await picture(media, _noise_png()))
    bodies, reason = await run("anthropic", media, InMemoryTranscriptStore(),
                               ["messages.0.content.1: Could not process image"], blocks=blocks)
    assert reason == "completed" and len(bodies) == 2
    assert only_picture(bodies[1])[0] == "image/webp"


async def test_count_limit_never_substitutes_a_bigger_png_or_persists_a_refusal(media):
    block = ImageBlock("image/png", await media.snapshot(_noise_png(), "image/png", session_id=SESSION))
    first, second = await wire(media, block, errors=["Too many images"])
    assert only_picture(first)[0] == "image/webp" and not list(_pictures(second))
    assert not media.refused_images("first")


async def test_read_copy_keeps_downscale_note_alpha_and_profile_and_respects_refusals(media):
    with Image.open(io.BytesIO(_noise_png((2200, 96)))) as image:
        image.putalpha(129)
        out = io.BytesIO()
        image.save(out, "PNG", icc_profile=b"profile")
    raw = out.getvalue()
    token = await media.image_sink(SESSION)(raw, "image/png", "large.png")
    block = ImageBlock("image/png", token, "large.png")
    sent, ordinary, repaired = await wire(media, block, errors=["Could not process image"] * 2)
    assert only_picture(ordinary)[1] == base64.b64decode(image_limits.fit_image(raw, "image/png").data)
    mime, encoded = only_picture(sent)
    assert mime == "image/webp" and len(encoded) < len(raw) // 2
    with Image.open(io.BytesIO(encoded)) as shown:
        assert shown.size == (2000, 87) and shown.getchannel("A").getextrema() == (129, 129)
        assert shown.info["icc_profile"] == b"profile"
    assert "original 2200x96, displayed at 2000x87. Multiply coordinates by 1.10" in json.dumps(sent)
    assert not list(_pictures(repaired)) and "original 2200x96" not in json.dumps(repaired)
    assert not list(_pictures((await wire(MediaSnapshots(media._engine, media._root), block))[0]))


async def test_dedup_never_rebinds_a_preexisting_token(media):
    from storage import media_service

    raw = _noise_png()
    path = media._store(raw, "image/png")
    with media._engine.begin() as conn:
        from storage.models import agent_sessions
        from sqlalchemy import select
        scope = conn.scalar(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == SESSION))
        token = media_service.register(conn, scope_id=scope, session_id=SESSION, kind="image",
                                       source=media_service.AGENT_CONTEXT_SOURCE, local_path=str(path))
    old = ImageBlock("image/png", token)
    assert only_picture((await wire(media, old))[0]) == ("image/png", raw)
    assert await media.snapshot(raw, "image/png", session_id=SESSION) == token
    assert only_picture((await wire(media, old))[0]) == ("image/png", raw)


async def test_failed_binding_does_not_put_a_copy_on_a_later_send(media):
    raw = _noise_png()
    with media._engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER no_copy BEFORE INSERT ON state_meta "
                             "WHEN NEW.key LIKE 'image_upload:%' BEGIN SELECT RAISE(ABORT, 'full'); END")
    token = await media.snapshot(raw, "image/png", session_id=SESSION)
    with media._engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT token FROM media_objects").scalars().all() == [token]
        conn.exec_driver_sql("DROP TRIGGER no_copy")
    assert await media.snapshot(raw, "image/png", session_id=SESSION) == token
    assert only_picture((await wire(media, ImageBlock("image/png", token)))[0]) == ("image/png", raw)
    assert not list(media._root.glob("*.webp"))


async def test_failed_copy_registration_rolls_back_and_locks_in_ordinary_fit(media):
    raw = _noise_png()
    token = await media.snapshot(raw, "image/png", session_id=SESSION)
    block = ImageBlock("image/png", token)
    with media._engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER no_copy BEFORE INSERT ON media_objects "
                             "WHEN NEW.content_type='image/webp' BEGIN SELECT RAISE(ABORT, 'full'); END")
    assert only_picture((await wire(media, block))[0]) == ("image/png", raw)
    with media._engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER no_copy")
    assert only_picture((await wire(media, block))[0]) == ("image/png", raw)
    copy, = media._root.glob("*.webp")
    old = time.time() - 2 * SWEEP_GRACE_S
    os.utime(copy, (old, old))
    assert media.sweep()[0] == 1 and not copy.exists()


async def test_damaged_copy_falls_back_but_never_bypasses_a_damaged_original(media):
    raw = _noise_png()
    block = ImageBlock("image/png", await media.snapshot(raw, "image/png", session_id=SESSION))
    assert only_picture((await wire(media, block))[0])[0] == "image/webp"
    copy, = media._root.glob("*.webp")
    saved = copy.read_bytes()
    copy.write_bytes(b"bad")
    assert only_picture((await wire(media, block))[0]) == ("image/png", raw)
    copy.write_bytes(saved)
    original, = media._root.glob("*.png")
    original.unlink()
    assert not list(_pictures((await wire(media, block))[0]))


@pytest.mark.parametrize("sample", [_apng, _png_16bit_rgb, _ui_png])
async def test_ineligible_or_already_smaller_png_keeps_existing_fit(media, sample):
    raw = sample()
    baseline = image_limits.fit_image(raw, "image/png")
    block = ImageBlock("image/png", await media.snapshot(raw, "image/png", session_id=SESSION))
    assert only_picture((await wire(media, block))[0]) == (baseline.mime_type, base64.b64decode(baseline.data))
    assert not list(media._root.glob("*.webp"))
