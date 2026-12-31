"""Durable tracking state; callers serialize mutations in the controller."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import re

from sqlalchemy import case, func, or_, select, text

logger = logging.getLogger(__name__)

from core.web_push import NATIVE_PUSH_RELAY_ORIGIN
from storage import message_deliveries, project_access_service, rooms, web_push_service
from storage.agent_session_rows import (
    is_bot_session,
    visible_bot_session_agent_id,
)
from storage.models import (
    DELIVERY_SESSION_ORDER_PREDICATE,
    live_activity_trackings as tracks,
    session_turns,
    vault_requests,
)

PHASE_MAP = {"completed": "done", "failed": "failed", "not_written": "failed", "canceled": "stopped"}
SCOPES = {"turn", "partner"}
PARTNER_QUIET_SECONDS = 20
PARTNER_DELIVERY_PAGE_SIZE = 50
PARTNER_DELIVERY_SCAN_LIMIT = 1000
PARTNER_TURN_PREFIX = "partner:"
EXPIRY_END_LEAD_SECONDS = 60
STOP_REASONS = {
    "user_stopped", "dismissed", "system_ended", "logout", "account_switch", "instance_switch", "disabled", "replaced"
}
ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}\Z")
TOKEN_RE = re.compile(r"(?:[0-9a-f]{2}){8,256}\Z")
REGISTRATION_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")

_PARTNER_DELIVERY_SQL = text(
    "SELECT id, session_id, state, turn_id, submitted_at, delivery_history_json "
    "FROM message_deliveries "
    f"WHERE session_id = :session_id AND ({DELIVERY_SESSION_ORDER_PREDICATE}) "
    "ORDER BY submitted_at, id "
    "LIMIT :page_size"
)

_PARTNER_DELIVERY_PAGE_SQL = text(
    "SELECT id, session_id, state, turn_id, submitted_at, delivery_history_json "
    "FROM message_deliveries "
    f"WHERE session_id = :session_id AND ({DELIVERY_SESSION_ORDER_PREDICATE}) "
    "AND (submitted_at, id) > (:after_at, :after_id) "
    "ORDER BY submitted_at, id "
    "LIMIT :page_size"
)

_PARTNER_ACTIVE_TURN_COLUMNS = (
    session_turns.c.id,
    session_turns.c.state,
    session_turns.c.created_at,
    session_turns.c.started_at,
)

_LATEST_TURN_COLUMNS = (
    session_turns.c.id,
    session_turns.c.state,
    session_turns.c.terminal_outcome,
    session_turns.c.terminal_evidence_json,
    session_turns.c.control_mode,
    session_turns.c.control_receipt_json,
    session_turns.c.created_at,
    session_turns.c.started_at,
    session_turns.c.terminal_at,
)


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
    here = rooms.place(conn, session_id)
    if here.topic is not None:
        if not here.person:
            return None, False
        return here.person, visible_bot_session_agent_id(conn, here.person) is not None
    if is_bot_session(conn, session_id):
        if visible_bot_session_agent_id(conn, session_id) is None:
            return None, False
        return session_id, True
    return session_id, False


def authorize_session(conn, session_id: str, *, authorization_context=None) -> dict:
    """Enforce Live Activity session access: partner cards require reading that partner's MAIN CHAT."""
    from storage.workbench_sessions_service import get_session

    session = get_session(conn, session_id, authorization_context=authorization_context)
    here = rooms.place(conn, session_id)
    is_partner_surface = (
        here.topic is not None
        or session.get("visibility") == "topic"
        or is_bot_session(conn, session_id)
    )
    if is_partner_surface:
        if authorization_context is not None and not project_access_service.can_read_partner_topic(
            conn, authorization_context
        ):
            raise LookupError("session_unavailable")
        person, is_partner = resolve_person(conn, session_id)
        if not is_partner or person is None:
            raise LookupError("partner_unavailable")
        if person != session_id:
            get_session(conn, person, authorization_context=authorization_context)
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


def _is_person_stop(turn: dict) -> bool:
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


def _partner_active_turn_stmt(person: str):
    return (
        select(*_PARTNER_ACTIVE_TURN_COLUMNS)
        .where(session_turns.c.session_id == person)
        .where(message_deliveries.live_turn_predicate())
        .limit(1)
    )


def _partner_active_turn(conn, person: str) -> dict | None:
    """Narrow active/starting Turn lookup on ``uq_session_turns_live_session``."""
    row = conn.execute(_partner_active_turn_stmt(person)).mappings().first()
    return dict(row) if row else None


def _next_runnable_delivery(conn, person: str) -> dict | None:
    """First live or runnable queued delivery owned by ``person``, paged on ``ix_message_deliveries_session_order``.

    Steps past excluded held rows (explicit-Retry holds and non-outage parked carries) in keyset-paged
    batches of ``PARTNER_DELIVERY_PAGE_SIZE`` (50) up to ``PARTNER_DELIVERY_SCAN_LIMIT`` (1,000) rows.
    Beyond 1,000 excluded rows without finding runnable work, logs one warning and returns ``None``
    (busy unknown = no card).
    """
    scanned = 0
    after_at: str | None = None
    after_id: str | None = None
    while scanned < PARTNER_DELIVERY_SCAN_LIMIT:
        batch_size = min(PARTNER_DELIVERY_PAGE_SIZE, PARTNER_DELIVERY_SCAN_LIMIT - scanned)
        if after_at is None:
            rows = conn.execute(
                _PARTNER_DELIVERY_SQL,
                {"session_id": person, "page_size": batch_size},
            ).mappings().all()
        else:
            rows = conn.execute(
                _PARTNER_DELIVERY_PAGE_SQL,
                {
                    "session_id": person,
                    "after_at": after_at,
                    "after_id": after_id,
                    "page_size": batch_size,
                },
            ).mappings().all()
        if not rows:
            return None
        for mapping in rows:
            scanned += 1
            state = mapping["state"]
            if state == "claimed":
                if mapping["turn_id"] is None:
                    return dict(mapping)
                continue
            if state in ("reserved", "pending_steer", "steering", "reconciling_steer"):
                return dict(mapping)
            if state == "queued":
                row = dict(mapping)
                if message_deliveries.requires_explicit_start_retry(row):
                    continue
                if message_deliveries.waiting_for_external_input(row):
                    if message_deliveries.outage_route(conn, row) is None:
                        continue
                return row
        if len(rows) < batch_size:
            return None
        last = rows[-1]
        after_at = last["submitted_at"]
        after_id = last["id"]
    logger.warning(
        "Partner %s live-activity delivery scan reached %d excluded rows without runnable work; treating busy as unknown",
        person,
        scanned,
    )
    return None


def _latest_partner_turn_stmt(person: str):
    return (
        select(*_LATEST_TURN_COLUMNS)
        .where(session_turns.c.session_id == person)
        .order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc())
        .limit(1)
    )


def _latest_partner_turn(conn, person: str) -> dict | None:
    """Single newest Turn of ``person`` on ``ix_session_turns_session_created``."""
    row = conn.execute(_latest_partner_turn_stmt(person)).mappings().first()
    return dict(row) if row else None


def _partner_busy(conn, person: str) -> tuple[dict | None, dict | None]:
    """Two bounded, indexed yes/no questions: active/starting Turn, or runnable queued delivery (<=50 rows)."""
    live = _partner_active_turn(conn, person)
    if live is not None:
        return live, None
    return None, _next_runnable_delivery(conn, person)


def partner_snapshot(
    conn,
    session_id: str,
    person: str,
    now: int,
    needs_you: bool,
    *,
    mode: str,
    started_at: int | None = None,
    last_busy_at: int | None = None,
    last_turn_id: str | None = None,
) -> dict | None:
    """Compute a partner's Live Activity state without history walks.

    ``mode``:
      - ``"offer"`` (GET /turn): busy right now -> returns ``partner:<person>``; else ``None``.
      - ``"put"`` (new PUT): accepted if busy right now or newest Turn ended <20 s ago (not person_stop);
        returns ``None`` otherwise (refused with 409).
      - ``"track"`` (tick / GET /<id> / rotation PUT): updates ``last_busy_at``, folds in short work
        completed between ticks (counting each terminal Turn at most once via ``last_turn_id`` so a
        future ``terminal_at`` after a clock step back never extends quiet), ends immediately on
        ``person_stop`` (when nothing else waits), or after 20 s of quiet using the newest Turn's outcome.
    """
    partner_turn_id = f"{PARTNER_TURN_PREFIX}{person}"
    live, queued = _partner_busy(conn, person)

    if live is not None or queued is not None:
        since = unix(live["started_at"] or live["created_at"]) if live is not None else unix(queued["submitted_at"])
        started = started_at if started_at is not None else since
        next_turn_id = last_turn_id
        if mode == "put" and next_turn_id is None:
            if live is not None:
                next_turn_id = "pre:"
            else:
                prev = _latest_partner_turn(conn, person)
                prev_id = prev["id"] if (prev is not None and prev["state"] == "terminal") else ""
                next_turn_id = f"pre:{prev_id}"
        return {
            "turn_id": partner_turn_id,
            "phase": "needsYou" if needs_you else "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "last_busy_at": now,
            "last_turn_id": next_turn_id,
        }

    if mode == "offer":
        return None

    latest = _latest_partner_turn(conn, person)
    if latest is not None and latest["state"] in ("starting", "active"):
        since = unix(latest["started_at"] or latest["created_at"])
        started = started_at if started_at is not None else since
        return {
            "turn_id": partner_turn_id,
            "phase": "needsYou" if needs_you else "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "last_busy_at": now,
            "last_turn_id": last_turn_id,
        }

    latest_terminal = latest if (latest is not None and latest["state"] == "terminal") else None
    latest_end = unix(latest_terminal["terminal_at"]) if latest_terminal is not None else None
    latest_person_stop = bool(latest_terminal is not None and _is_person_stop(latest_terminal))

    if mode == "put":
        # Accepted when busy (handled above) or newest Turn ended within 20 s (and was not person_stop).
        if latest_terminal is None or latest_end is None or latest_person_stop:
            return None
        clamped_end = min(latest_end, now)
        if now - clamped_end >= PARTNER_QUIET_SECONDS:
            return None
        started = started_at if started_at is not None else unix(latest_terminal["started_at"] or latest_terminal["created_at"])
        return {
            "turn_id": partner_turn_id,
            "phase": "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "last_busy_at": clamped_end,
            "last_turn_id": latest_terminal["id"],
        }

    # mode == "track": standing card (tick / GET /<id> / token rotation).
    started = started_at if started_at is not None else now
    # Clock stepped back: a future last_busy_at is pulled back to now.
    effective_busy = min(last_busy_at, now) if last_busy_at is not None else now
    seen_turn_id = last_turn_id

    # Work completed between two ticks counts ONCE per terminal Turn: take min(terminal_at, now)
    # the first time that Turn is seen and remember its id so a future terminal_at after a
    # backward clock step never keeps moving last_busy_at forward on later ticks.
    # Associate the terminal Turn independently of terminal_at >= started_at so a backward clock
    # step while a Turn runs (making terminal_at < started_at) still preserves failed/stopped
    # outcomes while excluding pre-existing terminal Turns recorded as "pre:<id>" at PUT time.
    recent_turn = None
    if latest_terminal is not None and latest_end is not None:
        latest_start = unix(latest_terminal["started_at"] or latest_terminal["created_at"])
        is_preexisting = seen_turn_id == f"pre:{latest_terminal['id']}"
        belongs_to_card = (
            not is_preexisting
            and (
                (seen_turn_id is not None and (seen_turn_id == latest_terminal["id"] or seen_turn_id.startswith("pre:")))
                or latest_end >= started
                or latest_start >= started
            )
        )
        if belongs_to_card:
            recent_turn = latest_terminal
            if latest_terminal["id"] != seen_turn_id:
                clamped_latest_end = min(latest_end, now)
                if clamped_latest_end > effective_busy:
                    effective_busy = clamped_latest_end
                seen_turn_id = latest_terminal["id"]

    # Person-pressed Stop with nothing else waiting: end immediately (no 20 s wait).
    if recent_turn is not None and latest_person_stop:
        ended = max(started, min(latest_end or now, now))
        return {
            "turn_id": partner_turn_id,
            "phase": "stopped",
            "started_at": started,
            "ended_at": ended,
            "confirmed_at": max(started, now, ended),
            "partner": True,
            "last_busy_at": effective_busy,
            "last_turn_id": seen_turn_id,
        }

    if now - effective_busy < PARTNER_QUIET_SECONDS:
        return {
            "turn_id": partner_turn_id,
            "phase": "working",
            "started_at": started,
            "ended_at": None,
            "confirmed_at": max(started, now),
            "partner": True,
            "last_busy_at": effective_busy,
            "last_turn_id": seen_turn_id,
        }

    # Quiet for >= 20 s: end with newest Turn's outcome (or clean done if queue-only).
    phase = PHASE_MAP[recent_turn["terminal_outcome"]] if recent_turn is not None else "done"
    ended = max(started, effective_busy)
    return {
        "turn_id": partner_turn_id,
        "phase": phase,
        "started_at": started,
        "ended_at": ended,
        "confirmed_at": max(started, now, ended),
        "partner": True,
        "last_busy_at": effective_busy,
        "last_turn_id": seen_turn_id,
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
    last_busy_at: int | None = None,
    last_turn_id: str | None = None,
    partner_mode: str = "track",
):
    person, is_partner = resolve_person(conn, session_id)
    if person is None:
        return None
    pending_vault = _has_pending_vault(conn, (session_id, person))
    needs_you = bool(pending_question or pending_vault)

    if scope == "partner":
        if not is_partner:
            return None
        return partner_snapshot(
            conn,
            session_id,
            person,
            now,
            needs_you,
            mode=partner_mode,
            started_at=started_at,
            last_busy_at=last_busy_at,
            last_turn_id=last_turn_id,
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
    started = started_at if started_at is not None else unix(turn["started_at"] or turn["created_at"])
    return {
        "turn_id": turn["id"],
        "phase": PHASE_MAP[turn["terminal_outcome"]]
        if terminal
        else ("needsYou" if needs_you else "working"),
        "started_at": started,
        "ended_at": max(started, unix(turn["terminal_at"])) if terminal else None,
        "confirmed_at": max(started, now),
        "partner": is_partner,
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
            status="stopped", stop_reason=reason, confirmed_at=now,
            pending_state=tracks.c.pending_state if reason == "token_gone" else None, updated_at=now,
        )
    )
    return bool(result.rowcount)


def response(code=200, **body):
    return {"status_code": code, "body": {"ok": code < 400, **body}}


def handle(
    conn,
    operation: str,
    owner: str,
    activity_id: str,
    payload: dict,
    now: int,
    pending_question: bool,
    *,
    precomputed_state: dict | None = None,
    has_precomputed_state: bool = False,
):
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
            partner_mode="offer",
        )
        if state is None:
            return response(409, error="no_active_turn")
        turn_body = {k: v for k, v in state.items() if k not in ("ended_at", "last_busy_at", "last_turn_id")}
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
                    last_busy_at=row.get("last_busy_at"),
                    last_turn_id=row.get("last_turn_id"),
                    partner_mode="track",
                )
                if state:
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
    if not has_precomputed_state:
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

    if has_precomputed_state:
        state = precomputed_state
    else:
        state = snapshot(
            conn,
            payload["session_id"],
            now,
            pending_question,
            payload["turn_id"],
            scope=requested_scope,
            started_at=row["started_at"] if row else None,
            last_busy_at=row.get("last_busy_at") if row else None,
            last_turn_id=row.get("last_turn_id") if row else None,
            partner_mode="track" if row else "put",
        )
    if state is None:
        return response(409, error="turn_not_active")
    terminal = state["ended_at"] is not None
    if can_revive and terminal:
        return response(activity=activity(row))
    next_last_busy = state.get("last_busy_at") if requested_scope == "partner" else None
    next_last_turn = state.get("last_turn_id") if requested_scope == "partner" else None
    if row:
        # Rotation never acknowledges an unsent phase, consumes a heartbeat, or extends the lifetime.
        update(
            conn,
            activity_id,
            activity_token=payload["activity_token"],
            last_busy_at=next_last_busy,
            last_turn_id=next_last_turn,
            updated_at=now,
        )
        if terminal:
            update(
                conn, activity_id, status="ended", last_phase=state["phase"],
                confirmed_at=state["confirmed_at"], ended_at=state["ended_at"],
                pending_state=None, retry_count=0, retry_at=0,
            )
        elif can_revive:
            update(conn, activity_id, status="tracking", stop_reason=None, retry_count=0, retry_at=0)
    else:
        # An older request (requested_at) never replaces a newer tracking card of the same phone.
        if not terminal:
            newer = conn.execute(
                select(tracks.c.activity_id)
                .where(
                    tracks.c.push_registration_id == payload["push_registration_id"],
                    tracks.c.status == "tracking",
                    tracks.c.requested_at > payload["requested_at"],
                )
                .limit(1)
            ).first()
            if newer is not None:
                return response(409, error="turn_not_active")
            conn.execute(
                tracks.update()
                .where(
                    tracks.c.push_registration_id == payload["push_registration_id"],
                    tracks.c.status == "tracking",
                )
                .values(status="stopped", stop_reason="replaced", confirmed_at=now, pending_state=None, updated_at=now)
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
                last_busy_at=next_last_busy,
                last_turn_id=next_last_turn,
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
