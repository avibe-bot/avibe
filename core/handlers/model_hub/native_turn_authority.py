"""Bind a native request to the instance's live Session, claimed Turn and conversation cut."""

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
    input_provenance: str  # Consistency of this Turn's Delivery across materialization; never part of the socket key.
    cut: str
    predecessor: str | None
    first_bind_cut: str | None = None  # Expected transition only; never a cut authorized for a send.

    @property
    def input_owner(self) -> tuple[str, str, str, str]:
        """The live Turn's input authority, independent of the context it may have edited."""
        return self.session, self.turn, self.delivery, self.input_provenance


def _input_provenance(conn, session, origin):
    """Check the authority recorded on this input, including a queued Harness input."""
    metadata = json.loads(origin["metadata_json"])
    if not isinstance(metadata, dict):
        return None
    platform, actor = origin["platform"], origin["author_id"]
    remote = platform == "avibe" and isinstance(actor, str) and actor.startswith("remote:")
    provenance = deliveries.scheduled_delivery_provenance({"source": origin["source"], "metadata": metadata})
    nested = provenance["platform_specific"].get("message_metadata") if provenance else None
    key = RESOURCE_USER_CONTEXT_METADATA_KEY
    snapshots = [m[key] for m in (metadata, nested) if isinstance(m, dict) and key in m]
    if snapshots:
        snapshot = snapshots[0]
        if (not isinstance(snapshot, dict) or any(other != snapshot for other in snapshots[1:])
                or (remote and (not snapshot.get("sub") or actor != "remote:" + str(snapshot["sub"])))):
            return None
        context = resource_user_context_from_metadata({key: snapshot})
        if context is None:
            return None
        require_session_turn_authority(conn, session, authorization_context=context)
    elif remote:
        return None  # Never substitute local authority for a recorded remote actor.
    elif platform == "avibe" and actor == "workbench":
        require_session_turn_authority(conn, session)
    # Only who acts, and where. How the line is shown (its type, author and source) changes within the Turn: what goes on
    # after a quota is queued as `harness`, written hidden and shown once there is progress.
    facts = (origin["scope_id"], platform, actor, snapshots[:1])
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()


def read_witness(session: str, turn: str, delivery: str, require_materialized: bool = False) -> TurnWitness | None:
    """Admission belongs to the instance's dispatched Turn, not the producer of its input."""
    if not all(isinstance(v, str) and 0 < len(v) <= 512 for v in (session, turn, delivery)):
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
            if row is None or (require_materialized and not row["message_id"]):
                return None
            if row["message_id"]:
                origin = (
                    conn.execute(
                        select(m.session_id, m.platform, m.author_id, m.scope_id, m.source, m.metadata_json).where(
                            m.id == row["message_id"], m.session_id == session
                        )
                    )
                    .mappings()
                    .first()
                )
            else:
                origin = deliveries.initial_as_written(conn, turn)
            if not origin or origin["session_id"] != session or origin["scope_id"] != row["scope_id"]:
                return None
            input_provenance = _input_provenance(conn, session, origin)
            if input_provenance is None:
                return None
            boundaries = []
            for kind in ("context_edit", "context_compaction"):
                boundaries.append(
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

            def cut(native_id):
                parts = [session, row["scope_id"], row["session_anchor"], native_id, *boundaries]
                return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

            return TurnWitness(
                session,
                turn,
                delivery,
                input_provenance,
                cut(row["native_session_id"]),
                prior.id if prior and prior.terminal_outcome == "completed" else None,
                cut(session) if not row["native_session_id"] else None,
            )
    except (LookupError, PermissionError, ValueError, TypeError, RuntimeError, SQLAlchemyError, OSError):
        return None
