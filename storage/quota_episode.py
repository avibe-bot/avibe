"""A quota alert belongs to the Session, not to the replaceable wait or the route."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, literal_column, select, text, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine

from storage import message_deliveries as store
from storage.optional_step import StepFailed, optional_step
from storage.models import MESSAGE_TURN_ID_SQL, messages, state_meta

Row = dict[str, Any]
logger = logging.getLogger(__name__)
UNREAD = "quota_bot_ending"


def _key(sid: str) -> str:
    return f"quota_alert:{sid}"


def clear(conn: Connection, sid: str) -> None:
    conn.execute(state_meta.delete().where(state_meta.c.key == _key(sid)))


# One live Turn per Session. Use the Session's completed Turns, comparing
# insertion order with the anchor. A completion cannot retire its own label.
_COMPLETED_SINCE = """
    SELECT EXISTS (
        SELECT 1 FROM session_turns AS later INDEXED BY ix_session_turns_session_outcome
        WHERE later.session_id=:sid AND later.rowid > cut.rowid
        AND later.terminal_outcome='completed' AND later.id<>:current
    ) FROM messages AS m JOIN session_turns AS cut ON cut.id=json_extract(m.metadata_json, '$.turn_id')
    WHERE m.id=:anchor AND m.session_id=:sid AND cut.session_id=:sid LIMIT 1
"""


def _read(conn: Connection, sid: str, *, current: str = "", retry: str = "") -> Row:
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _key(sid)))
    if raw is None:
        return {}
    receipt = json.loads(raw)
    completed = conn.scalar(text(_COMPLETED_SINCE), {
        "sid": sid, "anchor": receipt["anchor"], "current": current,
    })
    # Completion rearms unrelated alerts, not the same native wait's line.
    if not receipt.get("cut") or completed is None or (completed and not (retry and receipt.get("owner") == retry)):
        return {}
    # A damaged or dangling pointer is never permission to suppress a failure.
    for mid in {receipt["first"], receipt["anchor"]}:
        if not conn.scalar(select(messages.c.id).where(messages.c.id == mid, messages.c.session_id == sid,
                                                       messages.c.type == "notify")):
            return {}
    return receipt


def _save(conn: Connection, sid: str, receipt: Row) -> None:
    values = {"value_json": store._canonical_json(receipt), "updated_at": store.turn_now_iso()}
    if conn.execute(insert(state_meta).values(key=_key(sid), **values)
                    .on_conflict_do_update(index_elements=["key"], set_=values)).rowcount != 1:
        raise RuntimeError("missing quota alert")


def try_stage(conn: Connection, row: Row) -> Row | None:
    try:
        with optional_step(conn):
            return stage(conn, row)
    except StepFailed:
        logger.warning("Quota notice staging unavailable for Message=%s", row["id"])
        return None


def matches_room(conn: Connection, sid: str, room: list[str]) -> bool | None:
    """False means a moved public room; None forbids even the original address."""
    from core.scheduled_tasks_models import resolve_session_id_target, UnresolvableSessionTarget

    try:
        target = resolve_session_id_target(sid, _serving_conn=conn)
    except UnresolvableSessionTarget:
        return None
    key = target.session_key
    if target.visibility != "foreground" or key.platform != room[0]:
        return None
    if key.scope_type == "channel" and len(room) == 3:
        return [key.scope_id, key.thread_id or ""] == room[1:]
    if key.scope_type != "user" or len(room) != 4 or key.scope_id != room[3] or (key.thread_id or "") != room[2]:
        return None
    # Like _build_session_context, resolve the bound chat rather than using
    # the user ID as a Slack channel. Only the original address is eligible.
    from storage.models import scope_settings

    settings = conn.execute(select(scope_settings.c.enabled, scope_settings.c.settings_json)
                            .where(scope_settings.c.scope_id == target.scope_id)).first()
    if not settings or not settings.enabled:
        return None
    bound = str(json.loads(settings.settings_json).get("dm_chat_id") or "").strip()
    return True if (bound or key.scope_id) == room[1] else None


def stage(conn: Connection, row: Row, *, room: list[str] | None = None) -> Row | None:
    """Keep the mirror receipt, but don't publish a speculative failure and then retract it.

    Only the live dispatcher can request staging. The Turn carries the exact Message
    across a crash until its terminal CAS consumes it, even on a non-quota ending.
    """
    meta = row.get("metadata") or {}
    if not meta.get("failure_id") or meta.get("detached") or meta.get("event") != "backend_failure":
        return None
    turn = store.get_turn(conn, meta["turn_id"])
    if (not turn or turn["session_id"] != row["session_id"]
            or (room and (not isinstance(meta["failure_id"], str) or (meta["failure_id"].startswith("turn:")
                          and meta["failure_id"] != f"turn:{turn['id']}")))):
        return None
    evidence = json.loads(turn["terminal_evidence_json"])
    if room and turn["state"] != "active":
        return None
    if turn["state"] == "terminal":
        from storage import quota_continuations as quota, quota_notices

        owner = quota.pending(conn, row["session_id"])
        linked = quota.current_ending(conn, owner, for_notice=True) if owner else None
        if (not linked or linked[0]["id"] != turn["id"]
                or quota_notices._notice_ids(conn, turn)[:1] != [row["id"]]):
            return None
        inputs = store.deliveries_for_turn(conn, turn["id"])
        effect = _bind(conn, turn, inputs, row["id"], staged=True)
        effect.pop("evidence")
        effect["joined"] = owner["id"]
        return _record_effect(conn, turn, effect) if effect.get("owed") else effect
    if turn["state"] != "active":
        return None
    if previous := evidence.get("quota_notice"):
        # A resumed Vibey attempt supersedes its uncommitted failure.
        conn.execute(update(messages).where(messages.c.id == previous, messages.c.session_id == row["session_id"],
                                            messages.c.type == "quota_pending").values(type="quota_diagnostic"))
    due = {"sid": row["session_id"], "mid": row["id"]}
    if room:
        evidence["quota_notice_room"] = True
        due["effect"] = {"room": room, "due": turn["id"], "mid": row["id"], "failure": meta["failure_id"],
                         "expires": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    else:
        evidence.pop("quota_notice_room", None)
    _put_due(conn, turn["id"], due)
    evidence["quota_notice"] = row["id"]
    store.save_quota_notice_evidence(conn, turn, evidence)
    if conn.execute(update(messages).where(messages.c.id == row["id"]).values(type="quota_pending")).rowcount != 1:
        raise RuntimeError("missing quota notice")
    return {}


def _progress(conn: Connection, turn: Row, cut: Row, *, room: bool = False) -> bool:
    # Every silent IM ending has a boundary trace, even an empty quota cut.
    return bool(cut.get("reply") or cut.get("tool_calls") or cut.get("tool_results")
                or (cut.get("model_output_possible") and not cut.get("native_channel")) or cut.get("stream_started")
                or store.turn_has_native_output(conn, turn["id"], include_boundary=not (room or cut.get("native_channel")))
                # A mirrored partial answer need not be part of native context.
                or conn.scalar(select(messages.c.id).where(
                    literal_column(MESSAGE_TURN_ID_SQL) == turn["id"], messages.c.author == "agent",
                    messages.c.type.in_(("output", "result", "interim", "assistant")), messages.c.content_text != "",
                ).limit(1)))


def trial_order(conn: Connection, sid: str) -> str | None:
    """Sort the hidden input just behind its anchor, including on an id tie-break.

    Actual acceptance stays on the Delivery. Context uses context_seq, recovery
    uses materialized_at, and this Harness input is not a read-mark candidate.
    """
    from storage.message_revisions import rollback_guard
    from storage.messages_service import canonical_message_timestamp

    lost = rollback_guard(conn)
    try:
        stamp = conn.execute(text("""
            SELECT coalesce(m.delivered_at, m.created_at) FROM state_meta AS r
            CROSS JOIN messages AS m ON m.id=json_extract(r.value_json, '$.anchor')
            WHERE r.key=:key AND m.session_id=:sid AND m.type='notify'
        """), {"key": _key(sid), "sid": sid}).scalar()
        if not stamp:
            return None
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return canonical_message_timestamp(at - timedelta(microseconds=1))
    except Exception:
        if lost():
            raise
        logger.warning("Quota display order unavailable for Session=%s", sid)
        return None


def _promote(conn: Connection, mid: str) -> str | None:
    body = conn.scalar(select(messages.c.content_json).where(messages.c.id == mid, messages.c.type == "agent_initiated"))
    if not body or not (label := json.loads(body).get("text")):
        return None
    accepted = store.get_delivery(conn, mid)["materialized_at"]
    promoted = conn.execute(update(messages).where(messages.c.id == mid, messages.c.type == "agent_initiated")
                            .values(type="harness", content_text=label, delivered_at=accepted))
    if promoted.rowcount != 1:
        return None
    from storage import room_numbers

    room_numbers.promoted(conn, mid)
    return mid


def _first(conn: Connection, sid: str, mid: str, cut: str) -> Row:
    from storage.agent_session_rows import is_bot_session

    if is_bot_session(conn, sid):
        raw = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == mid))
        conn.execute(update(messages).where(messages.c.id == mid).values(
            metadata_json=store._canonical_json({**json.loads(raw), UNREAD: True})))
    return {"first": mid, "anchor": mid, "push": "owed", "cut": cut}


def saved_progress(engine: Engine, spec: Row, sid: str) -> bool:
    """Return whether the mirror's pre-commit Inbox snapshot is now stale."""
    from storage.agent_session_rows import try_reserve_write_lock

    if spec.get("task_trigger_kind") != "quota_continuation" or not spec.get("turn_token"):
        return False
    try:
        # Most outputs follow an already recorded step. Only a positive match
        # skips the writer; the locked check still arbitrates concurrent firsts.
        with engine.connect() as reader:
            if reader.scalar(text("""
                SELECT 1 FROM state_meta AS r JOIN session_turns AS t
                  ON t.initial_delivery_id=json_extract(r.value_json, '$.progress')
                WHERE r.key=:key AND t.id=:tid AND t.session_id=:sid
            """), {"key": _key(sid), "tid": spec["turn_token"], "sid": sid}):
                return False
        with engine.begin() as conn:
            if not try_reserve_write_lock(conn):
                return False
            with optional_step(conn):
                turn = store.get_turn(conn, spec["turn_token"])
                initial = (turn or {}).get("initial_delivery_id") or ""
                if not initial.startswith("~quota_") or turn["session_id"] != sid or turn["state"] != "active":
                    return False
                receipt = _read(conn, sid)
                if not receipt or receipt.get("progress") == initial:
                    return False
                effect = {"consumed": initial}
                if not receipt.get("room") and not receipt.get("label"):
                    receipt["label"] = effect["label"] = _promote(conn, initial)
                receipt["progress"] = initial
                _save(conn, sid, receipt)
        if receipt.get("room"):
            return False
        publish(engine, sid, effect)
        return True
    except Exception:
        # The output already committed. Never retry it or suppress its publication.
        logger.warning("Could not project quota progress for Session=%s", sid)
        return False


def _empty_trial(conn: Connection, turn: Row, inputs: list[Row], cut: Row, progress: bool) -> bool:
    return (turn["initial_delivery_id"].startswith("~quota_") and not progress
            and (cut.get("model_output_possible") is False or bool(cut.get("native_channel")))
            and all(row.get("turn_role") == "initial" for row in inputs)
            and not store.turn_has_unresolved_steer(conn, turn["id"]))


def _bind(conn: Connection, turn: Row, inputs: list[Row], mid: str, *, staged: bool) -> Row:
    sid, initial = turn["session_id"], turn["initial_delivery_id"]
    evidence = json.loads(turn["terminal_evidence_json"])
    cut = evidence["ending"]
    receipt = _read(conn, sid, retry=initial if cut.get("native_channel") else "")
    if not receipt:
        receipt = _first(conn, sid, mid, turn["terminal_at"])
    # A receipt spans the outage, but its anchor belongs to just one wait.
    # A join keeps the owner; an automatic trial consumes and replaces it.
    # A missing or different owner is never proof the old request still waits.
    first = not _same_wait(receipt, initial, cut["quota_delivery_id"])
    receipt["owner"] = cut["quota_delivery_id"]
    trial = initial.startswith("~quota_")
    progress = trial and (receipt.get("progress") == initial or _progress(conn, turn, cut))
    result = {}
    if progress and not receipt.get("label"):
        receipt["label"] = _promote(conn, initial)
        result["label"] = receipt["label"]
    # An automatic native refusal can be quiet without claiming the program
    # wrote nothing. Only observed activity earns a new progress label.
    quiet = staged and not first and _empty_trial(conn, turn, inputs, cut, progress)
    if quiet:
        if conn.execute(update(messages).where(messages.c.id == mid).values(type="quota_diagnostic")).rowcount != 1:
            raise RuntimeError("missing diagnostic")
    elif (staged and not first and not trial and _automatic_dispatch(conn, turn, inputs)
          and not _progress(conn, turn, cut)):
        # An empty automatic join leaves the existing line in place.
        if conn.execute(update(messages).where(messages.c.id == mid, messages.c.type == "notify")
                        .values(type="quota_diagnostic")).rowcount != 1:
            raise RuntimeError("missing dispatch notice")
    else:
        receipt["anchor"] = mid
        if staged:
            result["notice"] = mid
    receipt["cut"] = turn["terminal_at"]
    if staged and receipt.get("push") == "owed":
        result["owed"] = receipt["first"]
    cut["notice_id"] = receipt["anchor"]
    saved = store.save_quota_notice_evidence(conn, turn, evidence)
    _save(conn, sid, receipt)
    # Assign to the returned Turn only after RELEASE has succeeded.
    result["evidence"] = saved
    return result


def _automatic_dispatch(conn: Connection, turn: Row, inputs: list[Row]) -> bool:
    # The Run has already moved to the wait. Check the initiating input, not
    # the mere presence of a Run (which could be steering a person's Turn).
    if len(inputs) != 1 or inputs[0]["id"] != turn["initial_delivery_id"]:
        return False
    origin = store.scheduled_delivery_provenance(store.execution_delivery_payload(conn, inputs[0]))
    spec = origin["platform_specific"] if origin else {}
    return (spec.get("task_trigger_kind") == "agent_run" and spec.get("source_kind") in {"agent", "callback", "hook"}
            and not store.turn_has_unresolved_steer(conn, turn["id"]))


def _same_wait(receipt: Row, initial: str, owner: str) -> bool:
    return receipt.get("owner") == owner or (initial.startswith("~quota_") and receipt.get("owner") == initial)


def topic_question(conn: Connection, delivery: Row) -> str | None:
    from core.partner_topics import origin

    native = delivery['dedupe_key'].rsplit(':', 1)[-1]
    return conn.scalar(select(messages.c.id).where(messages.c.platform == 'avibe', messages.c.scope_id.is_(None),
        messages.c.native_message_id == native, messages.c.session_id == origin(delivery), messages.c.author == 'user'))


def _topic_notice(conn: Connection, turn: Row, delivery: Row, text: str, meta: Row) -> Row:
    """Address the sender of the actual question, never an earlier main-chat author."""
    from storage import messages_service

    sid, original = turn['session_id'], topic_question(conn, delivery)
    row = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
        source='agent', message_type='notify', text=text, metadata={'event': 'backend_failure',
            'failure_id': f"turn:{turn['id']}", '_web_push_topic_input': original, **meta})
    _first(conn, sid, row['id'], turn['terminal_at'])
    return {'notice': row['id'], 'push': bool(original)}


def failed_topic_start(conn, turn, delivery, reason, lang):
    """One main-chat notice, with a private push address but no Retry or diagnostic."""
    from modules.agents.catalog import display_name_for_backend
    from vibe.i18n import t

    try:
        with optional_step(conn):
            key = {'model_hub_disabled': 'errors.modelHubDisabled', 'agent_unavailable': 'errors.assistantRecoveryPending',
                   'agent_unavailable_no_alternative': 'errors.assistantRecoveryPending'}.get(reason)
            text = t('partnerTopic.startFailed', lang)
            if key:
                text = t(key, lang, backend=display_name_for_backend(turn['backend'])) + ' ' + t('partnerTopic.notSent', lang)
            supply = reason in ('model_supply_refusal', 'model_hub_route_unconfigured', 'model_hub_model_unlisted')
            meta = {'failure_next_step': 'models'} if supply else {}
            return _record_effect(conn, turn, _topic_notice(conn, turn, delivery, text, meta))
    except StepFailed:
        logger.warning('Could not announce partner start failure for Turn=%s', turn['id'])


def _topic_end(conn: Connection, turn: Row, delivery: Row, inputs: list[Row]) -> Row:
    from modules.agents.vibey.errors import error_text
    from vibe.i18n import t

    evidence = json.loads(turn['terminal_evidence_json'])
    provenance = evidence.get('output_provenance') or {}
    notice = provenance.get('turn_failure_notification') or {}
    meta = {}
    if failure := notice.get('failure_id'):
        meta['failure_id'] = failure
    if any(r['state'] == 'accepted' and not r['id'].startswith(store.TOPIC_INPUT) for r in inputs):
        meta['turn_id'] = turn['id']  # Retry would put a topic-only answer in the shared chat.
    cut = evidence.get('ending') or {}
    lang = cut.get('notice_language') or evidence.get('notice_language') or 'en'
    source = cut.get('source_label')
    if cut.get('cause') == 'quota_cut' and cut.get('source_id') and isinstance(source, str) and source.strip():
        text = t('modelHub.recovery.quota', lang, source=source)
        if not cut.get('quota_delivery_id'):
            meta['quota_notice'] = {'source': source, 'language': lang, 'reset_at': cut.get('reset_at')}
    else:
        # A typed reason selects catalog text. Both the diagnostic and the display text can quote the question.
        text = error_text(provenance.get('error_kind'), lang)
    return _topic_notice(conn, turn, delivery, text, meta)


def _held_notice(conn: Connection, turn: Row, *, existing_episode: bool) -> str | None:
    from storage import messages_service
    from storage.agent_session_rows import is_bot_session
    from vibe.i18n import t

    evidence = json.loads(turn["terminal_evidence_json"])
    cut = evidence["ending"]
    sid = turn["session_id"]
    if not cut.get("held_bot_ending") or not (existing_episode or is_bot_session(conn, sid)):
        return None
    notice = (evidence.get("output_provenance") or {}).get("turn_failure_notification") or {}
    row = messages_service.append(
        conn, scope_id=None, session_id=sid, platform="avibe", author="agent", source="agent", message_type="notify",
        text=t("modelHub.recovery.quota", cut.get("notice_language", "en"), source=cut["source_label"]),
        metadata={"event": "backend_failure", "turn_id": turn["id"],
                  "failure_id": notice.get("failure_id") or f"turn:{turn['id']}"},
    )
    return row["id"]


def _put_due(conn: Connection, tid: str, data: Row) -> None:
    values = {"value_json": store._canonical_json(data), "updated_at": store.turn_now_iso()}
    saved = conn.execute(insert(state_meta).values(key=f"quota_due:{tid}", **values)
                         .on_conflict_do_update(index_elements=["key"], set_=values))
    if saved.rowcount != 1:
        raise RuntimeError("missing quota hand-over")


def _due(conn: Connection, tid: str) -> Row:
    return store._json_object(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == f"quota_due:{tid}")))


def _forget(conn: Connection, tid: str, mid: str) -> None:
    conn.execute(text("DELETE FROM state_meta WHERE key=:key AND json_extract(value_json,'$.mid')=:mid"),
                 {"key": f"quota_due:{tid}", "mid": mid})


def _release(conn: Connection, sid: str, mid: str) -> str | None:
    """Only a proven pending row may be replaced after a failed promotion."""
    from storage import messages_service

    pending = (messages.c.id == mid, messages.c.session_id == sid, messages.c.type == "quota_pending")
    try:
        with optional_step(conn):
            if conn.execute(update(messages).where(*pending).values(type="notify")).rowcount != 1:
                raise RuntimeError("pending notice disappeared")
            from storage import room_numbers

            room_numbers.promoted(conn, mid)
        return mid
    except StepFailed:
        logger.warning("Could not promote quota notice for Message=%s", mid)
    # The original is still private. Fall back to the ordinary append, never
    # acknowledge a missing notice as a successful coalescing decision.
    row = conn.execute(select(messages).where(*pending)).mappings().first()
    if not row:
        return None
    return messages_service.append(
        conn, session_id=sid, scope_id=row["scope_id"], platform="avibe", author="agent", source="agent",
        message_type="notify", text=row["content_text"], content=json.loads(row["content_json"]),
        metadata=json.loads(row["metadata_json"]),
    )["id"]


def finish(conn: Connection, before: Row, turn: Row, inputs: list[Row], owner: str | None, *,
           topic_failure: Row | None = None) -> Row:
    """Run after the authoritative terminal CAS. A failed decision releases the original notice."""
    from storage import quota_notices

    previous = store._json_object(before["terminal_evidence_json"])
    staged = previous.get("quota_notice")
    sid, tid = turn["session_id"], turn["id"]
    initial = turn.get("initial_delivery_id") or ""
    trial = initial.startswith("~quota_")
    completed = turn["terminal_outcome"] == "completed"
    if completed and not trial and not staged:
        # Most normal completions have no episode. A failed cleanup read
        # cannot invalidate completion; _read checks for it independently.
        from storage.message_revisions import rollback_guard

        lost = rollback_guard(conn)
        try:
            if not conn.scalar(select(state_meta.c.key).where(state_meta.c.key == _key(sid))):
                return {}
        except Exception:
            if lost():
                raise
            logger.warning("Quota cleanup unavailable for Turn=%s", tid)
            return {}
    result = {}
    if staged:
        if completed:
            conn.execute(update(messages).where(messages.c.id == staged, messages.c.session_id == sid,
                                                messages.c.type == "quota_pending").values(type="quota_diagnostic"))
            _forget(conn, tid, staged)
        elif previous.get("quota_notice_room"):
            # Recovery may already have acknowledged this message. Never
            # promote an IM row via the Web path, even on a failed lookup.
            try:
                with optional_step(conn):
                    effect = _due(conn, tid).get("effect", {})
                return effect if effect.get("mid") == staged and effect.get("room") else {}
            except StepFailed:
                logger.warning("Quota room hand-over deferred for Turn=%s", tid)
                return {}
        else:
            released = _release(conn, sid, staged)
            if not released:
                _forget(conn, tid, staged)
                return {}
            result = {"notice": released, "push": True}
            if released != staged:
                return _record_effect(conn, turn, result)
    elif topic_failure:
        try:
            with optional_step(conn):
                if not quota_notices._notice_ids(conn, turn):
                    result = _topic_end(conn, turn, topic_failure, inputs)
                    staged = result['notice']
                    if not owner and not trial:
                        return _record_effect(conn, turn, result)
        except StepFailed:
            logger.warning("Partner failure notice unavailable for Turn=%s", tid)
            result, staged = {}, None
    try:
        with optional_step(conn):
            if completed:
                # Saved progress promotes its own label. Silent Vibey responses
                # are real transcript entries, not evidence of a visible reply.
                if (trial and not _read(conn, sid, current=tid).get("label")
                        and (store.turn_last_reply(conn, tid)
                             or store._json_object(turn["terminal_evidence_json"]).get("result_text"))):
                    result["label"] = _promote(conn, initial)
                from storage import quota_continuations as quota

                if trial or not quota.native_wait(quota.pending(conn, sid) or {}):
                    clear(conn, sid)
            elif owner:
                ids = quota_notices._notice_ids(conn, turn)
                if not ids and not staged:
                    # Only reuse a line for its own live request. After Stop
                    # even a suppressed Project Task needs its own silent line.
                    receipt = _read(conn, sid)
                    if _same_wait(receipt, initial, owner) and not _progress(conn, turn, {}):
                        ids = [receipt["anchor"]]
                    else:
                        staged = _held_notice(conn, turn, existing_episode=bool(receipt))
                        if staged:
                            ids = [staged]
                if ids and (not staged or staged == ids[0]):
                    bound = _bind(conn, turn, inputs, ids[0], staged=bool(staged))
                else:
                    bound = None
            elif trial and _progress(conn, turn, {}):
                receipt = _read(conn, sid)
                if receipt and not receipt.get("label"):
                    receipt["label"] = result["label"] = _promote(conn, initial)
                    _save(conn, sid, receipt)
        if owner and not completed and bound:
            turn["terminal_evidence_json"] = bound.pop("evidence")
            result = bound
    except StepFailed:
        logger.warning("Quota alert unavailable for Turn=%s", tid)
    if trial and not owner and turn["start_receipt_outcome"] == "accepted":
        result["consumed"] = initial
    if staged and not completed:
        if result.get("push") or result.get("owed"):
            return _record_effect(conn, turn, result)
        _forget(conn, tid, staged)
    return result


def _record_effect(conn: Connection, turn: Row, effect: Row) -> Row:
    mid = effect.get("owed") or effect["notice"]
    if not effect.get("owed"):
        effect["expires"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    effect.update(due=turn["id"], mid=mid)
    _put_due(conn, turn["id"], {"sid": turn["session_id"], "mid": mid, "effect": effect})
    return effect


def claim_room(engine: Engine, sid: str, effect: Row) -> str | None:
    """Commit one send attempt before transport; never infer delivery from a claim."""
    from storage import quota_continuations as quota, quota_notices
    from storage.agent_session_rows import try_reserve_write_lock

    tid, mid, room = effect["due"], effect["mid"], effect["room"]
    with engine.begin() as conn:
        if not try_reserve_write_lock(conn):
            return None
        due = _due(conn, tid)
        if due.get("sid") != sid or due.get("effect") != effect:
            return None
        turn = store.get_turn(conn, tid)
        row = conn.execute(select(messages).where(messages.c.id == mid, messages.c.session_id == sid,
                                                   messages.c.type == "quota_pending")).mappings().first()
        if (not turn or turn["session_id"] != sid or not row or row["platform"] != room[0]
                or (row["parent_native_message_id"] or "") != room[2]
                or store._json_object(row["metadata_json"]).get("turn_id") != tid
                or store._json_object(row["metadata_json"]).get("failure_id") != effect["failure"]):
            _forget(conn, tid, mid)
            return None
        attempts = due.get("attempts", 0)
        same = matches_room(conn, sid, room)
        discard = same is None or attempts >= (2 if same else 1) or turn["terminal_outcome"] == "completed"
        body = row["content_text"]
        waiting_for = None
        if same and not discard:
            try:
                with optional_step(conn):
                    owner = quota.pending(conn, sid)
                    linked = quota.current_ending(conn, owner, for_notice=True) if owner else None
                    if linked and linked[0]["id"] == tid:
                        cut = linked[1]
                        body = quota_notices.waiting_text(cut, quota_notices.future_reset(cut))
                        waiting_for = owner["id"]
                        receipt = _read(conn, sid, retry=turn["initial_delivery_id"] if cut.get("native_channel") else "")
                        evidence = store._json_object(turn["terminal_evidence_json"])
                        notification = (evidence.get("output_provenance") or {}).get("turn_failure_notification") or {}
                        told = receipt.get("room")
                        same_recipient = told == room
                        # Only an unthreaded Slack DM can reopen for the same person.
                        if room[0] == "slack" and len(room) == 4 and not room[2] and isinstance(told, list):
                            same_recipient = told[:1] == room[:1] and told[2:] == room[2:]
                        if (not attempts and notification.get("failure_id") == effect["failure"]
                                and same_recipient and receipt.get("push") == "told"):
                            progress = (receipt.get("progress") == turn["initial_delivery_id"]
                                        or _progress(conn, turn, cut, room=True))
                            inputs = store.deliveries_for_turn(conn, tid)
                            discard = _empty_trial(conn, turn, inputs, cut, progress)
                            if discard and receipt.get("owner") == turn["initial_delivery_id"]:
                                # A silent trial replaces the wait the room already heard about.
                                _save(conn, sid, {**receipt, "owner": waiting_for})
                            elif (not progress and cut.get("model_output_possible") is False
                                  and receipt.get("owner") == waiting_for and _automatic_dispatch(conn, turn, inputs)):
                                discard = True
            except StepFailed:
                logger.warning("Quota wait unavailable for Turn=%s", tid)
                body, discard, waiting_for = row["content_text"], False, None
        if discard:
            conn.execute(update(messages).where(messages.c.id == mid).values(type="quota_diagnostic"))
            _forget(conn, tid, mid)
            return None
        if waiting_for is None:
            ending = store._json_object(turn["terminal_evidence_json"]).get("ending") or {}
            if (ending.get("cause") == "quota_cut" and ending.get("turn_id") == tid
                    and ending.get("quota_delivery_id") and ending.get("at") == turn["terminal_at"]):
                body = quota_notices.send_plain_text(ending) or body
            else:
                body = quota_notices.send_plain_text(store._json_object(row["metadata_json"]).get("quota_notice")) or body
        _put_due(conn, tid, {**due, "attempts": attempts + 1, "moved": not same, "owner": waiting_for})
        return body


def finish_room(engine: Engine, sid: str, effect: Row, body: str, native_id: str | None, *,
                deferred: bool = False) -> None:
    """Only a returned platform ID can turn this pending line into proof."""
    from storage.agent_session_rows import reserve_write_lock

    tid, mid = effect["due"], effect["mid"]
    with engine.begin() as conn:
        reserve_write_lock(conn)
        due = _due(conn, tid)
        if due.get("sid") != sid or due.get("effect") != effect:
            return
        if deferred:
            return _put_due(conn, tid, {**due, "attempts": due["attempts"] - 1})
        if not native_id and not due.get("moved") and due["attempts"] < 2:
            return
        values = {"type": "quota_diagnostic"}
        if native_id:
            values.update(type="notify", native_message_id=str(native_id),
                          metadata_json=func.json_set(messages.c.metadata_json, "$.room_sent_text", body))
        changed = conn.execute(update(messages).where(messages.c.id == mid, messages.c.session_id == sid,
                                                       messages.c.type == "quota_pending").values(**values))
        _forget(conn, tid, mid)
        if native_id and changed.rowcount and not due.get("moved"):
            turn = store.get_turn(conn, tid)
            stamp = turn["terminal_at"] or turn["created_at"]
            if conn.scalar(text(_COMPLETED_SINCE), {"sid": sid, "anchor": mid, "current": tid}) == 0:
                _save(conn, sid, {"first": mid, "anchor": mid, "cut": stamp, "push": "told",
                                  "room": effect["room"], "owner": due.get("owner")})


def recover(engine: Engine, tid: str, *, observed: str | None = None, schedule_room=None) -> None:
    """One post-failure attempt. Never replay the terminal write or wait for a busy writer."""
    from storage.agent_session_rows import try_reserve_write_lock

    try:
        with engine.begin() as conn:
            if not try_reserve_write_lock(conn):
                return
            key = f"quota_due:{tid}"
            if observed and observed != conn.scalar(select(state_meta.c.updated_at).where(state_meta.c.key == key)):
                return
            due = _due(conn, tid)
            if not due:
                return
            sid, mid = due["sid"], due["mid"]
            effect = due.get("effect")
            if not effect:
                turn = store.get_turn(conn, tid)
                if not turn or turn["session_id"] != sid:
                    return
                evidence = store._json_object(turn["terminal_evidence_json"])
                if evidence.pop("quota_notice", None) != mid:
                    return
                store.save_quota_notice_evidence(conn, turn, evidence)
                released = _release(conn, sid, mid)
                if not released:
                    _forget(conn, tid, mid)
                    return
                # The drain can beat settlement. Give the first line its unread
                # mark now and let a later bind inherit the exact hand-over.
                effect = {"notice": released, "push": True}
                try:
                    with optional_step(conn):
                        if not _read(conn, sid):
                            _save(conn, sid, _first(conn, sid, released, turn["created_at"]))
                            effect = {"notice": released, "owed": released}
                except StepFailed:
                    effect = {"notice": released, "push": True}
                    logger.warning("Could not attach recovered quota receipt for Turn=%s", tid)
                effect = _record_effect(conn, turn, effect)
            elif effect.get("room"):
                from storage import quota_continuations as quota

                if (datetime.now(timezone.utc) >= datetime.fromisoformat(effect["expires"])
                        and not quota.pending(conn, sid)):
                    conn.execute(update(messages).where(messages.c.id == mid, messages.c.type == "quota_pending")
                                 .values(type="quota_diagnostic"))
                    _forget(conn, tid, mid)
                    return
                conn.execute(update(state_meta).where(state_meta.c.key == key).values(updated_at=store.turn_now_iso()))
            elif effect.get("expires") and datetime.now(timezone.utc) >= datetime.fromisoformat(effect["expires"]):
                _forget(conn, tid, mid)
                return
            else:
                conn.execute(update(state_meta).where(state_meta.c.key == key).values(updated_at=store.turn_now_iso()))
        publish(engine, sid, effect, schedule_room=schedule_room)
    except Exception:
        logger.warning("Quota notice still owed for Turn=%s", tid)


def drain(engine: Engine, cursor: str, grace: float, *, schedule_room=None) -> str:
    """Bound each existing Session recovery sweep, including Sessions still active."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=grace)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with engine.connect() as conn:
            page = conn.execute(select(state_meta.c.key, state_meta.c.updated_at).where(
                state_meta.c.key > (cursor or "quota_due:"), state_meta.c.key < "quota_due;",
            ).order_by(state_meta.c.key).limit(16)).all()
        for key, observed in page:
            if observed <= cutoff:
                recover(engine, key.split(":", 1)[1], observed=observed, schedule_room=schedule_room)
        return page[-1].key if len(page) == 16 else ""
    except Exception:
        logger.warning("Could not scan pending quota notices")
        return cursor


def publish(engine: Engine, sid: str, effect: Row, *, schedule_room=None) -> None:
    from core.message_mirror import _publish_event, _publish_session_message
    from core.web_push_notifications import maybe_notify_inbox_message
    from storage import messages_service, quota_notices

    if effect.get("room"):
        if schedule_room:
            schedule_room(sid, effect)
        return
    if effect.get("consumed"):
        quota_notices.publish(engine, effect["consumed"])
    if effect.get("joined"):
        quota_notices.publish(engine, effect["joined"], joined=True)
    if effect.get("owed") or effect.get("push"):
        try:
            owed = effect.get("owed")
            mid = owed or effect["notice"]
            with engine.connect() as conn:
                receipt = _read(conn, sid) if owed else {}
                stale = owed and (receipt.get("first") != owed or receipt.get("push") != "owed")
                row = messages_service.get_message(conn, mid, session_id=sid, include_local_error_detail=True,
                                                   plain_quota=False)
                inbox = messages_service.get_inbox_session(conn, sid)
            # False is definitive ineligibility, never an acknowledgement.
            scheduled = not stale and maybe_notify_inbox_message(row, inbox)
            from storage.agent_session_rows import reserve_write_lock, try_reserve_write_lock

            with engine.begin() as conn:
                # Normal workers wait out short writes rather than replaying a
                # delivered push. Restart settlement can run on the loop.
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    reserve_write_lock(conn)
                else:
                    if not try_reserve_write_lock(conn):
                        raise RuntimeError("quota push receipt writer busy")
                if owed and not stale:
                    conn.execute(text("""
                        UPDATE state_meta SET value_json=json_set(value_json, '$.push', :status), updated_at=:now
                        WHERE key=:key AND json_extract(value_json, '$.first')=:mid
                        AND json_extract(value_json, '$.push')='owed'
                    """), {"key": _key(sid), "mid": mid, "now": store.turn_now_iso(),
                           "status": "told" if scheduled else "ineligible"})
                if effect.get("due"):
                    _forget(conn, effect["due"], mid)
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
