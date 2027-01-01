"""The model view of inputs handed to a later Turn, independent of queue state.

The carry edge, not a failed terminal outcome or matching user text, supersedes
one materialized occurrence. Read these edges inside the transcript snapshot.
"""
from __future__ import annotations

import hashlib
import json
import logging
from bisect import bisect_left
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from typing import Iterable

from sqlalchemy import select, text
from sqlalchemy.engine import Connection

from core.agent_core.harness.projection import is_reset_payload
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import TextBlock, UserMessage
from core.read_attribution import track_read_op
from storage.context_boundary import Boundary, base_rows, latest
from storage.models import agent_sessions, message_deliveries, messages, session_turns

logger = logging.getLogger(__name__)
_WITHDRAWAL_NOTE = '[A message was here. It was withdrawn after the work below had begun.]'


@lru_cache(maxsize=None)
def _opaque(row_id: str) -> None:
    # Once per opaque historical row in this process. Never emit an id, text or attachment.
    logger.warning("Legacy carry projection retained an inseparable mixed input (count=1)")


@dataclass
class CarryProjection:
    conn: Connection
    # Edge identities certify the prefix without decoding compacted-away input bodies.
    occurrences: dict[str, tuple[int, tuple[str, ...]]] = field(default_factory=dict)
    replacements: dict[str, UserMessage | None] = field(default_factory=dict)
    withdrawn: set[str] = field(default_factory=set)
    boundary: Boundary | None = None
    chain: tuple = ()

    @property
    def floor(self) -> int:
        return self.boundary.seq if self.boundary else 0

    @cached_property
    def base(self) -> dict[int, ContextEntry]:
        return base_rows(self.conn, self.chain, self.boundary) if self.boundary else {}

    @property
    def identity(self) -> str:
        return self.before(None)

    @cached_property
    def _epochs(self):
        # One digest per superseded occurrence, not per response or checkpoint in the Session.
        digest = hashlib.sha256()
        seqs, epochs = [], [""]
        for at, mid, parts in sorted((at, mid, parts) for mid, (at, parts) in self.occurrences.items()):
            digest.update(json.dumps([mid, parts], separators=(",", ":")).encode())
            seqs.append(at)
            epochs.append(digest.hexdigest())
        return seqs, epochs

    def before(self, seq: int | None) -> str:
        seqs, epochs = self._epochs
        return epochs[-1] if seq is None else epochs[bisect_left(seqs, seq)]

    def clean_checkpoint(self, seq, payload) -> bool:
        # A reset is a boundary, not a summary derived from the superseded inputs.
        return is_reset_payload(seq, payload) or payload.get("carry_projection", "") == self.before(seq)

    def apply(self, entries: Iterable[ContextEntry]):
        for row in entries:
            if self.boundary and row.context_seq <= self.floor:
                yield row  # already projected, including the checkpoint's original carry stamp
                continue
            if row.kind == "compaction" and not self.clean_checkpoint(row.context_seq, row.payload):
                continue  # Its opaque summary and/or pinned inputs may contain superseded work.
            if row.kind == "response" and (request := row.payload.get("request")) is not None:
                if request.get("carry_projection", "") != self.before(row.context_seq):
                    # Keep the response and tool results; its observed usage no longer measures this prefix.
                    row = replace(row, payload={k: v for k, v in row.payload.items() if k != "request"})
            if row.kind == "input" and row.row_id in self.occurrences:
                if row.row_id not in self.replacements:
                    message = self._survivor(row)
                    # An inseparable legacy batch comes back unchanged: no gap to explain.
                    if row.row_id in self.withdrawn and message is not row.message:
                        blocks = message.content if message is not None else ()
                        message = UserMessage((*blocks, TextBlock(_WITHDRAWAL_NOTE)))
                    self.replacements[row.row_id] = message
                message = self.replacements[row.row_id]
                if message is None:
                    continue
                row = replace(row, message=message)
            yield row

    def _survivor(self, row):
        from storage.carry_members import host_only_input, surviving_input

        mid = row.row_id
        owners = {
            delivery_id: turn_id
            for delivery_id, turn_id in self.conn.execute(
                select(message_deliveries.c.id, message_deliveries.c.turn_id)
                .where(message_deliveries.c.message_id == mid)
                .order_by(message_deliveries.c.turn_position, message_deliveries.c.id)
            )
        }
        hidden = set(self.occurrences[mid][1])
        # A fact has no per-letter text to slice, even if only some owners continued.
        if hidden == owners.keys() or self.conn.scalar(select(messages.c.author_name).where(
            messages.c.id == mid,
        )) == 'failure_continuation':
            legacy_dispatch = None
            if not row.payload.get("carry_render") and mid in owners:
                # Seek the materialized leader's Turn, not an earlier unwritten attempt.
                # Only its initial (possibly merged) text can isolate a host header, never a steer.
                legacy_dispatch = self.conn.execute(
                    select(session_turns.c.dispatch_text)
                    .join(messages, messages.c.id == session_turns.c.initial_delivery_id)
                    .where(
                        session_turns.c.id == owners[mid],
                        session_turns.c.session_id == row.session_id,
                        text("session_turns.start_receipt_outcome = 'accepted'"),
                        messages.c.id == mid,
                        text("coalesce(json_array_length(messages.content_json,'$.attachments'),0)=0"),
                    )
                ).scalar()
            return host_only_input(row.message, row.payload, legacy_dispatch=legacy_dispatch)
        replacement = surviving_input(self.conn, mid, tuple(owners), hidden, row.message)
        if replacement is None:
            _opaque(mid)
            return row.message
        return replacement


# Seek only failed and stopped Turns, then their deliveries and exact child PKs. Successful
# history adds no rows to this read. A predecessor's
# id is immediate; original_id in the event refers instead to the root of a chain.
_CARRY_SQL = """
    SELECT d.id, d.message_id, m.context_seq, json_extract(e.value,'$.at') AS created,
           json_extract(e.value,'$.keep_request')=1 AS withdrawal
    FROM session_turns AS t INDEXED BY ix_session_turns_session_outcome
    CROSS JOIN message_deliveries AS d INDEXED BY ix_message_deliveries_turn ON d.turn_id=t.id AND d.session_id=t.session_id
    CROSS JOIN message_deliveries AS c ON c.id=d.id || '~carry' AND c.session_id=t.session_id
    CROSS JOIN messages AS m ON m.id=d.message_id AND m.session_id=d.session_id
    CROSS JOIN json_each(c.delivery_history_json,'$.events') AS e
    WHERE t.session_id=:member AND t.terminal_outcome IN ('failed','canceled') AND m.context_seq IS NOT NULL
    AND (:bound IS NULL OR m.context_seq<=:bound)
    AND json_extract(e.value,'$.kind')='turn_carry'
    -- An older release carried a stopped letter without `unread`: its original stays, as the summaries since read it.
    AND (json_extract(e.value,'$.reason') IN ('failed','failed_user') OR json_extract(e.value,'$.unread')=1)
    AND json_extract(e.value,'$.source_turn_id')=d.turn_id
    -- Only new writes can attest to a later response. Cancellation wins,
    -- even after parking and another replay. Follow this letter's exact
    -- child keys only; neither read the transcript nor infer old markers.
    AND CASE WHEN json_extract(e.value,'$.keep_request')=1 THEN EXISTS (
        WITH RECURSIVE copies(id,state) AS (
            SELECT c.id,c.state UNION ALL
            SELECT n.id,n.state FROM copies AS p CROSS JOIN message_deliveries AS n
            ON n.id=p.id||'~carry' AND +n.session_id=:member WHERE p.state='accepted'
        ) SELECT 1 FROM copies WHERE state='retired'
    ) ELSE (
    -- However many continuation facts follow. A replay at any of these exact
    -- child keys replaces the original, not just the fact.
    -- A letter called off while it waited is no longer open work either.
    json_extract(e.value,'$.context_input[0]') IS NOT d.message_id OR EXISTS (
        -- Unary + keeps the Session and state indexes out: seek the child keys, never all its inputs.
        WITH RECURSIVE copies(id,state,turn_id,history) AS (
            SELECT c.id,c.state,c.turn_id,c.delivery_history_json UNION ALL
            SELECT n.id,n.state,n.turn_id,n.delivery_history_json FROM copies AS p CROSS JOIN message_deliveries AS n
            ON n.id=p.id||'~carry' AND +n.session_id=:member WHERE p.state='accepted'
        ) SELECT 1 FROM copies WHERE copies.state='retired' OR copies.state IN ('claimed','accepted') AND NOT EXISTS (
            SELECT 1 FROM json_each(copies.history,'$.events') AS a
            WHERE json_extract(a.value,'$.turn_id')=copies.turn_id AND json_extract(a.value,'$.continue_context')=1
        )
    )) END
"""
# A quota continuation has no carry child: the next admission renders new
# facts instead of replaying its prompt. Drop the spent facts (not their
# response, host handoff or tools) on the very same checkpoint/fork boundary.
_QUOTA_EDGES = """
    SELECT d.id, d.message_id, m.context_seq, t.terminal_at AS created, NULL AS withdrawal
    FROM session_turns AS t INDEXED BY ix_session_turns_session_outcome
    CROSS JOIN message_deliveries AS d INDEXED BY ix_message_deliveries_turn ON d.turn_id=t.id AND d.session_id=t.session_id
    CROSS JOIN messages AS m ON m.id=d.message_id AND m.session_id=d.session_id
    WHERE t.session_id=:member AND t.terminal_outcome='failed' AND t.initial_delivery_id GLOB '~quota_*'
    AND d.state='accepted' AND d.turn_role='initial' AND m.id=t.initial_delivery_id
    AND m.context_seq IS NOT NULL AND (:bound IS NULL OR m.context_seq<=:bound)
    AND json_extract(t.terminal_evidence_json, '$.ending.cause')='quota_cut'
    AND json_extract(t.terminal_evidence_json, '$.ending.quota_delivery_id') IS NOT NULL
    -- A checkpoint already stamped against this input must keep its identity.
    -- A different Turn's checkpoint was stamped against the spent projection.
    AND NOT EXISTS (
        SELECT 1 FROM agent_events AS e INDEXED BY ix_agent_events_turn_sequence_id
        WHERE e.turn_id=t.id AND e.session_id=t.session_id
        AND e.event_type='context_compaction' AND e.context_seq>m.context_seq
    )
"""
_CARRY_EDGES = text(_CARRY_SQL + " UNION ALL " + _QUOTA_EDGES)
# The message join precedes json_each. A fork mask, unlike a projection,
# freezes all edges at its upper bound, even before the current boundary.
_PROJECTED_EDGES = text(" UNION ALL ".join(sql + " AND m.context_seq > :floor" for sql in (_CARRY_SQL, _QUOTA_EDGES)))


def fork_mask(conn: Connection, member: str, bound: int) -> list[str]:
    """Freeze this immediate ancestor's edge membership with the fork point."""
    return sorted(conn.execute(_CARRY_EDGES, {"member": member, "bound": bound}).scalars())


@track_read_op("carry_projection")
def read_projection(conn: Connection, chain) -> CarryProjection:
    chain = tuple(chain)
    projection = CarryProjection(conn, boundary=latest(conn, chain), chain=chain)
    child = None
    for member, bound in chain:
        if projection.boundary and bound is not None and bound <= projection.floor:
            break
        frozen = None
        cutoff = None
        if child is not None:
            meta, created = conn.execute(select(agent_sessions.c.metadata_json, agent_sessions.c.created_at)
                                         .where(agent_sessions.c.id == child)).one()
            data = json.loads(meta or "{}")
            if isinstance(data.get("fork_source_carry_mask"), list):
                frozen = set(data["fork_source_carry_mask"])
            else:  # Released forks: carry event time, not the child's current queue state.
                cutoff = data.get("fork_created_at") or created
        child = member
        removed: dict[str, list[str]] = {}
        seqs = {}
        params = {"member": member, "bound": bound, "floor": projection.floor}
        for delivery, mid, seq, created, withdrawal in conn.execute(_PROJECTED_EDGES, params):
            if frozen is not None and delivery not in frozen:
                continue
            if cutoff and created and _epoch(created) > _epoch(cutoff):
                continue
            if withdrawal:
                projection.withdrawn.add(mid)
            removed.setdefault(mid, []).append(delivery)
            seqs[mid] = seq
        for mid, ids in removed.items():
            projection.occurrences[mid] = (seqs[mid], tuple(sorted(ids)))
    return projection


def _epoch(value):
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
