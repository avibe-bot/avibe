"""Wire fixtures produced by the real device-channel handlers and native routes (#4510).

Drives the real FastAPI native routes (with the release switch enabled only via the
existing test seam) and the real push handoff in a hermetic temporary home using a
fixed wall clock and seeded synthetic tokens. The checked-in JSON files under
``tests/fixtures/device_channel_wire/`` are parsed by iOS App tests; drift in the
instance's wire format fails Python CI.

Regenerate with:
    AVIBE_UPDATE_DEVICE_CHANNEL_WIRE_FIXTURES=1 uv run pytest tests/test_device_channel_wire_fixtures.py
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import random
import secrets
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config.v2_config import (
    AgentsConfig,
    PlatformsConfig,
    RemoteAccessConfig,
    RuntimeConfig,
    SlackConfig,
    UiConfig,
    V2Config,
)
from core import device_channel_release, inbox_events, web_push
from core.handlers import device_health_service, device_health_transaction, device_schedule, devices
from storage import (
    device_push_registry as pushes,
    known_devices,
    mobile_read_proof,
    mobile_store,
    project_access_service,
    projects_service,
    web_push_service,
)
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, remote_device_sessions
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_device_origin  # noqa: F401
from storage.remote_access_authorization_service import reconcile_instance_binding
from tests.device_channel_fixture import accept_instance_account, enable_channel
from tests.ui_server_test_helpers import csrf_headers
from vibe import permissions, remote_access, ui_device_channel_routes as routes, ui_server
from vibe.authorization import AuthorizationContext

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "device_channel_wire"
UPDATE_ENV = "AVIBE_UPDATE_DEVICE_CHANNEL_WIRE_FIXTURES"
REGENERATE_CMD = f"{UPDATE_ENV}=1 uv run pytest tests/test_device_channel_wire_fixtures.py"

FIXED_NOW = 1796040000  # 2026-11-30T12:00:00Z
FIXED_ISO = datetime.fromtimestamp(FIXED_NOW, timezone.utc).isoformat()
FIXED_DAY = "2026-11-30"
FIXED_PREVIOUS_DAY = "2026-11-29"
ORIGIN = "https://fixture.avibe.bot"
INSTANCE_ID = "inst_fixture_001"
SESSION_ID = "ses_fixture_001"


def _canonical_json(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _http_fixture(method: str, path: str, body: dict, response) -> dict:
    assert response.headers.get("cache-control") == "no-store"
    payload = response.json()
    assert type(payload.get('device_channel')) is int and payload['device_channel'] == 1
    return {
        "request": {
            "method": method,
            "path": path,
            "body": body,
        },
        "status": response.status_code,
        "response": payload,
    }


def _challenge(bearer: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(bearer.encode("ascii")).digest()).decode("ascii").rstrip("=")


def _deterministic_secrets(monkeypatch, seed: int = 20261130) -> random.Random:
    rng = random.Random(seed)

    def token_bytes(nbytes: int | None = None) -> bytes:
        return rng.randbytes(32 if nbytes is None else nbytes)

    def token_hex(nbytes: int | None = None) -> str:
        return token_bytes(nbytes).hex()

    def token_urlsafe(nbytes: int | None = None) -> str:
        return base64.urlsafe_b64encode(token_bytes(nbytes)).decode("ascii").rstrip("=")

    monkeypatch.setattr(secrets, "token_bytes", token_bytes)
    monkeypatch.setattr(secrets, "token_hex", token_hex)
    monkeypatch.setattr(secrets, "token_urlsafe", token_urlsafe)
    return rng


def _fixture_config() -> V2Config:
    config = V2Config(
        mode="self_host",
        version="v2",
        platform="slack",
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        slack=SlackConfig(bot_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
        ui=UiConfig(),
        remote_access=RemoteAccessConfig(),
        language="en",
    )
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = INSTANCE_ID
    cloud.instance_kind = "personal"
    cloud.instance_secret = "fixture-runtime-credential"
    cloud.client_id = "vr_fixture_client"
    cloud.public_url = ORIGIN
    cloud.session_secret = "fixture-session-secret"
    cloud.token_endpoint = "https://backend.example.invalid/oauth/token"
    cloud.redirect_uri = f"{ORIGIN}/auth/callback"
    cloud.jwks_uri = "https://backend.example.invalid/oauth/jwks.json"
    cloud.issuer = "https://backend.example.invalid"
    return config


def _session_claims(config: V2Config, *, role: str) -> dict[str, str | int]:
    return {
        "vibe_instance_id": config.remote_access.vibe_cloud.instance_id,
        "vibe_instance_role": role,
        "vibe_instance_access_source": "owner" if role == "owner" else "email",
        "vibe_instance_authorization_revision": 1,
    }


def _signed_client(cookie: str):
    c = ui_server.app.test_client()
    c.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="fixture.avibe.bot")
    return c


def _login_phone(config: V2Config, subject: str, role: str, *, installation: str, display_name: str):
    cookie = remote_access.make_session_cookie(
        config,
        f"{subject}@example.invalid",
        subject,
        session_claims=_session_claims(config, role=role),
        device_headers={"User-Agent": "AvibeIOS/1.0.0"},
    )
    signed = _signed_client(cookie)
    describe = signed.post(
        "/api/devices/self",
        base_url=ORIGIN,
        headers=csrf_headers(signed, ORIGIN),
        json={
            "kind": "iphone_app",
            "display_name": display_name,
            "installation_id": installation,
            "aliases": [],
            "app_version": "1.0.0",
            "system_version": "iOS 26.1",
        },
    )
    assert describe.status_code == 200, describe.text
    sid = remote_access.parse_session_identity(config, cookie)["browser_session_id"]
    with get_cached_sqlite_engine().connect() as db:
        row = db.execute(
            select(remote_device_sessions).where(remote_device_sessions.c.session_id == sid)
        ).mappings().one()
    ctx = AuthorizationContext(
        is_remote=True,
        subject=subject,
        instance_id=INSTANCE_ID,
        instance_role=role,
        instance_access_source="owner" if role == "owner" else "email",
        instance_kind="personal",
    )
    return SimpleNamespace(
        signed=signed,
        sid=sid,
        subject=subject,
        device_id=row["device_id"],
        binding=row["binding"],
        ctx=ctx,
    )


def _health_upload_body(*, stream: str, seq: int, day: str, metrics: list[str], grant_id: str, complete: bool | None = None) -> dict:
    body: dict = {
        "grant_id": grant_id,
        "stream": stream,
        "device_seq": seq,
        "computed_at": FIXED_ISO,
        "window": {"metrics": metrics, "from": day, "to": day},
        "items": [
            {
                "metric": name,
                "day": day,
                "timezone": "UTC",
                "availability": "ok",
                "value": {"count": 4200},
                "latest_sample_end_at": f"{day}T11:30:00+00:00",
                "queried_at": FIXED_ISO,
                "closed": day != FIXED_DAY,
            }
            for name in metrics
        ],
        "failures": [],
    }
    if complete is not None:
        body["complete"] = complete
    return body


def generate_wire_fixtures(monkeypatch, tmp_path: Path, origin: str) -> dict[str, dict]:
    """Drive the real handlers and native routes, returning filename -> JSON object."""
    assert device_channel_release.SHIPS_V1
    fixtures: dict[str, dict] = {}

    with monkeypatch.context() as patch:
        enable_channel(patch)
        _deterministic_secrets(patch)
        # What a remembered device draws is on no wire: its own source, so that it moves none of the values below.
        patch.setattr(known_devices, "secrets", SimpleNamespace(token_hex=lambda n: os.urandom(n).hex(),
                                                                token_urlsafe=lambda n: os.urandom(n).hex()))
        patch.setattr(inbox_events, "is_controller_process", lambda: True)

        # Pin wall clock and monotonic elapsed checks so every timestamp and lease is deterministic.
        clock = [FIXED_NOW]
        patch.setattr(time, "time", lambda: float(clock[0]))
        patch.setattr(mobile_store, "_now", lambda: FIXED_ISO)
        for mod in (devices, device_schedule, device_health_service, device_health_transaction, mobile_read_proof):
            if hasattr(mod, "suspend_elapsed"):
                patch.setattr(mod, "suspend_elapsed", lambda: 1000.0)

        config = _fixture_config()
        config.save()

        grants = {"owner": ("owner", "owner"), "member": ("viewer", "email"), "relative": ("member", "email")}

        def mock_device_json(cfg, method, suffix, payload=None, **kwargs):
            assert suffix == "authorization-context" and method == "POST"
            role, source = grants[payload["sub"]]
            return {
                **_session_claims(cfg, role=role),
                **payload,
                "instance_kind": "personal",
                "vibe_instance_access_source": source,
            }

        patch.setattr(remote_access, "_device_json_request", mock_device_json)

        permissions_state = {"available": True}

        def live_permissions(cfg):
            if not permissions_state["available"]:
                raise permissions.PermissionsUnavailableError("fixture outage")
            return SimpleNamespace(
                source="live",
                projection={
                    "instance": {"id": cfg.remote_access.vibe_cloud.instance_id},
                    "access": {"owner": {"user_id": "owner", "email": "owner@example.invalid"}},
                },
            )

        patch.setattr(permissions, "_get_current_permissions", live_permissions)

        import httpx
        with httpx.Client(base_url=origin, trust_env=False) as native:
            ensure_sqlite_state()
            assert reconcile_instance_binding(instance_id=INSTANCE_ID, instance_kind="personal")["ready"]
            accept_instance_account(INSTANCE_ID, "owner", "owner")
            accept_instance_account(INSTANCE_ID, "member", "viewer")

            with get_cached_sqlite_engine().begin() as db:
                project_dir = tmp_path / "project"
                project_dir.mkdir()
                project = projects_service.create_project(db, str(project_dir))["id"]
                db.execute(
                    agent_sessions.insert().values(
                        id=SESSION_ID,
                        agent_backend="fixture",
                        agent_variant="default",
                        scope_id=project_access_service.project_scope_id(project),
                        session_anchor=SESSION_ID,
                        native_session_id=SESSION_ID,
                        status="active",
                        metadata_json="{}",
                        created_at=FIXED_ISO,
                        updated_at=FIXED_ISO,
                    )
                )

            def issue_link_code(phone, bearer: str, *, rotate: bool = False) -> str:
                body: dict = {"challenge": _challenge(bearer)}
                if rotate:
                    body["mode"] = "rotate"
                resp = phone.signed.post(
                    routes.SIGNED_LINK_PATH,
                    base_url=ORIGIN,
                    headers=csrf_headers(phone.signed, ORIGIN),
                    json=body,
                )
                assert resp.status_code == 200, resp.text
                return resp.json()["code"]

            def issue_health_approval(phone, claim: dict, metric_names: list[str]) -> str:
                resp = phone.signed.post(
                    routes.SIGNED_APPROVAL_PATH,
                    base_url=ORIGIN,
                    headers=csrf_headers(phone.signed, ORIGIN),
                    json={"id": claim["id"], "display_id": claim["display_id"], "metrics": metric_names},
                )
                assert resp.status_code == 200, resp.text
                return resp.json()["approval"]

            # ------------------------------------------------------------------
            # 1. Enrollment: redeem, 409 link_exists, 409 link_changed, 401/403
            # ------------------------------------------------------------------
            phone_a = _login_phone(
                config, "owner", "owner", installation="iphone-primary", display_name="Fixture iPhone"
            )
            bearer_a = secrets.token_urlsafe(32)
            code_a = issue_link_code(phone_a, bearer_a)

            redeem_body = {"code": code_a, "credential": bearer_a}
            redeem_resp = native.post(routes.REDEEM_PATH, json=redeem_body)
            assert redeem_resp.status_code == 200, redeem_resp.text
            fixtures["redeem.json"] = _http_fixture("POST", routes.REDEEM_PATH, redeem_body, redeem_resp)
            auth_a = {"Authorization": "Bearer " + bearer_a}

            # 409 link_exists: rotation admission redeemed without the matching prior bearer.
            bearer_a_rot = secrets.token_urlsafe(32)
            rot_code = issue_link_code(phone_a, bearer_a_rot, rotate=True)
            link_exists_body = {"code": rot_code, "credential": bearer_a_rot}
            link_exists_resp = native.post(routes.REDEEM_PATH, json=link_exists_body)
            assert (link_exists_resp.status_code, link_exists_resp.json()) == (
                409,
                {"device_channel": 1, "ok": False, "code": "link_exists"},
            )
            fixtures["error_409_link_exists.json"] = _http_fixture(
                "POST", routes.REDEEM_PATH, link_exists_body, link_exists_resp
            )

            # 409 link_changed: two signed sessions on the same installation issue initial codes;
            # the second redeems first, so the first sees the link changed under its admission.
            race_sid1 = _login_phone(config, "owner", "owner", installation="iphone-race", display_name="Race iPhone")
            race_sid2 = _login_phone(config, "owner", "owner", installation="iphone-race", display_name="Race iPhone")
            bearer_race1 = secrets.token_urlsafe(32)
            bearer_race2 = secrets.token_urlsafe(32)
            code_race1 = issue_link_code(race_sid1, bearer_race1)
            code_race2 = issue_link_code(race_sid2, bearer_race2)
            race_win = native.post(routes.REDEEM_PATH, json={"code": code_race2, "credential": bearer_race2})
            assert race_win.status_code == 200, race_win.text
            link_changed_body = {"code": code_race1, "credential": bearer_race1}
            link_changed_resp = native.post(routes.REDEEM_PATH, json=link_changed_body)
            assert (link_changed_resp.status_code, link_changed_resp.json()) == (
                409,
                {"device_channel": 1, "ok": False, "code": "link_changed"},
            )
            fixtures["error_409_link_changed.json"] = _http_fixture(
                "POST", routes.REDEEM_PATH, link_changed_body, link_changed_resp
            )

            # Revoke the racing phone so only Phone A stays active for single-phone selection,
            # and reuse its retired credential to capture 403 link_revoked.
            revoke_race = native.delete(routes.LINK_PATH, headers={"Authorization": "Bearer " + bearer_race2})
            assert revoke_race.status_code == 204

            manifest_body = {
                "contract": 1,
                "app_version": "1.0.0",
                "os_version": "26.1",
                "timezone": "UTC",
                "capabilities": {
                    "alarm": "authorized",
                    "reminder": "authorized",
                    "health": "available",
                },
            }

            # 401 unknown_credential: well-formed bearer never issued by this instance.
            unknown_bearer = secrets.token_urlsafe(32)
            unknown_resp = native.put(
                routes.MANIFEST_PATH,
                headers={"Authorization": "Bearer " + unknown_bearer},
                json=manifest_body,
            )
            assert (unknown_resp.status_code, unknown_resp.json()) == (401, {"device_channel": 1, "ok": False, "code": "unknown_credential"})
            fixtures["error_401_unknown_credential.json"] = _http_fixture(
                "PUT", routes.MANIFEST_PATH, manifest_body, unknown_resp
            )

            # 403 link_revoked: previously issued and retired credential.
            revoked_resp = native.put(
                routes.MANIFEST_PATH,
                headers={"Authorization": "Bearer " + bearer_race2},
                json=manifest_body,
            )
            assert (revoked_resp.status_code, revoked_resp.json()) == (403, {"device_channel": 1, "ok": False, "code": "link_revoked"})
            fixtures["error_403_link_revoked.json"] = _http_fixture(
                "PUT", routes.MANIFEST_PATH, manifest_body, revoked_resp
            )

            # ------------------------------------------------------------------
            # 2. Manifest (ungranted) and empty claim
            # ------------------------------------------------------------------
            manifest_ungranted_resp = native.put(routes.MANIFEST_PATH, headers=auth_a, json=manifest_body)
            assert manifest_ungranted_resp.status_code == 200, manifest_ungranted_resp.text
            assert "grant_id" not in manifest_ungranted_resp.json()
            fixtures["manifest_ungranted.json"] = _http_fixture(
                "PUT", routes.MANIFEST_PATH, manifest_body, manifest_ungranted_resp
            )

            poll_body = {"wait_seconds": 0, "allow_create": True, "exclude": []}
            empty_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert (empty_resp.status_code, empty_resp.json()) == (200, {"device_channel": 1, "requests": []})
            fixtures["claim_empty.json"] = _http_fixture("POST", routes.CLAIM_PATH, poll_body, empty_resp)

            # ------------------------------------------------------------------
            # 3. Schedule: push payloads, claims, progress, results, typed errors
            # ------------------------------------------------------------------
            # Attest a native push subscription for Phone A and intercept send_web_push
            # at its admit_payload() handoff to capture the real decrypted JSON payload.
            with get_cached_sqlite_engine().begin() as db:
                endpoint = "https://avibe.bot/api/push/apns/" + "a" * 43
                sub = web_push_service.upsert_subscription(
                    db,
                    user_key="remote:owner",
                    device_id="fixture-push-a",
                    payload={"endpoint": endpoint, "keys": {"p256dh": "fixture-p256dh", "auth": "fixture-auth"}},
                )
                pushes.attest(
                    db,
                    sub,
                    phone_a.sid,
                    phone_a.binding,
                    "owner",
                    phone_a.device_id,
                    "owner@example.invalid",
                    "owner",
                )

            pushed_payloads: list[dict] = []

            def capture_push(*, subscription, payload, admit_payload):
                assert payload is None
                raw_json, _ttl = admit_payload()
                pushed_payloads.append(json.loads(raw_json))

            patch.setattr(web_push, "send_web_push", capture_push)

            patch.setenv("AVIBE_SESSION_ID", SESSION_ID)
            ctx = devices.invocation()
            assert ctx.session_id == SESSION_ID

            alarm_req = devices.create_request(
                ctx,
                "alarm.create",
                {"title": "Take medicine", "at": "2026-11-30T05:00:00-08:00", "time_zone": "America/Los_Angeles"},
                device=phone_a.device_id,
            )["request"]
            assert alarm_req["notified"] is True and len(pushed_payloads) == 1
            fixtures["push_alarm_create.json"] = {"payload": pushed_payloads.pop()}

            claim_alarm_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert claim_alarm_resp.status_code == 200, claim_alarm_resp.text
            fixtures["claim_alarm_create.json"] = _http_fixture("POST", routes.CLAIM_PATH, poll_body, claim_alarm_resp)
            alarm_claim = claim_alarm_resp.json()["requests"][0]

            progress_body = {
                "id": alarm_claim["id"],
                "lease_token": alarm_claim["lease_token"],
                "phase": "waiting_for_user",
            }
            progress_resp = native.post(routes.PROGRESS_PATH, headers=auth_a, json=progress_body)
            assert (progress_resp.status_code, progress_resp.json()) == (200, {"device_channel": 1, "state": "waiting_for_user"})
            fixtures["progress.json"] = _http_fixture("POST", routes.PROGRESS_PATH, progress_body, progress_resp)

            alarm_receipt = {
                "contract": 1,
                "requestId": alarm_claim["id"],
                "operationId": alarm_claim["item_id"],
                "kind": "alarm",
                "state": "scheduled",
                "systemIdentifier": "fixture-os-alarm-001",
                "fireAt": alarm_claim["args"]["fire_at"],
                "timeZone": alarm_claim["args"]["time_zone"],
                "authorization": "authorized",
                "error": None,
            }
            result_schedule_body = {
                "id": alarm_claim["id"],
                "operation": alarm_claim["operation"],
                "item_id": alarm_claim["item_id"],
                "generation": alarm_claim["generation"],
                "lease_token": alarm_claim["lease_token"],
                "receipt": alarm_receipt,
            }

            # 409 claim_mismatch: wrong lease_token on result.
            wrong_lease_body = {**result_schedule_body, "lease_token": secrets.token_urlsafe(32)}
            claim_mismatch_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=wrong_lease_body)
            assert (claim_mismatch_resp.status_code, claim_mismatch_resp.json()) == (
                409,
                {"device_channel": 1, "ok": False, "code": "claim_mismatch"},
            )
            fixtures["error_409_claim_mismatch.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, wrong_lease_body, claim_mismatch_resp
            )

            # 404 request_not_found: absent request ID on result (for a dreq_ alarm.create,
            # request ID and item ID match across all four fields).
            absent_id = "dreq_" + "0" * 32
            not_found_body = {
                **result_schedule_body,
                "id": absent_id,
                "item_id": absent_id,
                "receipt": {**alarm_receipt, "requestId": absent_id, "operationId": absent_id},
            }
            not_found_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=not_found_body)
            assert (not_found_resp.status_code, not_found_resp.json()) == (
                404,
                {"device_channel": 1, "ok": False, "code": "request_not_found"},
            )
            fixtures["error_404_request_not_found.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, not_found_body, not_found_resp
            )

            # 200 schedule result.
            result_schedule_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=result_schedule_body)
            assert (result_schedule_resp.status_code, result_schedule_resp.json()) == (200, {"device_channel": 1, "state": "done"})
            fixtures["result_schedule.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, result_schedule_body, result_schedule_resp
            )

            # 409 receipt_conflict: differing receipt for the already-settled attempt.
            conflict_body = {
                **result_schedule_body,
                "receipt": {**alarm_receipt, "systemIdentifier": "fixture-os-alarm-002"},
            }
            conflict_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=conflict_body)
            assert (conflict_resp.status_code, conflict_resp.json()) == (
                409,
                {"device_channel": 1, "ok": False, "code": "receipt_conflict"},
            )
            fixtures["error_409_receipt_conflict.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, conflict_body, conflict_resp
            )

            # alarm.cancel push + claim + settle.
            alarm_cancel_req = devices.cancel_item(ctx, "alarm", alarm_claim["item_id"], device=phone_a.device_id)[
                "request"
            ]
            assert alarm_cancel_req["notified"] is True and len(pushed_payloads) == 1
            fixtures["push_alarm_cancel.json"] = {"payload": pushed_payloads.pop()}

            claim_alarm_cancel_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert claim_alarm_cancel_resp.status_code == 200, claim_alarm_cancel_resp.text
            fixtures["claim_alarm_cancel.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, claim_alarm_cancel_resp
            )
            alarm_cancel_claim = claim_alarm_cancel_resp.json()["requests"][0]
            settle_alarm_cancel = native.post(
                routes.RESULT_PATH,
                headers=auth_a,
                json={
                    "id": alarm_cancel_claim["id"],
                    "operation": alarm_cancel_claim["operation"],
                    "item_id": alarm_cancel_claim["item_id"],
                    "generation": alarm_cancel_claim["generation"],
                    "lease_token": alarm_cancel_claim["lease_token"],
                    "receipt": {
                        "contract": 1,
                        "requestId": alarm_cancel_claim["id"],
                        "operationId": alarm_cancel_claim["item_id"],
                        "kind": "alarm",
                        "state": "cancelled",
                        "systemIdentifier": None,
                        "fireAt": None,
                        "timeZone": None,
                        "authorization": "authorized",
                        "error": None,
                    },
                },
            )
            assert settle_alarm_cancel.status_code == 200 and settle_alarm_cancel.json() == {"device_channel": 1, "state": "done"}

            # reminder.create claim + settle, then reminder.cancel claim + settle.
            devices.create_request(
                ctx,
                "reminder.create",
                {"title": "Call doctor", "at": "2026-11-30T06:00:00-08:00", "time_zone": "America/Los_Angeles"},
                device=phone_a.device_id,
            )
            pushed_payloads.clear()
            claim_reminder_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert claim_reminder_resp.status_code == 200, claim_reminder_resp.text
            fixtures["claim_reminder_create.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, claim_reminder_resp
            )
            reminder_claim = claim_reminder_resp.json()["requests"][0]
            settle_reminder = native.post(
                routes.RESULT_PATH,
                headers=auth_a,
                json={
                    "id": reminder_claim["id"],
                    "operation": reminder_claim["operation"],
                    "item_id": reminder_claim["item_id"],
                    "generation": reminder_claim["generation"],
                    "lease_token": reminder_claim["lease_token"],
                    "receipt": {
                        "contract": 1,
                        "requestId": reminder_claim["id"],
                        "operationId": reminder_claim["item_id"],
                        "kind": "reminder",
                        "state": "scheduled",
                        "systemIdentifier": "fixture-os-reminder-001",
                        "fireAt": reminder_claim["args"]["fire_at"],
                        "timeZone": reminder_claim["args"]["time_zone"],
                        "authorization": "authorized",
                        "error": None,
                    },
                },
            )
            assert settle_reminder.status_code == 200 and settle_reminder.json() == {"device_channel": 1, "state": "done"}

            devices.cancel_item(ctx, "reminder", reminder_claim["item_id"], device=phone_a.device_id)
            pushed_payloads.clear()
            claim_reminder_cancel_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert claim_reminder_cancel_resp.status_code == 200, claim_reminder_cancel_resp.text
            fixtures["claim_reminder_cancel.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, claim_reminder_cancel_resp
            )
            reminder_cancel_claim = claim_reminder_cancel_resp.json()["requests"][0]
            settle_reminder_cancel = native.post(
                routes.RESULT_PATH,
                headers=auth_a,
                json={
                    "id": reminder_cancel_claim["id"],
                    "operation": reminder_cancel_claim["operation"],
                    "item_id": reminder_cancel_claim["item_id"],
                    "generation": reminder_cancel_claim["generation"],
                    "lease_token": reminder_cancel_claim["lease_token"],
                    "receipt": {
                        "contract": 1,
                        "requestId": reminder_cancel_claim["id"],
                        "operationId": reminder_cancel_claim["item_id"],
                        "kind": "reminder",
                        "state": "cancelled",
                        "systemIdentifier": None,
                        "fireAt": None,
                        "timeZone": None,
                        "authorization": "authorized",
                        "error": None,
                    },
                },
            )
            assert settle_reminder_cancel.status_code == 200 and settle_reminder_cancel.json() == {"device_channel": 1, "state": "done"}

            # ------------------------------------------------------------------
            # 4. Health: push, consent, days ACKs, result, granted manifest, connect/refresh
            # ------------------------------------------------------------------
            pushed_payloads.clear()
            initial_connect = devices.create_request(ctx, "health.connect", {}, device=phone_a.device_id)["request"]
            assert initial_connect["notified"] is True and len(pushed_payloads) == 1
            fixtures["push_health_connect.json"] = {"payload": pushed_payloads.pop()}

            initial_claim_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert initial_claim_resp.status_code == 200, initial_claim_resp.text
            initial_claim = initial_claim_resp.json()["requests"][0]

            approval_a1 = issue_health_approval(phone_a, initial_claim, ["steps"])
            consent_body = {
                "id": initial_claim["id"],
                "lease_token": initial_claim["lease_token"],
                "metrics": ["steps"],
                "approval": approval_a1,
            }
            consent_resp = native.post(routes.CONSENT_PATH, headers=auth_a, json=consent_body)
            assert consent_resp.status_code == 200, consent_resp.text
            fixtures["consent.json"] = _http_fixture("POST", routes.CONSENT_PATH, consent_body, consent_resp)
            grant_a1 = consent_resp.json()["grant_id"]
            pending_status = devices.health_status(ctx)
            assert pending_status == {"read_allowed": False, "sync_state": "unknown",
                                      "person": {"id": "hp_1538882d512e8a4f91687ffa", "name": "owner", "self": True},
                                      "diagnostic": {"code": "health_approved_waiting_for_phone"}}
            command_fixture = FIXTURES_DIR.parent / 'device_command' / 'health_status_approved_waiting.json'
            assert command_fixture.read_bytes() == _canonical_json(pending_status).encode('utf-8')

            recent_upload_body = _health_upload_body(
                stream="recent", seq=1, day=FIXED_DAY, metrics=["steps"], grant_id=grant_a1
            )
            recent_ack_resp = native.put(routes.DAYS_PATH, headers=auth_a, json=recent_upload_body)
            assert recent_ack_resp.status_code == 200, recent_ack_resp.text
            fixtures["health_days_ack.json"] = _http_fixture(
                "PUT", routes.DAYS_PATH, recent_upload_body, recent_ack_resp
            )

            history_upload_body = _health_upload_body(
                stream="history", seq=1, day=FIXED_PREVIOUS_DAY, metrics=["steps"], grant_id=grant_a1, complete=True
            )
            history_ack_resp = native.put(routes.DAYS_PATH, headers=auth_a, json=history_upload_body)
            assert history_ack_resp.status_code == 200, history_ack_resp.text
            fixtures["health_days_history_ack.json"] = _http_fixture(
                "PUT", routes.DAYS_PATH, history_upload_body, history_ack_resp
            )

            result_health_body = {
                "id": initial_claim["id"],
                "operation": initial_claim["operation"],
                "item_id": initial_claim["item_id"],
                "generation": initial_claim["generation"],
                "lease_token": initial_claim["lease_token"],
                "receipt": {"outcome": "succeeded", "result": {"metrics": {"steps": "ok"}}},
            }
            result_health_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=result_health_body)
            assert (result_health_resp.status_code, result_health_resp.json()) == (200, {"device_channel": 1, "state": "done"})
            fixtures["result_health.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, result_health_body, result_health_resp
            )

            manifest_granted_resp = native.put(routes.MANIFEST_PATH, headers=auth_a, json=manifest_body)
            assert manifest_granted_resp.status_code == 200, manifest_granted_resp.text
            assert manifest_granted_resp.json()["grant_id"] == grant_a1
            fixtures["manifest_granted.json"] = _http_fixture(
                "PUT", routes.MANIFEST_PATH, manifest_body, manifest_granted_resp
            )

            # Expansion connect on Phone A: covers non-empty confirmed_metrics alongside metrics and display_id.
            devices.create_request(ctx, "health.connect", {}, device=phone_a.device_id)
            pushed_payloads.clear()
            claim_connect_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert claim_connect_resp.status_code == 200, claim_connect_resp.text
            fixtures["claim_health_connect.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, claim_connect_resp
            )
            expand_claim = claim_connect_resp.json()["requests"][0]
            assert expand_claim["args"]["confirmed_metrics"] == ["steps"]
            assert "replaces_device_name" not in expand_claim["args"]
            stale_approval_a = issue_health_approval(phone_a, expand_claim, ["sleep"])

            # health.refresh claim on Phone A (excluding the in-flight connect lease).
            devices.create_request(ctx, "health.refresh", {"metrics": ["steps"]})
            refresh_poll_body = {**poll_body, "exclude": [expand_claim["lease_token"]]}
            claim_refresh_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=refresh_poll_body)
            assert claim_refresh_resp.status_code == 200, claim_refresh_resp.text
            fixtures["claim_health_refresh.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, refresh_poll_body, claim_refresh_resp
            )
            refresh_claim = claim_refresh_resp.json()["requests"][0]

            # Second phone (Phone B): connect claim includes replaces_device_name.
            phone_b = _login_phone(
                # Replacement is between two phones belonging to the same person.
                config, "owner", "owner", installation="iphone-secondary", display_name="Backup iPhone"
            )
            bearer_b = secrets.token_urlsafe(32)
            code_b = issue_link_code(phone_b, bearer_b)
            redeem_b = native.post(routes.REDEEM_PATH, json={"code": code_b, "credential": bearer_b})
            assert redeem_b.status_code == 200, redeem_b.text
            auth_b = {"Authorization": "Bearer " + bearer_b}
            manifest_b = native.put(
                routes.MANIFEST_PATH,
                headers=auth_b,
                json={**manifest_body, "capabilities": {"health": "available"}},
            )
            assert manifest_b.status_code == 200, manifest_b.text

            from core.handlers.device_schedule import Invocation

            devices.create_request(Invocation(ctx.session_id, phone_b.ctx, ctx.open_source), "health.connect", {},
                                   device=phone_b.device_id)
            claim_replaces_resp = native.post(routes.CLAIM_PATH, headers=auth_b, json=poll_body)
            assert claim_replaces_resp.status_code == 200, claim_replaces_resp.text
            fixtures["claim_health_connect_replaces.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, claim_replaces_resp
            )
            replace_claim = claim_replaces_resp.json()["requests"][0]
            assert replace_claim["args"]["replaces_device_name"] == "Fixture iPhone"

            # Phone B consumes consent, displacing Phone A's Health source.
            approval_b = issue_health_approval(phone_b, replace_claim, ["steps"])
            consent_b = native.post(
                routes.CONSENT_PATH,
                headers=auth_b,
                json={
                    "id": replace_claim["id"],
                    "lease_token": replace_claim["lease_token"],
                    "metrics": ["steps"],
                    "approval": approval_b,
                },
            )
            assert consent_b.status_code == 200, consent_b.text

            # 409 source_changed: Phone A tries to consume its pre-displacement approval.
            stale_consent_body = {
                "id": expand_claim["id"],
                "lease_token": expand_claim["lease_token"],
                "metrics": ["sleep"],
                "approval": stale_approval_a,
            }
            source_changed_resp = native.post(routes.CONSENT_PATH, headers=auth_a, json=stale_consent_body)
            assert (source_changed_resp.status_code, source_changed_resp.json()) == (
                409,
                {"device_channel": 1, "ok": False, "code": "source_changed"},
            )
            fixtures["error_409_source_changed.json"] = _http_fixture(
                "POST", routes.CONSENT_PATH, stale_consent_body, source_changed_resp
            )

            # 409 grant_retired: Phone A uploads days stamped with its displaced grant_id.
            retired_upload_body = _health_upload_body(
                stream="recent", seq=2, day=FIXED_DAY, metrics=["steps"], grant_id=grant_a1
            )
            grant_retired_resp = native.put(routes.DAYS_PATH, headers=auth_a, json=retired_upload_body)
            assert (grant_retired_resp.status_code, grant_retired_resp.json()) == (
                409,
                {"device_channel": 1, "ok": False, "code": "grant_retired"},
            )
            fixtures["error_409_grant_retired.json"] = _http_fixture(
                "PUT", routes.DAYS_PATH, retired_upload_body, grant_retired_resp
            )

            # 410 request_terminal: advance past health.refresh's 15-minute deadline so
            # claim expires it without a receipt, then post a result for that attempt.
            clock[0] = FIXED_NOW + 901
            expire_poll = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert expire_poll.status_code == 200, expire_poll.text
            terminal_result_body = {
                "id": refresh_claim["id"],
                "operation": refresh_claim["operation"],
                "item_id": refresh_claim["item_id"],
                "generation": refresh_claim["generation"],
                "lease_token": refresh_claim["lease_token"],
                "receipt": {"outcome": "succeeded", "result": {"metrics": {"steps": "ok"}}},
            }
            terminal_result_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=terminal_result_body)
            assert (terminal_result_resp.status_code, terminal_result_resp.json()) == (
                410,
                {"device_channel": 1, "ok": False, "code": "request_terminal"},
            )
            fixtures["error_410_request_terminal_result.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, terminal_result_body, terminal_result_resp
            )

            # 200 {"state": "canceled"}: late receipt on a previously claimed alarm.create
            # that was canceled before the receipt arrived (accepted as evidence, not 410).
            late_req = devices.create_request(
                ctx,
                "alarm.create",
                {"title": "Take evening walk", "at": "2026-11-30T07:00:00-08:00", "time_zone": "America/Los_Angeles"},
                device=phone_a.device_id,
            )["request"]
            pushed_payloads.clear()
            late_claim_resp = native.post(
                routes.CLAIM_PATH,
                headers=auth_a,
                json={**poll_body, "request_id": late_req["id"]},
            )
            assert late_claim_resp.status_code == 200, late_claim_resp.text
            late_claim = late_claim_resp.json()["requests"][0]
            canceled_req = devices.cancel_request(ctx, late_claim["id"])
            assert canceled_req["request"]["state"] == "canceled"
            pushed_payloads.clear()
            late_result_body = {
                "id": late_claim["id"],
                "operation": late_claim["operation"],
                "item_id": late_claim["item_id"],
                "generation": late_claim["generation"],
                "lease_token": late_claim["lease_token"],
                "receipt": {
                    "contract": 1,
                    "requestId": late_claim["id"],
                    "operationId": late_claim["item_id"],
                    "kind": "alarm",
                    "state": "scheduled",
                    "systemIdentifier": "fixture-os-alarm-003",
                    "fireAt": late_claim["args"]["fire_at"],
                    "timeZone": late_claim["args"]["time_zone"],
                    "authorization": "authorized",
                    "error": None,
                },
            }
            stale_body = {**late_result_body, "lease_token": wrong_lease_body["lease_token"],
                          "receipt": {**late_result_body["receipt"], "systemIdentifier": "stale-os-id"}}
            foreign_resp = native.post(routes.RESULT_PATH, headers=auth_b, json=stale_body)
            assert (foreign_resp.status_code, foreign_resp.json()) == (404, {"device_channel": 1, "ok": False, "code": "request_not_found"})
            stale_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=stale_body)
            assert (stale_resp.status_code, stale_resp.json()) == (410, {"device_channel": 1, "ok": False, "code": "request_terminal"})
            fixtures["error_410_request_terminal_stale_lease.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, stale_body, stale_resp
            )
            late_result_resp = native.post(routes.RESULT_PATH, headers=auth_a, json=late_result_body)
            assert (late_result_resp.status_code, late_result_resp.json()) == (200, {"device_channel": 1, "state": "canceled"})
            fixtures["result_schedule_canceled_late.json"] = _http_fixture(
                "POST", routes.RESULT_PATH, late_result_body, late_result_resp
            )

            # A member connects his own, beside the owner: `notice` is the version of the words before the consent
            # that an App has to know; one that does not leaves the claim alone.
            accept_instance_account(INSTANCE_ID, "relative", "member")
            phone_c = _login_phone(
                config, "relative", "member", installation="iphone-relative", display_name="Relative iPhone"
            )
            bearer_c = secrets.token_urlsafe(32)
            code_c = issue_link_code(phone_c, bearer_c)
            redeem_c = native.post(routes.REDEEM_PATH, json={"code": code_c, "credential": bearer_c})
            assert redeem_c.status_code == 200, redeem_c.text
            auth_c = {"Authorization": "Bearer " + bearer_c}
            manifest_c = native.put(
                routes.MANIFEST_PATH, headers=auth_c, json={**manifest_body, "capabilities": {"health": "available"}}
            )
            assert manifest_c.status_code == 200, manifest_c.text
            connect_c = phone_c.signed.post(
                routes.SIGNED_HEALTH_CONNECT_PATH, base_url=ORIGIN, headers=csrf_headers(phone_c.signed, ORIGIN), json={}
            )
            assert connect_c.status_code == 200, connect_c.text
            pushed_payloads.clear()
            claim_member_resp = native.post(routes.CLAIM_PATH, headers=auth_c, json=poll_body)
            assert claim_member_resp.status_code == 200, claim_member_resp.text
            fixtures["claim_health_connect_member.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, claim_member_resp
            )
            member_args = claim_member_resp.json()["requests"][0]["args"]
            assert member_args["notice"] == 2 and "replaces_device_name" not in member_args

            # ------------------------------------------------------------------
            # 5. 503 instance_eligibility_unavailable: proof unavailable on claim
            # ------------------------------------------------------------------
            mobile_read_proof.observe("other-owner")
            permissions_state["available"] = False
            unavailable_resp = native.post(routes.CLAIM_PATH, headers=auth_a, json=poll_body)
            assert (unavailable_resp.status_code, unavailable_resp.json()) == (
                503,
                {"device_channel": 1, "ok": False, "code": "instance_eligibility_unavailable"},
            )
            fixtures["error_503_instance_eligibility_unavailable.json"] = _http_fixture(
                "POST", routes.CLAIM_PATH, poll_body, unavailable_resp
            )

    return fixtures


@pytest.mark.no_sqlite_template
def test_device_channel_wire_fixtures_match_real_handlers(monkeypatch, tmp_path, serving_device_origin):
    """Checked-in wire fixtures must match what the real handlers produce byte-for-byte."""
    generated = generate_wire_fixtures(monkeypatch, tmp_path, serving_device_origin)

    if os.environ.get(UPDATE_ENV) == "1":
        FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
        for existing in FIXTURES_DIR.glob("*.json"):
            if existing.name not in generated:
                existing.unlink()
        for name, payload in sorted(generated.items()):
            (FIXTURES_DIR / name).write_text(_canonical_json(payload), encoding="utf-8")

    actual_files = {path.name for path in FIXTURES_DIR.glob("*.json")} if FIXTURES_DIR.exists() else set()
    expected_files = set(generated)
    if actual_files != expected_files:
        missing = sorted(expected_files - actual_files)
        extra = sorted(actual_files - expected_files)
        pytest.fail(
            f"Wire fixture set drift (missing={missing}, extra={extra}). "
            f"Regenerate with: {REGENERATE_CMD}"
        )

    mismatches: list[str] = []
    for name, payload in sorted(generated.items()):
        path = FIXTURES_DIR / name
        expected_text = _canonical_json(payload)
        actual_text = path.read_text(encoding="utf-8")
        if actual_text != expected_text:
            diff = "".join(
                difflib.unified_diff(
                    actual_text.splitlines(keepends=True),
                    expected_text.splitlines(keepends=True),
                    fromfile=f"checked-in/{name}",
                    tofile=f"generated/{name}",
                )
            )
            mismatches.append(diff)

    if mismatches:
        pytest.fail(
            "Device channel wire fixtures drifted from real handler output.\n"
            + "\n".join(mismatches)
            + f"\nRegenerate with: {REGENERATE_CMD}"
        )
