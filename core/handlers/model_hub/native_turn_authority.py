"""Reconstruct a native request's principal and conversation cut from the owning Delivery, not HTTP."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from storage import message_deliveries as deliveries
from storage.db import get_cached_sqlite_engine
from storage.models import agent_events, agent_sessions, message_deliveries, messages, session_turns
from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY, resource_user_context_from_metadata
from storage.workbench_sessions_service import require_session_turn_authority


@dataclass(frozen=True, repr=False)
class TurnWitness:
    session: str
    turn: str
    delivery: str
    platform: str
    actor: str
    cut: str
    predecessor: str | None


def read_witness(session: str, turn: str, delivery: str, platform: str, actor: str) -> TurnWitness | None:
    """Both launch (claimed snapshot) and request (materialized input) must name the same initiating actor.

    Never guess at synthetic/delegated provenance. An unproved case simply retains full HTTP.
    """
    if not all(isinstance(v, str) and 0 < len(v) <= 512 for v in (session, turn, delivery, platform, actor)):
        return None
    t, s, d, m, e = session_turns.c, agent_sessions.c, message_deliveries.c, messages.c, agent_events.c
    try:
        with get_cached_sqlite_engine().connect() as conn:
            row = (
                conn.execute(
                    select(
                        s.scope_id,
                        s.session_anchor,
                        s.native_session_id,
                        t.created_at,
                        d.message_id,
                        d.snapshot_json,
                        d.snapshot_sha256,
                    )
                    .select_from(
                        session_turns.join(agent_sessions, s.id == t.session_id).join(
                            message_deliveries, d.id == t.initial_delivery_id
                        )
                    )
                    .where(
                        t.id == turn,
                        t.session_id == session,
                        t.backend == "vibey",
                        t.state.in_(deliveries.TURN_OWNER_STATES),
                        s.status == "active",
                        s.agent_backend == "vibey",
                        d.id == delivery,
                        d.turn_id == turn,
                        d.session_id == session,
                        d.turn_role == "initial",
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if row["message_id"]:
                origin = (
                    conn.execute(
                        select(m.platform, m.author, m.type, m.author_id, m.scope_id, m.metadata_json).where(
                            m.id == row["message_id"], m.session_id == session
                        )
                    )
                    .mappings()
                    .first()
                )
            else:
                origin = deliveries._verified_snapshot(dict(row))
            if (
                not origin
                or origin["author"] != "user"
                or origin["type"] != "user"
                or origin["platform"] != platform
                or origin["author_id"] != actor
                or origin["scope_id"] != row["scope_id"]
            ):
                return None
            if platform == "avibe":
                context = None
                if actor.startswith("remote:"):
                    metadata = json.loads(origin["metadata_json"])
                    snapshot = metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
                    if not isinstance(snapshot, dict) or actor != "remote:" + str(snapshot.get("sub") or ""):
                        return None
                    context = resource_user_context_from_metadata(metadata)
                    if context is None:
                        return None
                elif actor != "workbench":
                    return None
                require_session_turn_authority(conn, session, authorization_context=context)
            elif platform not in {"slack", "discord", "telegram", "feishu", "wechat"} or not row["scope_id"]:
                return None
            cut = [session, row["scope_id"], row["session_anchor"], row["native_session_id"]]
            for kind in ("context_edit", "context_compaction"):
                cut.append(
                    conn.scalar(
                        select(e.id)
                        .where(e.session_id == session, e.event_type == kind, e.context_seq.is_not(None))
                        .order_by(e.context_seq.desc())
                        .limit(1)
                    )
                )
            prior = conn.execute(
                select(t.id, t.terminal_outcome)
                .where(t.session_id == session, t.id != turn, t.created_at <= row["created_at"])
                .order_by(t.created_at.desc(), t.id.desc())
                .limit(1)
            ).first()
            return TurnWitness(
                session,
                turn,
                delivery,
                platform,
                actor,
                hashlib.sha256(json.dumps(cut).encode()).hexdigest(),
                prior.id if prior and prior.terminal_outcome == "completed" else None,
            )
    except (LookupError, PermissionError, ValueError, TypeError, RuntimeError, SQLAlchemyError, OSError):
        return None
