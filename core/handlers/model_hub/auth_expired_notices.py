"""One workspace notice when a Hub subscription sign-in has expired."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hashlib
import json
from typing import Sequence

from sqlalchemy import select

from config.v2_config import ModelHubSourceConfig
from core.chat_discovery import get_state_meta, set_state_meta
from core.handlers.model_hub.capability_evidence import identity_digest
from core.handlers.model_hub.resolver import parse_model_hub_timestamp
from storage.db import get_cached_sqlite_engine
from storage.models import messages
from vibe.i18n import normalize_language, t as i18n_t

EVENT_NAME = "model_auth_expired"
STATE_META_KEY = "model_hub.auth_expired_notices"
THROTTLE_WINDOW = timedelta(hours=1)
_EXPIRED_DETAIL = "models.source.needs_action.oauth_expired"
_MAX_REMEMBERED = 256


def expired_subscriptions(sources: Sequence[ModelHubSourceConfig]) -> list[tuple[ModelHubSourceConfig, str]]:
    """Hub subscriptions marked expired through #6614's ``blocked_at`` mark."""
    return [
        (s, identity_digest(s)) for s in sources
        if s.kind == "subscription" and s.supply_channel == "hub" and s.credential_ref
        and s.state.status == "needs_action" and s.state.detail_key == _EXPIRED_DETAIL
        and "blocked_at" in s.subscription_times
    ]


def format_notice_text(names: Sequence[str], lang: str) -> str:
    unique = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    language = normalize_language(lang)
    if len(unique) == 1:
        return i18n_t("modelHub.notice.authExpiredOne", language, name=unique[0])
    joined = "、".join(unique) if language == "zh" else (
        f"{unique[0]} and {unique[1]}" if len(unique) == 2 else f"{', '.join(unique[:-1])} and {unique[-1]}"
    )
    return i18n_t("modelHub.notice.authExpiredMany", language, names=joined)


def _configured_language() -> str:
    try:
        from core.services import settings as settings_service

        return normalize_language(settings_service.load_config_or_default().language)
    except Exception:
        return "en"


def _message_exists(native_message_id: str) -> bool:
    with get_cached_sqlite_engine().connect() as conn:
        return conn.execute(select(messages.c.id).where(
            messages.c.platform == "avibe", messages.c.scope_id.is_(None),
            messages.c.native_message_id == native_message_id,
        )).first() is not None


def _merge_notified(existing: Sequence[str], added: Sequence[str], live: set[str]) -> list[str]:
    merged = list(dict.fromkeys([*existing, *added]))
    if len(merged) <= _MAX_REMEMBERED:
        return merged
    recent = set(merged[-_MAX_REMEMBERED:])
    return [d for d in merged if d in live or d in recent]


def _prepare(sources: Sequence[ModelHubSourceConfig], expired: Sequence[tuple[ModelHubSourceConfig, str]],
             now: datetime, language: str | None) -> tuple[dict, str, str, list[str], dict, str] | None:
    from core.storage_notices import _workspace_session

    live = {identity_digest(s) for s in sources}
    raw = get_state_meta(STATE_META_KEY)
    state = {
        "notified": [x for x in raw.get("notified", []) if isinstance(x, str)] if isinstance(raw, dict) and isinstance(raw.get("notified"), list) else [],
        "last_sent_at": raw.get("last_sent_at") if isinstance(raw, dict) and isinstance(raw.get("last_sent_at"), str) else None,
        "inflight": raw.get("inflight") if isinstance(raw, dict) and isinstance(raw.get("inflight"), dict) else None,
    }
    if inflight := state["inflight"]:
        mid = inflight.get("native_message_id")
        sent = [x for x in inflight.get("digests", []) if isinstance(x, str)] if isinstance(inflight.get("digests"), list) else []
        if isinstance(mid, str) and mid and _message_exists(mid):
            sent_at = inflight.get("attempted_at") if isinstance(inflight.get("attempted_at"), str) else now.isoformat()
            state = {"notified": _merge_notified(state["notified"], sent, live), "last_sent_at": sent_at, "inflight": None}
        else:
            state = {**state, "inflight": None}
        set_state_meta(STATE_META_KEY, state)

    due = [(s, d) for s, d in expired if d not in set(state["notified"])]
    if not due:
        return None
    if state["last_sent_at"]:
        try:
            if timedelta(0) <= now - parse_model_hub_timestamp(state["last_sent_at"]) < THROTTLE_WINDOW:
                return None
        except ValueError:
            pass

    digests = sorted({d for _, d in due})
    mid = "model-auth-expired:" + hashlib.sha256(json.dumps(digests).encode("utf-8")).hexdigest()[:32]
    lang = normalize_language(language) if language is not None else _configured_language()
    session_id = _workspace_session(i18n_t("harness.notice.workspaceSession", lang))
    text = format_notice_text([s.display_name or s.id for s, _ in due], lang)
    meta = {"event": EVENT_NAME, "failure_next_step": "models", **({"failure_source_id": due[0][0].id} if len(due) == 1 else {})}
    set_state_meta(STATE_META_KEY, {**state, "inflight": {"native_message_id": mid, "digests": digests, "attempted_at": now.isoformat()}})
    return state, session_id, text, digests, meta, mid


def _confirm(state: dict, sources: Sequence[ModelHubSourceConfig], digests: Sequence[str], mid: str, now: datetime) -> bool:
    if not _message_exists(mid):
        return False
    live = {identity_digest(s) for s in sources}
    set_state_meta(STATE_META_KEY, {"notified": _merge_notified(state["notified"], digests, live), "last_sent_at": now.isoformat(), "inflight": None})
    return True


async def deliver_expired_subscription_notices(sources: Sequence[ModelHubSourceConfig], *, now: datetime, language: str | None = None) -> bool:
    """Post one workspace notice for any unnotified expired Hub subscription(s)."""
    from core.message_mirror import persist_agent_message_async
    from modules.im.base import MessageContext

    expired = expired_subscriptions(sources)
    if not expired:
        return False
    prepared = await asyncio.to_thread(_prepare, sources, expired, now, language)
    if prepared is None:
        return False
    state, session_id, text, digests, meta, mid = prepared
    context = MessageContext(user_id="avibe", channel_id=session_id, platform="avibe", platform_specific={"agent_session_id": session_id})
    failures: list = []
    await persist_agent_message_async(context, "notify", text, metadata=meta, native_message_id=mid, error_sink=failures)
    if await asyncio.to_thread(_confirm, state, sources, digests, mid, now):
        return True
    if failures:
        raise failures[0]
    return False
