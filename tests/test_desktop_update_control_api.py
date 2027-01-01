"""Real HTTP guards and control delivery; native execution has its own Rust tests.

The install API tests cannot catch misclassified new routes, a control command
writing the legacy mailbox, or standalone channel changes replacing other config.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from config.v2_config import V2Config
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
from vibe import api, remote_access
from vibe.desktop_update_control import read_control_request
from vibe.ui_server import app


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_COMPUTER_USE_STATE_DIR", str(tmp_path))
    payload = {
        "schema_version": 1, "current": "3.2.6", "latest": "3.2.7", "has_update": True,
        "phase": "available", "channel": "stable", "checked_at": "2026-11-13T08:00:00Z",
        "auto_update": False,
        "host_actions": ["check", "prereleases", "auto_update"],
    }
    status = tmp_path / "update-status.json"
    status.write_text(json.dumps(payload))
    return tmp_path, status, payload


def post(client, action="check", payload=None, **kwargs):
    return client.post(
        f"/api/update/{action}", json={} if payload is None else payload,
        headers=csrf_headers(client, "http://127.0.0.1"), base_url="http://127.0.0.1", **kwargs,
    )


@pytest.mark.parametrize("action,payload", [
    ("check", {}), ("prereleases", {"enabled": True}), ("auto-update", {"enabled": False}),
])
@pytest.mark.parametrize("role,expected", [("owner", 409), ("member", 409), ("editor", 409), ("viewer", 403)])
def test_controls_keep_the_existing_instance_manager_role(monkeypatch, tmp_path, action, payload, role, expected):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_COMPUTER_USE_STATE_DIR", str(tmp_path / "desktop"))
    config = _save_config(tmp_path, paired=True)
    client = app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(config, f"{role}@example.com", f"{role}-1", role=role,
                              access_source="owner" if role == "owner" else "email"),
        domain="alex.avibe.bot",
    )
    response = client.post(
        f"/api/update/{action}", json=payload, headers=csrf_headers(client, "https://alex.avibe.bot"),
        base_url="https://alex.avibe.bot", environ_base=remote_peer(),
    )
    assert response.status_code == expected
    assert response.get_json()["error"] == (
        "instance_access_forbidden" if expected == 403 else "desktop_update_action_unsupported"
    )
    assert not (tmp_path / "desktop" / "desktop-update-control.json").exists()


@pytest.mark.parametrize("action,payload", [
    ("check", {}), ("prereleases", {"enabled": True}), ("auto-update", {"enabled": False}),
])
def test_controls_require_csrf_and_same_origin(desktop, action, payload):
    root, _, _ = desktop
    client = app.test_client()
    missing = client.post(f"/api/update/{action}", json=payload, headers={"Origin": "http://127.0.0.1"})
    assert missing.status_code == 403
    assert missing.get_json()["message"] == "Forbidden: invalid csrf token"
    invalid = client.post(
        f"/api/update/{action}", json=payload,
        headers={**csrf_headers(client, "http://127.0.0.1"), "Origin": "https://attacker.example"},
        base_url="http://127.0.0.1",
    )
    assert invalid.status_code == 403
    assert invalid.get_json()["message"] == "Forbidden: invalid origin"
    assert not (root / "desktop-update-control.json").exists()


@pytest.mark.parametrize("action,payload", [
    ("check", {"enabled": True}), ("check", []), ("prereleases", {}),
    ("prereleases", {"enabled": 1}), ("prereleases", {"enabled": "true"}),
    ("prereleases", {"enabled": False, "target": "3.2.7"}),
    ("auto-update", {}), ("auto-update", {"enabled": 1}), ("auto-update", {"enabled": "true"}),
    ("auto-update", {"enabled": False, "target": "3.2.7"}),
])
def test_controls_reject_ambiguous_payloads(desktop, action, payload):
    root, _, _ = desktop
    response = post(app.test_client(), action, payload)
    assert response.status_code == 422
    assert response.get_json()["error"] == "invalid_request"
    assert not (root / "desktop-update-control.json").exists()


@pytest.mark.parametrize("action,enabled", [
    ("check", None), ("prereleases", False), ("prereleases", True), ("auto-update", False), ("auto-update", True)
])
@pytest.mark.parametrize("phase,code,expected", [("checking", None, 200), ("completed", None, 200),
                                               ("failed", "check_failed", 409), ("expired", "expired", 409)])
def test_control_http_delivery_and_receipt_relay(monkeypatch, desktop, action, enabled, phase, code, expected):
    root, status, base = desktop
    events = []
    def shell_receives(event, body):
        events.append(event)
        req = read_control_request(root / "desktop-update-control.json")
        assert req["request_id"] == body["request_id"]
        receipt = {key: req[key] for key in ("request_id", "action", "created_at", "expires_at")}
        receipt.update(enabled=req.get("enabled"), phase=phase, error_code=code, updated_at=req["created_at"])
        status.write_text(json.dumps({**base, "control_request": receipt}))
    monkeypatch.setattr("vibe.sse_broker.broker.publish", shell_receives)
    response = post(app.test_client(), action, {} if enabled is None else {"enabled": enabled})
    assert response.status_code == expected
    body = response.get_json()
    assert body["ok"] is (expected == 200)
    assert body["request_id"] == read_control_request(root / "desktop-update-control.json")["request_id"]
    if code:
        assert body["error"] == code
    assert events == ["desktop.update.requested"]
    assert not (root / "desktop-update-request.json").exists()
    assert not (root / "update-channel.json").exists()
    snapshot = api.get_version_info()
    assert snapshot["control_request"]["phase"] == phase
    assert snapshot["phase"] == ("checking" if phase == "checking" and action != "auto-update" else "available")
    assert snapshot["checked_at"] == base["checked_at"]
    assert snapshot["latest"] == base["latest"] and snapshot["has_update"]
    assert snapshot["latest"] == "3.2.7"


def test_control_ack_timeout_expires_only_the_submitted_identity(monkeypatch, desktop):
    root, _, _ = desktop
    monkeypatch.setattr("vibe.ui_server._DESKTOP_UPDATE_ACK_TIMEOUT_SECONDS", 0)
    response = post(app.test_client())
    assert response.status_code == 503
    assert response.get_json()["error"] == "desktop_shell_unavailable"
    req = read_control_request(root / "desktop-update-control.json")
    assert req["state"] == "expired" and req["request_id"] == response.get_json()["request_id"]


def test_legacy_shell_capability_absence_does_not_change_any_mailbox(desktop):
    root, status, base = desktop
    base.pop("host_actions")
    status.write_text(json.dumps(base))
    response = post(app.test_client())
    assert response.status_code == 409
    assert response.get_json()["error"] == "desktop_update_action_unsupported"
    assert not (root / "desktop-update-control.json").exists()
    assert not (root / "desktop-update-request.json").exists()


def test_standalone_channel_is_transactional_and_checks_the_updated_preference(monkeypatch, tmp_path):
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path)
    config.language = "zh"
    config.update.prereleases = False
    config.save()
    before = json.loads((tmp_path / "config" / "config.json").read_text())
    observed = []
    def check(*, explicit=False):
        observed.append((V2Config.load().update.prereleases, explicit))
        return {"current": "3.2.6", "latest": "3.2.7rc1", "has_update": True, "error": None}
    monkeypatch.setattr(api, "get_version_info", check)
    client = app.test_client()
    response = post(client, "prereleases", {"enabled": True})
    assert response.status_code == 200 and response.get_json()["snapshot"]["latest"] == "3.2.7rc1"
    after = json.loads((tmp_path / "config" / "config.json").read_text())
    before["update"]["prereleases"] = True
    assert before == after
    assert post(client).status_code == 200
    # Each check calls the owner afresh, and both are the user's own, so a silent release is found.
    assert observed == [(True, True), (True, True)]


def test_standalone_auto_update_reuses_the_runtime_policy(monkeypatch, tmp_path):
    from core.update_checker import PackageFailure, UpdateState

    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True)
    config.update.auto_update = True
    config.save()
    UpdateState(
        notified_version="9.9.9",
        package_failure=PackageFailure("9.9.9", 3, "install_failed", None),
    ).save()
    monkeypatch.setattr(
        api,
        "get_latest_version_info",
        lambda current, *, prereleases, announced_only, listed_only: {
            "current": current, "latest": None, "has_update": False, "error": None,
            # A setting change is not a check: the snapshot stays an unprompted read.
            **({} if announced_only and listed_only else {"error": "explicit read"}),
        },
    )
    client = app.test_client()

    response = post(client, "auto-update", {"enabled": False})

    assert response.status_code == 200
    snapshot = response.get_json()["snapshot"]
    assert snapshot["auto_update"] is False
    assert snapshot["auto_update_status"] == {"state": "ok"}
    assert snapshot["host_actions"] == ["check", "prereleases", "auto_update", "install"]
    assert V2Config.load().update.auto_update is False
    state = UpdateState.load()
    assert state.package_failure is None
    assert state.notified_version == "9.9.9"

    # Re-enabling keeps it cleared.
    reenable = post(client, "auto-update", {"enabled": True})
    assert reenable.status_code == 200
    assert reenable.get_json()["snapshot"]["auto_update"] is True
    assert reenable.get_json()["snapshot"]["auto_update_status"] == {"state": "ok"}
    assert UpdateState.load().package_failure is None

    # Saving while already off (off -> off) leaves package_failure untouched.
    config = V2Config.load()
    config.update.auto_update = False
    config.save()
    synthetic = PackageFailure("9.9.9", 2, "install_failed", 1800000000)
    UpdateState(notified_version="9.9.9", package_failure=synthetic).save()
    still_off = post(client, "auto-update", {"enabled": False})
    assert still_off.status_code == 200
    assert UpdateState.load().package_failure == synthetic


def test_standalone_check_failure_is_not_reported_as_success(monkeypatch):
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.setattr(api, "get_version_info", lambda **_: {"error": "network unavailable"})
    response = post(app.test_client())
    assert response.status_code == 502
    assert response.get_json()["error"] == "update_check_failed"


@pytest.mark.parametrize("action,payload", [
    ("check", {}), ("prereleases", {"enabled": True}), ("auto-update", {"enabled": False}),
])
def test_controls_report_desktop_shell_reconnecting_while_live_shell_reconnects(desktop, action, payload):
    import os

    root, _, _ = desktop
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    (root / "shell-connection.json").write_text(json.dumps({
        "schema_version": 1,
        "state": "reconnecting",
        "shell_pid": os.getpid(),
        "started_at": now,
    }))
    response = post(app.test_client(), action, payload)
    assert response.status_code == 503
    assert response.get_json() == {"ok": False, "error": "desktop_shell_reconnecting"}
    assert not (root / "desktop-update-control.json").exists()


def test_desktop_update_request_reports_desktop_shell_reconnecting_while_live_shell_reconnects(monkeypatch, desktop):
    import os
    from vibe.upgrade_interruptions import UpgradeInterruptions

    root, _, _ = desktop
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    (root / "shell-connection.json").write_text(json.dumps({
        "schema_version": 1,
        "state": "reconnecting",
        "shell_pid": os.getpid(),
        "started_at": now,
    }))
    monkeypatch.setattr(
        api,
        "get_version_info",
        lambda: {"managed_by": "desktop", "has_update": True, "latest": "3.2.7"},
    )

    async def no_interruptions():
        return UpgradeInterruptions(0, 0, 0)

    monkeypatch.setattr("vibe.upgrade_interruptions.count_upgrade_interruptions", no_interruptions)
    client = app.test_client()
    response = client.post(
        "/api/desktop/update/request",
        json={"target_version": "3.2.7"},
        headers=csrf_headers(client, "http://127.0.0.1"),
        base_url="http://127.0.0.1",
    )
    assert response.status_code == 503
    assert response.get_json() == {"ok": False, "error": "desktop_shell_reconnecting"}
    assert not (root / "desktop-update-request.json").exists()


def test_is_desktop_shell_reconnecting_fails_closed_on_dead_reused_or_invalid_records(tmp_path):
    import os
    from vibe.desktop_update_status import is_desktop_shell_reconnecting

    path = tmp_path / "shell-connection.json"
    assert is_desktop_shell_reconnecting(path) is False

    now = datetime.now(timezone.utc)
    path.write_text(json.dumps({
        "schema_version": 1,
        "state": "reconnecting",
        "shell_pid": os.getpid(),
        "started_at": now.isoformat().replace("+00:00", "Z"),
    }))
    assert is_desktop_shell_reconnecting(path) is True

    # A PID created AFTER started_at indicates PID reuse; fail closed.
    old = (now - timedelta(days=365)).isoformat().replace("+00:00", "Z")
    path.write_text(json.dumps({
        "schema_version": 1,
        "state": "reconnecting",
        "shell_pid": os.getpid(),
        "started_at": old,
    }))
    assert is_desktop_shell_reconnecting(path) is False

    # Dead / invalid / wrong state / wrong schema all fail closed.
    for payload in [
        {"schema_version": 2, "state": "reconnecting", "shell_pid": os.getpid(), "started_at": now.isoformat().replace("+00:00", "Z")},
        {"schema_version": 1, "state": "attached", "shell_pid": os.getpid(), "started_at": now.isoformat().replace("+00:00", "Z")},
        {"schema_version": 1, "state": "reconnecting", "shell_pid": 999_999_999, "started_at": now.isoformat().replace("+00:00", "Z")},
        {"schema_version": 1, "state": "reconnecting", "shell_pid": True, "started_at": now.isoformat().replace("+00:00", "Z")},
    ]:
        path.write_text(json.dumps(payload))
        assert is_desktop_shell_reconnecting(path) is False
