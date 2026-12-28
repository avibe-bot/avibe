"""Mobile eligibility, notifications and durable value-free continuations."""

from __future__ import annotations

import json
import logging
import time

from core.mobile_health_contract import MobileError, PHONE_ERRORS, TERMINAL
from storage.mobile_store import MobileStore, mobile_store_path, publish_mobile_schedule_changed
from vibe.health_refusal_log import log_device_cause

logger = logging.getLogger(__name__)


class LiveOwnerUnavailable(MobileError):
    """Typed permissions-backend outage. Same public refusal as released Health."""

    def __init__(self):
        super().__init__('instance_eligibility_unavailable', 503, details={'reason': 'cloud_unavailable'})


def live_owner(config=None):
    """Fetch owner authority without opening private Health storage."""
    from config.v2_config import V2Config
    from vibe import permissions
    from vibe.binding_admission import reset_in_progress
    from storage.mobile_store import owner_unavailable

    try:
        config = config or V2Config.load()
        cloud = config.remote_access.vibe_cloud
        if (reset := reset_in_progress()) or cloud.runtime_credentials() is None:
            log_device_cause('live_owner', 'cloud_reset' if reset else 'credentials_missing')
            raise owner_unavailable("cloud_unavailable")
        result = permissions.get_current_permissions(config)
    except permissions.PermissionsUnavailableError:
        raise LiveOwnerUnavailable() from None
    except permissions.PermissionsBackendError as exc:
        if permissions.is_backend_unavailable_status(exc.status):
            raise LiveOwnerUnavailable() from None
        raise owner_unavailable('cloud_unavailable') from None
    except (permissions.PermissionsError, FileNotFoundError, OSError, ValueError) as exc:
        log_device_cause('live_owner', 'permissions_error', error=exc, kinds={
            FileNotFoundError: 'config_missing', OSError: 'local_io_error', ValueError: 'invalid_value',
            permissions.PermissionsNotPairedError: 'permissions_not_paired',
            permissions.PermissionsPairingChangedError: 'permissions_pairing_changed',
            permissions.PermissionsInvalidResponseError: 'permissions_invalid_response',
        })
        raise owner_unavailable("cloud_unavailable") from None
    if result.source == 'cache':  # permissions returns cached data only for an unavailable backend
        log_device_cause('live_owner', 'permissions_cache')
        raise LiveOwnerUnavailable()
    if result.source != "live":
        log_device_cause('live_owner', 'unexpected_source')
        raise owner_unavailable("cloud_unavailable")
    return _owner_identity(cloud, result.projection)


def remembered_owner(config):
    """The owner the issuer last named for this pairing, and how many seconds ago it did.

    No issuer call: for reads, never for a change. While a phone is linked the service asks
    every minute (`maintenance_pass`), so the answer is seldom older than that.
    """
    from vibe import permissions
    from vibe.binding_admission import reset_in_progress
    from storage.mobile_store import owner_unavailable

    cloud = config.remote_access.vibe_cloud
    result = None if reset_in_progress() else permissions.remembered_permissions(config)
    if result is None:
        raise owner_unavailable("cloud_unavailable")
    age = time.time() - (result.cached_at or 0)
    return _owner_identity(cloud, result.projection), (age if age >= 0 else float('inf'))


def _owner_identity(cloud, projection):
    from storage.mobile_store import owner_unavailable

    instance = projection["instance"]
    record = projection["access"].get("owner")
    if not cloud.instance_id or instance["id"] != cloud.instance_id:
        log_device_cause('live_owner', 'instance_mismatch')
        raise owner_unavailable("cloud_unavailable")
    if not isinstance(record, dict):
        raise owner_unavailable("owner_record_missing")
    subject = record.get("user_id")
    if "user_id" in record and (not isinstance(subject, str) or not subject.strip() or subject != subject.strip()):
        raise owner_unavailable("owner_record_missing")
    email = (record.get("email") or "").strip().casefold()
    if subject is None and not email:
        raise owner_unavailable("cloud_owner_subject_unsupported")
    return {"id": instance["id"], "name": instance.get("name") or instance["id"],
            "owner": email, "owner_subject": subject}


def current_identity(store: MobileStore, *, retire=True, service_sweep=False) -> dict:
    return _checked_identity(store, retire=retire, service_sweep=service_sweep)[0]


def refresh_health_owner(store: MobileStore) -> bool:
    """Return this sweep's publication outcome, never infer it from an older slot."""
    return _checked_identity(store, retire=True, service_sweep=True)[1]


def _checked_identity(store, *, retire, service_sweep):
    """Only live owner proof can migrate or retire an enrollment."""
    from config.v2_config import V2Config
    from vibe.system_secrets import remote_config_lock as config_file_lock
    from vibe.account_session_revoke import pairing_epoch
    from vibe.binding_admission import reset_in_progress
    from vibe.remote_access import device_binding
    from storage.mobile_store import owner_unavailable

    try:
        config = V2Config.load()
    except (OSError, ValueError):
        raise owner_unavailable("cloud_unavailable") from None
    observed = store.active_device()
    reservation = None
    if service_sweep:
        from storage import mobile_read_proof
        reservation = mobile_read_proof.reserve(store, config, observed)
    from core import device_channel_release
    channel = device_channel_release.SHIPS_V1
    if channel:
        from core.handlers import devices
        from storage import device_channel_registry as registry, device_health_retirement as retirement
        from sqlalchemy import select
        from vibe.connection_settings import suspend_elapsed
        binding = device_binding(config)
        instance = config.remote_access.vibe_cloud.instance_id
        obs = registry.observations.c
        observed_key = select(obs.applied).where(obs.binding == binding, obs.instance_id == instance)
        if reservation:
            ticket = reservation.ticket
        else:
            # Participate in an existing observation sequence even when there
            # is no optional witness. An untouched legacy root stays unindexed.
            with config_file_lock(), devices._preflight_read() as reg:
                participates = reg.scalar(observed_key) is not None
            if participates:
                with retirement.writer() as reg:
                    ticket = registry.reserve_observation(reg,binding,instance)
            else:
                ticket = None
        started = suspend_elapsed()
    published = False
    identity = live_owner(config)
    # External I/O never owns local locks. Preserve both epoch and enrollment fences.
    with config_file_lock():
        current = V2Config.load()
        if (reset_in_progress() or current.remote_access.vibe_cloud.runtime_credentials() is None
                or pairing_epoch(current) != pairing_epoch(config) or device_binding(current) != device_binding(config)):
            raise owner_unavailable("cloud_unavailable")
        if channel and ticket is not None:
            if not identity['owner_subject']:
                raise owner_unavailable('cloud_unavailable')
            owner = registry.Owner(binding, instance, identity['owner_subject'], pairing_epoch(current))
            with retirement.writer() as reg:
                accepted = registry.observe(reg, owner, ticket, int(time.time()))
            if not accepted or not 0 <= suspend_elapsed()-started < 180:
                raise owner_unavailable('cloud_unavailable')
            if reservation:
                from storage.device_link_read_proof import publish_base
                published = bool(publish_base(reservation,identity,already_observed=True))
        if identity['owner_subject'] is not None or channel:
            from storage.db import get_cached_sqlite_engine
            from storage.importer import ensure_sqlite_state
            ensure_sqlite_state()
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                if channel and (retirement.pending(conn) is not None or not 0 <= suspend_elapsed()-started < 180
                        or (ticket is None and conn.scalar(observed_key) is not None)
                        or (ticket is not None and not registry.observation_current(conn,owner,ticket))):
                    raise owner_unavailable('cloud_unavailable')
                reconcile_live_owner(store, identity, observed, retire, conn, device_binding(current))
        else:
            reconcile_live_owner(store, identity, observed, retire, None, None)
        if reservation:
            mobile_read_proof.publish(store, reservation, identity)
    return identity, published


def reconcile_live_owner(store, identity, observed, retire, conn, binding):
    """Apply an already verified identity under the caller's config and registry fences."""
    from sqlalchemy import select
    from storage.models import device_health_links

    def proof_for(column, value):
        return conn.execute(select(device_health_links).where(
            device_health_links.c.binding == binding, device_health_links.c[column] == value)).mappings().first()

    try:
        store.retire_other_identities(instance=identity['id'], owner=identity['owner'], owner_subject=identity['owner_subject'],
                                     expected_device=observed['id'] if observed else None, retire=retire,
                                     proof_for=proof_for if identity['owner_subject'] is not None else None)
    except MobileError as exc:
        if observed and (exc.details or {}).get('reason') == 'legacy_owner_unproven':
            from storage.mobile_read_proof import invalidate_device_locked
            invalidate_device_locked(observed['id'])
        raise


def context_is_owner(context, identity):
    if not context or not context.is_instance_owner or context.instance_id != identity["id"]:
        return False
    subject = identity.get("owner_subject")
    return (context.subject == subject if subject else
            bool(context.email and context.email.casefold() == identity["owner"]))


def owner_error_details(error, *, language=None):
    """Stable code, localized facts and a cause-specific next action."""
    from config.v2_config import V2Config
    from vibe.i18n import t
    reason = (error.details or {}).get("reason")
    if error.code != "instance_eligibility_unavailable" or not reason:
        return {"code": error.code, "error": error.code}
    if language is None:
        try:
            language = V2Config.load().language
        except (OSError, ValueError):
            language = "en"
    return {"code": error.code, "error": t(f"mobile.health.owner.{reason}", language),
            "details": error.details}


def request_metadata(request: dict) -> dict:
    metadata = {key: request[key] for key in (
        "id", "operation", "state", "created_at", "expires_at", "requires_user", "metrics",
    )}
    error = request.get("error")
    metadata["minimum_health_version"] = request.get("minimum_health_version", 1)
    metadata["error"] = {"code": error["code"]} if error and error.get("code") in PHONE_ERRORS else None
    return metadata


def publish_request_card(request: dict, session_id: str | None) -> None:
    if not session_id:
        return
    from core.message_mirror import mirror_harness_inbound
    from modules.im.base import MessageContext
    from storage.messages_service import NOTIFY_TYPE
    from vibe.i18n import t
    from config.v2_config import V2Config

    context = MessageContext(
        user_id="mobile", channel_id=session_id, platform="avibe",
        message_id=f"mobile:{request['id']}:created",
        platform_specific={
            "agent_session_id": session_id, "task_trigger_kind": "mobile",
            "source_kind": "mobile", "source_actor": f"mobile:{request['id']}",
            "mobile_request": request_metadata(request),
        },
    )
    if not mirror_harness_inbound(
        context, t("mobile.health.requestCreated", V2Config.load().language), message_type=NOTIFY_TYPE,
    ):
        raise MobileError("request_notification_unavailable", 503)


def notify_phone(store: MobileStore, request: dict, identity: dict, *, caller: str) -> None:
    """Only native subscriptions belonging to the current owner receive this kind."""
    from core.web_push import is_native_relay_subscription, send_web_push
    from storage import remote_access_authorization_service, web_push_service
    from storage.db import get_cached_sqlite_engine
    from vibe.authorization import context_from_session_payload
    from vibe.i18n import t
    from config.v2_config import V2Config

    language = V2Config.load().language
    with get_cached_sqlite_engine().connect() as conn:
        subscriptions = web_push_service.list_enabled(conn)
    for subscription in subscriptions:
        if not is_native_relay_subscription(subscription):
            continue
        key = subscription["user_key"]
        if not key.startswith("remote:"):
            continue
        record = remote_access_authorization_service.load_scoped(
            instance_id=identity["id"], subject=key.removeprefix("remote:"),
            scope_kind="instance", scope_ref=identity["id"],
        )
        if not record or record["authorization_state"] != "current":
            continue
        context = context_from_session_payload({**record["claims"], "sub": record["subject"], "email": record["email"]})
        if not context_is_owner(context, identity):
            continue
        # Device IDs survive subscription rotation; endpoint hashes cover older rows.
        import hashlib
        device_key = subscription.get("device_id") or hashlib.sha256(subscription["endpoint"].encode()).hexdigest()
        if not store.take_push_budget(device_key):
            continue
        action = "connect" if request["operation"] == "health.connect" else "refresh"
        payload = {
            "kind": "health.request", "request_id": request["id"], "operation": request["operation"],
            "title": t(f"mobile.health.{action}Title", language, name=caller),
            "body": t("mobile.health.notificationBody", language),
            "url": f"/mobile/health/{request['id']}", "tag": f"health:{request['id']}",
        }
        try:
            send_web_push(subscription=subscription, payload=payload)
        except Exception:
            # Provider errors may contain payloads or endpoint credentials.
            logger.warning("mobile push failed request=%s code=push_delivery_failed", request["id"])


def wait_for_request(store: MobileStore, request_id: str, seconds: float, *, waiter_id: str | None) -> dict:
    until = time.monotonic() + seconds
    try:
        while True:
            request = store.show_request(request_id)
            if request["state"] in TERMINAL:
                if waiter_id and not store.finish_wait(request_id, waiter_id, consumed=True):
                    raise MobileError("device_wait_timeout", 409, details={"request_id": request_id})
                if request["state"] == "succeeded":
                    return request
                code = request["error"]["code"] if request["error"] else (
                    "request_expired" if request["state"] == "expired" else "request_terminal"
                )
                raise MobileError(code, 409, details={"request_id": request_id, "state": request["state"]})
            if time.monotonic() >= until:
                raise MobileError("device_wait_timeout", 409, details={"request_id": request_id})
            time.sleep(min(0.1, max(0, until - time.monotonic())))
    finally:
        if waiter_id:
            store.finish_wait(request_id, waiter_id, consumed=False)


def deliver_callbacks(store: MobileStore, request_store) -> bool:
    from core.scheduled_tasks import enqueue_session_callback
    callbacks = store.pending_callbacks()
    for request in callbacks:
        # No result body or device-provided strings enter a callback.
        message = json.dumps({
            "kind": "mobile.health.result", **request_metadata(request),
            "error": request["error"],
        }, ensure_ascii=False)
        try:
            enqueue_session_callback(
                request_store, session_id=request["callback_session"],
                message=message, source_actor=f"mobile:{request['id']}",
                run_id=request["callback_run"],
            )
        except ValueError:
            # An archived or deleted callback session cannot be resumed.
            store.callback_sent(request["id"])
            continue
        store.callback_sent(request["id"])
    return bool(callbacks)


def maintenance_pass(request_store, *, check_eligibility: bool = False, open_source=None) -> bool:
    if open_source is not None:
        # No released GC, callback sender or person reconciliation past the seal.
        # The new queue and cut notices have their own recovery lifecycles.
        if check_eligibility:
            from core import device_channel_release
            from storage.device_link_read_proof import coordinated_refresh
            if device_channel_release.SHIPS_V1:
                coordinated_refresh(None, periodic=True, open_source=open_source)
        return False
    path = mobile_store_path()
    if not path.exists():
        publish_mobile_schedule_changed()  # Store removed outside the normal revoke flow.
        return False
    store = MobileStore(path)
    if check_eligibility:
        store.cleanup()
    if check_eligibility and store.active_device():
        try:
            from storage.mobile_read_proof import refresh_service_proof
            refresh_service_proof(store)
        except MobileError as error:
            if error.code != "instance_eligibility_unavailable":
                logger.info("mobile policy code=%s", error.code)
    return deliver_callbacks(store, request_store)
