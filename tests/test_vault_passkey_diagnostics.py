"""Closed local vault_audit diagnostic ingress for Protected Vault unlock failures."""

from __future__ import annotations

import json
import logging

import pytest
from sqlalchemy import select

from config.v2_settings import SettingsStore
from storage import vault_service
from storage.importer import ensure_sqlite_state
from storage.models import vault_audit
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
from vibe import api, remote_access, ui_server

BASE_URL = "https://alex.avibe.bot"
AUTH_FLAGS = {"up": True, "uv": False, "be": True, "bs": False}


def _valid_payload(**overrides):
    payload = {
        "outcome_code": "passkey_prf_mismatch",
        "device_class": "ios",
        "source_surface": "web",
        "browser_family": "safari",
        "os_version": "unknown",
        "browser_version": "18.3.1",
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def diagnostics_http(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    ensure_sqlite_state()
    SettingsStore.reset_instance()
    with ui_server._vault_passkey_diagnostics_ratelimit_lock:
        ui_server._vault_passkey_diagnostics_ratelimit.clear()

    def connect(role="owner", *, authenticated=True, subject=None):
        client = ui_server.app.test_client()
        if authenticated:
            sub = subject or f"sub-{role}"
            client.set_cookie(
                remote_access.SESSION_COOKIE_NAME,
                remote_session_cookie(
                    config,
                    f"{role}@example.com",
                    sub,
                    role=role,
                    access_source="owner" if role == "owner" else "organization_group",
                    organization_id="org-1",
                    organization_member_id=f"membership-{role}",
                    organization_role="owner" if role == "owner" else "member",
                    group_ids=[],
                ),
                domain="alex.avibe.bot",
            )
        headers = csrf_headers(client, base_url=BASE_URL)

        def post(route="/api/vault/passkey-diagnostics", *, payload=None, raw_data=None):
            if raw_data is not None:
                return client.post(
                    route,
                    content=raw_data,
                    headers={**headers, "Content-Type": "application/json"},
                    base_url=BASE_URL,
                    environ_base=remote_peer(),
                )
            return client.post(
                route,
                json=payload,
                headers=headers,
                base_url=BASE_URL,
                environ_base=remote_peer(),
            )

        def get(route):
            return client.get(
                route,
                headers=headers,
                base_url=BASE_URL,
                environ_base=remote_peer(),
            )

        post.get = get
        return post

    yield connect
    with ui_server._vault_passkey_diagnostics_ratelimit_lock:
        ui_server._vault_passkey_diagnostics_ratelimit.clear()
    SettingsStore.reset_instance()


def _audit_rows():
    with api._vault_engine().connect() as conn:
        return [dict(row) for row in conn.execute(select(vault_audit).order_by(vault_audit.c.ts, vault_audit.c.id)).mappings()]


@pytest.mark.parametrize(
    "payload",
    [
        _valid_payload(
            outcome_code="passkey_wrong_credential",
            device_class="ipados",
            source_surface="web",
            browser_family="safari",
            os_version="unknown",
            browser_version="18.3",
        ),
        _valid_payload(
            outcome_code="passkey_uv_missing",
            device_class="ios",
            source_surface="ios_app",
            browser_family="ios_app",
            os_version="26.1",
            browser_version="2.0",
        ),
        _valid_payload(
            outcome_code="passkey_prf_mismatch",
            device_class="macos",
            source_surface="desktop_app",
            browser_family="desktop_app",
            os_version="26.6.2",
            browser_version="3.2.15",
        ),
        _valid_payload(
            outcome_code="passkey_cancelled",
            device_class="windows",
            source_surface="web",
            browser_family="chrome",
            os_version="unknown",
            browser_version="132.0",
        ),
        _valid_payload(
            outcome_code="passkey_prf_unavailable",
            device_class="linux",
            source_surface="web",
            browser_family="firefox",
            os_version="unknown",
            browser_version="135.0.1",
        ),
        _valid_payload(
            outcome_code="unlock_failed",
            device_class="android",
            source_surface="web",
            browser_family="edge",
            os_version="unknown",
            browser_version="unknown",
        ),
        _valid_payload(flow="unlock", os_version="26", auth_flags=AUTH_FLAGS, factor_match="matched", copy_index=0),
        _valid_payload(flow="reveal", outcome_code="reveal_failed", os_version="18.3.1", factor_match="unmatched"),
        _valid_payload(flow="approve_release", outcome_code="approve_release_failed", factor_match="matched", copy_index=15),
        _valid_payload(flow="sign", outcome_code="sign_failed", factor_match="unknown"),
        _valid_payload(flow="seal", outcome_code="seal_failed", auth_flags=AUTH_FLAGS),
        _valid_payload(flow="passkey_change", outcome_code="passkey_rotate_failed", factor_match="matched"),
        _valid_payload(flow="policy", outcome_code="policy_authorization_failed"),
        _valid_payload(flow="standard_reveal", outcome_code="standard_reveal_authorization_failed"),
        _valid_payload(flow="standard_upgrade", outcome_code="standard_upgrade_authorization_failed"),
        _valid_payload(flow="hd_wallet", outcome_code="authorization_failed"),
        _valid_payload(flow="delete_authz", outcome_code="authorization_cancelled"),
        _valid_payload(flow="approval", outcome_code="authorization_popup_blocked"),
        _valid_payload(flow="unknown", outcome_code="authorization_window_closed"),
        _valid_payload(flow="approval", outcome_code="authorization_window_timeout"),
    ],
)
def test_passkey_diagnostics_persists_closed_vault_audit_row(diagnostics_http, payload):
    owner = diagnostics_http("owner")
    resp = owner(payload=payload)
    assert resp.status_code == 204
    assert resp.headers["Cache-Control"] == "no-store"

    rows = _audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == vault_service.PASSKEY_UNLOCK_FAILED_AUDIT_EVENT
    assert row["event"] == "vault-passkey-unlock-failed"
    assert row["secret_name"] is None
    assert row["requester"] is None
    assert row["request_id"] is None
    assert row["grant_id"] is None
    # Already-open tabs omit flow; all other absent optional fields must stay absent.
    assert json.loads(row["delivery"]) == {"flow": "unknown", **payload}


@pytest.mark.parametrize(
    "bad_payload",
    [
        # Unknown/extra keys carrying secret or identifying data
        {**_valid_payload(), "credential_id": "cred_abc123"},
        {**_valid_payload(), "raw_ua": "Mozilla/5.0"},
        {**_valid_payload(), "prf_output": "deadbeef"},
        {**_valid_payload(), "salt": "somesalt"},
        _valid_payload(probe_fp="abc"),
        _valid_payload(fingerprint="abc"),
        # Missing required key even with an optional key present
        {k: v for k, v in _valid_payload(flow="sign").items() if k != "browser_version"},
        # Free text or unknown enum values
        _valid_payload(outcome_code="NotAllowedError: user cancelled"),
        _valid_payload(device_class="iphone16pro"),
        _valid_payload(source_surface="safari_pwa"),
        _valid_payload(browser_family="webkit"),
        _valid_payload(os_version="iOS 26.1", source_surface="ios_app"),
        _valid_payload(browser_version="Mozilla/5.0"),
        _valid_payload(source_surface="web", os_version="OS 18.3.1"),
        _valid_payload(source_surface="web", os_version="18.3.1.0"),
        _valid_payload(flow="approveRelease"),
        _valid_payload(flow=None),
        _valid_payload(flow=[]),
        _valid_payload(factor_match="true"),
        _valid_payload(factor_match=None),
        _valid_payload(factor_match={}),
        _valid_payload(auth_flags=None),
        _valid_payload(auth_flags={"up": True, "uv": True, "be": False}),
        _valid_payload(auth_flags={**AUTH_FLAGS, "credential_id": "abc"}),
        _valid_payload(auth_flags={**AUTH_FLAGS, "up": 1}),
        _valid_payload(auth_flags={**AUTH_FLAGS, "bs": "false"}),
        _valid_payload(auth_flags={**AUTH_FLAGS, "uv": None}),
        _valid_payload(copy_index=0),
        _valid_payload(factor_match="unmatched", copy_index=1),
        _valid_payload(factor_match="unknown", copy_index=1),
        *[_valid_payload(factor_match="matched", copy_index=i) for i in (-1, 16, True, 1.0, "1", None)],
        # Non-ASCII digits must be rejected
        _valid_payload(source_surface="ios_app", os_version="١٨.٣"),
        _valid_payload(source_surface="ios_app", os_version="１８.３"),
        _valid_payload(browser_version="１３２.０"),
        # Structural version violations (>3 segments, >3 digits per segment, trailing/leading dot, whitespace)
        _valid_payload(source_surface="ios_app", os_version="18.3.1.0"),
        _valid_payload(source_surface="ios_app", os_version="18.3000"),
        _valid_payload(browser_version="132.0.6834"),
        _valid_payload(browser_version="18.3."),
        _valid_payload(browser_version=" 18.3"),
        _valid_payload(browser_version="18.3\n"),
        # Wrong value types
        _valid_payload(browser_version=18),
        _valid_payload(os_version=None),
        _valid_payload(outcome_code=True),
        ["not", "a", "dict"],
        "free text",
    ],
)
def test_passkey_diagnostics_rejects_invalid_payloads_without_writing(diagnostics_http, bad_payload):
    owner = diagnostics_http("owner")
    resp = owner(payload=bad_payload)
    assert resp.status_code == 400
    assert resp.headers["Cache-Control"] == "no-store"
    assert _audit_rows() == []


def test_passkey_diagnostics_rejects_malformed_json_body(diagnostics_http):
    owner = diagnostics_http("owner")
    resp = owner(raw_data="{not-json")
    assert resp.status_code == 400
    assert resp.headers["Cache-Control"] == "no-store"
    assert _audit_rows() == []


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_passkey_diagnostics_rejects_non_owner_roles(diagnostics_http, role):
    requester = diagnostics_http(role)
    resp = requester(payload=_valid_payload())
    assert resp.status_code == 403
    assert resp.headers["Cache-Control"] == "no-store"
    assert _audit_rows() == []


def test_passkey_diagnostics_rejects_unbound_direct_service_call(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _save_config(tmp_path, paired=True, instance_kind="organization")
    ensure_sqlite_state()
    from vibe.authorization import AuthorizationContext

    member_ctx = AuthorizationContext(instance_role="member", subject="member-1", is_remote=True)
    with pytest.raises(api.VaultApiError) as exc_info:
        api.record_vault_passkey_diagnostic(_valid_payload(), user_context=member_ctx)
    assert exc_info.value.status == 403
    assert _audit_rows() == []


def test_passkey_diagnostics_rate_limits_per_owner(diagnostics_http):
    owner = diagnostics_http("owner", subject="owner-alpha")
    for _ in range(ui_server._VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_MAX_PER_WINDOW):
        resp = owner(payload=_valid_payload())
        assert resp.status_code == 204
        assert resp.headers["Cache-Control"] == "no-store"

    throttled = owner(payload=_valid_payload())
    assert throttled.status_code == 429
    assert throttled.headers["Cache-Control"] == "no-store"
    assert int(throttled.headers["Retry-After"]) >= 1
    assert len(_audit_rows()) == ui_server._VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_MAX_PER_WINDOW


@pytest.mark.parametrize(
    "operation,code",
    [
        ("unlock", "passkey_wrong_credential"),
        ("unlock", "passkey_uv_missing"),
        ("unlock", "passkey_prf_mismatch"),
        ("approval", "authorization_failed"),
        ("approval", "approve_release_failed"),
        ("approval", "reveal_failed"),
        ("approval", "sign_failed"),
        ("approval", "policy_authorization_failed"),
        ("approval", "standard_reveal_authorization_failed"),
        ("approval", "standard_upgrade_authorization_failed"),
        ("approval", "passkey_rotate_failed"),
    ],
)
def test_desktop_passkey_handoff_allowlists_failure_codes(diagnostics_http, caplog, operation, code):
    owner = diagnostics_http("owner")
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        resp = owner(
            route="/api/vault/desktop-passkey-handoff",
            payload={"operation": operation, "stage": "reply", "code": code},
        )
    assert resp.status_code == 204
    assert any(
        f"vault_desktop_passkey_handoff operation={operation} stage=reply code={code}" in rec.getMessage()
        for rec in caplog.records
    )


def test_desktop_passkey_handoff_downgrades_unknown_code_to_other(diagnostics_http, caplog):
    owner = diagnostics_http("owner")
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        resp = owner(
            route="/api/vault/desktop-passkey-handoff",
            payload={"operation": "unlock", "stage": "reply", "code": "unrecognized_free_text"},
        )
    assert resp.status_code == 204
    assert any(
        "vault_desktop_passkey_handoff operation=unlock stage=reply code=other" in rec.getMessage()
        for rec in caplog.records
    )
    assert not any("unrecognized_free_text" in rec.getMessage() for rec in caplog.records)


def test_list_audit_excludes_passkey_diagnostics_before_limit_for_owner_and_member(diagnostics_http):
    """Diagnostic rows persist in vault_audit but never appear in GET /api/vault/audit or crowd out real rows."""
    from storage.vault_crypto import Sealed

    owner = diagnostics_http("owner")
    member = diagnostics_http("member")

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="AUDIT_SECRET_ONE", sealed=Sealed("ct1", "n1", "w1"))
        vault_service.create_secret(conn, name="AUDIT_SECRET_TWO", sealed=Sealed("ct2", "n2", "w2"))

    for _ in range(5):
        resp = owner(
            payload=_valid_payload(
                outcome_code="passkey_prf_mismatch",
                device_class="macos",
                source_surface="desktop_app",
                browser_family="desktop_app",
                os_version="26.6.2",
                browser_version="3.2.15",
            )
        )
        assert resp.status_code == 204

    all_rows = _audit_rows()
    diag_rows = [row for row in all_rows if row["event"] == vault_service.PASSKEY_UNLOCK_FAILED_AUDIT_EVENT]
    assert len(diag_rows) == 5

    for label, client in (("owner", owner), ("member", member)):
        audit_resp = client.get("/api/vault/audit?limit=2")
        assert audit_resp.status_code == 200, label
        events = audit_resp.get_json()["events"]
        assert len(events) == 2, label
        assert {ev["secret_name"] for ev in events} == {"AUDIT_SECRET_ONE", "AUDIT_SECRET_TWO"}
        assert all(ev["event"] != vault_service.PASSKEY_UNLOCK_FAILED_AUDIT_EVENT for ev in events)
