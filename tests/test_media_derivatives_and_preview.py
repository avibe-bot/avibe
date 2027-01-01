"""Tests for disk-cached media derivatives and /api/media/{token}/{thumb,preview} routes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from PIL import Image, UnidentifiedImageError
import psutil
import pytest

from core import media_derivatives, workbench_media
from storage import media_service, settings_service
from storage.db import create_sqlite_engine
from storage.models import agent_sessions, media_objects
from tests.ui_server_test_helpers import _save_config, csrf_headers


@pytest.fixture(autouse=True)
def _clear_negative_cache():
    media_derivatives.shutdown_warmup_executor(wait=True)
    with media_derivatives._NEGATIVE_CACHE_LOCK:
        media_derivatives._NEGATIVE_CACHE.clear()
    yield
    media_derivatives.shutdown_warmup_executor(wait=True)
    with media_derivatives._NEGATIVE_CACHE_LOCK:
        media_derivatives._NEGATIVE_CACHE.clear()


def _seed_scope_and_session(conn, session_id: str = "sess_media") -> str:
    now = "2026-01-01T00:00:00Z"
    scope_id = settings_service.upsert_scope(
        conn,
        platform="avibe",
        scope_type="project",
        native_id="proj-media",
        now=now,
        supports_threads=False,
    )
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_backend="claude",
            agent_variant="default",
            session_anchor="anchor",
            native_session_id="native",
            status="active",
            metadata_json="{}",
            created_at=now,
            updated_at=now,
        )
    )
    return scope_id


def _make_large_png(path: Path, size: tuple[int, int] = (1600, 1200)) -> Path:
    """Write an incompressible photographic-style PNG that shrinks substantially as WebP."""
    w, h = size
    raw = random.Random(42).randbytes(w * h * 3)
    img = Image.frombytes("RGB", (w, h), raw)
    img.save(path, format="PNG")
    return path


def _make_animated_gif(path: Path) -> Path:
    frame1 = Image.new("RGB", (64, 64), (255, 0, 0))
    frame2 = Image.new("RGB", (64, 64), (0, 0, 255))
    frame1.save(path, format="GIF", save_all=True, append_images=[frame2], duration=100, loop=0)
    return path


def _setup_media_app(tmp_path: Path, monkeypatch, sqlite_schema_db_factory):
    from vibe import ui_server

    avibe_home = tmp_path / "avibe_home"
    monkeypatch.setenv("AVIBE_HOME", str(avibe_home))
    _save_config(tmp_path)
    db = tmp_path / "vibe.sqlite"
    sqlite_schema_db_factory(db)
    engine = create_sqlite_engine(db)
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)
    return ui_server, engine, avibe_home


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (-100, 320),
        (0, 320),
        (200, 320),
        (320, 320),
        (321, 640),
        (640, 640),
        (750, 800),
        (800, 800),
        (900, 1280),
        (1280, 1280),
        (1400, 1600),
        (1600, 1600),
        (9999, 1600),
    ],
)
def test_clamp_thumb_width_rounds_up_to_allowlist(requested: int, expected: int):
    assert media_derivatives.clamp_thumb_width(requested) == expected


def test_image_thumbnail_generation_caching_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    src = _make_large_png(tmp_path / "shot.png", (1200, 900))

    result = media_derivatives.get_or_create_image_thumbnail(src, max_width=700)
    assert result is not None
    assert result.content_type == "image/webp"
    assert result.path.exists()
    assert result.size_bytes < src.stat().st_size
    assert result.etag.startswith('"') and result.etag.endswith('"')

    with Image.open(result.path) as thumb:
        assert thumb.format == "WEBP"
        # 700 rounds up to 800 bucket -> width <= 800, height preserves 4:3 aspect.
        assert thumb.size == (800, 600)

    if os.name != "nt":
        cache_dir = media_derivatives.get_media_derivatives_cache_dir()
        assert (cache_dir.stat().st_mode & 0o777) == 0o700
        assert (result.path.stat().st_mode & 0o777) == 0o600

    # Cache hit touches mtime without invoking Pillow again.
    old_time = time.time() - 3600
    os.utime(result.path, (old_time, old_time))
    before_mtime = result.path.stat().st_mtime

    def _fail_open(*_args, **_kwargs):
        raise AssertionError("cache hit must not reopen source image")

    monkeypatch.setattr(media_derivatives.Image, "open", _fail_open)
    hit = media_derivatives.get_or_create_image_thumbnail(src, max_width=700)
    assert hit is not None
    assert hit.path == result.path
    assert hit.etag == result.etag
    assert result.path.stat().st_mtime > before_mtime


def test_image_thumbnail_skips_animated_gif_tiny_files_and_decompression_bombs(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))

    # Animated GIF -> None (caller serves original).
    gif = _make_animated_gif(tmp_path / "anim.gif")
    assert media_derivatives.get_or_create_image_thumbnail(gif, max_width=800) is None

    # Tiny already-compressed WebP -> output is not strictly smaller -> None.
    tiny = tmp_path / "tiny.webp"
    Image.new("RGB", (4, 4), (10, 20, 30)).save(tiny, format="WEBP", quality=50)
    assert media_derivatives.get_or_create_image_thumbnail(tiny, max_width=800) is None

    # Decompression bomb guard -> pixel count above cap returns None without decoding.
    big = _make_large_png(tmp_path / "guarded.png", (64, 64))
    monkeypatch.setattr(media_derivatives, "MAX_THUMB_IMAGE_PIXELS", 1000)
    assert media_derivatives.get_or_create_image_thumbnail(big, max_width=800) is None


def test_video_preview_small_skip_missing_ffmpeg_and_failure_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))

    small = tmp_path / "small.mp4"
    small.write_bytes(b"\x00" * 1024)
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    assert media_derivatives.get_or_create_video_preview(small) is None

    # Large file (> 4 MiB) when ffmpeg is missing.
    large = tmp_path / "large.mp4"
    large.write_bytes(b"v" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: None)
    assert media_derivatives.get_or_create_video_preview(large) is None

    # Failed ffmpeg cleans up its temp file and returns None.
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    def _failing_run(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(b"partial-output")
        return subprocess.CompletedProcess(cmd, returncode=1, stdout=b"", stderr=b"encode error")

    monkeypatch.setattr(media_derivatives.subprocess, "run", _failing_run)
    assert media_derivatives.get_or_create_video_preview(large) is None
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()
    assert list(cache_dir.iterdir()) == []

    # Timeout on a fresh file cleans up its temp file and returns None without
    # populating the negative cache.
    timed_out = tmp_path / "timed_out.mp4"
    timed_out.write_bytes(b"t" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024))

    def _timeout_run(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(b"partial-timeout")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=90)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _timeout_run)
    assert media_derivatives.get_or_create_video_preview(timed_out) is None
    assert list(cache_dir.iterdir()) == []


def test_video_preview_transcode_and_concurrent_lock_dedupe(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    large = tmp_path / "demo.mp4"
    large.write_bytes(b"A" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 4096))

    calls: list[list[str]] = []
    started = threading.Event()
    release = threading.Event()

    def _fake_ffmpeg(cmd, **kwargs):
        assert kwargs.get("timeout") == media_derivatives.VIDEO_PREVIEW_TIMEOUT_SECONDS
        assert kwargs.get("stdin") is subprocess.DEVNULL
        assert kwargs.get("stdout") is subprocess.DEVNULL
        assert kwargs.get("stderr") is subprocess.DEVNULL
        calls.append(list(cmd))
        started.set()
        release.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"ftypmp42moov-faststart-preview")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=None, stderr=None)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _fake_ffmpeg)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(media_derivatives.get_or_create_video_preview, large) for _ in range(4)]
        assert started.wait(timeout=5)
        time.sleep(0.05)
        release.set()
        results = [f.result(timeout=5) for f in futures]

    assert len(calls) == 1
    cmd = calls[0]
    input_idx = cmd.index("-i")
    assert cmd.index("-nostdin") < input_idx
    proto_idx = cmd.index("-protocol_whitelist")
    assert proto_idx < input_idx and cmd[proto_idx + 1] == "file"
    fmt_idx = cmd.index("-format_whitelist")
    assert fmt_idx < input_idx and cmd[fmt_idx + 1] == media_derivatives.FFMPEG_FORMAT_WHITELIST
    assert "-movflags" in cmd and "+faststart" in cmd
    assert "-c:v" in cmd and "libx264" in cmd
    assert "-vf" in cmd and media_derivatives.FFMPEG_SCALE_FILTER in cmd
    assert "-threads" in cmd and media_derivatives.FFMPEG_THREADS in cmd
    assert "-pix_fmt" in cmd and "yuv420p" in cmd
    assert "-c:a" in cmd and "aac" in cmd
    assert all(r is not None for r in results)
    paths = {r.path for r in results if r is not None}
    etags = {r.etag for r in results if r is not None}
    assert len(paths) == 1
    assert len(etags) == 1
    assert next(iter(paths)).read_bytes() == b"ftypmp42moov-faststart-preview"


def test_negative_cache_skips_repeat_work_and_invalidates_on_file_change(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    # 1. Non-timeout ffmpeg failure is negatively cached until the file changes.
    bad_video = tmp_path / "corrupt.mp4"
    bad_video.write_bytes(b"B" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))
    run_count = 0

    def _fail_once(cmd, **_kwargs):
        nonlocal run_count
        run_count += 1
        return subprocess.CompletedProcess(cmd, returncode=1)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _fail_once)
    assert media_derivatives.get_or_create_video_preview(bad_video) is None
    assert media_derivatives.get_or_create_video_preview(bad_video) is None
    assert run_count == 1

    # Mutating the file changes (st_mtime_ns, st_size), invalidating the negative entry.
    bad_video.write_bytes(b"C" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 4096))

    def _succeed(cmd, **_kwargs):
        nonlocal run_count
        run_count += 1
        Path(cmd[-1]).write_bytes(b"smaller-preview")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _succeed)
    recovered = media_derivatives.get_or_create_video_preview(bad_video)
    assert recovered is not None
    assert run_count == 2

    # 2. Output >= original size is negatively cached so Range/revalidation requests skip ffmpeg.
    incompressible = tmp_path / "already_small.mp4"
    orig_bytes = b"D" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024)
    incompressible.write_bytes(orig_bytes)
    oversized_runs = 0

    def _oversized(cmd, **_kwargs):
        nonlocal oversized_runs
        oversized_runs += 1
        Path(cmd[-1]).write_bytes(orig_bytes + b"extra")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _oversized)
    assert media_derivatives.get_or_create_video_preview(incompressible) is None
    assert media_derivatives.get_or_create_video_preview(incompressible) is None
    assert oversized_runs == 1

    # 3. TimeoutExpired is transient and MUST NOT be negatively cached.
    slow_video = tmp_path / "slow.mp4"
    slow_video.write_bytes(b"E" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024))
    timeout_runs = 0

    def _timeout_then_ok(cmd, **_kwargs):
        nonlocal timeout_runs
        timeout_runs += 1
        if timeout_runs == 1:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=90)
        Path(cmd[-1]).write_bytes(b"recovered-after-timeout")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _timeout_then_ok)
    assert media_derivatives.get_or_create_video_preview(slow_video) is None
    after_timeout = media_derivatives.get_or_create_video_preview(slow_video)
    assert after_timeout is not None
    assert timeout_runs == 2

    # 4. Deterministic image skip (tiny WebP not smaller than original) is negatively cached.
    tiny = tmp_path / "tiny_neg.webp"
    Image.new("RGB", (4, 4), (10, 20, 30)).save(tiny, format="WEBP", quality=50)
    assert media_derivatives.get_or_create_image_thumbnail(tiny, max_width=800) is None

    def _fail_open(*_a, **_kw):
        raise AssertionError("negatively cached image must not reopen with Pillow")

    monkeypatch.setattr(media_derivatives.Image, "open", _fail_open)
    assert media_derivatives.get_or_create_image_thumbnail(tiny, max_width=800) is None


def test_require_canonical_rejects_symlink_source(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    real_img = _make_large_png(tmp_path / "real.png", (640, 480))
    link_img = tmp_path / "link.png"
    link_img.symlink_to(real_img)
    with pytest.raises(media_derivatives.UnsafeMediaSourceError):
        media_derivatives.get_or_create_image_thumbnail(link_img, max_width=320, require_canonical=True)

    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    real_vid = tmp_path / "real.mp4"
    real_vid.write_bytes(b"V" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024))
    link_vid = tmp_path / "link.mp4"
    link_vid.symlink_to(real_vid)
    with pytest.raises(media_derivatives.UnsafeMediaSourceError):
        media_derivatives.get_or_create_video_preview(link_vid, require_canonical=True)


def test_lru_eviction_skips_pinned_derivative_until_released(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    cache_dir = media_derivatives._ensure_cache_dir()

    pinned_file = cache_dir / "pinned.webp"
    newest_file = cache_dir / "newest.webp"
    pinned_file.write_bytes(b"p" * 150)
    newest_file.write_bytes(b"n" * 150)

    now = time.time()
    os.utime(pinned_file, (now - 300, now - 300))
    os.utime(newest_file, (now - 10, now - 10))

    pinned = media_derivatives.pin_and_stat_derivative(pinned_file)
    assert pinned is not None
    _st, release = pinned

    # While pinned, LRU eviction must not unlink pinned_file even when over cap.
    media_derivatives._evict_cache_if_needed(cache_dir, keep_path=newest_file, max_bytes=160)
    assert pinned_file.exists()
    assert newest_file.exists()

    # Once released, LRU eviction reclaims pinned_file cleanly.
    release()
    release()  # idempotent
    media_derivatives._evict_cache_if_needed(cache_dir, keep_path=newest_file, max_bytes=160)
    assert not pinned_file.exists()
    assert newest_file.exists()


def test_routes_fail_closed_when_source_swapped_to_symlink_after_auth(
    tmp_path, monkeypatch, sqlite_schema_db_factory
):
    from vibe import ui_media_preview_routes

    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    secret = tmp_path / "outside_secret.txt"
    secret.write_text("TOP_SECRET_DATA", encoding="utf-8")

    img_path = _make_large_png(tmp_path / "race_img.png", (640, 480))
    vid_path = tmp_path / "race_vid.mp4"
    vid_path.write_bytes(b"V" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024))
    small_vid = tmp_path / "small_race.mp4"
    small_vid.write_bytes(b"small-video")

    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        img_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            source="agent_reply",
            local_path=str(img_path.resolve()),
            file_name="race_img.png",
            content_type="image/png",
        )
        vid_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            source="agent_reply",
            local_path=str(vid_path.resolve()),
            file_name="race_vid.mp4",
            content_type="video/mp4",
        )
        small_vid_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            source="agent_reply",
            local_path=str(small_vid.resolve()),
            file_name="small_race.mp4",
            content_type="video/mp4",
        )

    orig_thumb = ui_media_preview_routes.get_or_create_image_thumbnail
    orig_preview = ui_media_preview_routes.get_or_warm_video_preview

    def _swap_before_thumb(path: Path, **kwargs):
        path.unlink()
        path.symlink_to(secret)
        return orig_thumb(path, **kwargs)

    def _swap_before_preview(path: Path, **kwargs):
        path.unlink()
        path.symlink_to(secret)
        return orig_preview(path, **kwargs)

    monkeypatch.setattr(ui_media_preview_routes, "get_or_create_image_thumbnail", _swap_before_thumb)
    monkeypatch.setattr(ui_media_preview_routes, "get_or_warm_video_preview", _swap_before_preview)

    client = ui_server.app.test_client()

    # 1. Image symlink swap during generation fails closed with 404 (never falls back to secret).
    r_img = client.get(f"/api/media/{img_tok}/thumb?w=800")
    assert r_img.status_code == 404
    assert b"TOP_SECRET_DATA" not in r_img.content

    # 2. Large video symlink swap during generation fails closed with 404.
    r_vid = client.get(f"/api/media/{vid_tok}/preview")
    assert r_vid.status_code == 404
    assert b"TOP_SECRET_DATA" not in r_vid.content

    # 3. Small video (skips ffmpeg) swapped to symlink before fallback fails closed with 404.
    r_small = client.get(f"/api/media/{small_vid_tok}/preview")
    assert r_small.status_code == 404
    assert b"TOP_SECRET_DATA" not in r_small.content
    engine.dispose()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_ffmpeg_rejects_hls_m3u8_local_file_playlist(tmp_path, monkeypatch):
    """P0 regression: FFmpeg must not follow HLS/concat playlists to arbitrary local files."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin is not None

    secret_mp4 = tmp_path / "outside_secret.mp4"
    gen = subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=0.4:size=320x240:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(secret_mp4),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert gen.returncode == 0, gen.stderr

    # Craft a >4 MiB HLS playlist referencing the real local MP4.
    padding = ("#" + "A" * 1023 + "\n") * 4200
    playlist = tmp_path / "fake.m3u8"
    playlist.write_text(
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        f"{padding}"
        "#EXTINF:1.0,\n"
        f"{secret_mp4.resolve()}\n"
        "#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    assert playlist.stat().st_size > media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES

    result = media_derivatives.get_or_create_video_preview(playlist)
    assert result is None
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()
    assert list(cache_dir.iterdir()) == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_ffmpeg_transcodes_odd_width_video_with_faststart(tmp_path, monkeypatch):
    """P1 regression: real FFmpeg parses escaped scale filter on odd-width inputs and emits faststart MP4."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives, "VIDEO_PREVIEW_MIN_SOURCE_BYTES", 1)
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin is not None

    # Use rawvideo-in-mkv or lossless mjpeg/x264 odd-width (641x360) source so preview is strictly smaller.
    src_video = tmp_path / "odd_width.mkv"
    gen = subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=duration=1.0:size=641x360:rate=15",
            "-c:v",
            "ffv1",
            "-y",
            str(src_video),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert gen.returncode == 0, gen.stderr

    result = media_derivatives.get_or_create_video_preview(src_video)
    assert result is not None
    assert result.content_type == "video/mp4"
    assert result.path.exists()
    assert 0 < result.size_bytes < src_video.stat().st_size

    mp4_bytes = result.path.read_bytes()
    moov_pos = mp4_bytes.find(b"moov")
    mdat_pos = mp4_bytes.find(b"mdat")
    assert moov_pos != -1 and mdat_pos != -1
    assert moov_pos < mdat_pos, "faststart preview must place moov atom before mdat"


def test_lru_cache_eviction_preserves_touched_and_active_temp_files(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    cache_dir = media_derivatives._ensure_cache_dir()

    oldest = cache_dir / "oldest.webp"
    touched = cache_dir / "touched.webp"
    newest = cache_dir / "newest.webp"
    active_tmp = cache_dir / ".inflight.tmp.mp4"

    oldest.write_bytes(b"1" * 100)
    touched.write_bytes(b"2" * 100)
    newest.write_bytes(b"3" * 100)
    active_tmp.write_bytes(b"4" * 500)

    now = time.time()
    os.utime(oldest, (now - 300, now - 300))
    os.utime(touched, (now - 200, now - 200))
    os.utime(newest, (now - 100, now - 100))

    # Touch ``touched`` so ``oldest`` is the LRU entry.
    hit = media_derivatives._touch_and_read_cached(touched, content_type="image/webp", cache_key="touched")
    assert hit is not None

    media_derivatives._evict_cache_if_needed(cache_dir, keep_path=newest, max_bytes=220)

    assert not oldest.exists()
    assert touched.exists()
    assert newest.exists()
    # Active temp file must never be evicted.
    assert active_tmp.exists()


def test_thumb_route_slow_warmup_serves_original_without_marking_folder_silent(
    tmp_path, monkeypatch, sqlite_schema_db_factory,
):
    from core.folder_health import folder_silence

    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    image = _make_large_png(tmp_path / 'upload.png', (320, 240)).resolve()
    with engine.begin() as conn:
        token = media_service.register(
            conn, scope_id=_seed_scope_and_session(conn), session_id='sess_media', kind='image',
            source='user_upload', local_path=str(image), content_type='image/png',
        )

    encoding, release = threading.Event(), threading.Event()
    save = Image.Image.save

    def slow_encode(self, *args, **kwargs):
        if kwargs.get('format') == 'WEBP':
            encoding.set()
            assert release.wait(15)
        return save(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, 'save', slow_encode)
    client = ui_server.app.test_client()
    url = f'/api/media/{token}/thumb?w=800'
    try:
        warmup = media_derivatives.schedule_image_thumbnail_warmup(image, max_width=800, require_canonical=True)
        assert warmup is not None and encoding.wait(5)
        response = client.get(url)
        assert response.status_code == 200 and response.content == image.read_bytes()
        assert not warmup.done() and folder_silence(image.parent) is None
        assert client.get(f'/api/media/{token}').content == response.content
        release.set()
        assert warmup.result(timeout=5) is not None
        assert client.get(url).headers['Content-Type'].startswith('image/webp')
    finally:
        release.set()
        engine.dispose()


def test_thumb_route_headers_etag_304_and_auth_revocation_gates(tmp_path, monkeypatch, sqlite_schema_db_factory):
    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    img_path = _make_large_png(tmp_path / "screen.png", (1200, 800))

    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        token = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            source="agent_reply",
            local_path=str(img_path.resolve()),
            file_name="screen.png",
            content_type="image/png",
        )

    client = ui_server.app.test_client()
    resp = client.get(f"/api/media/{token}/thumb?w=800")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("image/webp")
    assert resp.headers["Cache-Control"] == "private, no-cache"
    assert resp.headers["Vary"] == "Cookie"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["Content-Disposition"].startswith("inline;")
    etag = resp.headers["ETag"]
    assert etag.startswith('"') and not etag.startswith("W/")
    assert len(resp.content) < img_path.stat().st_size

    # Matching If-None-Match for authorized caller returns 304 Not Modified.
    not_mod = client.get(f"/api/media/{token}/thumb?w=800", headers={"If-None-Match": etag})
    assert not_mod.status_code == 304
    assert not_mod.content == b""
    assert not_mod.headers["ETag"] == etag
    assert not_mod.headers["Cache-Control"] == "private, no-cache"
    assert not_mod.headers["Vary"] == "Cookie"

    # Every completed 200/304 response releases its eviction pin cleanly.
    with media_derivatives._EVICTION_LOCK:
        assert media_derivatives._PINNED_CACHE_FILES == {}

    # Unauthorized caller MUST get 404 (never 304!), even with the exact valid ETag.
    monkeypatch.setattr(ui_server, "_request_can_read_media_row", lambda *_a, **_kw: False)
    denied = client.get(f"/api/media/{token}/thumb?w=800", headers={"If-None-Match": etag})
    assert denied.status_code == 404
    assert denied.headers["Cache-Control"] == "private, no-store"

    # Revoked token MUST also get 404 (never 304!), even when authorized and carrying valid ETag.
    monkeypatch.setattr(ui_server, "_request_can_read_media_row", lambda *_a, **_kw: True)
    with engine.begin() as conn:
        conn.execute(
            media_objects.update().where(media_objects.c.token == token).values(revoked_at="2026-01-02T00:00:00Z")
        )
    revoked = client.get(f"/api/media/{token}/thumb?w=800", headers={"If-None-Match": etag})
    assert revoked.status_code == 404
    assert revoked.headers["Cache-Control"] == "private, no-store"
    engine.dispose()


def test_preview_route_supports_range_206_and_blocks_active_and_unsafe_files(
    tmp_path, monkeypatch, sqlite_schema_db_factory
):
    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    video_path = tmp_path / "capture.mp4"
    video_path.write_bytes(b"X" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))
    preview_payload = bytes(range(256)) * 4

    def _fake_ffmpeg(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(preview_payload)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(media_derivatives.subprocess, "run", _fake_ffmpeg)

    html_path = tmp_path / "evil.html"
    html_path.write_text("<script>alert(1)</script>", encoding="utf-8")
    svg_path = tmp_path / "vector.svg"
    svg_path.write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")

    from config import paths as config_paths

    db_file = config_paths.get_sqlite_state_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(db_file).close()

    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        video_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            source="agent_reply",
            local_path=str(video_path.resolve()),
            file_name="capture.mp4",
            content_type="video/mp4",
        )
        html_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            source="agent_reply",
            local_path=str(html_path.resolve()),
            file_name="evil.html",
            content_type="text/html",
        )
        svg_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            source="agent_reply",
            local_path=str(svg_path.resolve()),
            file_name="vector.svg",
            content_type="image/svg+xml",
        )
        db_tok = "tok_live_db_row"
        conn.execute(
            media_objects.insert().values(
                token=db_tok,
                scope_id=scope_id,
                session_id="sess_media",
                kind="file",
                source="agent_reply",
                local_path=str(db_file.resolve()),
                file_name="vibe.sqlite",
                content_type="image/png",
                created_at="2026-01-01T00:00:00Z",
            )
        )

    client = ui_server.app.test_client()

    # Range / 206 Partial Content on video preview.
    ranged = client.get(f"/api/media/{video_tok}/preview", headers={"Range": "bytes=16-31"})
    assert ranged.status_code == 206
    assert ranged.content == preview_payload[16:32]
    assert ranged.headers["Content-Range"] == f"bytes 16-31/{len(preview_payload)}"
    assert ranged.headers["Content-Type"].startswith("video/mp4")
    assert ranged.headers["Cache-Control"] == "private, no-cache"
    assert ranged.headers["Vary"] == "Cookie"
    assert ranged.headers["Content-Disposition"].startswith("inline;")

    # Non-allowlisted active types (HTML/SVG) and live database files are refused.
    for tok in (html_tok, svg_tok, db_tok):
        assert client.get(f"/api/media/{tok}/thumb").status_code == 404
        assert client.get(f"/api/media/{tok}/preview").status_code == 404

    # Symlink swap after registration is refused.
    outside = tmp_path / "outside.png"
    _make_large_png(outside, (32, 32))
    video_path.unlink()
    video_path.symlink_to(outside)
    assert client.get(f"/api/media/{video_tok}/preview").status_code == 404

    # Non-GET methods return 405 with private, no-store.
    for path in (f"/api/media/{video_tok}/thumb", f"/api/media/{video_tok}/preview"):
        bad = client.post(path, headers=csrf_headers(client))
        assert bad.status_code == 405
        assert bad.headers["Cache-Control"] == "private, no-store"
    engine.dispose()


def test_preview_route_slow_ffmpeg_falls_back_within_wait_budget_then_serves_cached_derivative(
    tmp_path, monkeypatch, sqlite_schema_db_factory
):
    """Cold slow transcodes must not block HTTP /preview beyond wait_seconds; they redirect
    (307, private, no-store) to /api/media/<token> so subsequent Range requests stay on one
    stable representation even after background warmup finishes, while future /preview opens
    immediately serve the cached faststart MP4."""
    from vibe import ui_media_preview_routes

    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    original_payload = b"O" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 4096)
    preview_payload = b"ftypmp42moov-warmed-faststart"
    video_path = tmp_path / "slow_capture.mp4"
    video_path.write_bytes(original_payload)

    ffmpeg_started = threading.Event()
    release_ffmpeg = threading.Event()
    ffmpeg_calls: list[list[str]] = []

    def _slow_ffmpeg(cmd, **_kwargs):
        ffmpeg_calls.append(list(cmd))
        ffmpeg_started.set()
        assert release_ffmpeg.wait(timeout=5)
        Path(cmd[-1]).write_bytes(preview_payload)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(media_derivatives.subprocess, "run", _slow_ffmpeg)
    orig_get_or_warm = media_derivatives.get_or_warm_video_preview
    monkeypatch.setattr(
        ui_media_preview_routes,
        "get_or_warm_video_preview",
        lambda path, **kwargs: orig_get_or_warm(path, wait_seconds=0.1, **kwargs),
    )

    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        video_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            source="agent_reply",
            local_path=str(video_path.resolve()),
            file_name="slow_capture.mp4",
            content_type="video/mp4",
        )

    client = ui_server.app.test_client()

    # 1. Cold request exceeds wait budget -> 307 redirect to original media URL without cancelling warmup.
    t0 = time.monotonic()
    first = client.get(f"/api/media/{video_tok}/preview", headers={"Range": "bytes=0-15"})
    elapsed = time.monotonic() - t0
    assert first.status_code == 307
    assert first.headers["Location"] == f"/api/media/{video_tok}"
    assert first.headers["Cache-Control"] == "private, no-store"
    assert first.headers["Vary"] == "Cookie"
    assert first.headers["X-Content-Type-Options"] == "nosniff"
    assert first.headers["Referrer-Policy"] == "no-referrer"
    assert elapsed < 1.0
    assert ffmpeg_started.wait(timeout=2)

    # Following the 307 streams the original video with Range 206.
    initial_range = client.get(first.headers["Location"], headers={"Range": "bytes=0-15"})
    assert initial_range.status_code == 206
    assert initial_range.content == original_payload[:16]

    # 2. Let background transcode finish; wait for the warmup pool to settle.
    release_ffmpeg.set()
    media_derivatives.shutdown_warmup_executor(wait=True)

    # Subsequent Range requests on the redirected original URL stay stable even for offsets
    # past the smaller transcoded derivative's length (never 416 or mixed representations).
    later_offset = len(preview_payload) + 4096
    continued_range = client.get(
        first.headers["Location"],
        headers={"Range": f"bytes={later_offset}-{later_offset + 15}"},
    )
    assert continued_range.status_code == 206
    assert continued_range.content == original_payload[later_offset : later_offset + 16]

    # 3. A fresh open of /preview immediately serves the cached faststart MP4 derivative!
    t1 = time.monotonic()
    second = client.get(f"/api/media/{video_tok}/preview")
    hit_elapsed = time.monotonic() - t1
    assert second.status_code == 200
    assert second.content == preview_payload
    assert second.headers["Content-Type"].startswith("video/mp4")
    assert second.headers["Cache-Control"] == "private, no-cache"
    assert second.headers["Vary"] == "Cookie"
    assert hit_elapsed < 0.5
    assert len(ffmpeg_calls) == 1

    # 4. Revalidation with the derivative's ETag returns 304 Not Modified.
    reval = client.get(
        f"/api/media/{video_tok}/preview",
        headers={"If-None-Match": second.headers["ETag"]},
    )
    assert reval.status_code == 304
    engine.dispose()


def test_concurrent_cold_get_or_warm_video_preview_deduplicates_single_ffmpeg(tmp_path, monkeypatch):
    """Concurrent cold preview requests share one background ffmpeg invocation."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    video_path = tmp_path / "concurrent.mp4"
    video_path.write_bytes(b"V" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))

    started = threading.Event()
    release = threading.Event()
    ffmpeg_calls: list[list[str]] = []

    def _fake_ffmpeg(cmd, **_kwargs):
        ffmpeg_calls.append(list(cmd))
        started.set()
        assert release.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"single-flight-faststart-mp4")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _fake_ffmpeg)

    with ThreadPoolExecutor(max_workers=4) as callers:
        futures = [
            callers.submit(
                media_derivatives.get_or_warm_video_preview,
                video_path,
                wait_seconds=2.0,
                require_canonical=True,
            )
            for _ in range(4)
        ]
        assert started.wait(timeout=5)
        time.sleep(0.05)
        release.set()
        results = [f.result(timeout=5) for f in futures]

    assert len(ffmpeg_calls) == 1
    assert all(r is not None for r in results)
    assert len({r.path for r in results if r is not None}) == 1
    assert len({r.etag for r in results if r is not None}) == 1
    assert media_derivatives.get_cached_video_preview(video_path, require_canonical=True) is not None


def test_warmup_queue_saturation_drops_excess_cleanly_and_frees_slots(tmp_path, monkeypatch):
    """When MAX_WARMUP_PENDING is reached, excess warmups return None cleanly without
    blocking or raising, while in-flight duplicates still join and slots reopen after completion."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media_derivatives, "MAX_WARMUP_PENDING", 3)

    videos = []
    for idx in range(4):
        vid = tmp_path / f"vid_{idx}.mp4"
        vid.write_bytes(bytes([65 + idx]) * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024 + idx))
        videos.append(vid)

    release = threading.Event()
    started_count = 0
    started_lock = threading.Lock()
    workers_busy = threading.Event()

    def _blocking_ffmpeg(cmd, **_kwargs):
        nonlocal started_count
        with started_lock:
            started_count += 1
            if started_count >= media_derivatives.MAX_WARMUP_WORKERS:
                workers_busy.set()
        assert release.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"warmed")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _blocking_ffmpeg)

    f0 = media_derivatives.schedule_video_preview_warmup(videos[0], require_canonical=True)
    f1 = media_derivatives.schedule_video_preview_warmup(videos[1], require_canonical=True)
    assert workers_busy.wait(timeout=5)
    f2 = media_derivatives.schedule_video_preview_warmup(videos[2], require_canonical=True)
    assert f0 is not None and f1 is not None and f2 is not None

    # Duplicate for an already in-flight video still joins the existing future even at cap.
    f0_dup = media_derivatives.schedule_video_preview_warmup(videos[0], require_canonical=True)
    assert f0_dup is f0

    # Queue is full (3/3): 4th distinct video is dropped cleanly.
    f3_dropped = media_derivatives.schedule_video_preview_warmup(videos[3], require_canonical=True)
    assert f3_dropped is None

    # Release workers and wait for completion: slots free up and 4th video now schedules cleanly.
    release.set()
    for fut in (f0, f1, f2):
        res = fut.result(timeout=5)
        assert res is not None

    deadline = time.monotonic() + 2.0
    while True:
        with media_derivatives._WARMUP_LOCK:
            if not media_derivatives._WARMUP_INFLIGHT:
                break
        assert time.monotonic() < deadline
        time.sleep(0.01)

    f3 = media_derivatives.schedule_video_preview_warmup(videos[3], require_canonical=True)
    assert f3 is not None
    res3 = f3.result(timeout=5)
    assert res3 is not None
    assert res3.path.exists()


def test_warmup_symlink_swap_between_schedule_and_execution_fails_closed(tmp_path, monkeypatch):
    """If a queued source is swapped to a symlink before the background worker executes,
    the worker must fail closed with UnsafeMediaSourceError and never invoke ffmpeg."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    blockers = []
    for idx in range(media_derivatives.MAX_WARMUP_WORKERS):
        b = tmp_path / f"blocker_{idx}.mp4"
        b.write_bytes(b"B" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024 + idx))
        blockers.append(b)

    target = tmp_path / "queued_target.mp4"
    target.write_bytes(b"T" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))
    secret = tmp_path / "secret_target.mp4"
    secret.write_bytes(b"S" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 4096))

    release_blockers = threading.Event()
    blockers_running = threading.Event()
    running_count = 0
    running_lock = threading.Lock()
    invoked_inputs: list[str] = []

    def _ffmpeg_spy(cmd, **_kwargs):
        nonlocal running_count
        input_path = cmd[cmd.index("-i") + 1]
        invoked_inputs.append(input_path)
        if Path(input_path).name.startswith("blocker_"):
            with running_lock:
                running_count += 1
                if running_count >= media_derivatives.MAX_WARMUP_WORKERS:
                    blockers_running.set()
            assert release_blockers.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"preview")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _ffmpeg_spy)

    # Occupy all warmup workers so `target` stays queued until we swap it.
    blocker_futures = [
        media_derivatives.schedule_video_preview_warmup(b, require_canonical=True)
        for b in blockers
    ]
    assert all(f is not None for f in blocker_futures)
    assert blockers_running.wait(timeout=5)

    target_future = media_derivatives.schedule_video_preview_warmup(target, require_canonical=True)
    assert target_future is not None

    # Swap `target` to a symlink pointing at `secret` before the worker runs it.
    target.unlink()
    target.symlink_to(secret)
    release_blockers.set()

    for bf in blocker_futures:
        assert bf is not None
        bf.result(timeout=5)

    with pytest.raises(media_derivatives.UnsafeMediaSourceError):
        target_future.result(timeout=5)

    assert str(target) not in invoked_inputs
    assert str(secret.resolve()) not in invoked_inputs


def test_warmup_refuses_mobile_private_and_live_database_paths(tmp_path, monkeypatch):
    """Warmup must never touch mobile-private storage or live SQLite database files."""
    avibe_home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(avibe_home))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    from config import paths as config_paths

    mobile_dir = config_paths.get_state_dir() / "mobile" / "photos"
    mobile_dir.mkdir(parents=True, exist_ok=True)
    mobile_img = _make_large_png(mobile_dir / "private.png", (640, 480))

    db_file = config_paths.get_sqlite_state_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(db_file).close()

    def _fail_open(*_a, **_kw):
        raise AssertionError("unsafe path must never be opened by Pillow")

    monkeypatch.setattr(media_derivatives.Image, "open", _fail_open)

    with pytest.raises(media_derivatives.UnsafeMediaSourceError):
        media_derivatives.schedule_image_thumbnail_warmup(mobile_img.resolve(), require_canonical=True)
    with pytest.raises(media_derivatives.UnsafeMediaSourceError):
        media_derivatives.schedule_image_thumbnail_warmup(db_file.resolve(), require_canonical=True)

    # Best-effort dispatcher swallows errors and returns None without touching Pillow.
    assert (
        media_derivatives.schedule_media_derivative_warmup(
            mobile_img.resolve(),
            mime_type="image/png",
            require_canonical=True,
        )
        is None
    )
    assert (
        media_derivatives.schedule_media_derivative_warmup(
            db_file.resolve(),
            mime_type="image/png",
            require_canonical=True,
        )
        is None
    )


def test_workbench_media_registration_warms_safe_media_and_skips_active_types(
    tmp_path, monkeypatch, sqlite_schema_db_factory
):
    """register_agent_reply_media and materialize_workbench_attachment trigger non-blocking
    warmup for inline-safe images/videos and never warm HTML, SVG, or non-media files."""
    avibe_home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(avibe_home))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    db = tmp_path / "vibe.sqlite"
    sqlite_schema_db_factory(db)
    engine = create_sqlite_engine(db)

    ffmpeg_inputs: list[str] = []

    def _fake_ffmpeg(cmd, **_kwargs):
        ffmpeg_inputs.append(cmd[cmd.index("-i") + 1])
        Path(cmd[-1]).write_bytes(b"warmed-mp4-preview")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _fake_ffmpeg)

    png_path = _make_large_png(tmp_path / "reply_shot.png", (1200, 900))
    vid_path = tmp_path / "reply_clip.mp4"
    vid_path.write_bytes(b"M" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))
    html_path = tmp_path / "evil.html"
    html_path.write_text("<script>alert(1)</script>", encoding="utf-8")
    svg_path = tmp_path / "vector.svg"
    svg_path.write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 hello")

    warmup_calls: list[tuple[Path, str]] = []
    orig_schedule = media_derivatives.schedule_media_derivative_warmup

    def _spy_schedule(source_path: Path, *, mime_type: str, **kwargs):
        result = orig_schedule(source_path, mime_type=mime_type, **kwargs)
        if result is not None:
            warmup_calls.append((Path(source_path), mime_type))
        return result

    monkeypatch.setattr(workbench_media, "schedule_media_derivative_warmup", _spy_schedule)

    upload_png_bytes = _make_large_png(tmp_path / "upload_src.png", (1200, 900)).read_bytes()

    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        workbench_media.register_agent_reply_media(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            local_path=str(png_path.resolve()),
            file_name="reply_shot.png",
        )
        workbench_media.register_agent_reply_media(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            local_path=str(vid_path.resolve()),
            file_name="reply_clip.mp4",
        )
        # Active / non-media types MUST NOT schedule warmup.
        for path, kind, ctype in (
            (html_path, "file", "text/html"),
            (svg_path, "image", "image/svg+xml"),
            (pdf_path, "file", "application/pdf"),
        ):
            workbench_media.register_agent_reply_media(
                conn,
                scope_id=scope_id,
                session_id="sess_media",
                kind=kind,
                local_path=str(path.resolve()),
                file_name=path.name,
                content_type=ctype,
            )

        uploaded = workbench_media.materialize_workbench_attachment(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            file_name="upload.png",
            content_type="image/png",
            source=io.BytesIO(upload_png_bytes),
            upload_id="upload_key_12345678",
        )
        assert uploaded.created is True

        # Idempotent retry (created=False) must not re-schedule warmup.
        retry = workbench_media.materialize_workbench_attachment(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            file_name="upload.png",
            content_type="image/png",
            source=io.BytesIO(upload_png_bytes),
            upload_id="upload_key_12345678",
        )
        assert retry.created is False

        # Uploading SVG or HTML must not schedule warmup.
        svg_upload = workbench_media.materialize_workbench_attachment(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            file_name="bad.svg",
            content_type="image/svg+xml",
            source=io.BytesIO(b"<svg></svg>"),
        )
        assert svg_upload.created is True

    media_derivatives.shutdown_warmup_executor(wait=True)

    warmed_paths = {p.resolve() for p, _mime in warmup_calls}
    assert warmed_paths == {
        png_path.resolve(),
        vid_path.resolve(),
        Path(uploaded.path).resolve(),
    }
    assert ffmpeg_inputs == [str(vid_path.resolve())]

    # Both the reply video and the thumbnails are now warm in disk cache.
    assert media_derivatives.get_cached_video_preview(vid_path.resolve(), require_canonical=True) is not None

    def _fail_open(*_a, **_kw):
        raise AssertionError("warmed thumbnail should hit disk cache without Pillow")

    monkeypatch.setattr(media_derivatives.Image, "open", _fail_open)
    assert media_derivatives.get_or_create_image_thumbnail(png_path.resolve(), require_canonical=True) is not None
    assert (
        media_derivatives.get_or_create_image_thumbnail(Path(uploaded.path).resolve(), require_canonical=True)
        is not None
    )

    # A warmup scheduler error must never break media registration or uploads.
    monkeypatch.setattr(
        workbench_media,
        "schedule_media_derivative_warmup",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("warmup boom")),
    )
    with engine.begin() as conn:
        tok = workbench_media.register_agent_reply_media(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            local_path=str(png_path.resolve()),
            file_name="reply_shot.png",
        )
        assert tok
        mat = workbench_media.materialize_workbench_attachment(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            file_name="upload2.png",
            content_type="image/png",
            source=io.BytesIO(upload_png_bytes),
        )
        assert mat.created is True
    engine.dispose()


def test_shutdown_warmup_executor_uses_daemon_threads_and_cancels_queued_without_deadlock(
    tmp_path, monkeypatch
):
    """Daemon workers never block interpreter shutdown, and cancelling queued warmups
    releases _WARMUP_LOCK before calling Future.cancel() so done callbacks never deadlock."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    videos = []
    for idx in range(media_derivatives.MAX_WARMUP_WORKERS + 1):
        vid = tmp_path / f"cancel_{idx}.mp4"
        vid.write_bytes(bytes([70 + idx]) * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024 + idx))
        videos.append(vid)

    release = threading.Event()
    workers_busy = threading.Event()
    started = 0
    started_lock = threading.Lock()

    def _blocking_ffmpeg(cmd, **_kwargs):
        nonlocal started
        with started_lock:
            started += 1
            if started >= media_derivatives.MAX_WARMUP_WORKERS:
                workers_busy.set()
        assert release.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"done")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _blocking_ffmpeg)

    running = [
        media_derivatives.schedule_video_preview_warmup(videos[i], require_canonical=True)
        for i in range(media_derivatives.MAX_WARMUP_WORKERS)
    ]
    assert all(f is not None for f in running)
    assert workers_busy.wait(timeout=5)

    queued = media_derivatives.schedule_video_preview_warmup(videos[-1], require_canonical=True)
    assert queued is not None

    with media_derivatives._WARMUP_LOCK:
        pool = media_derivatives._WARMUP_EXECUTOR
    assert pool is not None
    assert pool._threads and all(t.daemon for t in pool._threads)

    # Must complete promptly without deadlocking on _WARMUP_LOCK.
    t0 = time.monotonic()
    media_derivatives.shutdown_warmup_executor(wait=False, cancel_futures=True)
    assert time.monotonic() - t0 < 1.0
    assert queued.cancelled()
    with media_derivatives._WARMUP_LOCK:
        assert media_derivatives._WARMUP_INFLIGHT == {}

    release.set()
    for fut in running:
        assert fut is not None
        fut.result(timeout=5)


def test_warmup_captures_cache_dir_at_schedule_time_across_avibe_home_change(tmp_path, monkeypatch):
    """Mutating AVIBE_HOME between scheduling and worker execution must write only into the
    originally captured cache_dir and create nothing in the new AVIBE_HOME."""
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    monkeypatch.setenv("AVIBE_HOME", str(home_a))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    blockers = []
    for idx in range(media_derivatives.MAX_WARMUP_WORKERS):
        b = tmp_path / f"pin_blocker_{idx}.mp4"
        b.write_bytes(b"P" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 1024 + idx))
        blockers.append(b)

    release_blockers = threading.Event()
    blockers_running = threading.Event()
    started = 0
    started_lock = threading.Lock()

    def _blocking_ffmpeg(cmd, **_kwargs):
        nonlocal started
        with started_lock:
            started += 1
            if started >= media_derivatives.MAX_WARMUP_WORKERS:
                blockers_running.set()
        assert release_blockers.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"blocker-preview")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _blocking_ffmpeg)

    blocker_futs = [
        media_derivatives.schedule_video_preview_warmup(b, require_canonical=True)
        for b in blockers
    ]
    assert all(f is not None for f in blocker_futs)
    assert blockers_running.wait(timeout=5)

    img = _make_large_png(tmp_path / "capture_home.png", (1200, 900))
    thumb_fut = media_derivatives.schedule_image_thumbnail_warmup(img.resolve(), require_canonical=True)
    assert thumb_fut is not None

    # Switch AVIBE_HOME before the queued thumbnail worker runs.
    monkeypatch.setenv("AVIBE_HOME", str(home_b))
    release_blockers.set()

    for bf in blocker_futs:
        assert bf is not None
        bf.result(timeout=5)
    result = thumb_fut.result(timeout=5)
    assert result is not None
    assert result.path.exists()
    assert str(result.path).startswith(str(home_a))
    assert not home_b.exists()


def test_warmup_inflight_separates_require_canonical_keys(tmp_path, monkeypatch):
    """A require_canonical=True caller must not join an in-flight Future created by
    a require_canonical=False caller."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    vid = tmp_path / "canon_split.mp4"
    vid.write_bytes(b"C" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))

    started = threading.Event()
    release = threading.Event()

    def _blocking_ffmpeg(cmd, **_kwargs):
        started.set()
        assert release.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"preview")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _blocking_ffmpeg)

    f_non_canonical = media_derivatives.schedule_video_preview_warmup(vid, require_canonical=False)
    assert f_non_canonical is not None
    assert started.wait(timeout=5)

    f_canonical = media_derivatives.schedule_video_preview_warmup(vid.resolve(), require_canonical=True)
    assert f_canonical is not None
    assert f_canonical is not f_non_canonical

    release.set()
    assert f_non_canonical.result(timeout=5) is not None
    assert f_canonical.result(timeout=5) is not None


def test_get_or_warm_video_preview_uses_remaining_wait_budget(tmp_path, monkeypatch):
    """Once an in-flight transcode has exceeded wait_seconds, follow-up calls must return
    None immediately instead of waiting another full wait_seconds."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    vid = tmp_path / "budget.mp4"
    vid.write_bytes(b"W" * (media_derivatives.VIDEO_PREVIEW_MIN_SOURCE_BYTES + 2048))

    started = threading.Event()
    release = threading.Event()
    calls: list[list[str]] = []

    def _slow_ffmpeg(cmd, **_kwargs):
        calls.append(list(cmd))
        started.set()
        assert release.wait(timeout=5)
        Path(cmd[-1]).write_bytes(b"warmed-budget")
        return subprocess.CompletedProcess(cmd, returncode=0)

    monkeypatch.setattr(media_derivatives.subprocess, "run", _slow_ffmpeg)

    from types import SimpleNamespace

    now = 10.0
    monkeypatch.setattr(media_derivatives, "time", SimpleNamespace(monotonic=lambda: now))
    try:
        future = media_derivatives.schedule_video_preview_warmup(vid, require_canonical=True)
        assert future is not None and started.wait(timeout=5)
        waits = []
        result = future.result

        def observe_wait(timeout=None):
            waits.append(timeout)
            return result(timeout=timeout)

        monkeypatch.setattr(future, "result", observe_wait)
        # Ask partway through the budget, then again after it expires. Check the
        # actual waits requested, not how long the test took to resume.
        now += 0.05
        assert media_derivatives.get_or_warm_video_preview(vid, wait_seconds=0.15, require_canonical=True) is None
        assert waits == pytest.approx([0.10])
        now += 0.15
        waits.clear()
        assert media_derivatives.get_or_warm_video_preview(vid, wait_seconds=0.15, require_canonical=True) is None
        assert waits in ([], [0.0])
        assert not future.done() and len(calls) == 1
    finally:
        release.set()
        media_derivatives.shutdown_warmup_executor(wait=True)
    hit = media_derivatives.get_or_warm_video_preview(vid, wait_seconds=0.15, require_canonical=True)
    assert hit is not None
    assert hit.path.read_bytes() == b"warmed-budget"
    assert len(calls) == 1


MEDIA_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "media"


def _copy_fixture(name: str, dest: Path) -> Path:
    shutil.copyfile(MEDIA_FIXTURES_DIR / name, dest)
    return dest


def test_avif_keeps_larger_webp_and_existing_v1_png_cache_is_reused(tmp_path, monkeypatch):
    """AVIF keeps its converted WebP even when larger than the compact original,
    while existing thumb:v1 cached PNG thumbnails are still reused without re-encoding."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))

    # 1. Existing thumb:v1 cached PNG copy is still hit directly without invoking Pillow.
    png_src = _make_large_png(tmp_path / "existing.png", (640, 480))
    png_st = png_src.stat()
    import hashlib

    v1_key = hashlib.sha256(
        f"thumb:v1:{png_src.resolve()}:{png_st.st_mtime_ns}:{png_st.st_size}:800".encode()
    ).hexdigest()
    assert media_derivatives._thumb_cache_key(str(png_src.resolve()), png_st, 800) == v1_key
    cache_dir = media_derivatives._ensure_cache_dir()
    existing_webp = cache_dir / f"{v1_key}.webp"
    Image.new("RGB", (80, 60), (1, 2, 3)).save(existing_webp, format="WEBP")

    orig_open = media_derivatives.Image.open

    def _forbid_png_open(path, *args, **kwargs):
        if Path(path).resolve() == png_src.resolve():
            raise AssertionError("existing v1 PNG cache entry must be reused without reopening source")
        return orig_open(path, *args, **kwargs)

    monkeypatch.setattr(media_derivatives.Image, "open", _forbid_png_open)
    hit = media_derivatives.get_or_create_image_thumbnail(png_src, max_width=800)
    assert hit is not None
    assert hit.path == existing_webp
    monkeypatch.setattr(media_derivatives.Image, "open", orig_open)

    # 2. AVIF fixture converts to WebP, and a compact larger-than-original AVIF keeps its WebP.
    src = _copy_fixture("a.avif", tmp_path / "sample.avif")
    from PIL import features as pil_features

    if not pil_features.check("avif") and sys.platform != "darwin":
        assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
        return

    result = media_derivatives.get_or_create_image_thumbnail(src, max_width=800)
    assert result is not None
    assert result.content_type == "image/webp"
    assert result.path.exists()
    with Image.open(result.path) as webp:
        assert webp.format == "WEBP"
        assert webp.size == (240, 120)

    if pil_features.check("avif"):
        compact_avif = tmp_path / "compact_photo.avif"
        noisy = Image.effect_noise((320, 240), 35).convert("RGB")
        noisy.save(compact_avif, format="AVIF", quality=20)
        larger_result = media_derivatives.get_or_create_image_thumbnail(compact_avif, max_width=800)
        assert larger_result is not None
        assert larger_result.content_type == "image/webp"
        assert larger_result.size_bytes > compact_avif.stat().st_size

    # 3. Other formats (tiny WebP) still obey the strictly-smaller rule.
    tiny = tmp_path / "tiny_other.webp"
    Image.new("RGB", (4, 4), (10, 20, 30)).save(tiny, format="WEBP", quality=50)
    assert media_derivatives.get_or_create_image_thumbnail(tiny, max_width=800) is None


def test_animated_avif_and_heics_keep_original_without_converting(tmp_path, monkeypatch):
    """Animated AVIF and HEIF image sequences must not be flattened into static WebP."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))

    # Animated AVIF via Pillow (if libavif is available).
    from PIL import features as pil_features

    if pil_features.check("avif"):
        anim_avif = tmp_path / "anim.avif"
        f1 = Image.new("RGB", (64, 64), (255, 0, 0))
        f2 = Image.new("RGB", (64, 64), (0, 0, 255))
        f1.save(anim_avif, format="AVIF", save_all=True, append_images=[f2], duration=100, loop=0)
        assert media_derivatives.get_or_create_image_thumbnail(anim_avif, max_width=800) is None

    # Synthetic HEIF sequence header (ftyp msf1/hevc) must be detected before sips is spawned.
    seq_heics = tmp_path / "seq.heics"
    seq_heics.write_bytes(b"\x00\x00\x00\x1cftyphevc\x00\x00\x00\x00msf1heic" + b"\x00" * 64)

    def _forbid_popen(*_a, **_kw):
        raise AssertionError("sips must never be spawned for animated HEIF sequences")

    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _forbid_popen)
    assert media_derivatives.get_or_create_image_thumbnail(seq_heics, max_width=800) is None


def test_older_pillow_without_avif_degrades_cleanly_on_non_mac(tmp_path, monkeypatch):
    """An install whose Pillow lacks AVIF support must not crash on AVIF files."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.sys, "platform", "linux")
    src = _copy_fixture("a.avif", tmp_path / "old_pillow.avif")

    orig_open = media_derivatives.Image.open

    def _no_avif_open(path, *args, **kwargs):
        if Path(path) == src.resolve():
            raise UnidentifiedImageError("cannot identify image file")
        return orig_open(path, *args, **kwargs)

    monkeypatch.setattr(media_derivatives.Image, "open", _no_avif_open)
    assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None


@pytest.mark.parametrize("platform_name", ["linux", "win32"])
def test_heic_on_non_mac_host_serves_original_without_spawning_sips(tmp_path, monkeypatch, platform_name):
    """On Linux and Windows hosts HEIC stays unconverted and never attempts to spawn sips."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.sys, "platform", platform_name)
    src = _copy_fixture("a.heic", tmp_path / "photo.heic")

    def _forbid_popen(*_a, **_kw):
        raise AssertionError("sips must never run on non-Mac hosts")

    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _forbid_popen)
    assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None


def test_heic_sips_missing_sandbox_missing_failing_and_pixel_limit(tmp_path, monkeypatch):
    """Missing sandbox-exec or sips, sandbox refusal, failing sips, and pixel-limit violations
    degrade cleanly, never run sips unsandboxed, and leave no work directory or temp files."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.sys, "platform", "darwin")
    src = _copy_fixture("a.heic", tmp_path / "photo.heic")
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()
    st = src.stat()
    key = media_derivatives._thumb_cache_key(str(src.resolve()), st, 800)

    fake_sandbox = tmp_path / "fake_sandbox_exec"
    fake_sandbox.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_sandbox.chmod(0o700)
    fake_sips = tmp_path / "fake_sips"
    fake_sips.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_sips.chmod(0o700)

    def _forbid_popen(*_a, **_kw):
        raise AssertionError("sips must never run when sandbox-exec or sips is missing")

    # 1. Missing sandbox-exec refuses conversion and NEVER spawns sips.
    monkeypatch.setattr(media_derivatives, "SANDBOX_EXEC_BIN", str(tmp_path / "no-sandbox-exec"))
    monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(fake_sips))
    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _forbid_popen)
    assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
    assert not media_derivatives._is_negatively_cached(key)

    # 2. Missing sips binary returns None and does NOT negatively cache.
    monkeypatch.setattr(media_derivatives, "SANDBOX_EXEC_BIN", str(fake_sandbox))
    monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(tmp_path / "no-such-sips"))
    assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
    assert not media_derivatives._is_negatively_cached(key)

    # 3. Failing sandboxed sips (both probe & convert go through sandbox-exec) cleans up WORK and negatively caches.
    monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(fake_sips))
    calls: list[list[str]] = []

    class _FakeProc:
        def __init__(self, rc: int, stdout: bytes = b""):
            self.returncode = rc
            self._stdout = stdout
            self.stdout = None

        def communicate(self, timeout=None):
            return self._stdout, b""

        def kill(self):
            pass

        def wait(self):
            return self.returncode

    def _fail_convert(cmd, **kwargs):
        assert kwargs.get("shell") is False
        assert cmd[0] == str(fake_sandbox)
        assert "-p" in cmd and media_derivatives._SIPS_SANDBOX_PROFILE in cmd
        assert str(fake_sips) in cmd
        work_arg = next(a for a in cmd if a.startswith("WORK="))
        work_path = Path(work_arg.split("=", 1)[1])
        assert work_path.parent == Path(os.path.realpath(str(cache_dir)))
        assert work_path != Path(os.path.realpath(str(cache_dir)))
        calls.append(list(cmd))
        if "-g" in cmd:
            return _FakeProc(0, b"  pixelWidth: 240\n  pixelHeight: 120\n")
        out_path = Path(cmd[cmd.index("--out") + 1])
        assert out_path.parent == work_path
        out_path.write_bytes(b"partial-png")
        return _FakeProc(1)

    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _fail_convert)
    assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
    assert list(cache_dir.iterdir()) == []
    assert media_derivatives._is_negatively_cached(key)
    assert len(calls) == 2

    # 4. sandbox-exec refusal on probe cleans up WORK and never falls back to unsandboxed sips.
    refused_heic = _copy_fixture("a.heic", tmp_path / "sandbox_refused.heic")
    refusal_calls: list[list[str]] = []

    def _refuse_sandbox(cmd, **_kwargs):
        assert cmd[0] == str(fake_sandbox)
        refusal_calls.append(list(cmd))
        return _FakeProc(71)

    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _refuse_sandbox)
    assert media_derivatives.get_or_create_image_thumbnail(refused_heic, max_width=800) is None
    assert len(refusal_calls) == 1
    assert list(cache_dir.iterdir()) == []

    # 5. Pixel-limit violation stops after the sandboxed -g probe without running conversion.
    big_heic = _copy_fixture("a.heic", tmp_path / "huge.heic")
    probe_only_calls: list[list[str]] = []

    def _huge_probe(cmd, **_kwargs):
        assert cmd[0] == str(fake_sandbox)
        probe_only_calls.append(list(cmd))
        return _FakeProc(0, b"  pixelWidth: 10000\n  pixelHeight: 10000\n")

    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _huge_probe)
    assert media_derivatives.get_or_create_image_thumbnail(big_heic, max_width=800) is None
    assert len(probe_only_calls) == 1
    assert "-g" in probe_only_calls[0]
    assert list(cache_dir.iterdir()) == []


def test_heic_sips_hanging_kills_inner_process_cleans_up_work_dir_and_does_not_negative_cache(tmp_path, monkeypatch):
    """A hanging sandboxed sips invocation kills the inner process itself (not only a wrapper),
    removes the private WORK directory, and is not negatively cached."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.sys, "platform", "darwin")
    monkeypatch.setattr(media_derivatives, "SIPS_TIMEOUT_SECONDS", 1.5)
    src = _copy_fixture("a.heic", tmp_path / "hang.heic")
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()

    if os.name == "posix":
        pid_file = Path(os.path.realpath(str(tmp_path))) / "sips.pid"
        hang_script = tmp_path / "hang_sips"
        hang_script.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$arg\" = \"-g\" ]; then\n"
            "    printf '  pixelWidth: 240\\n  pixelHeight: 120\\n'\n"
            "    exit 0\n"
            "  fi\n"
            "done\n"
            "out=''\n"
            "prev=''\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$prev\" = \"--out\" ]; then out=\"$arg\"; fi\n"
            "  prev=\"$arg\"\n"
            "done\n"
            "if [ -n \"$out\" ]; then printf 'partial' > \"$out\"; fi\n"
            f"printf '%s' \"$$\" > '{pid_file}'\n"
            "exec sleep 30\n",
            encoding="utf-8",
        )
        hang_script.chmod(0o700)
        monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(hang_script))
        # The real profile starts nothing but sips; this one is about the kill.
        monkeypatch.setattr(media_derivatives, "_SIPS_SANDBOX_PROFILE", "(version 1)(allow default)")

        if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
            # Emulate sandbox-exec's execve behavior on non-Mac POSIX CI runners.
            exec_wrapper = tmp_path / "exec_sandbox"
            exec_wrapper.write_text(
                "#!/bin/sh\n"
                "while [ \"$#\" -gt 0 ]; do\n"
                "  case \"$1\" in\n"
                "    -D|-p) shift 2 ;;\n"
                "    *) break ;;\n"
                "  esac\n"
                "done\n"
                "exec \"$@\"\n",
                encoding="utf-8",
            )
            exec_wrapper.chmod(0o700)
            monkeypatch.setattr(media_derivatives, "SANDBOX_EXEC_BIN", str(exec_wrapper))

        spawned_pids: list[int] = []
        real_popen = subprocess.Popen

        def _spy_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned_pids.append(proc.pid)
            return proc

        monkeypatch.setattr(media_derivatives.subprocess, "Popen", _spy_popen)

        t0 = time.monotonic()
        assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0
        assert pid_file.exists()
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # sandbox-exec execs the inner binary directly, so the inner PID matches Popen's PID and is dead.
        assert child_pid == spawned_pids[-1]
        assert not psutil.pid_exists(child_pid)
    else:
        fake_sandbox = tmp_path / "fake_sandbox.exe"
        fake_sandbox.write_bytes(b"stub")
        fake_sips = tmp_path / "fake_sips.exe"
        fake_sips.write_bytes(b"stub")
        monkeypatch.setattr(media_derivatives, "SANDBOX_EXEC_BIN", str(fake_sandbox))
        monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(fake_sips))
        killed = []

        class _HangingProc:
            returncode = -9
            stdout = None

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired(cmd=[str(fake_sandbox)], timeout=timeout or 0.2)

            def kill(self):
                killed.append(True)

            def wait(self):
                return -9

        monkeypatch.setattr(media_derivatives.subprocess, "Popen", lambda *_a, **_kw: _HangingProc())
        assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
        assert killed == [True]

    assert list(cache_dir.iterdir()) == []
    key = media_derivatives._thumb_cache_key(str(src.resolve()), src.stat(), 800)
    assert not media_derivatives._is_negatively_cached(key)


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file(),
    reason="requires macOS /usr/bin/sandbox-exec",
)
def test_real_mac_a_taken_over_decoder_reaches_nothing_but_its_picture(tmp_path):
    """Real macOS Seatbelt proof, each beside a control outside of it: what runs in place of sips reads the one picture,
    no other file, writes only beside its result, starts nothing and reaches no address."""
    import socket

    work, tmp, elsewhere = (Path(os.path.realpath(tmp_path)) / name for name in ("work", "tmp", "elsewhere"))
    for folder in (work, tmp, elsewhere):
        folder.mkdir()
    source, secret, of_others = elsewhere / "a.heic", elsewhere / "secret.txt", tmp / "of-another-app.txt"
    uuid_name = "550E8400-E29B-41D4-A716-446655440000"
    other_tmp_files = [tmp / name for name in (uuid_name, "A", ".A-secret", "--secret", "DEAD-BEEF-foo")]
    for path in (source, secret, of_others, work / "own.txt", *other_tmp_files):
        path.write_text("x")
    tools = "/bin/cat", "/bin/ls", "/bin/ln", "/usr/bin/touch", "/usr/bin/nc"
    profile = media_derivatives._SIPS_SANDBOX_PROFILE + "(allow process-exec* " + " ".join(f'(literal "{each}")' for each in tools) + ")"
    inside = media_derivatives._sandboxed_sips_cmd(str(work), str(source))
    inside = [profile if each == media_derivatives._SIPS_SANDBOX_PROFILE else each for each in inside[:-1]]

    def goes(*command) -> tuple[bool, bool]:
        return tuple(subprocess.run([*before, *map(str, command)], capture_output=True).returncode == 0 for before in ([], inside))

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert goes("/bin/cat", source) == goes("/bin/cat", work / "own.txt") == goes("/usr/bin/touch", work / "new") == (True, True)
        assert goes("/bin/cat", secret) == goes("/bin/cat", of_others) == (True, False)
        assert all(goes("/bin/cat", p) == (True, False) for p in other_tmp_files)
        for name in ("B", ".B-secret", "--secret2", "CAFE-BABE-foo", "660E8400-E29B-41D4-A716-446655440000"):
            jailed_target = tmp / name
            assert subprocess.run([*inside, "/usr/bin/touch", "--", str(jailed_target)], capture_output=True).returncode != 0
            assert not jailed_target.exists()
            assert subprocess.run(["/usr/bin/touch", "--", str(jailed_target)], capture_output=True).returncode == 0
        assert goes("/usr/bin/touch", elsewhere / "new") == goes("/usr/bin/touch", tmp / "new.txt") == (True, False)
        assert goes("/bin/ls", "/private/var/tmp") == (True, False)
        # Distinct target paths so the sandboxed ln -s fails from Seatbelt, not EEXIST.
        assert subprocess.run(["/bin/ln", "-s", str(secret), str(work / "escape-ctrl.png")], capture_output=True).returncode == 0
        assert subprocess.run([*inside, "/bin/ln", "-s", str(secret), str(work / "escape-jailed.png")], capture_output=True).returncode != 0
        assert not (work / "escape-jailed.png").exists() and not (work / "escape-jailed.png").is_symlink()
        assert goes("/usr/bin/nc", "-z", "-w", "2", "127.0.0.1", port) == goes("/bin/date") == (True, False)


def test_heic_sips_parent_refuses_symlink_and_fifo_output_in_work_dir(tmp_path, monkeypatch):
    """Defense in depth: even if a converter created a symlink or FIFO at out.png inside WORK,
    the parent rejects it with O_NOFOLLOW / S_ISREG, never reads the target, and removes WORK."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.sys, "platform", "darwin")
    fake_sandbox = tmp_path / "fake_sandbox"
    fake_sandbox.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sandbox.chmod(0o700)
    fake_sips = tmp_path / "fake_sips"
    fake_sips.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sips.chmod(0o700)
    monkeypatch.setattr(media_derivatives, "SANDBOX_EXEC_BIN", str(fake_sandbox))
    monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(fake_sips))

    secret_png = _make_large_png(tmp_path / "secret_target.png", (64, 64))
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()

    class _OkProc:
        def __init__(self, stdout: bytes = b""):
            self.returncode = 0
            self._stdout = stdout
            self.stdout = None

        def communicate(self, timeout=None):
            return self._stdout, b""

        def kill(self):
            pass

        def wait(self):
            return 0

    def _run_case(mode: str) -> None:
        src = _copy_fixture("a.heic", tmp_path / f"{mode}.heic")

        def _malicious_popen(cmd, **_kwargs):
            if "-g" in cmd:
                return _OkProc(b"  pixelWidth: 240\n  pixelHeight: 120\n")
            out_path = Path(cmd[cmd.index("--out") + 1])
            if mode == "symlink":
                out_path.symlink_to(secret_png)
            else:
                os.mkfifo(out_path)
            return _OkProc()

        monkeypatch.setattr(media_derivatives.subprocess, "Popen", _malicious_popen)
        assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
        assert list(cache_dir.iterdir()) == []

    _run_case("symlink")
    if hasattr(os, "mkfifo"):
        _run_case("fifo")

    # Also prove _open_regular_file_nofollow itself rejects symlinks and FIFOs.
    direct_link = tmp_path / "direct_link.png"
    direct_link.symlink_to(secret_png)
    assert media_derivatives._open_regular_file_nofollow(direct_link) is None
    if hasattr(os, "mkfifo"):
        direct_fifo = tmp_path / "direct.fifo"
        os.mkfifo(direct_fifo)
        assert media_derivatives._open_regular_file_nofollow(direct_fifo) is None


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sips").is_file() or not Path("/usr/bin/sandbox-exec").is_file(),
    reason="requires macOS sips and sandbox-exec",
)
@pytest.mark.parametrize("width", [800, 1600])
def test_real_mac_a_photo_as_large_as_a_phone_takes_it_is_not_empty(tmp_path, monkeypatch, width):
    """Without Apple's decoder sips writes an empty picture and says nothing. A small one-coloured file does not show it."""
    from PIL import ImageChops, ImageStat

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("A_KEY_OF_HIS", "nothing of ours goes along")
    seen, started = [], subprocess.Popen
    monkeypatch.setattr(media_derivatives.subprocess, "Popen", lambda *a, **k: seen.append(k.get("env")) or started(*a, **k))
    photo, heic = tmp_path / "photo.png", tmp_path / "photo.heic"
    drawn = Image.effect_mandelbrot((4032, 3024), (-2.2, -1.2, 1.0, 1.2), 60).convert("RGB")
    drawn.paste((220, 30, 30), (0, 0, 800, 400))
    drawn.save(photo)
    subprocess.run(["/usr/bin/sips", "-s", "format", "heic", "--out", str(heic), str(photo)], check=True, capture_output=True)
    seen.clear()
    result = media_derivatives.get_or_create_image_thumbnail(heic, max_width=width)
    assert result is not None and seen and all(env is not None and "A_KEY_OF_HIS" not in env for env in seen)
    with Image.open(result.path) as shown:
        against = drawn.resize(shown.size, Image.Resampling.LANCZOS)
        assert max(ImageStat.Stat(ImageChops.difference(shown.convert("RGB"), against)).mean) < 6


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sips").is_file(),
    reason="requires macOS /usr/bin/sips",
)
def test_real_mac_sips_heic_conversion_odd_filename_orientation_and_caching(tmp_path, monkeypatch):
    """Real macOS /usr/bin/sips converts HEIC (including larger-than-original, leading-dash/odd
    filenames, and EXIF-rotated photos) into private cached WebP with correct orientation."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))

    # 1. Real HEIC fixture with leading dash and shell-special characters in its filename.
    odd_heic = _copy_fixture("a.heic", tmp_path / "-odd 'photo' $HOME `id`.heic")
    result = media_derivatives.get_or_create_image_thumbnail(odd_heic, max_width=1600)
    assert result is not None
    assert result.content_type == "image/webp"
    assert result.path.exists()
    assert result.size_bytes > 0
    assert (result.path.stat().st_mode & 0o777) == 0o600
    with Image.open(result.path) as webp:
        assert webp.format == "WEBP"
        # 240x120 must NOT be upscaled to 1600.
        assert webp.size == (240, 120)

    # No intermediate PNG or temp files left in cache dir.
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()
    assert [p.name for p in cache_dir.iterdir()] == [result.path.name]

    # Larger-than-original HEIC (compact photographic HEIC whose WebP is larger) is also kept.
    noisy_png = tmp_path / "noisy.png"
    Image.effect_noise((320, 240), 35).convert("RGB").save(noisy_png, format="PNG")
    compact_heic = tmp_path / "compact.heic"
    subprocess.run(
        ["/usr/bin/sips", "-s", "format", "heic", "-s", "formatOptions", "20", "--out", str(compact_heic), str(noisy_png)],
        check=True,
        capture_output=True,
    )
    larger_heic_result = media_derivatives.get_or_create_image_thumbnail(compact_heic, max_width=800)
    assert larger_heic_result is not None
    assert larger_heic_result.content_type == "image/webp"
    assert larger_heic_result.size_bytes > compact_heic.stat().st_size

    # 2. EXIF orientation 6 (90 deg CW): 240x120 landscape with red top-left becomes 120x240 upright with red top-right.
    raw_img = Image.new("RGB", (240, 120), (20, 20, 20))
    for x in range(60):
        for y in range(60):
            raw_img.putpixel((x, y), (255, 0, 0))
    exif = Image.Exif()
    exif[0x0112] = 6
    rot_jpg = tmp_path / "rot.jpg"
    raw_img.save(rot_jpg, format="JPEG", exif=exif)
    rot_heic = tmp_path / "rot.heic"
    subprocess.run(
        ["/usr/bin/sips", "-s", "format", "heic", "--out", str(rot_heic), str(rot_jpg)],
        check=True,
        capture_output=True,
    )
    rot_result = media_derivatives.get_or_create_image_thumbnail(rot_heic, max_width=800)
    assert rot_result is not None
    with Image.open(rot_result.path) as upright:
        assert upright.format == "WEBP"
        assert upright.size == (120, 240)
        assert upright.getexif().get(0x0112) in (None, 1)
        # Top-right corner is red; top-left is dark background.
        tr_r, tr_g, tr_b = upright.getpixel((110, 10))
        tl_r, tl_g, tl_b = upright.getpixel((10, 10))
        assert tr_r > 180 and tr_g < 60 and tr_b < 60
        assert tl_r < 60 and tl_g < 60 and tl_b < 60


def test_letter_tokens_never_decode_on_thumb_or_preview_routes(tmp_path, monkeypatch, sqlite_schema_db_factory):
    """A letter's files (tokens beginning letter_) are never decoded on the server,
    even if a client requests /thumb or /preview directly."""
    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    img_path = _copy_fixture("a.avif", tmp_path / "stranger.avif")

    # Even if a media_objects row with a letter_ token existed, derivative routes must refuse it.
    letter_tok = "letter_" + "0" * 26 + "_0"
    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        conn.execute(
            media_objects.insert().values(
                token=letter_tok,
                scope_id=scope_id,
                session_id="sess_media",
                kind="image",
                source="agent_reply",
                local_path=str(img_path.resolve()),
                file_name="stranger.avif",
                content_type="image/avif",
                created_at="2026-01-01T00:00:00Z",
            )
        )

    def _forbid_decode(*_a, **_kw):
        raise AssertionError("letter_ tokens must never invoke any image or video decoder")

    monkeypatch.setattr(media_derivatives.Image, "open", _forbid_decode)
    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _forbid_decode)
    monkeypatch.setattr(media_derivatives.subprocess, "run", _forbid_decode)

    client = ui_server.app.test_client()
    try:
        for path in (
            f"/api/media/{letter_tok}/thumb?w=800",
            f"/api/media/{letter_tok}/thumb?w=1600",
            f"/api/media/{letter_tok}/preview",
        ):
            resp = client.get(path)
            assert resp.status_code == 404
    finally:
        engine.dispose()


def test_thumb_route_serves_converted_webp_for_avif_and_heic(tmp_path, monkeypatch, sqlite_schema_db_factory):
    """End-to-end HTTP check: /api/media/<token>/thumb serves image/webp for AVIF (all hosts with
    libavif) and HEIC (on macOS with /usr/bin/sips), while /api/media/<token>?download=1 serves original."""
    ui_server, engine, _home = _setup_media_app(tmp_path, monkeypatch, sqlite_schema_db_factory)
    avif_path = _copy_fixture("a.avif", tmp_path / "photo.avif")
    heic_path = _copy_fixture("a.heic", tmp_path / "photo.heic")

    with engine.begin() as conn:
        scope_id = _seed_scope_and_session(conn)
        avif_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            source="agent_reply",
            local_path=str(avif_path.resolve()),
            file_name="photo.avif",
            content_type="image/avif",
        )
        heic_tok = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="image",
            source="agent_reply",
            local_path=str(heic_path.resolve()),
            file_name="photo.heic",
            content_type="image/heic",
        )

    client = ui_server.app.test_client()
    from PIL import features as pil_features

    try:
        if pil_features.check("avif") or sys.platform == "darwin":
            r_avif = client.get(f"/api/media/{avif_tok}/thumb?w=1600")
            assert r_avif.status_code == 200
            assert r_avif.headers["Content-Type"].startswith("image/webp")
            dl_avif = client.get(f"/api/media/{avif_tok}?download=1")
            assert dl_avif.status_code == 200
            assert dl_avif.content == avif_path.read_bytes()

        if sys.platform == "darwin" and Path("/usr/bin/sips").is_file():
            r_heic = client.get(f"/api/media/{heic_tok}/thumb?w=1600")
            assert r_heic.status_code == 200
            assert r_heic.headers["Content-Type"].startswith("image/webp")
            dl_heic = client.get(f"/api/media/{heic_tok}?download=1")
            assert dl_heic.status_code == 200
            assert dl_heic.content == heic_path.read_bytes()
    finally:
        engine.dispose()


def test_image_open_ignores_non_display_formats_across_callers(tmp_path, monkeypatch):
    """Non-display image payloads are not opened in thumbnails, avatars, or model image helpers."""
    import base64

    from core import bots
    from core.agent_core.ai import image_limits, image_recovery
    from core.media_types import registered_image_formats

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    payload = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 100 100\nshowpage\n"
    disguised = tmp_path / "picture.png"
    disguised.write_bytes(payload)

    # Confirm Pillow would otherwise identify this payload when formats= is omitted.
    with Image.open(disguised) as raw_img:
        assert raw_img.format == "EPS"

    def _forbid_process(*_a, **_kw):
        raise AssertionError("non-display format must not start a process")

    monkeypatch.setattr(subprocess, "Popen", _forbid_process)
    monkeypatch.setattr(subprocess, "run", _forbid_process)

    # 1. Media derivative thumbnail skips non-display format without spawning anything.
    assert media_derivatives.get_or_create_image_thumbnail(disguised, max_width=800) is None

    # 2. Bot avatar upload rejects non-display format.
    with pytest.raises(bots.BotError) as exc_info:
        bots.scaled_avatar_png(payload)
    assert exc_info.value.code == "bot_avatar_invalid"

    # 3. Model image fitting does not decode non-display format (passes bytes through without load/spawn).
    loaded = image_limits.fit_image(payload, "image/png")
    assert loaded.data == base64.b64encode(payload).decode("ascii")
    assert loaded.mime_type == "image/png"
    assert image_limits.png_upload(payload * 600) is None

    # 4. Image refusal check flags non-display format as unreadable without decoding it.
    assert image_recovery._suspect(base64.b64encode(payload).decode("ascii"), "image/png", None, encoded_limit=False)

    # 5. registered_image_formats ignores unregistered names without raising KeyError.
    assert registered_image_formats(("PNG", "NOT_A_REGISTERED_FORMAT")) == ("PNG",)


def test_sips_output_decoder_accepts_png_only(tmp_path, monkeypatch):
    """The second Image.open on sips output strictly accepts PNG and rejects other formats."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(media_derivatives.sys, "platform", "darwin")
    fake_sandbox = tmp_path / "fake_sandbox"
    fake_sandbox.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sandbox.chmod(0o700)
    fake_sips = tmp_path / "fake_sips"
    fake_sips.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sips.chmod(0o700)
    monkeypatch.setattr(media_derivatives, "SANDBOX_EXEC_BIN", str(fake_sandbox))
    monkeypatch.setattr(media_derivatives, "SIPS_BIN", str(fake_sips))

    src = _copy_fixture("a.heic", tmp_path / "non_png_out.heic")
    cache_dir = media_derivatives.get_media_derivatives_cache_dir()

    class _OkProc:
        def __init__(self, stdout: bytes = b""):
            self.returncode = 0
            self._stdout = stdout
            self.stdout = None

        def communicate(self, timeout=None):
            return self._stdout, b""

        def kill(self):
            pass

        def wait(self):
            return 0

    def _jpeg_out_popen(cmd, **_kwargs):
        if "-g" in cmd:
            return _OkProc(b"  pixelWidth: 240\n  pixelHeight: 120\n")
        out_path = Path(cmd[cmd.index("--out") + 1])
        Image.new("RGB", (240, 120), "teal").save(out_path, format="JPEG")
        return _OkProc()

    monkeypatch.setattr(media_derivatives.subprocess, "Popen", _jpeg_out_popen)
    assert media_derivatives.get_or_create_image_thumbnail(src, max_width=800) is None
    assert list(cache_dir.iterdir()) == []
