from __future__ import annotations

import concurrent.futures
import gzip
import os
import shutil
from pathlib import Path

import pytest

from vibe import ui_asset_archive, ui_server, ui_static_compression
from vibe.ui_compat import TEST_REMOTE_ADDR_HEADER


def _raw_request(
    client,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = {TEST_REMOTE_ADDR_HEADER: "127.0.0.1", **(headers or {})}
    with client._client.stream(method, f"http://127.0.0.1{path}", headers=req_headers) as response:
        raw = b"".join(response.iter_raw())
        return response.status_code, dict(response.headers), raw


@pytest.mark.parametrize(
    ("header", "expected_br", "expected_gzip"),
    [
        (None, 0.0, 0.0),
        ("", 0.0, 0.0),
        ("gzip, deflate, br", 1.0, 1.0),
        ("br;q=0, gzip", 0.0, 1.0),
        ("br, gzip;q=0", 1.0, 0.0),
        ("*;q=0", 0.0, 0.0),
        ("br;q=0, *", 0.0, 1.0),
        ("br;q=0, gzip;q=0, *", 0.0, 0.0),
        ("gzip;q=1.0, br;q=0.2", 0.2, 1.0),
        ("x-gzip", 0.0, 1.0),
        ("x-gzip, gzip;q=0", 0.0, 0.0),
        ("gzip, x-gzip;q=0", 0.0, 0.0),
        ("br;q=1, br;q=0", 0.0, 0.0),
        ("br;q=1.0;q=0", 0.0, 0.0),
        ("br;q=0.5;q=0.8", 0.0, 0.0),
        ("br;q=invalid, gzip;q=1.5", 0.0, 0.0),
        ("br;q=-0.5, gzip;q=nan", 0.0, 0.0),
    ],
)
def test_accept_encoding_rfc_q_values(header: str | None, expected_br: float, expected_gzip: float):
    parsed = ui_static_compression.parse_accept_encoding(header)
    assert ui_static_compression.accept_encoding_quality(parsed, "br") == expected_br
    assert ui_static_compression.accept_encoding_quality(parsed, "gzip") == expected_gzip


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, False),
        ("", False),
        ("public, max-age=31536000, immutable", False),
        ("public, max-age=3600", False),
        ("no-store, private", True),
        ("private, NO-STORE", True),
        ('private="Set-Cookie", max-age=60', True),
        ("public, foo=bar\\baz", True),
    ],
)
def test_cache_control_has_no_store_fails_closed(header: str | None, expected: bool):
    assert ui_static_compression.cache_control_has_no_store(header) is expected


@pytest.mark.parametrize(
    ("if_none_match", "etag", "expected"),
    [
        (None, 'W/"10-20-br"', False),
        ("", 'W/"10-20-br"', False),
        ("*", 'W/"10-20-br"', True),
        ('W/"10-20-br"', 'W/"10-20-br"', True),
        ('"10-20-br"', 'W/"10-20-br"', True),
        ('W/"10-20-gzip"', 'W/"10-20-br"', False),
        ('"other", W/"10-20-br", "tail"', 'W/"10-20-br"', True),
        ('"a,b", W/"10-20-br"', 'W/"10-20-br"', True),
        ("10-20-br", 'W/"10-20-br"', False),
    ],
)
def test_if_none_match_weak_matching(if_none_match: str | None, etag: str, expected: bool):
    assert ui_static_compression.if_none_match_matches(if_none_match, etag) is expected


def test_bounded_gzip_cache_reuses_invalidates_evicts_and_is_thread_safe(monkeypatch, tmp_path: Path):
    cache = ui_static_compression.BoundedGzipCache(max_entries=2, max_bytes=400)
    calls = 0
    real_compress = gzip.compress

    def counting_compress(data: bytes, compresslevel: int = 6) -> bytes:
        nonlocal calls
        calls += 1
        return real_compress(data, compresslevel=compresslevel)

    monkeypatch.setattr(ui_static_compression.gzip, "compress", counting_compress)

    f1 = tmp_path / "a.js"
    f2 = tmp_path / "b.js"
    f3 = tmp_path / "c.js"
    f1.write_bytes(b"console.log('alpha');\n" * 120)
    f2.write_bytes(b"console.log('beta');\n" * 120)
    f3.write_bytes(b"console.log('gamma');\n" * 120)

    first = cache.get_or_compress(f1, f1.stat())
    second = cache.get_or_compress(f1, f1.stat())
    assert first is not None and second == first
    assert calls == 1

    # Rewriting changes size/mtime_ns and automatically invalidates the cache key.
    f1.write_bytes(b"console.log('alpha-updated-v2');\n" * 130)
    updated = cache.get_or_compress(f1, f1.stat())
    assert updated is not None and updated != first
    assert gzip.decompress(updated) == f1.read_bytes()
    assert calls == 2

    # Filling past max_entries evicts LRU while respecting entry and byte bounds.
    assert cache.get_or_compress(f2, f2.stat()) is not None
    assert cache.get_or_compress(f3, f3.stat()) is not None
    assert cache.entry_count <= 2
    assert cache.total_bytes <= 400

    # A compressed payload exceeding max_bytes is served without evicting the cache.
    huge = tmp_path / "huge.js"
    huge.write_bytes(
        "".join(f"const v{i} = '{i:06x}_{(i * 2654435761) & 0xFFFFFFFF:08x}';\n" for i in range(250)).encode("utf-8")
    )
    before_count = cache.entry_count
    huge_gz = cache.get_or_compress(huge, huge.stat())
    assert huge_gz is not None and len(huge_gz) > 400
    assert cache.entry_count == before_count

    # Concurrent reads stay thread-safe and never exceed bounds.
    def worker(path: Path) -> bytes | None:
        return cache.get_or_compress(path, path.stat())

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, [f1, f2, f3] * 8))
    assert all(item is not None for item in results)
    assert cache.entry_count <= 2
    assert cache.total_bytes <= 400


def test_static_brotli_sidecar_negotiation_etag_304_head_and_range(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    ui_dist = tmp_path / "dist"
    assets_dir = ui_dist / "assets"
    assets_dir.mkdir(parents=True)
    raw_js = b"export const answer = 42;\n" * 150
    fake_br = b"BROTLI-SIDECAR-BYTES" * 4
    js_path = assets_dir / "index-abc123.js"
    js_path.write_bytes(raw_js)
    (assets_dir / "index-abc123.js.br").write_bytes(fake_br)

    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    client = ui_server.app.test_client()

    # 1. Browser accepting br + gzip gets precompressed .br sidecar + encoding-specific ETag.
    status, headers, body = _raw_request(client, "GET", "/assets/index-abc123.js", headers={"Accept-Encoding": "gzip, deflate, br"})
    assert status == 200
    assert body == fake_br
    assert headers["content-encoding"] == "br"
    assert headers["content-length"] == str(len(fake_br))
    assert "javascript" in headers["content-type"]
    assert headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "Accept-Encoding" in headers["vary"]
    assert "accept-ranges" not in headers
    br_etag = headers["etag"]
    assert br_etag.startswith('W/"') and br_etag.endswith('-br"')

    # 2. If-None-Match matching br ETag returns 304 Not Modified with empty body.
    status_304, headers_304, body_304 = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "gzip, deflate, br", "If-None-Match": f'"old", {br_etag}'},
    )
    assert status_304 == 304
    assert body_304 == b""
    assert headers_304["etag"] == br_etag
    assert headers_304["cache-control"] == "public, max-age=31536000, immutable"
    assert "Accept-Encoding" in headers_304["vary"]
    assert "content-encoding" not in headers_304

    # 3. br;q=0 must NOT get Brotli; falls back to cached gzip with distinct -gzip ETag.
    status_gz, headers_gz, body_gz = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br;q=0, gzip"},
    )
    assert status_gz == 200
    assert headers_gz["content-encoding"] == "gzip"
    assert gzip.decompress(body_gz) == raw_js
    gz_etag = headers_gz["etag"]
    assert gz_etag.endswith('-gzip"') and gz_etag != br_etag

    # 4. Sending -gzip ETag while negotiating br MUST NOT return 304.
    status_mismatch, headers_mismatch, body_mismatch = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br, gzip", "If-None-Match": gz_etag},
    )
    assert status_mismatch == 200
    assert headers_mismatch["content-encoding"] == "br"
    assert body_mismatch == fake_br

    # 5. gzip;q=1.0, br;q=0.2 respects RFC q-value preference for gzip.
    status_pref, headers_pref, body_pref = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "gzip;q=1.0, br;q=0.2"},
    )
    assert status_pref == 200
    assert headers_pref["content-encoding"] == "gzip"
    assert gzip.decompress(body_pref) == raw_js

    # 6. *;q=0 returns uncompressed identity with distinct identity ETag.
    status_id, headers_id, body_id = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "*;q=0"},
    )
    assert status_id == 200
    assert "content-encoding" not in headers_id
    assert body_id == raw_js
    assert headers_id["etag"] not in {br_etag, gz_etag}

    # 7. HEAD preserves empty body and exact Content-Length for selected encoding (br and gzip).
    status_hb, headers_hb, body_hb = _raw_request(
        client,
        "HEAD",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br, gzip"},
    )
    assert status_hb == 200
    assert body_hb == b""
    assert headers_hb["content-encoding"] == "br"
    assert headers_hb["content-length"] == str(len(fake_br))
    assert headers_hb["etag"] == br_etag

    status_hg, headers_hg, body_hg = _raw_request(
        client,
        "HEAD",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_hg == 200
    assert body_hg == b""
    assert headers_hg["content-encoding"] == "gzip"
    assert headers_hg["content-length"] == str(len(body_gz))
    assert headers_hg["etag"] == gz_etag

    status_h304, headers_h304, body_h304 = _raw_request(
        client,
        "HEAD",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br", "If-None-Match": "*"},
    )
    assert status_h304 == 304
    assert body_h304 == b""
    assert headers_h304["etag"] == br_etag

    # 8. Range request bypasses compression even when .br sidecar exists and aligns ETag with 200 identity.
    status_r, headers_r, body_r = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br, gzip", "Range": "bytes=0-15"},
    )
    assert status_r == 206
    assert body_r == raw_js[:16]
    assert headers_r["content-range"] == f"bytes 0-15/{len(raw_js)}"
    assert headers_r["accept-ranges"] == "bytes"
    assert headers_r["etag"] == headers_id["etag"]
    assert headers_r["last-modified"] == headers_id["last-modified"]
    assert "content-encoding" not in headers_r

    # Weak ETag in If-Range must not validate a partial range (RFC 9110 §13.1.5) -> returns full 200.
    status_if_weak, headers_if_weak, body_if_weak = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br, gzip", "Range": "bytes=0-15", "If-Range": headers_id["etag"]},
    )
    assert status_if_weak == 200
    assert body_if_weak == raw_js
    assert headers_if_weak["etag"] == headers_id["etag"]
    assert "content-encoding" not in headers_if_weak

    # Exact Last-Modified in If-Range validates the partial range -> returns 206.
    status_if_lm, headers_if_lm, body_if_lm = _raw_request(
        client,
        "GET",
        "/assets/index-abc123.js",
        headers={"Accept-Encoding": "br, gzip", "Range": "bytes=0-15", "If-Range": headers_id["last-modified"]},
    )
    assert status_if_lm == 206
    assert body_if_lm == raw_js[:16]


def test_static_security_blocks_direct_br_symlink_escape_and_index_no_store(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ui_server.device_channel_release, "SHIPS_V1", True)
    ui_dist = tmp_path / "dist"
    assets_dir = ui_dist / "assets"
    assets_dir.mkdir(parents=True)

    raw_js = b"console.log('safe');\n" * 120
    (assets_dir / "safe-111.js").write_bytes(raw_js)
    (assets_dir / "safe-111.js.br").write_bytes(b"BR" * 20)

    # Symlink sidecar escaping ui_dist/assets must NEVER be served.
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_bytes(b"TOP-SECRET-DATA")
    (assets_dir / "escape-111.js").write_bytes(raw_js)
    os.symlink(outside_secret, assets_dir / "escape-111.js.br")

    # Even if an index.html.br sidecar exists, index.html must stay no-store, no ETag, no 304, no .br.
    index_html = b"<!doctype html><html><body>" + (b"x" * 2048) + b"</body></html>"
    (ui_dist / "index.html").write_bytes(index_html)
    (ui_dist / "index.html.br").write_bytes(b"BAD-INDEX-BR")

    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    client = ui_server.app.test_client()

    # Direct .br request (including trailing slash and direct helper call) returns 404.
    assert client.get("/assets/safe-111.js.br").status_code == 404
    assert client.get("/assets/safe-111.js.br/").status_code == 404
    assert client.get("/index.html.br").status_code == 404
    assert client.get("/index.html.br/").status_code == 404
    direct_br_response = ui_static_compression.build_static_file_response(
        (assets_dir / "safe-111.js.br").resolve(),
        content_type="application/octet-stream",
        cache_control="public, max-age=31536000, immutable",
        method="GET",
        accept_encoding="gzip, br",
        if_none_match=None,
        range_header=None,
        allowed_sidecar_root=assets_dir.resolve(),
    )
    assert direct_br_response.status_code == 404

    # Symlink sidecar is ignored (falls back to identity when gzip;q=0).
    status_esc, headers_esc, body_esc = _raw_request(
        client,
        "GET",
        "/assets/escape-111.js",
        headers={"Accept-Encoding": "br, gzip;q=0"},
    )
    assert status_esc == 200
    assert "content-encoding" not in headers_esc
    assert body_esc == raw_js
    assert b"TOP-SECRET-DATA" not in body_esc

    # index.html ignores index.html.br, ignores If-None-Match: *, keeps no-store and workbench mark.
    status_idx, headers_idx, body_idx = _raw_request(
        client,
        "GET",
        "/",
        headers={"Accept-Encoding": "br, gzip;q=0", "If-None-Match": "*"},
    )
    assert status_idx == 200
    assert body_idx == index_html
    assert "content-encoding" not in headers_idx
    assert "etag" not in headers_idx
    assert headers_idx["cache-control"] == "no-store, private"
    assert headers_idx.get("x-avibe-workbench") == "1"

    # P1-1: Range + If-Range on no-store index.html must never crash with KeyError('etag').
    status_ir, headers_ir, body_ir = _raw_request(
        client,
        "GET",
        "/index.html",
        headers={"Range": "bytes=0-10", "If-Range": '"wrong"'},
    )
    assert status_ir == 200
    assert body_ir == index_html
    assert "etag" not in headers_ir
    assert headers_ir["cache-control"] == "no-store, private"

    status_ir_lm, headers_ir_lm, body_ir_lm = _raw_request(
        client,
        "GET",
        "/index.html",
        headers={"Range": "bytes=0-10", "If-Range": headers_ir["last-modified"]},
    )
    assert status_ir_lm == 206
    assert body_ir_lm == index_html[:11]
    assert "etag" not in headers_ir_lm

    # P1-3: Encoded traversal under /assets/ resolving to index.html keeps no-store, no ETag, no 304, no .br.
    status_trav, headers_trav, body_trav = _raw_request(
        client,
        "GET",
        "/assets/%2e%2e/index.html",
        headers={"Accept-Encoding": "br, gzip;q=0", "If-None-Match": "*"},
    )
    assert status_trav == 200
    assert body_trav == index_html
    assert headers_trav["cache-control"] == "no-store, private"
    assert "etag" not in headers_trav
    assert "content-encoding" not in headers_trav

    # P2-3: Real-browser Accept-Encoding: gzip, br on GET / uses cached gzip without ETag/304 or stamp bleed.
    stamps: list[str] = []
    real_token_hex = ui_server.secrets.token_hex

    def record_token_hex(nbytes: int = 32) -> str:
        token = real_token_hex(nbytes)
        stamps.append(token)
        return token

    monkeypatch.setattr(ui_server.secrets, "token_hex", record_token_hex)
    for _ in range(2):
        status_br_idx, headers_br_idx, body_br_idx = _raw_request(
            client,
            "GET",
            "/",
            headers={"Accept-Encoding": "gzip, deflate, br", "If-None-Match": "*"},
        )
        assert status_br_idx == 200
        assert headers_br_idx["content-encoding"] == "gzip"
        assert gzip.decompress(body_br_idx) == index_html
        assert headers_br_idx["cache-control"] == "no-store, private"
        assert "etag" not in headers_br_idx
        assert headers_br_idx.get("x-avibe-workbench") == "1"
    assert len(stamps) == 2 and stamps[0] != stamps[1]


def test_ui_asset_archive_preserves_and_prunes_brotli_sidecars(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    ui_dist = tmp_path / "dist"
    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    client = ui_server.app.test_client()

    def install_build(build: str) -> tuple[bytes, bytes]:
        shutil.rmtree(ui_dist, ignore_errors=True)
        assets_dir = ui_dist / "assets"
        assets_dir.mkdir(parents=True)
        raw_chunk = f"// page {build}\n".encode("utf-8") * 150
        br_chunk = f"BR-ARCHIVE-{build}".encode("utf-8") * 3
        (ui_dist / "index.html").write_text(f'<script src="/assets/index-{build}.js"></script>', encoding="utf-8")
        (assets_dir / f"index-{build}.js").write_bytes(raw_chunk)
        (assets_dir / f"Page-{build}.js").write_bytes(raw_chunk)
        (assets_dir / f"Page-{build}.js.br").write_bytes(br_chunk)
        assert client.get("/workbench/session-1").status_code == 200
        return raw_chunk, br_chunk

    _, br_111 = install_build("111")
    install_build("222")

    # Archived chunk serves its archived .br sidecar via Accept-Encoding negotiation.
    status, headers, body = _raw_request(
        client,
        "GET",
        "/assets/Page-111.js",
        headers={"Accept-Encoding": "br, gzip"},
    )
    assert status == 200
    assert headers["content-encoding"] == "br"
    assert body == br_111
    assert headers["cache-control"] == "public, max-age=31536000, immutable"

    # Direct .br access to archived sidecar is blocked.
    assert client.get("/assets/Page-111.js.br").status_code == 404
    assert ui_asset_archive.find_archived_asset("Page-111.js.br") is None

    # Installing build 333 prunes both Page-111.js and Page-111.js.br together.
    install_build("333")
    assert client.get("/assets/Page-111.js").status_code == 404
    assert not (ui_asset_archive.archived_files_dir() / "Page-111.js.br").exists()
