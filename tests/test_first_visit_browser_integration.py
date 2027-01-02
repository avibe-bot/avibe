"""Real-browser (Chromium + WebKit) integration proof for S6 first-visit origin clearing.

Drives real Chromium and WebKit against a live ``uvicorn`` server hosting the
actual ``first_visit_clear.FirstVisitOriginClearMiddleware`` with an isolated
``AVIBE_HOME``, real ``V2Config``, real SQLite state, real HMAC markers, and
real ``remote_access.make_session_cookie`` credentials. Only the downstream
application routes are stubbed; every clearing, credential-recognition,
foreign-cookie-expiration, marker-stamping, and narrowed-second-belt decision
comes directly from ``vibe.first_visit_clear.FirstVisitOriginClearMiddleware``.

Run by ``scripts/check_show_router.mjs`` inside ``show-router-integration`` with
preinstalled Chromium and WebKit browsers.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
import uvicorn

from storage.importer import ensure_sqlite_state
from tests.test_remote_access_vibe_cloud import _config, _session_claims
from vibe import first_visit_clear, remote_access, ui_server

ROOT = Path(__file__).resolve().parents[1]
BROWSER_SUITE = ROOT / "tests/fixtures/first_visit_clear/browser_suite.mjs"
HOST = "home-b-app.avibe.bot"
HOME_B_INSTANCE_ID = "inst-home-b"
HOME_B_SECRET = "secret-home-b-0123456789abcdef"
HOME_A_INSTANCE_ID = "inst-home-a"
HOME_A_SECRET = "secret-home-a-9999999999999999"
WK_HOST_PREFIX = "wk_host_"

HOME_A_PAGE = b"""<!doctype html><title>Home A</title><script>
(async () => {
  localStorage.setItem('avibe.session-drafts.v1', 'former-holder-draft');
  await new Promise((resolve, reject) => {
    const req = indexedDB.open('avibe-local-store', 1);
    req.onupgradeneeded = () => req.result.createObjectStore('rows');
    req.onsuccess = () => {
      const db = req.result;
      const tx = db.transaction('rows', 'readwrite');
      tx.objectStore('rows').put({ text: 'former-holder-idb' }, 'k');
      tx.oncomplete = () => { db.close(); resolve(); };
    };
    req.onerror = () => reject(req.error);
  });
  await (await fetch('/cached-former')).text();
  const cache = await caches.open('home-a-show-cache');
  await cache.put('/p/old-share/data', new Response('former-cache-entry'));
  const reg = await navigator.serviceWorker.register('/p/old-share/sw.js', { scope: '/p/old-share/' });
  if (!reg.active) {
    const sw = reg.installing || reg.waiting;
    if (sw) {
      await new Promise((resolve) => {
        if (sw.state === 'activated') return resolve();
        sw.addEventListener('statechange', () => {
          if (sw.state === 'activated') resolve();
        });
      });
    }
  }
  window.__seededHomeA = true;
})();
</script>"""

HOME_A_SHOW_SW = b"""
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === '/p/old-share/' || url.pathname === '/p/old-share/index.html') {
    e.respondWith(new Response('<!doctype html><title>from-home-a</title><div id="who">from-home-a</div>', {
      headers: { 'content-type': 'text/html; charset=utf-8' },
    }));
  }
});
"""

HOME_B_REAL_SHOW_SW = b"""
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === '/p/live-b/ping') {
    e.respondWith(new Response('from-home-b-sw', { headers: { 'content-type': 'text/plain' } }));
  }
});
"""


def _parse_cookie_header(raw_headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, val in raw_headers:
        if key.lower() != b"cookie":
            continue
        for part in val.decode("latin-1").split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name and name not in out:
                out[name] = value.strip()
    return out


def _translate_wk_request_cookies(raw_cookie: bytes) -> bytes:
    """Undo loopback HTTP transport alias (wk_host_ -> __Host-) before the real middleware sees it."""
    parts = []
    for item in raw_cookie.decode("latin-1").split(";"):
        stripped = item.strip()
        if stripped.startswith(WK_HOST_PREFIX):
            stripped = "__Host-" + stripped[len(WK_HOST_PREFIX) :]
        parts.append(stripped)
    return "; ".join(parts).encode("latin-1")


def _translate_wk_set_cookie(raw_value: bytes) -> bytes:
    """Translate __Host- + Secure for plain-HTTP WebKit loopback transport only."""
    text = raw_value.decode("latin-1")
    if text.startswith("__Host-"):
        text = WK_HOST_PREFIX + text[len("__Host-") :]
    segments = [seg.strip() for seg in text.split(";") if seg.strip().lower() != "secure"]
    return "; ".join(segments).encode("latin-1")


@pytest.mark.asyncio
async def test_first_visit_origin_clear_real_browsers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not os.environ.get("AVIBE_SHOW_API_RUNTIME_ROOT") and not os.environ.get("AVIBE_RUN_FIRST_VISIT_BROWSER_TESTS"):
        pytest.skip("Requires preinstalled Chromium/WebKit browsers (run via show-router-integration)")

    # Verify the real production app registers FirstVisitOriginClearMiddleware inside _InstanceAddressRoleMiddleware.
    middleware_classes = [m.cls for m in ui_server.app.user_middleware]
    assert first_visit_clear.FirstVisitOriginClearMiddleware in middleware_classes
    assert ui_server._InstanceAddressRoleMiddleware in middleware_classes
    assert middleware_classes.index(ui_server._InstanceAddressRoleMiddleware) < middleware_classes.index(
        first_visit_clear.FirstVisitOriginClearMiddleware
    )

    node = shutil.which("node")
    assert node, "node is required to drive Playwright browsers"

    playwright_env = {
        key: value
        for key, value in os.environ.items()
        if key in ("PATH", "HOME", "XDG_CACHE_HOME", "DISPLAY") or key.startswith("PLAYWRIGHT_")
    }
    if "PLAYWRIGHT_BROWSERS_PATH" not in playwright_env and Path("/ms-playwright").is_dir():
        playwright_env["PLAYWRIGHT_BROWSERS_PATH"] = "/ms-playwright"

    home_dir = tmp_path / "home_b"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AVIBE_HOME", str(home_dir))
    monkeypatch.setenv("VIBE_REMOTE_HOME", str(home_dir))

    config = _config()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_kind = "personal"
    cloud.backend_url = "https://avibe.bot"
    cloud.instance_id = HOME_B_INSTANCE_ID
    cloud.instance_secret = f"dev-secret-{HOME_B_INSTANCE_ID}"
    cloud.tunnel_token = f"tunnel-{HOME_B_INSTANCE_ID}"
    cloud.public_url = f"https://{HOST}"
    cloud.redirect_uri = f"https://{HOST}/auth/callback"
    cloud.authorization_endpoint = "https://avibe.bot/oauth/authorize"
    cloud.session_secret = HOME_B_SECRET
    config.save()
    ensure_sqlite_state()

    home_b_marker = first_visit_clear.marker_value(HOME_B_SECRET, HOME_B_INSTANCE_ID, HOST)
    home_a_marker = first_visit_clear.marker_value(HOME_A_SECRET, HOME_A_INSTANCE_ID, HOST)
    home_b_session = remote_access.make_session_cookie(
        config,
        "owner@example.com",
        "usr_owner",
        session_claims=_session_claims(config),
    )

    state: dict[str, Any] = {
        "phase": "home-a",
        "drop_marker": False,
        "cached_former_hits": 0,
        "clear_events": [],
    }

    async def send_bytes(send: Any, status: int, headers: list[tuple[bytes, bytes]], body: bytes) -> None:
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def home_a_app(scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path") or "/"
        if path == "/cached-former":
            state["cached_former_hits"] += 1
            await send_bytes(
                send,
                200,
                [
                    (b"content-type", b"text/plain"),
                    (b"cache-control", b"private, max-age=31536000, immutable"),
                ],
                b"former-cached-bytes",
            )
            return
        if path == "/p/old-share/sw.js":
            await send_bytes(
                send,
                200,
                [(b"content-type", b"text/javascript; charset=utf-8"), (b"cache-control", b"no-store")],
                HOME_A_SHOW_SW,
            )
            return
        await send_bytes(
            send,
            200,
            [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"cache-control", b"no-store"),
                (b"set-cookie", first_visit_clear.marker_cookie_header(home_a_marker)),
                (b"set-cookie", b"vibe_csrf_token=former-csrf-planted; Path=/; Secure; SameSite=Strict"),
                (b"set-cookie", b"former_planted=big-stale-value; Path=/; Secure; SameSite=Lax"),
            ],
            HOME_A_PAGE,
        )

    async def home_b_downstream(scope: Any, receive: Any, send: Any) -> None:
        """Minimal downstream app stubbed behind the REAL FirstVisitOriginClearMiddleware."""
        path = scope.get("path") or "/"
        cookies = _parse_cookie_header(list(scope.get("headers") or ()))

        if path == "/cached-former":
            state["cached_former_hits"] += 1
            await send_bytes(
                send,
                200,
                [
                    (b"content-type", b"text/plain"),
                    (b"cache-control", b"private, max-age=31536000, immutable"),
                ],
                b"former-cached-bytes",
            )
            return
        if path == "/p/old-share/sw.js":
            await send_bytes(
                send,
                404,
                [(b"content-type", b"text/plain"), (b"cache-control", b"no-store")],
                b"not found",
            )
            return
        if path == "/p/live-b/sw.js":
            await send_bytes(
                send,
                200,
                [(b"content-type", b"text/javascript; charset=utf-8"), (b"cache-control", b"no-store")],
                HOME_B_REAL_SHOW_SW,
            )
            return
        if path == "/auth/login":
            oauth_cookie = f"{ui_server.REMOTE_OAUTH_COOKIE_NAME}=ok-state; Path=/; HttpOnly; Secure; SameSite=Lax"
            await send_bytes(
                send,
                302,
                [
                    (b"location", b"/auth/callback?state=ok-state"),
                    (b"set-cookie", oauth_cookie.encode("ascii")),
                ],
                b"",
            )
            return
        if path == "/auth/callback":
            qs = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
            state_param = (qs.get("state") or [""])[0]
            state_cookie = cookies.get(ui_server.REMOTE_OAUTH_COOKIE_NAME, "")
            if not state_cookie or state_cookie != state_param:
                await send_bytes(send, 400, [(b"content-type", b"text/plain")], b"invalid_oauth_state")
                return
            session_hdr = (
                f"{remote_access.SESSION_COOKIE_NAME}={home_b_session}; "
                "Path=/; HttpOnly; Secure; SameSite=Lax"
            )
            await send_bytes(
                send,
                302,
                [
                    (b"location", b"/?signed_in=1"),
                    (b"set-cookie", session_hdr.encode("ascii")),
                    (b"set-cookie", b"vibe_csrf_token=live-home-b-csrf; Path=/; Secure; SameSite=Strict"),
                ],
                b"",
            )
            return
        if path == "/new-device":
            await send_bytes(
                send,
                200,
                [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store")],
                (
                    b"<!doctype html><title>New Device</title><div id='secret'></div><script>"
                    b"document.getElementById('secret').textContent = location.hash;</script>"
                ),
            )
            return
        if path == "/p/old-share/":
            await send_bytes(
                send,
                404,
                [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store")],
                b"<!doctype html><title>Not Found</title><div id='who'>home-b-404</div>",
            )
            return

        # Home B main page (check real session cookie via real remote_access.parse_session_identity).
        raw_session = cookies.get(remote_access.SESSION_COOKIE_NAME)
        authed = bool(raw_session and remote_access.parse_session_identity(config, raw_session, allow_revoked=True))
        body = (
            f"<!doctype html><title>Home B</title>"
            f"<div id='who'>home-b</div><div id='authed'>{'yes' if authed else 'no'}</div>"
        ).encode("utf-8")
        await send_bytes(
            send,
            200,
            [(b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store")],
            body,
        )

    # THE REAL PRODUCTION MIDDLEWARE UNDER TEST.
    real_home_b_middleware = first_visit_clear.FirstVisitOriginClearMiddleware(home_b_downstream)

    def make_transport_app(*, webkit_http_cookies: bool) -> Any:
        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return
            path = scope.get("path") or "/"
            raw_headers = list(scope.get("headers") or ())
            is_sw = any(
                k.lower() == b"service-worker" and v.decode("latin-1").strip().lower() == "script"
                for k, v in raw_headers
            )

            forwarded_headers: list[tuple[bytes, bytes]] = []
            for k, v in raw_headers:
                kl = k.lower()
                if kl == b"host":
                    continue
                if kl == b"cookie" and webkit_http_cookies:
                    v = _translate_wk_request_cookies(v)
                forwarded_headers.append((k, v))
            forwarded_headers.append((b"host", HOST.encode("ascii")))
            forwarded_scope = {**scope, "scheme": "https", "headers": forwarded_headers}

            async def observing_send(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    hdrs = list(message.get("headers") or ())
                    if any(k.lower() == b"clear-site-data" for k, _ in hdrs):
                        state["clear_events"].append(f"SW:{path}" if is_sw else path)
                    out_hdrs: list[tuple[bytes, bytes]] = []
                    for k, v in hdrs:
                        if k.lower() == b"set-cookie":
                            if state["drop_marker"] and v.startswith(
                                f"{first_visit_clear.ORIGIN_MARKER_COOKIE}=".encode("ascii")
                            ):
                                continue
                            if webkit_http_cookies:
                                v = _translate_wk_set_cookie(v)
                        out_hdrs.append((k, v))
                    message = {**message, "headers": out_hdrs}
                await send(message)

            target = home_a_app if state["phase"] == "home-a" else real_home_b_middleware
            await target(forwarded_scope, receive, observing_send)

        return app

    async def handle_control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.read(65536)
            head, _, body = raw.partition(b"\r\n\r\n")
            first_line = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            if first_line.startswith("POST /control "):
                payload = json.loads(body.decode("utf-8") or "{}")
                if "phase" in payload:
                    state["phase"] = payload["phase"]
                if "enabled" in payload:
                    monkeypatch.setattr(first_visit_clear, "ENABLED", bool(payload["enabled"]))
                if "drop_marker" in payload:
                    state["drop_marker"] = bool(payload["drop_marker"])
                if payload.get("reset"):
                    state["cached_former_hits"] = 0
                    state["clear_events"] = []
            resp_body = json.dumps(
                {
                    "phase": state["phase"],
                    "enabled": first_visit_clear.ENABLED,
                    "drop_marker": state["drop_marker"],
                    "cached_former_hits": state["cached_former_hits"],
                    "clear_events": list(state["clear_events"]),
                }
            ).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(resp_body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + resp_body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    control_server = await asyncio.start_server(handle_control, "127.0.0.1", 0)
    control_port = control_server.sockets[0].getsockname()[1]

    with socket.socket() as ch_sock, socket.socket() as wk_sock:
        ch_sock.bind(("127.0.0.1", 0))
        ch_port = ch_sock.getsockname()[1]
        wk_sock.bind(("127.0.0.1", 0))
        wk_port = wk_sock.getsockname()[1]

        ch_server = uvicorn.Server(
            uvicorn.Config(
                make_transport_app(webkit_http_cookies=False),
                host="127.0.0.1",
                port=ch_port,
                lifespan="off",
                log_level="error",
            )
        )
        wk_server = uvicorn.Server(
            uvicorn.Config(
                make_transport_app(webkit_http_cookies=True),
                host="127.0.0.1",
                port=wk_port,
                lifespan="off",
                log_level="error",
            )
        )
        ch_task = asyncio.create_task(ch_server.serve(sockets=[ch_sock]))
        wk_task = asyncio.create_task(wk_server.serve(sockets=[wk_sock]))
        try:
            for _ in range(100):
                if ch_server.started and wk_server.started:
                    break
                await asyncio.sleep(0.02)
            assert ch_server.started and wk_server.started

            manifest_path = tmp_path / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "chromiumOrigin": f"http://localhost:{ch_port}",
                        "webkitOrigin": f"http://localhost:{wk_port}",
                        "controlUrl": f"http://127.0.0.1:{control_port}",
                        "markerCookie": first_visit_clear.ORIGIN_MARKER_COOKIE,
                        "sessionCookie": remote_access.SESSION_COOKIE_NAME,
                        "wkHostPrefix": WK_HOST_PREFIX,
                        "homeBMarker": home_b_marker,
                        "homeBSession": home_b_session,
                    }
                ),
                encoding="utf-8",
            )

            proc = await asyncio.to_thread(
                subprocess.run,
                [node, str(BROWSER_SUITE), "--manifest", str(manifest_path)],
                cwd=str(ROOT),
                env=playwright_env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                pytest.fail(
                    f"Real-browser first-visit clear suite failed (exit {proc.returncode}):\n"
                    f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
        finally:
            control_server.close()
            await control_server.wait_closed()
            ch_server.should_exit = True
            wk_server.should_exit = True
            await asyncio.wait_for(ch_task, 10)
            await asyncio.wait_for(wk_task, 10)
