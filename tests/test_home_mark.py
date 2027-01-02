"""Tests for fixed-label home-mark digest injection in remote SPA HTML and /api/session."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from storage.importer import ensure_sqlite_state
from tests.test_remote_access_vibe_cloud import _config, _session_claims
from vibe import home_mark, remote_access, ui_server

HOST = "home-a-app.avibe.bot"
INSTANCE_ID = "inst-home-a-secret-id"


def test_home_mark_digest_is_deterministic_domain_separated_and_never_raw_id() -> None:
    mark = home_mark.home_mark_for_instance_id(INSTANCE_ID)
    assert mark is not None
    assert mark.startswith("hm1.")
    assert INSTANCE_ID not in mark
    assert mark == home_mark.home_mark_for_instance_id(INSTANCE_ID)
    assert mark != home_mark.home_mark_for_instance_id("inst-home-b-other-id")
    assert home_mark.home_mark_for_instance_id("") is None
    assert home_mark.home_mark_for_instance_id("   ") is None
    assert home_mark.home_mark_for_instance_id(None) is None


def test_inject_home_mark_meta_inserts_meta_without_inline_script() -> None:
    html = b"<!doctype html><html><head><title>Avibe</title></head><body></body></html>"
    mark = home_mark.home_mark_for_instance_id(INSTANCE_ID)
    assert mark is not None
    injected = home_mark.inject_home_mark_meta(html, mark)
    expected_tag = f'<meta name="avibe-home-mark" content="{mark}">'.encode("ascii")
    assert expected_tag in injected
    assert INSTANCE_ID.encode("ascii") not in injected
    assert b"<script" not in injected
    assert home_mark.inject_home_mark_meta(html, None) == html


@pytest.fixture()
def remote_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ui_dist = tmp_path / "ui_dist"
    ui_dist.mkdir()
    (ui_dist / "index.html").write_text(
        "<!doctype html><html><head><title>Avibe</title></head><body>ok</body></html>",
        encoding="utf-8",
    )
    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    home_dir = tmp_path / "remote_home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AVIBE_HOME", str(home_dir))
    monkeypatch.setenv("VIBE_REMOTE_HOME", str(home_dir))
    config = _config()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_kind = "personal"
    cloud.backend_url = "https://avibe.bot"
    cloud.instance_id = INSTANCE_ID
    cloud.instance_secret = "dev-secret-inst-home-a"
    cloud.tunnel_token = "tunnel-inst-home-a"
    cloud.public_url = f"https://{HOST}"
    cloud.redirect_uri = f"https://{HOST}/auth/callback"
    cloud.authorization_endpoint = "https://avibe.bot/oauth/authorize"
    cloud.session_secret = "secret-home-a-0123456789abcdef"
    config.save()
    ensure_sqlite_state()
    return config


def test_remote_index_and_current_session_emit_same_home_mark_digest(remote_home) -> None:
    expected_mark = home_mark.home_mark_for_instance_id(INSTANCE_ID)
    assert expected_mark is not None

    remote_client = TestClient(ui_server.app, base_url=f"https://{HOST}", raise_server_exceptions=False)
    # 1. Remote SPA index.html (both root and SPA fallback) embeds the fixed-label digest, never raw instance_id.
    for path in ("/", "/chat/ses_main"):
        resp = remote_client.get(path, headers={"Host": HOST, "Accept": "text/html"})
        assert resp.status_code == 200
        assert f'<meta name="avibe-home-mark" content="{expected_mark}">'.encode("ascii") in resp.content
        assert INSTANCE_ID.encode("ascii") not in resp.content
        assert resp.headers.get("cache-control") == "no-store, private"

    # 2. Unauthenticated remote /api/session NEVER emits home_mark.
    unauth = remote_client.get("/api/session", headers={"Host": HOST})
    assert unauth.status_code == 200
    assert unauth.json() == {"remote": True, "authenticated": False}
    assert "home_mark" not in unauth.json()

    # 3. Authenticated current remote /api/session emits matching home_mark + author_id.
    session_cookie = remote_access.make_session_cookie(
        remote_home,
        "owner@example.com",
        "usr_owner",
        session_claims=_session_claims(remote_home),
    )
    authed = remote_client.get(
        "/api/session",
        headers={"Host": HOST, "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={session_cookie}"},
    )
    assert authed.status_code == 200
    payload = authed.json()
    assert payload["authorization_state"] == "current"
    assert payload["home_mark"] == expected_mark
    assert payload["author_id"] == "remote:usr_owner"

    # 4. At 127.0.0.1 loopback, index.html is untouched and /api/session emits home_mark="local".
    local_client = TestClient(
        ui_server.app,
        base_url="http://127.0.0.1:5123",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    local_idx = local_client.get("/", headers={"Host": "127.0.0.1:5123"})
    assert local_idx.status_code == 200
    assert b"avibe-home-mark" not in local_idx.content
    local_sess = local_client.get("/api/session", headers={"Host": "127.0.0.1:5123"})
    assert local_sess.status_code == 200
    assert local_sess.json()["remote"] is False
    assert local_sess.json()["author_id"] == "local"
    assert local_sess.json()["home_mark"] == "local"


def test_lan_owner_session_receives_local_home_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.test_bound_network_position import LAN, LAN_PEER, _unbound

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_REMOTE_HOME", str(tmp_path))
    _unbound()
    ensure_sqlite_state()
    client = ui_server.app.test_client()
    session = client.get("/api/session", base_url=LAN, environ_base=LAN_PEER).get_json()
    assert session["remote"] is False
    assert session["author_id"] is None
    assert session["capabilities"]["can_chat"] is True
    assert session["home_mark"] == home_mark.LOCAL_HOME_MARK


def test_optional_origin_headers_refuse_wrong_but_never_demand_headers(remote_home) -> None:
    """Deputy #1: the home compares origin headers ONLY when present and refuses a wrong one;
    callers without them (old tabs, older Apps, CLI) go on as today."""
    expected_mark = home_mark.home_mark_for_instance_id(INSTANCE_ID)
    assert expected_mark is not None
    wrong_mark = home_mark.home_mark_for_instance_id("inst-other-home")
    assert wrong_mark is not None and wrong_mark != expected_mark

    session_cookie = remote_access.make_session_cookie(
        remote_home,
        "owner@example.com",
        "usr_owner",
        session_claims=_session_claims(remote_home),
    )
    csrf = "test-csrf-token"
    base_headers = {
        "Host": HOST,
        "Origin": f"https://{HOST}",
        "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={session_cookie}; vibe_csrf_token={csrf}",
        "X-Vibe-CSRF-Token": csrf,
    }
    remote_client = TestClient(ui_server.app, base_url=f"https://{HOST}", raise_server_exceptions=False)

    # 1. Wrong X-Avibe-Origin-Instance -> 409 origin_mismatch.
    bad_home = remote_client.put(
        "/api/sessions/ses_missing/draft",
        headers={
            **base_headers,
            "X-Avibe-Origin-Instance": wrong_mark,
            "X-Avibe-Origin-Principal": "remote:usr_owner",
        },
        json={"text": "wrong home"},
    )
    assert bad_home.status_code == 409
    assert bad_home.json()["error"] == "origin_mismatch"

    # 2. Wrong X-Avibe-Origin-Principal -> 409 origin_mismatch.
    bad_person = remote_client.put(
        "/api/sessions/ses_missing/draft",
        headers={
            **base_headers,
            "X-Avibe-Origin-Instance": expected_mark,
            "X-Avibe-Origin-Principal": "remote:usr_other",
        },
        json={"text": "wrong person"},
    )
    assert bad_person.status_code == 409
    assert bad_person.json()["error"] == "origin_mismatch"

    # 3. Matching headers pass the origin check (reaches route handler -> 404 for unknown session, not 409).
    good = remote_client.put(
        "/api/sessions/ses_missing/draft",
        headers={
            **base_headers,
            "X-Avibe-Origin-Instance": expected_mark,
            "X-Avibe-Origin-Principal": "remote:usr_owner",
        },
        json={"text": "right home and person"},
    )
    assert good.status_code != 409

    # 4. Absent headers pass unchanged (old tab, older App, CLI) -> never 409.
    no_headers = remote_client.put(
        "/api/sessions/ses_missing/draft",
        headers=base_headers,
        json={"text": "from old tab or cli"},
    )
    assert no_headers.status_code != 409

