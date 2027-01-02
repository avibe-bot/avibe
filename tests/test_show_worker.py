"""Only an admitted, definitive Show miss may retire a service worker."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from core.show_pages import ShowPageStore
from tests.test_instance_address import OLD, THIRD, _configure_address, get, is_cleaning, rename_to, run, sign_in
from vibe import remote_access, ui_server
from vibe.direct_ingress import DirectIngressGuard

SCRIPT = {"Service-Worker": "script", "Sec-Fetch-Dest": "serviceworker"}
MISSING = "/show/sesgone/sub/worker?v=2"


@pytest.fixture
def address(monkeypatch):
    return _configure_address(monkeypatch)


def viewer():
    cookie, _ = sign_in("viewer", "viewer")
    return {"Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie}"}


def assert_retiring(response):
    assert response.status_code == 200, response.text[:120]
    assert response.headers["Content-Type"].startswith("text/javascript")
    assert "no-store" in response.headers["Cache-Control"]
    assert "Set-Cookie" not in response.headers and "Clear-Site-Data" not in response.headers
    assert "skipWaiting" in response.text and "registration.unregister" in response.text
    assert "fetch" not in response.text


def test_missing_show_row_on_admitted_roads(address, monkeypatch):
    monkeypatch.setattr(remote_access, "session_needs_renewal", lambda *a, **kw: True)
    headers = viewer() | SCRIPT
    assert_retiring(get(OLD, MISSING, headers=headers))
    direct = TestClient(DirectIngressGuard(ui_server.app, hostname=OLD), base_url=f"https://{OLD}")
    assert_retiring(direct.get(MISSING, headers=headers))
    forwarded = {**headers, "X-Forwarded-Host": OLD, "X-Forwarded-Proto": "https"}
    monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, "127.0.0.1")
    assert_retiring(get("127.0.0.1", MISSING, headers=forwarded))
    monkeypatch.delenv(ui_server.TRUSTED_PROXY_IPS_ENV)
    assert get("127.0.0.1", MISSING, headers=forwarded).status_code != 200
    assert get(THIRD, MISSING, headers=headers).status_code == 503
    assert get("127.0.0.1", MISSING, headers=headers).status_code == 404
    monkeypatch.setattr(remote_access, "active_hostnames", lambda _: {"custom.example"})
    assert get("custom.example", MISSING, headers=headers).status_code == 404


def test_missing_check_does_not_consume_legacy_device_adoption(address):
    signed_in = viewer()
    assert_retiring(get(OLD, MISSING, headers=signed_in | SCRIPT))
    ordinary = get(OLD, MISSING, headers=signed_in)
    assert ordinary.status_code == 404
    assert "__Host-vibe_oauth_device=" in ordinary.headers.get("Set-Cookie", "")


def test_no_script_guess_from_path_or_denial(address):
    signed_in = viewer()
    with closing(ShowPageStore()) as store:
        page = store.ensure("sesonline")
        store.apply_access(
            page.session_id, expected_revision=page.access_revision, target_access_mode="limited",
            target_share_id=page.share_id, target_emails=["guest@example.com"],
        )
        store.update_visibility("sesoffline", "offline")
    for path in (MISSING, "/show/sesonline/sw.js"):
        assert get(OLD, path, headers=SCRIPT).status_code == 401
        denied = get(OLD, path, headers=SCRIPT | {"Accept": "text/html"})
        assert denied.status_code == 302 and denied.headers["Location"].startswith("/auth/login?")
    offline = get(OLD, "/show/sesoffline/sw.js", headers=signed_in | SCRIPT)
    assert offline.status_code == 401 and "Show Page Offline" in offline.text
    assert get(OLD, "/api/no-such-endpoint", headers=signed_in | SCRIPT).status_code == 403
    for path in ("/p/missing/sw.js", f"/p/{page.share_id}/sw.js",
                 "/show/sesonline/.env", "/show/sesgone", "/show/invalid!/sw.js"):
        assert get(OLD, path, headers=signed_in | SCRIPT).status_code == 404, path
    for extra in ({}, {"Service-Worker": "other"}, SCRIPT | {"Sec-Fetch-Dest": "script"}):
        assert get(OLD, MISSING, headers=signed_in | extra).status_code == 404
    assert ui_server.app.test_client().request("HEAD", MISSING, base_url=f"https://{OLD}",
                                              headers=signed_in | SCRIPT).status_code == 404


def test_runtime_misses_are_not_authoritative_on_either_surface(address, monkeypatch):
    # The Runtime uses this same reply for a hidden target and a real miss.
    import httpx
    from core import show_runtime

    with closing(ShowPageStore()) as store:
        page = store.update_visibility("seslive", "public")

    async def missing(*args, **kwargs):
        return httpx.Response(404, text="Not found")

    monkeypatch.setattr(show_runtime.ShowRuntimeManager, "request", missing)
    signed_in = viewer()
    for path, headers in (("/show/seslive/sw.js", signed_in), (f"/p/{page.share_id}/sw.js", {})):
        response = get(OLD, path, headers=headers | SCRIPT)
        assert response.status_code == 404 and response.text == "Not found"


def test_waiting_name_checks_retire_only_show_scripts_under_the_existing_gate(address, monkeypatch):
    rename_to("new")
    run()
    for path in (MISSING, "/p/share/worker.js"):
        assert_retiring(get(OLD, path, headers={"Service-Worker": "script"}))
        assert get(OLD, path).status_code == 410
    assert get(OLD, "/api/sw.js", headers=SCRIPT).status_code == 410
    assert is_cleaning(get(OLD, "/push-sw.js", headers=SCRIPT))
    assert get(OLD, MISSING, headers=SCRIPT | {"Sec-Fetch-Dest": "document"}).status_code == 410
    monkeypatch.setattr(ui_server.instance_address, "begin_cleanup_response", lambda _: False)
    assert get(OLD, MISSING, headers=SCRIPT).status_code == 503


def test_worker_construction_failure_keeps_the_original_answer(address, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(ui_server._RetiringShowWorker, "__init__", broken)
    headers = viewer() | SCRIPT
    original = get(OLD, MISSING, headers=headers)
    assert original.status_code == 404 and original.get_json() == {"error": "not_found"}
    assert "Set-Cookie" in original.headers
    rename_to("new")
    run()
    original = get(OLD, MISSING, headers=headers)
    assert original.status_code == 410 and is_cleaning(original)
