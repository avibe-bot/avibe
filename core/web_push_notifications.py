"""Notification dispatch from durable Workbench inbox events to Web Push."""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import threading
import time
import urllib.parse
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import func, literal_column, or_, select

from storage.device_push_registry import linked_push_device
from storage.web_push_cutover import may_dispatch
from storage import messages_service, web_push_service
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID, WORKSPACE_NOTICE_UNREAD_METADATA_KEY
from storage.models import agent_sessions, message_deliveries, messages, runtime_records
from storage.rooms import TOPIC_INPUT
from vibe.message_types import spec_for, types_with
from vibe.authorization import AuthorizationContext, context_from_session_payload, is_personal_owner_grant

logger = logging.getLogger(__name__)

_NOTIFIABLE_TYPES = {
    *types_with("webPush"),
    *types_with("webPushWhenEvents"),
}
_UNREAD_GATED_TYPES = set(types_with("unread"))
WEB_PUSH_NOTIFICATION_DELAY_SECONDS = 3.0
_ON_SCREEN_DELAY = 30.0
WEB_PUSH_USER_KEY_METADATA = "_web_push_user_key"
WEB_PUSH_USER_KEYS_METADATA = "_web_push_user_keys"
WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA = "_web_push_authorization_contexts"

# Structured authorization/delivery dispositions shared by the normal delivery
# path and the Web Push test/status diagnostics surface (#1434). A disposition
# names the gate that made one delivery decision; it never carries notification
# content or credentials.
WEB_PUSH_DISPOSITION_SENT = "sent"
WEB_PUSH_DISPOSITION_NO_OWNER = "no_owner"
WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED = "authorization_refresh_required"
WEB_PUSH_DISPOSITION_REVISION_UNAVAILABLE = "revision_unavailable"
WEB_PUSH_DISPOSITION_REVOKED = "revoked"
WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION = "no_subscription"
WEB_PUSH_DISPOSITION_PROVIDER_FAILURE = "provider_failure"
WEB_PUSH_DISPOSITION_SUPPRESSED_READ = "suppressed_read"
WEB_PUSH_DISPOSITION_MUTED = "muted"
WEB_PUSH_DISPOSITION_HIDDEN = "hidden"

WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE = "config_unavailable"

_REVISION_DISPOSITIONS = {
    "unsigned": (
        WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED,
        "claims lack a signed authorization revision",
    ),
    "unavailable": (
        WEB_PUSH_DISPOSITION_REVISION_UNAVAILABLE,
        "authorization revision unavailable",
    ),
    "mismatch": (
        WEB_PUSH_DISPOSITION_REVOKED,
        "signed authorization revision is no longer current",
    ),
}

_RECENT_DELIVERY_DISPOSITIONS: collections.deque[dict[str, Any]] = collections.deque(maxlen=64)
_RECENT_DELIVERY_LOCK = threading.Lock()
_DELIVERY_DISPOSITIONS_STATE_KEY = "web_push.recent_delivery_dispositions"
WEB_PUSH_AUTHORIZATION_SYNC_WAIT_SECONDS = 5.0

BADGE_RECONCILIATION_DELAY_SECONDS = 0.25
BADGE_RETRY_DEFAULT_SECONDS = 5.0
BADGE_RETRY_MAX_SECONDS = 60.0
BADGE_RETRY_MAX_ATTEMPTS = 3
BADGE_DISPOSITION_SENT = "badge_sent"
BADGE_DISPOSITION_SUPPRESSED_SAME = "suppressed_same"
BADGE_DISPOSITION_NO_NATIVE_SUBSCRIPTION = "no_native_subscription"
BADGE_DISPOSITION_FAILED = "failed"
_RECENT_BADGE_DISPOSITIONS: collections.deque[dict[str, Any]] = collections.deque(maxlen=64)
_RECENT_BADGE_LOCK = threading.Lock()
_BADGE_DISPOSITIONS_STATE_KEY = "web_push.recent_badge_dispositions"


@dataclass(frozen=True)
class OwnerAuthorizationDecision:
    """One subscription owner's notification authorization decision."""

    user_key: str
    policy: str
    context: AuthorizationContext | None
    authorized: bool
    disposition: str | None
    reason: str


@dataclass
class _PendingBadgeReconciliation:
    revision: int
    context: AuthorizationContext | None
    expand_owner: bool
    expand_mail_managers: bool = False
    retry_attempts: int = 0
    delay_seconds: float = BADGE_RECONCILIATION_DELAY_SECONDS
    wakeup: threading.Event = field(default_factory=threading.Event)


_BADGE_RECONCILIATION_LOCK = threading.Lock()
_BADGE_RECONCILIATIONS: dict[str, _PendingBadgeReconciliation] = {}


def _load_notification_config() -> tuple[Any, bool]:
    """Return ``(config, load_failed)`` for the paired notification config.

    ``FileNotFoundError`` means the installation is genuinely unpaired and is
    not a failure; any other error means an existing configuration could not
    be read, which callers must treat as fail-closed for remote records.
    """

    try:
        from core.services import settings as settings_service

        return settings_service.load_config(), False
    except FileNotFoundError:
        return None, False
    except Exception:
        logger.debug("web push: could not load authorization config", exc_info=True)
        return None, True


def _binding_snapshot(config: Any) -> tuple[bool, str, int]:
    """One evaluation, one snapshot of (ready, kind, generation).

    Policy selection and the later gate MUST use this same snapshot. Mixing
    a reconciling-inferred Personal policy with a later-ready Organization
    binding is the class this closes.
    """

    from vibe import remote_access
    from storage import remote_access_authorization_service

    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    kind = str(getattr(cloud, "instance_kind", "") or "") if cloud is not None else ""
    try:
        generation = remote_access_authorization_service.current_instance_binding_generation(
            ensure=False
        )
    except Exception:
        generation = 0
    ready = False
    if kind in {"personal", "organization"} and config is not None:
        try:
            ready = bool(remote_access.binding_is_ready(config))
        except Exception:
            ready = False
    if not ready:
        # A known configured kind that is not ready (reconciling / pending /
        # mismatched) must not leak into policy selection as if it were live.
        # Mixing a reconciling-inferred Personal policy with a later-ready
        # Organization binding is the class this snapshot closes.
        kind = ""
    return ready, kind, int(generation)


def _notification_policy_for_record(
    config: Any,
    record: Mapping[str, Any],
    *,
    snapshot_kind: str = "",
) -> str:
    """Select the notification authorization policy for one persisted record.

    Policy selection follows the paired Instance kind (#1433): Personal and
    Organization notification authorization are independent policies. Legacy
    pairings with an unknown kind fall back to the record's own claim shape —
    claims issued through Organization membership follow the Organization
    policy, everything else follows the Personal policy.

    ``snapshot_kind`` is the kind captured once for this evaluation; do not
    re-read the live binding here.
    """

    instance_kind = snapshot_kind
    if instance_kind == "organization":
        return "organization"
    if instance_kind == "personal":
        return "personal"
    organization_id = record.get("vibe_organization_id")
    if (isinstance(organization_id, str) and organization_id) or (
        record.get("vibe_instance_access_source") == "organization_group"
    ):
        return "organization"
    return "personal"


def _requires_revision_check(policy: str, context: AuthorizationContext) -> bool:
    return not is_personal_owner_grant(policy, context.instance_role, context.instance_access_source)


def delivery_held(decision: OwnerAuthorizationDecision | None) -> bool:
    """Recheck at handoff: registry checks and prior endpoints can span a cut."""
    if decision is None:  # local
        return False
    if decision.context and not _requires_revision_check(decision.policy, decision.context):
        return False
    from vibe.binding_health import member_push_held
    return member_push_held()


def _paired_instance_id(config: Any) -> str | None:
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    if cloud is None or not cloud.enabled:
        return None
    instance_id = str(getattr(cloud, "instance_id", "") or "").strip()
    return instance_id or None


def _retry_authorization_revision_sync(config: Any) -> None:
    """Refresh the device watermark once, bounded by the device request timeout.

    When the 15-second poller is already mid-sync the request returns
    ``authorization_revision_sync_in_progress`` immediately; instead of
    discarding that, boundedly wait for the in-flight refresh to land so a
    watermark that is about to refresh does not fail this delivery.
    """

    from vibe import remote_access

    result: Any = None
    try:
        result = remote_access.sync_authorization_revision_once(config)
    except Exception:
        logger.debug("web push: authorization revision sync retry failed", exc_info=True)
        return
    if not isinstance(result, dict) or (
        result.get("error") != "authorization_revision_sync_in_progress"
    ):
        return
    deadline = time.monotonic() + WEB_PUSH_AUTHORIZATION_SYNC_WAIT_SECONDS
    while time.monotonic() < deadline:
        if config is None:
            config, _config_load_failed = _load_notification_config()
        if config is not None:
            try:
                if remote_access.current_authorization_revision(config) is not None:
                    return
            except Exception:
                logger.debug("web push: in-flight sync wait check failed", exc_info=True)
                return
        time.sleep(0.25)


def _evaluate_record_authorization(
    config: Any,
    user_key: str,
    record: Mapping[str, Any],
    *,
    config_load_failed: bool = False,
    allow_sync_retry: bool = True,
) -> OwnerAuthorizationDecision:
    """Authorize one persisted prompt snapshot under its notification policy.

    Notification delivery never uses the interactive refresh cutoff (#1433/#1434).
    Personal guests and all Organization recipients need a current signed
    revision. A mismatch stops delivery; an unavailable watermark can be
    retried once and is not confirmed revocation.
    """

    from vibe import remote_access
    from storage import remote_access_authorization_service

    snapshot_ready, snapshot_kind, snapshot_generation = _binding_snapshot(config)
    policy = _notification_policy_for_record(
        config, record, snapshot_kind=snapshot_kind
    )
    if config is None:
        reason = (
            "paired configuration could not be read; instance binding cannot be validated"
            if config_load_failed
            else "paired configuration is unavailable; instance binding cannot be validated"
        )
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
            reason=reason,
        )
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    if cloud is not None and not cloud.enabled:
        # Disabling remote access is a confirmed, deliberate removal of every
        # remote principal's reach: no remote record may keep authorizing
        # delivery while the connector is off, regardless of pairing state.
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_REVOKED,
            reason="remote access is disabled on this installation",
        )
    if config_load_failed:
        # The paired configuration exists but could not be read: the record's
        # instance binding cannot be validated for any remote owner, so fail
        # closed for this delivery instead of guessing. The next delivery
        # retries the read.
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
            reason="paired configuration could not be read; instance binding cannot be validated",
        )
    from vibe.authorization import instance_kind_is_unsupported

    record_kind = record.get("vibe_instance_kind")
    if instance_kind_is_unsupported(record_kind):
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_REVOKED,
            reason="persisted snapshot instance kind is unrecognized",
        )
    paired_kind = snapshot_kind
    try:
        live_generation = remote_access_authorization_service.current_instance_binding_generation(
            ensure=False
        )
    except Exception:
        live_generation = snapshot_generation
    configured_kind = str(getattr(cloud, "instance_kind", "") or "") if cloud is not None else ""
    generation_moved = int(live_generation) != int(snapshot_generation)
    if configured_kind in {"personal", "organization"} and not snapshot_ready:
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
            reason="durable instance binding is not ready",
        )
    if (
        configured_kind in {"personal", "organization"}
        and snapshot_ready
        and generation_moved
        and int(snapshot_generation) > 0
    ):
        # The binding advanced under us after we captured a real (non-zero)
        # generation. Mixing the original policy with the new binding is the
        # class this snapshot closes. Generation 0 → N is bootstrap, not TOCTOU.
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
            reason="durable instance binding is not ready",
        )
    if (
        paired_kind in {"personal", "organization"}
        and cloud is not None
        and cloud.runtime_credentials() is None
    ):
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
            reason="current pairing lacks complete runtime credentials",
        )
    context = context_from_session_payload(record)
    if not (
        context.subject
        and user_key == f"remote:{context.subject}"
        and context.can_read_instance
    ):
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED,
            reason="persisted snapshot does not carry a readable instance role for this owner",
        )
    paired_instance_id = _paired_instance_id(config)
    record_instance_id = record.get("vibe_instance_id")
    if (
        paired_instance_id
        and isinstance(record_instance_id, str)
        and record_instance_id
        and record_instance_id != paired_instance_id
    ):
        # Re-pairing this installation to another instance does not clear
        # subscriptions or old prompt snapshots; a snapshot minted by the
        # previous instance must never authorize delivery on this one, under
        # either policy.
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_REVOKED,
            reason="persisted snapshot was issued for a different paired instance",
        )
    record_kind = record.get("vibe_instance_kind")
    if (
        record_kind in {"personal", "organization"}
        and paired_kind not in {"personal", "organization"}
    ):
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
            reason="current pairing instance kind is unavailable",
        )
    if (
        record_kind in {"personal", "organization"}
        and paired_kind in {"personal", "organization"}
        and record_kind != paired_kind
    ):
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=None,
            authorized=False,
            disposition=WEB_PUSH_DISPOSITION_REVOKED,
            reason="persisted snapshot instance kind differs from the current pairing",
        )
    if (
        context.instance_kind is None
        and record_kind is None
        and paired_instance_id
        and paired_kind in {"personal", "organization"}
    ):
        if record_instance_id != paired_instance_id:
            return OwnerAuthorizationDecision(
                user_key=user_key,
                policy=policy,
                context=None,
                authorized=False,
                disposition=WEB_PUSH_DISPOSITION_REVOKED,
                reason="persisted snapshot lacks a binding to the current paired instance",
            )
        context = replace(context, instance_kind=paired_kind)
    if not _requires_revision_check(policy, context):
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=context,
            authorized=True,
            disposition=None,
            reason="personal access resolved from the persisted signed snapshot",
        )
    # Only the personal owner above may use a signed snapshot through a
    # binding cut. A cached watermark, even refreshed on retry, cannot lift it.
    from vibe.binding_health import member_push_held

    if member_push_held(config):
        return OwnerAuthorizationDecision(user_key, policy, None, False, _REVISION_DISPOSITIONS['unavailable'][0],
                                          'notification authorization unavailable')
    # Unsigned claims need a refresh even when revision sync is not configured.
    revision_state = (
        remote_access.session_authorization_revision_state(config, record)
        if _record_carries_signed_revision(record)
        else "unsigned"
    )
    if revision_state == "not_configured":
        # A revision-signed snapshot proves the instance was
        # revision-synced when the snapshot was minted. Being unable to check
        # the watermark now — missing, unreadable, or unpaired local config —
        # is unavailability, not evidence that no sync ever applied, and must
        # not authorize delivery of protected output.
        revision_state = "unavailable"
    if revision_state == "unavailable" and allow_sync_retry:
        _retry_authorization_revision_sync(config)
        revision_state = remote_access.session_authorization_revision_state(config, record)
        if revision_state == "not_configured":
            revision_state = "unavailable"
    if revision_state == "current":
        return OwnerAuthorizationDecision(
            user_key=user_key,
            policy=policy,
            context=context,
            authorized=True,
            disposition=None,
            reason="signed authorization revision is current at delivery time",
        )
    disposition, reason = _REVISION_DISPOSITIONS.get(
        revision_state,
        (WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED, "unknown revision state"),
    )
    return OwnerAuthorizationDecision(
        user_key=user_key,
        policy=policy,
        context=context,
        authorized=False,
        disposition=disposition,
        reason=reason,
    )


def _record_carries_signed_revision(record: Mapping[str, Any]) -> bool:
    value = record.get("vibe_instance_authorization_revision")
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _resolve_owner_authorization_decisions(
    metadata: dict[str, Any],
    *,
    allow_sync_retry: bool = True,
) -> dict[str, OwnerAuthorizationDecision]:
    """Resolve per-owner notification authorization from persisted records.

    The bounded watermark refresh is shared by the whole owner set: one merged
    prompt with several recipients performs at most one synchronous
    sync request per delivery, never one request timeout per owner.
    """

    raw_contexts = metadata.get(WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA)
    if not isinstance(raw_contexts, list):
        return {}
    records: list[tuple[str, dict[str, Any]]] = []
    seen_user_keys: set[str] = set()
    for raw_context in raw_contexts:
        if not isinstance(raw_context, dict):
            continue
        user_key = raw_context.get("user_key")
        if not isinstance(user_key, str) or not user_key.startswith("remote:"):
            continue
        if user_key in seen_user_keys:
            continue
        seen_user_keys.add(user_key)
        records.append((user_key, raw_context))
    if not records:
        return {}
    config, config_load_failed = _load_notification_config()
    snapshot_ready, snapshot_kind, _snapshot_generation = (
        _binding_snapshot(config) if config is not None else (False, "", 0)
    )
    if (
        allow_sync_retry
        and not config_load_failed
        and any(
            _requires_revision_check(
                _notification_policy_for_record(config, record, snapshot_kind=snapshot_kind),
                context_from_session_payload(record),
            )
            for _user_key, record in records
        )
    ):
        from vibe import remote_access

        if config is None or remote_access.current_authorization_revision(config) is None:
            _retry_authorization_revision_sync(config)
            config, config_load_failed = _load_notification_config()
    return {
        user_key: _evaluate_record_authorization(
            config,
            user_key,
            record,
            config_load_failed=config_load_failed,
            allow_sync_retry=False,
        )
        for user_key, record in records
    }


def _stored_delivery_dispositions() -> list[dict[str, Any]] | None:
    """Read the durable disposition ring from ``state_meta``.

    Normal delivery runs in the controller process while the Web Push
    test/status surface runs in the UI process, so the ring is persisted in
    SQLite rather than kept only in memory. Returns ``None`` when storage is
    unavailable so callers can fall back to the process-local deque.
    """

    try:
        from core.chat_discovery import get_state_meta

        stored = get_state_meta(_DELIVERY_DISPOSITIONS_STATE_KEY)
    except Exception:
        logger.debug("web push: could not read stored delivery dispositions", exc_info=True)
        return None
    return stored if isinstance(stored, list) else []


def _store_delivery_dispositions(entries: list[dict[str, Any]]) -> None:
    try:
        from core.chat_discovery import set_state_meta

        set_state_meta(_DELIVERY_DISPOSITIONS_STATE_KEY, entries[-_RECENT_DELIVERY_DISPOSITIONS.maxlen :])
    except Exception:
        logger.debug("web push: could not store delivery dispositions", exc_info=True)


def recent_delivery_dispositions(
    user_key: str | None = None,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return recent delivery dispositions, newest first.

    ``user_key`` scopes the report to attempts that considered that owner, so
    the test/status surface explains only the calling owner's deliveries.
    Reads the durable ``state_meta`` ring so deliveries recorded by the
    controller process are visible to the UI-process status surface.
    """

    stored = _stored_delivery_dispositions()
    if stored is None:
        with _RECENT_DELIVERY_LOCK:
            stored = list(_RECENT_DELIVERY_DISPOSITIONS)
    scoped: list[dict[str, Any]] = []
    for entry in stored:
        owners = entry.get("owners", {})
        if user_key is None:
            scoped.append(entry)
        elif user_key in owners:
            # One owner's diagnostics must not disclose the other merged
            # recipients or their authorization reasons.
            scoped.append({**entry, "owners": {user_key: owners[user_key]}})
    return list(reversed(scoped[-limit:]))


def recent_badge_dispositions(*, limit: int = 20) -> list[dict[str, Any]]:
    """Return recent badge reconciliation outcomes without owner or endpoint data."""

    try:
        from core.chat_discovery import get_state_meta

        stored = get_state_meta(_BADGE_DISPOSITIONS_STATE_KEY)
    except Exception:
        logger.debug("web push badge: could not read stored dispositions", exc_info=True)
        stored = None
    if not isinstance(stored, list):
        with _RECENT_BADGE_LOCK:
            stored = list(_RECENT_BADGE_DISPOSITIONS)
    return list(reversed(stored[-limit:]))


def _record_badge_disposition(
    *,
    user_key: str,
    badge: int | None,
    disposition: str,
    native_subscriptions: int,
    sent: int = 0,
    suppressed: int = 0,
    failed: int = 0,
    reason: str | None = None,
) -> None:
    entry: dict[str, Any] = {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "owner_ref": hashlib.sha256(user_key.encode("utf-8")).hexdigest()[:12],
        "owner_kind": "remote" if user_key.startswith("remote:") else "local",
        "badge": badge,
        "disposition": disposition,
        "native_subscriptions": native_subscriptions,
        "sent": sent,
        "suppressed": suppressed,
        "failed": failed,
    }
    if reason:
        entry["reason"] = reason
    with _RECENT_BADGE_LOCK:
        if not _RECENT_BADGE_DISPOSITIONS:
            try:
                from core.chat_discovery import get_state_meta

                stored = get_state_meta(_BADGE_DISPOSITIONS_STATE_KEY)
            except Exception:
                stored = None
            if isinstance(stored, list):
                _RECENT_BADGE_DISPOSITIONS.extend(
                    stored[-_RECENT_BADGE_DISPOSITIONS.maxlen :]
                )
        _RECENT_BADGE_DISPOSITIONS.append(entry)
        entries = list(_RECENT_BADGE_DISPOSITIONS)
        try:
            from core.chat_discovery import set_state_meta

            set_state_meta(_BADGE_DISPOSITIONS_STATE_KEY, entries)
        except Exception:
            logger.debug("web push badge: could not store disposition", exc_info=True)
    logger.info(
        "web push badge: disposition=%s badge=%s native=%s sent=%s suppressed=%s failed=%s",
        disposition,
        badge,
        native_subscriptions,
        sent,
        suppressed,
        failed,
    )


def evaluate_delivery_authorization_for_context(
    user_key: str,
    context: AuthorizationContext | None,
) -> dict[str, Any]:
    """Explain whether normal delivery would currently reach one owner.

    Shared by the Web Push test/status surface so a successful test send can
    be compared against the authorization gates only the normal path applies.
    Read-only: it never retries the revision sync and never delivers anything.
    """

    if user_key == "local":
        return {
            "user_key": user_key,
            "policy": "local",
            "authorized": True,
            "disposition": None,
            "reason": "local install namespace; no remote authorization gates apply",
        }
    record = web_push_authorization_context_record(user_key, context)
    if record is None or context is None:
        return {
            "user_key": user_key,
            "policy": "unknown",
            "authorized": False,
            "disposition": WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED,
            "reason": "no usable authorization snapshot for this owner",
        }
    config, config_load_failed = _load_notification_config()
    decision = _evaluate_record_authorization(
        config,
        user_key,
        record,
        config_load_failed=config_load_failed,
        allow_sync_retry=False,
    )
    evaluation: dict[str, Any] = {
        "user_key": user_key,
        "policy": decision.policy,
        "authorized": decision.authorized,
        "disposition": decision.disposition,
        "reason": decision.reason,
    }
    if config is not None and _requires_revision_check(decision.policy, context):
        from vibe import remote_access

        evaluation["revision_state"] = remote_access.session_authorization_revision_state(
            config,
            record,
        )
    return evaluation


def _new_delivery_attempt(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "message_id": payload.get("message_id"),
        "session_id": payload.get("session_id"),
        "owners": {},
        "disposition": None,
    }


def _finish_delivery_attempt(attempt: dict[str, Any], disposition: str) -> None:
    attempt["disposition"] = disposition
    # The deque snapshot and the durable `state_meta` write stay inside one
    # lock-held critical section: two concurrent delivery threads could
    # otherwise let the older snapshot overwrite the newer persisted entry.
    # The deque is hydrated from the persisted ring first so a process restart
    # (empty deque, stored history intact) appends instead of truncating.
    with _RECENT_DELIVERY_LOCK:
        if not _RECENT_DELIVERY_DISPOSITIONS:
            stored = _stored_delivery_dispositions()
            if stored:
                _RECENT_DELIVERY_DISPOSITIONS.extend(
                    stored[-_RECENT_DELIVERY_DISPOSITIONS.maxlen :]
                )
        _RECENT_DELIVERY_DISPOSITIONS.append(attempt)
        entries = list(_RECENT_DELIVERY_DISPOSITIONS)
        _store_delivery_dispositions(entries)


def _is_notifiable_message(message_type: Any, metadata: Any = None) -> bool:
    normalized_type = str(message_type or "").strip()
    spec = spec_for(normalized_type)
    return bool(
        spec["webPush"]
        or (
            isinstance(metadata, dict)
            and metadata.get("event") in spec["webPushWhenEvents"]
        )
    )


def _parse_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def maybe_notify_inbox_message(message: dict[str, Any] | None, inbox_row: dict[str, Any] | None) -> bool:
    """Schedule Web Push for a newly persisted inbox-visible Workbench message.

    Called after the message row and inbox row exist in the same durable write
    path. Sending happens on a background thread with its own SQLite connection
    so a slow push service never blocks message persistence or SSE fan-out.

    True means handed over. False is final ineligibility, not a retry hint:
    the quota drain closes its debt on either return. Transient failures must
    raise so that the caller can keep the hand-over pending.
    """

    if not message or not inbox_row:
        return False
    if message.get("platform") != "avibe":
        return False
    if message.get("author") != "agent":
        return False
    if not _is_notifiable_message(message.get("type"), message.get("metadata")):
        return False

    # ``session_id`` used to be a hard requirement, which made this the LAST rung of
    # the failure-notification ladder to be empty rather than the one that always
    # resolves. A definition created from a plain CLI invocation has no caller
    # provenance at all (``_session_creation_metadata_from_caller`` returns ``{}``
    # for a ``None`` caller), so it has no channel to fall back to and no user to DM;
    # an unscoped ``create_per_run`` definition can have no delivery key either. For
    # such a definition every earlier rung is empty, and a notice with nowhere to go
    # is a notice that is never written — for exactly the runs nobody is watching.
    #
    # A workspace-addressed notice needs no session because it is addressed to the
    # workspace. Where a session IS named the deep link still points at it.
    threading.Thread(target=_send_to_enabled_subscriptions, args=(_inbox_payload(message, inbox_row),), daemon=True).start()
    return True  # Handed over, not a device receipt.


_changed_lock = threading.Lock()
#: The one wait each changed message is in. Whoever wakes and finds another one here has nothing left to do.
_changed_waiting: dict[tuple[str, str], object] = {}
#: How often each of them became unread again. What waits to ring for an earlier time, the first one too, rings no more.
_unread_again: dict[str, int] = {}


def ring_again(engine: Any, session_id: str, message_id: str) -> None:
    """A message that was read says something else now. It has the wait of every message (``_send_to_enabled_subscriptions``);
    who reads it meanwhile has it where it stood. Else it goes to the end and rings. A restart in between leaves it unread
    in its place."""
    with _changed_lock:
        _unread_again[message_id] = _unread_again.get(message_id, 0) + 1
    _wait_changed(_ring_again, engine, session_id, message_id)


def new_words(engine: Any, session_id: str, message_id: str) -> None:
    """An unread message says something else: a notification that shows it takes the new words, without a sound.
    After the wait of the first, so it never overtakes it. The words are read when it goes out, so one is enough for
    several changes, and none is needed while it waits to ring."""
    _wait_changed(_new_words, engine, session_id, message_id, unless_one_waits=True)


def _wait_changed(then: Any, engine: Any, session_id: str, message_id: str, *, unless_one_waits: bool = False) -> None:
    mine = object()
    with _changed_lock:
        if unless_one_waits and (session_id, message_id) in _changed_waiting:
            return
        _changed_waiting[session_id, message_id] = mine

    def over() -> bool:
        with _changed_lock:
            if _changed_waiting.get((session_id, message_id)) is not mine:
                return False
            del _changed_waiting[session_id, message_id]
            return True

    threading.Thread(target=then, args=(engine, session_id, message_id, over), name="changed-message", daemon=True).start()


def _ring_again(engine: Any, session_id: str, message_id: str, over: Any) -> None:
    from core import revision_events
    from storage.agent_session_rows import reserve_write_lock
    from storage.background_turn_runs import run_update_event_transaction
    from storage.message_revisions import move_down

    time.sleep(max(0.0, WEB_PUSH_NOTIFICATION_DELAY_SECONDS))
    # Before somebody who does not move just now it stays for a while: it does not jump away under his eyes.
    time.sleep(_left_on_screen(engine, session_id, message_id))
    if not over():
        return
    try:
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            if not move_down(conn, session_id, message_id):
                return
            revision_events.defer(conn, session_id, message_id)
        with engine.connect() as conn:
            message = messages_service.get_message(conn, message_id, session_id=session_id)
            card = messages_service.get_inbox_session(conn, session_id)
    except Exception:
        logger.exception("web push: a changed message could not be moved")
        return
    if message and card:
        _send_to_enabled_subscriptions(_inbox_payload(message, card), delay=0.0, before_him=False)


def _new_words(engine: Any, session_id: str, message_id: str, over: Any) -> None:
    time.sleep(max(0.0, WEB_PUSH_NOTIFICATION_DELAY_SECONDS))
    if not over():
        return
    try:
        with engine.connect() as conn:
            message = messages_service.get_message(conn, message_id, session_id=session_id)
            card = messages_service.get_inbox_session(conn, session_id)
    except Exception:
        logger.exception("web push: new words for a notification could not be read")
        return
    if message and card:
        _send_to_enabled_subscriptions({**_inbox_payload(message, card), "quiet": True}, delay=0.0)


def _is_newest(conn: Any, session_id: Any, message_id: Any) -> bool:
    order = messages_service.transcript_order_value()
    return conn.execute(
        select(messages.c.id).where(messages.c.session_id == session_id, messages.c.platform == "avibe",
                                    messages.c.author == "agent", messages.c.type.in_(_NOTIFIABLE_TYPES))
        .order_by(order.desc(), messages.c.id.desc()).limit(1)).scalar() == message_id


def _inbox_payload(message: dict[str, Any], inbox_row: dict[str, Any]) -> dict[str, Any]:
    # ``badge_count`` is computed per subscription owner at send time, not from
    # this one session's unread count. That keeps it current after the debounce
    # delay and aligned with the recipient's Project-filtered Inbox.
    session_id = message.get("session_id")
    return {
        "title": inbox_row.get("title") or inbox_row.get("project_name") or "avibe",
        "body": (message.get("text") or inbox_row.get("preview_text") or "").strip()[:240],
        "url": _contact_request_url(message) or _notification_url(session_id, message.get("id")),
        "tag": f"session:{session_id}" if session_id else "harness:failure",
        "message_id": message.get("id"),
        "session_id": session_id,
    }


def _contact_request_url(message: dict[str, Any]) -> str | None:
    """What is for the owner alone: the tap opens that very question. ``msg`` says which message has been read by it. Where the notice counts several
    it opens where they all stand."""

    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else _parse_metadata(message.get("metadata_json"))
    if message.get("type") != "notify" or metadata.get("event") != "contact_request":
        return None
    query = {"ask": metadata["contact_request"]} if metadata.get("contact_request") else {}
    return "/contacts?" + urllib.parse.urlencode({**query, "msg": message.get("id")})


def _notification_url(session_id: Any, message_id: Any) -> str:
    """The page a tap opens: the chat at this message, marked as a notification.

    ``msg`` is ChatPage's deep-link anchor. ``from=notification`` sends a tap
    whose chat is gone or no longer readable to the Inbox instead of an error.
    """

    if not session_id:
        return "/harness"
    query = {"msg": message_id} if message_id else {}
    query["from"] = "notification"
    return f"/chat/{urllib.parse.quote(str(session_id), safe='')}?{urllib.parse.urlencode(query)}"


def _message_still_unread(conn: Any, message_id: str | None) -> bool:
    if not message_id:
        return False
    row = conn.execute(
        select(messages.c.type, messages.c.read_at, messages.c.metadata_json, messages.c.session_id)
        .where(messages.c.id == message_id)
        .where(messages.c.platform == "avibe")
        .where(messages.c.author == "agent")
        .where(messages.c.type.in_(_NOTIFIABLE_TYPES))
    ).first()
    if row is None:
        return False
    metadata = _parse_metadata(row[2])
    # A row that counts as unread is gated on it, like the Inbox counts it: a catalog unread
    # type, or a new workspace notice (messages_service.unread_message_predicates).
    from storage.quota_episode import UNREAD

    gated = row[0] in _UNREAD_GATED_TYPES or (
        row[0] == "notify" and metadata.get(UNREAD) is True
    ) or (
        row[0] == "notify"
        and row[3] == WORKSPACE_NOTICE_SESSION_ID
        and metadata.get(WORKSPACE_NOTICE_UNREAD_METADATA_KEY) is True
    )
    return bool(_is_notifiable_message(row[0], metadata) and (not gated or row[1] is None))


def _metadata_user_keys(metadata: dict[str, Any]) -> list[str]:
    keys: list[str] = []

    user_key = metadata.get(WEB_PUSH_USER_KEY_METADATA)
    if isinstance(user_key, str) and user_key.strip():
        keys.append(user_key.strip())

    user_keys = metadata.get(WEB_PUSH_USER_KEYS_METADATA)
    if isinstance(user_keys, list):
        keys.extend(key.strip() for key in user_keys if isinstance(key, str) and key.strip())

    return list(dict.fromkeys(keys))


def web_push_authorization_context_record(
    user_key: str,
    context: AuthorizationContext | None,
) -> dict[str, Any] | None:
    """Serialize the trusted remote claims needed to recheck Project access."""

    if (
        not user_key.startswith("remote:")
        or context is None
        or not context.is_remote
        or not context.subject
        or context.claims_issued_at is None
        or user_key != f"remote:{context.subject}"
    ):
        return None
    record: dict[str, Any] = {
        "user_key": user_key,
        "sub": context.subject,
        "vibe_instance_role": context.instance_role,
        "vibe_instance_access_source": context.instance_access_source,
        "vibe_instance_kind": context.instance_kind,
        "vibe_group_ids": sorted(context.group_ids),
        "claims_issued_at": context.claims_issued_at,
    }
    optional_claims = {
        "email": context.email,
        "vibe_instance_id": context.instance_id,
        "vibe_organization_id": context.organization_id,
        "vibe_organization_member_id": context.organization_member_id,
        "vibe_organization_role": context.organization_role,
        "vibe_membership_version": context.membership_version,
        "vibe_instance_authorization_revision": context.authorization_revision,
    }
    record.update({key: value for key, value in optional_claims.items() if value is not None})
    return record


def _metadata_authorization_contexts(metadata: dict[str, Any]) -> dict[str, AuthorizationContext]:
    return {
        user_key: decision.context
        for user_key, decision in _resolve_owner_authorization_decisions(metadata).items()
        if decision.authorized and decision.context is not None
    }


class _WorkspaceSkip(Exception):
    """A value-free reason, safe to persist even without an authenticated recipient."""


def _workspace_principal(route: dict[str, Any]) -> tuple[Any, str]:
    """One live issuer read per notice, without holding a connection or delivery lock."""
    from core.handlers.mobile_health import live_owner
    from vibe.network_position import BindingState, binding_state

    config, _ = _load_notification_config()
    state = binding_state(config)
    if state is BindingState.UNBOUND and (route.get('folder_alert') or route.get('failure') or route.get('auth_expired') or route.get('asks')):
        return config, "local"
    if not (route.get('folder_alert') or route.get('last_resort') or route.get('auth_expired') or route.get('asks')):
        raise _WorkspaceSkip("workspace_not_last_resort")
    if state is not BindingState.BOUND:
        raise _WorkspaceSkip("workspace_binding_unavailable")
    cloud = config.remote_access.vibe_cloud
    if not cloud.enabled:
        raise _WorkspaceSkip("workspace_remote_disabled")
    if not cloud.has_credential('session_secret'):
        raise _WorkspaceSkip("workspace_missing_binding")
    try:
        subject = live_owner(config)["owner_subject"]
    except Exception:
        raise _WorkspaceSkip("workspace_issuer_unavailable") from None
    if not subject:
        raise _WorkspaceSkip("workspace_owner_subject_missing")
    return config, f"remote:{subject}"


def _stored_remote_owner(conn, config, key: str) -> tuple[AuthorizationContext, str, int]:
    """Current local evidence only, never the subscription or a previous request."""
    from storage import device_registry, remote_access_authorization_service as grants
    from vibe import remote_access

    cloud = config.remote_access.vibe_cloud
    subject = key.removeprefix("remote:")
    binding = remote_access.device_binding(config)
    generation = grants.instance_binding_generation(
        instance_id=cloud.instance_id, instance_kind=cloud.instance_kind, conn=conn,
    )
    if generation is None or device_registry.binding_retired(conn, binding):
        raise _WorkspaceSkip("workspace_binding_not_current")
    account = grants.load_scoped_in_transaction(
        conn, instance_id=cloud.instance_id, subject=subject, scope_kind="instance", scope_ref=cloud.instance_id,
    )
    context = remote_access.accepted_link_account_context(config, account, binding_gate=True)
    if not context:
        raise _WorkspaceSkip("workspace_grant_unavailable")
    if not (context.is_remote and context.is_instance_owner
            and context.instance_access_source == "owner" and context.subject == subject):
        raise _WorkspaceSkip("workspace_not_owner")
    return context, binding, generation


def _stored_remote_personal_manager(conn, config, key: str) -> AuthorizationContext:
    """Verify a current Personal-instance manager (Owner or Member) from local grant state."""
    from storage import device_registry, remote_access_authorization_service as grants
    from vibe import remote_access
    from vibe.authorization import InstanceAuthorizationError, require_manager

    cloud = config.remote_access.vibe_cloud
    if cloud.instance_kind == "organization":
        raise _WorkspaceSkip("workspace_organization_no_mail")
    subject = key.removeprefix("remote:")
    binding = remote_access.device_binding(config)
    generation = grants.instance_binding_generation(
        instance_id=cloud.instance_id, instance_kind=cloud.instance_kind, conn=conn,
    )
    if generation is None or device_registry.binding_retired(conn, binding):
        raise _WorkspaceSkip("workspace_binding_not_current")
    account = grants.load_scoped_in_transaction(
        conn, instance_id=cloud.instance_id, subject=subject, scope_kind="instance", scope_ref=cloud.instance_id,
    )
    context = remote_access.accepted_link_account_context(config, account, binding_gate=True)
    if not context or not context.is_remote or context.subject != subject or context.instance_kind == "organization":
        raise _WorkspaceSkip("workspace_grant_unavailable")
    try:
        require_manager(context)
    except InstanceAuthorizationError:
        raise _WorkspaceSkip("workspace_not_manager") from None
    return context


def _workspace_owner_metadata(conn, principal) -> dict[str, Any]:
    """Only local reads, including after waiting for another delivery or the issuer."""
    from vibe.network_position import BindingState, binding_state

    config, key = principal
    latest, _ = _load_notification_config()
    state = binding_state(latest)
    if key == "local" and state is BindingState.UNBOUND:
        return {WEB_PUSH_USER_KEY_METADATA: key}
    cloud = config.remote_access.vibe_cloud
    if key == "local" or state is not BindingState.BOUND or latest.remote_access.vibe_cloud != cloud:
        raise _WorkspaceSkip("workspace_binding_changed")
    context, binding, generation = _stored_remote_owner(conn, config, key)
    record = web_push_authorization_context_record(key, context)
    if not record:
        raise _WorkspaceSkip("workspace_incomplete_grant")
    return {
        WEB_PUSH_USER_KEY_METADATA: key,
        WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA: [record],
        "binding": binding,
        "generation": generation,
    }


def _web_push_owner_metadata_for_message(
    conn: Any,
    message_id: str | None,
) -> tuple[str | None, dict[str, Any]]:
    """Resolve trusted browser-owner metadata for a Workbench agent message.

    New sessions do not write a Web Push owner field: that made future behavior
    depend on session creation time. For upgraded rows, still honor the legacy
    stored session owner, but only after checking newer trusted user-message
    metadata.

    Messages enter this ledger on acceptance, not submission. SQLite's rowid
    orders those inserts even when the wall clock steps backwards; timestamp-
    prefixed message IDs and transcript timestamps do not. Keep the result's
    rowid as an upper bound so a later prompt cannot steal its notification.
    """

    if not message_id:
        return None, {}
    insertion_order = literal_column("messages.rowid")
    agent_row = conn.execute(
        select(
            messages.c.session_id,
            insertion_order,
            messages.c.type,
            messages.c.metadata_json,
        )
        .where(messages.c.id == message_id)
        .where(messages.c.platform == "avibe")
        .where(messages.c.author == "agent")
        .where(messages.c.type.in_(_NOTIFIABLE_TYPES))
    ).first()
    if not agent_row or not agent_row[0] or not _is_notifiable_message(
        agent_row[2],
        _parse_metadata(agent_row[3]),
    ):
        return None, {}
    session_id, result_insertion_order = agent_row[0], agent_row[1]
    from storage.quota_episode import UNREAD

    meta = _parse_metadata(agent_row[3])
    if meta.get(UNREAD) and '_web_push_topic_input' in meta:
        # Only the original sender, never an earlier main-chat author, even if the input is gone.
        asked = meta['_web_push_topic_input']
        raw = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == asked,
                          messages.c.author == 'user', messages.c.platform == 'avibe'))
        if raw is None and asked:  # It never reached the partner, so its topic does not show it yet.
            waiting = conn.scalar(select(message_deliveries.c.snapshot_json).where(
                message_deliveries.c.id == TOPIC_INPUT + asked))
            raw = _parse_metadata(waiting).get('metadata_json')
        return session_id, _parse_metadata(raw)
    if session_id == WORKSPACE_NOTICE_SESSION_ID:
        # The last-resort routes supply a creator field even when its value is
        # empty. The general failure ladder also ends here but has no marker.
        metadata = _parse_metadata(agent_row[3])
        failure = agent_row[2] == "notify" and metadata.get("event") == "backend_failure"
        marked = metadata.get("replayed") is True and isinstance(metadata.get("workspace_creator_session_id"), str)
        auth_expired = agent_row[2] == "notify" and metadata.get("event") == "model_auth_expired"
        # A question about his Contacts: the owner's alone.
        asks = agent_row[2] == "notify" and metadata.get("event") == "contact_request"
        return session_id, {"failure": failure, "last_resort": failure and marked, "auth_expired": auth_expired, **({"asks": True} if asks else {})}

    user_rows = conn.execute(
        select(messages.c.metadata_json)
        .where(messages.c.session_id == session_id)
        .where(messages.c.platform == "avibe")
        .where(messages.c.author == "user")
        .where(messages.c.type == "user")
        .where(messages.c.id.not_like(TOPIC_INPUT + "%"))
        .where(messages.c.metadata_json.is_not(None))
        .where(
            or_(
                messages.c.metadata_json.contains(WEB_PUSH_USER_KEY_METADATA),
                messages.c.metadata_json.contains(WEB_PUSH_USER_KEYS_METADATA),
            )
        )
        .where(insertion_order < result_insertion_order)
        .order_by(insertion_order.desc())
    ).all()
    for user_row in user_rows:
        try:
            metadata = json.loads(user_row[0] or "{}") or {}
        except (TypeError, ValueError):
            continue
        if isinstance(metadata, dict) and _metadata_user_keys(metadata):
            return str(session_id), metadata

    session_metadata = conn.execute(
        select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == session_id)
    ).scalar_one_or_none()
    try:
        metadata = json.loads(session_metadata or "{}") or {}
    except (TypeError, ValueError):
        return str(session_id), {}
    return str(session_id), metadata if isinstance(metadata, dict) else {}


def _check_workspace_grant(engine, message_id, route, principal, metadata, subscription, expected_device) -> None:
    """Revalidate this grant; never reroute an in-flight payload."""
    with engine.connect() as conn:
        if not route.get('folder_alert') and _web_push_owner_metadata_for_message(conn, message_id) != (
            WORKSPACE_NOTICE_SESSION_ID, route,
        ):
            raise _WorkspaceSkip("workspace_route_changed")
        if _workspace_owner_metadata(conn, principal) != metadata:
            raise _WorkspaceSkip("workspace_grant_changed")
    key = subscription["user_key"]
    if key == "local":
        return  # may_dispatch checks the endpoint and keys just before I/O.
    # Even without a sync retry, binding bootstrap can need a writable connection.
    decision = _resolve_owner_authorization_decisions(metadata, allow_sync_retry=False).get(key)
    if not decision or not decision.authorized:
        raise _WorkspaceSkip("workspace_authorization_changed")
    with engine.connect() as conn:
        if not expected_device or linked_push_device(conn, subscription, metadata["binding"]) != expected_device:
            raise _WorkspaceSkip("workspace_device_changed")


def _web_push_user_keys_for_message(conn: Any, message_id: str | None) -> list[str]:
    """Resolve trusted browser owners for a Workbench agent message."""

    _session_id, metadata = _web_push_owner_metadata_for_message(conn, message_id)
    return _metadata_user_keys(metadata)


def _filter_project_authorized_user_keys(
    conn: Any,
    *,
    session_id: str | None,
    user_keys: list[str],
    contexts: dict[str, AuthorizationContext],
) -> list[str]:
    """Recheck delayed remote deliveries against the current Project policy."""

    user_keys = [
        user_key
        for user_key in user_keys
        if user_key == "local" or user_key in contexts
    ]
    if not session_id or not user_keys:
        return user_keys
    from storage import project_access_service

    scope_id = conn.execute(
        select(agent_sessions.c.scope_id).where(agent_sessions.c.id == session_id).limit(1)
    ).scalar_one_or_none()
    project_id = project_access_service.project_id_from_scope_id(scope_id)
    if project_id is None:
        return user_keys
    policy = project_access_service.get_project_policy(conn, project_id)
    if project_access_service.is_active_project(conn, project_id) and (
        policy is None or policy.get("mode") != "restricted"
    ):
        return user_keys

    authorized: list[str] = []
    for user_key in user_keys:
        if user_key == "local":
            authorized.append(user_key)
            continue
        context = contexts.get(user_key)
        if context is not None and project_access_service.role_allows(
            project_access_service.get_effective_session_role(conn, context, session_id),
            "viewer",
        ):
            authorized.append(user_key)
    return authorized


def _owners_hidden_from_session(
    conn: Any,
    *,
    session_id: str | None,
    user_keys: list[str],
    contexts: dict[str, AuthorizationContext],
) -> list[str]:
    """Subscription owners who cannot read this Bot conversation."""
    from storage.agent_session_rows import is_bot_session, is_partner_topic, visible_bot_session_agent_id

    if is_partner_topic(session_id):
        from storage.project_access_service import can_read_partner_topic
        from vibe.authorization import instance_owner_context
        return [key for key in user_keys if not can_read_partner_topic(
            conn, instance_owner_context() if key == 'local' else contexts.get(key))]

    if not session_id or not is_bot_session(conn, session_id):
        return []
    if visible_bot_session_agent_id(conn, session_id) is None:
        return list(user_keys)
    return [
        key for key in user_keys
        if key != "local" and (key not in contexts or not contexts[key].can_read_instance)
    ]


def _badge_count_for_user_key(
    conn: Any,
    *,
    user_key: str,
    contexts: dict[str, AuthorizationContext],
    preferences: dict[str, Any],
) -> int:
    """Count loud unreads with preferences fetched before checking out conn."""

    from core.notification_categories import current_bot_session_ids, split_unread_counts
    from core.notification_preferences import badge_total
    from core.bots import hidden_bot_session_ids

    hidden_session_ids = hidden_bot_session_ids(
        conn,
        None if user_key == "local" else contexts.get(user_key),
    )
    if user_key == "local":
        scope_ids = None
    else:
        context = contexts.get(user_key)
        if context is None:
            # Legacy remote messages predate persisted authorization claims. Keep
            # delivering eligible content, but never attach a machine-global count.
            return 0
        if context.can_manage_instance:
            scope_ids = None
        else:
            from storage import project_access_service

            scope_ids = [
                project_access_service.project_scope_id(project_id)
                for project_id in project_access_service.accessible_project_ids(conn, context)
            ]

    from storage.project_access_service import can_read_partner_topic
    from vibe.authorization import instance_owner_context
    per_session = messages_service.unread_counts_by_session(
        conn, topics=can_read_partner_topic(conn, instance_owner_context() if user_key == 'local' else contexts[user_key]),
        platform="avibe", include_marks=True,
        scope_ids=scope_ids,
        include_visible_bots=user_key == "local" or contexts[user_key].can_read_instance,
        hidden_session_ids=hidden_session_ids,
    )
    category_counts = split_unread_counts(
        per_session,
        bot_session_ids=current_bot_session_ids(conn),
    )
    return badge_total(category_counts, preferences, first_letters(conn, None if user_key == "local" else contexts[user_key]))


def first_letters(conn, context: AuthorizationContext | None) -> int:
    """How many of them stand in the Inbox. For human Personal managers; no context is this computer."""
    from core import mail_key_notices
    from vibe import mailboxes
    from vibe.authorization import instance_owner_context

    effective = instance_owner_context() if context is None else context
    return len(mail_key_notices.rows(conn)) if mailboxes.can_read_letters(effective) else 0


def _owner_delivery_lock(user_key: str):
    from config import paths
    from storage.lock import MigrationFileLock

    owner_hash = hashlib.sha256(user_key.encode("utf-8")).hexdigest()
    return MigrationFileLock(
        paths.get_state_dir()
        / "web_push"
        / "owner_delivery_locks"
        / f"{owner_hash}.lock",
        timeout_seconds=None,
    )


def _owner_badge_lock(user_key: str):
    """Serialize badge-relay reconciliations per owner without blocking ordinary pushes.

    Lock ordering: always acquire ``_owner_badge_lock`` before ``_owner_delivery_lock``.
    Ordinary pushes only ever acquire ``_owner_delivery_lock``.
    """
    from config import paths
    from storage.lock import MigrationFileLock

    owner_hash = hashlib.sha256(user_key.encode("utf-8")).hexdigest()
    return MigrationFileLock(
        paths.get_state_dir()
        / "web_push"
        / "owner_badge_locks"
        / f"{owner_hash}.lock",
        timeout_seconds=None,
    )


def _badge_retry_delay(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code not in {429, 503}:
        return None
    raw_retry_after = getattr(response, "headers", {}).get("retry-after")
    try:
        retry_after = float(raw_retry_after)
    except (TypeError, ValueError):
        retry_after = BADGE_RETRY_DEFAULT_SECONDS
    return min(
        BADGE_RETRY_MAX_SECONDS,
        max(BADGE_RECONCILIATION_DELAY_SECONDS, retry_after),
    )


def _other_owner_badges(reader: str) -> dict[str, AuthorizationContext | None]:
    from core.web_push import is_native_relay_subscription
    from storage.db import sqlite_engine_scope
    from vibe.network_position import BindingState, binding_state

    config, _ = _load_notification_config()
    if (not _paired_instance_id(config) or binding_state(config) is not BindingState.BOUND
            or not config.remote_access.vibe_cloud.has_credential("session_secret")):
        return {}
    targets: dict[str, AuthorizationContext | None] = {}
    with sqlite_engine_scope() as engine, engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        if reader != "local":
            if not reader.startswith("remote:"):
                return {}
            try:
                _stored_remote_owner(conn, config, reader)
            except _WorkspaceSkip:
                return {}
        keys = {sub["user_key"] for sub in web_push_service.list_enabled(conn) if is_native_relay_subscription(sub)}
        for key in keys - {reader}:
            if key == "local":
                targets[key] = None
            elif key.startswith("remote:"):
                try:
                    targets[key] = _stored_remote_owner(conn, config, key)[0]
                except _WorkspaceSkip:
                    continue
                except Exception:
                    logger.warning("web push badge: could not verify a remote owner")
    return targets


def _other_personal_manager_badges(reader: str) -> dict[str, AuthorizationContext | None]:
    """Other native-push Personal managers whose first-letter badge shares this Avibe's strangers list."""
    from core.web_push import is_native_relay_subscription
    from storage.db import sqlite_engine_scope
    from vibe.network_position import BindingState, binding_state

    config, _ = _load_notification_config()
    if (not _paired_instance_id(config) or binding_state(config) is not BindingState.BOUND
            or not config.remote_access.vibe_cloud.has_credential("session_secret")
            or config.remote_access.vibe_cloud.instance_kind == "organization"):
        return {}
    targets: dict[str, AuthorizationContext | None] = {}
    with sqlite_engine_scope() as engine, engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        if reader != "local":
            if not reader.startswith("remote:"):
                return {}
            try:
                _stored_remote_personal_manager(conn, config, reader)
            except _WorkspaceSkip:
                return {}
        keys = {sub["user_key"] for sub in web_push_service.list_enabled(conn) if is_native_relay_subscription(sub)}
        for key in keys - {reader}:
            if key == "local":
                targets[key] = None
            elif key.startswith("remote:"):
                try:
                    targets[key] = _stored_remote_personal_manager(conn, config, key)
                except _WorkspaceSkip:
                    continue
                except Exception:
                    logger.warning("web push badge: could not verify a remote personal manager")
    return targets


def schedule_badge_reconciliation(
    user_key: str,
    context: AuthorizationContext | None,
) -> None:
    """Coalesce owner badge changes and reconcile them off the request path."""
    _queue_badge_reconciliation(user_key, context, expand_owner=True)


def schedule_first_letter_badge_reconciliation(
    user_key: str,
    context: AuthorizationContext | None,
) -> None:
    """Reconcile shared first-letter badge counts across Personal managers (Owner and Members)."""
    _queue_badge_reconciliation(user_key, context, expand_owner=False, expand_mail_managers=True)


def _queue_badge_reconciliation(
    user_key: str,
    context: AuthorizationContext | None,
    *,
    expand_owner: bool,
    expand_mail_managers: bool = False,
) -> None:
    user_key = user_key.strip() if isinstance(user_key, str) else ""
    if not user_key:
        return
    start_worker = False
    with _BADGE_RECONCILIATION_LOCK:
        pending = _BADGE_RECONCILIATIONS.get(user_key)
        if pending is None:
            _BADGE_RECONCILIATIONS[user_key] = _PendingBadgeReconciliation(
                revision=1,
                context=context,
                expand_owner=expand_owner,
                expand_mail_managers=expand_mail_managers,
            )
            start_worker = True
        else:
            pending.revision += 1
            pending.context = context
            pending.expand_owner |= expand_owner
            pending.expand_mail_managers |= expand_mail_managers
            pending.retry_attempts = 0
            pending.delay_seconds = BADGE_RECONCILIATION_DELAY_SECONDS
            pending.wakeup.set()
    if not start_worker:
        return
    worker = threading.Thread(
        target=_badge_reconciliation_worker,
        args=(user_key,),
        daemon=True,
    )
    try:
        worker.start()
    except Exception:
        with _BADGE_RECONCILIATION_LOCK:
            _BADGE_RECONCILIATIONS.pop(user_key, None)
        logger.warning("web push badge: could not start reconciliation worker")


def _badge_reconciliation_worker(user_key: str) -> None:
    while True:
        with _BADGE_RECONCILIATION_LOCK:
            pending = _BADGE_RECONCILIATIONS.get(user_key)
            if pending is None:
                return
            revision = pending.revision
            delay = max(0.0, pending.delay_seconds)
            wakeup = pending.wakeup
            wakeup.clear()
        if delay and wakeup.wait(delay):
            continue
        with _BADGE_RECONCILIATION_LOCK:
            pending = _BADGE_RECONCILIATIONS.get(user_key)
            if pending is None:
                return
            if pending.revision != revision:
                continue
            context = pending.context
            # Consume only the coalesced read. A retry or a sibling wake must not bounce back.
            expand_owner = pending.expand_owner
            expand_mail_managers = pending.expand_mail_managers
            pending.expand_owner = False
            pending.expand_mail_managers = False
        if expand_owner:
            try:
                for key, owner in _other_owner_badges(user_key).items():
                    _queue_badge_reconciliation(key, owner, expand_owner=False)
            except Exception:
                logger.warning("web push badge: could not find other owner subscriptions")
        if expand_mail_managers:
            try:
                for key, manager in _other_personal_manager_badges(user_key).items():
                    _queue_badge_reconciliation(key, manager, expand_owner=False, expand_mail_managers=False)
            except Exception:
                logger.warning("web push badge: could not find other personal manager subscriptions")
        retry_after = None
        try:
            retry_after = _reconcile_badge_for_owner(user_key, context)
        except Exception:
            logger.exception("web push badge: owner reconciliation failed before delivery")
            _record_badge_disposition(
                user_key=user_key,
                badge=None,
                disposition=BADGE_DISPOSITION_FAILED,
                native_subscriptions=0,
                failed=1,
                reason="reconciliation_error",
            )
        with _BADGE_RECONCILIATION_LOCK:
            current = _BADGE_RECONCILIATIONS.get(user_key)
            if current is None:
                return
            if current.revision != revision:
                continue
            if (
                retry_after is not None
                and current.retry_attempts < BADGE_RETRY_MAX_ATTEMPTS
            ):
                current.retry_attempts += 1
                current.delay_seconds = retry_after
                continue
            del _BADGE_RECONCILIATIONS[user_key]
            return


def _badge_grant_current(user_key: str, context: AuthorizationContext | None) -> bool:
    from storage import remote_access_authorization_service as grants
    from vibe import remote_access

    config, _ = _load_notification_config()
    instance_id = _paired_instance_id(config)
    if context is None or not instance_id or context.instance_id != instance_id:
        return False
    account = grants.load_scoped(
        instance_id=instance_id, subject=user_key.removeprefix("remote:"),
        scope_kind="instance", scope_ref=instance_id,
    )
    if not config.remote_access.vibe_cloud.instance_kind:
        # Legacy pairings have no kind to project through the link-account
        # helper. Validate the scoped claims without a kind-specific bypass.
        if not account or account["authorization_state"] != "current" or account["claims"].get("vibe_instance_kind"):
            return False
        claims = remote_access._validated_authorization_claims(
            config, account, binding_gate=remote_access.binding_is_ready(config),
        )
        if claims is None:
            return False
        current = context_from_session_payload({**claims, "sub": account["subject"], "email": account["email"]})
    else:
        current = remote_access.accepted_link_account_context(config, account, binding_gate=True)
    return current is not None and replace(current, claims_issued_at=context.claims_issued_at) == context


def _reconcile_badge_for_owner(
    user_key: str,
    context: AuthorizationContext | None,
) -> float | None:
    from core.notification_preferences import get_notification_preferences
    from core.web_push import is_native_relay_subscription, send_badge_update
    from storage.db import sqlite_engine_scope

    if user_key != "local":
        authorization = evaluate_delivery_authorization_for_context(user_key, context)
        if not authorization.get("authorized"):
            _record_badge_disposition(
                user_key=user_key,
                badge=None,
                disposition=BADGE_DISPOSITION_FAILED,
                native_subscriptions=0,
                failed=1,
                reason=str(authorization.get("disposition") or "authorization_unavailable"),
            )
            return
    contexts = (
        {user_key: context}
        if user_key != "local" and context is not None
        else {}
    )
    retry_after: float | None = None
    max_passes = 3
    with _owner_badge_lock(user_key):
        for pass_index in range(max_passes):
            badge_drifted = False
            with sqlite_engine_scope() as engine:
                # Hold the owner delivery lock only for the local snapshot read
                # so an already-in-flight ordinary push finishes first, without
                # blocking subsequent ordinary pushes on slow relay network I/O.
                with _owner_delivery_lock(user_key), ExitStack() as snapshot:
                    preferences = get_notification_preferences(user_key)
                    conn = snapshot.enter_context(engine.connect())
                    badge_count = _badge_count_for_user_key(
                        conn,
                        user_key=user_key,
                        contexts=contexts,
                        preferences=preferences,
                    )
                    native_subscriptions = [
                        subscription
                        for subscription in web_push_service.list_enabled(
                            conn,
                            user_key=user_key,
                        )
                        if is_native_relay_subscription(subscription)
                    ]
                    deliveries = []
                    for subscription in native_subscriptions:
                        previous = web_push_service.get_last_successful_badge(conn, endpoint=subscription["endpoint"])
                        if previous != badge_count:
                            deliveries.append((subscription, previous))
                if not native_subscriptions:
                    if pass_index == 0:
                        _record_badge_disposition(
                            user_key=user_key,
                            badge=badge_count,
                            disposition=BADGE_DISPOSITION_NO_NATIVE_SUBSCRIPTION,
                            native_subscriptions=0,
                        )
                    return retry_after
                suppressed_count = len(native_subscriptions) - len(deliveries)
                if not deliveries:
                    if pass_index == 0:
                        _record_badge_disposition(
                            user_key=user_key,
                            badge=badge_count,
                            disposition=BADGE_DISPOSITION_SUPPRESSED_SAME,
                            native_subscriptions=len(native_subscriptions),
                            suppressed=suppressed_count,
                        )
                    return retry_after

                sent_count = 0
                failed_count = 0
                for subscription, previous in deliveries:
                    if not may_dispatch(engine, subscription):
                        continue
                    # Locks and previous endpoints can delay even the first pass.
                    if user_key != "local":
                        authorization = evaluate_delivery_authorization_for_context(user_key, context)
                        if not authorization.get("authorized") or not _badge_grant_current(user_key, context):
                            _record_badge_disposition(
                                user_key=user_key, badge=None, disposition=BADGE_DISPOSITION_FAILED,
                                native_subscriptions=len(native_subscriptions), sent=sent_count, failed=1,
                                reason=str(authorization.get("disposition") or "authorization_unavailable"),
                            )
                            return None
                    try:
                        send_badge_update(
                            subscription=subscription,
                            badge=badge_count,
                        )
                    except Exception as exc:
                        status_code = getattr(
                            getattr(exc, "response", None),
                            "status_code",
                            None,
                        )
                        with engine.begin() as conn:
                            web_push_service.mark_send_failure(
                                conn, subscription=subscription,
                                endpoint=subscription["endpoint"],
                                disable=status_code in {404, 410},
                            )
                        candidate_retry = _badge_retry_delay(exc)
                        if candidate_retry is not None:
                            retry_after = max(retry_after or 0.0, candidate_retry)
                        failed_count += 1
                        logger.warning(
                            "web push badge: relay request failed status=%s",
                            status_code,
                        )
                        continue
                    sent_count += 1
                    endpoint = subscription["endpoint"]
                    with _owner_delivery_lock(user_key):
                        with engine.begin() as conn:
                            conn.exec_driver_sql("BEGIN IMMEDIATE")
                            current = web_push_service.get_deliverable_by_endpoint(
                                conn, endpoint=endpoint, user_key=user_key,
                            )
                            if not current or any(current[k] != subscription[k] for k in (
                                "id", "auth", "p256dh", "_delivery_generation",
                            )):
                                continue
                            latest = web_push_service.get_last_successful_badge(conn, endpoint=endpoint)
                            if latest != badge_count and (
                                latest != previous or current["last_success_at"] != subscription["last_success_at"]
                            ):
                                # Completion order is unknown. Neither result is a safe
                                # suppression baseline, even if the live count repeats.
                                web_push_service._clear_last_successful_badges(conn, [endpoint])
                                badge_drifted = True
                                continue
                            web_push_service.mark_send_success(
                                conn, subscription=subscription, endpoint=endpoint, badge_count=badge_count,
                            )
                        try:
                            # Preferences use their own checkout. Finish the write and
                            # release each connection before taking the next one.
                            preferences = get_notification_preferences(user_key)
                            with engine.connect() as conn:
                                live_badge = _badge_count_for_user_key(
                                    conn, user_key=user_key, contexts=contexts, preferences=preferences,
                                )
                            if live_badge != badge_count:
                                badge_drifted = True
                        except Exception:
                            logger.exception("web push badge: local recount failed after delivery")
                disposition = (
                    BADGE_DISPOSITION_FAILED
                    if failed_count
                    else BADGE_DISPOSITION_SENT if sent_count else BADGE_DISPOSITION_NO_NATIVE_SUBSCRIPTION
                )
                _record_badge_disposition(
                    user_key=user_key,
                    badge=badge_count,
                    disposition=disposition,
                    native_subscriptions=len(native_subscriptions),
                    sent=sent_count,
                    suppressed=suppressed_count,
                    failed=failed_count,
                )
            if badge_drifted and retry_after is None:
                if pass_index + 1 < max_passes:
                    continue
                return BADGE_RECONCILIATION_DELAY_SECONDS
            return retry_after
    return retry_after


def _remote_access_enabled() -> bool:
    try:
        from core.services import settings as settings_service

        config = settings_service.load_config()
        cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
        return bool(cloud is not None and cloud.enabled)
    except Exception:
        logger.debug("web push: could not load remote access config", exc_info=True)
        return True


def _screen_key(session_id, message_id, owner, revision=None):
    """One hint for these very words: a changed message has its own time before him."""
    return 'screen:' + hashlib.sha256(json.dumps([session_id, message_id, owner, revision]).encode()).hexdigest()


def _revision_shown(conn, message_id):
    return conn.scalar(select(func.json_extract(messages.c.content_json, '$.revision')).where(messages.c.id == message_id))


def record_on_screen(conn, session_id: str, owner: str, ids: Any) -> None:
    """A cross-process hint, never a read or a request to send."""
    if not isinstance(ids, list) or not 0 < len(ids) <= 20 or not all(isinstance(i, str) for i in ids):
        return
    from storage.agent_session_rows import is_bot_session

    m, r = messages.c, runtime_records.c
    # Evaluate eligibility in the projection so only the supplied IDs drive the lookup.
    eligible = (m.session_id == session_id) & (m.platform == 'avibe') & or_(
        *messages_service.unread_message_predicates(
            session_id, only_session_is_bot=is_bot_session(conn, session_id)
        )
    )
    rows = conn.execute(select(m.id, eligible, func.json_extract(m.content_json, '$.revision')).where(m.id.in_(ids)))
    keys = [_screen_key(session_id, mid, who, revision) for mid, unread, revision in rows if unread for who in (owner, None)]
    if not keys:
        return
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    expiry = (now + timedelta(seconds=_ON_SCREEN_DELAY)).isoformat()
    expired = select(r.id).where(r.record_type == 'on_screen', r.scope_id.is_(None), r.expires_at < stamp).limit(40)
    conn.execute(runtime_records.delete().where(r.id.in_(expired)))
    conn.execute(runtime_records.insert().prefix_with('OR IGNORE').values([
        dict(id=k, record_type='on_screen', record_key=k, payload_json='{}', created_at=stamp,
             updated_at=stamp, expires_at=expiry) for k in keys]))


def _left_on_screen(engine, session_id, message_id) -> float:
    """How long it still counts as standing before somebody, whoever it is."""
    r = runtime_records.c
    try:
        with engine.connect() as conn:
            until = conn.scalar(select(r.expires_at).where(
                r.id == _screen_key(session_id, message_id, None, _revision_shown(conn, message_id))))
        return max(0.0, (datetime.fromisoformat(until) - datetime.now(timezone.utc)).total_seconds()) if until else 0.0
    except Exception:
        logger.warning('web push: screen hints unavailable')
        return 0.0


def _on_screen(conn, session_id, message_id, owners, cutoff):
    r = runtime_records.c
    try:
        revision = _revision_shown(conn, message_id)
        keys = {_screen_key(session_id, message_id, key, revision): key for key in owners}
        return {keys[k] for k in conn.scalars(select(r.id).where(
            r.id.in_(list(keys)), r.created_at <= cutoff, r.expires_at > datetime.now(timezone.utc).isoformat()))}
    except Exception:
        logger.warning('web push: screen hints unavailable')
        return set()


def push_first_letter(text, letter, pending) -> None:
    """The first letter of somebody nobody here knows, to the owner alone. It is no message in any chat. ``letter``: a tap opens it; None: the page
    where they all lie. ``pending``: he has not seen it meanwhile."""
    url = "/contacts?" + urllib.parse.urlencode({"view": "mail", "tab": "strangers", **({"open": letter, "from": "inbox"} if letter else {})})  # Back leads to the row's place.
    payload = dict(title="Avibe", body=text, tag=f"letter:{letter or 'first'}", url=url, session_id=WORKSPACE_NOTICE_SESSION_ID)
    threading.Thread(target=_send_to_enabled_subscriptions, args=(payload, pending), daemon=True).start()


def push_new_device(title, body, device, pending, *, but: str | None = None) -> bool | None:
    """A device signed in for the first time: to the owner alone, and in no chat. A tap opens the list of devices. ``but``: not to this one."""
    payload = dict(title=title, body=body, tag=f"new-device:{device}", url="/settings/remote-access", session_id=WORKSPACE_NOTICE_SESSION_ID)
    return _send_to_enabled_subscriptions(payload, pending, but=but)


def push_folder_alert(text, pending):
    # Controller only. Never place folder names in the shared Inbox or its history.
    payload = dict(title="Avibe", body=text, tag="folders", url="/", session_id=WORKSPACE_NOTICE_SESSION_ID)
    return _send_to_enabled_subscriptions(payload, pending)


def _send_to_enabled_subscriptions(payload: dict[str, Any], folder_pending=None, *, delay: float | None = None,
                                   before_him: bool = True, but: str | None = None) -> bool | None:
    """``before_him``: one that stands before somebody waits for him first. A message that moved has had that wait."""
    delay = max(0.0, WEB_PUSH_NOTIFICATION_DELAY_SECONDS if delay is None else delay)
    deadline = time.monotonic() + _ON_SCREEN_DELAY
    cutoff = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat() if before_him else ""  # No hint is as old.
    deferred: set[str] = set()
    time_unread = _unread_again.get(str(payload.get("message_id")), 0)
    if delay:
        time.sleep(delay)

    attempt = _new_delivery_attempt(payload) | ({"but": but} if but else {})
    try:
        _deliver_inbox_push(payload, attempt, deferred, cutoff, folder_pending, time_unread)
    except Exception as exc:
        if attempt["session_id"] != WORKSPACE_NOTICE_SESSION_ID:
            raise
        reason = str(exc) if isinstance(exc, _WorkspaceSkip) else "workspace_lookup_failed"
        _record_workspace_skip(attempt, reason)
        _finish_delivery_attempt(attempt, WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED)
    finally:
        # No connection or owner lock across the wait. Recheck all delivery gates.
        if deferred:
            time.sleep(max(0.0, deadline - time.monotonic()))
            _deliver_inbox_push(payload, _new_delivery_attempt(payload), deferred, None, None, time_unread)
    if attempt['disposition'] in (WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION, WEB_PUSH_DISPOSITION_MUTED) or (
        attempt['disposition'] == WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED
        and attempt.get('reason') == 'workspace_device_unlinked'
    ):
        return None
    return attempt["disposition"] == WEB_PUSH_DISPOSITION_SENT


def _record_workspace_skip(attempt, reason):
    logger.info("web push: notification for message %s skipped: %s", attempt["message_id"], reason)
    attempt["reason"] = reason
    for entry in attempt["owners"].values():
        entry.update(disposition=WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED, reason=reason)


def _deliver_inbox_push(payload, attempt, deferred, cutoff, folder_pending=None, time_unread=0):
    disposition = _try_inbox_push(payload, attempt, deferred, cutoff, folder_pending, time_unread)
    # The disposition ring uses the same pool. Unwind all selection and delivery
    # contexts first. Deferred or quiet no-ops deliberately leave no entry.
    if disposition is not None:
        _finish_delivery_attempt(attempt, disposition)


def _try_inbox_push(payload, attempt, deferred, cutoff, folder_pending, time_unread) -> str | None:
    from config.json_time import utc_now_iso_z
    from core.web_push import is_native_relay_subscription, send_web_push, takes_quiet_words
    from storage.models import web_push_subscriptions
    from storage.db import sqlite_engine_scope

    message_id = payload.get("message_id")

    def outstanding() -> bool:
        # First-letter notifications check the Inbox on their own connection.
        if folder_pending is not None:
            return folder_pending()
        with engine.connect() as conn:
            return _unread_again.get(str(message_id), 0) == time_unread and _message_still_unread(conn, message_id)

    with sqlite_engine_scope() as engine:
        if folder_pending is not None:
            session_id = WORKSPACE_NOTICE_SESSION_ID
            owner_metadata = dict(folder_alert=True)
        else:
            with engine.connect() as conn:
                session_id, owner_metadata = _web_push_owner_metadata_for_message(conn, message_id)
        if cutoff is None and session_id != payload.get('session_id'):
            return None
        workspace = session_id == WORKSPACE_NOTICE_SESSION_ID
        if workspace:
            attempt["session_id"] = session_id
            if not outstanding():
                return WEB_PUSH_DISPOSITION_SUPPRESSED_READ
            route = owner_metadata
            principal = _workspace_principal(route)
            # One issuer answer per notice, not a grant that can be reused
            # indefinitely as earlier endpoints stall. Local has no issuer.
            issuer_deadline = time.monotonic() + 15.0 if principal[1] != "local" else None
            with engine.connect() as conn:
                owner_metadata = _workspace_owner_metadata(conn, principal)

        def _suppressed_read() -> str:
            # Attribute the suppression to the resolved owners so the
            # scoped status surface can still explain this outcome.
            logger.debug("web push: skip notification for message already read or missing")
            for user_key in deferred if cutoff is None else _metadata_user_keys(owner_metadata):
                attempt["owners"][user_key] = {
                    "policy": "local" if user_key == "local" else "unknown",
                    "disposition": WEB_PUSH_DISPOSITION_SUPPRESSED_READ,
                    "reason": "message was read or missing before the delivery delay elapsed",
                }
            return WEB_PUSH_DISPOSITION_SUPPRESSED_READ

        if not outstanding():
            return _suppressed_read()
        # Authorization can write binding state and wait for a bounded sync.
        # A message opened meanwhile must not still notify.
        decisions = _resolve_owner_authorization_decisions(owner_metadata)
        if not outstanding():
            return _suppressed_read()
        with engine.connect() as conn:
            user_keys = _metadata_user_keys(owner_metadata)
            for user_key in user_keys:
                decision = decisions.get(user_key)
                if user_key == "local":
                    attempt["owners"][user_key] = {
                        "policy": "local",
                        "disposition": None,
                        "reason": "local install namespace; no remote authorization gates apply",
                    }
                    continue
                if decision is None:
                    attempt["owners"][user_key] = {
                        "policy": "unknown",
                        "disposition": WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED,
                        "reason": "no persisted authorization snapshot for this owner",
                    }
                else:
                    attempt["owners"][user_key] = {
                        "policy": decision.policy,
                        "disposition": decision.disposition,
                        "reason": decision.reason,
                    }
                if decision is not None and not decision.authorized:
                    logger.warning(
                        "web push: skipping owner %s under %s policy: %s",
                        user_key,
                        decision.policy,
                        decision.reason,
                    )
            contexts = {
                user_key: decision.context
                for user_key, decision in decisions.items()
                if decision.authorized and decision.context is not None
            }
            authorized_keys = [
                user_key
                for user_key in user_keys
                if user_key == "local"
                or (decisions.get(user_key) is not None and decisions[user_key].authorized)
            ]
            project_authorized_keys = _filter_project_authorized_user_keys(
                conn,
                session_id=session_id,
                user_keys=authorized_keys,
                contexts=contexts,
            )
            for user_key in authorized_keys:
                if user_key not in project_authorized_keys:
                    attempt["owners"][user_key] = {
                        "policy": attempt["owners"].get(user_key, {}).get("policy") or "unknown",
                        "disposition": WEB_PUSH_DISPOSITION_REVOKED,
                        "reason": "current Project access policy no longer includes this owner",
                    }
                    logger.warning(
                        "web push: skipping owner %s: current Project access policy excludes it",
                        user_key,
                    )
            authorized_keys = project_authorized_keys
            if not workspace and not authorized_keys and not _remote_access_enabled():
                authorized_keys = ["local"] if web_push_service.has_enabled_user_key(conn, user_key="local") else []
            if authorized_keys == ["local"] and "local" not in attempt["owners"]:
                attempt["owners"]["local"] = {
                    "policy": "local",
                    "disposition": None,
                    "reason": "local fallback with remote access disabled",
                }

            # A Session hidden from an owner is not a muted category for them: it is not
            # in their Inbox at all, so nothing about it may reach their devices.
            hidden_keys = _owners_hidden_from_session(
                conn,
                session_id=session_id,
                user_keys=authorized_keys,
                contexts=contexts,
            )
            for user_key in hidden_keys:
                attempt["owners"][user_key] = {
                    "policy": attempt["owners"].get(user_key, {}).get("policy") or (
                        "local" if user_key == "local" else "unknown"
                    ),
                    "disposition": WEB_PUSH_DISPOSITION_HIDDEN,
                    "reason": "the Session is hidden from this owner's Inbox",
                }
                logger.info("web push: skipping owner %s: the Session is hidden from them", user_key)
            authorized_keys = [user_key for user_key in authorized_keys if user_key not in hidden_keys]

            from core.notification_categories import category_for_session_id, current_bot_session_ids
            from core.notification_preferences import category_is_loud, get_notification_preferences

            notification_category = category_for_session_id(
                session_id,
                bot_session_ids=current_bot_session_ids(conn),
            )
            payload.setdefault("category", notification_category)

        # Preferences use the same pool. Return the selection connection before
        # reading them, and do the same for each endpoint's fresh badge below.
        owner_preferences = {key: get_notification_preferences(key) for key in authorized_keys}
        with engine.connect() as conn:
            loud_authorized_keys: list[str] = []
            for user_key in authorized_keys:
                if category_is_loud(owner_preferences[user_key], notification_category):
                    loud_authorized_keys.append(user_key)
                    continue
                attempt["owners"][user_key] = {
                    "policy": attempt["owners"].get(user_key, {}).get("policy") or (
                        "local" if user_key == "local" else "unknown"
                    ),
                    "disposition": WEB_PUSH_DISPOSITION_MUTED,
                    "reason": f"{notification_category} notifications are muted for this account",
                }
                logger.info(
                    "web push: skipping owner %s: %s notifications are muted",
                    user_key,
                    notification_category,
                )
            authorized_keys = loud_authorized_keys
            if cutoff is not None and not workspace and authorized_keys:
                deferred.update(_on_screen(conn, session_id, payload.get('message_id'), authorized_keys, cutoff))
            if deferred:
                # Partition only after authorization, including any local fallback.
                owners = attempt['owners']
                keep = owners.keys() - deferred if cutoff is not None else owners.keys() & deferred
                if not keep:
                    return None
                attempt['owners'] = {key: owners[key] for key in keep}
                authorized_keys = [key for key in authorized_keys if key in keep]
            if not authorized_keys:
                disposition = next(
                    (
                        owner["disposition"]
                        for owner in attempt["owners"].values()
                        if owner.get("disposition")
                    ),
                    WEB_PUSH_DISPOSITION_NO_OWNER,
                )
                logger.info(
                    "web push: notification for message %s skipped: %s",
                    payload.get("message_id"),
                    disposition,
                )
                return disposition
            deliveries = []
            linked_devices = {}
            seen_endpoints: set[str] = set()
            quiet = bool(payload.get("quiet"))
            newest = quiet and _is_newest(conn, session_id, payload.get("message_id"))
            for user_key in authorized_keys:
                for subscription in web_push_service.list_enabled(conn, user_key=user_key):
                    endpoint = subscription.get("endpoint")
                    if not isinstance(endpoint, str) or endpoint in seen_endpoints:
                        continue
                    if quiet and not takes_quiet_words(subscription, newest):
                        continue
                    if workspace and user_key != "local":
                        try:
                            device = linked_push_device(conn, subscription, owner_metadata["binding"])
                        except Exception:
                            _record_workspace_skip(attempt, "workspace_link_lookup_failed")
                            continue
                        if not device:
                            _record_workspace_skip(attempt, "workspace_device_unlinked")
                            continue
                        if device == attempt.get("but"):
                            continue
                        linked_devices[endpoint] = device
                    seen_endpoints.add(endpoint)
                    deliveries.append((subscription, user_key))
        if not deliveries:
            if quiet:
                return None  # The one that rang stands in the record.
            _mark_owners_without_delivery(attempt, [])
            if workspace and attempt.get("reason"):
                return WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED
            logger.info(
                "web push: notification for message %s skipped: no enabled subscription",
                payload.get("message_id"),
            )
            return WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION
        sent_count = 0
        failed_count = 0
        suppressed_read_count = 0
        owner_sent_counts: dict[str, int] = {}
        owner_failed_counts: dict[str, int] = {}
        owner_suppressed_read_counts: dict[str, int] = {}
        for subscription, delivery_owner in deliveries:
            with ExitStack() as delivery:
                if not workspace:
                    delivery.enter_context(_owner_delivery_lock(delivery_owner))
                preferences = get_notification_preferences(delivery_owner)
                if not outstanding():
                    suppressed_read_count += 1
                    owner_suppressed_read_counts[delivery_owner] = (
                        owner_suppressed_read_counts.get(delivery_owner, 0) + 1
                    )
                    continue
                with engine.connect() as conn:
                    badge_count = _badge_count_for_user_key(
                        conn,
                        user_key=delivery_owner,
                        contexts=contexts,
                        preferences=preferences,
                    )
                    # Read the full stored body when a message_id is present so
                    # mentions near the 240-char cutoff resolve cleanly before
                    # truncation, without adding private fields to ``payload``.
                    raw_body: str | None = None
                    if payload.get("message_id"):
                        stored = conn.execute(
                            select(messages.c.content_text, messages.c.type, messages.c.session_id, messages.c.metadata_json)
                            .where(messages.c.id == payload["message_id"])
                        ).first()
                        if stored:
                            raw_body = stored.content_text
                            if stored.type == "notify" and stored.session_id:
                                # The notice may predate settlement. Recheck after the
                                # debounce, without scheduling another push on update.
                                from storage import quota_notices

                                raw_body = quota_notices.push_text(
                                    conn, stored.session_id, payload["message_id"], stored.metadata_json
                                ) or raw_body
                    if not isinstance(raw_body, str) or not raw_body.strip():
                        raw_body = str(payload.get("body") or "")
                    from core.mention_resolution import render_plain_mentions_in_conn
                    from vibe.authorization import instance_owner_context

                    resolved_body = render_plain_mentions_in_conn(
                        conn,
                        raw_body.strip(),
                        include_bare_sessions=True,
                        authorization_context=instance_owner_context() if delivery_owner == "local" else contexts.get(delivery_owner),
                    ).strip()[:240]
                if workspace:
                    # Like ordinary and badge sends, take the lock before checkout:
                    # waiters must leave a connection for the holder to finish.
                    # Keep issuer and workspace provider I/O outside this lock.
                    try:
                        with _owner_delivery_lock(delivery_owner):
                            _check_workspace_grant(engine, message_id, route, principal, owner_metadata,
                                                   subscription, linked_devices.get(subscription["endpoint"]))
                            if not outstanding():
                                suppressed_read_count += 1
                                owner_suppressed_read_counts[delivery_owner] = suppressed_read_count
                                continue
                    except Exception as exc:
                        reason = str(exc) if isinstance(exc, _WorkspaceSkip) else "workspace_recheck_failed"
                        _record_workspace_skip(attempt, reason)
                        continue
                if not may_dispatch(engine, subscription):
                    if workspace:
                        _record_workspace_skip(attempt, "workspace_grant_retired")
                    continue
                if workspace and issuer_deadline is not None and time.monotonic() >= issuer_deadline:
                    _record_workspace_skip(attempt, "workspace_issuer_expired")
                    continue
                if delivery_held(decisions.get(delivery_owner)):
                    attempt['owners'][delivery_owner]['disposition'] = _REVISION_DISPOSITIONS['unavailable'][0]
                    continue
                try:
                    send_web_push(
                        subscription=subscription,
                        payload={
                            **payload,
                            "body": resolved_body,
                            "badge_count": badge_count,
                        },
                    )
                    with engine.begin() as conn:
                        web_push_service.mark_send_success(
                            conn, subscription=subscription,
                            endpoint=subscription["endpoint"],
                            badge_count=badge_count,
                        )
                        if is_native_relay_subscription(subscription):
                            # A second push can repeat the same count within the
                            # same second. Keep its completion distinguishable.
                            conn.execute(web_push_subscriptions.update().where(
                                web_push_subscriptions.c.id == subscription["id"],
                                web_push_subscriptions.c.endpoint == subscription["endpoint"],
                                web_push_subscriptions.c.enabled == 1,
                                web_push_service._same_delivery_generation(subscription),
                            ).values(last_success_at=utc_now_iso_z(timespec="microseconds")))
                    sent_count += 1
                    owner_sent_counts[delivery_owner] = (
                        owner_sent_counts.get(delivery_owner, 0) + 1
                    )
                except Exception as exc:
                    status_code = getattr(
                        getattr(exc, "response", None),
                        "status_code",
                        None,
                    )
                    disable = status_code in {404, 410}
                    logger.warning("web push: send failed", exc_info=True)
                    with engine.begin() as conn:
                        web_push_service.mark_send_failure(
                            conn, subscription=subscription,
                            endpoint=subscription["endpoint"],
                            disable=disable,
                        )
                    failed_count += 1
                    owner_failed_counts[delivery_owner] = (
                        owner_failed_counts.get(delivery_owner, 0) + 1
                    )
        # The workspace push already carries its badge. Leave read-clear to its own worker.
        # Provider outcomes are per owner: in a merged delivery the owner whose
        # endpoint failed must not be told the attempt was sent, and an
        # authorized owner with no enabled endpoint is told so explicitly.
        _mark_owners_without_delivery(attempt, [*owner_sent_counts, *owner_failed_counts, *owner_suppressed_read_counts])
        for delivery_owner in {owner for _s, owner in deliveries}:
            owner_entry = attempt["owners"].setdefault(
                delivery_owner,
                {"policy": "unknown", "disposition": None, "reason": ""},
            )
            if owner_sent_counts.get(delivery_owner):
                owner_entry["disposition"] = WEB_PUSH_DISPOSITION_SENT
            elif owner_failed_counts.get(delivery_owner):
                owner_entry["disposition"] = WEB_PUSH_DISPOSITION_PROVIDER_FAILURE
            elif owner_suppressed_read_counts.get(delivery_owner):
                owner_entry["disposition"] = WEB_PUSH_DISPOSITION_SUPPRESSED_READ
        if sent_count:
            disposition = WEB_PUSH_DISPOSITION_SENT
        elif failed_count:
            disposition = WEB_PUSH_DISPOSITION_PROVIDER_FAILURE
        elif suppressed_read_count:
            disposition = WEB_PUSH_DISPOSITION_SUPPRESSED_READ
        elif workspace and attempt.get("reason"):
            disposition = WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED
        else:
            disposition = WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION
        return disposition


def _mark_owners_without_delivery(attempt: dict[str, Any], delivered_owners: list[str]) -> None:
    """Label authorized owners that received no endpoint delivery."""

    delivered = set(delivered_owners)
    for user_key, owner_entry in attempt["owners"].items():
        if user_key not in delivered and owner_entry.get("disposition") is None:
            owner_entry["disposition"] = WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION
