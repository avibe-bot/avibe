"""A quota alert belongs to the Session, not to the replaceable wait or the route."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine

from storage import message_deliveries as store
from storage.optional_step import StepFailed, optional_step
from storage.models import messages, state_meta

Row = dict[str, Any]
logger = logging.getLogger(__name__)
UNREAD = "quota_bot_ending"


def _key(sid: str) -> str:
    return f"quota_alert:{sid}"


def clear(conn: Connection, sid: str) -> None:
    conn.execute(state_meta.delete().where(state_meta.c.key == _key(sid)))


# One live Turn per Session. Seek from the cut, not through the Session's
# completed history. A completion being labelled cannot retire its own label.
_COMPLETED_SINCE = """
    SELECT 1 FROM session_turns INDEXED BY ix_session_turns_session_created
    WHERE session_id=:sid AND created_at>=:cut AND terminal_at>:cut
    AND terminal_outcome='completed' AND id<>:current LIMIT 1
"""


def _read(conn: Connection, sid: str, *, current: str = "") -> Row:
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _key(sid)))
    if raw is None:
        return {}
    receipt = json.loads(raw)
    if not receipt.get("cut") or conn.scalar(text(_COMPLETED_SINCE), {
        "sid": sid, "cut": receipt["cut"], "current": current,
    }):
        return {}
    # A damaged or dangling pointer is never permission to suppress a failure.
    for mid in {receipt["first"], receipt["anchor"]}:
        if not conn.scalar(select(messages.c.id).where(messages.c.id == mid, messages.c.session_id == sid,
                                                       messages.c.type == "notify")):
            return {}
    return receipt


def _save(conn: Connection, sid: str, receipt: Row) -> None:
    values = {"value_json": store._canonical_json(receipt), "updated_at": store.turn_now_iso()}
    conn.execute(insert(state_meta).values(key=_key(sid), **values).on_conflict_do_update(index_elements=["key"], set_=values))


def try_stage(conn: Connection, row: Row) -> Row | None:
    try:
        with optional_step(conn):
            return stage(conn, row)
    except StepFailed:
        logger.warning("Quota notice staging unavailable for Message=%s", row["id"])
        return None


def stage(conn: Connection, row: Row) -> Row | None:
    """Keep the mirror receipt, but don't publish a speculative failure and then retract it.

    Only the live dispatcher can request staging. The Turn carries the exact Message
    across a crash until its terminal CAS consumes it, even on a non-quota ending.
    """
    meta = row.get("metadata") or {}
    if not meta.get("failure_id") or meta.get("detached") or meta.get("event") != "backend_failure":
        return None
    turn = store.get_turn(conn, meta["turn_id"])
    if not turn or turn["session_id"] != row["session_id"]:
        return None
    evidence = json.loads(turn["terminal_evidence_json"])
    if turn["state"] == "terminal":
        from storage import quota_continuations as quota, quota_notices

        owner = quota.pending(conn, row["session_id"])
        linked = quota.current_ending(conn, owner, for_notice=True) if owner else None
        if (not linked or linked[0]["id"] != turn["id"]
                or quota_notices._notice_ids(conn, turn)[:1] != [row["id"]]):
            return None
        inputs = store.deliveries_for_turn(conn, turn["id"])
        return {**_bind(conn, turn, inputs, row["id"], staged=True), "joined": owner["id"]}
    if turn["state"] != "active" or "quota_notice" in evidence:
        return None
    evidence["quota_notice"] = row["id"]
    store.save_quota_notice_evidence(conn, turn, evidence)
    conn.execute(update(messages).where(messages.c.id == row["id"]).values(type="quota_pending"))
    return {}


def _progress(conn: Connection, turn: Row, cut: Row) -> bool:
    return bool(cut.get("reply") or cut.get("tool_calls") or cut.get("tool_results")
                or cut.get("model_output_possible") or cut.get("stream_started")
                or store.turn_has_native_output(conn, turn["id"]))


def _promote(conn: Connection, mid: str) -> str | None:
    body = conn.scalar(select(messages.c.content_json).where(messages.c.id == mid, messages.c.type == "agent_initiated"))
    if not body or not (label := json.loads(body).get("text")):
        return None
    conn.execute(update(messages).where(messages.c.id == mid).values(type="harness", content_text=label))
    return mid


def _bind(conn: Connection, turn: Row, inputs: list[Row], mid: str, *, staged: bool) -> Row:
    from storage.agent_session_rows import is_bot_session

    sid, initial = turn["session_id"], turn["initial_delivery_id"]
    receipt = _read(conn, sid)
    first = not receipt
    if first:
        receipt = {"first": mid, "anchor": mid, "push": "owed"}
        if is_bot_session(conn, sid):
            raw = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == mid))
            conn.execute(update(messages).where(messages.c.id == mid).values(
                metadata_json=store._canonical_json({**json.loads(raw), UNREAD: True})))
    evidence = json.loads(turn["terminal_evidence_json"])
    cut = evidence["ending"]
    trial = initial.startswith("~quota_")
    progress = trial and _progress(conn, turn, cut)
    result = {}
    if progress and not receipt.get("label"):
        receipt["label"] = _promote(conn, initial)
        result["label"] = receipt["label"]
    # A person's own Turn or steer always needs an answer. Only an exact
    # automatic re-cut with positive evidence of no progress can disappear.
    quiet = (staged and not first and trial and not progress and cut.get("model_output_possible") is False
             and all(row.get("turn_role") == "initial" for row in inputs)
             and not store.turn_has_unresolved_steer(conn, turn["id"]))
    if quiet:
        conn.execute(update(messages).where(messages.c.id == mid).values(type="quota_diagnostic"))
    else:
        receipt["anchor"] = mid
        if staged:
            result["notice"] = mid
    receipt["cut"] = turn["terminal_at"]
    if staged and receipt.get("push") != "told":
        result["owed"] = receipt["first"]
    cut["notice_id"] = receipt["anchor"]
    saved = store.save_quota_notice_evidence(conn, turn, evidence)
    _save(conn, sid, receipt)
    # Assign to the returned Turn only after RELEASE has succeeded.
    result["evidence"] = saved
    return result


def _held_bot_notice(conn: Connection, turn: Row) -> str | None:
    from storage import messages_service
    from storage.agent_session_rows import is_bot_session
    from vibe.i18n import t

    evidence = json.loads(turn["terminal_evidence_json"])
    cut = evidence["ending"]
    sid = turn["session_id"]
    if not cut.get("held_bot_ending") or not is_bot_session(conn, sid):
        return None
    notice = (evidence.get("output_provenance") or {}).get("turn_failure_notification") or {}
    row = messages_service.append(
        conn, scope_id=None, session_id=sid, platform="avibe", author="agent", source="agent", message_type="notify",
        text=t("modelHub.recovery.quota", cut.get("notice_language", "en"), source=cut["source_label"]),
        metadata={"event": "backend_failure", "turn_id": turn["id"],
                  "failure_id": notice.get("failure_id") or f"turn:{turn['id']}"},
    )
    return row["id"]


def _release(conn: Connection, sid: str, mid: str) -> str:
    """Only a proven pending row may be replaced after a failed promotion."""
    from storage import messages_service

    pending = (messages.c.id == mid, messages.c.session_id == sid, messages.c.type == "quota_pending")
    try:
        with optional_step(conn):
            conn.execute(update(messages).where(*pending).values(type="notify"))
        return mid
    except StepFailed:
        logger.warning("Could not promote quota notice for Message=%s", mid)
    # The original is still private. Fall back to the ordinary append, never
    # acknowledge a missing notice as a successful coalescing decision.
    row = conn.execute(select(messages).where(*pending)).mappings().one()
    return messages_service.append(
        conn, session_id=sid, scope_id=row["scope_id"], platform="avibe", author="agent", source="agent",
        message_type="notify", text=row["content_text"], content=json.loads(row["content_json"]),
        metadata=json.loads(row["metadata_json"]),
    )["id"]


def finish(conn: Connection, before: Row, turn: Row, inputs: list[Row], owner: str | None) -> Row:
    """Run after the authoritative terminal CAS. A failed decision releases the original notice."""
    from storage import quota_notices

    staged = store._json_object(before["terminal_evidence_json"]).get("quota_notice")
    sid = turn["session_id"]
    result = {}
    if staged:
        released = _release(conn, sid, staged)
        result = {"notice": released, "push": True}
        if released != staged:
            return result
    try:
        with optional_step(conn):
            if turn["terminal_outcome"] == "completed":
                initial = turn["initial_delivery_id"]
                if initial and initial.startswith("~quota_") and not _read(conn, sid, current=turn["id"]).get("label"):
                    result["label"] = _promote(conn, initial)
                clear(conn, sid)
            elif owner:
                ids = quota_notices._notice_ids(conn, turn)
                if not ids and not staged:
                    staged = _held_bot_notice(conn, turn)
                    if staged:
                        ids = [staged]
                if not ids or (staged and staged != ids[0]):
                    return result
                bound = _bind(conn, turn, inputs, ids[0], staged=bool(staged))
            else:
                return result
        if turn["terminal_outcome"] != "completed":
            turn["terminal_evidence_json"] = bound.pop("evidence")
            return bound
    except StepFailed:
        logger.warning("Quota alert unavailable for Turn=%s", turn["id"])
    return result


def publish(engine: Engine, sid: str, effect: Row) -> None:
    from core.message_mirror import _publish_event, _publish_session_message
    from core.web_push_notifications import maybe_notify_inbox_message
    from storage import messages_service, quota_notices

    if effect.get("joined"):
        quota_notices.publish(engine, effect["joined"], joined=True)
    if effect.get("owed") or effect.get("push"):
        try:
            owed = effect.get("owed")
            mid = owed or effect["notice"]
            with engine.connect() as conn:
                if owed:
                    receipt = _read(conn, sid)
                    if receipt.get("first") != owed or receipt.get("push") == "told":
                        return
                row = messages_service.get_message(conn, mid, session_id=sid, include_local_error_detail=True)
                inbox = messages_service.get_inbox_session(conn, sid)
            if maybe_notify_inbox_message(row, inbox) and owed:
                # A later cut may have moved the anchor or started another episode.
                # Only the exact first Message can acknowledge this hand-over.
                with engine.begin() as conn:
                    conn.execute(text("""
                        UPDATE state_meta SET value_json=json_set(value_json, '$.push', 'told'), updated_at=:now
                        WHERE key=:key AND json_extract(value_json, '$.first')=:mid
                    """), {"key": _key(sid), "mid": mid, "now": store.turn_now_iso()})
        except Exception:
            logger.warning("Could not hand over quota alert for Session=%s", sid)
    with engine.connect() as conn:
        for key in ("label", "notice"):
            if not (mid := effect.get(key)):
                continue
            try:
                row = messages_service.get_message(conn, mid, session_id=sid, include_local_error_detail=True)
                if row:
                    _publish_session_message(row)
                    if key == "notice" and (inbox := messages_service.get_inbox_session(conn, sid)):
                        _publish_event("inbox.session.updated", inbox)
            except Exception:
                logger.warning("Could not publish quota %s for Message=%s", key, mid)
