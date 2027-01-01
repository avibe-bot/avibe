"""Device-side Project index publication and access-intent convergence."""

from __future__ import annotations

from datetime import datetime
import logging
import ssl
import threading
import time
from typing import Any, Mapping

import requests
from sqlalchemy import select

from config.v2_config import V2Config
from storage import project_access_service
from storage.db import sqlite_engine_scope
from storage.models import project_access_policies, scope_settings, scopes

logger = logging.getLogger(__name__)

DEFAULT_POLL_SECONDS = 30
MIN_POLL_SECONDS = 10
MAX_POLL_SECONDS = 300
MAX_PROJECTS_PER_REQUEST = 512
_SYNC_LOCK = threading.Lock()
_WORKER_LOCK = threading.Lock()
_WORKER_STARTED = False


class ProjectAccessSyncError(RuntimeError):
    pass


class _DeviceRefused(ProjectAccessSyncError):
    """A scheduling hint for this worker only, never a binding verdict."""


def _transient_cause(error: BaseException | None) -> BaseException | None:
    # Requests and urllib3 wrap socket errors, sometimes as the last argument.
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        if isinstance(error, (requests.Timeout, TimeoutError, ConnectionResetError, ssl.SSLEOFError, EOFError)):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__ or (error.args[-1] if error.args else None)
    return None


class _PollAdapter(requests.adapters.HTTPAdapter):
    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        # Retry only before a response arrives, never while reading its body or sending an ACK.
        try:
            return super().send(request, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as error:
            if request.method not in ("GET", "PUT") or error.response is not None or _transient_cause(error) is None:
                raise
        time.sleep(0.25)
        return super().send(request, **kwargs)


# _SYNC_LOCK serializes the poller's use of this connection pool.
_SESSION = requests.Session()
_SESSION.mount("https://", _PollAdapter())
_SESSION.mount("http://", _PollAdapter())


def _metadata_revision(value: Any) -> int:
    if not isinstance(value, str) or not value.strip():
        return 0
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return max(0, min(int(parsed.timestamp() * 1000), project_access_service.MAX_CONTROL_PLANE_REVISION))
    except (OverflowError, ValueError):
        return 0


def project_index_descriptors() -> list[dict[str, Any]]:
    """Return the deliberately narrow Project metadata sent to the control plane."""

    with sqlite_engine_scope() as engine:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    scopes.c.native_id,
                    scopes.c.display_name,
                    scopes.c.updated_at,
                    scope_settings.c.enabled,
                    project_access_policies.c.last_applied_control_plane_revision,
                )
                .select_from(
                    scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id)
                    .outerjoin(
                        project_access_policies,
                        project_access_policies.c.scope_id == scopes.c.id,
                    )
                )
                .where(scopes.c.platform == "avibe", scopes.c.scope_type == "project")
                .order_by(scopes.c.native_id)
            ).all()
    return [
        {
            "project_id": str(row.native_id),
            "display_name": str(row.display_name or row.native_id),
            "metadata_revision": _metadata_revision(row.updated_at),
            "applied_access_revision": int(row.last_applied_control_plane_revision or 0),
            "sync_status": "deleted" if row.enabled == 0 else "in_sync",
        }
        for row in rows
    ]


def _request_json(
    method: str,
    url: str,
    *,
    device_secret: str,
    payload: Mapping[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    try:
        response = _SESSION.request(
            method,
            url,
            json=dict(payload) if payload is not None else None,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "avibe/dev",
                "X-Vibe-Device-Secret": device_secret,
            },
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        raise ProjectAccessSyncError("project_access_sync_unreachable") from error
    finally:
        # Reuse connections, not server-supplied cookies, across requests.
        _SESSION.cookies.clear()
    if 300 <= response.status_code < 400:
        raise ProjectAccessSyncError("project_access_sync_redirect_blocked")
    try:
        body = response.json()
    except ValueError as error:
        raise ProjectAccessSyncError("project_access_sync_invalid_response") from error
    if response.status_code == 401 and body == {'error': 'invalid_device_secret'}:
        raise _DeviceRefused('invalid_device_secret')
    if not response.ok:
        code = body.get("error") if isinstance(body, dict) else None
        raise ProjectAccessSyncError(str(code or f"project_access_sync_http_{response.status_code}"))
    if not isinstance(body, dict):
        raise ProjectAccessSyncError("project_access_sync_invalid_response")
    return body


def _poll_seconds(payload: Mapping[str, Any]) -> int:
    raw = payload.get("poll_after_seconds", DEFAULT_POLL_SECONDS)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return DEFAULT_POLL_SECONDS
    return max(MIN_POLL_SECONDS, min(int(raw), MAX_POLL_SECONDS))


def _acknowledge(
    endpoint: str,
    *,
    device_secret: str,
    result: project_access_service.ProjectAccessIntentResult,
) -> None:
    payload: dict[str, Any] = {
        "project_id": result.project_id,
        "revision": result.revision,
        "outcome": result.outcome,
    }
    if result.error_code:
        payload["error_code"] = result.error_code
    _request_json("POST", endpoint, device_secret=device_secret, payload=payload)


def sync_project_access_once(config: V2Config | None = None) -> dict[str, Any]:
    """Publish the local index, apply newer intents, and ACK exact revisions."""

    config = config or V2Config.load()
    from vibe.system_secrets import instance_proof, resolve_remote_access
    cloud, _ = resolve_remote_access(config)
    if not (
        cloud.enabled
        and cloud.backend_url
        and cloud.instance_id
        and cloud.instance_secret
    ):
        return {"ok": False, "configured": False, "poll_after_seconds": DEFAULT_POLL_SECONDS}

    from vibe import runtime

    if runtime.database_migration_in_progress():
        return {'ok': True, 'skipped': 'database_migrating', 'poll_after_seconds': 1}
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "already_running", "poll_after_seconds": DEFAULT_POLL_SECONDS}
    try:
        proof = instance_proof(cloud)
        base_url = cloud.backend_url.rstrip("/")
        base_endpoint = f"{base_url}/api/v1/instances/{cloud.instance_id}"
        descriptors = project_index_descriptors()
        poll_seconds = DEFAULT_POLL_SECONDS
        chunks = [
            descriptors[index : index + MAX_PROJECTS_PER_REQUEST]
            for index in range(0, len(descriptors), MAX_PROJECTS_PER_REQUEST)
        ] or [[]]
        for projects in chunks:
            published = _request_json(
                "PUT",
                f"{base_endpoint}/project-index",
                device_secret=proof,
                payload={"projects": projects},
            )
            poll_seconds = _poll_seconds(published)

        intent_payload = _request_json(
            "GET",
            f"{base_endpoint}/project-access-intents",
            device_secret=proof,
        )
        poll_seconds = _poll_seconds(intent_payload)
        raw_intents = intent_payload.get("intents")
        if not isinstance(raw_intents, list) or len(raw_intents) > MAX_PROJECTS_PER_REQUEST:
            raise ProjectAccessSyncError("project_access_sync_invalid_intents")

        if runtime.database_migration_in_progress():
            return {'ok': True, 'skipped': 'database_migrating', 'poll_after_seconds': 1}
        changed_project_ids: list[str] = []
        refused = False
        applied = rejected = stale = ack_errors = 0
        with sqlite_engine_scope() as engine:
            for intent in raw_intents:
                with engine.begin() as conn:
                    result = project_access_service.apply_project_access_intent(conn, intent)
                if result.outcome == "stale":
                    stale += 1
                    continue
                if result.outcome == "applied":
                    applied += 1
                elif result.outcome == "rejected":
                    rejected += 1
                else:
                    continue
                if result.changed:
                    changed_project_ids.append(result.project_id)
                wire_revision = intent.get("revision") if isinstance(intent, Mapping) else None
                if (
                    not result.project_id
                    or not isinstance(wire_revision, int)
                    or isinstance(wire_revision, bool)
                    or wire_revision < 0
                    or wire_revision > project_access_service.MAX_CONTROL_PLANE_REVISION
                    or wire_revision != result.revision
                ):
                    continue
                try:
                    _acknowledge(
                        f"{base_endpoint}/project-access-acks",
                        device_secret=proof,
                        result=result,
                    )
                except _DeviceRefused:
                    refused = True
                    break
                except ProjectAccessSyncError:
                    ack_errors += 1
                    logger.warning(
                        "Project access ACK failed project_id=%s revision=%s",
                        result.project_id,
                        result.revision,
                    )

        if changed_project_ids:
            from vibe.sse_broker import broker

            broker.publish(
                "authorization.changed",
                {"project_ids": sorted(set(changed_project_ids))},
            )
        if refused:
            raise _DeviceRefused('invalid_device_secret')
        return {
            "ok": True,
            "configured": True,
            "projects": len(descriptors),
            "intents": len(raw_intents),
            "applied": applied,
            "rejected": rejected,
            "stale": stale,
            "ack_errors": ack_errors,
            "poll_after_seconds": poll_seconds,
        }
    finally:
        _SYNC_LOCK.release()


def _worker_loop(initial_config: V2Config | None) -> None:
    from vibe.account_session_revoke import pairing_epoch

    config = initial_config
    delay = 0
    refused_epoch = None
    retry_at = 0.0
    backoff = DEFAULT_POLL_SECONDS
    while True:
        if delay:
            time.sleep(delay)
        try:
            config = config or V2Config.load()
            if refused_epoch:
                # Re-read settings on the ordinary cadence so a new pairing does
                # not inherit the previous computer's five-minute retry window.
                if not config.remote_access.vibe_cloud.enabled or pairing_epoch(config) != refused_epoch:
                    refused_epoch = None
                    backoff = DEFAULT_POLL_SECONDS
                elif time.monotonic() < retry_at:
                    continue
            result = sync_project_access_once(config)
            if not result.get('skipped'):
                refused_epoch = None
                backoff = DEFAULT_POLL_SECONDS
            delay = int(result.get("poll_after_seconds") or DEFAULT_POLL_SECONDS)
        except _DeviceRefused:
            if not refused_epoch:
                logger.warning('Project access sync paused: invalid_device_secret')
                refused_epoch = pairing_epoch(config)
            backoff = min(backoff * 2, MAX_POLL_SECONDS)
            retry_at = time.monotonic() + backoff
            delay = DEFAULT_POLL_SECONDS
        except ProjectAccessSyncError as error:
            cause = _transient_cause(error.__cause__) or error
            logger.warning(
                "Project access sync failed: %s: %.200s", type(cause).__name__, " ".join(str(cause).splitlines())
            )
            delay = DEFAULT_POLL_SECONDS
        except Exception:
            logger.warning("Project access sync failed", exc_info=True)
            delay = DEFAULT_POLL_SECONDS
        finally:
            config = None


def start_project_access_sync(config: V2Config | None = None) -> None:
    global _WORKER_STARTED

    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        thread = threading.Thread(
            target=_worker_loop,
            args=(config,),
            name="vibe-project-access-sync",
            daemon=True,
        )
        _WORKER_STARTED = True
        try:
            thread.start()
        except Exception:
            _WORKER_STARTED = False
            raise
