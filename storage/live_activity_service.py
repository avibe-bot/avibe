"""Durable tracking state; callers serialize mutations in the controller."""

from __future__ import annotations

from datetime import datetime
import json
import re
import uuid

from sqlalchemy import case, func, literal_column, or_, select, text

from core.web_push import NATIVE_PUSH_RELAY_ORIGIN
from storage import message_deliveries, project_access_service, rooms, web_push_service
from storage.agent_session_rows import (
    is_bot_session,
    is_partner_topic,
    visible_bot_session_agent_id,
)
from storage.models import (
    DELIVERY_SESSION_ORDER_PREDICATE,
    live_activity_partner_stretches as partner_stretches,
    live_activity_trackings as tracks,
    message_deliveries as deliveries_table,
    session_turns,
    vault_requests,
)

PHASE_MAP = {"completed": "done", "failed": "failed", "not_written": "failed", "canceled": "stopped"}
SCOPES = {"turn", "partner"}
PARTNER_QUIET_SECONDS = 20
EXPIRY_END_LEAD_SECONDS = 60
STRETCH_PREFIX = "stretch:"
STOP_REASONS = {
    "user_stopped", "dismissed", "system_ended", "logout", "account_switch", "instance_switch", "disabled", "replaced"
}
ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}\Z")
TOKEN_RE = re.compile(r"(?:[0-9a-f]{2}){8,256}\Z")
REGISTRATION_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")


def unix(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def get(conn, activity_id: str):
    row = conn.execute(select(tracks).where(tracks.c.activity_id == activity_id)).mappings().first()
    return dict(row) if row else None


def resolve_person(conn, session_id: str) -> tuple[str | None, bool]:
    """Resolve a room (main chat, partner topic, or temporary Session) to its Turn owner.

    Partner status requires current visible partner ownership on both main chats
    and topics, so removing a partner stops both consistently without affecting
    non-partner Sessions whose ids happen to start with ``ses_``.
    """
    if is_partner_topic(session_id):
        person = rooms.person_of(conn, session_id)
        if not person:
            return None, False
        return person, visible_bot_session_agent_id(conn, person) is not None
    if is_bot_session(conn, session_id):
        if visible_bot_session_agent_id(conn, session_id) is None:
            return None, False
        return session_id, True
    return session_id, False


def authorize_session(conn, session_id: str, *, authorization_context=None) -> dict:
    """Enforce Live Activity session access, denying Viewer-only Project reads on partner surfaces."""
    from storage.workbench_sessions_service import get_session

    session = get_session(conn, session_id, authorization_context=authorization_context)
    if authorization_context is not None:
        is_partner_surface = (
            is_partner_topic(session_id)
            or session.get("visibility") == "topic"
            or is_bot_session(conn, session_id)
        )
        if is_partner_surface and not project_access_service.can_read_partner_topic(conn, authorization_context):
            raise LookupError("session_unavailable")
    return session


def activity(row):
    scope = row.get("scope") or "turn"
    result = {
        "activity_id": row["activity_id"],
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "phase": row["last_phase"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "confirmed_at": row["confirmed_at"],
        "status": row["status"],
        "scope": scope,
        "partner": scope == "partner",
    }
    if row["pending_state"]:
        pending = json.loads(row["pending_state"])
        result.update({key: pending[key] for key in ("phase", "started_at", "ended_at")})
    return result


def subscription(conn, owner: str, registration: str):
    return web_push_service.get_enabled_by_endpoint(
        conn,
        user_key=owner,
        endpoint=f"{NATIVE_PUSH_RELAY_ORIGIN}/api/push/apns/{registration}",
    )


def _has_pending_vault(conn, session_ids: tuple[str, ...]) -> bool:
    unique = tuple(dict.fromkeys(sid for sid in session_ids if sid))
    if not unique:
        return False
    return (
        conn.execute(
            select(vault_requests.c.id)
            .where(
                vault_requests.c.status == "pending",
                or_(
                    case(
                        (
                            func.json_valid(vault_requests.c.requester) == 1,
                            func.json_extract(vault_requests.c.requester, "$.session_id"),
                        )
                    ).in_(unique),
                    case(
                        (
                            func.json_valid(vault_requests.c.delivery) == 1,
                            func.json_extract(vault_requests.c.delivery, "$.session_id"),
                        )
                    ).in_(unique),
                ),
            )
            .limit(1)
        ).first()
        is not None
    )


_PARTNER_DELIVERY_SQL = text(
    "SELECT id, session_id, state, turn_id, submitted_at, delivery_history_json "
    "FROM message_deliveries "
    f"WHERE session_id = :session_id AND ({DELIVERY_SESSION_ORDER_PREDICATE}) "
    "ORDER BY submitted_at, id"
)


def _next_partner_delivery(conn, person: str):
    """First live or queued delivery owned by ``person``, excluding explicit-Retry holds.

    Streams lazily over ``ix_message_deliveries_session_order`` (partial index on
    live states only), touching one row in the common case while including queued
    outage carries and inputs behind a steer fence.
    """
    result = conn.execute(_PARTNER_DELIVERY_SQL, {"session_id": person})
    try:
        for row in result.mappings():
            state = row["state"]
            if state == "claimed":
                if row["turn_id"] is None:
                    return dict(row)
                continue
            if state in ("reserved", "pending_steer", "steering", "reconciling_steer"):
                return dict(row)
            if state == "queued":
                row_dict = dict(row)
                if message_deliveries.requires_explicit_start_retry(row_dict):
                    continue
                return row_dict
        return None
    finally:
        result.close()


def _latest_partner_turn(conn, person: str):
    """Most recent Turn of ``person``, reverse-scanned on ``ix_session_turns_session_created``."""
    row = (
        conn.execute(
            select(session_turns, literal_column("session_turns.rowid").label("_rowid"))
            .where(session_turns.c.session_id == person)
            .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def _turn_by_id(conn, person: str, turn_id: str):
    row = (
        conn.execute(
            select(session_turns, literal_column("session_turns.rowid").label("_rowid"))
            .where(session_turns.c.session_id == person, session_turns.c.id == turn_id)
            .limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def _is_person_stop(turn: dict) -> bool:
    """Whether ``turn`` ended because the user pressed Stop themselves."""
    if turn.get("terminal_outcome") != "canceled":
        return False
    try:
        evidence = json.loads(turn.get("terminal_evidence_json") or "{}")
    except (TypeError, ValueError):
        evidence = {}
    if isinstance(evidence, dict):
        ending = evidence.get("ending")
        if isinstance(ending, dict) and ending.get("cause") == "person_stop":
            return True
    return bool(message_deliveries.person_stop_origin(turn))


def _get_stretch(conn, person: str):
    row = conn.execute(
        select(partner_stretches).where(partner_stretches.c.session_id == person).limit(1)
    ).mappings().first()
    return dict(row) if row else None


def _active_partner_stretch_id(conn, person: str, now: int, *, work_started_at: int | None = None) -> str:
    """Return the stable stretch ID for ``person``'s ongoing work, minting a new
    one only if no stretch exists or the previous stretch stayed quiet for at
    least ``PARTNER_QUIET_SECONDS`` before this work began (or ended via person Stop)."""
    existing = _get_stretch(conn, person)
    if existing is not None:
        quiet = existing["quiet_since"]
        ref_time = min(now, work_started_at) if work_started_at is not None else now
        if quiet is None or (ref_time - min(quiet, ref_time)) < PARTNER_QUIET_SECONDS:
            if quiet is not None:
                conn.execute(
                    partner_stretches.update()
                    .where(partner_stretches.c.session_id == person)
                    .values(quiet_since=None, updated_at=now)
                )
            return existing["stretch_id"]
    stretch_id = f"{STRETCH_PREFIX}{uuid.uuid4().hex}"
    if existing is None:
        conn.execute(
            partner_stretches.insert().values(
                session_id=person,
                stretch_id=stretch_id,
                quiet_since=None,
                updated_at=now,
            )
        )
    else:
        conn.execute(
            partner_stretches.update()
            .where(partner_stretches.c.session_id == person)
            .values(stretch_id=stretch_id, quiet_since=None, updated_at=now)
        )
    return stretch_id


def _sync_stretch_quiet(conn, person: str, quiet_since: int | None, now: int) -> None:
    existing = _get_stretch(conn, person)
    if existing is None or existing["quiet_since"] == quiet_since:
        return
    conn.execute(
        partner_stretches.update()
        .where(partner_stretches.c.session_id == person)
        .values(quiet_since=quiet_since, updated_at=now)
    )


def _retire_stretch(conn, person: str) -> None:
    conn.execute(partner_stretches.delete().where(partner_stretches.c.session_id == person))


def _partner_snapshot(
    conn,
    session_id: str,
    person: str,
    now: int,
    pending_question: bool,
    turn_id: str | None,
    *,
    started_at: int | None,
    quiet_since: int | None,
    allow_quiet: bool,
    existing_row: bool,
    mutate_stretch: bool = False,
):
    pending_vault = _has_pending_vault(conn, (session_id, person))
    live = message_deliveries.active_turn(conn, person)
    if live is not None:
        live_started = unix(live["started_at"] or live["created_at"])
        started = started_at if started_at is not None else live_started
        stretch_id = (
            _active_partner_stretch_id(conn, person, now, work_started_at=live_started)
            if mutate_stretch
            else (turn_id or live["id"])
        )
        return {
            "turn_id": stretch_id,
            "phase": "needsYou" if pending_question or pending_vault else "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "quiet_since": None,
        }

    queued = _next_partner_delivery(conn, person)
    if queued is not None:
        queued_started = unix(queued["submitted_at"])
        started = started_at if started_at is not None else queued_started
        stretch_id = (
            _active_partner_stretch_id(conn, person, now, work_started_at=queued_started)
            if mutate_stretch
            else (turn_id or f"{STRETCH_PREFIX}{queued['id']}")
        )
        return {
            "turn_id": stretch_id,
            "phase": "needsYou" if pending_question or pending_vault else "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "quiet_since": None,
        }

    if not allow_quiet:
        return None

    # Consistent handoff read: if another worker claimed the queue into a live
    # Turn between active_turn() and _next_partner_delivery(), treat that Turn
    # directly as live work rather than returning None and dropping tracking.
    latest = _latest_partner_turn(conn, person)
    if latest is not None and latest["state"] in ("starting", "active"):
        started = started_at if started_at is not None else unix(latest["started_at"] or latest["created_at"])
        if mutate_stretch:
            _sync_stretch_quiet(conn, person, None, now)
        return {
            "turn_id": turn_id or latest["id"],
            "phase": "needsYou" if pending_question or pending_vault else "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "quiet_since": None,
        }

    # Resolve the anchor Turn (if the caller passed a concrete turn_id rather than
    # a stretch_id) without letting an older Turn mask a newer Turn B.
    anchor_turn = None
    if isinstance(turn_id, str) and turn_id and not turn_id.startswith(STRETCH_PREFIX):
        anchor_turn = _turn_by_id(conn, person, turn_id)

    stretch_row = _get_stretch(conn, person)
    stretch_matches = bool(
        isinstance(turn_id, str)
        and turn_id.startswith(STRETCH_PREFIX)
        and stretch_row is not None
        and stretch_row["stretch_id"] == turn_id
    )

    chosen = None
    if latest is not None and latest["state"] == "terminal":
        if anchor_turn is not None:
            if latest["_rowid"] >= anchor_turn["_rowid"]:
                chosen = latest
            else:
                chosen = anchor_turn if anchor_turn["state"] == "terminal" else None
        else:
            ref_start = started_at if started_at is not None else (stretch_row["updated_at"] if stretch_matches else None)
            latest_end_ts = unix(latest["terminal_at"] or latest["created_at"])
            if ref_start is None or latest_end_ts >= ref_start:
                chosen = latest
    elif anchor_turn is not None and anchor_turn["state"] == "terminal":
        chosen = anchor_turn

    if not existing_row and chosen is None and not stretch_matches:
        return None

    if started_at is not None:
        started = started_at
    elif anchor_turn is not None:
        started = unix(anchor_turn["started_at"] or anchor_turn["created_at"])
    elif chosen is not None:
        started = unix(chosen["started_at"] or chosen["created_at"])
    else:
        started = stretch_row["updated_at"] if stretch_matches else now

    chosen_end = max(started, unix(chosen["terminal_at"] or chosen["created_at"])) if chosen is not None else max(started, now)

    # User-pressed Stop: end immediately with no 20 s quiet wait, and retire the
    # stretch so subsequent work mints a new stretch ID.
    if chosen is not None and _is_person_stop(chosen):
        if mutate_stretch:
            _retire_stretch(conn, person)
        return {
            "turn_id": turn_id or chosen["id"],
            "phase": "stopped",
            "started_at": started,
            "ended_at": chosen_end,
            "confirmed_at": max(started, now),
            "partner": True,
            "quiet_since": None,
        }

    # Durable 20-second quiet window with neither Turn nor runnable queue, uniform
    # across completed, failed, not_written, non-person canceled, and queue drain.
    if existing_row:
        effective_quiet_since = min(quiet_since, now) if quiet_since is not None else now
    else:
        effective_quiet_since = min(chosen_end, now)

    if mutate_stretch:
        _sync_stretch_quiet(conn, person, effective_quiet_since, now)

    if now - effective_quiet_since < PARTNER_QUIET_SECONDS:
        return {
            "turn_id": turn_id or (chosen["id"] if chosen is not None else ""),
            "phase": "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "quiet_since": effective_quiet_since,
        }

    final_phase = PHASE_MAP[chosen["terminal_outcome"]] if chosen is not None else "done"
    final_ended = chosen_end if chosen is not None else max(started, effective_quiet_since)
    return {
        "turn_id": turn_id or (chosen["id"] if chosen is not None else ""),
        "phase": final_phase,
        "started_at": started,
        "ended_at": final_ended,
        "confirmed_at": max(started, now),
        "partner": True,
        "quiet_since": effective_quiet_since,
    }


def snapshot(
    conn,
    session_id: str,
    now: int,
    pending_question: bool,
    turn_id: str | None = None,
    *,
    scope: str = "turn",
    started_at: int | None = None,
    quiet_since: int | None = None,
    allow_quiet: bool = True,
    existing_row: bool = True,
    mutate_stretch: bool = False,
):
    person, is_partner = resolve_person(conn, session_id)
    if person is None:
        return None
    if scope == "partner":
        if not is_partner:
            return None
        return _partner_snapshot(
            conn,
            session_id,
            person,
            now,
            pending_question,
            turn_id,
            started_at=started_at,
            quiet_since=quiet_since,
            allow_quiet=allow_quiet,
            existing_row=existing_row,
            mutate_stretch=mutate_stretch,
        )

    if turn_id:
        turn_row = (
            conn.execute(
                select(session_turns)
                .where(session_turns.c.session_id == person, session_turns.c.id == turn_id)
                .limit(1)
            )
            .mappings()
            .first()
        )
        turn = dict(turn_row) if turn_row else None
    else:
        turn = message_deliveries.active_turn(conn, person)
    if turn is None:
        return None
    terminal = turn["state"] == "terminal"
    # Temporary Agents and legacy turn-scoped callers keep active-only admission.
    if not terminal and turn["state"] != "active":
        return None
    pending_vault = _has_pending_vault(conn, (session_id, person))
    started = started_at if started_at is not None else unix(turn["started_at"] or turn["created_at"])
    return {
        "turn_id": turn["id"],
        "phase": PHASE_MAP[turn["terminal_outcome"]]
        if terminal
        else ("needsYou" if pending_question or pending_vault else "working"),
        "started_at": started,
        "ended_at": max(started, unix(turn["terminal_at"])) if terminal else None,
        "confirmed_at": max(started, now),
        "partner": is_partner,
        "quiet_since": None,
    }


def update(conn, activity_id: str, **values):
    conn.execute(tracks.update().where(tracks.c.activity_id == activity_id).values(**values))


def stop(conn, activity_id: str, reason: str, now: int):
    result = conn.execute(
        tracks.update()
        .where(
            tracks.c.activity_id == activity_id,
            tracks.c.status == "tracking",
        )
        .values(
            status="stopped", stop_reason=reason, confirmed_at=now, quiet_since=None,
            pending_state=tracks.c.pending_state if reason == "token_gone" else None, updated_at=now,
        )
    )
    return bool(result.rowcount)


def response(code=200, **body):
    return {"status_code": code, "body": {"ok": code < 400, **body}}


def handle(conn, operation: str, owner: str, activity_id: str, payload: dict, now: int, pending_question: bool):
    if operation == "turn":
        requested_scope = payload.get("scope", "turn")
        if not isinstance(requested_scope, str) or requested_scope not in SCOPES:
            return response(400, error="invalid_request")
        person, is_partner = resolve_person(conn, payload["session_id"])
        if person is None:
            return response(409, error="no_active_turn")
        effective_scope = "partner" if (requested_scope == "partner" and is_partner) else "turn"
        state = snapshot(
            conn,
            payload["session_id"],
            now,
            pending_question,
            scope=effective_scope,
            allow_quiet=False,
            existing_row=False,
            mutate_stretch=(effective_scope == "partner"),
        )
        if state is None:
            return response(409, error="no_active_turn")
        turn_body = {k: v for k, v in state.items() if k not in ("ended_at", "quiet_since")}
        return response(session_id=payload["session_id"], turn=turn_body)
    if not isinstance(activity_id, str) or not ID_RE.fullmatch(activity_id):
        return response(400, error="invalid_request")
    row = get(conn, activity_id)
    if operation == "delete":
        if (
            set(payload) != {"reason"}
            or not isinstance(payload.get("reason"), str)
            or payload["reason"] not in STOP_REASONS
        ):
            return response(400, error="invalid_request")
        stopped = bool(row and row["owner_user_key"] == owner and stop(conn, activity_id, payload["reason"], now))
        return response(stopped=stopped)
    if operation == "get":
        if row is None or row["owner_user_key"] != owner:
            return response(404, error="not_found")
        result = activity(row)
        if row["status"] == "tracking":
            if now >= row["expires_at"]:
                stop(conn, activity_id, "expired", now)
                result = activity(get(conn, activity_id))
            elif result["ended_at"] is None:
                state = snapshot(
                    conn,
                    row["session_id"],
                    now,
                    pending_question,
                    row["turn_id"],
                    scope=row["scope"],
                    started_at=row["started_at"],
                    quiet_since=row["quiet_since"],
                    existing_row=True,
                    mutate_stretch=(row["scope"] == "partner"),
                )
                if state:
                    if row["scope"] == "partner" and state.get("quiet_since") != row["quiet_since"]:
                        update(conn, activity_id, quiet_since=state.get("quiet_since"), updated_at=now)
                    result.update({key: state[key] for key in ("phase", "started_at", "ended_at", "confirmed_at")})

        result["confirmed_at"] = max(result["confirmed_at"], now)
        return response(activity=result)
    required_put_keys = {"session_id", "turn_id", "push_registration_id", "activity_token", "requested_at"}
    if operation != "put" or not required_put_keys.issubset(payload) or not set(payload).issubset(required_put_keys | {"scope"}):
        return response(400, error="invalid_request")
    requested_scope = payload.get("scope", "turn")
    if not isinstance(requested_scope, str) or requested_scope not in SCOPES:
        return response(400, error="invalid_request")
    if not all(
        isinstance(payload[key], str) and 0 < len(payload[key]) <= 512
        for key in ("session_id", "turn_id", "push_registration_id", "activity_token")
    ) or not (
        TOKEN_RE.fullmatch(payload["activity_token"])
        and REGISTRATION_RE.fullmatch(payload["push_registration_id"])
        and type(payload["requested_at"]) is int
        and payload["requested_at"] <= now + 300
    ):
        return response(400, error="invalid_request")
    person, is_partner = resolve_person(conn, payload["session_id"])
    if requested_scope == "partner" and not is_partner:
        return response(400, error="invalid_request")
    if subscription(conn, owner, payload["push_registration_id"]) is None:
        return response(403, error="registration_not_owned")
    if row and (
        row["owner_user_key"] != owner
        or row["scope"] != requested_scope
        or any(
            row[key] != payload[key]
            for key in (
                "session_id",
                "turn_id",
                "push_registration_id",
                "requested_at",
            )
        )
    ):
        return response(409, error="activity_conflict")
    if now >= payload["requested_at"] + 28800:
        if row:
            stop(conn, activity_id, "expired", now)
        return response(409, error="activity_expired")
    can_revive = bool(
        row and row["status"] == "stopped" and row["stop_reason"] == "token_gone"
        and row["activity_token"] != payload["activity_token"]
    )
    if row and row["status"] != "tracking" and not can_revive:
        if row["status"] == "ended":
            return response(409, error="turn_not_active", activity=activity(row))
        return response(activity=activity(row))
    state = snapshot(
        conn,
        payload["session_id"],
        now,
        pending_question,
        payload["turn_id"],
        scope=requested_scope,
        started_at=row["started_at"] if row else None,
        quiet_since=row["quiet_since"] if row else None,
        existing_row=row is not None,
        mutate_stretch=(requested_scope == "partner"),
    )
    if state is None:
        return response(409, error="turn_not_active")
    terminal = state["ended_at"] is not None
    if can_revive and terminal:
        return response(activity=activity(row))
    next_quiet_since = state.get("quiet_since") if requested_scope == "partner" and not terminal else None
    if row:
        # Rotation never acknowledges an unsent phase, consumes a heartbeat, or extends the lifetime.
        update(
            conn,
            activity_id,
            activity_token=payload["activity_token"],
            quiet_since=next_quiet_since,
            updated_at=now,
        )
        if terminal:
            update(
                conn, activity_id, status="ended", last_phase=state["phase"],
                confirmed_at=state["confirmed_at"], ended_at=state["ended_at"],
                quiet_since=None, pending_state=None, retry_count=0, retry_at=0,
            )
        elif can_revive:
            update(conn, activity_id, status="tracking", stop_reason=None, retry_count=0, retry_at=0)
    else:
        conn.execute(
            tracks.update()
            .where(
                tracks.c.push_registration_id == payload["push_registration_id"],
                tracks.c.status == "tracking",
            )
            .values(status="stopped", stop_reason="replaced", confirmed_at=now, quiet_since=None, pending_state=None, updated_at=now)
        )
        conn.execute(
            tracks.insert().values(
                activity_id=activity_id,
                owner_user_key=owner,
                session_id=payload["session_id"],
                turn_id=payload["turn_id"],
                push_registration_id=payload["push_registration_id"],
                activity_token=payload["activity_token"],
                requested_at=payload["requested_at"],
                scope=requested_scope,
                quiet_since=next_quiet_since,
                status="ended" if terminal else "tracking",
                last_phase=state["phase"],
                started_at=state["started_at"],
                ended_at=state["ended_at"],
                last_timestamp=now,
                confirmed_at=state["confirmed_at"],
                created_at=now,
                updated_at=now,
                expires_at=payload["requested_at"] + 28800,
            )
        )
    result = activity(get(conn, activity_id))
    # The caller applies current state locally. Existing rows retain publisher delivery state.
    result.update({key: state[key] for key in ("phase", "started_at", "ended_at", "confirmed_at")})
    if terminal:
        result["status"] = "ended"
        return response(409, error="turn_not_active", activity=result)
    return response(activity=result)
