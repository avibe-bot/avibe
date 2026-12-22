"""Lossless WebP transcoding for context PNG images across all provider wire protocols."""

from __future__ import annotations

import base64
import hashlib
import io
import random
import struct
import weakref
import zlib
from typing import Any, Iterator

import pytest
from PIL import ExifTags, Image, ImageCms, ImageDraw

from core.agent_core.ai import image_limits
from core.agent_core.ai.image_limits import LOSSLESS_WEBP_MIN_BYTES, LoadedImage, fit_image
from core.agent_core.ai.provider import MediaLoader, ModelEndpoint, ModelRequest
from core.agent_core.messages import ImageBlock, TextBlock, UserMessage
from tests.agent_core.ai._wire import build_wire_request

_PROVIDERS = {
    "anthropic": "anthropic",
    "google": "google",
    "openai_chat": "openai",
    "openai_responses": "openai",
}


def _draw_ui_canvas(size: tuple[int, int], *, alpha: bool) -> Image.Image:
    width, height = size
    # Non-zero RGB under alpha=0 verifies exact lossless preservation of transparent pixels.
    background = (242, 245, 249, 0) if alpha else (242, 245, 249)
    image = Image.new("RGBA" if alpha else "RGB", size, background)
    draw = ImageDraw.Draw(image)
    fg = (255, 255, 255, 255) if alpha else (255, 255, 255)
    border = (209, 217, 226, 255) if alpha else (209, 217, 226)
    sidebar = (24, 32, 46, 255) if alpha else (24, 32, 46)
    ink = (28, 37, 54, 255) if alpha else (28, 37, 54)
    muted = (96, 112, 134, 255) if alpha else (96, 112, 134)

    draw.rounded_rectangle((12, 12, width - 12, height - 12), radius=16, fill=fg, outline=border, width=2)
    draw.rectangle((14, 14, 210, height - 14), fill=sidebar)

    # Subtle stepped gradient header bar + crisp UI cards and text rows.
    for x in range(210, width - 14, 4):
        shade = 236 + ((x - 210) * 18) // max(1, width - 224)
        color = (shade, shade + 1, min(255, shade + 4), 255) if alpha else (shade, shade + 1, min(255, shade + 4))
        draw.rectangle((x, 14, min(width - 14, x + 4), 68), fill=color)
    draw.text((232, 34), "Avibe Session Inspector - Context Media Optimization", fill=ink)

    for row in range(max(1, (height - 110) // 36)):
        y = 84 + row * 36
        if y + 28 >= height - 18:
            break
        card_fill = (248 - (row % 5) * 2, 250, 253, 255) if alpha else (248 - (row % 5) * 2, 250, 253)
        draw.rounded_rectangle((228, y, width - 28, y + 28), radius=6, fill=card_fill, outline=border)
        draw.text(
            (240, y + 8),
            f"Snapshot #{row:02d} | viewport {width}x{height} | delta -{42 + (row % 15)}.{row % 10}% | hash={row * 7919:06x} | ok",
            fill=ink if row % 2 == 0 else muted,
        )
        draw.text(
            (720, y + 8),
            f"session=ses{row:04d} turn={row * 3 + 1} tokens={1024 + row * 137} cache=hit",
            fill=muted if row % 2 == 0 else ink,
        )
        badge = (37, 99, 235, 220) if alpha else (37, 99, 235)
        draw.rounded_rectangle((width - 136, y + 5, width - 42, y + 23), radius=5, fill=badge)
        draw.text((width - 124, y + 8), f"step-{row:02d}", fill=fg)
    return image


def _ui_png(
    mode: str = "RGB",
    size: tuple[int, int] = (1280, 960),
    *,
    with_transparency: bool = False,
    icc_profile: bytes | None = None,
) -> bytes:
    canvas = _draw_ui_canvas(size, alpha=mode in ("RGBA", "LA") or with_transparency)
    save_kwargs: dict[str, Any] = {}
    if icc_profile is not None:
        save_kwargs["icc_profile"] = icc_profile
    if mode == "RGB":
        image = canvas.convert("RGB")
        if with_transparency:
            save_kwargs["transparency"] = (242, 245, 249)
    elif mode == "RGBA":
        image = canvas
    elif mode == "P":
        if with_transparency:
            image = canvas.quantize(colors=128)
        else:
            image = canvas.convert("RGB").quantize(colors=128)
    elif mode == "L":
        image = canvas.convert("L")
        if with_transparency:
            save_kwargs["transparency"] = 245
    elif mode == "LA":
        image = canvas.convert("LA")
    elif mode == "1":
        image = canvas.convert("L").convert("1")
        if with_transparency:
            save_kwargs["transparency"] = 0
    else:
        raise ValueError(f"unsupported mode {mode}")
    out = io.BytesIO()
    image.save(out, "PNG", **save_kwargs)
    return out.getvalue()


def _inject_png_chunk(png_bytes: bytes, chunk_type: bytes, data: bytes, *, before_idat: bool) -> bytes:
    chunk = (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )
    marker = b"IDAT" if before_idat else b"IEND"
    pos = png_bytes.index(marker) - 4
    return png_bytes[:pos] + chunk + png_bytes[pos:]


def _png_16bit_rgb(size: tuple[int, int] = (256, 256)) -> bytes:
    """Minimal valid 16-bit-per-channel RGB PNG (IHDR bit depth 16, color type 2)."""

    width, height = size
    rng = random.Random(20261215)
    scanlines = bytearray()
    row_bytes = width * 3 * 2
    for _ in range(height):
        scanlines.append(0)  # filter type 0 (None)
        scanlines.extend(rng.randbytes(row_bytes))

    def _chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 16, 2, 0, 0, 0)
    idat = zlib.compress(bytes(scanlines))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _noise_png(size: tuple[int, int] = (240, 240)) -> bytes:
    rng = random.Random(20261215)
    raw_pixels = rng.randbytes(size[0] * size[1] * 3)
    image = Image.frombytes("RGB", size, raw_pixels)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _apng(size: tuple[int, int] = (1280, 960)) -> bytes:
    frame1 = _draw_ui_canvas(size, alpha=True)
    frame2 = frame1.copy()
    ImageDraw.Draw(frame2).rectangle((240, 90, 540, 140), fill=(220, 38, 38, 255))
    out = io.BytesIO()
    frame1.save(out, "PNG", save_all=True, append_images=[frame2], duration=100, loop=0)
    return out.getvalue()


class _Loader(MediaLoader):
    def __init__(self, images: dict[str, tuple[bytes, str]]) -> None:
        self._images = images

    async def load(self, media_token: str) -> tuple[bytes, str]:
        return self._images[media_token]


def _request(protocol: str, images: dict[str, tuple[bytes, str]]) -> ModelRequest:
    blocks = [TextBlock("Inspect screenshot")]
    blocks += [ImageBlock(mime, token, f"{token}.png") for token, (_, mime) in images.items()]
    return ModelRequest(
        endpoint=ModelEndpoint(protocol, "https://model.test/v1", "model-x", "token", provider=_PROVIDERS[protocol]),
        system="system",
        messages=(UserMessage(tuple(blocks)),),
        tools=(),
        max_tokens=128,
        reasoning_effort=None,
        supports_images=True,
    )


def _wire_parts(value: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _wire_parts(item)
    elif isinstance(value, dict):
        kind = value.get("type")
        if kind in ("text", "input_text") and isinstance(value.get("text"), str):
            yield "text", value["text"]
        elif kind == "image" and isinstance(value.get("source"), dict):
            yield "image", (value["source"]["media_type"], base64.b64decode(value["source"]["data"]))
        elif kind in ("image_url", "input_image"):
            url = value["image_url"]["url"] if kind == "image_url" else value["image_url"]
            header, b64 = url.split(";base64,", 1)
            yield "image", (header.removeprefix("data:"), base64.b64decode(b64))
        elif "inlineData" in value and isinstance(value["inlineData"], dict):
            inline = value["inlineData"]
            yield "image", (inline["mimeType"], base64.b64decode(inline["data"]))
        elif "text" in value and isinstance(value["text"], str) and set(value) == {"text"}:
            yield "text", value["text"]
        else:
            for item in value.values():
                yield from _wire_parts(item)


async def _sent(protocol: str, images: dict[str, tuple[bytes, str]]) -> list[tuple[str, Any]]:
    wire = await build_wire_request(_request(protocol, images), gateway=False, media_loader=_Loader(images))
    body_key = {"openai_responses": "input", "google": "contents"}.get(protocol, "messages")
    return list(_wire_parts(wire.body[body_key]))


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", sorted(_PROVIDERS))
async def test_within_limit_ui_png_transcodes_to_lossless_webp_across_all_protocols(protocol: str) -> None:
    raw = _ui_png("RGB", size=(1280, 960))
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES

    parts = await _sent(protocol, {"ui": (raw, "image/png")})

    image_parts = [payload for kind, payload in parts if kind == "image"]
    text_parts = [payload for kind, payload in parts if kind == "text"]
    assert len(image_parts) == 1
    mime_type, sent_bytes = image_parts[0]
    assert mime_type == "image/webp"
    assert len(sent_bytes) <= int(len(raw) * 0.90)
    assert not any(text.startswith("[Image") for text in text_parts)

    with Image.open(io.BytesIO(raw)) as orig, Image.open(io.BytesIO(sent_bytes)) as decoded:
        assert decoded.format == "WEBP"
        assert decoded.size == orig.size
        assert orig.convert("RGBA").tobytes() == decoded.convert("RGBA").tobytes()


@pytest.mark.parametrize(
    ("mode", "with_transparency"),
    [
        pytest.param("RGB", False, id="rgb"),
        pytest.param("RGBA", False, id="rgba-alpha"),
        pytest.param("RGB", True, id="rgb-trns"),
        pytest.param("P", False, id="palette"),
        pytest.param("P", True, id="palette-trns"),
        pytest.param("L", False, id="grayscale"),
        pytest.param("L", True, id="grayscale-trns"),
        pytest.param("LA", False, id="grayscale-alpha"),
        pytest.param("1", False, id="1bit"),
        pytest.param("1", True, id="1bit-trns"),
    ],
)
def test_png_modes_round_trip_pixel_identical_in_lossless_webp(mode: str, with_transparency: bool) -> None:
    size = (1600, 1200) if mode in ("P", "1") else (1280, 960)
    raw = _ui_png(mode, size=size, with_transparency=with_transparency)
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES

    loaded = fit_image(raw, "image/png")

    assert loaded.mime_type == "image/webp"
    assert loaded.note is None
    assert loaded.data is not None
    sent_bytes = base64.b64decode(loaded.data)
    assert len(sent_bytes) <= int(len(raw) * 0.90)
    with Image.open(io.BytesIO(raw)) as orig, Image.open(io.BytesIO(sent_bytes)) as decoded:
        assert decoded.format == "WEBP"
        assert orig.convert("RGBA").tobytes() == decoded.convert("RGBA").tobytes()


@pytest.mark.parametrize(
    "size",
    [
        pytest.param((1280, 960), id="within-limit"),
        pytest.param((1400, 2800), id="downscaled"),
    ],
)
def test_png_lossless_webp_preserves_icc_profile(size: tuple[int, int]) -> None:
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    raw = _ui_png("RGB", size=size, icc_profile=icc)
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES

    loaded = fit_image(raw, "image/png")

    assert loaded.mime_type == "image/webp"
    assert loaded.data is not None
    with Image.open(io.BytesIO(base64.b64decode(loaded.data))) as decoded:
        assert decoded.format == "WEBP"
        assert decoded.info.get("icc_profile") == icc


def test_downscaled_png_uses_lossless_webp_and_keeps_coordinate_note() -> None:
    raw = _ui_png("RGBA", size=(1400, 2800))

    loaded = fit_image(raw, "image/png")

    assert loaded.mime_type == "image/webp"
    assert loaded.data is not None
    assert loaded.note == (
        "[Image: original 1400x2800, displayed at 1000x2000. Multiply coordinates by 1.40 to map to original image.]"
    )
    sent_bytes = base64.b64decode(loaded.data)
    with Image.open(io.BytesIO(sent_bytes)) as decoded:
        assert decoded.format == "WEBP"
        assert decoded.size == (1000, 2000)


def test_downscaled_png_keeps_png_when_lossless_webp_is_not_smaller(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = image_limits._Downscales(image_limits.DOWNSCALE_CACHE_BYTES)
    monkeypatch.setattr(image_limits, "_DOWNSCALES", cache)
    raw = _ui_png("RGB", size=(1200, 2400))
    monkeypatch.setattr(image_limits, "_encode_lossless_webp", lambda *_args, **_kwargs: b"x" * (1024 * 1024))

    loaded = fit_image(raw, "image/png")

    assert loaded.mime_type == "image/png"
    assert loaded.data is not None
    assert loaded.note == (
        "[Image: original 1200x2400, displayed at 1000x2000. Multiply coordinates by 1.20 to map to original image.]"
    )
    with Image.open(io.BytesIO(base64.b64decode(loaded.data))) as decoded:
        assert decoded.format == "PNG"
        assert decoded.size == (1000, 2000)


def test_small_png_below_threshold_stays_verbatim_png() -> None:
    out = io.BytesIO()
    Image.new("RGB", (640, 480), (40, 80, 120)).save(out, "PNG")
    raw = out.getvalue()
    assert len(raw) < LOSSLESS_WEBP_MIN_BYTES

    loaded = fit_image(raw, "image/png")

    assert loaded == LoadedImage(base64.b64encode(raw).decode("ascii"), "image/png", None)


def test_incompressible_noise_png_stays_verbatim_and_avoids_cache_bloat_and_reencode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = image_limits._Downscales(image_limits.DOWNSCALE_CACHE_BYTES)
    monkeypatch.setattr(image_limits, "_DOWNSCALES", cache)
    raw = _noise_png((240, 240))
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES

    encode_calls = 0
    real_encode = image_limits._encode_lossless_webp

    def counted_encode(image: Image.Image, *, icc_profile: bytes | None = None) -> bytes | None:
        nonlocal encode_calls
        encode_calls += 1
        return real_encode(image, icc_profile=icc_profile)

    monkeypatch.setattr(image_limits, "_encode_lossless_webp", counted_encode)

    first = fit_image(raw, "image/png")
    second = fit_image(raw, "image/png")

    expected = LoadedImage(base64.b64encode(raw).decode("ascii"), "image/png", None)
    assert first == expected
    assert second == expected
    assert encode_calls == 1
    assert cache._size == image_limits._ENTRY_OVERHEAD


def test_animated_png_within_limit_is_not_transcoded() -> None:
    raw = _apng((1280, 960))
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES
    with Image.open(io.BytesIO(raw)) as img:
        assert getattr(img, "n_frames", 1) == 2

    loaded = fit_image(raw, "image/png")

    assert loaded == LoadedImage(base64.b64encode(raw).decode("ascii"), "image/png", None)


def test_within_limit_png_over_max_decode_pixels_skips_transcode(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _ui_png("RGB", size=(1280, 960))
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES
    monkeypatch.setattr(image_limits, "MAX_DECODE_PIXELS", 1280 * 960 - 1)

    def fail_encode(*_args: Any, **_kwargs: Any) -> bytes | None:
        raise AssertionError("must not decode or encode images above MAX_DECODE_PIXELS")

    monkeypatch.setattr(image_limits, "_encode_lossless_webp", fail_encode)

    loaded = fit_image(raw, "image/png")

    assert loaded == LoadedImage(base64.b64encode(raw).decode("ascii"), "image/png", None)


def test_within_limit_png_with_exif_orientation_stays_verbatim() -> None:
    canvas = _draw_ui_canvas((1280, 960), alpha=False)
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6
    out = io.BytesIO()
    canvas.save(out, "PNG", exif=exif.tobytes())
    raw = out.getvalue()
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES

    loaded = fit_image(raw, "image/png")

    assert loaded == LoadedImage(base64.b64encode(raw).decode("ascii"), "image/png", None)


def test_within_limit_16bit_png_stays_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_encode(*_args: Any, **_kwargs: Any) -> bytes | None:
        raise AssertionError("16-bit PNG must bypass lossless WebP encoding")

    monkeypatch.setattr(image_limits, "_encode_lossless_webp", fail_encode)

    rng = random.Random(20261215)
    image = Image.frombytes("I;16", (256, 256), rng.randbytes(256 * 256 * 2))
    out = io.BytesIO()
    image.save(out, "PNG")
    raw_gray16 = out.getvalue()
    assert len(raw_gray16) >= LOSSLESS_WEBP_MIN_BYTES
    assert fit_image(raw_gray16, "image/png") == LoadedImage(
        base64.b64encode(raw_gray16).decode("ascii"), "image/png", None
    )

    raw_rgb16 = _png_16bit_rgb((160, 160))
    assert len(raw_rgb16) >= LOSSLESS_WEBP_MIN_BYTES
    assert fit_image(raw_rgb16, "image/png") == LoadedImage(
        base64.b64encode(raw_rgb16).decode("ascii"), "image/png", None
    )


@pytest.mark.parametrize("before_idat", [pytest.param(True, id="pre-idat"), pytest.param(False, id="post-idat")])
def test_malformed_exif_chunk_falls_back_cleanly(before_idat: bool) -> None:
    within_raw = _inject_png_chunk(_ui_png("RGB", size=(1280, 960)), b"eXIf", b"not-a-tiff-header", before_idat=before_idat)
    assert len(within_raw) >= LOSSLESS_WEBP_MIN_BYTES
    assert fit_image(within_raw, "image/png") == LoadedImage(
        base64.b64encode(within_raw).decode("ascii"), "image/png", None
    )

    oversized_raw = _inject_png_chunk(
        _ui_png("RGB", size=(1200, 2400)), b"eXIf", b"not-a-tiff-header", before_idat=before_idat
    )
    assert fit_image(oversized_raw, "image/png") == LoadedImage(
        None,
        "image/png",
        "[Image omitted: 1200x2400 is too large to downscale to 2000x2000 for this request.]",
    )


def test_idle_downscales_release_payloads_without_refreshing_fresh_entries() -> None:
    # LoadedImage is a tuple; observe its last reference through its payload.
    class Payload(str):
        pass

    now = 0.0
    cache = image_limits._Downscales(1024, ttl_seconds=10, clock=lambda: now)
    active = LoadedImage("kept", "image/webp", "note")
    cache.put(b"active", active)
    data = Payload("released")
    held = weakref.ref(data)
    cache.put(b"idle", LoadedImage(data, "image/webp"))
    del data
    now = 6.0
    assert cache.get(b"active") is active
    assert held() is not None
    now = 10.0
    assert cache.prune_expired() == 1
    assert held() is None
    assert cache._size == image_limits._ENTRY_OVERHEAD + 8
    now = 16.0  # The sweep at 10 did not extend the hit at 6.
    assert cache.lookup(b"active") == (False, None)
    assert cache._size == 0


def test_downscale_passthrough_expires_on_put_and_lookup() -> None:
    now = 0.0
    cache = image_limits._Downscales(1024, clock=lambda: now)
    cache.put(b"png", None)
    now = 899.0
    assert cache.lookup(b"png") == (True, None)
    now += 900.0
    cache.put(b"next", None)
    assert cache._size == image_limits._ENTRY_OVERHEAD
    assert cache.lookup(b"png") == (False, None)
    now += 900.0
    assert cache.lookup(b"next") == (False, None)
    assert cache._size == 0


def test_cache_hit_returns_identical_bytes_without_reencoding(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = image_limits._Downscales(image_limits.DOWNSCALE_CACHE_BYTES)
    monkeypatch.setattr(image_limits, "_DOWNSCALES", cache)
    raw = _ui_png("RGB", size=(1280, 960))
    assert len(raw) >= LOSSLESS_WEBP_MIN_BYTES

    encode_calls = 0
    real_encode = image_limits._encode_lossless_webp

    def counted_encode(image: Image.Image, *, icc_profile: bytes | None = None) -> bytes | None:
        nonlocal encode_calls
        encode_calls += 1
        return real_encode(image, icc_profile=icc_profile)

    monkeypatch.setattr(image_limits, "_encode_lossless_webp", counted_encode)

    first = fit_image(raw, "image/png")
    second = fit_image(raw, "image/png")

    assert encode_calls == 1
    assert first.mime_type == "image/webp"
    assert first == second
    assert cache.get(hashlib.sha256(raw).digest()) == first


def test_webp_encode_failure_falls_back_cleanly_to_png(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = image_limits._Downscales(image_limits.DOWNSCALE_CACHE_BYTES)
    monkeypatch.setattr(image_limits, "_DOWNSCALES", cache)
    within_raw = _ui_png("RGB", size=(1280, 960))
    oversized_raw = _ui_png("RGB", size=(1200, 2400))
    assert len(within_raw) >= LOSSLESS_WEBP_MIN_BYTES

    real_save = Image.Image.save

    def failing_webp_save(self: Image.Image, fp: Any, format: str | None = None, **params: Any) -> None:
        if format == "WEBP":
            raise OSError("simulated webp encoder failure")
        real_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", failing_webp_save)

    within_loaded = fit_image(within_raw, "image/png")
    oversized_loaded = fit_image(oversized_raw, "image/png")

    assert within_loaded == LoadedImage(base64.b64encode(within_raw).decode("ascii"), "image/png", None)
    assert oversized_loaded.mime_type == "image/png"
    assert oversized_loaded.data is not None
    assert oversized_loaded.note == (
        "[Image: original 1200x2400, displayed at 1000x2000. Multiply coordinates by 1.20 to map to original image.]"
    )
    with Image.open(io.BytesIO(base64.b64decode(oversized_loaded.data))) as decoded:
        assert decoded.format == "PNG"
        assert decoded.size == (1000, 2000)
