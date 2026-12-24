"""Project a pending quota wait onto its own failure Message, never its stored text."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import literal_column, select
from sqlalchemy.engine import Connection, Engine

from storage import message_deliveries as deliveries
from storage import quota_continuations as quota
from storage.models import MESSAGE_TURN_ID_SQL, messages
from vibe.i18n import t

logger = logging.getLogger(__name__)
Row = dict[str, Any]


def _notice_ids(conn: Connection, turn: Row) -> list[str]:
    evidence = deliveries._json_object(turn["terminal_evidence_json"])
    notification = (evidence.get("output_provenance") or {}).get("turn_failure_notification") or {}
    expected = notification.get("failure_id")
    # Keep only the indexed expression in WHERE. With extra equality predicates
    # SQLite can instead scan every unread notice of this type on the platform.
    c = messages.c
    rows = conn.execute(select(c.created_at, c.id, c.metadata_json, c.session_id, c.platform, c.type, c.author, c.source)
                        .where(literal_column(MESSAGE_TURN_ID_SQL) == turn["id"]))
    linked = []
    for created, message_id, raw, sid, platform, kind, author, source in rows:
        if (sid, platform, kind, author, source) != (turn["session_id"], "avibe", "notify", "agent", "agent"):
            continue
        meta = deliveries._json_object(raw)
        failure = meta.get("failure_id")
        if (meta.get("event") == "backend_failure" and isinstance(failure, str) and failure and not meta.get("detached")
                and (not expected or expected == failure)
                and (not failure.startswith("turn:") or failure == f"turn:{turn['id']}")):
            linked.append((created, message_id))
    return [message_id for _, message_id in sorted(linked, reverse=True)]


def project(conn: Connection, row: Row, metadata: Row, content: Row, *, plain: bool = True) -> str | None:
    """Use the most recent cut on this owner; a join moves the action, never copies it."""
    sid, turn_id = row.get("session_id"), metadata.get("turn_id")
    if not sid or not turn_id or not metadata.get("failure_id") or metadata.get("detached"):
        return None
    projected = _projection(conn, sid)
    if not projected or row["id"] != projected[0]:
        text = plain_text(conn, sid, row["id"], metadata, content) if plain else None
        if text:
            content["text"] = text
        return text
    _, text, field = projected
    content["text"] = text
    if field:
        content["quota_continuation"] = field
    return text


def plain_text(conn: Connection, sid: str, mid: str, metadata: Row, content: Row | None = None) -> str | None:
    """Display only: a proven cut that reserved a wait, on its own failure line."""
    if metadata.get("event") != "backend_failure" or not metadata.get("turn_id") or metadata.get("detached"):
        return None
    try:
        turn = deliveries.get_turn(conn, metadata["turn_id"])
        if not turn or turn["session_id"] != sid or turn["terminal_outcome"] != "failed":
            return None
        cut = deliveries._json_object(turn["terminal_evidence_json"]).get("ending") or {}
        if (cut.get("cause") == "quota_cut" and cut.get("turn_id") == turn["id"] and cut.get("quota_delivery_id")
                and cut.get("at") == turn["terminal_at"] and mid in _notice_ids(conn, turn)):
            if content is not None:
                try:
                    from core.backend_failure_retry import has_newer_work, work_finished_since

                    if not has_newer_work(conn, turn) and work_finished_since(conn, turn):
                        content["retry_done"] = True
                except Exception:
                    logger.warning("Could not check completion for Message=%s", mid)
            return t("modelHub.recovery.quota", cut.get("notice_language", "en"), source=cut["source_label"])
    except Exception:
        logger.warning("Could not read quota ending for Message=%s", mid)
    return None


def text_by_id(conn: Connection, sid: str) -> dict[str, str]:
    """Push rechecks only the live wait, never the plain display overlay."""
    return display_wait(conn, sid) or {}


def display_wait(conn: Connection, sid: str) -> dict[str, str] | None:
    """One live lookup per Session. On failure show stored text, not a guessed ending."""
    try:
        projected = _projection(conn, sid)
        return {projected[0]: projected[1]} if projected else {}
    except Exception:
        logger.warning("Could not project quota ending for Session=%s", sid)
        return None


def future_reset(cut: Row, now: datetime | None = None) -> datetime | None:
    try:
        reset = datetime.fromisoformat(cut["reset_at"].replace("Z", "+00:00")) if cut.get("reset_at") else None
    except (ValueError, AttributeError):
        return None
    return reset if reset and reset.tzinfo is not None and reset > (now or datetime.now(timezone.utc)) else None


def _projection(conn: Connection, sid: str) -> tuple[str, str, Row] | None:
    owner = quota.pending(conn, sid)
    running = False
    if not owner:
        live = deliveries.active_turn(conn, sid)
        initial = (live or {}).get("initial_delivery_id") or ""
        if not initial.startswith("~quota_"):
            return None
        owner = deliveries.get_delivery(conn, initial)
        if (not owner or owner["session_id"] != sid or owner["turn_id"] != live["id"]
                or owner["state"] != "accepted" or not quota.cuts(owner)):
            return None
        from storage import quota_episode

        if quota_episode._read(conn, sid).get("progress") == initial:
            return None
        running = True
    linked = quota.current_ending(conn, owner, for_notice=True)
    if not linked:
        return None
    turn, cut = linked
    ids = [cut["notice_id"]] if cut.get("notice_id") else _notice_ids(conn, turn)
    if not ids:
        return None
    field = {"id": owner["id"], "state": "pending", "cut_turn_id": turn["id"],
             "source": cut["source_label"], "since": cut["at"]}
    reset = future_reset(cut)
    if reset:
        field["reset_at"] = cut["reset_at"]
    return ids[0], waiting_text(cut, reset), {} if running else field


def waiting_text(cut: Row, reset: datetime | None) -> str:
    language = cut.get("notice_language", "en")
    if reset:
        local = reset.astimezone()
        return t("modelHub.recovery.quota_continue_reset", language, source=cut["source_label"],
                 month=local.month if language == "zh" else local.strftime("%b"), day=local.day, time=local.strftime("%H:%M"))
    return t("modelHub.recovery.quota_continue", language, source=cut["source_label"])


def refresh_new(engine: Engine, row: Row) -> Row:
    """The mirror can commit before settlement and publish after it, or the reverse."""
    from core.inbox_events import bus
    from storage import messages_service

    try:
        with engine.connect() as conn:
            sid = row["session_id"]
            current = messages_service.get_message(conn, row["id"], session_id=sid, include_local_error_detail=True)
            if not current:
                return row
            field = current["content"].get("quota_continuation")
            if field:
                turn = deliveries.get_turn(conn, field["cut_turn_id"])
                for previous_id in _notice_ids(conn, turn)[1:2]:
                    previous = messages_service.get_message(conn, previous_id, session_id=sid)
                    if previous:
                        bus.publish("message.updated", previous)
            return current
    except Exception:
        logger.warning("Could not refresh quota ending for Message=%s", row.get("id"))
        return row


def publish(engine: Engine, delivery_id: str, *, joined: bool = False, retired_only: bool = False) -> None:
    """After commit, reload both ends of a join, or just the ending that lost its wait."""
    from core.inbox_events import bus
    from storage import messages_service

    try:
        with engine.connect() as conn:
            owner = deliveries.get_delivery(conn, delivery_id)
            if not owner or (retired_only and owner["state"] != "retired"):
                return
            sid = owner["session_id"]
            for cut in quota.cuts(owner)[-2 if joined else -1:]:
                turn = deliveries.get_turn(conn, cut["cut_turn_id"])
                if not turn or turn["session_id"] != sid:
                    continue
                ending = deliveries._json_object(turn["terminal_evidence_json"]).get("ending") or {}
                ids = [ending["notice_id"]] if ending.get("notice_id") else _notice_ids(conn, turn)
                if ids and (row := messages_service.get_message(conn, ids[0], session_id=sid)):
                    bus.publish("message.updated", row)
            if not joined and (inbox := messages_service.get_inbox_session(conn, sid)):
                bus.publish("inbox.session.updated", inbox)
    except Exception:
        logger.warning("Could not refresh quota ending for Delivery=%s", delivery_id)
