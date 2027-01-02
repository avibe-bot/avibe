"""One-time first-visit browser origin clearing on an active managed address (S6 / point g)."""

from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from config.v2_config import V2Config
from core.show_pages import ACCESS_ENTRY_KIND_EMAIL, ShowAccessEntry
from storage import device_proofs, known_devices
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import remote_known_devices
from tests.test_remote_access_vibe_cloud import _config, _session_claims
from vibe import first_visit_clear, remote_access, runtime, show_identity, ui_server
from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY

HOST = "home-b-app.avibe.bot"
OTHER_HOST = "home-a-app.avibe.bot"
NAV_HEADERS = {
    "Host": HOST,
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Accept": "text/html,application/xhtml+xml",
}


def _make_home_config(
    *,
    host: str = HOST,
    instance_id: str = "inst-home-b",
    session_secret: str = "secret-home-b-0123456789abcdef",
) -> V2Config:
    config = _config()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_kind = "personal"
    cloud.backend_url = "https://avibe.bot"
    cloud.instance_id = instance_id
    cloud.instance_secret = f"dev-secret-{instance_id}"
    cloud.tunnel_token = f"tunnel-{instance_id}"
    cloud.public_url = f"https://{host}"
    cloud.redirect_uri = f"https://{host}/auth/callback"
    cloud.authorization_endpoint = "https://avibe.bot/oauth/authorize"
    cloud.session_secret = session_secret
    return config


def _configure_home(
    monkeypatch: pytest.MonkeyPatch,
    home_dir: Path,
    *,
    host: str = HOST,
    instance_id: str = "inst-home-b",
    session_secret: str = "secret-home-b-0123456789abcdef",
) -> V2Config:
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AVIBE_HOME", str(home_dir))
    monkeypatch.setenv("VIBE_REMOTE_HOME", str(home_dir))
    config = _make_home_config(host=host, instance_id=instance_id, session_secret=session_secret)
    config.save()
    return config


def _extract_set_cookies(response) -> list[str]:
    return [value for key, value in response.headers.multi_items() if key.lower() == "set-cookie"]


def _marker_from_response(response) -> str | None:
    prefix = f"{first_visit_clear.ORIGIN_MARKER_COOKIE}="
    for raw in _extract_set_cookies(response):
        if raw.startswith(prefix):
            return raw[len(prefix) :].split(";", 1)[0]
    return None


@pytest.fixture()
def home_b(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> V2Config:
    ui_dist = tmp_path / "ui_dist"
    ui_dist.mkdir()
    (ui_dist / "index.html").write_text("<!doctype html><title>Home B</title>", encoding="utf-8")
    (ui_dist / "push-sw.js").write_text("self.addEventListener('push', () => {});", encoding="utf-8")
    assets = ui_dist / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('ok');", encoding="utf-8")
    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    monkeypatch.setattr(first_visit_clear, "ENABLED", True)
    config = _configure_home(monkeypatch, tmp_path / "home_b")
    ensure_sqlite_state()
    yield config


def _client() -> TestClient:
    # Instantiate without entering lifespan so background cloud reporters do not start in unit tests.
    return TestClient(ui_server.app, base_url=f"https://{HOST}", raise_server_exceptions=False)


def test_first_top_level_navigation_clears_once_then_marker_skips(home_b: V2Config) -> None:
    client = _client()
    first = client.get("/", headers=NAV_HEADERS, follow_redirects=False)
    assert first.status_code == 200
    assert first.headers.get("clear-site-data") == '"cache", "storage"'
    assert '"cookies"' not in (first.headers.get("clear-site-data") or "")
    assert '"*"' not in (first.headers.get("clear-site-data") or "")
    assert first.headers.get("cache-control") == "no-store"

    set_cookies = _extract_set_cookies(first)
    marker_headers = [c for c in set_cookies if c.startswith(f"{first_visit_clear.ORIGIN_MARKER_COOKIE}=")]
    assert len(marker_headers) == 1
    assert "Path=/" in marker_headers[0]
    assert "HttpOnly" in marker_headers[0]
    assert "Secure" in marker_headers[0]
    assert "SameSite=Lax" in marker_headers[0]
    assert "Domain=" not in marker_headers[0]

    marker = _marker_from_response(first)
    assert marker is not None and marker.startswith("v1.")

    # Second navigation presenting the stamped marker: no clearing, no redundant Set-Cookie.
    second = client.get(
        "/",
        headers={**NAV_HEADERS, "Cookie": f"{first_visit_clear.ORIGIN_MARKER_COOKIE}={marker}"},
        follow_redirects=False,
    )
    assert second.status_code == 200
    assert "clear-site-data" not in second.headers
    assert _marker_from_response(second) is None


def test_foreign_marker_from_former_holder_still_clears_and_restamps(home_b: V2Config) -> None:
    foreign_markers = [
        first_visit_clear.marker_value("secret-home-a-9999999999999999", "inst-home-a", HOST),
        first_visit_clear.marker_value("secret-home-b-0123456789abcdef", "inst-home-a", HOST),
        first_visit_clear.marker_value("secret-home-b-0123456789abcdef", "inst-home-b", OTHER_HOST),
        "v1.not-a-valid-hmac",
    ]

    for bad in foreign_markers:
        client = _client()
        resp = client.get(
            "/",
            headers={**NAV_HEADERS, "Cookie": f"{first_visit_clear.ORIGIN_MARKER_COOKIE}={bad}"},
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert resp.headers.get("clear-site-data") == '"cache", "storage"'
        new_marker = _marker_from_response(resp)
        assert new_marker is not None and new_marker != bad


def test_qualifying_top_level_navigations_include_login_mail_link_and_404_show(home_b: V2Config) -> None:
    # Mail link (/new-device): cleared and stamped.
    mail_link = _client().get("/new-device", headers=NAV_HEADERS, follow_redirects=False)
    assert mail_link.status_code == 200
    assert mail_link.headers.get("clear-site-data") == '"cache", "storage"'
    assert _marker_from_response(mail_link) is not None

    # Unknown former Show Page (/p/<old-share>/ -> 404): cleared and stamped.
    old_show = _client().get("/p/oldshare123/", headers=NAV_HEADERS, follow_redirects=False)
    assert old_show.status_code == 404
    assert old_show.headers.get("clear-site-data") == '"cache", "storage"'
    assert _marker_from_response(old_show) is not None

    # GET /auth/login: cleared and stamped, preserving OAuth cookies set on the same 302.
    login = _client().get("/auth/login", headers=NAV_HEADERS, follow_redirects=False)
    assert login.status_code in {302, 303}
    assert login.headers.get("clear-site-data") == '"cache", "storage"'
    cookies = _extract_set_cookies(login)
    assert any(c.startswith(f"{first_visit_clear.ORIGIN_MARKER_COOKIE}=") for c in cookies)
    assert any(c.startswith(f"{ui_server.REMOTE_OAUTH_COOKIE_NAME}=") for c in cookies)
    assert any(c.startswith(f"{ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME}=") for c in cookies)


def test_fallback_without_fetch_metadata_headers(home_b: V2Config) -> None:
    # Older browser sending Accept: text/html without Sec-Fetch-* clears.
    html_nav = _client().get("/", headers={"Host": HOST, "Accept": "text/html,*/*"}, follow_redirects=False)
    assert html_nav.status_code == 200
    assert html_nav.headers.get("clear-site-data") == '"cache", "storage"'

    # Agent/CLI Markdown or JSON request without Sec-Fetch-* does NOT clear.
    md_read = _client().get(
        "/p/oldshare123/",
        headers={"Host": HOST, "Accept": "text/markdown"},
        follow_redirects=False,
    )
    assert "clear-site-data" not in md_read.headers
    assert _marker_from_response(md_read) is None


@pytest.mark.parametrize(
    ("method", "path", "extra_headers"),
    [
        ("GET", "/auth/callback?code=x&state=y", {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}),
        ("GET", "/auth/show-identity/callback", {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}),
        ("GET", "/remote/claim/callback", {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}),
        ("GET", "/", {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}),
        ("GET", "/api/session", {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}),
        (
            "GET",
            "/api/inbox?platform=avibe&limit=1&counts_only=1",
            {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty", "X-Avibe-Background-Push": "1"},
        ),
        ("GET", "/assets/app.js", {"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"}),
        ("GET", "/push-sw.js", {"Service-Worker": "script"}),
        ("HEAD", "/", {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}),
        ("POST", "/auth/logout", {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}),
    ],
)
def test_non_qualifying_requests_never_clear(
    home_b: V2Config, method: str, path: str, extra_headers: dict[str, str]
) -> None:
    resp = _client().request(method, path, headers={"Host": HOST, **extra_headers}, follow_redirects=False)
    assert "clear-site-data" not in resp.headers
    assert _marker_from_response(resp) is None


@pytest.mark.parametrize("non_managed_host", ["localhost", "127.0.0.1:5123", "192.168.1.50", "avibe.example.com"])
def test_local_and_custom_hosts_never_clear(home_b: V2Config, non_managed_host: str) -> None:
    client = TestClient(ui_server.app, base_url=f"http://{non_managed_host}", raise_server_exceptions=False)
    resp = client.get(
        "/",
        headers={
            "Host": non_managed_host,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Accept": "text/html",
        },
        follow_redirects=False,
    )
    assert "clear-site-data" not in resp.headers
    assert _marker_from_response(resp) is None


def test_knows_this_instance_via_session_cookie_preserves_storage_and_stamps(
    home_b: V2Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_cookie = remote_access.make_session_cookie(
        home_b,
        "owner@example.com",
        "usr_owner",
        session_claims=_session_claims(home_b),
    )
    with monkeypatch.context() as mp:
        foreign_cfg = _configure_home(
            mp,
            tmp_path / "home_a",
            host=HOST,
            instance_id="inst-home-a",
            session_secret="secret-home-a-9999999999999999",
        )
        ensure_sqlite_state()
        foreign_session = remote_access.make_session_cookie(
            foreign_cfg,
            "former@example.com",
            "usr_former",
            session_claims=_session_claims(foreign_cfg),
        )

    # Valid session of Home B -> NO Clear-Site-Data, marker silently stamped.
    known = _client().get(
        "/",
        headers={**NAV_HEADERS, "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={session_cookie}"},
        follow_redirects=False,
    )
    assert known.status_code == 200
    assert "clear-site-data" not in known.headers
    assert _marker_from_response(known) is not None

    # Foreign session from Home A -> CLEARED and stamped with Home B's marker.
    foreign = _client().get(
        "/",
        headers={**NAV_HEADERS, "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={foreign_session}"},
        follow_redirects=False,
    )
    assert foreign.status_code == 200
    assert foreign.headers.get("clear-site-data") == '"cache", "storage"'
    assert _marker_from_response(foreign) is not None


def test_knows_this_instance_via_show_guest_cookie_and_rejects_foreign(
    home_b: V2Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share_id = "guestshare1"
    guest_cookie_name = show_identity.show_guest_cookie_name(share_id)
    valid_lease = show_identity.make_show_guest_lease(
        home_b,
        request_host=HOST,
        page_id="ses_page_1",
        share_id=share_id,
        normalized_email="guest@example.com",
        grant=ShowAccessEntry(kind=ACCESS_ENTRY_KIND_EMAIL, value="guest@example.com"),
    )
    with monkeypatch.context() as mp:
        foreign_cfg = _configure_home(
            mp,
            tmp_path / "home_a_show",
            host=HOST,
            instance_id="inst-home-a",
            session_secret="secret-home-a-9999999999999999",
        )
        foreign_lease = show_identity.make_show_guest_lease(
            foreign_cfg,
            request_host=HOST,
            page_id="ses_page_a",
            share_id=share_id,
            normalized_email="former-guest@example.com",
            grant=ShowAccessEntry(kind=ACCESS_ENTRY_KIND_EMAIL, value="former-guest@example.com"),
        )

    known = _client().get(
        f"/p/{share_id}/",
        headers={**NAV_HEADERS, "Cookie": f"{guest_cookie_name}={valid_lease}"},
        follow_redirects=False,
    )
    assert "clear-site-data" not in known.headers
    assert _marker_from_response(known) is not None

    foreign = _client().get(
        f"/p/{share_id}/",
        headers={**NAV_HEADERS, "Cookie": f"{guest_cookie_name}={foreign_lease}"},
        follow_redirects=False,
    )
    assert foreign.headers.get("clear-site-data") == '"cache", "storage"'
    assert _marker_from_response(foreign) is not None


def test_knows_this_instance_via_device_proof_and_rejects_revoked_or_foreign(home_b: V2Config) -> None:
    binding = remote_access.device_binding(home_b)
    secret = home_b.remote_access.vibe_cloud.session_secret
    now = int(time.time())
    live_proof = secrets.token_urlsafe(32)
    revoked_proof = secrets.token_urlsafe(32)
    foreign_proof = secrets.token_urlsafe(32)

    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO remote_device_proofs("
            "id,digest,binding,generation,subject,email,confirmed_role,access_source,"
            "kind,display_name,custody,first_used_at,last_used_at,renewed_at,revoked_at,preexisting) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "prf-live",
                device_proofs._digest(secret, live_proof),
                binding,
                "gen1",
                "usr_owner",
                "owner@example.com",
                "owner",
                "owner",
                "browser",
                "Chrome",
                "cookie",
                now,
                now,
                now,
                None,
                0,
            ),
        )
        conn.exec_driver_sql(
            "INSERT INTO remote_device_proofs("
            "id,digest,binding,generation,subject,email,confirmed_role,access_source,"
            "kind,display_name,custody,first_used_at,last_used_at,renewed_at,revoked_at,preexisting) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "prf-revoked",
                device_proofs._digest(secret, revoked_proof),
                binding,
                "gen1",
                "usr_owner",
                "owner@example.com",
                "owner",
                "owner",
                "browser",
                "Chrome",
                "cookie",
                now,
                now,
                now,
                now,
                0,
            ),
        )

    known = _client().get(
        "/",
        headers={**NAV_HEADERS, "Cookie": f"{device_proofs.COOKIE}={live_proof}"},
        follow_redirects=False,
    )
    assert "clear-site-data" not in known.headers
    assert _marker_from_response(known) is not None

    for bad in (revoked_proof, foreign_proof):
        resp = _client().get(
            "/",
            headers={**NAV_HEADERS, "Cookie": f"{device_proofs.COOKIE}={bad}"},
            follow_redirects=False,
        )
        assert resp.headers.get("clear-site-data") == '"cache", "storage"'


def test_knows_this_instance_via_remembered_device_cookie_and_rejects_gone_or_foreign(home_b: V2Config) -> None:
    binding = remote_access.device_binding(home_b)
    now = int(time.time())
    live_device = secrets.token_urlsafe(24)
    gone_device = secrets.token_urlsafe(24)
    foreign_device = secrets.token_urlsafe(24)

    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            remote_known_devices.insert().values(
                key="kd-live",
                binding=binding,
                subject="usr_owner",
                email="owner@example.com",
                browser=known_devices.browser_hash(live_device),
                session_id=None,
                device_id="dev-1",
                kind="browser",
                display_name="Safari",
                standing=known_devices.SEEN,
                recorded=1,
                first_at=now,
                last_seen=now,
            )
        )
        conn.execute(
            remote_known_devices.insert().values(
                key="kd-gone",
                binding=binding,
                subject="usr_owner",
                email="owner@example.com",
                browser=known_devices.browser_hash(gone_device),
                session_id=None,
                device_id="dev-2",
                kind="browser",
                display_name="Safari",
                standing=known_devices.GONE,
                recorded=1,
                first_at=now,
                last_seen=now,
            )
        )

    known = _client().get(
        "/",
        headers={**NAV_HEADERS, "Cookie": f"{ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME}={live_device}"},
        follow_redirects=False,
    )
    assert "clear-site-data" not in known.headers
    assert _marker_from_response(known) is not None

    for bad in (gone_device, foreign_device):
        resp = _client().get(
            "/",
            headers={**NAV_HEADERS, "Cookie": f"{ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME}={bad}"},
            follow_redirects=False,
        )
        assert resp.headers.get("clear-site-data") == '"cache", "storage"'


def test_narrowed_second_belt_replaces_missing_workers_but_preserves_served_show_worker(
    home_b: V2Config,
) -> None:
    # 1. Missing Show Page worker on /p/<unknown>/sw.js -> self-unregistering worker + Clear-Site-Data.
    missing_public = _client().get(
        "/p/former-share-xyz/sw.js",
        headers={"Host": HOST, "Service-Worker": "script"},
        follow_redirects=False,
    )
    assert missing_public.status_code == 200
    assert missing_public.headers.get("content-type", "").startswith("text/javascript")
    assert missing_public.headers.get("cache-control") == "no-store"
    assert missing_public.headers.get("clear-site-data") == '"cache", "storage"'
    assert b"self.registration.unregister()" in missing_public.content

    # Same missing Show Page worker when browser already has Home B's marker:
    # still returns self-unregistering worker (belt for browsers ignoring Clear-Site-Data),
    # without re-sending Clear-Site-Data.
    marker = first_visit_clear.marker_value(
        home_b.remote_access.vibe_cloud.signing_secret,
        home_b.remote_access.vibe_cloud.instance_id,
        HOST,
    )
    missing_marked = _client().get(
        "/p/former-share-xyz/sw.js",
        headers={
            "Host": HOST,
            "Service-Worker": "script",
            "Cookie": f"{first_visit_clear.ORIGIN_MARKER_COOKIE}={marker}",
        },
        follow_redirects=False,
    )
    assert missing_marked.status_code == 200
    assert b"self.registration.unregister()" in missing_marked.content
    assert "clear-site-data" not in missing_marked.headers

    # Unauthenticated /show/<old-session>/sw.js from unknown browser -> self-unregistering worker (no oracle).
    old_private = _client().get(
        "/show/ses_former_abc/sw.js",
        headers={"Host": HOST, "Service-Worker": "script"},
        follow_redirects=False,
    )
    assert old_private.status_code == 200
    assert b"self.registration.unregister()" in old_private.content
    assert old_private.headers.get("clear-site-data") == '"cache", "storage"'

    # /push-sw.js itself is NEVER replaced by the second belt.
    push_sw = _client().get(
        "/push-sw.js",
        headers={"Host": HOST, "Service-Worker": "script"},
        follow_redirects=False,
    )
    assert push_sw.status_code == 200
    assert b"self.addEventListener('push'" in push_sw.content
    assert b"unregister" not in push_sw.content
    assert "clear-site-data" not in push_sw.headers

    # 2. A real Show Page worker that THIS home serves (200) passes through untouched!
    real_worker_body = b"self.addEventListener('fetch', () => {}); // home-b-show-worker"

    async def inner_serves_real_worker(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/javascript; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": real_worker_body})

    wrapped = first_visit_clear.FirstVisitOriginClearMiddleware(inner_serves_real_worker)
    raw_client = TestClient(wrapped, base_url=f"https://{HOST}")
    served = raw_client.get(
        "/p/real-home-b-share/sw.js",
        headers={"Host": HOST, "Service-Worker": "script"},
    )
    assert served.status_code == 200
    assert served.content == real_worker_body
    assert "clear-site-data" not in served.headers


def test_hook_failure_never_costs_a_response(
    home_b: V2Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="vibe.first_visit_clear")

    # Failure during evaluation.
    def boom_eval(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected evaluation failure")

    with monkeypatch.context() as mp:
        mp.setattr(first_visit_clear, "evaluate_managed_request", boom_eval)
        resp = _client().get("/", headers=NAV_HEADERS, follow_redirects=False)
        assert resp.status_code == 200
        assert b"Home B" in resp.content
        assert "clear-site-data" not in resp.headers
    assert any("first-visit origin clear check failed" in r.message for r in caplog.records)

    # Failure during header attachment.
    caplog.clear()

    def boom_headers(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected header failure")

    with monkeypatch.context() as mp:
        mp.setattr(first_visit_clear, "_with_origin_headers", boom_headers)
        resp = _client().get("/", headers=NAV_HEADERS, follow_redirects=False)
        assert resp.status_code == 200
        assert b"Home B" in resp.content
        assert "clear-site-data" not in resp.headers
    assert any("first-visit origin clear header attachment failed" in r.message for r in caplog.records)


def test_db_migration_or_5xx_never_clears(home_b: V2Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # Browser with a device cookie during DB migration -> skip clearing (never wipe a possibly known browser).
    with monkeypatch.context() as mp:
        mp.setattr(runtime, "database_migration_in_progress", lambda: True)
        resp = _client().get(
            "/",
            headers={**NAV_HEADERS, "Cookie": f"{ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME}=opaque-token"},
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert "clear-site-data" not in resp.headers
        assert _marker_from_response(resp) is None

    # 5xx response from inner app -> never attach Clear-Site-Data or stamp marker.
    async def inner_503(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 503, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"unavailable"})

    wrapped = first_visit_clear.FirstVisitOriginClearMiddleware(inner_503)
    raw_client = TestClient(wrapped, base_url=f"https://{HOST}")
    resp = raw_client.get("/", headers=NAV_HEADERS)
    assert resp.status_code == 503
    assert "clear-site-data" not in resp.headers
    assert _marker_from_response(resp) is None


def test_direct_ingress_on_active_managed_host_is_also_cleared_once(home_b: V2Config) -> None:
    async def inner_ok(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
        await send({"type": "http.response.body", "body": b"<!doctype html>ok"})

    wrapped = first_visit_clear.FirstVisitOriginClearMiddleware(inner_ok)

    async def inject_direct(scope: Any, receive: Any, send: Any) -> None:
        scope = {**scope, DIRECT_INGRESS_SCOPE_KEY: {"peer": "direct-peer-1"}}
        await wrapped(scope, receive, send)

    raw_client = TestClient(inject_direct, base_url=f"https://{HOST}")
    first = raw_client.get("/", headers=NAV_HEADERS)
    assert first.status_code == 200
    assert first.headers.get("clear-site-data") == '"cache", "storage"'
    marker = _marker_from_response(first)
    assert marker is not None

    second = raw_client.get(
        "/",
        headers={**NAV_HEADERS, "Cookie": f"{first_visit_clear.ORIGIN_MARKER_COOKIE}={marker}"},
    )
    assert second.status_code == 200
    assert "clear-site-data" not in second.headers


    # A spoofed X-Forwarded-Host on a local Host MUST NOT trigger clearing on the local address.
    local_spoofed = TestClient(ui_server.app, base_url="http://127.0.0.1:5123", raise_server_exceptions=False).get(
        "/",
        headers={
            "Host": "127.0.0.1:5123",
            "X-Forwarded-Host": HOST,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Accept": "text/html",
        },
        follow_redirects=False,
    )
    assert "clear-site-data" not in local_spoofed.headers
    assert _marker_from_response(local_spoofed) is None


def test_switch_off_disables_clearing_and_marker(home_b: V2Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(first_visit_clear, "ENABLED", False)
    resp = _client().get("/", headers=NAV_HEADERS, follow_redirects=False)
    assert resp.status_code == 200
    assert "clear-site-data" not in resp.headers
    assert _marker_from_response(resp) is None


def test_first_visit_expires_foreign_cookies_without_touching_valid_or_newly_issued(home_b: V2Config) -> None:
    # Unknown browser carrying former-holder cookies (vibe_csrf_token, custom cookie, foreign session)
    # on a nested Show Page path: every foreign cookie is expired across path prefixes,
    # while our newly stamped marker cookie is preserved and never expired.
    resp = _client().get(
        "/p/old-share/sub",
        headers={
            **NAV_HEADERS,
            "Cookie": (
                "vibe_csrf_token=former-csrf; "
                "former_planted=bigpayload; "
                "__Host-vibe_remote_session=former-session; "
                "__Host-avibe_device_proof=former-proof"
            ),
        },
        follow_redirects=False,
    )
    assert resp.headers.get("clear-site-data") == '"cache", "storage"'
    set_cookies = _extract_set_cookies(resp)
    # Foreign planted cookie expired at root and directory prefixes.
    assert any(c.startswith("former_planted=; Path=/; Max-Age=0") for c in set_cookies)
    assert any(c.startswith("former_planted=; Path=/p; Max-Age=0") for c in set_cookies)
    assert any(c.startswith("former_planted=; Path=/p/old-share; Max-Age=0") for c in set_cookies)
    # Fixed Avibe cookies (including vibe_csrf_token, foreign session, device proof) expired.
    assert any(c.startswith("vibe_csrf_token=; Path=/; Max-Age=0") for c in set_cookies)
    assert any(c.startswith("__Host-vibe_remote_session=; Path=/; Max-Age=0") for c in set_cookies)
    assert any(c.startswith("__Host-avibe_device_proof=; Path=/; Max-Age=0") for c in set_cookies)
    # Never emits Domain= (cannot touch sibling *.avibe.bot cookies).
    assert all("Domain=" not in c for c in set_cookies)
    # Marker cookie is freshly stamped and NOT expired.
    marker_headers = [c for c in set_cookies if c.startswith(f"{first_visit_clear.ORIGIN_MARKER_COOKIE}=")]
    assert len(marker_headers) == 1
    assert "Max-Age=0" not in marker_headers[0]

    # On GET /auth/login, newly issued OAuth handshake & device cookies MUST NOT be expired.
    login = _client().get(
        "/auth/login",
        headers={
            **NAV_HEADERS,
            "Cookie": (
                "former_planted=old; "
                f"{ui_server.REMOTE_OAUTH_COOKIE_NAME}=stale-oauth; "
                f"{ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME}=stale-dev"
            ),
        },
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}
    login_cookies = _extract_set_cookies(login)
    assert any(c.startswith("former_planted=; Path=/; Max-Age=0") for c in login_cookies)
    oauth_headers = [c for c in login_cookies if c.startswith(f"{ui_server.REMOTE_OAUTH_COOKIE_NAME}=")]
    dev_headers = [c for c in login_cookies if c.startswith(f"{ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME}=")]
    assert len(oauth_headers) == 1 and "Max-Age=0" not in oauth_headers[0]
    assert len(dev_headers) == 1 and "Max-Age=0" not in dev_headers[0]

    # Known browser with valid Home B session cookie: NEVER expires any cookie.
    valid_session = remote_access.make_session_cookie(
        home_b,
        "owner@example.com",
        "usr_owner",
        session_claims=_session_claims(home_b),
    )
    known = _client().get(
        "/",
        headers={
            **NAV_HEADERS,
            "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={valid_session}; vibe_csrf_token=live-csrf",
        },
        follow_redirects=False,
    )
    assert known.status_code == 200
    assert "clear-site-data" not in known.headers
    known_cookies = _extract_set_cookies(known)
    assert not any("Max-Age=0" in c for c in known_cookies)


def test_downstream_exception_on_skipped_request_is_never_retried(home_b: V2Config) -> None:
    """Codex P1 regression: a failing POST / local / skipped request must execute self.app exactly once."""
    calls = 0

    async def failing_inner(scope: Any, receive: Any, send: Any) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("downstream failure")

    wrapped = first_visit_clear.FirstVisitOriginClearMiddleware(failing_inner)
    raw_client = TestClient(wrapped, base_url=f"https://{HOST}", raise_server_exceptions=True)

    with pytest.raises(RuntimeError, match="downstream failure"):
        raw_client.post("/api/something", headers={"Host": HOST})
    assert calls == 1

    calls = 0
    local_client = TestClient(wrapped, base_url="http://localhost", raise_server_exceptions=True)
    with pytest.raises(RuntimeError, match="downstream failure"):
        local_client.get("/", headers={"Host": "localhost", "Accept": "text/html"})
    assert calls == 1

