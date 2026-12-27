"""``product is idle, your 50412 "…" has no answer``: told once per debt, on the durable RuntimeWork supervisor.

It carries no word of the other one: a result is a letter its author writes (owner, 2026-12-28).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import select, update

from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane
from storage.agent_session_rows import reserve_write_lock
from storage.background import enqueue_run_in_connection, run_update_event_transaction
from storage.models import agent_sessions, session_delegations
from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY
from storage.session_delegations import (
    IDLE_NOTICE_ACTOR_PREFIX,
    candidate_query,
    dispatch_still_busy,
    dispatched_turn_reply,
    eligible_pair,
    turn_took_person_input,
)
from vibe.i18n import t as i18n_t

if TYPE_CHECKING:
    from core.scheduled_tasks import ScheduledTaskService


class DelegationSafetyNet:
    def __init__(self, service: ScheduledTaskService) -> None:
        self.service = service

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        store = self.service.request_store.sqlite_backend
        if store is None:
            return [], False
        with store.engine.connect() as conn:
            rows = list(conn.execute(candidate_query(limit=limit + 1, cursor=cursor, occupied=occupied)).mappings())
            items = []
            for row in rows[:limit]:
                observation = {column.name: row[column.name] for column in session_delegations.c}
                held = dispatch_still_busy(row) or eligible_pair(conn, observation) is None
                items.append(RuntimeWorkItem(str(row["run_id"]), observation,
                                             rearm_after_process=False, cursor_only=held))
        return items, len(rows) > limit

    async def process(self, item: RuntimeWorkItem) -> bool:
        sent = await self.service._run_runtime_sync(self._notify, item.observation)
        if sent:
            self.service._wake_runtime_work(RuntimeWorkLane.REQUESTS)
        return True

    def _notify(self, observation: dict[str, Any]) -> bool:
        from core.message_priority import delivery_intent_for_trigger
        from core.scheduled_tasks import UnresolvableSessionTarget, resolve_session_id_target
        from core.send_address import sender_address
        from storage.agent_messages import first_words_of

        store = self.service.request_store.sqlite_backend
        if store is None:
            return False
        # Do routing I/O before taking the writer. Recheck Session existence and
        # eligibility under it; the request dispatcher revalidates its authority.
        try:
            target = resolve_session_id_target(observation["sender_session_id"], db_path=store.db_path)
        except UnresolvableSessionTarget:
            target = None
        with run_update_event_transaction(store.engine) as conn:
            reserve_write_lock(conn)
            pair = eligible_pair(conn, observation)
            if pair is None:
                return False
            if pair.get("unavailable") or pair.get("answered"):
                conn.execute(update(session_delegations).where(
                    session_delegations.c.sender_session_id == pair["sender_session_id"],
                    session_delegations.c.recipient_session_id == pair["recipient_session_id"],
                ).values(state="answered" if pair.get("answered") else "unavailable"))
                return False
            if target is None:
                return False
            recipient = str(pair["recipient_session_id"])
            who, number = sender_address(conn, recipient), pair["metadata"].get("message_number")
            metadata = {
                "source_session_id": recipient,
                "delivery_intent": delivery_intent_for_trigger("callback"),
                # The same three facts as in the line of a message that did not complete.
                "failed_message_target": who, "failed_message_number": number,
                "failed_message_words": first_words_of(conn, number) if number else None,
            }
            authority = pair["metadata"].get(RESOURCE_USER_CONTEXT_METADATA_KEY)
            if isinstance(authority, dict):
                metadata[RESOURCE_USER_CONTEXT_METADATA_KEY] = authority
            now = datetime.now(timezone.utc).isoformat()
            notice_id = uuid4().hex[:12]
            enqueue_run_in_connection(conn, {
                "id": notice_id, "run_type": "agent_run", "status": "queued",
                "source_kind": "callback", "source_actor": IDLE_NOTICE_ACTOR_PREFIX + pair["run_id"],
                "parent_run_id": pair["run_id"], "session_policy": "existing",
                "session_id": target.session_id, "legacy_session_key": target.session_key.to_key(),
                "agent_id": target.agent_id, "agent_name": target.agent_name, "agent_backend": target.agent_backend,
                "model": target.model, "reasoning_effort": target.reasoning_effort,
                # What a person sees in the chat; to its Agent the line above says it all.
                "prompt": f"{who} is idle, {f'your {number}' if number else 'the work you gave it'} has no answer.",
                "metadata_json": json.dumps(metadata), "created_at": now, "updated_at": now,
            })
            # Once and outbox commit together. The queued notice now wakes A;
            # it is not an unanswered delegation from B to A.
            conn.execute(update(session_delegations).where(
                session_delegations.c.sender_session_id == pair["sender_session_id"],
                session_delegations.c.recipient_session_id == recipient,
            ).values(state="notified", notice_run_id=notice_id, updated_at=now))
        return True
