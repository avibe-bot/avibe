"""Web Push, Dock, and Storage Slimming HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any

from fastapi import Request as FastAPIRequest

from vibe.i18n import t
from vibe.network_position import BindingState
from vibe.ui_compat import g, jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


# --- Dock ---


def _dock_error_response(exc):
    code = getattr(exc, "code", "invalid_dock_request")
    # A missing Show Page (nothing to pin) is a 404; a malformed id or a bad
    # order is a 400. Structured ``error`` so the Web UI's shared handler can
    # localize via ``errors.<code>`` and fall back to the human message.
    if code == "resource_access_forbidden":
        status = 403
    elif code in {"show_page_not_found", "session_not_found"}:
        status = 404
    else:
        status = 400
    return _ui_server()._coded_error_response(code, str(exc), status)


def dock_get():
    from vibe import api

    return jsonify(api.get_dock(user_context=_ui_server()._request_authorization_context()))


def dock_pin_post():
    from core.dock_store import DockError
    from core.show_pages import ShowPageError
    from vibe import api

    ui_server = _ui_server()
    payload = request.json or {}
    try:
        return jsonify(
            api.pin_dock_show_page(
                str(payload.get("session_id") or ""),
                user_context=ui_server._request_authorization_context(),
            )
        )
    except (DockError, ShowPageError) as exc:
        return ui_server._dock_error_response(exc)


def dock_unpin_delete(session_id):
    from core.dock_store import DockError
    from core.show_pages import ShowPageError
    from vibe import api

    ui_server = _ui_server()
    try:
        return jsonify(
            api.unpin_dock_show_page(
                session_id,
                user_context=ui_server._request_authorization_context(),
            )
        )
    except (DockError, ShowPageError) as exc:
        return ui_server._dock_error_response(exc)


def dock_order_put():
    from core.dock_store import DockError
    from core.show_pages import ShowPageError
    from vibe import api

    ui_server = _ui_server()
    payload = request.json or {}
    try:
        # ``known`` (optional) is the client's baseline id set for optimistic
        # concurrency — set_dock_order rejects the write as stale when it no
        # longer matches the server's, so a stale tab can't silently undock a pin
        # another tab installed.
        return jsonify(
            api.set_dock_order(
                payload.get("order"),
                known=payload.get("known"),
                user_context=ui_server._request_authorization_context(),
            )
        )
    except (DockError, ShowPageError) as exc:
        return ui_server._dock_error_response(exc)


# --- Web Push & Live Activities ---


def _web_push_normal_delivery_diagnostics() -> dict:
    """Explain the normal-path authorization gates for the calling owner.

    The Web Push test send skips the authorization gates that normal inbox
    delivery applies. Reporting the same evaluation here lets a user see why a
    test notification arrives while a normal one does not, without exposing
    protected content or credentials.
    """

    from core import web_push_notifications

    ui_server = _ui_server()
    user_key = ui_server._web_push_user_key()
    try:
        evaluation = web_push_notifications.evaluate_delivery_authorization_for_context(
            user_key,
            getattr(g, "authorization_context", None),
        )
    except Exception:
        ui_server.logger.debug("web push: normal delivery evaluation failed", exc_info=True)
        evaluation = {
            "user_key": user_key,
            "policy": "unknown",
            "authorized": None,
            "disposition": None,
            "reason": "evaluation_unavailable",
        }
    try:
        evaluation["recent_deliveries"] = web_push_notifications.recent_delivery_dispositions(
            user_key=user_key,
        )
    except Exception:
        ui_server.logger.debug("web push: recent delivery lookup failed", exc_info=True)
        evaluation["recent_deliveries"] = []
    return evaluation


def _local_push_registration_state(conn) -> BindingState | None:
    """Serialize a late anonymous registration against publication/upgrade.

    No config lock under SQLite's writer: the publisher holds the locks in the
    opposite order. A fresh atomic config read under the DB reservation suffices.
    """
    from storage.web_push_cutover import attestation_pending, receipt_current

    if attestation_pending():
        return None
    ui_server = _ui_server()
    conn.exec_driver_sql("BEGIN IMMEDIATE")
    config, state = ui_server.position_snapshot()
    if state is BindingState.UNBOUND or (
        state is BindingState.BOUND
        and receipt_current(conn, config)
        and (
            ui_server._is_direct_loopback_connection()
            or ui_server._is_trusted_docker_loopback_request()
            or ui_server._trusted_public_origin_local_request(config)
        )
    ):
        return state
    return None


def web_push_status():
    from core.web_push import load_or_create_vapid_keys
    from storage import device_registry, web_push_service

    ui_server = _ui_server()
    keys = load_or_create_vapid_keys()
    body = request.json if request.method == "POST" else {}
    endpoint = body.get("endpoint") if isinstance(body, dict) else None
    subscription = body.get("subscription") if isinstance(body, dict) and isinstance(body.get("subscription"), dict) else None
    device_id = body.get("device_id") if isinstance(body, dict) and isinstance(body.get("device_id"), str) else None
    device_label = body.get("device_label") if isinstance(body, dict) and isinstance(body.get("device_label"), str) else None
    previous_endpoints = (
        body.get("previous_endpoints") if isinstance(body, dict) and isinstance(body.get("previous_endpoints"), list) else None
    )
    user_key = ui_server._web_push_user_key()
    engine = ui_server._projects_engine()
    with engine.begin() as conn:
        if subscription is not None:
            if user_key == "local" and ui_server._local_push_registration_state(conn) is None:
                return jsonify({"error": "remote_access_host_mismatch"}), 503
            identity = getattr(g, "remote_session_identity", None)
            if not device_registry.begin_push_change(conn, identity, now=int(ui_server.time.time())):
                return jsonify({"error": "session_revoked"}), 401
            try:
                synced = web_push_service.attach_device_to_enabled_subscription(
                    conn,
                    user_key=user_key,
                    payload=subscription,
                    user_agent=request.headers.get("User-Agent"),
                    device_label=device_label,
                    device_id=device_id,
                    previous_endpoints=previous_endpoints,
                )
                if synced is not None:
                    endpoint = synced["endpoint"]
                    device_registry.attach_push(conn, identity, synced)
            except ValueError:
                ui_server.logger.debug("web push: ignoring invalid status subscription payload", exc_info=True)
        subscription_count = web_push_service.count_enabled(conn, user_key=user_key)
        current_subscription = (
            web_push_service.get_by_endpoint(
                conn,
                endpoint=endpoint,
                user_key=user_key,
            )
            if isinstance(endpoint, str) and endpoint.strip()
            else None
        )
        current_subscription_enabled = bool(current_subscription and current_subscription["enabled"])
        paused = bool(
            current_subscription_enabled
            and not web_push_service.get_deliverable_by_endpoint(conn, endpoint=endpoint, user_key=user_key)
        )
        current_subscription_repairable = bool(
            current_subscription
            and not current_subscription_enabled
            and current_subscription.get("provider_invalidated_at")
        )
        # Status never revives a retired grant. The foreground client proves
        # it still has permission (without a prompt) before requesting repair.
        host_binding_repair = bool(
            user_key == "local"
            and isinstance(endpoint, str)
            and (ui_server._is_direct_loopback_connection() or ui_server._is_trusted_docker_loopback_request())
            and web_push_service.is_binding_retired(conn, endpoint)
            and ui_server.position_snapshot()[1] is BindingState.BOUND
        )
    return jsonify(
        {
            "ok": True,
            "configured": True,
            "public_key": keys.public_key,
            "subscription_count": subscription_count,
            "current_subscription_enabled": current_subscription_enabled,
            "device_delivery_paused": paused,
            "current_subscription_repairable": current_subscription_repairable,
            "current_subscription_binding_retired": host_binding_repair,
            "normal_delivery": _web_push_normal_delivery_diagnostics(),
        }
    )


async def _live_activity_http(operation: str, activity_id: str = ""):
    from core.web_push_notifications import web_push_authorization_context_record
    from storage import live_activity_service, workbench_sessions_service
    from vibe import internal_client

    ui_server = _ui_server()
    if operation == "turn":
        payload = {"session_id": request.args.get("session_id")}
        scope = request.args.get("scope")
        if scope is not None:
            payload["scope"] = scope
    else:
        payload = {} if operation == "get" else request.json
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    if operation in {"turn", "put"} and not (
        isinstance(payload.get("session_id"), str) and 0 < len(payload["session_id"]) <= 200
    ):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    owner = await asyncio.to_thread(ui_server._web_push_user_key)
    context = getattr(g, "authorization_context", None)

    def authorize():
        with ui_server._projects_engine().connect() as conn:
            sid = payload.get("session_id")
            if operation == "get":
                row = live_activity_service.get(conn, activity_id)
                if row is None or row["owner_user_key"] != owner:
                    raise LookupError("not_found")
                sid = row["session_id"]
            if sid:
                live_activity_service.authorize_session(conn, sid, authorization_context=context)

    try:
        await asyncio.to_thread(authorize)
    except LookupError:
        return jsonify({"ok": False, "error": "not_found" if operation == "get" else "session_not_found"}), 404
    try:
        result = await internal_client.live_activity_request(
            operation,
            owner,
            activity_id,
            payload,
            authorization=web_push_authorization_context_record(owner, context),
        )
    except internal_client.InternalServerUnavailable:
        return jsonify({"ok": False, "error": "service_unavailable"}), 503
    return jsonify(result["body"]), result["status_code"]


async def live_activity_turn():
    return await _ui_server()._live_activity_http("turn")


async def live_activity_tracking(activity_id: str):
    return await _ui_server()._live_activity_http(request.method.lower(), activity_id)


def web_push_vapid_public_key():
    from core.web_push import load_or_create_vapid_keys

    keys = load_or_create_vapid_keys()
    return jsonify({"ok": True, "public_key": keys.public_key})


def web_push_subscribe():
    from storage import device_registry, web_push_service

    ui_server = _ui_server()
    payload = request.json or {}
    user_agent = request.headers.get("User-Agent")
    device_label = payload.get("device_label") if isinstance(payload.get("device_label"), str) else None
    device_id = payload.get("device_id") if isinstance(payload.get("device_id"), str) else None
    previous_endpoints = (
        payload.get("previous_endpoints") if isinstance(payload.get("previous_endpoints"), list) else None
    )
    subscription = payload.get("subscription") if isinstance(payload.get("subscription"), dict) else payload
    background_rotation = payload.get("background_rotation") is True
    user_key = ui_server._web_push_user_key()
    engine = ui_server._projects_engine()
    try:
        with engine.begin() as conn:
            local_state = ui_server._local_push_registration_state(conn) if user_key == "local" else None
            if user_key == "local" and local_state is None:
                return jsonify({"error": "remote_access_host_mismatch"}), 503
            identity = getattr(g, "remote_session_identity", None)
            if not device_registry.begin_push_change(conn, identity, now=int(ui_server.time.time())):
                return jsonify({"error": "session_revoked"}), 401
            if payload.get("binding_repair") is True:
                row = None
                if (
                    not background_rotation
                    and payload.get("explicit_enable") is not True
                    and local_state is BindingState.BOUND
                    and (ui_server._is_direct_loopback_connection() or ui_server._is_trusted_docker_loopback_request())
                ):
                    row = web_push_service.resume_retired_host_subscription(
                        conn,
                        payload=subscription,
                        previous_endpoints=previous_endpoints,
                        device_id=device_id,
                        user_agent=user_agent,
                        device_label=device_label,
                    )
            elif background_rotation:
                row = web_push_service.upsert_background_rotated_subscription(
                    conn,
                    user_key=user_key,
                    payload=subscription,
                    user_agent=user_agent,
                    previous_endpoints=previous_endpoints,
                )
            elif local_state is BindingState.BOUND and (
                payload.get("explicit_enable") is not True
                or web_push_service.belongs_to_signed_account(conn, subscription)
            ):
                # An old native client's foreground retry may POST after an opt-out.
                # It may keep an active grant but cannot create or re-enable one.
                endpoint, _, _ = web_push_service.validate_subscription_payload(subscription)
                row = web_push_service.get_enabled_by_endpoint(conn, endpoint=endpoint, user_key=user_key)
            else:
                row = web_push_service.upsert_subscription(
                    conn,
                    user_key=user_key,
                    payload=subscription,
                    user_agent=user_agent,
                    device_label=device_label,
                    device_id=device_id,
                    previous_endpoints=previous_endpoints,
                )
            device_registry.attach_push(conn, identity, row)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "accepted": row is not None, "subscription": row})


def web_push_unsubscribe():
    from storage import web_push_service

    ui_server = _ui_server()
    payload = request.json or {}
    endpoint = payload.get("endpoint")
    device_id = payload.get("device_id") if isinstance(payload.get("device_id"), str) else None
    if not isinstance(endpoint, str) or not endpoint.strip():
        return jsonify({"ok": False, "error": "endpoint_required"}), 400
    user_key = ui_server._web_push_user_key()
    engine = ui_server._projects_engine()
    with engine.begin() as conn:
        # Resolve the endpoint's canonical device ID and disable it under the
        # same reservation as host repair (including rotation to a new URL).
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        disabled = web_push_service.disable_device_subscription(
            conn,
            endpoint=endpoint,
            device_id=device_id,
            user_key=user_key,
        )
    return jsonify({"ok": True, "disabled": disabled})


def web_push_test():
    from core import web_push_notifications
    from core.notification_preferences import get_notification_preferences
    from core.web_push import send_web_push
    from storage import web_push_service

    ui_server = _ui_server()
    payload = request.json or {}
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        return jsonify({"ok": False, "error": "endpoint_required"}), 400
    user_key = ui_server._web_push_user_key()
    engine = ui_server._projects_engine()
    sent = 0
    failed = 0
    context = ui_server._request_authorization_context()
    contexts = {user_key: context} if user_key != "local" and context is not None else {}
    # Like an ordinary notification, serialize the badge snapshot through
    # send completion, but never keep a connection across provider I/O.
    with web_push_notifications._owner_delivery_lock(user_key):
        preferences = get_notification_preferences(user_key)
        with engine.connect() as conn:
            subscription = web_push_service.get_deliverable_by_endpoint(
                conn,
                endpoint=endpoint,
                user_key=user_key,
            )
            if subscription:
                badge_count = web_push_notifications._badge_count_for_user_key(
                    conn,
                    user_key=user_key,
                    contexts=contexts,
                    preferences=preferences,
                )
        from storage.web_push_cutover import may_dispatch

        if not subscription or not may_dispatch(engine, subscription):
            return jsonify({"ok": False, "error": "no_subscription"}), 404
        notification = {
            "title": payload.get("title") if isinstance(payload.get("title"), str) else "avibe",
            "body": payload.get("body") if isinstance(payload.get("body"), str) else "Test notification",
            "url": payload.get("url") if isinstance(payload.get("url"), str) else "/inbox",
            # The iOS App shows a notification while it is in front only for this
            # tag (AvibeAppDelegate.testNotificationThread).
            "tag": "web-push-test",
            "badge_count": badge_count,
        }
        try:
            send_web_push(subscription=subscription, payload=notification)
            with engine.begin() as conn:
                web_push_service.mark_send_success(
                    conn,
                    subscription=subscription,
                    endpoint=subscription["endpoint"],
                    badge_count=badge_count,
                )
            sent += 1
        except Exception as exc:
            ui_server.logger.warning("web push: test send failed", exc_info=True)
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            with engine.begin() as conn:
                web_push_service.mark_send_failure(
                    conn,
                    subscription=subscription,
                    endpoint=subscription["endpoint"],
                    disable=status_code in {404, 410},
                )
            failed += 1
    return jsonify(
        {
            "ok": failed == 0,
            "sent": sent,
            "failed": failed,
            "normal_delivery": _web_push_normal_delivery_diagnostics(),
        }
    )


# --- Storage Slimming ---


def _storage_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _default_storage_online_job() -> dict[str, Any]:
    return {
        "status": "idle",
        "job_id": None,
        "stage": None,
        "batches_done": 0,
        "batches_total": 0,
        "percent": 0,
        "freed_bytes": 0,
        "started_at": None,
        "finished_at": None,
        "error": None,
    }


def _default_storage_compact_job() -> dict[str, Any]:
    return {
        "status": "idle",
        "job_id": None,
        "stage": None,
        "before_bytes": None,
        "after_bytes": None,
        "freed_bytes": None,
        "auto_vacuum_after": None,
        "duration_seconds": None,
        "finished_at": None,
        "error": None,
    }


def _render_storage_online_job_locked(*, db_key: str | None, lang: str = "en") -> dict[str, Any]:
    ui_server = _ui_server()
    if db_key is not None and ui_server._STORAGE_SLIM_ONLINE_DB_KEY != db_key:
        return _default_storage_online_job()
    snapshot = dict(ui_server._STORAGE_SLIM_ONLINE_JOB)
    if ui_server._STORAGE_SLIM_ONLINE_ERROR_META is not None:
        key, params = ui_server._STORAGE_SLIM_ONLINE_ERROR_META
        snapshot["error"] = t(key, lang, **params)
    return snapshot


def _storage_db_key(db_path: Path) -> str:
    try:
        return str(db_path.resolve())
    except OSError:
        return str(db_path)


def _invalidate_storage_slim_cache_locked() -> None:
    ui_server = _ui_server()
    ui_server._STORAGE_SLIM_CACHE_GENERATION += 1
    ui_server._STORAGE_SLIM_CACHE_ENTRY = None


def _read_auto_slim_enabled() -> bool:
    from core.services import settings as settings_service
    from storage import agent_events_retention

    try:
        config = settings_service.load_config_or_default()
        policy = agent_events_retention.resolve_policy(config)
        return bool(policy.enabled and not policy.recovered)
    except Exception:
        return False


def _format_persisted_compact_result(record: dict[str, Any], *, lang: str = "en") -> dict[str, Any]:
    raw_status = str(record.get("status") or "")
    if raw_status in ("succeeded", "failed"):
        status = raw_status
    else:
        status = "succeeded" if record.get("ok") is True else "failed"
    error_text = record.get("error")
    if status == "failed":
        error_code = record.get("error_code")
        if error_code == "slim_status":
            error_text = t("storageSlim.unexpectedStatus", lang, status=str(record.get("error_status") or "unknown"))
        elif error_code == "compact_deferred":
            error_text = t("storageSlim.compactDeferred", lang, reason=str(record.get("error_reason") or "unknown"))
        elif error_code == "compact_failed":
            detail = str(error_text or "")
            error_text = (
                t("storageSlim.compactFailed", lang, detail=detail)
                if detail
                else t("storageSlim.compactRestartFailed", lang)
            )
        elif error_text:
            error_text = t("storageSlim.compactFailed", lang, detail=str(error_text))
        else:
            error_text = t("storageSlim.compactRestartFailed", lang)
    return {
        "status": status,
        "job_id": record.get("job_id"),
        "stage": None,
        "before_bytes": record.get("before_bytes"),
        "after_bytes": record.get("after_bytes"),
        "freed_bytes": record.get("freed_bytes"),
        "auto_vacuum_after": record.get("auto_vacuum_after"),
        "duration_seconds": record.get("duration_seconds"),
        "finished_at": record.get("finished_at"),
        "error": error_text,
    }


def _read_storage_compact_job(*, lang: str = "en") -> dict[str, Any]:
    from vibe import runtime

    ui_server = _ui_server()
    restart_status = runtime.read_json(runtime.get_restart_status_path())
    is_compact_restart = isinstance(restart_status, dict) and (
        restart_status.get("offline_action") == "storage_compact"
        or restart_status.get("trigger") == "storage_compact"
    )
    if is_compact_restart and ui_server._restart_in_flight():
        restart_state = str(restart_status.get("state") or "")
        status = "scheduled" if restart_state == "scheduled" else "running"
        stage = restart_status.get("stage")
        if not stage:
            stage = "compacting" if restart_status.get("detail") == "compacting database" else (restart_state or "running")
        return {
            "status": status,
            "job_id": restart_status.get("job_id"),
            "stage": stage,
            "before_bytes": None,
            "after_bytes": None,
            "freed_bytes": None,
            "auto_vacuum_after": None,
            "duration_seconds": None,
            "finished_at": None,
            "error": None,
        }

    persisted = runtime.read_json(runtime.get_storage_compact_result_path())
    persisted_dict = persisted if isinstance(persisted, dict) else None

    if is_compact_restart and restart_status.get("state") == "failed":
        restart_job_id = restart_status.get("job_id")
        persisted_job_id = persisted_dict.get("job_id") if persisted_dict is not None else None
        restart_compact = restart_status.get("compact_result")
        if isinstance(restart_compact, dict) and restart_job_id != persisted_job_id:
            return _format_persisted_compact_result(restart_compact, lang=lang)
        if restart_job_id and restart_job_id != persisted_job_id:
            restart_ts = str(restart_status.get("updated_at") or restart_status.get("created_at") or "")
            persisted_ts = str(persisted_dict.get("finished_at") or "") if persisted_dict is not None else ""
            if not persisted_dict or (restart_ts and restart_ts >= persisted_ts):
                raw_err = restart_status.get("error")
                localized_err = (
                    t("storageSlim.compactFailed", lang, detail=str(raw_err))
                    if raw_err
                    else t("storageSlim.compactRestartFailed", lang)
                )
                return {
                    "status": "failed",
                    "job_id": restart_job_id,
                    "stage": None,
                    "before_bytes": None,
                    "after_bytes": None,
                    "freed_bytes": None,
                    "auto_vacuum_after": None,
                    "duration_seconds": None,
                    "finished_at": restart_status.get("updated_at") or restart_status.get("created_at"),
                    "error": localized_err,
                }

    if persisted_dict is not None:
        return _format_persisted_compact_result(persisted_dict, lang=lang)

    if is_compact_restart and isinstance(restart_status.get("compact_result"), dict):
        return _format_persisted_compact_result(restart_status["compact_result"], lang=lang)

    return _default_storage_compact_job()


def _scan_storage_slim_snapshot(db_path: Path, *, fast_only: bool) -> dict[str, Any]:
    from storage import sqlite_slimming
    from storage.db import sqlite_engine_scope

    auto_slim_enabled = _read_auto_slim_enabled()
    if not db_path.exists():
        preflight = sqlite_slimming.compact_disk_space_preflight(db_path, database_bytes=0)
        return {
            "db_bytes": 0,
            "wal_bytes": int(preflight["wal_bytes"]),
            "freelist_bytes": 0,
            "auto_vacuum": "INCREMENTAL",
            "reclaimable_bytes": 0,
            "estimated_after_bytes": 0,
            "active_percent": 100,
            "disk_free_bytes": preflight["disk_free_bytes"],
            "disk_required_bytes": int(preflight["disk_required_bytes"]),
            "disk_sufficient": bool(preflight["disk_sufficient"]),
            "disk_shortfall_bytes": int(preflight["disk_shortfall_bytes"]),
            "running_agents_count": 0,
            "breakdown": [],
            "orphan_legacy_indexes": [],
            "auto_slim": {
                "enabled": auto_slim_enabled,
                "last_run_at": None,
                "last_freed_bytes": None,
                "last_status": None,
            },
        }
    with sqlite_engine_scope(db_path=db_path, read_only=True) as engine:
        return sqlite_slimming.build_storage_status_snapshot(
            engine,
            db_path,
            fast_only=fast_only,
            auto_slim_enabled=auto_slim_enabled,
        )


def _derive_storage_slim_state(
    *,
    compact_job: dict[str, Any],
    online_job: dict[str, Any],
    auto_vacuum: str,
    reclaimable_bytes: int,
    orphan_legacy_indexes: list[str],
    disk_sufficient: bool,
) -> str:
    from storage import sqlite_slimming

    if compact_job["status"] in ("scheduled", "running"):
        return "compacting"
    if online_job["status"] in ("running", "cancelling"):
        return "running-online"
    if (
        auto_vacuum == "INCREMENTAL"
        and reclaimable_bytes < sqlite_slimming.HEALTHY_RECLAIMABLE_THRESHOLD_BYTES
        and not orphan_legacy_indexes
    ):
        return "healthy"
    if not disk_sufficient:
        return "low-disk-blocked"
    return "reclaimable"


def _get_storage_slim_status(*, force_refresh: bool = False, lang: str = "en") -> dict[str, Any]:
    from storage import sqlite_slimming

    ui_server = _ui_server()
    db_path = ui_server.paths.get_sqlite_state_path()
    db_key = _storage_db_key(db_path)
    compact_job = _read_storage_compact_job(lang=lang)
    compacting_now = compact_job["status"] in ("scheduled", "running")

    snapshot: dict[str, Any] | None = None
    scanned_at: str | None = None
    used_cache = False

    while snapshot is None:
        wait_event: threading.Event | None = None
        my_event: threading.Event | None = None
        scan_gen = 0
        run_fast_only = False

        with ui_server._STORAGE_SLIM_LOCK:
            online_job = (
                dict(ui_server._STORAGE_SLIM_ONLINE_JOB)
                if ui_server._STORAGE_SLIM_ONLINE_DB_KEY == db_key
                else _default_storage_online_job()
            )
            online_running = online_job["status"] in ("running", "cancelling")
            cached = (
                ui_server._STORAGE_SLIM_CACHE_ENTRY
                if ui_server._STORAGE_SLIM_CACHE_ENTRY is not None
                and ui_server._STORAGE_SLIM_CACHE_ENTRY["db_key"] == db_key
                else None
            )

            if online_running or compacting_now:
                if cached is not None:
                    snapshot = dict(cached["snapshot"])
                    scanned_at = str(cached["scanned_at"])
                    used_cache = True
                    break
                run_fast_only = True
            elif (
                not force_refresh
                and cached is not None
                and (time.monotonic() - float(cached["scanned_at_monotonic"]))
                < ui_server._STORAGE_SLIM_CACHE_TTL_SECONDS
            ):
                snapshot = dict(cached["snapshot"])
                scanned_at = str(cached["scanned_at"])
                used_cache = True
                break
            elif db_key in ui_server._STORAGE_SLIM_SCAN_IN_FLIGHT:
                wait_event = ui_server._STORAGE_SLIM_SCAN_IN_FLIGHT[db_key]
            else:
                my_event = threading.Event()
                ui_server._STORAGE_SLIM_SCAN_IN_FLIGHT[db_key] = my_event
                scan_gen = ui_server._STORAGE_SLIM_CACHE_GENERATION

        if run_fast_only:
            snapshot = ui_server._scan_storage_slim_snapshot(db_path, fast_only=True)
            scanned_at = _storage_now_iso()
            break

        if wait_event is not None:
            completed = wait_event.wait(timeout=15.0)
            if not completed:
                snapshot = ui_server._scan_storage_slim_snapshot(db_path, fast_only=True)
                scanned_at = _storage_now_iso()
                break
            force_refresh = False
            continue

        assert my_event is not None
        fresh_snapshot: dict[str, Any] | None = None
        fresh_scanned_at: str | None = None
        try:
            fresh_snapshot = ui_server._scan_storage_slim_snapshot(db_path, fast_only=False)
            fresh_scanned_at = _storage_now_iso()
        finally:
            with ui_server._STORAGE_SLIM_LOCK:
                if (
                    fresh_snapshot is not None
                    and fresh_scanned_at is not None
                    and ui_server._STORAGE_SLIM_CACHE_GENERATION == scan_gen
                ):
                    ui_server._STORAGE_SLIM_CACHE_ENTRY = {
                        "db_key": db_key,
                        "scanned_at_monotonic": time.monotonic(),
                        "scanned_at": fresh_scanned_at,
                        "snapshot": fresh_snapshot,
                    }
                ui_server._STORAGE_SLIM_SCAN_IN_FLIGHT.pop(db_key, None)
                my_event.set()
        snapshot = dict(fresh_snapshot)
        scanned_at = fresh_scanned_at

    # Refresh live job states and cheap disk-space preflight (single statvfs syscall).
    with ui_server._STORAGE_SLIM_LOCK:
        online_job = _render_storage_online_job_locked(db_key=db_key, lang=lang)
    compact_job = _read_storage_compact_job(lang=lang)

    if used_cache:
        preflight = sqlite_slimming.compact_disk_space_preflight(
            db_path,
            database_bytes=int(snapshot["db_bytes"]),
        )
        snapshot["wal_bytes"] = int(preflight["wal_bytes"])
        snapshot["disk_free_bytes"] = preflight["disk_free_bytes"]
        snapshot["disk_required_bytes"] = int(preflight["disk_required_bytes"])
        snapshot["disk_sufficient"] = bool(preflight["disk_sufficient"])
        snapshot["disk_shortfall_bytes"] = int(preflight["disk_shortfall_bytes"])

    state = _derive_storage_slim_state(
        compact_job=compact_job,
        online_job=online_job,
        auto_vacuum=str(snapshot["auto_vacuum"]),
        reclaimable_bytes=int(snapshot["reclaimable_bytes"]),
        orphan_legacy_indexes=list(snapshot.get("orphan_legacy_indexes") or []),
        disk_sufficient=bool(snapshot["disk_sufficient"]),
    )
    return {
        "ok": True,
        "state": state,
        "db_bytes": int(snapshot["db_bytes"]),
        "wal_bytes": int(snapshot["wal_bytes"]),
        "freelist_bytes": int(snapshot["freelist_bytes"]),
        "auto_vacuum": str(snapshot["auto_vacuum"]),
        "reclaimable_bytes": int(snapshot["reclaimable_bytes"]),
        "estimated_after_bytes": int(snapshot["estimated_after_bytes"]),
        "active_percent": int(snapshot["active_percent"]),
        "disk_free_bytes": snapshot["disk_free_bytes"],
        "disk_required_bytes": int(snapshot["disk_required_bytes"]),
        "disk_sufficient": bool(snapshot["disk_sufficient"]),
        "disk_shortfall_bytes": int(snapshot["disk_shortfall_bytes"]),
        "running_agents_count": int(snapshot["running_agents_count"]),
        "breakdown": list(snapshot["breakdown"]),
        "online_job": online_job,
        "compact_job": compact_job,
        "auto_slim": dict(snapshot["auto_slim"]),
        "scanned_at": scanned_at or _storage_now_iso(),
    }


def _run_storage_online_slim_worker(
    job_id: str,
    db_path: Path,
    cancel_event: threading.Event,
) -> None:
    from storage import sqlite_slimming
    from storage.db import sqlite_engine_scope

    ui_server = _ui_server()

    def _on_progress(progress: dict[str, Any]) -> None:
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB.get("job_id") != job_id:
                return
            ui_server._STORAGE_SLIM_ONLINE_JOB["stage"] = progress.get("stage")
            ui_server._STORAGE_SLIM_ONLINE_JOB["batches_done"] = int(progress.get("batches_done") or 0)
            batches_total = int(progress.get("batches_total") or 0)
            if batches_total > 0:
                ui_server._STORAGE_SLIM_ONLINE_JOB["batches_total"] = batches_total
            ui_server._STORAGE_SLIM_ONLINE_JOB["freed_bytes"] = int(progress.get("freed_bytes") or 0)
            ui_server._STORAGE_SLIM_ONLINE_JOB["percent"] = int(progress.get("percent") or 0)

    try:
        with sqlite_engine_scope(db_path=db_path, read_only=False) as engine:
            result = sqlite_slimming.run_slim(
                engine,
                compact=False,
                max_batches=ui_server._STORAGE_ONLINE_MAX_BATCHES,
                cancel_event=cancel_event,
                db_path=db_path,
                on_progress=_on_progress,
            )
        run_status = str(result.get("status") or "")
        finished_at = _storage_now_iso()
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB.get("job_id") == job_id:
                if "batches" in result:
                    ui_server._STORAGE_SLIM_ONLINE_JOB["batches_done"] = int(result.get("batches") or 0)
                if "saved_bytes" in result:
                    ui_server._STORAGE_SLIM_ONLINE_JOB["freed_bytes"] = max(
                        int(ui_server._STORAGE_SLIM_ONLINE_JOB.get("freed_bytes") or 0),
                        int(result.get("saved_bytes") or 0),
                    )
                if run_status == "ok":
                    ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "completed"
                    ui_server._STORAGE_SLIM_ONLINE_JOB["stage"] = "completed"
                    ui_server._STORAGE_SLIM_ONLINE_JOB["percent"] = 100
                    ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = None
                    ui_server._STORAGE_SLIM_ONLINE_ERROR_META = None
                elif run_status == "cancelled":
                    ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "cancelled"
                    ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = None
                    ui_server._STORAGE_SLIM_ONLINE_ERROR_META = None
                elif run_status == "busy":
                    ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "failed"
                    ui_server._STORAGE_SLIM_ONLINE_ERROR_META = ("storageSlim.leaseBusy", {})
                    ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = t("storageSlim.leaseBusy", "en")
                elif run_status == "lease_lost":
                    ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "failed"
                    ui_server._STORAGE_SLIM_ONLINE_ERROR_META = ("storageSlim.leaseLost", {})
                    ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = t("storageSlim.leaseLost", "en")
                else:
                    status_label = run_status or "unknown"
                    ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "failed"
                    ui_server._STORAGE_SLIM_ONLINE_ERROR_META = (
                        "storageSlim.unexpectedStatus",
                        {"status": status_label},
                    )
                    ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = t(
                        "storageSlim.unexpectedStatus", "en", status=status_label
                    )
                ui_server._STORAGE_SLIM_ONLINE_JOB["finished_at"] = finished_at
            _invalidate_storage_slim_cache_locked()
    except Exception as exc:  # noqa: BLE001 - worker thread records failure cleanly
        ui_server.logger.warning("Online storage slimming job %s failed: %s", job_id, exc, exc_info=True)
        safe_error = sqlite_slimming.sanitize_storage_error(exc)
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB.get("job_id") == job_id:
                ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "failed"
                ui_server._STORAGE_SLIM_ONLINE_JOB["finished_at"] = _storage_now_iso()
                ui_server._STORAGE_SLIM_ONLINE_ERROR_META = ("storageSlim.onlineFailed", {"detail": safe_error})
                ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = t("storageSlim.onlineFailed", "en", detail=safe_error)
            _invalidate_storage_slim_cache_locked()
    finally:
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB.get("job_id") == job_id:
                ui_server._STORAGE_SLIM_ONLINE_THREAD = None


def drain_storage_slimming_on_shutdown(*, timeout_seconds: float = 5.0) -> bool:
    """Cancel and drain any active online storage slimming worker before exit.

    Ensures ``sqlite_slimming.run_slim()`` reaches its ``finally`` block and
    releases its persistent ``state_meta`` lease instead of leaving subsequent
    slimming or offline compaction blocked as busy for up to an hour.
    Safe when invoked from ``handle_exit`` (signal context) as well as lifespan
    shutdown: signals ``cancel_event`` without requiring ``_STORAGE_SLIM_LOCK``.
    """
    ui_server = _ui_server()
    cancel_event = ui_server._STORAGE_SLIM_ONLINE_CANCEL_EVENT
    worker = ui_server._STORAGE_SLIM_ONLINE_THREAD
    if cancel_event is not None:
        cancel_event.set()
    if ui_server._STORAGE_SLIM_LOCK.acquire(blocking=False):
        try:
            if ui_server._STORAGE_SLIM_ONLINE_JOB["status"] == "running":
                ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "cancelling"
        finally:
            ui_server._STORAGE_SLIM_LOCK.release()
    if worker is not None and worker.is_alive() and worker is not threading.current_thread():
        worker.join(timeout=timeout_seconds)
        if worker.is_alive():
            ui_server.logger.warning(
                "Online storage slimming worker did not exit within %.1fs during shutdown",
                timeout_seconds,
            )
            return False
    return True


def _start_storage_online_slim(*, lang: str = "en") -> tuple[dict[str, Any], int]:
    import uuid

    ui_server = _ui_server()
    db_path = ui_server.paths.get_sqlite_state_path()
    db_key = _storage_db_key(db_path)

    with ui_server._RESTART_CONTROL_LOCK:
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._restart_in_flight():
                return (
                    {
                        "ok": False,
                        "code": "restart_in_progress",
                        "error": t("storageSlim.restartInProgress", lang),
                    },
                    409,
                )
            if ui_server._STORAGE_SLIM_ONLINE_JOB["status"] in ("running", "cancelling"):
                return (
                    {
                        "ok": False,
                        "code": "slim_in_progress",
                        "error": t("storageSlim.slimInProgress", lang),
                        "online_job": _render_storage_online_job_locked(db_key=None, lang=lang),
                    },
                    409,
                )
            job_id = uuid.uuid4().hex[:12]
            cancel_event = threading.Event()
            worker = threading.Thread(
                target=_run_storage_online_slim_worker,
                args=(job_id, db_path, cancel_event),
                name=f"avibe-storage-slim-{job_id}",
                daemon=True,
            )
            ui_server._STORAGE_SLIM_ONLINE_DB_KEY = db_key
            ui_server._STORAGE_SLIM_ONLINE_CANCEL_EVENT = cancel_event
            ui_server._STORAGE_SLIM_ONLINE_THREAD = worker
            ui_server._STORAGE_SLIM_ONLINE_ERROR_META = None
            ui_server._STORAGE_SLIM_ONLINE_JOB = {
                "status": "running",
                "job_id": job_id,
                "stage": "initializing",
                "batches_done": 0,
                "batches_total": ui_server._STORAGE_ONLINE_MAX_BATCHES,
                "percent": 0,
                "freed_bytes": 0,
                "started_at": _storage_now_iso(),
                "finished_at": None,
                "error": None,
            }
            snapshot = dict(ui_server._STORAGE_SLIM_ONLINE_JOB)

    try:
        worker.start()
    except Exception as exc:  # noqa: BLE001
        from storage import sqlite_slimming

        ui_server.logger.warning("Failed to start online storage slimming worker %s: %s", job_id, exc, exc_info=True)
        safe_error = sqlite_slimming.sanitize_storage_error(exc)
        localized_error = t("storageSlim.startFailed", lang, detail=safe_error)
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB.get("job_id") == job_id:
                ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "failed"
                ui_server._STORAGE_SLIM_ONLINE_JOB["finished_at"] = _storage_now_iso()
                ui_server._STORAGE_SLIM_ONLINE_ERROR_META = ("storageSlim.startFailed", {"detail": safe_error})
                ui_server._STORAGE_SLIM_ONLINE_JOB["error"] = t("storageSlim.startFailed", "en", detail=safe_error)
                ui_server._STORAGE_SLIM_ONLINE_THREAD = None
        return ({"ok": False, "code": "slim_start_failed", "error": localized_error}, 500)

    return ({"ok": True, "online_job": snapshot}, 200)


def _cancel_storage_online_slim(*, lang: str = "en") -> tuple[dict[str, Any], int]:
    ui_server = _ui_server()
    db_key = _storage_db_key(ui_server.paths.get_sqlite_state_path())
    with ui_server._STORAGE_SLIM_LOCK:
        if ui_server._STORAGE_SLIM_ONLINE_DB_KEY != db_key:
            return ({"ok": True, "online_job": _default_storage_online_job()}, 200)
        if ui_server._STORAGE_SLIM_ONLINE_JOB["status"] == "running":
            if ui_server._STORAGE_SLIM_ONLINE_CANCEL_EVENT is not None:
                ui_server._STORAGE_SLIM_ONLINE_CANCEL_EVENT.set()
            ui_server._STORAGE_SLIM_ONLINE_JOB["status"] = "cancelling"
        return ({"ok": True, "online_job": _render_storage_online_job_locked(db_key=db_key, lang=lang)}, 200)


def _request_storage_offline_compact(*, lang: str = "en") -> tuple[dict[str, Any], int]:
    from storage import sqlite_slimming
    from vibe import runtime
    from vibe.restart_supervisor import schedule_restart

    ui_server = _ui_server()
    with ui_server._RESTART_CONTROL_LOCK:
        if ui_server._restart_in_flight():
            return (
                {
                    "ok": False,
                    "code": "restart_in_progress",
                    "error": t("storageSlim.restartInProgress", lang),
                },
                409,
            )
        with ui_server._STORAGE_SLIM_LOCK:
            if ui_server._STORAGE_SLIM_ONLINE_JOB["status"] in ("running", "cancelling"):
                return (
                    {
                        "ok": False,
                        "code": "slim_in_progress",
                        "error": t("storageSlim.slimInProgress", lang),
                        "online_job": _render_storage_online_job_locked(db_key=None, lang=lang),
                    },
                    409,
                )
        # _RESTART_CONTROL_LOCK serializes /compact against /online and /api/control;
        # release _STORAGE_SLIM_LOCK before preflight and schedule_restart so
        # concurrent status reads and cancel requests stay unblocked.
        refusal = runtime.desktop_provenance_refusal(include_ui=True)
        if refusal is not None:
            return (ui_server._runtime_refusal_payload("restart", refusal), 409)

        db_path = ui_server.paths.get_sqlite_state_path()
        preflight = sqlite_slimming.compact_disk_space_preflight(db_path)
        if not preflight["disk_sufficient"]:
            return (
                {
                    "ok": False,
                    "code": "insufficient_disk_space",
                    "error": t("storageSlim.insufficientDiskSpace", lang),
                    "disk_free_bytes": preflight["disk_free_bytes"],
                    "disk_required_bytes": preflight["disk_required_bytes"],
                    "disk_shortfall_bytes": preflight["disk_shortfall_bytes"],
                },
                409,
            )

        previous_status = runtime.read_status()
        runtime.write_status(
            "restarting",
            "compacting database",
            previous_status.get("service_pid"),
            previous_status.get("ui_pid"),
        )
        try:
            result = schedule_restart(
                delay_seconds=0.5,
                trigger="storage_compact",
                scope="all",
                offline_action="storage_compact",
            )
        except Exception:
            runtime.write_status(
                previous_status.get("state") or "running",
                previous_status.get("detail"),
                previous_status.get("service_pid"),
                previous_status.get("ui_pid"),
            )
            raise
        with ui_server._STORAGE_SLIM_LOCK:
            _invalidate_storage_slim_cache_locked()

    compact_job = {
        "status": "scheduled",
        "job_id": result.get("job_id"),
        "stage": "scheduled",
        "before_bytes": int(preflight["db_bytes"]),
        "after_bytes": None,
        "freed_bytes": None,
        "auto_vacuum_after": None,
        "duration_seconds": None,
        "finished_at": None,
        "error": None,
    }
    return ({"ok": True, "restart": result, "compact_job": compact_job}, 200)


async def storage_slim_status(starlette_request: FastAPIRequest):
    async def handler():
        ui_server = _ui_server()
        force_refresh = (request.args.get("refresh") or "").strip().lower() in ("1", "true", "yes")
        lang = ui_server._request_ui_language()
        payload = await asyncio.to_thread(ui_server._get_storage_slim_status, force_refresh=force_refresh, lang=lang)
        return jsonify(payload)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def storage_slim_online(starlette_request: FastAPIRequest):
    async def handler():
        lang = _ui_server()._request_ui_language()
        payload, status_code = await asyncio.to_thread(_start_storage_online_slim, lang=lang)
        return jsonify(payload), status_code

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def storage_slim_cancel(starlette_request: FastAPIRequest):
    async def handler():
        lang = _ui_server()._request_ui_language()
        payload, status_code = await asyncio.to_thread(_cancel_storage_online_slim, lang=lang)
        return jsonify(payload), status_code

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def storage_slim_compact(starlette_request: FastAPIRequest):
    async def handler():
        lang = _ui_server()._request_ui_language()
        payload, status_code = await asyncio.to_thread(_request_storage_offline_compact, lang=lang)
        return jsonify(payload), status_code

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def register_web_push_routes(app) -> None:
    app.route("/api/dock", methods=["GET"])(dock_get)
    app.route("/api/dock/pins", methods=["POST"])(dock_pin_post)
    app.route("/api/dock/pins/<session_id>", methods=["DELETE"])(dock_unpin_delete)
    app.route("/api/dock/order", methods=["PUT"])(dock_order_put)

    app.route("/api/web-push/status", methods=["GET", "POST"])(web_push_status)
    app.route("/api/web-push/live-activities/turn", methods=["GET"])(live_activity_turn)
    app.route("/api/web-push/live-activities/<activity_id>", methods=["GET", "PUT", "DELETE"])(live_activity_tracking)
    app.route("/api/web-push/vapid-public-key", methods=["GET"])(web_push_vapid_public_key)
    app.route("/api/web-push/subscriptions", methods=["POST"])(web_push_subscribe)
    app.route("/api/web-push/subscriptions", methods=["DELETE"])(web_push_unsubscribe)
    app.route("/api/web-push/test", methods=["POST"])(web_push_test)

    app.get("/api/storage/slim", include_in_schema=False)(storage_slim_status)
    app.post("/api/storage/slim/online", include_in_schema=False)(storage_slim_online)
    app.post("/api/storage/slim/cancel", include_in_schema=False)(storage_slim_cancel)
    app.post("/api/storage/slim/compact", include_in_schema=False)(storage_slim_compact)
