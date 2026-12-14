"""Disk-cached media derivatives: WebP image thumbnails and faststart video previews.

Derivatives are purely derived, evictable cache entries stored under
``<state_dir>/cache/media_derivatives`` (owner-private ``0o700``). Every entry
is keyed by the canonical source path, ``st_mtime_ns``, ``st_size``, and
variant parameters, published atomically via ``replace_snapshot``, and guarded
by a per-cache-key lock so concurrent browser requests never run duplicate
Pillow or ffmpeg work.

Both entry points degrade cleanly to ``None`` (caller serves the original
file) whenever a derivative cannot be produced, is animated, is below the
video size threshold, or is not strictly smaller than the original.
Deterministic skips are recorded in a bounded LRU negative cache keyed by the
same source-fingerprinted cache key so repeated Range / revalidation requests
do not re-run Pillow or ffmpeg, while mutating the file auto-invalidates.
"""

from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import queue
import shutil
import stat
import subprocess
import tempfile
import threading
import time

from PIL import Image, ImageOps, UnidentifiedImageError

from config import paths
from config.atomic_io import replace_snapshot
from core.live_database_files import require_non_database_file
from core.mobile_storage_boundary import is_mobile_private_path

logger = logging.getLogger(__name__)

ALLOWED_THUMB_WIDTHS: tuple[int, ...] = (320, 640, 800, 1280, 1600)
DEFAULT_THUMB_WIDTH = 800
WEBP_THUMB_QUALITY = 82
WEBP_THUMB_METHOD = 4

# Cap decoded pixels well below Pillow's ~89M default decompression-bomb warning
# threshold so a single hostile image cannot exhaust process memory.
MAX_THUMB_IMAGE_PIXELS = 50_000_000

# Videos at or below 4 MiB already start quickly without transcode overhead.
VIDEO_PREVIEW_MIN_SOURCE_BYTES = 4 * 1024 * 1024
VIDEO_PREVIEW_TIMEOUT_SECONDS = 90
# Maximum time an HTTP preview request waits inline for a cold transcode before
# falling back to streaming the original while warming continues in the background.
VIDEO_PREVIEW_INLINE_WAIT_SECONDS = 1.5

# Strictly allow only local file I/O and safe container demuxers so FFmpeg
# cannot be coerced into reading arbitrary paths via HLS/concat/network playlists.
FFMPEG_PROTOCOL_WHITELIST = "file"
FFMPEG_FORMAT_WHITELIST = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,avi,mpegts"
FFMPEG_SCALE_FILTER = "scale='trunc(min(1280,iw)/2)*2':-2"
FFMPEG_THREADS = "2"

# Bound concurrent FFmpeg transcodes and background warmup work so bursts cannot
# saturate CPU, memory, or threads.
MAX_CONCURRENT_FFMPEG_JOBS = 2
MAX_WARMUP_WORKERS = 2
MAX_WARMUP_PENDING = 64

# Inline-safe static image MIME types eligible for proactive thumbnail warmup.
# Active or script-bearing types (such as image/svg+xml and text/html) are excluded.
WARMUP_SAFE_IMAGE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/avif",
        "image/bmp",
        "image/x-icon",
        "image/heic",
        "image/heif",
    }
)

# Default bounded disk cache cap (512 MiB) and in-memory negative cache cap.
DEFAULT_MAX_CACHE_BYTES = 512 * 1024 * 1024
MAX_NEGATIVE_CACHE_ENTRIES = 512


@dataclass(frozen=True)
class DerivativeResult:
    """One materialized derivative file ready to stream to the browser."""

    path: Path
    content_type: str
    size_bytes: int
    etag: str


class UnsafeMediaSourceError(ValueError):
    """Raised when a canonical media source is missing, non-regular, or symlink-swapped."""


@dataclass
class _KeyLockEntry:
    lock: threading.Lock
    users: int = 0


@dataclass(frozen=True)
class _WarmupEntry:
    future: Future[DerivativeResult | None]
    started_at: float


class _DaemonWarmupPool:
    """Bounded pool of daemon worker threads returning standard ``Future`` objects.

    Unlike ``ThreadPoolExecutor``, daemon workers are never joined by CPython's
    ``threading._shutdown()`` hook before ``atexit``, so service stop/restart
    never blocks draining queued background transcodes.
    """

    def __init__(self, max_workers: int, *, thread_name_prefix: str) -> None:
        self._max_workers = max(1, int(max_workers))
        self._thread_name_prefix = thread_name_prefix
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[
            tuple[Future[DerivativeResult | None], Callable[[], DerivativeResult | None]] | None
        ] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._shutdown = False

    def submit(self, fn: Callable[[], DerivativeResult | None]) -> Future[DerivativeResult | None]:
        future: Future[DerivativeResult | None] = Future()
        with self._lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            self._queue.put((future, fn))
            if len(self._threads) < self._max_workers:
                idx = len(self._threads)
                worker = threading.Thread(
                    target=self._run_worker,
                    name=f"{self._thread_name_prefix}_{idx}",
                    daemon=True,
                )
                self._threads.append(worker)
                worker.start()
        return future

    def _run_worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = fn()
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = False) -> None:
        cancelled: list[Future[DerivativeResult | None]] = []
        with self._lock:
            self._shutdown = True
            if cancel_futures:
                while True:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is not None:
                        cancelled.append(item[0])
            threads = list(self._threads)
            for _ in threads:
                self._queue.put(None)
        # Cancel outside all locks so Future done callbacks cannot re-enter locks.
        for fut in cancelled:
            fut.cancel()
        if wait:
            current = threading.current_thread()
            for worker in threads:
                if worker is not current:
                    worker.join()


_KEY_LOCKS_GUARD = threading.Lock()
_KEY_LOCKS: dict[str, _KeyLockEntry] = {}
_EVICTION_LOCK = threading.Lock()
_PINNED_CACHE_FILES: dict[str, int] = {}
_FFMPEG_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_FFMPEG_JOBS)
_NEGATIVE_CACHE_LOCK = threading.Lock()
_NEGATIVE_CACHE: OrderedDict[str, None] = OrderedDict()
_WARMUP_LOCK = threading.Lock()
_WARMUP_EXECUTOR: _DaemonWarmupPool | None = None
_WARMUP_INFLIGHT: dict[tuple[str, str, bool], _WarmupEntry] = {}


def clamp_thumb_width(max_width: int) -> int:
    """Round ``max_width`` up to the nearest allowed width bucket (capped at 1600)."""
    for bucket in ALLOWED_THUMB_WIDTHS:
        if max_width <= bucket:
            return bucket
    return ALLOWED_THUMB_WIDTHS[-1]


def get_media_derivatives_cache_dir() -> Path:
    """Return the owner-private disk cache directory for media derivatives."""
    return paths.get_state_dir() / "cache" / "media_derivatives"


def _ensure_cache_dir(cache_dir: Path | None = None) -> Path:
    target_dir = cache_dir if cache_dir is not None else get_media_derivatives_cache_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            pass
    return target_dir


@contextmanager
def _cache_key_lock(cache_key: str):
    """Serialize generation for one cache key without leaking lock entries."""
    with _KEY_LOCKS_GUARD:
        entry = _KEY_LOCKS.get(cache_key)
        if entry is None:
            entry = _KeyLockEntry(lock=threading.Lock())
            _KEY_LOCKS[cache_key] = entry
        entry.users += 1
    entry.lock.acquire()
    try:
        yield
    finally:
        entry.lock.release()
        with _KEY_LOCKS_GUARD:
            entry.users -= 1
            if entry.users == 0:
                _KEY_LOCKS.pop(cache_key, None)


def _is_negatively_cached(cache_key: str) -> bool:
    with _NEGATIVE_CACHE_LOCK:
        if cache_key in _NEGATIVE_CACHE:
            _NEGATIVE_CACHE.move_to_end(cache_key)
            return True
        return False


def _record_negative_cache(cache_key: str) -> None:
    with _NEGATIVE_CACHE_LOCK:
        _NEGATIVE_CACHE[cache_key] = None
        _NEGATIVE_CACHE.move_to_end(cache_key)
        while len(_NEGATIVE_CACHE) > MAX_NEGATIVE_CACHE_ENTRIES:
            _NEGATIVE_CACHE.popitem(last=False)


def _format_etag(cache_key: str) -> str:
    return f'"{cache_key[:32]}"'


def _thumb_cache_key(canonical: str, st: os.stat_result, bucket: int) -> str:
    return hashlib.sha256(
        f"thumb:v1:{canonical}:{st.st_mtime_ns}:{st.st_size}:{bucket}".encode("utf-8")
    ).hexdigest()


def _video_preview_cache_key(canonical: str, st: os.stat_result) -> str:
    return hashlib.sha256(
        f"video-preview:v1:{canonical}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8")
    ).hexdigest()


def _get_warmup_executor_locked() -> _DaemonWarmupPool:
    global _WARMUP_EXECUTOR
    if _WARMUP_EXECUTOR is None:
        _WARMUP_EXECUTOR = _DaemonWarmupPool(
            max_workers=MAX_WARMUP_WORKERS,
            thread_name_prefix="media-derivative-warmup",
        )
    return _WARMUP_EXECUTOR


def shutdown_warmup_executor(*, wait: bool = True, cancel_futures: bool = False) -> None:
    """Shut down the lazy media-derivative warmup pool and clear in-flight tracking."""
    global _WARMUP_EXECUTOR
    with _WARMUP_LOCK:
        executor = _WARMUP_EXECUTOR
        _WARMUP_EXECUTOR = None
        inflight = [entry.future for entry in _WARMUP_INFLIGHT.values()] if cancel_futures else []
        _WARMUP_INFLIGHT.clear()
    # Cancel outside _WARMUP_LOCK because Future.cancel() invokes done callbacks synchronously.
    if cancel_futures:
        for fut in inflight:
            fut.cancel()
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=cancel_futures)


atexit.register(shutdown_warmup_executor, wait=False, cancel_futures=True)


def _submit_warmup_entry(
    inflight_key: tuple[str, str, bool],
    worker: Callable[[], DerivativeResult | None],
) -> _WarmupEntry | None:
    """Submit or join a deduplicated, bounded background warmup task."""
    with _WARMUP_LOCK:
        existing = _WARMUP_INFLIGHT.get(inflight_key)
        if existing is not None:
            return existing
        if len(_WARMUP_INFLIGHT) >= MAX_WARMUP_PENDING:
            logger.debug(
                "media_derivatives: warmup queue saturated (%d/%d); skipping %s",
                len(_WARMUP_INFLIGHT),
                MAX_WARMUP_PENDING,
                inflight_key[1][:12],
            )
            return None
        executor = _get_warmup_executor_locked()
        try:
            future: Future[DerivativeResult | None] = executor.submit(worker)
        except RuntimeError:
            return None
        entry = _WarmupEntry(future=future, started_at=time.monotonic())
        _WARMUP_INFLIGHT[inflight_key] = entry

    def _cleanup(_done: Future[DerivativeResult | None]) -> None:
        with _WARMUP_LOCK:
            current = _WARMUP_INFLIGHT.get(inflight_key)
            if current is not None and current.future is future:
                _WARMUP_INFLIGHT.pop(inflight_key, None)

    future.add_done_callback(_cleanup)
    return entry


def _touch_and_read_cached(target_path: Path, *, content_type: str, cache_key: str) -> DerivativeResult | None:
    try:
        st = target_path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return None
    try:
        os.utime(target_path, None)
    except OSError:
        pass
    return DerivativeResult(
        path=target_path,
        content_type=content_type,
        size_bytes=st.st_size,
        etag=_format_etag(cache_key),
    )


def _is_temp_cache_file(name: str) -> bool:
    return name.startswith(".") or name.endswith(".tmp")


def pin_and_stat_derivative(path: Path) -> tuple[os.stat_result, Callable[[], None]] | None:
    """Atomically stat and pin a cached derivative so LRU eviction cannot unlink it
    before an HTTP ``FileResponse`` opens and finishes streaming it.

    Returns ``(stat_result, release)`` or ``None`` if the file is gone/empty.
    ``release`` is idempotent and safe to call more than once.
    """
    with _EVICTION_LOCK:
        try:
            st = path.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return None
        name = path.name
        _PINNED_CACHE_FILES[name] = _PINNED_CACHE_FILES.get(name, 0) + 1

    released = False

    def _release() -> None:
        nonlocal released
        with _EVICTION_LOCK:
            if released:
                return
            released = True
            remaining = _PINNED_CACHE_FILES.get(name, 0) - 1
            if remaining <= 0:
                _PINNED_CACHE_FILES.pop(name, None)
            else:
                _PINNED_CACHE_FILES[name] = remaining

    return st, _release


def _evict_cache_if_needed(
    cache_dir: Path,
    *,
    keep_path: Path | None = None,
    max_bytes: int | None = None,
) -> None:
    """Enforce bounded LRU disk usage by removing oldest ``st_mtime_ns`` entries."""
    cap = DEFAULT_MAX_CACHE_BYTES if max_bytes is None else max(0, int(max_bytes))
    keep_name = keep_path.name if keep_path is not None else None
    with _EVICTION_LOCK:
        entries: list[tuple[int, str, int, Path]] = []
        total_bytes = 0
        try:
            with os.scandir(cache_dir) as it:
                for entry in it:
                    if _is_temp_cache_file(entry.name):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    total_bytes += st.st_size
                    entries.append((st.st_mtime_ns, entry.name, st.st_size, Path(entry.path)))
        except OSError:
            return

        if total_bytes <= cap:
            return

        entries.sort(key=lambda item: (item[0], item[1]))
        for _mtime_ns, name, size, path in entries:
            if total_bytes <= cap:
                break
            if (keep_name is not None and name == keep_name) or name in _PINNED_CACHE_FILES:
                continue
            try:
                path.unlink()
                total_bytes -= size
            except OSError:
                continue


def _resolve_regular_source(
    source_path: Path,
    *,
    require_canonical: bool = False,
) -> tuple[Path, str, os.stat_result] | None:
    path = Path(source_path)
    if is_mobile_private_path(path):
        if require_canonical:
            raise UnsafeMediaSourceError("source path is in private mobile storage")
        return None
    try:
        resolved = path.resolve(strict=True)
        if require_canonical and str(resolved) != str(path):
            raise UnsafeMediaSourceError("source path is no longer canonical")
        if is_mobile_private_path(resolved):
            if require_canonical:
                raise UnsafeMediaSourceError("source path is in private mobile storage")
            return None
        require_non_database_file(resolved)
        st = resolved.stat()
    except UnsafeMediaSourceError:
        raise
    except (OSError, ValueError) as exc:
        if require_canonical:
            raise UnsafeMediaSourceError("source path is no longer accessible") from exc
        return None
    if not stat.S_ISREG(st.st_mode):
        if require_canonical:
            raise UnsafeMediaSourceError("source path is not a regular file")
        return None
    if st.st_size <= 0:
        return None
    return resolved, str(resolved), st


def _verify_unchanged_source(
    source_path: Path,
    expected_st: os.stat_result,
    *,
    require_canonical: bool,
) -> bool:
    """Re-verify safety and file identity right before reading or transcoding."""
    fresh = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if fresh is None:
        return False
    _fresh_resolved, _fresh_canonical, fresh_st = fresh
    return (
        fresh_st.st_dev == expected_st.st_dev
        and fresh_st.st_ino == expected_st.st_ino
        and fresh_st.st_mtime_ns == expected_st.st_mtime_ns
        and fresh_st.st_size == expected_st.st_size
    )


def _effective_max_image_pixels() -> int:
    pillow_limit = Image.MAX_IMAGE_PIXELS
    if isinstance(pillow_limit, int) and pillow_limit > 0:
        return min(MAX_THUMB_IMAGE_PIXELS, pillow_limit)
    return MAX_THUMB_IMAGE_PIXELS


def _cleanup_path(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def get_or_create_image_thumbnail(
    source_path: Path,
    *,
    max_width: int = DEFAULT_THUMB_WIDTH,
    require_canonical: bool = False,
    cache_dir: Path | None = None,
) -> DerivativeResult | None:
    """Return a cached WebP thumbnail for ``source_path``, or ``None`` to serve original.

    Blocking: run off the event loop (e.g. ``asyncio.to_thread``).
    """
    source = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if source is None:
        return None
    resolved, canonical, st = source
    bucket = clamp_thumb_width(max_width)
    cache_key = _thumb_cache_key(canonical, st, bucket)

    if _is_negatively_cached(cache_key):
        return None

    try:
        resolved_cache_dir = _ensure_cache_dir(cache_dir)
    except OSError:
        logger.debug("media_derivatives: unable to initialize cache dir", exc_info=True)
        return None

    target_path = resolved_cache_dir / f"{cache_key}.webp"
    cached = _touch_and_read_cached(target_path, content_type="image/webp", cache_key=cache_key)
    if cached is not None:
        return cached

    with _cache_key_lock(cache_key):
        if _is_negatively_cached(cache_key):
            return None
        cached = _touch_and_read_cached(target_path, content_type="image/webp", cache_key=cache_key)
        if cached is not None:
            return cached
        if not _verify_unchanged_source(source_path, st, require_canonical=require_canonical):
            return None

        tmp_path: Path | None = None
        try:
            with Image.open(resolved) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or width * height > _effective_max_image_pixels():
                    _record_negative_cache(cache_key)
                    return None
                if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
                    _record_negative_cache(cache_key)
                    return None

                transposed = ImageOps.exif_transpose(img)
                converted: Image.Image | None = None
                try:
                    work = transposed
                    if work.mode not in ("RGB", "RGBA"):
                        converted = work.convert("RGBA" if work.has_transparency_data else "RGB")
                        work = converted
                    work.thumbnail((bucket, bucket), Image.Resampling.LANCZOS)

                    fd, raw_tmp = tempfile.mkstemp(
                        prefix=f".{cache_key}.",
                        suffix=".tmp.webp",
                        dir=str(resolved_cache_dir),
                    )
                    os.close(fd)
                    tmp_path = Path(raw_tmp)
                    work.save(
                        tmp_path,
                        format="WEBP",
                        quality=WEBP_THUMB_QUALITY,
                        method=WEBP_THUMB_METHOD,
                    )
                finally:
                    if converted is not None:
                        converted.close()
                    if transposed is not img:
                        transposed.close()

            deriv_size = tmp_path.stat().st_size
            if deriv_size <= 0 or deriv_size >= st.st_size:
                _record_negative_cache(cache_key)
                return None

            if os.name != "nt":
                os.chmod(tmp_path, 0o600)
            replace_snapshot(tmp_path, target_path)
            tmp_path = None
        except UnsafeMediaSourceError:
            raise
        except (Image.DecompressionBombError, UnidentifiedImageError, ValueError):
            _record_negative_cache(cache_key)
            logger.debug("media_derivatives: skipping image thumbnail for %s", canonical, exc_info=True)
            return None
        except OSError:
            logger.debug("media_derivatives: skipping image thumbnail for %s", canonical, exc_info=True)
            return None
        finally:
            _cleanup_path(tmp_path)

    _evict_cache_if_needed(resolved_cache_dir, keep_path=target_path)
    return DerivativeResult(
        path=target_path,
        content_type="image/webp",
        size_bytes=deriv_size,
        etag=_format_etag(cache_key),
    )


def get_or_create_video_preview(
    source_path: Path,
    *,
    require_canonical: bool = False,
    cache_dir: Path | None = None,
) -> DerivativeResult | None:
    """Return a cached faststart H.264/AAC MP4 preview, or ``None`` to serve original.

    Blocking: run off the event loop (e.g. ``asyncio.to_thread``).
    """
    source = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if source is None:
        return None
    _resolved, canonical, st = source
    if st.st_size <= VIDEO_PREVIEW_MIN_SOURCE_BYTES:
        return None

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None

    cache_key = _video_preview_cache_key(canonical, st)

    if _is_negatively_cached(cache_key):
        return None

    try:
        resolved_cache_dir = _ensure_cache_dir(cache_dir)
    except OSError:
        logger.debug("media_derivatives: unable to initialize cache dir", exc_info=True)
        return None

    target_path = resolved_cache_dir / f"{cache_key}.mp4"
    cached = _touch_and_read_cached(target_path, content_type="video/mp4", cache_key=cache_key)
    if cached is not None:
        return cached

    with _cache_key_lock(cache_key):
        if _is_negatively_cached(cache_key):
            return None
        cached = _touch_and_read_cached(target_path, content_type="video/mp4", cache_key=cache_key)
        if cached is not None:
            return cached

        tmp_path: Path | None = None
        try:
            with _FFMPEG_SEMAPHORE:
                if not _verify_unchanged_source(source_path, st, require_canonical=require_canonical):
                    return None
                fd, raw_tmp = tempfile.mkstemp(
                    prefix=f".{cache_key}.",
                    suffix=".tmp.mp4",
                    dir=str(resolved_cache_dir),
                )
                os.close(fd)
                tmp_path = Path(raw_tmp)

                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-protocol_whitelist",
                    FFMPEG_PROTOCOL_WHITELIST,
                    "-format_whitelist",
                    FFMPEG_FORMAT_WHITELIST,
                    "-y",
                    "-i",
                    canonical,
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "26",
                    "-maxrate",
                    "2200k",
                    "-bufsize",
                    "4400k",
                    "-threads",
                    FFMPEG_THREADS,
                    "-vf",
                    FFMPEG_SCALE_FILTER,
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-movflags",
                    "+faststart",
                    str(tmp_path),
                ]
                completed = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=VIDEO_PREVIEW_TIMEOUT_SECONDS,
                    check=False,
                )
            if completed.returncode != 0:
                _record_negative_cache(cache_key)
                logger.debug(
                    "media_derivatives: ffmpeg failed (rc=%s) for %s",
                    completed.returncode,
                    canonical,
                )
                return None

            deriv_size = tmp_path.stat().st_size
            if deriv_size <= 0 or deriv_size >= st.st_size:
                _record_negative_cache(cache_key)
                return None

            if os.name != "nt":
                os.chmod(tmp_path, 0o600)
            replace_snapshot(tmp_path, target_path)
            tmp_path = None
        except UnsafeMediaSourceError:
            raise
        except (subprocess.TimeoutExpired, OSError, ValueError):
            logger.debug("media_derivatives: skipping video preview for %s", canonical, exc_info=True)
            return None
        finally:
            _cleanup_path(tmp_path)

    _evict_cache_if_needed(resolved_cache_dir, keep_path=target_path)
    return DerivativeResult(
        path=target_path,
        content_type="video/mp4",
        size_bytes=deriv_size,
        etag=_format_etag(cache_key),
    )


def get_cached_video_preview(
    source_path: Path,
    *,
    require_canonical: bool = False,
) -> DerivativeResult | None:
    """Fast disk-cache-only lookup for a video preview (<1 ms, never spawns ffmpeg)."""
    source = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if source is None:
        return None
    _resolved, canonical, st = source
    if st.st_size <= VIDEO_PREVIEW_MIN_SOURCE_BYTES:
        return None

    cache_key = _video_preview_cache_key(canonical, st)
    if _is_negatively_cached(cache_key):
        return None

    target_path = get_media_derivatives_cache_dir() / f"{cache_key}.mp4"
    return _touch_and_read_cached(target_path, content_type="video/mp4", cache_key=cache_key)


def should_redirect_cold_video_preview(
    source_path: Path,
    *,
    require_canonical: bool = False,
) -> bool:
    """Whether a cold ``/preview`` fallback should redirect to the original media URL.

    Returns ``True`` when a video is eligible for background preview transcoding
    (so ``/preview`` may switch to the transcoded MP4 once warmup finishes).
    Redirecting the cold playback session to ``/api/media/<token>`` keeps every
    subsequent ``Range`` request on a single stable representation.
    """
    source = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if source is None:
        return False
    _resolved, canonical, st = source
    if st.st_size <= VIDEO_PREVIEW_MIN_SOURCE_BYTES:
        return False
    if not shutil.which("ffmpeg"):
        return False
    cache_key = _video_preview_cache_key(canonical, st)
    if _is_negatively_cached(cache_key):
        return False
    return True


def schedule_image_thumbnail_warmup(
    source_path: Path,
    *,
    max_width: int = DEFAULT_THUMB_WIDTH,
    require_canonical: bool = False,
) -> Future[DerivativeResult | None] | None:
    """Schedule a deduplicated background WebP thumbnail warmup for ``source_path``."""
    source = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if source is None:
        return None
    _resolved, canonical, st = source
    bucket = clamp_thumb_width(max_width)
    cache_key = _thumb_cache_key(canonical, st, bucket)

    if _is_negatively_cached(cache_key):
        return None

    cache_dir = get_media_derivatives_cache_dir()
    target_path = cache_dir / f"{cache_key}.webp"
    if _touch_and_read_cached(target_path, content_type="image/webp", cache_key=cache_key) is not None:
        return None

    path = Path(source_path)
    inflight_key = (str(cache_dir), cache_key, bool(require_canonical))
    entry = _submit_warmup_entry(
        inflight_key,
        lambda: get_or_create_image_thumbnail(
            path,
            max_width=bucket,
            require_canonical=require_canonical,
            cache_dir=cache_dir,
        ),
    )
    return entry.future if entry is not None else None


def _schedule_video_preview_warmup_entry(
    source_path: Path,
    *,
    require_canonical: bool = False,
) -> _WarmupEntry | None:
    source = _resolve_regular_source(source_path, require_canonical=require_canonical)
    if source is None:
        return None
    _resolved, canonical, st = source
    if st.st_size <= VIDEO_PREVIEW_MIN_SOURCE_BYTES:
        return None
    if not shutil.which("ffmpeg"):
        return None

    cache_key = _video_preview_cache_key(canonical, st)
    if _is_negatively_cached(cache_key):
        return None

    cache_dir = get_media_derivatives_cache_dir()
    target_path = cache_dir / f"{cache_key}.mp4"
    if _touch_and_read_cached(target_path, content_type="video/mp4", cache_key=cache_key) is not None:
        return None

    path = Path(source_path)
    inflight_key = (str(cache_dir), cache_key, bool(require_canonical))
    return _submit_warmup_entry(
        inflight_key,
        lambda: get_or_create_video_preview(
            path,
            require_canonical=require_canonical,
            cache_dir=cache_dir,
        ),
    )


def schedule_video_preview_warmup(
    source_path: Path,
    *,
    require_canonical: bool = False,
) -> Future[DerivativeResult | None] | None:
    """Schedule a deduplicated background faststart MP4 preview warmup for ``source_path``."""
    entry = _schedule_video_preview_warmup_entry(source_path, require_canonical=require_canonical)
    return entry.future if entry is not None else None


def schedule_media_derivative_warmup(
    source_path: Path,
    *,
    mime_type: str,
    max_width: int = DEFAULT_THUMB_WIDTH,
    require_canonical: bool = True,
) -> Future[DerivativeResult | None] | None:
    """Best-effort non-blocking warmup dispatcher for inline-safe image/video registrations."""
    mime_base = (mime_type or "").split(";", 1)[0].strip().lower()
    try:
        if mime_base in WARMUP_SAFE_IMAGE_MIME_TYPES:
            return schedule_image_thumbnail_warmup(
                source_path,
                max_width=max_width,
                require_canonical=require_canonical,
            )
        if mime_base.startswith("video/") and len(mime_base) > len("video/"):
            return schedule_video_preview_warmup(
                source_path,
                require_canonical=require_canonical,
            )
        return None
    except Exception:
        logger.debug("media_derivatives: skipping background warmup for %s", source_path, exc_info=True)
        return None


def get_or_warm_video_preview(
    source_path: Path,
    *,
    wait_seconds: float = VIDEO_PREVIEW_INLINE_WAIT_SECONDS,
    require_canonical: bool = False,
) -> DerivativeResult | None:
    """Return a cached video preview or wait briefly for a deduplicated background warmup.

    Fast path hits the disk cache in <1 ms without spawning ffmpeg. On a cold miss,
    schedules (or joins) a single background transcode and waits at most the remaining
    portion of ``wait_seconds`` since that warmup started. If the transcode exceeds
    the wait budget, the background job keeps running to populate the cache while this
    call returns ``None`` immediately.
    """
    cached = get_cached_video_preview(source_path, require_canonical=require_canonical)
    if cached is not None:
        return cached

    entry = _schedule_video_preview_warmup_entry(source_path, require_canonical=require_canonical)
    if entry is None:
        # Handle the narrow window where another worker finished populating the cache
        # between the initial fast-path lookup and scheduling.
        return get_cached_video_preview(source_path, require_canonical=require_canonical)

    budget = max(0.0, float(wait_seconds))
    elapsed = max(0.0, time.monotonic() - entry.started_at)
    remaining = max(0.0, budget - elapsed)
    if remaining <= 0.0 and not entry.future.done():
        return None

    try:
        return entry.future.result(timeout=remaining)
    except FuturesTimeoutError:
        return None
    except UnsafeMediaSourceError:
        raise
    except Exception:
        logger.debug("media_derivatives: background video preview failed for %s", source_path, exc_info=True)
        return None
