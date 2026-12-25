"""Idle-delegate reporting on the existing durable RuntimeWork supervisor."""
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


def notice_message(
    session_id: str, reply: str, *, address: str = "", took_user_input: bool = False, on_record: bool = True
) -> str:
    """Render a receipt without quoting a Turn that also took a user's message.

    Otherwise keep the last reply's formatting up to the shared result cap, and
    give the sender a read-only query escape hatch when it exceeds the inline cap.
    """
    from core.agent_input import send_command

    if took_user_input:
        reason = "personInput" if on_record else "unknown"
        return f"Read. {i18n_t(f'harness.run.privateCallback.{reason}', 'en')}"
    command = send_command(address or session_id)
    body = str(reply or "")
    if not body:
        return (
            "[The dispatched Turn ended without writing back. "
            f"Follow up with {command} only if you were waiting on it.]"
        )
    header = (
        "[The dispatched Turn ended without writing back; its last reply is below. "
        f"Follow up with {command} only if you were waiting on it.]"
    )
    pointer = f"\n\n[Reply truncated; use `vibe data query` to read #<{session_id}>'s transcript in full.]"
    if len(body) > DEFAULT_RESULT_MAX_CHARS:
        body = body[:DEFAULT_RESULT_MAX_CHARS] + pointer
    return f"{header}\n{body}"


class DelegationSafetyNet:
    def __init__(self, service: ScheduledTaskService) -> None:
        self.service = service

    def _eligible(self, conn, observation):
        return eligible_pair(conn, observation, sync_run_ids=self.service.sync_waiting_run_ids)

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        store = self.service.request_store.sqlite_backend
        if store is None:
            return [], False
        with store.engine.connect() as conn:
            rows = list(conn.execute(candidate_query(limit=limit + 1, cursor=cursor, occupied=occupied)).mappings())
            items = []
            for row in rows[:limit]:
                observation = {column.name: row[column.name] for column in session_delegations.c}
                held = dispatch_still_busy(row) or self._eligible(conn, observation) is None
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
            pair = self._eligible(conn, observation)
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
            took_user_input = turn_took_person_input(conn, pair["turn_id"])
            metadata = {
                "source_session_id": recipient,
                "delivery_intent": delivery_intent_for_trigger("callback"),
            }
            if not took_user_input:
                title = conn.execute(select(agent_sessions.c.title).where(agent_sessions.c.id == recipient)).scalar()
                metadata["source_session_title"] = title or recipient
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
                "prompt": notice_message(
                    recipient,
                    "" if took_user_input else dispatched_turn_reply(conn, str(pair["run_id"])),
                    address=sender_address(conn, recipient),
                    took_user_input=took_user_input,
                    on_record=took_user_input and turn_took_person_input(conn, pair["turn_id"], own=True),
                ),
                "metadata_json": json.dumps(metadata), "created_at": now, "updated_at": now,
            })
            # Once and outbox commit together. The queued notice now wakes A;
            # it is not an unanswered delegation from B to A.
            conn.execute(update(session_delegations).where(
                session_delegations.c.sender_session_id == pair["sender_session_id"],
                session_delegations.c.recipient_session_id == recipient,
            ).values(state="notified", notice_run_id=notice_id, updated_at=now))
        return True
