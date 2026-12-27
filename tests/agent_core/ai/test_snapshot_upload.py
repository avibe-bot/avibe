"""The persisted source is not the model rendition. Test at the actual outgoing wire."""
import base64
import io
import json
import os
import time

import pytest
from PIL import Image

from core.agent_core.ai import image_limits
from core.agent_core.ai.image_recovery import _pictures
from core.agent_core.messages import ImageBlock
from modules.agents.vibey.media import SWEEP_GRACE_S, MediaSnapshots
from tests.agent_core.ai.test_image_recovery import PROTOCOLS, media, run  # noqa: F401
from tests.agent_core.ai.test_lossless_webp import _apng, _noise_png, _png_16bit_rgb, _ui_png
from tests.agent_core.fakes import InMemoryTranscriptStore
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
    assert only_picture((await wire(fresh, block, protocol))[0]) == (mime, sent)


async def test_read_copy_keeps_downscale_note_alpha_and_profile_and_respects_refusals(media):
    with Image.open(io.BytesIO(_noise_png((2200, 96)))) as image:
        image.putalpha(129)
        out = io.BytesIO()
        image.save(out, "PNG", icc_profile=b"profile")
    raw = out.getvalue()
    token = await media.image_sink(SESSION)(raw, "image/png", "large.png")
    block = ImageBlock("image/png", token, "large.png")
    sent, repaired = await wire(media, block, errors=["Could not process image"])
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


async def test_failed_binding_rolls_back_both_registrations_then_keeps_original(media):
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
    copy, = media._root.glob("*.webp")
    old = time.time() - 2 * SWEEP_GRACE_S
    os.utime(copy, (old, old))
    assert media.sweep()[0] == 1 and not copy.exists()


async def test_damaged_copy_falls_back_but_never_bypasses_a_damaged_original(media):
    raw = _noise_png()
    block = ImageBlock("image/png", await media.snapshot(raw, "image/png", session_id=SESSION))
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
