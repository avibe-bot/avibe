"""Fit every image a request sends within the per-image size limit providers enforce.

A Session's images are sent again with every request, and Anthropic refuses any image with a side over 2000 px once
a request holds more than 20 images. An image accepted when it entered the context therefore made every later request
of its Session fail as soon as the 21st image arrived, and the Session could not recover.

Each image with a side over ``MAX_IMAGE_SIDE`` is sent downscaled to fit, in every request alike, so a history image's
bytes do not change from one request to the next and the provider's prompt cache keeps them. Its snapshot keeps the
original. A note after the image gives the model the original size and the coordinate scale, worded as Pi's ``read``
words it (``packages/coding-agent/src/utils/image-resize.ts``, MIT, Copyright (c) 2025 Mario Zechner). An image too
large to decode safely is left out, with a note in its place. Bytes Pillow cannot open are sent as they are. An
animation is fitted as its first frame, which is what the providers read of it, and the note says so.

Downscaled non-JPEG/non-WebP images and static within-limit PNGs at or above ``LOSSLESS_WEBP_MIN_BYTES`` are encoded
as lossless WebP when that meaningfully shrinks the payload, keeping pixel output identical while cutting request size.
Static RGB JPEGs can use WebP quality 80 at the same displayed size when it saves at least 10% over the JPEG.
Results are kept in memory, keyed by the original bytes, so a Session does not pay for encoding on every request.
Encoding runs one at a time, so memory peaks do not multiply across concurrent Sessions.
"""

from __future__ import annotations

import base64
import hashlib
import io
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import NamedTuple, Optional

from PIL import ExifTags, Image, ImageOps, UnidentifiedImageError

from core.media_types import registered_image_formats

#: The longest side an image is sent with: Anthropic's per-image limit for a request with more than 20 images, and
#: the resize default of Pi's ``read``. Providers scale larger images down before the model reads them in any case.
MAX_IMAGE_SIDE = 2000
#: The most pixels a downscale decodes: a peak of about 230 MB for an image with alpha (measured). A JPEG decodes at a
#: reduced scale first, so this counts its reduced pixels. A larger image is left out rather than risk the process's
#: memory; providers refuse a side over 8000 px anyway.
MAX_DECODE_PIXELS = 24_000_000
#: The memory the kept results may hold: their base64 text and notes, plus ``_ENTRY_OVERHEAD`` each.
DOWNSCALE_CACHE_BYTES = 64 * 1024 * 1024
DOWNSCALE_CACHE_IDLE_TTL_SECONDS = 900.0
#: Within-limit static PNGs smaller than this go out verbatim rather than paying lossless WebP encoding cost.
LOSSLESS_WEBP_MIN_BYTES = 32 * 1024
_ENTRY_OVERHEAD = 256

_LOSSY_QUALITY = 90
_LOSSLESS_WEBP_METHOD = 4
_LOSSLESS_WEBP_MAX_RATIO = 0.90
_LOSSLESS_WEBP_MODES = frozenset({"1", "L", "LA", "P", "PA", "RGB", "RGBA"})
_IMAGE_DECODE_ERRORS = (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError)


class LoadedImage(NamedTuple):
    """An image as a request sends it: base64 ``data`` (``None`` when it is left out), its type, and a ``note`` the
    request sends right after it."""

    data: Optional[str]
    mime_type: str
    note: Optional[str] = None


def fit_image(raw: bytes, mime_type: str, jpeg_deadline: float | None = None) -> LoadedImage:
    """``raw`` as a request sends it. Blocking: call it off the event loop."""

    try:
        image = Image.open(io.BytesIO(raw), formats=registered_image_formats())
    except Image.DecompressionBombError:
        return LoadedImage(None, mime_type, _omitted_note(None))
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError):
        return LoadedImage(_base64(raw), mime_type)
    with image:
        width, height = image.size
        if width <= MAX_IMAGE_SIDE and height <= MAX_IMAGE_SIDE:
            if mime_type == "image/jpeg" and len(raw) >= 32 * 1024 and _rgb_jpeg(image):
                return _fit_jpeg(image, raw, jpeg_deadline)
            if not _can_optimize_png(image, raw, mime_type):
                return LoadedImage(_base64(raw), mime_type)
            key = hashlib.sha256(raw).digest()
            hit, fitted = _DOWNSCALES.lookup(key)
            if hit:
                return fitted if fitted is not None else LoadedImage(_base64(raw), mime_type)
            with _DOWNSCALE_LOCK:
                hit, fitted = _DOWNSCALES.lookup(key)
                if hit:
                    return fitted if fitted is not None else LoadedImage(_base64(raw), mime_type)
                cacheable, fitted = _optimize_png(image, raw)
                if cacheable:
                    _DOWNSCALES.put(key, fitted)
            return fitted if fitted is not None else LoadedImage(_base64(raw), mime_type)
        key = hashlib.sha256(raw).digest()
        fitted = _DOWNSCALES.get(key)
        if fitted is not None:
            return fitted
        with _DOWNSCALE_LOCK:
            fitted = _DOWNSCALES.get(key)
            if fitted is not None:
                return fitted
            try:
                fitted = _downscale(image, jpeg_deadline)
            except _IMAGE_DECODE_ERRORS:
                fitted = None  # an image that does not decode cannot be sent at its size either: it is left out
            if fitted is None:
                fitted = LoadedImage(None, mime_type, _omitted_note((width, height)))
            _DOWNSCALES.put(key, fitted)
    return fitted


def png_upload(raw: bytes) -> tuple[bytes, str | None] | None:
    """Optional model-only rendition before the first send. Never replace fit_image's replay result."""
    if len(raw) < LOSSLESS_WEBP_MIN_BYTES:
        return None
    try:
        # Reading EXIF can decode the PNG. Keep that within the same peak-memory bound as fit_image.
        with _DOWNSCALE_LOCK, Image.open(io.BytesIO(raw), formats=("PNG",)) as source:
            if not _can_optimize_png(source, raw, "image/png", model_copy=True):
                return None
            if source.getexif().get(ExifTags.Base.Orientation) not in (None, 1):
                return None
        baseline = fit_image(raw, "image/png")
        if baseline.data is None:
            return None
        # Use exactly the pixels the existing provider fit chose, including its resize and alpha handling.
        with _DOWNSCALE_LOCK:
            fitted = base64.b64decode(baseline.data)
            with Image.open(io.BytesIO(fitted), formats=registered_image_formats(("PNG", "WEBP"))) as image:
                mode = "RGBA" if image.has_transparency_data else "RGB"
                with image.convert(mode) as pixels:
                    out = io.BytesIO()
                    pixels.save(out, "WEBP", quality=90, method=4, exact=True, icc_profile=_icc_profile(image) or b"")
        data = out.getvalue()
        if len(data) <= len(fitted) * 9 // 10:
            return data, baseline.note
    except (*_IMAGE_DECODE_ERRORS, KeyError):
        pass
    return None


def _can_optimize_png(image: Image.Image, raw: bytes, mime_type: str, *, model_copy: bool = False) -> bool:
    if mime_type != "image/png" or image.format != "PNG":
        return False
    if len(raw) < LOSSLESS_WEBP_MIN_BYTES:
        return False
    if getattr(image, "n_frames", 1) > 1:
        return False
    if image.mode not in _LOSSLESS_WEBP_MODES:
        return False
    width, height = image.size
    if width * height > MAX_DECODE_PIXELS:
        return False
    if _png_bit_depth(raw) == 16:
        # Some desktop screenshots are opaque RGBA16. Only a new lossy model copy may use
        # their 8-bit display pixels. Never claim a lossless fit for them or change old replay.
        return model_copy and image.mode == "RGBA" and image.getextrema()[3] == (255, 255)
    return True


def _png_bit_depth(raw: bytes) -> Optional[int]:
    if len(raw) >= 25 and raw[12:16] == b"IHDR":
        return raw[24]
    return None


def _optimize_png(image: Image.Image, raw: bytes) -> tuple[bool, Optional[LoadedImage]]:
    """Encode a within-limit static PNG as lossless WebP when it saves at least 10%.

    Returns ``(cacheable, loaded)``; ``loaded`` is ``None`` when the original PNG should be kept, and
    ``cacheable`` is ``False`` on encode/decode errors so transient failures are not cached.
    """

    try:
        orientation = image.getexif().get(ExifTags.Base.Orientation)
    except _IMAGE_DECODE_ERRORS:
        return False, None
    if orientation not in (None, 1):
        return True, None
    webp_bytes = _encode_lossless_webp(image, icc_profile=_icc_profile(image))
    if webp_bytes is None:
        return False, None
    if len(webp_bytes) <= int(len(raw) * _LOSSLESS_WEBP_MAX_RATIO):
        return True, LoadedImage(_base64(webp_bytes), "image/webp")
    return True, None


def _rgb_jpeg(image: Image.Image) -> bool:
    return image.format == "JPEG" and image.mode == "RGB" and getattr(image, "n_frames", 1) == 1


def _fit_jpeg(image: Image.Image, raw: bytes, deadline: float | None) -> LoadedImage:
    key = hashlib.sha256(raw).digest()
    hit, fitted = _DOWNSCALES.lookup(key)
    if not hit:
        wait = max(0.0, deadline - time.monotonic()) if deadline is not None else -1
        if not _DOWNSCALE_LOCK.acquire(timeout=wait):
            # A waiting request can commit passthrough even while the encoder is running.
            fitted = _DOWNSCALES.put(key, None)
        else:
            try:
                hit, fitted = _DOWNSCALES.lookup(key)
                if not hit:
                    data = _jpeg_webp(image, raw, deadline)
                    fitted = _DOWNSCALES.put(key, LoadedImage(_base64(data), "image/webp") if data else None)
            finally:
                _DOWNSCALE_LOCK.release()
    return fitted or LoadedImage(_base64(raw), "image/jpeg")


def _jpeg_webp(image: Image.Image, baseline: bytes, deadline: float | None) -> Optional[bytes]:
    if deadline is not None and time.monotonic() >= deadline:
        return None
    try:
        if image.getexif().get(ExifTags.Base.Orientation) not in (None, 1):
            return None
        out = io.BytesIO()
        image.save(out, "WEBP", quality=80, method=0, icc_profile=_icc_profile(image) or b"")
        data = out.getvalue()
        return data if len(data) <= len(baseline) * 9 // 10 else None
    except (*_IMAGE_DECODE_ERRORS, KeyError):
        return None


def _icc_profile(image: Image.Image) -> Optional[bytes]:
    raw_icc = image.info.get("icc_profile")
    return raw_icc if isinstance(raw_icc, bytes) and raw_icc else None


def _encode_lossless_webp(image: Image.Image, *, icc_profile: Optional[bytes] = None) -> Optional[bytes]:
    """Encode ``image`` as exact lossless WebP, or ``None`` if Pillow cannot encode it."""

    converted: Optional[Image.Image] = None
    try:
        if image.has_transparency_data:
            if image.mode != "RGBA":
                converted = image.convert("RGBA")
        elif image.mode != "RGB":
            converted = image.convert("RGB")
        target = converted if converted is not None else image
        out = io.BytesIO()
        kwargs: dict[str, object] = {
            "lossless": True,
            "method": _LOSSLESS_WEBP_METHOD,
            "exact": True,
        }
        if icc_profile:
            kwargs["icc_profile"] = icc_profile
        target.save(out, "WEBP", **kwargs)
        return out.getvalue()
    except _IMAGE_DECODE_ERRORS:
        return None
    finally:
        if converted is not None:
            converted.close()


def _downscale(image: Image.Image, jpeg_deadline: float | None = None) -> Optional[LoadedImage]:
    """Fit upright within ``MAX_IMAGE_SIDE``; return ``None`` above the safe decode limit.

    The image is reduced before anything else holds a full-size copy: a JPEG decodes at a reduced scale (``draft``),
    and orientation is applied to the reduced image in place."""

    source_format, frames = image.format, getattr(image, "n_frames", 1)
    try_webp = _rgb_jpeg(image)
    icc_profile = _icc_profile(image)
    width, height = image.size
    image.draft(None, (MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    if image.size[0] * image.size[1] > MAX_DECODE_PIXELS:
        return None
    if image.getexif().get(ExifTags.Base.Orientation) in (5, 6, 7, 8):
        width, height = height, width
    if image.mode not in ("L", "LA", "RGB", "RGBA") or (
        image.has_transparency_data and image.mode not in ("LA", "RGBA")
    ):
        image = image.convert("RGBA" if image.has_transparency_data else "RGB")
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
    ImageOps.exif_transpose(image, in_place=True)
    if source_format in ("JPEG", "MPO"):
        out = io.BytesIO()
        image.save(out, "JPEG", quality=_LOSSY_QUALITY)
        encoded, mime_type = out.getvalue(), "image/jpeg"
        if try_webp and (candidate := _jpeg_webp(image, encoded, jpeg_deadline)):
            encoded, mime_type = candidate, "image/webp"
    elif source_format == "WEBP":
        out = io.BytesIO()
        image.save(out, "WEBP", quality=_LOSSY_QUALITY)
        encoded, mime_type = out.getvalue(), "image/webp"
    else:
        png_out = io.BytesIO()
        if icc_profile is not None:
            image.save(png_out, "PNG", icc_profile=icc_profile)
        else:
            image.save(png_out, "PNG")
        png_bytes = png_out.getvalue()
        webp_bytes = _encode_lossless_webp(image, icc_profile=icc_profile)
        if webp_bytes is not None and len(webp_bytes) < len(png_bytes):
            encoded, mime_type = webp_bytes, "image/webp"
        else:
            encoded, mime_type = png_bytes, "image/png"
    shown_width, shown_height = image.size
    note = (
        f"[Image: original {width}x{height}, displayed at {shown_width}x{shown_height}. "
        f"Multiply coordinates by {width / shown_width:.2f} to map to original image.]"
    )
    if frames > 1:
        note = f"{note[:-1]} Only the first of its {frames} frames is shown.]"
    return LoadedImage(_base64(encoded), mime_type, note)


def _omitted_note(size: Optional[tuple[int, int]]) -> str:
    shown = f"{size[0]}x{size[1]} " if size else ""
    return f"[Image omitted: {shown}is too large to downscale to {MAX_IMAGE_SIDE}x{MAX_IMAGE_SIDE} for this request.]"


def _base64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class _Downscales:
    """The kept results, least recently used first, within ``budget`` bytes (``_entry_size``).

    A stored ``None`` marks a passthrough decision (keep original raw bytes) without caching the raw base64 payload.
    """

    def __init__(
        self,
        budget: int,
        *,
        ttl_seconds: float | None = DOWNSCALE_CACHE_IDLE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget = budget
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._items: OrderedDict[bytes, tuple[LoadedImage | None, float]] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def _evict_oldest(self) -> None:
        _, (value, _) = self._items.popitem(last=False)
        self._size -= _entry_size(value)

    def _prune_locked(self, now: float) -> None:
        if self._ttl_seconds is None:
            return
        # Sample the clock under the lock so LRU order is also expiry order.
        cutoff = now - self._ttl_seconds
        while self._items and next(iter(self._items.values()))[1] <= cutoff:
            self._evict_oldest()

    def prune_expired(self) -> int:
        with self._lock:
            before = len(self._items)
            self._prune_locked(self._clock())
            return before - len(self._items)

    def lookup(self, key: bytes) -> tuple[bool, Optional[LoadedImage]]:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            entry = self._items.get(key)
            if entry is None:
                return False, None
            value, _ = entry
            self._items[key] = (value, now)
            self._items.move_to_end(key)
            return True, value

    def get(self, key: bytes) -> Optional[LoadedImage]:
        _, value = self.lookup(key)
        return value

    def put(self, key: bytes, value: Optional[LoadedImage]) -> Optional[LoadedImage]:
        size = _entry_size(value)
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            if key in self._items:
                existing, _ = self._items[key]
                return existing
            if size > self._budget:
                return value
            self._items[key] = (value, now)
            self._size += size
            while self._size > self._budget:
                self._evict_oldest()
            return value


def _entry_size(value: Optional[LoadedImage]) -> int:
    if value is None:
        return _ENTRY_OVERHEAD
    return len(value.data or "") + len(value.note or "") + _ENTRY_OVERHEAD


_DOWNSCALES = _Downscales(DOWNSCALE_CACHE_BYTES)
_DOWNSCALE_LOCK = threading.Lock()


def prune_expired_downscales() -> int:
    """Release idle results even when no further image requests arrive."""
    return _DOWNSCALES.prune_expired()
