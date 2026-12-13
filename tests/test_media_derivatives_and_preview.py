"""Tests for disk-cached media derivatives and /api/media/{token}/{thumb,preview} routes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import threading
import time

from PIL import Image
import pytest

from core import media_derivatives
from storage import media_service, settings_service
from storage.db import create_sqlite_engine
from storage.models import agent_sessions, media_objects
from tests.ui_server_test_helpers import _save_config, csrf_headers


@pytest.fixture(autouse=True)
def _clear_negative_cache():
    with media_derivatives._NEGATIVE_CACHE_LOCK:
        media_derivatives._NEGATIVE_CACHE.clear()
    yield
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
    orig_preview = ui_media_preview_routes.get_or_create_video_preview

    def _swap_before_thumb(path: Path, **kwargs):
        path.unlink()
        path.symlink_to(secret)
        return orig_thumb(path, **kwargs)

    def _swap_before_preview(path: Path, **kwargs):
        path.unlink()
        path.symlink_to(secret)
        return orig_preview(path, **kwargs)

    monkeypatch.setattr(ui_media_preview_routes, "get_or_create_image_thumbnail", _swap_before_thumb)
    monkeypatch.setattr(ui_media_preview_routes, "get_or_create_video_preview", _swap_before_preview)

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
