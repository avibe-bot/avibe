"""Instance management preserves admission policy through real remote HTTP writes.

Scenario: PERMISSIONS-013. All persistent state belongs to pytest's home;
only provider/host/runtime effects are stubbed, after the authorization seam.
"""

from __future__ import annotations

import asyncio
import copy
import contextlib
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from config import paths
from config.v2_config import V2Config
from config.v2_settings import BindCode, ChannelSettings, GuildSettings, SettingsStore, UserSettings
from storage.importer import ensure_sqlite_state
from tests.vault_record_helpers import create_fixture_secret
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
from vibe import api, internal_client, remote_access, ui_server
from vibe.authorization import (
    AuthorizationContext,
    InstanceAuthorizationError,
    context_from_session_payload,
    http_authorization_policy,
)

BASE_URL = "https://alex.avibe.bot"
MEMBER = AuthorizationContext(
    instance_role="member",
    subject="manager",
    instance_access_source="organization_group",
    instance_kind="organization",
    organization_id="org-1",
    organization_member_id="membership-manager",
    organization_role="member",
    group_ids=frozenset(),
    is_remote=True,
)


@pytest.fixture
def management_http(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    ensure_sqlite_state()
    SettingsStore.reset_instance()

    async def reconciled(*args, **kwargs):
        return {"status_code": 200, "body": {"ok": True}}

    monkeypatch.setattr(internal_client, "reconcile_platforms", reconciled)
    monkeypatch.setattr(internal_client, "reconcile_agent_backends", reconciled)
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *args: None)

    def connect(role="member", *, organization_role="member", authenticated=True, access_source=None):
        client = ui_server.app.test_client()
        if authenticated:
            client.set_cookie(
                remote_access.SESSION_COOKIE_NAME,
                remote_session_cookie(
                    config,
                    f"{role}@example.com",
                    role,
                    role=role,
                    access_source=access_source if access_source is not None else ("owner" if role == "owner" else "organization_group"),
                    organization_id="org-1",
                    organization_member_id=f"membership-{role}",
                    organization_role=organization_role,
                    group_ids=[],
                ),
                domain="alex.avibe.bot",
            )
        headers = csrf_headers(client, base_url=BASE_URL)

        def request(method, route, *, payload=None, csrf=True, origin=None):
            request_headers = dict(headers) if csrf else {}
            if origin is not None:
                request_headers["Origin"] = origin
            return client.request(
                method,
                route,
                json=payload,
                headers=request_headers,
                base_url=BASE_URL,
                environ_base=remote_peer(),
            )

        return request

    yield connect
    SettingsStore.reset_instance()


# This inventory describes retained effects independently of the policy rules.
# A newly registered Owner-only management route must be consciously classified.
_VAULT_RECOVERY_ROUTES = {
    f"/api/vault/{flow}/{action}"
    for flow in ("setup", "recovery", "passkey/recover")
    for action in ("begin", "stage", "commit", "cancel")
} | {"/api/vault/passkey/recover/authorize"}
_RETAINED_OWNER_ROUTES = {
    *(("POST", route) for route in _VAULT_RECOVERY_ROUTES),
    ("POST", "/api/dependencies/model-hub-engine/check"),
    ("POST", "/api/dependencies/model-hub-engine/update"),
    ("POST", "/api/dependencies/model-hub-engine/auto-update"),
    # MCP Hub management runs arbitrary local commands: Owner-only (plan §7).
    ("POST", "/api/mcp"),
    ("POST", "/api/mcp/discover"),
    ("POST", "/api/mcp/{name}/refresh"),
    # Approving a repository `.mcp.json` server lets it run; configure writes its secrets.
    ("POST", "/api/mcp/{name}/approve"),
    ("POST", "/api/mcp/{name}/configure"),
    ("DELETE", "/api/mcp/{name}"),
    ("GET", "/api/settings/experimental/topic-list"),
    ("PUT", "/api/settings/experimental/topic-list"),
    ("GET", "/api/settings/experimental/session-whiteboard"),
    ("PUT", "/api/settings/experimental/session-whiteboard"),
    ("GET", "/api/settings/experimental/context-rewrite"),
    ("PUT", "/api/settings/experimental/context-rewrite"),
    ("GET", "/api/settings/browser-extension"),
    ("PUT", "/api/settings/browser-extension"),
    ("GET", "/api/settings/computer-use/full-desktop"),
    ("PUT", "/api/settings/computer-use/full-desktop"),
    ("POST", "/api/sessions/{session_id}/context-rewrite/list"),
    ("POST", "/api/sessions/{session_id}/context-rewrite/detail"),
    ("POST", "/api/sessions/{session_id}/context-rewrite/preview-edit"),
    ("POST", "/api/sessions/{session_id}/context-rewrite/save"),
    ("GET", "/api/settings/experimental/restore-points"),
    # Resident avault helper status exposes host process PID/digest/socket match: Owner-only.
    ("GET", "/api/vault/agent/status"),
    ("PUT", "/api/settings/experimental/restore-points"),
    ("GET", "/api/sessions/{session_id}/restore-points"),
    ("POST", "/api/sessions/{session_id}/restore-points"),
    ("POST", "/api/sessions/{session_id}/restore-points/preview-return"),
    ("POST", "/api/sessions/{session_id}/restore-points/return"),
    ("PATCH", "/api/sessions/{session_id}/restore-points/{point_id}"),
    ("DELETE", "/api/sessions/{session_id}/restore-points/{point_id}"),
    # The source filter runs the Owner's local hook scripts on every search and fetch: Owner-only.
    ("GET", "/api/settings/experimental/source-filter"),
    ("GET", "/api/settings/experimental/source-filter/sessions"),
    ("GET", "/api/settings/experimental/source-filter/log"),
    ("GET", "/api/settings/experimental/source-filter/log/by-call"),
    ("GET", "/api/settings/experimental/source-filter/log/{entry_id}"),
    ("DELETE", "/api/settings/experimental/source-filter/log/{entry_id}"),
    ("DELETE", "/api/settings/experimental/source-filter/log"),
    ("PUT", "/api/settings/experimental/source-filter"),
    # Voice hardware pairing starts a LAN listener and binds a device: Owner-only.
    ("GET", "/api/settings/experimental/voicebox"),
    ("POST", "/api/settings/experimental/voicebox/listener"),
    ("POST", "/api/settings/experimental/voicebox/bind"),
    ("POST", "/api/settings/experimental/voicebox/target"),
    ("DELETE", "/api/settings/experimental/voicebox/pairing"),
    ("POST", "/api/settings/experimental/voicebox/reset"),
    # Turning voice hardware on or off, and installing its codec on this computer: Owner-only.
    ("PUT", "/api/settings/experimental/voicebox/enabled"),
    ("POST", "/api/settings/experimental/voicebox/plugin"),
    ("GET", "/api/settings/experimental/voicebox/plugin/{job_id}"),
    ("GET", "/api/mcp/{name}/oauth/start"),
    ("POST", "/api/mcp/{name}/oauth/complete"),
    ("POST", "/api/mcp/{name}/oauth/logout"),
    ("PUT", "/api/permissions/authorized-users"),
    ("PUT", "/api/permissions/projects/{project_id}/access"),
    ("PUT", "/api/permissions/resources/{resource_kind}/{resource_id}/access"),
    ("GET", "/api/agent-onboarding"),
    ("POST", "/api/agent-onboarding"),
    # An unbound setup Owner may restrict which devices can open this host.
    ("POST", "/api/devices/host/network-access"),
    ("POST", "/api/remote-access/vibe-cloud/pair"),
    ("GET", "/api/remote-access/rebind"),
    ("POST", "/api/remote-access/rebind/claims"),
    ("GET", "/api/remote-access/rebind/claims/{claim_id}"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/cancel"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/reset/preview"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/reset"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/reset/unbind/preview"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/reset/unbind"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/reset/local-after-refusal/preview"),
    ("POST", "/api/remote-access/rebind/claims/{claim_id}/reset/local-after-refusal"),
    ("POST", "/api/remote-access/rebind/damaged-reset/preview"),
    ("POST", "/api/remote-access/rebind/damaged-reset"),
    ("POST", "/api/remote-access/unbind/preview"),
    ("POST", "/api/remote-access/unbind/commit"),
    ("POST", "/api/remote-access/claims"),
    ("GET", "/api/remote-access/claims/{claim_id}"),
    ("POST", "/api/remote-access/claims/{claim_id}/cancel"),
    ("GET", "/api/desktop/local-instance"),
    ("POST", "/api/desktop/local-instance/prepare"),
    ("POST", "/api/desktop/claim/v1/admit"),
    ("GET", "/api/devices/connection"),
    ("PATCH", "/api/devices/connection"),
    ("POST", "/api/remote-access/direct/suspend"),
    ("POST", "/api/remote-access/direct/release"),
    ("POST", "/api/internal/read-stats"),
    ("POST", "/api/wechat/qr_login/start"),
    ("POST", "/api/wechat/qr_login/poll"),
    ("POST", "/api/users/{user_id}/admin"),
    ("DELETE", "/api/users/{user_id}"),
    ("POST", "/api/slack/auth_test"),
    ("POST", "/api/discord/auth_test"),
    ("POST", "/api/telegram/auth_test"),
    ("POST", "/api/lark/auth_test"),
    ("POST", "/api/lark/temp_ws/start"),
    ("POST", "/api/lark/temp_ws/stop"),
    ("GET", "/api/platforms/connected-accounts"),
    ("GET", "/api/mail/mailboxes"),
    ("GET", "/api/mail/mailboxes/suggest"),
    ("POST", "/api/mail/mailboxes/open"),
    ("POST", "/api/mail/mailboxes/add"),
    ("POST", "/api/mail/mailboxes/change"),
    ("POST", "/api/mail/mailboxes/close"),
    ("GET", "/api/mail/friends"),
    ("GET", "/api/mail/friends/count"),
    ("GET", "/api/mail/friends/read"),
    ("POST", "/api/mail/friends/add"),
    ("POST", "/api/mail/friends/answer"),
    ("POST", "/api/mail/friends/withdraw"),
    ("POST", "/api/mail/friends/again"),
    ("POST", "/api/mail/friends/remove"),
    ("POST", "/api/mail/friends/find"),
    ("POST", "/api/mail/friends/edit"),
    ("POST", "/api/mail/friends/unblock"),
    ("POST", "/api/mail/friends/block"),
    ("GET", "/api/mail/quiet"),
    ("GET", "/api/mail/quiet/letter"),
    ("GET", "/api/mail/strangers"),
    ("GET", "/api/mail/strangers/stranger"),
    ("POST", "/api/mail/quiet/hand_over"),
    ("GET", "/api/bind-codes"),
    ("POST", "/api/bind-codes"),
    ("DELETE", "/api/bind-codes/{code}"),
    ("GET", "/api/setup/first-bind-code"),
    # Bots are the instance Owner's (docs/plans/bots.md D1, "Web API (owner-only)").
    ("GET", "/api/sessions/main"),
    ("POST", "/api/bots"),
    ("POST", "/api/bots/set"),
    ("POST", "/api/bots/handle-suggestion"),
    ("PATCH", "/api/bots/{handle}"),
    ("GET", "/api/bots/{handle}/remove-preview"),
    ("DELETE", "/api/bots/{handle}"),
    ("PUT", "/api/bots/{handle}/avatar"),
    # Browser policy stays Owner-only. Exact device routes use the independent
    # bearer/code boundary, covered by test_mobile_health.py.
    # Native channel: the browser-policy fallback is Owner. No role substitutes
    # for a device credential or challenge-bound admission code in these handlers.
    ("DELETE", "/api/device/v1/link"),
    ("POST", "/api/device/v1/redeem"),
    ("PUT", "/api/device/v1/manifest"),
    ("POST", "/api/device/v1/requests/claim"),
    ("POST", "/api/device/v1/requests/progress"),
    ("POST", "/api/device/v1/requests/result"),
    ("POST", "/api/device/v1/requests/consent"),
    ("PUT", "/api/device/v1/health/days"),
    ("POST", "/api/mobile/pairings"),
    ("GET", "/api/mobile/requests/{request_id}"),
    ("POST", "/api/mobile/device/v1/pair"),
    ("POST", "/api/mobile/device/v1/binding-ticket"),
    ("POST", "/api/devices/{device_id}/health/revoke"),
    ("POST", "/api/devices/unlinked-health/{device_id}/revoke"),
    ("PUT", "/api/mobile/device/v1/manifest"),
    ("PUT", "/api/mobile/device/v1/health/days"),
    ("POST", "/api/mobile/device/v1/requests/claim"),
    ("POST", "/api/mobile/device/v1/requests/{request_id}/result"),
    ("DELETE", "/api/mobile/device/v1/health"),
    ("DELETE", "/api/mobile/device/v1/"),
    # Using a reset card spends a consumable that cannot be given back: a signed-in
    # Member manages the rest of the Model Hub, not this.
    ("POST", "/api/models/sources/{source_id}/reset-cards/use"),
    # Changing this Avibe's address ends every session and gives the old name
    # away after its waiting period (docs/plans/instance-address-change.md A1).
    ("GET", "/api/instance-address"),
    ("POST", "/api/instance-address/preview"),
    ("POST", "/api/instance-address/change"),
    # Passkey root setup/reset, WebAuthn factor registration, and Standard->Protected
    # conversion stay Owner-only (Passkey holder only).
    ("POST", "/api/vault/setup"),
    ("POST", "/api/vault/passkey/reset"),
    ("POST", "/api/vault/passkey/change/begin"),
    ("POST", "/api/vault/passkey/change/authorize"),
    ("POST", "/api/vault/passkey/change/stage"),
    ("POST", "/api/vault/passkey/change/commit"),
    ("POST", "/api/vault/passkey/change/cancel"),
    ("POST", "/api/vault/authz/factors/webauthn/options"),
    ("POST", "/api/vault/authz/factors/webauthn"),
    ("POST", "/api/vault/secrets/{name}/upgrade-protection/challenge"),
    ("POST", "/api/vault/secrets/{name}/upgrade-protection/rebox"),
    ("POST", "/api/vault/secrets/{name}/upgrade-protection/stage"),
    ("POST", "/api/vault/secrets/{name}/upgrade-protection/cancel"),
    ("POST", "/api/vault/secrets/{name}/upgrade-protection/commit"),
    ("POST", "/api/vault/secrets/{name}/upgrade-protection/cleanup"),
}


def test_vault_passkey_reset_requires_owner_before_dispatch(management_http):
    """The Vault Member namespace must not grant reset or advertise it as available."""
    from storage import vault_setup
    from storage.models import state_meta

    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.insert().values(key=vault_setup.META_KEY, value_json="{}", updated_at="old"))
    member = management_http("member")
    settings = member("GET", "/api/vault/settings")
    assert settings.status_code == 200
    passkey = settings.get_json()["passkey"]
    assert passkey["is_owner"] is False and passkey["can_reset"] is False
    assert passkey["reset_blocked_reason"] == "not_owner"
    for request in (member, management_http("viewer")):
        denied = request("POST", "/api/vault/passkey/reset", payload={})
        assert denied.status_code == 403 and denied.get_json()["required_role"] == "owner"
        assert denied.headers["Cache-Control"] == "no-store"
    assert management_http("owner")("POST", "/api/vault/passkey/reset", payload={}).status_code == 200


@pytest.mark.parametrize(
    ("role", "access_source", "csrf", "expected"),
    [
        ("owner", "owner", True, 200),
        ("owner", "owner", False, 403),
        ("owner", "organization_group", True, 403),
        ("member", "organization_group", True, 403),
        ("viewer", "organization_group", True, 403),
    ],
)
def test_remote_desktop_setting_requires_owner_and_csrf(management_http, monkeypatch, role, access_source, csrf, expected):
    writes = []

    def save(payload, *, user_context, desktop_control_choice):
        assert user_context.is_remote and user_context.is_instance_owner
        assert desktop_control_choice is True
        writes.append(payload)
        config = V2Config.load()
        config.runtime.computer_use_desktop_enabled = payload["runtime"]["computer_use_desktop_enabled"]
        return config

    monkeypatch.setattr(api, "save_config", save)
    monkeypatch.setattr(
        ui_server, "_desktop_control_setting_availability",
        lambda: asyncio.sleep(0, result={"supported": True, "available": True, "reason": None}),
    )
    request = management_http(role, access_source=access_source)
    route = "/api/settings/computer-use/full-desktop"
    if role == "owner" and access_source != "owner":
        status = request("GET", route)
        assert status.status_code == 403 and status.get_json()["code"] == "not_owner"
    response = request("PUT", route, payload={"enabled": True}, csrf=csrf)
    assert response.status_code == expected
    assert writes == ([{"runtime": {"computer_use_desktop_enabled": True}}] if expected == 200 else [])


@pytest.mark.parametrize(
    ("role", "access_source", "csrf", "expected"),
    [
        ("owner", "owner", True, 200),
        ("owner", "owner", False, 403),
        ("owner", "organization_group", True, 403),
        ("member", "organization_group", True, 403),
        ("member", "email", True, 403),
        ("viewer", "organization_group", True, 403),
        ("viewer", "email", True, 403),
    ],
)
def test_remote_browser_extension_setting_preserves_owner_boundary(management_http, monkeypatch, role, access_source, csrf, expected):
    from vibe import browser_channel_setting

    monkeypatch.setattr(browser_channel_setting, "release_ready", lambda: True)
    from core import device_channel_release

    monkeypatch.setattr(device_channel_release, "_browser_account_generation", False)
    health = AsyncMock(return_value={"browser_account_loaded_generation": False})
    monkeypatch.setattr(internal_client, "health_identity", health)
    request = management_http(role, access_source=access_source)
    route = "/api/settings/browser-extension"
    before = paths.get_config_path().read_bytes()
    response = request("GET", route)
    assert response.status_code == (200 if access_source == "owner" else 403)
    if response.status_code == 200:
        assert response.get_json() == {"enabled": False, "activation": "off", "can_enable": True}
    else:
        health.assert_not_awaited()
        assert "activation" not in response.get_json()
    response = request("PUT", route, payload={"enabled": True}, csrf=csrf)
    assert response.status_code == expected, response.get_json()
    if expected == 200:
        saved = browser_channel_setting.read_choice()
        assert request("GET", route).get_json() == {
            "enabled": True, "activation": "restart_required", "can_enable": True, "decision_id": saved.transition.id,
        }
        assert saved.enabled
        close = {"enabled": False, "decision_id": saved.transition.id}
        assert request("PUT", route, payload=close, csrf=False).status_code == 403
        assert request("PUT", route, payload=close, csrf=True).get_json()["closure"] == "closed"
    else:
        assert paths.get_config_path().read_bytes() == before


@pytest.mark.parametrize("blocked", ["config", "pairing_changed"])
def test_current_remote_owner_can_close_the_saved_browser_decision(management_http, monkeypatch, blocked):
    from storage import browser_channel_lifecycle as lifecycle
    from vibe import browser_channel_setting as setting
    from vibe.authorization import instance_owner_context

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    request = management_http("owner")
    path = paths.get_config_path()
    current_config = path.read_bytes()
    if blocked == "pairing_changed":
        former = V2Config.load()
        former.remote_access.vibe_cloud.session_secret = "synthetic-former-binding"
        former.save()
    chosen = setting.save_choice(True, instance_owner_context()).transition
    if blocked == "pairing_changed":
        path.write_bytes(current_config)
    else:
        damaged = json.loads(current_config)
        damaged["runtime"]["skill_observability_enabled"] = "invalid"
        path.write_text(json.dumps(damaged))
    route = "/api/settings/browser-extension"
    view = request("GET", route).get_json()
    assert view["enabled"] and view["blocked"] == blocked and view["decision_id"] == chosen.id
    before = path.read_bytes()
    for name, csrf, expected in (("forged", True, 409), (chosen.id, False, 403)):
        assert request("PUT", route, payload={"enabled": False, "decision_id": name}, csrf=csrf).status_code == expected
        assert lifecycle.read() == chosen
    closed = request("PUT", route, payload={"enabled": False, "decision_id": chosen.id})
    assert closed.status_code == 200 and closed.get_json()["closure"] == "closed"
    assert lifecycle.read().phase == "off" and lifecycle.read().scope == chosen.scope
    assert path.read_bytes() == before


@pytest.mark.parametrize("role", ["member", "owner"])
def test_generic_config_cannot_change_browser_channel_choice(management_http, role):
    from vibe.browser_channel_setting import read_choice

    request = management_http(role)
    assert not read_choice().enabled
    request("POST", "/api/config", payload={"runtime": {"browser_account_channel_enabled": True}})
    assert not read_choice().enabled


def test_retired_bot_reply_setting_has_no_route():
    assert not any(getattr(route, "path", None) == "/api/settings/experimental/bot-replies" for route in ui_server.app.routes)


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer"])
def test_desktop_idle_probe_never_queries_a_remote_selected_runtime(management_http, monkeypatch, role):
    probe = AsyncMock(return_value={"idle_seconds": 7200})
    monkeypatch.setattr(internal_client, "desktop_update_idle", probe)
    response = management_http(role)("GET", "/api/desktop/update/idle")
    assert response.status_code == 403
    assert response.get_json()["error"] == "direct_loopback_required"
    probe.assert_not_awaited()


def test_complete_registered_api_management_inventory():
    endpoints = {
        (method, route.path)
        for route in ui_server.app.routes
        if getattr(route, "path", "").startswith("/api/")
        for method in (getattr(route, "methods", None) or ())
        if method not in {"HEAD", "OPTIONS"}
    }
    # master 297 + 12 MCP Hub routes, classified in tests/test_mcp_hub_api.py, + 8 Bots routes (Owner, above), + 2 notification preference methods
    # + 2 home preference methods (Viewer, like the notification preferences)
    # + 1 direct-path rendezvous (Viewer: transport bootstrap for any signed-in remote user)
    # + 1 direct lifecycle suspend (Owner, with an additional local-only token guard)
    # + 2 HD account metadata mutations (Editor, like other Vault metadata;
    # the service also requires resource-management authority).
    # + 2 Desktop local enrollment methods (Owner and direct-loopback-only).
    # + 3 host-owned update check/channel/auto-update methods (Member).
    # + 1 fresh controller idle probe (Member and direct-loopback-only).
    # + 1 HD Bitcoin public preparation mutation (Editor plus resource management).
    # + 3 shared Vault setup and exact-target policy authorization methods.
    # + 1 atomic Vault field save (Editor namespace plus resource management).
    # + 1 protected-HD exact reconciliation read (create's Editor floor plus saved-ID resource use).
    # + 1 voice consent answer (Editor, with the voice routes it gates).
    # + 2 system schedule device claim/receipt methods (Editor).
    # + 7 independent device routes and 2 Owner-only mobile metadata routes.
    # + 4 account-scoped registry list, self-report and sign-out routes.
    # + 4 personal Live Activity methods (Viewer; controller enforces ownership and session access).
    # + 1 Model Hub reset card use (Owner role, classified in _RETAINED_OWNER_ROUTES).
    # + 3 personal installation claim methods (Owner; browser return is not an API route).
    # + 8 device function, activity and Health ticket methods.
    # + 2 Owner-only connection settings methods.
    # + 3 instance address methods (Owner; the handler also requires the current Owner or direct loopback).
    # + 1 private Desktop claim acknowledgement (Owner and direct-loopback-only).
    # + 6 constrained local rebind/reset methods (Owner and local operator).
    # + 1 host network restriction (Owner, separately limited to unbound installations).
    # + 2 Antigravity auth status/config methods (Member, like Claude/Codex auth) and
    #   1 Antigravity model catalog read (Editor, like Claude/Codex models).
    # Three independent engine channel controls are owner-only, including metadata refresh.
    # Two Owner unbind methods and four direct-loopback-only RB2 confirmation methods.
    # + 3 Owner-only Settings › Experimental › Source filter methods (settings and Session candidates).
    # + 2 Member Direct picker removal/restore methods (write and the read of what it hides).
    # + 1 Viewer session transcript find method (GET /api/sessions/{session_id}/messages/find).
    # + 1 clear-Health-data method (Viewer; the handler also requires live human instance access).
    # + 1 assistant trial method (same authority as backend Settings writes).
    # + 1 Bot conversation reset (Editor floor, with the same Session ACL as message send).
    # + 2 Owner-only Experimental Bot replies setting methods.
    # + 8 native channel methods and 2 signed installation methods.
    # + 6 Owner-only Settings › Experimental › Voice hardware methods.
    # + 1 whole-device clear method (Editor; only an unusable device pool).
    # + 1 Viewer pending device schedule requests read (GET /api/devices/requests/pending; handler scopes strictly to caller's own linked devices).
    # + 3 Owner-only voice hardware on/off and codec install routes (start + job status).
    # + 4 configured assistant settings operations; all require backend-settings write authority.
    # + 1 read-only credential health summary (Member, like Settings diagnostics).
    # + 4 Local database storage slimming diagnostics and control routes (Member, matching GET /api/doctor & POST /api/control).
    # + 1 Standard Vault TOTP code generation route (Member, matching Vault secret use; handler enforces per-secret ACL).
    # + 1 Desktop Vault handoff event (Member namespace, with instance management checked by the handler).
    # + 2 Standard Vault owner view/copy routes (Member floor; service enforces instance management and WebAuthn Passkey verification).
    # + 2 single-definition Harness GET routes (Member namespace, matching GET /api/harness/tasks, /watches, and /runs/{run_id}).
    # + 5 Owner-only source filter rewrite log methods.
    # + 2 Owner-only restore-point settings methods and 5 Session point methods.
    # + 2 Owner-only context editor settings methods and 3 detached Session reads.
    # + 2 Viewer media derivative reads (GET /api/media/{token}/thumb and /preview; handler enforces per-token media ACL).
    # + 1 Owner-only read-only resident avault helper status route (GET /api/vault/agent/status).
    # + 4 Owner-only Standard->Protected Vault conversion routes (challenge, rebox, commit, cleanup).
    # + 1 Member diagnostic report of a chat that opened away from its latest message (POST /api/ui/chat-open; numbers and names only).
    # + 1 Owner-only Vault Passkey reset.
    # + 2 session handover methods with linked-account and chat access checks.
    # + 5 Owner-only Vault Passkey change routes.
    # + 1 Owner-only live IM account status method.
    # + 1 read-attribution snapshot (Owner, with an additional direct-loopback CLI token guard).
    # + 2 Owner-only Session whiteboard setting methods.
    # + 2 Owner-only desktop control setting methods.
    # + 2 Owner-only browser extension setting methods.
    # + 7 direct Owner topic methods.
    # + 2 Owner-only topic-list setting methods and 3 Viewer reads.
    # + 1 Member chat restore.
    # Combined waits list, counts, and manual fire share the Harness namespace.
    # + 2 API-key balance methods (Member, like the subscription quota read and refresh).
    # + 6 direct Owner mailbox methods.
    # + 1 Member read of model supply for visible Bots.
    # + 1 Owner-only Bot removal preview.
    # + 1 Viewer archived chat list.
    # + 10 direct Owner friendship methods.
    # + 4 direct Owner quiet letter methods.
    # + 2 Owner-only damaged remote-access reset methods (local operator).
    # + 13 Owner-only Vault staged setup, recovery code, and recovery-mode Passkey replacement routes.
    assert len(endpoints) == 539
    for route in _VAULT_RECOVERY_ROUTES:
        assert ("POST", route) in endpoints
        assert http_authorization_policy("POST", route).minimum_role == "owner"
    assert ("GET", "/api/archived-chats") in endpoints
    assert http_authorization_policy("GET", "/api/archived-chats").minimum_role == "viewer"
    assert ("POST", "/api/sessions/{session_id}/restore") in endpoints
    assert http_authorization_policy("POST", "/api/sessions/ses_test/restore").minimum_role == "member"
    assert ("GET", "/api/bots/{handle}/card") in endpoints
    assert ("GET", "/api/models/bots") in endpoints
    assert http_authorization_policy("GET", "/api/models/bots").minimum_role == "member"
    for method, path in (("GET", "/api/harness/waits"), ("GET", "/api/harness/waits/counts"),
                         ("POST", "/api/harness/tasks/{task_id}/run"),
                         ("GET", "/api/models/balance"), ("POST", "/api/models/balance/refresh")):
        assert (method, path) in endpoints
        assert http_authorization_policy(method, path).minimum_role == "member"
    assert ("GET", "/api/sessions/{session_id}/browser-handovers") in endpoints
    assert ("POST", "/api/sessions/{session_id}/browser-handovers/{hold_id}/take-back") in endpoints
    assert http_authorization_policy("GET", "/api/sessions/ses_test/browser-handovers").minimum_role == "member"
    assert http_authorization_policy("POST", "/api/sessions/ses_test/browser-handovers/hold/take-back").minimum_role == "member"
    assert ("GET", "/api/vault/agent/status") in endpoints
    assert http_authorization_policy("GET", "/api/vault/agent/status").minimum_role == "owner"
    assert ("GET", "/api/media/{token}/thumb") in endpoints
    assert http_authorization_policy("GET", "/api/media/tok/thumb").minimum_role == "viewer"
    assert ("GET", "/api/media/{token}/preview") in endpoints
    assert http_authorization_policy("GET", "/api/media/tok/preview").minimum_role == "viewer"
    assert ("GET", "/api/harness/tasks/{task_id}") in endpoints
    assert http_authorization_policy("GET", "/api/harness/tasks/task-1").minimum_role == "member"
    assert ("GET", "/api/harness/watches/{watch_id}") in endpoints
    assert http_authorization_policy("GET", "/api/harness/watches/watch-1").minimum_role == "member"
    assert ("POST", "/api/vault/desktop-passkey-handoff") in endpoints
    assert http_authorization_policy("POST", "/api/vault/desktop-passkey-handoff").minimum_role == "member"
    assert ("POST", "/api/vault/secrets/{name}/totp") in endpoints
    assert http_authorization_policy("POST", "/api/vault/secrets/GITHUB_LOGIN/totp").minimum_role == "member"
    assert ("GET", "/api/storage/slim") in endpoints
    assert http_authorization_policy("GET", "/api/storage/slim").minimum_role == "member"
    for suffix in ("online", "cancel", "compact"):
        route = f"/api/storage/slim/{suffix}"
        assert ("POST", route) in endpoints
        assert http_authorization_policy("POST", route).minimum_role == "member"
    assert ("GET", "/api/health") in endpoints
    assert http_authorization_policy("GET", "/api/health").minimum_role == "member"
    for method in ("GET", "POST", "PATCH", "DELETE"):
        collection = method in {"GET", "POST"}
        route = "/api/settings/assistants" if collection else "/api/settings/assistants/{backend}"
        assert (method, route) in endpoints
        assert http_authorization_policy(method, route.replace("{backend}", "assistant-0123456789abcdef")).minimum_role == "member"
    assert ("POST", "/api/sessions/{session_id}/reset") in endpoints
    trial = ("POST", "/api/settings/assistants/trial")
    assert trial in endpoints
    assert http_authorization_policy(*trial).minimum_role == "member"
    assert ("POST", "/api/devices/health/clear") in endpoints
    assert http_authorization_policy("POST", "/api/devices/health/clear").minimum_role == "viewer"
    assert ("POST", "/api/devices/storage/clear") in endpoints
    assert http_authorization_policy("POST", "/api/devices/storage/clear").minimum_role == "member"
    assert ("GET", "/api/sessions/{session_id}/messages/find") in endpoints
    assert http_authorization_policy("GET", "/api/sessions/ses_1/messages/find").minimum_role == "viewer"
    for method in ("GET", "POST"):
        assert (method, "/api/backend/antigravity/auth") in endpoints
        assert http_authorization_policy(method, "/api/backend/antigravity/auth").minimum_role == "member"
    assert ("GET", "/api/antigravity/models") in endpoints
    assert http_authorization_policy("GET", "/api/antigravity/models").minimum_role == "member"
    for action in ("check", "update", "auto-update"):
        path = f"/api/dependencies/model-hub-engine/{action}"
        assert ("POST", path) in endpoints
        assert http_authorization_policy("POST", path).minimum_role == "owner"
    for method, path in (
        ("GET", "/api/web-push/live-activities/turn"),
        ("GET", "/api/web-push/live-activities/{activity_id}"),
        ("PUT", "/api/web-push/live-activities/{activity_id}"),
        ("DELETE", "/api/web-push/live-activities/{activity_id}"),
    ):
        assert (method, path) in endpoints
        assert http_authorization_policy(method, path).minimum_role == "viewer"
    for path in ("/api/system-schedule/claim", "/api/system-schedule/receipt"):
        assert ("POST", path) in endpoints
        assert http_authorization_policy("POST", path).minimum_role == "member"
    idle_policy = http_authorization_policy("GET", "/api/desktop/update/idle")
    assert idle_policy.minimum_role == "member"
    assert idle_policy.direct_loopback_only
    for method, path in (
        ("GET", "/api/desktop/local-instance"),
        ("POST", "/api/desktop/local-instance/prepare"),
        ("POST", "/api/desktop/claim/v1/admit"),
    ):
        assert (method, path) in endpoints
        policy = http_authorization_policy(method, path)
        assert policy.minimum_role == "owner"
        assert policy.direct_loopback_only
    # Members who use Vault read avault's authorization state and can start host authorization.
    for method in ("GET", "POST"):
        assert (method, "/api/vault/avault-authorization") in endpoints
        assert http_authorization_policy(method, "/api/vault/avault-authorization").minimum_role == "member"
    for tool in ("web_search", "web_fetch"):
        retry_route = f"/api/models/hosted-tools/{tool}/services/{{source_id}}/retry"
        assert ("POST", retry_route) in endpoints
        assert http_authorization_policy("POST", retry_route).minimum_role == "member"
    assert ("GET", "/api/sessions/main") in endpoints
    assert http_authorization_policy("POST", "/api/vault/requests/{request_id}/approve-delete").minimum_role == "member"
    # Vault settings remain in the Member namespace; Viewer never gains access.
    for method in ("GET", "PATCH"):
        assert http_authorization_policy(method, "/api/vault/settings").minimum_role == "member"
    for method in ("PUT", "DELETE"):
        assert (method, "/api/vault/secrets/{name}/fields/{field}") in endpoints
        assert http_authorization_policy(method, "/api/vault/secrets/LOGIN/fields/username").minimum_role == "member"
    for method, path in (
        ("GET", "/api/vault/secrets/{name}/hd-reconciliation"),
        ("POST", "/api/vault/secrets/{name}/fields"),
        ("POST", "/api/vault/secrets/{name}/accounts"),
        ("POST", "/api/vault/secrets/{name}/bitcoin-address-types"),
        ("PATCH", "/api/vault/secrets/{name}/accounts/{account}"),
        ("POST", "/api/vault/secrets/{name}/signing-policy"),
        ("POST", "/api/vault/secrets/{name}/signing-policy/challenge"),
        ("POST", "/api/vault/secrets/{name}/standard-reveal"),
        ("POST", "/api/vault/secrets/{name}/standard-reveal/challenge"),
    ):
        assert (method, path) in endpoints
        assert http_authorization_policy(method, path).minimum_role == "member"
    # Passkey setup/reset, WebAuthn factor registration, and Standard->Protected
    # conversion stay Owner-only (Passkey holder only; never callable by Members).
    for method, path in (
        ("POST", "/api/vault/setup"),
        ("POST", "/api/vault/passkey/reset"),
        ("POST", "/api/vault/passkey/change/begin"),
        ("POST", "/api/vault/passkey/change/authorize"),
        ("POST", "/api/vault/passkey/change/stage"),
        ("POST", "/api/vault/passkey/change/commit"),
        ("POST", "/api/vault/passkey/change/cancel"),
        ("POST", "/api/vault/authz/factors/webauthn/options"),
        ("POST", "/api/vault/authz/factors/webauthn"),
        ("POST", "/api/vault/secrets/{name}/upgrade-protection/challenge"),
        ("POST", "/api/vault/secrets/{name}/upgrade-protection/rebox"),
        ("POST", "/api/vault/secrets/{name}/upgrade-protection/stage"),
        ("POST", "/api/vault/secrets/{name}/upgrade-protection/cancel"),
        ("POST", "/api/vault/secrets/{name}/upgrade-protection/commit"),
        ("POST", "/api/vault/secrets/{name}/upgrade-protection/cleanup"),
    ):
        assert (method, path) in endpoints
        assert http_authorization_policy(method, path).minimum_role == "owner"
    assert http_authorization_policy("POST", "/api/desktop-mini/session").minimum_role == "member"
    assert http_authorization_policy("GET", "/api/desktop/capabilities").minimum_role == "member"
    assert http_authorization_policy("GET", "/api/desktop/computer-use/status").minimum_role == "member"
    assert ("POST", "/api/desktop/update/request") in endpoints
    assert http_authorization_policy("POST", "/api/desktop/update/request").minimum_role == "member"
    for action in ("check", "prereleases", "auto-update"):
        assert ("POST", f"/api/update/{action}") in endpoints
        assert http_authorization_policy("POST", f"/api/update/{action}").minimum_role == "member"
    # Additive read-only backend projection inherits native backend-management
    # authorization; it does not grant lower-tier credential-management access.
    assert ("GET", "/api/backend/{name}/connection") in endpoints
    assert http_authorization_policy("GET", "/api/backend/claude/connection").minimum_role == "member"
    # Frozen from 1b191200c: independently protect all existing lower-tier grants.
    baseline_read_roles = json.loads(
        (Path(__file__).parent / "fixtures/member_management_existing_read_roles.json").read_text()
    )
    # Main's initializer stays owner-only; the read-only Bot roster supplies its Session ID.
    baseline_read_roles.pop("GET /api/sessions/main")
    # Passkey root setup and WebAuthn factor registration are tightened to Owner-only.
    baseline_read_roles.pop("POST /api/vault/setup", None)
    baseline_read_roles.pop("POST /api/vault/authz/factors/webauthn", None)
    baseline_read_roles.pop("POST /api/vault/authz/factors/webauthn/options", None)
    baseline_read_roles.update({
        "GET /api/bots": "viewer",
        "GET /api/bots/example/avatar": "viewer",
        "GET /api/bots/example/card": "viewer",
        "GET /api/antigravity/models": "editor",
        # Viewer reaches these handlers, not the operation: link checks the caller's
        # current installation SID, subject and binding; approval also checks the
        # account authority, exact request, display and lease (device_health_consent).
        "POST /api/devices/self/link": "viewer",
        "POST /api/devices/self/health-approval": "viewer",
        "GET /api/devices/activity": "viewer",
        "GET /api/devices/requests/pending": "viewer",
        "POST /api/devices/health/clear": "viewer",
        "POST /api/devices/storage/clear": "editor",
        "GET /api/devices/example/health": "viewer",
        "GET /api/devices/example/health/reads": "viewer",
        "PUT /api/devices/example/notifications": "viewer",
        "PUT /api/devices/example/schedule": "viewer",
        "GET /api/web-push/live-activities/turn": "viewer",
        "GET /api/web-push/live-activities/example": "viewer",
        "PUT /api/web-push/live-activities/example": "viewer",
        "DELETE /api/web-push/live-activities/example": "viewer",
        "GET /api/archived-chats": "viewer",
        "GET /api/topic-list": "viewer",
        "GET /api/topic-list/page": "viewer",
        "GET /api/topic-list/row/example": "viewer",
        "GET /api/sessions/example/messages/find": "viewer",
        "GET /api/media/example/thumb": "viewer",
        "GET /api/media/example/preview": "viewer",
        "POST /api/sessions/example/reset": "editor",
        "POST /api/sessions/example/quota-continuations/example/cancel": "editor",
    })
    def concrete_path(raw):
        if raw == "/api/settings/assistants/{backend}":
            return raw.replace("{backend}", "assistant-0123456789abcdef")
        return re.sub(r"\{[^}]+\}", "example", raw)

    actual_roles = {}
    owners = {
        (method, raw)
        for method, raw in endpoints
        if http_authorization_policy(method, concrete_path(raw)).minimum_role == "owner"
    }
    assert owners == _RETAINED_OWNER_ROUTES
    for method, raw in endpoints:
        path = concrete_path(raw)
        minimum = http_authorization_policy(method, path).minimum_role
        assert minimum in {"viewer", "member", "owner"}, (method, raw, minimum)
        actual_roles[f"{method} {path}"] = minimum
        for kind in ("personal", "organization"):
            for role in ("owner", "member", "viewer", None):
                context = AuthorizationContext(
                    instance_role=role,
                    instance_kind=kind,
                    organization_role="owner",
                    is_remote=True,
                )
                if role in {"owner", "member"}:
                    assert context.has_role(minimum) == (role == "owner" or (method, raw) not in _RETAINED_OWNER_ROUTES)
                if role == "viewer":
                    old_minimum = baseline_read_roles.get(f"{method} {path}")
                    assert context.has_role(minimum) is (old_minimum == "viewer"), (role, method, path)
                if role is None:
                    assert not context.has_role(minimum), (method, raw)
            legacy_editor = context_from_session_payload(
                {
                    "sub": "legacy-editor",
                    "vibe_instance_role": "editor",
                    "vibe_instance_access_source": "organization_group",
                    "vibe_instance_kind": kind,
                    "vibe_organization_role": "owner",
                }
            )
            assert legacy_editor.instance_role == "member"
            assert legacy_editor.has_role(minimum) == ((method, raw) not in _RETAINED_OWNER_ROUTES), (
                kind, method, path
            )
    expected_viewer_routes = {route for route, role in baseline_read_roles.items() if role == "viewer"}
    historical_editor_routes = {route for route, role in baseline_read_roles.items() if role == "editor"}
    assert {route for route, role in actual_roles.items() if role == "viewer"} == expected_viewer_routes
    for route in historical_editor_routes:
        assert actual_roles.get(route) == "member", route


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer"])
def test_desktop_local_enrollment_refuses_every_remote_role(management_http, role):
    """Cloud ownership never authorizes a Desktop local enrollment mutation."""
    request_http = management_http(role)
    for method, path in (
        ("GET", "/api/desktop/local-instance"),
        ("POST", "/api/desktop/local-instance/prepare"),
        ("POST", "/api/desktop/claim/v1/admit"),
    ):
        response = request_http(method, path, payload={} if method == "POST" else None)
        assert response.status_code == 403
        assert response.get_json() == {"ok": False, "error": "direct_loopback_required"}


@pytest.mark.parametrize("role, status", [("viewer", 403), ("editor", 200), ("member", 200), ("owner", 200)])
def test_authorize_avault_http_needs_instance_management(management_http, monkeypatch, role, status):
    started = []
    monkeypatch.setattr(api, "start_avault_authorization", lambda: started.append(True) or {"ok": True})
    request_http = management_http(role)

    assert request_http("GET", "/api/vault/avault-authorization").status_code == status
    response = request_http("POST", "/api/vault/avault-authorization", payload={})

    assert response.status_code == status, response.get_json()
    assert started == ([True] if status == 200 else [])


@pytest.mark.parametrize("role, status", [("viewer", 403), ("editor", 200), ("member", 200), ("owner", 200)])
def test_approve_delete_http_uses_management_authority(management_http, role, status):
    """The real HTTP path must pass remote authority to the deletion transaction."""
    from sqlalchemy import select
    from storage import vault_service
    from storage.models import vault_requests, vault_secrets
    from storage.vault_crypto import Sealed

    request_http = management_http(role)
    routes = [
        route for route in ui_server.app.routes
        if getattr(route, "path", "") == "/api/vault/requests/{request_id}/approve-delete"
        and "POST" in (getattr(route, "methods", None) or ())
    ]
    assert len(routes) == 1
    # Native registration uses the handler itself, not a compat endpoint wrapper.
    assert routes[0].endpoint is ui_server.vault_request_approve_delete_post
    engine = api._vault_engine()
    try:
        with engine.begin() as conn:
            vault_service.create_secret(conn, name="DELETE_HTTP", sealed=Sealed("ct", "nonce", "wrap"))
            pending = vault_service.create_delete_request(conn, "DELETE_HTTP")
        response = request_http("POST", f"/api/vault/requests/{pending['id']}/approve-delete", payload={})
        assert response.status_code == status, response.get_json()
        with engine.connect() as conn:
            remaining = conn.execute(select(vault_secrets.c.name).where(vault_secrets.c.name == "DELETE_HTTP")).first()
            decided = conn.execute(select(vault_requests.c.status).where(vault_requests.c.id == pending["id"])).scalar_one()
        if status == 403:
            assert response.get_json()["error"] == "instance_access_forbidden"
            assert remaining is not None and decided == "pending"
        else:
            assert response.get_json()["removed"] is True
            assert remaining is None and decided == "approved"
    finally:
        engine.dispose()


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer", None])
def test_backend_connection_native_route_preserves_management_roles(management_http, monkeypatch, role):
    request = management_http(role or "viewer", authenticated=role is not None)
    readiness = AsyncMock(return_value={"ok": True, "ready": True, "application": "applied"})
    ipc = AsyncMock(side_effect=AssertionError("no live IPC"))
    monkeypatch.setattr(api, "get_backend_connection", readiness)
    monkeypatch.setattr(internal_client, "backend_application", ipc)
    admitted = role in {"owner", "member", "editor"}
    for name in ("claude", "codex", "opencode"):
        response = request("GET", f"/api/backend/{name}/connection")
        if admitted:
            assert response.status_code == 200, response.get_json()
            assert response.get_json() == readiness.return_value
            assert response.headers["Cache-Control"] == "private, no-store"
            readiness.assert_awaited_with(name)
        else:
            assert response.status_code in {401, 403}, response.get_json()
            readiness.assert_not_awaited()
    previous_calls = readiness.await_count
    unsupported = request("GET", "/api/backend/unknown/connection")
    assert unsupported.status_code == (400 if admitted else 401 if role is None else 403)
    assert readiness.await_count == previous_calls
    ipc.assert_not_awaited()


@pytest.mark.parametrize(
    "role, payload, status",
    [
        ("viewer", {"strict_approvals": True}, 403),
        ("viewer", {"unlock_window_seconds": 1800}, 403),
        ("viewer", {"last_grant_ttl": 1800}, 403),
        ("viewer", {"strict_approvals": True, "unlock_window_seconds": 1800, "last_grant_ttl": 1800}, 403),
        ("editor", {"strict_approvals": True}, 200),
        ("editor", {"unlock_window_seconds": 1800}, 200),
        ("editor", {"last_grant_ttl": 1800}, 200),
        ("editor", {"last_grant_ttl": "one-time"}, 200),
        ("editor", {"strict_approvals": True, "unlock_window_seconds": 1800, "last_grant_ttl": 1800}, 200),
        ("member", {"strict_approvals": True}, 200),
        ("owner", {"strict_approvals": True}, 200),
    ],
)
def test_vault_settings_patch_http_splits_field_authority(management_http, role, payload, status):
    """Vault settings require Member (including legacy wire editor alias); Viewer gains nothing."""
    from sqlalchemy import select
    from storage import vault_service
    from storage.models import state_meta

    request = management_http(role)
    owner = management_http("owner")
    before = owner("GET", "/api/vault/settings")
    assert before.status_code == 200, before.get_json()
    before_settings = before.get_json()["settings"]
    assert request("GET", "/api/vault/settings").status_code == status
    engine = api._vault_engine()
    try:
        with engine.connect() as conn:
            stored_before = conn.execute(
                select(state_meta).where(state_meta.c.key == vault_service.VAULT_SETTINGS_META_KEY)
            ).first()
    finally:
        engine.dispose()

    response = request("PATCH", "/api/vault/settings", payload=payload)
    assert response.status_code == status, response.get_json()
    body = response.get_json()
    after = owner("GET", "/api/vault/settings")
    assert after.status_code == 200, after.get_json()
    if status == 403:
        assert body["error"] == "instance_access_forbidden"
        assert after.get_json()["settings"] == before_settings
        engine = api._vault_engine()
        try:
            with engine.connect() as conn:
                stored_after = conn.execute(
                    select(state_meta).where(state_meta.c.key == vault_service.VAULT_SETTINGS_META_KEY)
                ).first()
            assert stored_after == stored_before  # Not even a normalized/default settings row was written.
        finally:
            engine.dispose()
    else:
        expected = dict(before_settings)
        expected.update(payload)
        assert body["ok"] is True
        assert body["settings"] == after.get_json()["settings"] == expected


def test_connection_route_honors_runtime_override(management_http, monkeypatch):
    from types import SimpleNamespace
    from vibe import ui_connection_routes

    runtime = SimpleNamespace(view=lambda actor: {'operation': 'test-override'})
    monkeypatch.setattr(ui_connection_routes, 'runtime', runtime)
    result = management_http('owner')('GET', '/api/devices/connection')
    assert result.status_code == 200
    assert result.get_json() == {'operation': 'test-override'}


@pytest.mark.parametrize('role,expected', [(None, 401), ('viewer', 403), ('editor', 403), ('member', 403), ('owner', 200)])
def test_connection_page_role_gate(management_http, role, expected):
    request = management_http(role, authenticated=role is not None)
    route = '/api/devices/connection'
    result = request('GET', route)
    assert result.status_code == expected
    if expected != 200:
        assert 'settings' not in result.get_json()
    else:
        assert 'operation' in result.get_json() and 'relay' not in result.get_json()
        assert request('PATCH', route, payload={'setting':'direct','to':True}, csrf=False).status_code == 403
    denied = request('PATCH', route, payload={'setting':'relay','to':False})
    assert denied.status_code == (403 if expected == 200 else expected)
    if expected == 200:
        assert denied.get_json()['error'] == 'relay_not_enrolled'


@pytest.mark.parametrize("role", ["member", "owner"])
def test_manager_saves_config_credentials_and_reads_masked_result(management_http, role):
    request = management_http(role)
    before = V2Config.load().remote_access
    response = request(
        "POST",
        "/api/config",
        payload={
            "slack": {"bot_token": "xoxb-test-member-token", "app_token": "xapp-test-member-token"},
            "runtime": {"log_level": "DEBUG"},
        },
    )
    assert response.status_code == 200, response.get_json()
    saved = V2Config.load()
    assert saved.slack.bot_token == "xoxb-test-member-token"
    assert saved.runtime.log_level == "DEBUG"
    assert saved.remote_access == before
    response = request("GET", "/api/config")
    assert response.status_code == 200
    assert "xoxb-test-member-token" not in json.dumps(response.get_json())
    assert response.get_json()["runtime"]["log_level"] == "DEBUG"
    switches = response.get_json()["remote_access"]["vibe_cloud"]
    assert ("direct" in switches) is (role == "owner")
    assert ("public_relay_trial" in switches) is (role == "owner")


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer"])
@pytest.mark.parametrize("scope", ["selected", "all"])
def test_generic_config_hides_cocoon_policy_without_resetting_persistence(management_http, role, scope):
    """The generic config serializer must not bypass the dedicated Owner-only selection API."""
    from config.v2_config import ModelHubHostedToolConfig, ModelHubSourceFilterPolicy

    config = V2Config.load()
    policy = ModelHubSourceFilterPolicy(True, scope, ("ses_private_bot",))
    config.model_hub.hosted_tools["web_search"] = ModelHubHostedToolConfig(source_filter_policy=policy)
    config.save()
    request = management_http(role)
    responses = [request("GET", "/api/config")]
    if role != "viewer":
        # An unrelated save uses the unredacted persistence base, not the HTTP
        # projection; even a submitted Model Hub section is read-only here.
        payload = {"show_duration": not config.show_duration}
        if role in {"owner", "member"}:
            payload["model_hub"] = {"hosted_tools": {"web_search": {"source_filter_policy": None}}}
        responses.append(request("POST", "/api/config", payload=payload))
    for response in responses:
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        setting = body.get("model_hub", {}).get("hosted_tools", {}).get("web_search", {})
        if role == "owner":
            assert setting["source_filter_policy"] == policy.to_payload()
        else:
            assert "source_filter_policy" not in setting and "source_filter" not in setting
            assert "ses_private_bot" not in json.dumps(body)
    saved = V2Config.load().model_hub.hosted_tools["web_search"].to_payload()
    assert saved["source_filter_policy"] == policy.to_payload()
    assert saved.get("source_filter", False) is (scope == "all")


@pytest.mark.parametrize(('role', 'patch', 'error'), [
    ('owner', {'trusted_public_origins': ['https://workbench.example.test']}, 'proxy_origin_change_requires_direct_owner'),
    ('member', {'setup_port': 16318}, 'listener_change_requires_owner'),
    ('member', {'setup_host': 'localhost'}, 'listener_change_requires_owner'),
    ('member', {'browser_lan_enabled': True}, 'browser_lan_change_requires_owner'),
])
def test_network_authority_change_rejected_without_writing(management_http, role, patch, error):
    request = management_http(role)
    before = paths.get_config_path().read_bytes()
    refused = request('POST', '/api/config', payload={'language': 'zh', 'ui': patch})
    assert refused.status_code == 403 and refused.get_json()['error'] == error
    assert paths.get_config_path().read_bytes() == before


@pytest.mark.parametrize(('host', 'port', 'listeners', 'allowed'), [
    ('127.0.0.1', 15131, [('127.0.0.1', 15131)], True),
    ('127.0.0.1', 15132, [('127.0.0.1', 15131)], False),
    ('127.0.0.2', 15131, [('127.0.0.1', 15131)], False),
    ('127.0.0.1', 15131, [('127.0.0.1', 15132)], False),
    ('127.0.0.1', 15131, [('0.0.0.0', 15131)], False),
    ('127.0.0.1', 15131, [], False),
])
def test_member_reload_preserves_the_verified_live_endpoint(management_http, monkeypatch, host, port, listeners, allowed):
    from types import SimpleNamespace
    from tests.test_host_network_access import Acceptor
    from tests.test_ui_server_reload import _ImmediateThread
    from vibe import runtime

    request = management_http('member')
    config = V2Config.load()
    config.ui.setup_host, config.ui.setup_port = '127.0.0.1', 15131
    config.save()
    server = SimpleNamespace(started=True, should_exit=False, servers=[Acceptor(h, p) for h, p in listeners])
    calls = []
    monkeypatch.setattr(ui_server, '_server', server)
    monkeypatch.setattr(runtime, 'read_status', lambda: {})
    monkeypatch.setattr(runtime, 'write_status', lambda *_: None)
    monkeypatch.setattr(runtime, 'spawn_background', lambda argv, *_: calls.append(argv) or 123)
    # Replace only this module's launcher; TestClient needs its real portal threads.
    monkeypatch.setattr(ui_server, 'threading', SimpleNamespace(Thread=_ImmediateThread))
    response = request('POST', '/api/ui/reload', payload={'host': host, 'port': port})
    if allowed:
        assert response.status_code == 200 and [argv[3:] for argv in calls] == [['127.0.0.1', '15131']]
    else:
        assert response.status_code == 403 and response.get_json()['error'] == 'listener_change_requires_owner'
        assert calls == [] and not server.should_exit


def test_network_authority_unchanged_round_trip_and_direct_owner_edit(management_http):
    local = ui_server.app.test_client()
    origins = ['https://workbench.example.test']
    direct = local.post('/api/config', json={'ui': {'trusted_public_origins': origins}},
                        headers=csrf_headers(local, 'http://127.0.0.1'))
    assert direct.status_code == 200 and V2Config.load().ui.trusted_public_origins == origins
    ui = V2Config.load().ui
    echoed = management_http('member')('POST', '/api/config', payload={
        'ui': {'trusted_public_origins': origins, 'setup_port': ui.setup_port, 'setup_host': ui.setup_host},
        'runtime': {'log_level': 'DEBUG'},
    })
    assert echoed.status_code == 200 and V2Config.load().runtime.log_level == 'DEBUG'
    remote = management_http('owner')
    assert remote('POST', '/api/config', payload={'ui': {'setup_port': ui.setup_port + 1}}).status_code == 200
    assert remote('POST', '/api/config', payload={'ui': {'trusted_public_origins': []}}).status_code == 403
    assert V2Config.load().ui.trusted_public_origins == origins


@pytest.mark.parametrize(
    "payload",
    [
        {"slack": {"require_bind": True}},
        {"telegram": {"allowed_user_ids": ["attacker"]}},
        {"telegram": {"allowed_chat_ids": ["attacker"]}},
        {"ui": {"trusted_public_origins": ["https://attacker.example"]}},
        {"remote_access": {"vibe_cloud": {"instance_id": "other"}}},
        {"__avibe_list_ops": {"telegram.allowed_user_ids": {"add": ["attacker"]}}},
        {"discord": {"guild_allowlist": ["attacker"]}},
    ],
)
def test_member_generic_config_protects_access_fields(management_http, payload):
    request = management_http()
    before = paths.get_config_path().read_bytes()
    response = request("POST", "/api/config", payload=payload)
    assert response.status_code in {400, 403}, response.get_json()
    assert paths.get_config_path().read_bytes() == before


def test_legacy_discord_admission_survives_member_credential_migration(management_http):
    request = management_http()
    config_payload = json.loads(paths.get_config_path().read_text())
    config_payload["discord"] = {"bot_token": "test-token", "guild_denylist": ["blocked"]}
    paths.get_config_path().write_text(json.dumps(config_payload))
    response = request("POST", "/api/config", payload={"discord": {"bot_token": "new-test-token"}})
    assert response.status_code == 200, response.get_json()
    store = SettingsStore.get_instance()
    assert not store.is_guild_enabled("discord", "blocked")
    assert store.is_guild_enabled("discord", "other")
    response = request("POST", "/api/config", payload={"discord": {"guild_denylist": []}})
    assert response.status_code == 403, response.get_json()
    assert not store.is_guild_enabled("discord", "blocked")


def test_member_config_equal_protected_echo_is_valid_but_omission_cannot_reset(management_http):
    request = management_http()
    config = V2Config.load()
    config.slack.require_bind = True
    config.save()
    assert (
        request("POST", "/api/config", payload={"slack": {"require_bind": True}, "language": "zh"}).status_code == 200
    )
    assert request("POST", "/api/config", payload={"runtime": {"log_level": "DEBUG"}}).status_code == 200
    assert V2Config.load().slack.require_bind
    assert request("POST", "/api/config", payload={"slack": None}).status_code == 403
    assert V2Config.load().slack.require_bind


@pytest.mark.parametrize("role", ["viewer"])
def test_organization_owner_does_not_supply_instance_management(management_http, role):
    request = management_http(role, organization_role="owner")
    before = paths.get_config_path().read_bytes()
    response = request("POST", "/api/config", payload={"runtime": {"log_level": "DEBUG"}})
    assert response.status_code in {400, 403}
    assert request("PUT", "/api/workbench/prefs", payload={"background_work_banner_enabled": False}).status_code == 403
    assert paths.get_config_path().read_bytes() == before


@pytest.mark.parametrize("csrf,origin", [(False, None), (True, "https://attacker.example")])
def test_member_csrf_still_precedes_management_effects(management_http, csrf, origin):
    request = management_http()
    before = paths.get_config_path().read_bytes()
    response = request("POST", "/api/config", payload={"language": "zh"}, csrf=csrf, origin=origin)
    assert response.status_code == 403
    assert paths.get_config_path().read_bytes() == before


def test_unauthenticated_remote_management_is_denied(management_http):
    request = management_http(authenticated=False)
    response = request("POST", "/api/config", payload={"language": "zh"})
    assert response.status_code in {401, 403}


def test_connected_accounts_require_instance_owner_before_ipc(management_http, monkeypatch):
    from types import SimpleNamespace

    import httpx
    from core import internal_server

    account = {"platform": "slack", "workspace_name": "Team", "bot_name": "Helper", "verified_at": "2026-01-01T00:00:00Z"}
    accounts = {"slack": account}
    transport = SimpleNamespace(connected_accounts=lambda: accounts)
    app = internal_server.create_app(SimpleNamespace(im_client=transport))
    calls = []

    def endpoint(_path):
        calls.append(True)
        return SimpleNamespace(base_url="http://controller", headers={}, descriptor=None)

    monkeypatch.setattr(internal_client, "_resolve_endpoint", endpoint)
    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.ASGITransport(app=app))
    path = "/api/platforms/connected-accounts"
    for role in ("viewer", "member", None):
        request = management_http(role, authenticated=role is not None)
        assert request("GET", path).status_code in {401, 403}
        if role:
            catalog = request("GET", "/api/platforms")
            assert catalog.status_code == 200 and b"connected_account" not in catalog.content
    assert calls == []
    owner = management_http("owner")
    response = owner("GET", path)
    assert response.get_json() == {"platforms": {"slack": {"connected_account": account}}}
    assert "no-store" in response.headers["Cache-Control"]
    accounts.clear()
    assert owner("GET", path).get_json() == {"platforms": {}}


@pytest.mark.parametrize("platform", ["slack", "telegram", "discord"])
def test_saved_im_verification_only_returns_identity_to_owner(management_http, monkeypatch, platform):
    result = {"ok": True, "response": {"team": "Team", "username": "Helper"}}

    async def verify(*args, **kwargs):
        return result

    if platform == "slack":
        monkeypatch.setattr(api, "slack_auth_test", lambda *a, **kw: result)
    else:
        monkeypatch.setattr(api, f"{platform}_auth_test_async", verify)
    path = f"/api/{platform}/auth_test"
    member = management_http("member")
    assert member("POST", path, payload={}).status_code == 403
    assert member("POST", path, payload={"bot_token": "supplied"}).status_code == 403
    owner = management_http("owner")
    assert owner("POST", path, payload={"bot_token": ""}).get_json() == result
    result = {"ok": False, "error": "provider_error"}
    assert owner("POST", path, payload={}).get_json() == result


@pytest.mark.parametrize("role", ["member", "owner"])
def test_settings_bind_codes_require_instance_owner(management_http, role):
    """PERMISSIONS-013: read and save replies keep the same access-administration boundary."""
    record = {
        "code": "fixture-code", "type": "expiring", "created_at": "2026-01-01",
        "expires_at": "2099-01-01", "is_active": True, "used_by": ["telegram::prior"],
    }
    store = SettingsStore.get_instance()
    store.settings.bind_codes = [BindCode(**record)]
    store.save()
    request = management_http(role, organization_role="owner" if role == "member" else "member")
    read = request("GET", "/api/settings?platform=telegram")
    bulk = request("POST", "/api/settings", payload={"platform": "telegram", "channels": {"chat": {}}})
    single = request("PATCH", "/api/settings/scope", payload={
        "platform": "telegram", "scope": "channel", "id": "chat", "changes": {"require_mention": True},
    })
    for response in (read, bulk):
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["bind_codes"] == ([record] if role == "owner" else [])
        if role != "owner":
            assert record["code"] not in json.dumps(response.get_json())
    assert single.status_code == 200, single.get_json()
    assert single.get_json()["settings"]["require_mention"] is True
    assert record["code"] not in json.dumps(single.get_json())

    owner = management_http("owner")
    assert owner("GET", "/api/bind-codes").get_json()["bind_codes"] == [record]
    assert owner("GET", "/api/setup/first-bind-code").get_json()["code"] == record["code"]


def test_settings_without_explicit_context_omit_bind_codes(management_http):
    store = SettingsStore.get_instance()
    store.settings.bind_codes = [BindCode("fixture-code", "one_time", "2026-01-01")]
    store.save()
    assert api.get_settings("telegram")["bind_codes"] == []
    assert api.save_settings({"platform": "telegram"})["bind_codes"] == []


def test_member_channel_and_dm_preferences_preserve_access_state(management_http):
    """PERMISSIONS-013: Instance Member manages settings while preserving access administration."""

    store = SettingsStore.get_instance()
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=True)})
    store.set_users_for_platform("telegram", {"bound": UserSettings(is_admin=True, enabled=False, bound_at="old")})
    store.save()
    request = management_http()
    response = request(
        "POST",
        "/api/settings",
        payload={
            "platform": "telegram",
            "channels": {"chat": {"enabled": False, "require_mention": False, "custom_cwd": "/tmp/ordinary"}},
        },
    )
    assert response.status_code == 200, response.get_json()
    assert not store.find_channel("chat", platform="telegram").enabled
    assert store.find_channel("chat", platform="telegram").require_bind
    name_edit = {"platform": "telegram", "users": {"bound": {"display_name": "成员"}}}
    assert request("POST", "/api/users", payload=name_edit).status_code == 403
    owner = management_http("owner")
    saved = owner("POST", "/api/users", payload=name_edit).get_json()["users"]["bound"]
    assert saved["display_name"] == "成员" and saved["display_name_custom"] is True
    assert request("POST", "/api/users", payload={
        "platform": "telegram", "users": {"bound": {"display_name": "", "display_name_custom": False}},
    }).status_code == 403
    response = request(
        "POST",
        "/api/users",
        payload={"platform": "telegram", "users": {"bound": {"custom_cwd": "/tmp/dm"}}},
    )
    assert response.status_code == 200, response.get_json()
    user = store.get_user("bound", platform="telegram")
    assert (user.is_admin, user.enabled, user.bound_at, user.custom_cwd) == (True, False, "old", "/tmp/dm")
    readback = request("GET", "/api/users?platform=telegram").get_json()
    assert readback["users"]["bound"]["display_name"] == "成员"
    for patch in ({"new": {}}, {"bound": {"enabled": True}}, {"bound": {"is_admin": False}}):
        assert request("POST", "/api/users", payload={"platform": "telegram", "users": patch}).status_code == 403
    assert set(store.get_users_for_platform("telegram")) == {"bound"}
    assert not store.get_user("bound", platform="telegram").enabled


def test_scope_bot_patch_requires_web_owner(management_http):
    """PERMISSIONS-013: use the signed role, never an identity in the request body."""
    from core.vibe_agents import VibeAgentStore

    agents = VibeAgentStore()
    agents.ensure_main_bot_agent()
    agents.close()
    owner, member = management_http("owner"), management_http("member")
    path = "/api/settings/scope"
    body = {
        "platform": "telegram", "scope": "channel", "id": "chat", "expected_agent_name": None,
        "changes": {"routing": {"bot_handle": "main"}, "require_bind": False},
    }
    assert member("PATCH", path, payload=body).status_code == 403
    missing = owner("PATCH", path, payload={**body, "changes": {"routing": {"bot_handle": "missing"}}})
    assert missing.status_code == 400 and missing.get_json()["code"] == "bot_not_found"
    saved = owner("PATCH", path, payload=body).get_json()
    assert saved["settings"]["bot_available"] is True and "needs_new_session" not in saved
    clear = {**body, "expected_bot_handle": "main", "changes": {"routing": {"bot_handle": None}}}
    assert member("PATCH", path, payload=clear).status_code == 403
    assert owner("PATCH", path, payload=clear).status_code == 200


def test_member_scope_patch_preserves_access_state(management_http):
    """PERMISSIONS-013: the single-scope settings PATCH keeps the same Member boundary."""

    store = SettingsStore.get_instance()
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(enabled=True, require_bind=True)})
    store.set_users_for_platform("telegram", {"bound": UserSettings(is_admin=True, enabled=False, bound_at="old")})
    store.save()
    request = management_http()

    def patch(scope, native_id, changes):
        return request("PATCH", "/api/settings/scope", payload={
            "platform": "telegram", "scope": scope, "id": native_id, "changes": changes,
        })

    assert patch("channel", "chat", {"custom_cwd": "/tmp/ordinary"}).status_code == 200
    assert patch("user", "bound", {"display_name": "成员"}).status_code == 403
    saved = management_http("owner")("PATCH", "/api/settings/scope", payload={
        "platform": "telegram", "scope": "user", "id": "bound", "changes": {"display_name": "成员"},
    }).get_json()["settings"]
    assert saved["display_name_custom"] is True
    assert patch("user", "bound", {"display_name": "成员", "custom_cwd": "/tmp/dm"}).status_code == 200
    assert patch("channel", "chat", {"require_bind": False}).status_code == 403
    assert patch("user", "bound", {"enabled": True}).status_code == 403
    refused = patch("user", "bound", {"is_admin": False})
    assert refused.status_code == 400 and refused.get_json()["code"] == "invalid_changes"
    store = SettingsStore.get_instance()
    channel, user = store.find_channel("chat", platform="telegram"), store.get_user("bound", platform="telegram")
    assert (channel.custom_cwd, channel.require_bind) == ("/tmp/ordinary", True)
    assert (user.display_name, user.custom_cwd, user.is_admin, user.enabled) == ("成员", "/tmp/dm", True, False)


@pytest.mark.parametrize(
    "channels", [{}, {"chat": {}}, {"chat": {"require_bind": None}}, {"chat": {"require_bind": False}}]
)
def test_member_channel_replacement_preserves_binding_effect(management_http, channels):
    store = SettingsStore.get_instance()
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=True)})
    store.save()
    response = management_http()("POST", "/api/settings", payload={"platform": "telegram", "channels": channels})
    assert response.status_code == (200 if channels == {"chat": {}} else 403), response.get_json()
    assert store.find_channel("chat", platform="telegram").require_bind


@pytest.mark.parametrize("parent,override", [(True, False), (False, True), (True, True), (False, None)])
def test_thread_deletion_compares_actual_parent_fallback(management_http, parent, override):
    store = SettingsStore.get_instance()
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=parent)})
    store.update_thread("chat", "7", ChannelSettings(require_bind=override), platform="telegram")
    response = management_http()("DELETE", "/api/settings/thread?platform=telegram&channel_id=chat&thread_id=7")
    assert response.status_code == (200 if parent == bool(override) else 403), response.get_json()


@pytest.mark.parametrize("mutation", ["remove", "role", "disable"])
def test_locked_member_save_cannot_undo_concurrent_membership_change(management_http, mutation):
    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"bound": UserSettings(bound_at="old")})
    store.save()
    stale = copy.deepcopy(store.settings)
    if mutation == "remove":
        store.set_users_for_platform("telegram", {})
    else:
        user = store.get_user("bound", platform="telegram")
        if mutation == "role":
            user.is_admin = True
        else:
            user.enabled = False
    store.save()
    fresh = store._service.load_state()
    stale.users["telegram::bound"].custom_cwd = "/tmp/stale-preference"
    with pytest.raises(InstanceAuthorizationError):
        store._service.save_state(stale, user_context=MEMBER)
    assert store._service.load_state() == fresh


def test_member_guild_aliases_cannot_change_admission(management_http):
    store = SettingsStore.get_instance()
    store.set_guilds_for_platform("discord", {"blocked": GuildSettings(enabled=False)}, default_enabled=True)
    store.save()
    request = management_http()
    for payload in (
        {"guilds": {}, "guild_default_enabled": True},
        {"guild_allowlist": ["new"], "guild_default_enabled": False},
        {"guilds": {"blocked": {"enabled": True}}},
    ):
        response = request("POST", "/api/settings", payload={"platform": "discord", **payload})
        assert response.status_code == 403, response.get_json()
        assert not store.is_guild_enabled("discord", "blocked")


def test_member_workbench_preferences_round_trip(management_http):
    request = management_http()
    response = request("PUT", "/api/workbench/prefs", payload={"background_work_banner_enabled": False})
    assert response.status_code == 200, response.get_json()
    assert request("GET", "/api/workbench/prefs").get_json()["background_work_banner_enabled"] is False


@pytest.mark.parametrize("role", ["member", "editor", "viewer"])
def test_im_verification_requires_instance_owner(management_http, monkeypatch, role):
    request = management_http(role, organization_role="owner")
    for platform in ("slack", "discord", "telegram", "lark"):
        suffix = "" if platform == "slack" else "_async"
        monkeypatch.setattr(api, f"{platform}_auth_test{suffix}", lambda *a, **kw: pytest.fail("unexpected dispatch"))
        draft = {"app_id": "app", "app_secret": "draft"} if platform == "lark" else {"bot_token": "draft"}
        proxy = {"proxy_url": "http://localhost:8080"}
        for payload in ({}, draft, proxy, {**draft, **proxy}):
            response = request("POST", f"/api/{platform}/auth_test", payload=payload)
            assert response.status_code == 403
            assert response.get_json()["required_role"] == "owner"

    for action in ("start", "stop"):
        monkeypatch.setattr(api, f"lark_temp_ws_{action}", lambda *a: pytest.fail("unexpected dispatch"))
        assert request("POST", f"/api/lark/temp_ws/{action}", payload={}).status_code == 403


def test_lark_setup_connection_handles_unavailable_credentials(management_http, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("fixture detail")

    monkeypatch.setattr(api, "_lark_credentials", unavailable)
    response = management_http("owner")("POST", "/api/lark/temp_ws/start", payload={})
    assert response.get_json() == {"ok": False, "error": "provider_error"}


@pytest.mark.parametrize("platform", ["slack", "discord", "telegram", "lark"])
def test_im_verification_owner_settings(management_http, monkeypatch, platform, caplog):
    from types import SimpleNamespace
    from slack_sdk.web import WebClient

    saved, draft = "saved-fixture", "draft-fixture"
    proxy = "http://fixture:proxy-password@localhost:8080"
    observed = []
    monkeypatch.setattr(api, "_stored_platform_secret", lambda *args: saved)
    monkeypatch.setattr(api, "_lark_credentials", lambda app, secret, domain: ("app", secret or saved, "lark"))
    monkeypatch.setattr("vibe.proxy.get_system_socks_proxy", lambda: None)
    path = f"/api/{platform}/auth_test"
    request = management_http("owner")
    credential = {"app_id": "app", "app_secret": draft} if platform == "lark" else {"bot_token": draft}
    identity = {"team": "Example", "user": "Bot"} if platform == "slack" else {"id": 12, "username": "Bot"}
    success = {"ok": True} if platform == "lark" else {"ok": True, "response": identity}
    failure = None

    def verify(value):
        observed.append(value)
        if failure:
            raise failure
        return identity

    def slack_call(self, *args, **kwargs):
        self._logger.debug("Settings request %s", self.token)
        return SimpleNamespace(data=verify(self.token))

    async def discord_call(token, *args, **kwargs):
        return verify(token)

    async def lark_call(app, secret, *args, **kwargs):
        verify(secret)
        return "tenant-fixture"

    monkeypatch.setattr(WebClient, "auth_test", slack_call)
    monkeypatch.setattr(api, "_discord_api_get_async", discord_call)
    monkeypatch.setattr(api, "_lark_tenant_token_async", lark_call)
    monkeypatch.setattr(api, "_telegram_get_me", discord_call)
    caplog.set_level("DEBUG")
    assert request("POST", path, payload={}).get_json() == success
    assert request("POST", path, payload={**credential, "proxy_url": proxy}).get_json() == success
    invalid_proxies = ["file:///tmp", "http://", "ftp://fixture:proxy-password@localhost", "http://localhost:99999",
                       "socks5h://localhost:1080", "socks5://localhost", 1]
    if platform == "telegram":
        invalid_proxies.extend(["https://localhost:8443", "http://localhost"])
    for invalid in invalid_proxies:
        assert request("POST", path, payload={"proxy_url": invalid}).get_json() == {"ok": False, "error": "invalid_proxy"}
    assert observed == [saved, draft]
    detail = f"{saved} {proxy}"
    for failure, code in ((ValueError(detail), "invalid_response"), (TimeoutError(detail), "network"),
                          (RuntimeError(detail), "provider_error")):
        assert request("POST", path, payload={"proxy_url": proxy}).get_json() == {"ok": False, "error": code}
    assert observed[2:] == [saved] * 3
    assert all(text not in caplog.text for text in (saved, draft, "proxy-password", proxy))


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer"])
def test_remote_management_handlers_reach_only_stubbed_host_effects(management_http, monkeypatch, role):
    from vibe import cli

    calls = []

    def effect(name):
        def run(*args, **kwargs):
            calls.append((name, args, kwargs))
            return {"ok": True, "operation": name}

        return run

    async def runtime_effect(*args, **kwargs):
        return effect("runtime")(*args, **kwargs)
    monkeypatch.setattr(api, "get_backend_runtime_async", runtime_effect)
    monkeypatch.setattr(api, "start_dependency_install_job", effect("dependency"))
    monkeypatch.setattr(cli, "_doctor", effect("doctor"))
    monkeypatch.setattr(remote_access, "apply_settings", effect("transport"))
    request = management_http(role)
    admitted = role in {"owner", "member", "editor"}
    for method, path, payload in (
        ("GET", "/api/backend/claude/runtime", None),
        ("POST", "/api/dependencies/avault/install", {}),
        ("POST", "/api/doctor", {"deep": True}),
        ("POST", "/api/remote-access/settings", {"connector_mode": "manual"}),
    ):
        response = request(method, path, payload=payload)
        assert response.status_code == (200 if admitted else 403), response.get_json()
        if admitted:
            assert response.get_json()["ok"]
    assert [call[0] for call in calls] == (
        ["runtime", "dependency", "doctor", "transport"] if admitted else []
    )
    if calls:
        assert calls[0][1] == ("claude", None)
        assert calls[1][1] == ("avault",)
        assert calls[2][2]["deep"] is True


@pytest.mark.parametrize("child_requires_bind", [True, False])
def test_channel_delete_checks_descendant_policy_in_same_transaction(management_http, child_requires_bind):
    from core import chat_discovery

    chat_discovery.remember_thread("telegram", "chat", "7")
    store = SettingsStore.get_instance()
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=False)})
    store.update_thread("chat", "7", ChannelSettings(require_bind=child_requires_bind), platform="telegram")
    before = store._service.load_state()
    response = management_http()("POST", "/api/channels/delete", payload={"platform": "telegram", "id": "chat"})
    assert response.status_code == (403 if child_requires_bind else 200), response.get_json()
    after = store._service.load_state()
    if child_requires_bind:
        assert after == before
    else:
        assert after.channels == {} and after.threads == {}


def test_remote_member_vault_metadata_and_protected_use_boundary(management_http):
    from storage import vault_service
    from storage.vault_crypto import Sealed

    engine = api._vault_engine()
    try:
        with engine.begin() as conn:
            create_fixture_secret(
                conn,
                name="MANAGED_TEST",
                protection="protected",
                sealed=Sealed(ciphertext="ct", nonce="n", wrap_meta="wm"),
            )
        request = management_http()
        response = request(
            "PATCH", "/api/vault/secrets/MANAGED_TEST", payload={"description": "managed metadata", "tags": ["test"]}
        )
        assert response.status_code == 200, response.get_json()
        with engine.connect() as conn:
            row = vault_service.get_secret_meta(conn, "MANAGED_TEST")
            assert row["description"] == "managed metadata" and row["tags"] == ["test"]
            result = vault_service.resolve_secret_access(
                conn, "MANAGED_TEST", session_id="ses-test", user_context=MEMBER
            )
            assert result["status"] == "approval_required"
            assert result.get("envelope") is None
        assert (
            management_http("viewer")(
                "PATCH", "/api/vault/secrets/MANAGED_TEST", payload={"description": "forbidden"}
            ).status_code
            == 403
        )
    finally:
        engine.dispose()


def test_member_remote_transport_save_preserves_pairing_identity(management_http, monkeypatch):
    monkeypatch.setattr(remote_access, "status", lambda *args: {"running": False, "ok": True})
    monkeypatch.setattr(remote_access, "edge_binding_error", lambda *args: None)
    request = management_http()
    before = V2Config.load().remote_access.vibe_cloud
    response = request("POST", "/api/remote-access/settings", payload={"auto_recovery": not before.auto_recovery})
    assert response.status_code == 200 and response.get_json()["settings_applied"], response.get_json()
    after = V2Config.load().remote_access.vibe_cloud
    assert after.auto_recovery != before.auto_recovery
    assert (after.instance_id, after.instance_secret, after.session_secret) == (
        before.instance_id,
        before.instance_secret,
        before.session_secret,
    )
    for field in ("instance_id", "session_secret", "instance_secret", "backend_url"):
        response = request("POST", "/api/remote-access/settings", payload={field: "injected"})
        assert response.get_json()["error"] == "remote_access_settings_invalid"
    assert V2Config.load().remote_access.vibe_cloud == after


@pytest.mark.parametrize("surface", ["users", "channels", "thread", "thread_delete", "guilds", "config_guilds"])
def test_uncommitted_member_candidate_cannot_escape_through_owner_request(management_http, monkeypatch, surface):
    """Two real HTTP worker threads overlap between mutation and guarded save."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"bound": UserSettings(is_admin=False)})
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=True)})
    store.update_thread("chat", "7", ChannelSettings(require_bind=False), platform="telegram")
    store.set_guilds_for_platform("discord", {"blocked": GuildSettings(enabled=False)}, default_enabled=True)
    store.save()
    before = store._service.load_state()
    member = management_http()
    owner = management_http("owner")
    prepared, owner_done = Event(), Event()
    save = SettingsStore.save

    def paused_save(candidate, *, user_context=None):
        if user_context is not None and user_context.instance_role == "member":
            prepared.set()
            assert owner_done.wait(10), "Owner request did not finish while Member candidate was private"
        return save(candidate, user_context=user_context)

    monkeypatch.setattr(SettingsStore, "save", paused_save)
    mutations = {
        "users": ("POST", "/api/users", {"platform": "telegram", "users": {"bound": {"is_admin": True}}}),
        "channels": ("POST", "/api/settings", {"platform": "telegram", "channels": {"chat": {"require_bind": False}}}),
        "thread": (
            "POST",
            "/api/settings/thread",
            {"platform": "telegram", "channel_id": "chat", "thread_id": "7", "settings": {"require_bind": True}},
        ),
        "thread_delete": ("DELETE", "/api/settings/thread?platform=telegram&channel_id=chat&thread_id=7", None),
        "guilds": ("POST", "/api/settings", {"platform": "discord", "guilds": {"blocked": {"enabled": True}}}),
        "config_guilds": ("POST", "/api/config", {"discord": {"guild_denylist": []}}),
    }
    method, route, payload = mutations[surface]
    with ThreadPoolExecutor(max_workers=2) as pool:
        member_job = pool.submit(member, method, route, payload=payload)
        assert prepared.wait(10)
        try:
            # Read the shared cache as a controller would, before Owner's save.
            assert SettingsStore.get_instance().settings == before
            if surface == "config_guilds":
                # Config holds its own lock, so overlap the controller's existing
                # shared-store writer, which does not need to load config.
                def controller_save():
                    store.set_channels_for_platform("slack", {"ordinary": ChannelSettings(enabled=True)})
                    store.save()

                pool.submit(controller_save).result(timeout=10)
            else:
                owner_job = pool.submit(
                    owner,
                    "POST",
                    "/api/settings",
                    payload={"platform": "slack", "channels": {"ordinary": {"enabled": True}}},
                )
                response = owner_job.result(timeout=10)
                assert response.status_code == 200, response.get_json()
        finally:
            owner_done.set()
        response = member_job.result(timeout=10)
    assert response.status_code == 403, response.get_json()
    after = store._service.load_state()
    assert after.users == before.users and after.threads == before.threads
    assert after.guilds == before.guilds
    assert after.channels["telegram::chat"].require_bind
    assert after.channels["slack::ordinary"].enabled


@pytest.mark.parametrize("role", ["member", "owner"])
@pytest.mark.parametrize("surface", ["users", "channels", "thread", "thread_delete", "guilds", "config_guilds"])
def test_overlapping_settings_requests_keep_both_scopes(management_http, monkeypatch, role, surface):
    """Successful private writes merge into the lock-fresh state, not a stale whole snapshot."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"bound": UserSettings()})
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=True)})
    store.set_channels_for_platform("slack", {
        "ordinary": ChannelSettings(custom_cwd="/before"),
        "removed": ChannelSettings(),
    })
    store.update_thread("chat", "7", ChannelSettings(require_bind=True), platform="telegram")
    store.set_guilds_for_platform("discord", {"blocked": GuildSettings(enabled=False)}, default_enabled=True)
    store.save()
    first, owner = management_http(role), management_http("owner")
    prepared, committed = Event(), Event()
    save = SettingsStore.save

    def paused_save(candidate, *, user_context=None):
        if user_context is not None and not prepared.is_set():
            prepared.set()
            assert committed.wait(10)
        return save(candidate, user_context=user_context)

    monkeypatch.setattr(SettingsStore, "save", paused_save)
    mutations = {
        "users": ("POST", "/api/users", {"platform": "telegram", "users": {"bound": {"custom_cwd": "/first"}}}),
        "channels": ("POST", "/api/settings", {"platform": "telegram", "channels": {"chat": {"custom_cwd": "/first"}}}),
        "thread": ("POST", "/api/settings/thread", {
            "platform": "telegram", "channel_id": "chat", "thread_id": "7", "settings": {"custom_cwd": "/first"},
        }),
        "thread_delete": ("DELETE", "/api/settings/thread?platform=telegram&channel_id=chat&thread_id=7", None),
        "guilds": ("POST", "/api/settings", {"platform": "discord", "guilds": {"blocked": {"enabled": False}}}),
        "config_guilds": ("POST", "/api/config", {"discord": {"guild_denylist": ["blocked"]}}),
    }
    method, route, payload = mutations[surface]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(first, method, route, payload=payload)
        assert prepared.wait(10)
        try:
            if surface == "config_guilds":
                # The config writer holds config lock; overlap the existing
                # controller writer, not a second request needing that lock.
                def controller_save():
                    store.set_channels_for_platform("slack", {
                        "ordinary": ChannelSettings(custom_cwd="/second"),
                        "added": ChannelSettings(enabled=True),
                    })
                    store.save()

                pool.submit(controller_save).result(timeout=10)
            else:
                response = pool.submit(owner, "POST", "/api/settings", payload={
                    "platform": "slack", "channels": {
                        "ordinary": {"custom_cwd": "/second"}, "added": {"enabled": True},
                    },
                }).result(timeout=10)
                assert response.status_code == 200, response.get_json()
        finally:
            committed.set()
        response = pending.result(timeout=10)
    assert response.status_code == 200, response.get_json()
    after = store._service.load_state()
    assert after.channels["slack::ordinary"].custom_cwd == "/second"
    assert after.channels["slack::added"].enabled
    assert "slack::removed" not in after.channels
    if surface in {"users", "channels", "thread"}:
        changed = {
            "users": after.users["telegram::bound"],
            "channels": after.channels["telegram::chat"],
            "thread": after.threads["telegram::chat/7"],
        }
        assert changed[surface].custom_cwd == "/first"
    elif surface == "thread_delete":
        assert not after.threads


@pytest.mark.parametrize("mutation", ["remove", "role", "disable"])
def test_private_member_dm_save_refuses_changed_membership(management_http, monkeypatch, mutation):
    """The real HTTP candidate must not resurrect or rewrite a concurrently changed user."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"bound": UserSettings()})
    store.save()
    request = management_http()
    prepared, committed = Event(), Event()
    save = SettingsStore.save

    def paused_save(candidate, *, user_context=None):
        if user_context is not None:
            prepared.set()
            assert committed.wait(10)
        return save(candidate, user_context=user_context)

    monkeypatch.setattr(SettingsStore, "save", paused_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(request, "POST", "/api/users", payload={
            "platform": "telegram", "users": {"bound": {"custom_cwd": "/stale"}},
        })
        assert prepared.wait(10)
        try:
            if mutation == "remove":
                store.set_users_for_platform("telegram", {})
            elif mutation == "role":
                store.get_user("bound", platform="telegram").is_admin = True
            else:
                store.get_user("bound", platform="telegram").enabled = False
            pool.submit(store.save).result(timeout=10)
            fresh = store._service.load_state()
        finally:
            committed.set()
        response = pending.result(timeout=10)
    assert response.status_code == 403, response.get_json()
    assert store._service.load_state() == fresh


def test_member_stale_access_snapshot_cannot_replay_untouched_rows(management_http, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = SettingsStore.get_instance()
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings()})
    store.set_users_for_platform("telegram", {"changed": UserSettings(), "removed": UserSettings()})
    store.set_guilds_for_platform("discord", {"before": GuildSettings()}, default_enabled=False)
    store.settings.bind_codes = [BindCode("old", "one_time", "now")]
    store.save()
    request = management_http()
    prepared, committed = Event(), Event()
    save = SettingsStore.save

    def paused_save(candidate, *, user_context=None):
        if user_context is not None:
            prepared.set()
            assert committed.wait(10)
        return save(candidate, user_context=user_context)

    monkeypatch.setattr(SettingsStore, "save", paused_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(request, "POST", "/api/settings", payload={
            "platform": "telegram", "channels": {"chat": {"custom_cwd": "/ordinary"}},
        })
        assert prepared.wait(10)
        try:
            store.set_users_for_platform("telegram", {
                "changed": UserSettings(is_admin=True, enabled=False), "added": UserSettings(),
            })
            store.set_guilds_for_platform("discord", {"after": GuildSettings()}, default_enabled=False)
            store.settings.bind_codes = [BindCode("new", "one_time", "now")]
            pool.submit(store.save).result(timeout=10)
            fresh = store._service.load_state()
        finally:
            committed.set()
        response = pending.result(timeout=10)
    assert response.status_code == 403, response.get_json()
    after = store._service.load_state()
    assert after.channels["telegram::chat"].custom_cwd is None
    assert after.users == fresh.users
    assert after.guilds == fresh.guilds and after.guild_default_enabled == fresh.guild_default_enabled
    assert after.bind_codes == fresh.bind_codes


@pytest.mark.parametrize("field", ["is_admin", "enabled", "require_bind"])
def test_member_explicit_unchanged_access_echo_is_checked_against_fresh_state(management_http, monkeypatch, field):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"bound": UserSettings(is_admin=False, enabled=True)})
    store.set_channels_for_platform("telegram", {"chat": ChannelSettings(require_bind=False)})
    store.save()
    request = management_http()
    prepared, committed = Event(), Event()
    save = SettingsStore.save

    def paused_save(candidate, *, user_context=None):
        if user_context is not None:
            prepared.set()
            assert committed.wait(10)
        return save(candidate, user_context=user_context)

    monkeypatch.setattr(SettingsStore, "save", paused_save)
    if field == "require_bind":
        route = "/api/settings"
        payload = {"platform": "telegram", "channels": {"chat": {field: False}}}
    else:
        route = "/api/users"
        payload = {"platform": "telegram", "users": {"bound": {field: field == "enabled"}}}
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(request, "POST", route, payload=payload)
        assert prepared.wait(10)
        try:
            if field == "require_bind":
                store.find_channel("chat", platform="telegram").require_bind = True
            else:
                setattr(store.get_user("bound", platform="telegram"), field, field == "is_admin")
            pool.submit(store.save).result(timeout=10)
            fresh = store._service.load_state()
        finally:
            committed.set()
        response = pending.result(timeout=10)
    assert response.status_code == 403, response.get_json()
    assert store._service.load_state() == fresh


@pytest.mark.parametrize("raw", [
    b"{", b"[]", b"null", b"\xff", b'{"discord": []}',
    b'{"discord": {"bot_token": 12}}', b'{"discord": {"thread_auto_archive_minutes": 13}}',
])
def test_member_settings_save_uses_config_recovery_semantics(management_http, raw):
    config_path = paths.get_config_path()
    config_path.write_bytes(raw)
    # Startup accepts these released/damaged shapes with recovery defaults.
    recovered = V2Config.load()
    assert recovered.load_warnings
    result = api.save_settings({"platform": "telegram", "channels": {"safe": {"enabled": True}}}, user_context=MEMBER)
    assert "safe" in result["channels"]
    with contextlib.closing(SettingsStore()) as saved:
        assert saved.find_channel("safe", platform="telegram").enabled
    assert config_path.read_bytes() == raw  # The policy read never persists recovery.


@pytest.mark.parametrize("role", ["member", "owner"])
def test_legacy_opencode_catalog_clears_recovery_and_allows_config_save(management_http, role):
    """MODEL-HUB-MIGRATION-001: disk migration restores settings writes for both roles."""
    request = management_http(role)
    path = paths.get_config_path()
    payload = json.loads(path.read_text())
    payload["model_hub"]["agents"]["opencode"].pop("models")
    path.write_text(json.dumps(payload))

    response = request("GET", "/api/config")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["config_recovery"]["required"] is False
    response = request("POST", "/api/config", payload={"show_duration": True})
    assert response.status_code == 200, response.get_json()
    saved = V2Config.load()
    assert saved.load_warnings == ()
    assert saved.show_duration is True
    assert saved.model_hub.agents["opencode"].models == []
    assert json.loads(path.read_text())["remote_access"] == payload["remote_access"]


@pytest.mark.parametrize("discord", [[], "invalid", {"bot_token": 12}])
@pytest.mark.parametrize("surface", ["channels", "thread", "users"])
def test_remote_member_can_save_with_recovered_discord_section(management_http, discord, surface):
    store = SettingsStore.get_instance()
    store.set_users_for_platform("telegram", {"bound": UserSettings()})
    store.save()
    request = management_http()
    config_path = paths.get_config_path()
    payload = json.loads(config_path.read_text())
    payload["discord"] = discord
    config_path.write_text(json.dumps(payload))
    mutations = {
        "channels": ("/api/settings", {"platform": "telegram", "channels": {"safe": {"enabled": True}}}),
        "thread": ("/api/settings/thread", {
            "platform": "telegram", "channel_id": "safe", "thread_id": "7", "settings": {"enabled": True},
        }),
        "users": ("/api/users", {"platform": "telegram", "users": {"bound": {"custom_cwd": "/recovered"}}}),
    }
    route, body = mutations[surface]
    response = request("POST", route, payload=body)
    assert response.status_code == 200, response.get_json()
    after = store._service.load_state()
    if surface == "channels":
        assert after.channels["telegram::safe"].enabled
    elif surface == "thread":
        assert after.threads["telegram::safe/7"].enabled
    else:
        assert after.users["telegram::bound"].custom_cwd == "/recovered"
    # Unrelated remote identity remains intact and the raw file is not repaired here.
    assert json.loads(config_path.read_text()) == payload


def test_recovery_keeps_valid_legacy_guild_admission_policy(management_http):
    request = management_http()
    config_path = paths.get_config_path()
    payload = json.loads(config_path.read_text())
    payload["discord"] = {"guild_allowlist": ["allowed"], "guild_denylist": ["blocked"]}
    payload["runtime"] = []
    config_path.write_text(json.dumps(payload))
    recovered = V2Config.load()
    assert recovered.load_warnings
    assert recovered.discord.guild_allowlist == ["allowed"]
    response = request("POST", "/api/settings", payload={
        "platform": "discord", "guild_allowlist": ["attacker"],
    })
    assert response.status_code == 403, response.get_json()
    response = request("POST", "/api/settings", payload={
        "platform": "discord", "guilds": {"allowed": {"enabled": True}, "blocked": {"enabled": False}},
        "guild_default_enabled": False,
    })
    assert response.status_code == 200, response.get_json()
    assert json.loads(config_path.read_text()) == payload
