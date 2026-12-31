"""Durable tracking state; callers serialize mutations in the controller."""

from __future__ import annotations

from datetime import datetime
import json
import re

from sqlalchemy import case, func, or_, select

from core.web_push import NATIVE_PUSH_RELAY_ORIGIN
from storage import (
    live_activity_stretches as stretches,
    message_deliveries,
    project_access_service,
    rooms,
    web_push_service,
)
from storage.agent_session_rows import (
    is_bot_session,
    is_partner_topic,
    visible_bot_session_agent_id,
)
from storage.models import (
    live_activity_trackings as tracks,
    session_turns,
    vault_requests,
)

PHASE_MAP = stretches.PHASE_MAP
SCOPES = {"turn", "partner"}
PARTNER_QUIET_SECONDS = stretches.PARTNER_QUIET_SECONDS
EXPIRY_END_LEAD_SECONDS = 60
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


def snapshot(
    conn,
    session_id: str,
    now: int,
    pending_question: bool,
    turn_id: str | None = None,
    *,
    scope: str = "turn",
    started_at: int | None = None,
):
    person, is_partner = resolve_person(conn, session_id)
    if person is None:
        return None
    pending_vault = _has_pending_vault(conn, (session_id, person))
    needs_you = bool(pending_question or pending_vault)

    if scope == "partner":
        if not is_partner:
            return None
        if turn_id is None:
            evaluated = stretches.offer_current_stretch(conn, person, now, needs_you)
        else:
            evaluated = stretches.follow_stretch(
                conn, person, turn_id, now, needs_you, started_at_override=started_at
            )
        if evaluated is None:
            return None
        return {
            "turn_id": evaluated.stretch_id,
            "phase": evaluated.phase,
            "started_at": evaluated.started_at,
            "ended_at": evaluated.ended_at,
            "confirmed_at": evaluated.confirmed_at,
            "partner": True,
        }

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
        )
        if state is None:
            return response(409, error="no_active_turn")
        turn_body = {k: v for k, v in state.items() if k != "ended_at"}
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
    )
    if state is None:
        return response(409, error="turn_not_active")
    terminal = state["ended_at"] is not None
    if can_revive and terminal:
        return response(activity=activity(row))
    if row:
        # Rotation never acknowledges an unsent phase, consumes a heartbeat, or extends the lifetime.
        update(conn, activity_id, activity_token=payload["activity_token"], updated_at=now)
        if terminal:
            update(
                conn, activity_id, status="ended", last_phase=state["phase"],
                confirmed_at=state["confirmed_at"], ended_at=state["ended_at"],
                pending_state=None, retry_count=0, retry_at=0,
            )
        elif can_revive:
            update(conn, activity_id, status="tracking", stop_reason=None, retry_count=0, retry_at=0)
    else:
        # A brand-new PUT for an already-ended stretch must NEVER displace another
        # active tracking row on this push registration.
        if not terminal:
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
