"""JPEG transport encoding; the media snapshot and the coordinate system stay unchanged."""

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import threading
from types import SimpleNamespace

import pytest
from PIL import Image, ImageCms

from core.agent_core.ai import image_limits as limits


@pytest.fixture(autouse=True)
def cold_cache(monkeypatch):
    monkeypatch.setattr(limits, "_DOWNSCALES", limits._Downscales(limits.DOWNSCALE_CACHE_BYTES))


def _jpeg(size=(1600, 1440), *, mode="RGB", orientation=1, icc=b"", stereo=False):
    image = Image.new(mode, size, 12)
    image.paste(240, (0, 0, size[0] // 2, size[1]))
    exif = Image.Exif()
    exif[274] = orientation
    out = io.BytesIO()
    if stereo:
        image.save(out, "MPO", save_all=True, append_images=[Image.new(mode, size, 42)])
    else:
        image.save(out, "JPEG", quality=94, exif=exif, icc_profile=icc)
    return out.getvalue()


def test_rgb_jpeg_keeps_size_and_profile_and_encodes_once(monkeypatch):
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    raw = _jpeg(icc=icc)
    assert len(raw) >= 32768
    expected = io.BytesIO()
    with Image.open(io.BytesIO(raw)) as source:
        source.save(expected, "WEBP", quality=80, method=0, icc_profile=icc)
    sent = limits.fit_image(raw, "image/jpeg")
    assert sent.mime_type == "image/webp" and sent.note is None
    data = base64.b64decode(sent.data)
    assert data == expected.getvalue() and len(data) <= 0.9 * len(raw)
    with Image.open(io.BytesIO(data)) as decoded:
        assert decoded.size == (1600, 1440) and decoded.info["icc_profile"] == icc
    monkeypatch.setattr(Image.Image, "save", lambda *a, **kw: pytest.fail("encoded again"))
    assert limits.fit_image(raw, "image/jpeg", 0) == sent


@pytest.mark.parametrize("kind", ["small", "oriented", "gray", "cmyk", "stereo"])
def test_jpeg_passthrough(kind, monkeypatch):
    raw = _jpeg((200, 100) if kind == "small" else (2000, 1900),
                mode={"gray": "L", "cmyk": "CMYK"}.get(kind, "RGB"),
                orientation=6 if kind == "oriented" else 1, stereo=kind == "stereo")
    assert (len(raw) < 32768) == (kind == "small")
    monkeypatch.setattr(Image.Image, "save", lambda *a, **kw: pytest.fail("unnecessary encoding"))
    assert limits.fit_image(raw, "image/jpeg") == (base64.b64encode(raw).decode(), "image/jpeg", None)


def test_resized_jpeg_uses_upright_pixels_and_original_coordinate_note():
    sent = limits.fit_image(_jpeg((2400, 1200), orientation=6), "image/jpeg")
    assert sent.mime_type == "image/webp"
    assert sent.note == ("[Image: original 1200x2400, displayed at 1000x2000. "
                         "Multiply coordinates by 1.20 to map to original image.]")
    with Image.open(io.BytesIO(base64.b64decode(sent.data))) as decoded:
        assert decoded.size == (1000, 2000)
        assert decoded.getpixel((500, 200))[0] > decoded.getpixel((500, 1800))[0]


def test_resized_stereo_jpeg_still_sends_first_frame_with_warning():
    sent = limits.fit_image(_jpeg((2400, 1200), stereo=True), "image/jpeg")
    assert sent.mime_type == "image/jpeg" and sent.note.endswith("Only the first of its 2 frames is shown.]")


@pytest.mark.parametrize("resized", [False, True])
@pytest.mark.parametrize("extra", [0, 1, 100000, None], ids=["ten-percent", "below-ten-percent", "larger", "encoder-error"])
def test_savings_measured_against_the_jpeg_we_would_send(monkeypatch, resized, extra):
    raw = _jpeg((2560, 1920) if resized else (1600, 1440))
    baseline = raw
    if resized:
        with Image.open(io.BytesIO(raw)) as image:
            image.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, "JPEG", quality=90)
            baseline = out.getvalue()
        assert len(baseline) < len(raw)
    save = Image.Image.save
    attempts = []

    def encode(image, out, fmt, **kwargs):
        if fmt != "WEBP":
            return save(image, out, fmt, **kwargs)
        assert kwargs["method"] == 0 and kwargs["quality"] == 80
        attempts.append(fmt)
        if extra is None:
            raise OSError("codec unavailable")
        out.write(b"x" * (len(baseline) * 9 // 10 + extra))

    monkeypatch.setattr(Image.Image, "save", encode)
    sent = limits.fit_image(raw, "image/jpeg")
    assert attempts == ["WEBP"]
    if extra == 0:
        assert sent.mime_type == "image/webp"
    else:
        assert sent.mime_type == "image/jpeg" and base64.b64decode(sent.data) == baseline
    assert bool(sent.note) == resized
    assert limits.fit_image(raw, "image/jpeg") == sent
    assert attempts == ["WEBP"]


def test_timeout_wins_over_in_flight_jpeg_and_both_send_the_same_bytes(monkeypatch):
    raw = _jpeg()
    started, release = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return b"small candidate"

    monkeypatch.setattr(limits, "_jpeg_webp", blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(limits.fit_image, raw, "image/jpeg")
        try:
            assert started.wait(5)
            expired = pool.submit(limits.fit_image, raw, "image/jpeg", 0).result(timeout=3)
            assert not first.done()
        finally:
            release.set()
        assert expired == first.result() == limits.fit_image(raw, "image/jpeg")
    assert expired.mime_type == "image/jpeg" and base64.b64decode(expired.data) == raw


@pytest.mark.asyncio
async def test_one_request_budget_keeps_later_jpegs_verbatim_except_required_resize(monkeypatch):
    from core.agent_core.ai import _common
    from core.agent_core.cancel import CancelToken
    from core.agent_core.messages import ImageBlock, UserMessage

    images = {"a": _jpeg(), "b": _jpeg((1600, 1500)), "c": _jpeg((2400, 1200))}
    now = [1.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(_common, "time", clock)
    monkeypatch.setattr(limits, "time", clock)

    async def load(token):
        if token == "b":
            now[0] += 4.0
        return images[token], "image/jpeg"

    blocks = tuple(ImageBlock("image/jpeg", key, key + ".jpg") for key in images)
    sent = await _common.load_images((UserMessage(blocks),), SimpleNamespace(load=load), CancelToken())
    assert sent["a"].mime_type == "image/webp"
    assert base64.b64decode(sent["b"].data) == images["b"]
    assert sent["c"].mime_type == "image/jpeg" and sent["c"].note
    for key, raw in images.items():
        assert limits.fit_image(raw, "image/jpeg") == sent[key]
