"""Conditional ETag caching for ``/api/media/<token>`` and streaming ``/api/files/content``."""

from __future__ import annotations

import asyncio
import builtins
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import anyio
import httpx

from core import file_browser_service as fs
from storage import media_service, settings_service
from storage.db import create_sqlite_engine
from storage.models import agent_sessions, media_objects
from tests.ui_server_test_helpers import _save_config
from vibe import ui_server

_STRONG_ETAG_RE = re.compile(r'^"[0-9a-f]{24}"$')


def _seed_media(tmp_path, monkeypatch, sqlite_schema_db_factory, *, filename: str, payload: bytes, content_type: str):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    _save_config(tmp_path / "home")
    db = tmp_path / "vibe.sqlite"
    sqlite_schema_db_factory(db)
    engine = create_sqlite_engine(db)
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)

    target = tmp_path / filename
    target.write_bytes(payload)
    now = "2026-12-13T00:00:00Z"
    with engine.begin() as conn:
        scope_id = settings_service.upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj-media-cache",
            now=now,
            supports_threads=False,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="sess_media",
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
        token = media_service.register(
            conn,
            scope_id=scope_id,
            session_id="sess_media",
            kind="file",
            source="user_upload",
            local_path=str(target.resolve()),
            file_name=filename,
            content_type=content_type,
        )
    return engine, target, token


async def test_silent_pictures_leave_both_page_pools_and_other_pictures_free(
    tmp_path, monkeypatch, sqlite_schema_db_factory,
):
    engine, target, token = _seed_media(
        tmp_path, monkeypatch, sqlite_schema_db_factory,
        filename='quiet.png', payload=b'picture', content_type='image/png',
    )
    other = tmp_path / 'other' / 'ok.png'
    other.parent.mkdir()
    other.write_bytes(b'other')
    with engine.begin() as conn:
        healthy = media_service.register(conn, scope_id=None, session_id='sess_media', kind='image',
                                         source='agent_reply', local_path=str(other.resolve()))
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(1))
    limiter = anyio.to_thread.current_default_thread_limiter()
    previous = limiter.total_tokens
    limiter.total_tokens = 1
    entered, release = asyncio.Event(), threading.Event()
    workers = []
    source = target.resolve()
    resolve = Path.resolve

    def parked(self, *args, **kwargs):
        if self == source and not release.is_set():
            workers.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(12)
        return resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', parked)
    transport = httpx.ASGITransport(app=ui_server.app, client=('127.0.0.1', 1))
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:5123') as client:
        url = f'/api/media/{token}'
        jobs = [asyncio.create_task(client.get(url + suffix)) for suffix in ('', '/thumb?w=640', '/preview')]
        try:
            await asyncio.wait_for(entered.wait(), 3)
            _, csrf, picture = await asyncio.wait_for(asyncio.gather(
                asyncio.to_thread(int), client.get('/api/csrf-token'), client.get(f'/api/media/{healthy}'),
            ), 2)
            assert csrf.status_code == 200 and picture.content == b'other'
            _, pending = await asyncio.wait(jobs, timeout=5)
            assert not pending
            assert [j.result().status_code for j in jobs] == [404, 404, 404]
            assert len(workers) == 1
            release.set()
            for _ in range(100):
                response = await client.get(url)
                if response.status_code == 200:
                    break
                await asyncio.sleep(.01)
            assert response.content == b'picture'
        finally:
            release.set()
            limiter.total_tokens = previous
            await asyncio.gather(*jobs, return_exceptions=True)
            engine.dispose()


async def test_cold_thumb_that_stats_but_cannot_open_releases_the_client_promptly(
    tmp_path, monkeypatch, sqlite_schema_db_factory,
):
    engine, target, token = _seed_media(
        tmp_path, monkeypatch, sqlite_schema_db_factory,
        filename='cold.png', payload=b'picture', content_type='image/png',
    )
    source = str(target.resolve())
    real_open = builtins.open
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def parked(path, *args, **kwargs):
        if str(path) == source:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(12)
            raise PermissionError  # The late worker must not reopen a torn-down fixture.
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', parked)
    transport = httpx.ASGITransport(app=ui_server.app, client=('127.0.0.1', 1))
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:5123') as client:
        job = asyncio.create_task(client.get(f'/api/media/{token}/thumb?w=640'))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            done, _ = await asyncio.wait([job], timeout=5)
            assert done and job.result().status_code == 404
        finally:
            release.set()
            await job
            engine.dispose()


def test_media_etag_conditional_get_mutation_range_and_security_gates(
    tmp_path, monkeypatch, sqlite_schema_db_factory,
):
    payload = bytes(range(256)) * 4
    engine, target, token = _seed_media(
        tmp_path,
        monkeypatch,
        sqlite_schema_db_factory,
        filename="clip.mp4",
        payload=payload,
        content_type="video/mp4",
    )
    try:
        client = ui_server.app.test_client()

        first = client.get(f"/api/media/{token}")
        assert first.status_code == 200
        assert first.content == payload
        assert first.headers["Cache-Control"] == "private, no-cache"
        assert first.headers["Vary"] == "Cookie"
        assert first.headers["Accept-Ranges"] == "bytes"
        assert first.headers["X-Content-Type-Options"] == "nosniff"
        assert first.headers["Referrer-Policy"] == "no-referrer"
        assert first.headers["Content-Disposition"].startswith("inline;")
        etag = first.headers["ETag"]
        assert _STRONG_ETAG_RE.match(etag)
        assert str(tmp_path) not in etag
        assert "clip.mp4" not in etag

        # JSON metadata endpoint must stay strictly private, no-store.
        meta = client.get(f"/api/media/{token}/meta")
        assert meta.status_code == 200
        assert meta.headers["Cache-Control"] == "private, no-store"

        # Exact, weak-prefix, comma-separated list, and wildcard If-None-Match -> 304.
        for inm in (etag, f"W/{etag}", f'"other-etag", W/{etag}, "another"', "*"):
            cached = client.get(f"/api/media/{token}", headers={"If-None-Match": inm})
            assert cached.status_code == 304
            assert cached.content == b""
            assert cached.headers["Cache-Control"] == "private, no-cache"
            assert cached.headers["ETag"] == etag
            assert cached.headers["Vary"] == "Cookie"
            assert cached.headers["Accept-Ranges"] == "bytes"
            assert cached.headers["X-Content-Type-Options"] == "nosniff"
            assert cached.headers["Referrer-Policy"] == "no-referrer"

        # Non-matching If-None-Match -> 200 with full body.
        miss = client.get(f"/api/media/{token}", headers={"If-None-Match": '"deadbeef0000000000000000"'})
        assert miss.status_code == 200
        assert miss.content == payload

        # download=1 changes disposition and therefore produces a distinct ETag.
        download = client.get(f"/api/media/{token}?download=1", headers={"If-None-Match": etag})
        assert download.status_code == 200
        assert download.headers["Content-Disposition"].startswith("attachment;")
        assert download.headers["ETag"] != etag

        # Range request returns 206 with Content-Range even if If-None-Match also matches.
        ranged = client.get(
            f"/api/media/{token}",
            headers={"Range": "bytes=16-47", "If-None-Match": etag},
        )
        assert ranged.status_code == 206
        assert ranged.content == payload[16:48]
        assert ranged.headers["Content-Range"] == f"bytes 16-47/{len(payload)}"
        assert ranged.headers["Cache-Control"] == "private, no-cache"
        assert ranged.headers["ETag"] == etag
        assert ranged.headers["Vary"] == "Cookie"

        multipart = client.get(f'/api/media/{token}', headers={'Range': 'bytes=0-9,40-47'})
        assert multipart.status_code == 206
        assert multipart.headers['Content-Type'].startswith('multipart/byteranges; boundary=')
        assert len(multipart.content) == int(multipart.headers['Content-Length'])
        assert payload[:10] in multipart.content and payload[40:48] in multipart.content
        assert payload[10:40] not in multipart.content

        # File mutation changes ETag so stale If-None-Match gets 200 with updated bytes.
        updated = b"mutated-video-bytes" * 64
        target.write_bytes(updated)
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        after_mutation = client.get(f"/api/media/{token}", headers={"If-None-Match": etag})
        assert after_mutation.status_code == 200
        assert after_mutation.content == updated
        new_etag = after_mutation.headers["ETag"]
        assert _STRONG_ETAG_RE.match(new_etag)
        assert new_etag != etag

        # Unauthorized caller sending the exact current ETag must NEVER get 304.
        monkeypatch.setattr(ui_server, "_request_can_read_media_row", lambda *args, **kwargs: False)
        denied = client.get(f"/api/media/{token}", headers={"If-None-Match": new_etag})
        assert denied.status_code == 404
        assert denied.headers["Cache-Control"] == "private, no-store"
        monkeypatch.undo()
        monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)

        # Revoked token sending the exact current ETag must NEVER get 304.
        with engine.begin() as conn:
            conn.execute(
                media_objects.update()
                .where(media_objects.c.token == token)
                .values(revoked_at="2026-12-13T01:00:00Z")
            )
        revoked = client.get(f"/api/media/{token}", headers={"If-None-Match": new_etag})
        assert revoked.status_code == 404
        assert revoked.headers["Cache-Control"] == "private, no-store"

        # Un-revoke, then swap target with a symlink: canonical TOCTOU gate runs before ETag.
        with engine.begin() as conn:
            conn.execute(
                media_objects.update()
                .where(media_objects.c.token == token)
                .values(revoked_at=None)
            )
        other = tmp_path / "other.mp4"
        other.write_bytes(updated)
        target.unlink()
        target.symlink_to(other)
        swapped = client.get(f"/api/media/{token}", headers={"If-None-Match": new_etag})
        assert swapped.status_code == 404
        assert swapped.headers["Cache-Control"] == "private, no-store"
    finally:
        engine.dispose()


def test_media_unauthenticated_remote_caller_with_cached_etag_gets_401(
    tmp_path, monkeypatch, sqlite_schema_db_factory,
):
    engine, _, token = _seed_media(
        tmp_path,
        monkeypatch,
        sqlite_schema_db_factory,
        filename="photo.png",
        payload=b"\x89PNG\r\n\x1a\n" + b"x" * 64,
        content_type="image/png",
    )
    try:
        client = ui_server.app.test_client()
        ok = client.get(f"/api/media/{token}")
        assert ok.status_code == 200
        etag = ok.headers["ETag"]

        remote = client.get(
            f"/api/media/{token}",
            base_url="https://alex.avibe.bot",
            environ_base={"REMOTE_ADDR": "203.0.113.10"},
            headers={"If-None-Match": etag},
        )
        assert remote.status_code == 401
        assert remote.headers["Cache-Control"] == "private, no-store"
    finally:
        engine.dispose()


def test_a_stalled_file_route_leaves_the_default_worker_for_other_requests(tmp_path, monkeypatch):
    """Park a real /files request. Successful downloads alone cannot detect pool starvation."""
    from concurrent.futures import ThreadPoolExecutor

    home = tmp_path / 'home'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    _save_config(home)
    target = tmp_path / 'file.txt'
    target.write_text('body')
    original = fs.metadata

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        entered, release = asyncio.Event(), threading.Event()

        def parked(path):
            loop.call_soon_threadsafe(entered.set)
            release.wait(8)
            return original(path)

        monkeypatch.setattr(fs, 'metadata', parked)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url='http://127.0.0.1') as client:
            request = asyncio.create_task(client.get('/api/files/meta', params={'path': str(target)}))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert await asyncio.wait_for(asyncio.to_thread(lambda: 'free'), 2) == 'free'
            finally:
                release.set()
                response = await request
            assert response.status_code == 200

    asyncio.run(run())


def test_files_content_streams_in_chunks_honors_etag_and_ranges_and_closes_fds(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    _save_config(tmp_path / "home")

    payload = (b"0123456789abcdef" * 4096) * 3 + b"tail-bytes"  # 196,618 bytes (> 3 x 64 KB chunks)
    target = tmp_path / "sample.mp4"
    target.write_bytes(payload)

    opened_streams: list[fs.FileContentStream] = []
    chunk_sizes_read: list[int] = []
    real_open = fs.open_file_content_stream

    def tracking_open(*args, **kwargs):
        stream = real_open(*args, **kwargs)
        opened_streams.append(stream)
        real_read = stream.read_chunk

        def tracking_read(chunk_size: int = fs.FILE_STREAM_CHUNK_BYTES) -> bytes:
            data = real_read(chunk_size)
            if data:
                chunk_sizes_read.append(len(data))
            return data

        stream.read_chunk = tracking_read  # type: ignore[method-assign]
        return stream

    monkeypatch.setattr(fs, "open_file_content_stream", tracking_open)

    client = ui_server.app.test_client()
    url = f"/api/files/content?path={quote(str(target), safe='')}"

    first = client.get(url)
    assert first.status_code == 200
    assert first.content == payload
    assert first.headers["Content-Length"] == str(len(payload))
    assert first.headers["Cache-Control"] == "private, no-cache"
    assert first.headers["Vary"] == "Cookie"
    assert first.headers["Accept-Ranges"] == "bytes"
    assert first.headers["X-Content-Type-Options"] == "nosniff"
    assert first.headers["Referrer-Policy"] == "no-referrer"
    assert first.headers["Content-Disposition"].startswith("inline;")
    etag = first.headers["ETag"]
    assert _STRONG_ETAG_RE.match(etag)
    assert str(tmp_path) not in etag
    assert "sample.mp4" not in etag
    # Verified multi-chunk streaming at <= 64 KB per chunk and fd closed afterwards.
    assert len(chunk_sizes_read) >= 4
    assert max(chunk_sizes_read) <= fs.FILE_STREAM_CHUNK_BYTES
    assert opened_streams[-1].closed is True

    # Sibling JSON file routes remain strictly private, no-store.
    meta = client.get(f"/api/files/meta?path={quote(str(target), safe='')}")
    assert meta.status_code == 200
    assert meta.headers["Cache-Control"] == "private, no-store"

    # Matching If-None-Match -> 304 with empty body and closed fd (zero chunks read).
    chunk_sizes_read.clear()
    for inm in (etag, f"W/{etag}", f'"miss", {etag}', "*"):
        cached = client.get(url, headers={"If-None-Match": inm})
        assert cached.status_code == 304
        assert cached.content == b""
        assert cached.headers["Cache-Control"] == "private, no-cache"
        assert cached.headers["ETag"] == etag
        assert cached.headers["Vary"] == "Cookie"
        assert cached.headers["Accept-Ranges"] == "bytes"
        assert cached.headers["X-Content-Type-Options"] == "nosniff"
        assert cached.headers["Referrer-Policy"] == "no-referrer"
        assert opened_streams[-1].closed is True
    assert chunk_sizes_read == []

    # Valid Range -> 206 Partial Content with Content-Range, Content-Length, ETag, closed fd.
    ranged = client.get(url, headers={"Range": "bytes=100-70099", "If-None-Match": etag})
    assert ranged.status_code == 206
    assert ranged.content == payload[100:70100]
    assert ranged.headers["Content-Range"] == f"bytes 100-70099/{len(payload)}"
    assert ranged.headers["Content-Length"] == "70000"
    assert ranged.headers["Cache-Control"] == "private, no-cache"
    assert ranged.headers["ETag"] == etag
    assert ranged.headers["Vary"] == "Cookie"
    assert opened_streams[-1].closed is True

    # If-Range matching -> 206; mismatching -> full 200.
    if_range_hit = client.get(url, headers={"Range": "bytes=0-15", "If-Range": etag})
    assert if_range_hit.status_code == 206
    assert if_range_hit.content == payload[:16]
    assert opened_streams[-1].closed is True

    if_range_miss = client.get(url, headers={"Range": "bytes=0-15", "If-Range": '"stale0000000000000000000"'})
    assert if_range_miss.status_code == 200
    assert if_range_miss.content == payload
    assert opened_streams[-1].closed is True

    # Invalid Range -> 416 Range Not Satisfiable, no-store.
    invalid = client.get(url, headers={"Range": f"bytes={len(payload) + 10}-"})
    assert invalid.status_code == 416
    assert invalid.headers["Content-Range"] == f"bytes */{len(payload)}"
    assert invalid.headers["Cache-Control"] == "private, no-store"

    # Mutate file -> new ETag -> old If-None-Match gets 200 with updated bytes.
    updated = b"updated-content"
    target.write_bytes(updated)
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    refreshed = client.get(url, headers={"If-None-Match": etag})
    assert refreshed.status_code == 200
    assert refreshed.content == updated
    assert refreshed.headers["ETag"] != etag
    assert opened_streams[-1].closed is True


def test_files_content_enforces_security_boundaries_and_closes_fd_on_disconnect(
    tmp_path, monkeypatch,
):
    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    _save_config(home)
    client = ui_server.app.test_client()

    # 1. Symlink swap (O_NOFOLLOW) is rejected cleanly.
    ordinary = tmp_path / "real.txt"
    ordinary.write_bytes(b"real-bytes")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"secret-bytes")
    real_open = os.open

    def swap_to_symlink(path, flags, *args, **kwargs):
        if Path(path) == ordinary:
            ordinary.unlink()
            ordinary.symlink_to(secret)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_to_symlink)
    symlink_resp = client.get(f"/api/files/content?path={quote(str(ordinary), safe='')}")
    assert symlink_resp.status_code in {400, 403, 404}
    assert symlink_resp.headers["Cache-Control"] == "private, no-store"
    monkeypatch.undo()
    monkeypatch.setenv("AVIBE_HOME", str(home))

    # 2. MAX_FILE_BYTES refusal (413).
    large = tmp_path / "large.bin"
    large.write_bytes(b"a" * 1024)
    monkeypatch.setattr(fs, "MAX_FILE_BYTES", 128)
    too_large = client.get(f"/api/files/content?path={quote(str(large), safe='')}")
    assert too_large.status_code == 413
    assert too_large.headers["Cache-Control"] == "private, no-store"
    monkeypatch.undo()
    monkeypatch.setenv("AVIBE_HOME", str(home))

    # 3. Live SQLite database file refusal (403) even with wildcard If-None-Match.
    state_dir = home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_file = state_dir / "vibe.sqlite"
    db_file.write_bytes(b"SQLite format 3\x00")
    db_resp = client.get(
        f"/api/files/content?path={quote(str(db_file), safe='')}",
        headers={"If-None-Match": "*"},
    )
    assert db_resp.status_code == 403
    assert db_resp.headers["Cache-Control"] == "private, no-store"

    # 4. Unauthenticated remote caller sending cached ETag gets 401 (never 304).
    readable = tmp_path / "readable.bin"
    readable.write_bytes(b"x" * (fs.FILE_STREAM_CHUNK_BYTES * 3))
    url = f"/api/files/content?path={quote(str(readable), safe='')}"
    ok = client.get(url)
    assert ok.status_code == 200
    etag = ok.headers["ETag"]
    remote = client.get(
        url,
        base_url="https://alex.avibe.bot",
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
        headers={"If-None-Match": etag},
    )
    assert remote.status_code == 401
    assert remote.headers["Cache-Control"] == "private, no-store"

    # 5. Client disconnect mid-stream closes fd deterministically via ASGI cancellation.
    stream = fs.open_file_content_stream(str(readable))
    from vibe.ui_files_routes import _FileContentStreamingResponse

    response = _FileContentStreamingResponse(
        stream,
        chunk_size=fs.FILE_STREAM_CHUNK_BYTES,
        status_code=200,
        media_type=stream.mime,
        headers={"Content-Length": str(stream.content_length)},
    )

    async def exercise_disconnect() -> None:
        sent_chunks = 0
        disconnect_event = asyncio.Event()

        async def receive():
            await disconnect_event.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal sent_chunks
            if message["type"] == "http.response.body" and message.get("body"):
                sent_chunks += 1
                disconnect_event.set()
                await asyncio.sleep(0)

        scope = {
            "type": "http",
            "asgi": {"spec_version": "2.3"},
            "method": "GET",
            "path": "/api/files/content",
            "headers": [],
        }
        await response(scope, receive, send)
        assert sent_chunks >= 1

    asyncio.run(exercise_disconnect())
    assert stream.closed is True
