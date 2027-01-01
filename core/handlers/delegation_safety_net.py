"""``product is idle, your 50412 "…" has no answer``: told once per debt, on the durable RuntimeWork supervisor.

It carries no word of the other one: a result is a letter its author writes (owner, 2026-12-28).

It waits for half an hour from the first moment in which nothing more seemed to come: of 23 such letters on the owner's
instance 13 were answered by themselves within that time, mostly by readers whom an older Watch woke (2026-12-29).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import update

from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane
from storage.agent_session_rows import reserve_write_lock
from storage.background import enqueue_run_in_connection, run_update_event_transaction
from storage.models import session_delegations
from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY
from storage.session_delegations import (
    IDLE_NOTICE_ACTOR_PREFIX,
    _ScanCache,
    candidate_query,
    dispatch_still_busy,
    eligible_pair,
)

if TYPE_CHECKING:
    from core.scheduled_tasks import ScheduledTaskService


#: So long an answer may still come by itself.
WAITS_SECONDS = 30 * 60


class DelegationSafetyNet:
    def __init__(self, service: ScheduledTaskService) -> None:
        self.service = service
        #: Since when nothing more has seemed to come of a letter, by its Run. Not reset when its reader takes up something
        #: else: somebody who is never at rest would never be told of. After a restart the time begins anew.
        self._since: dict[str, float] = {}
        self._met: set[str] = set()
        # No lock, writer query, or timer: only the serial scanner mutates
        # the builder. Fall back to a wake until we have a full pass.
        self._recipients: frozenset[str] | None = None
        self._collecting: set[str] | None = None

    def concerns_session(self, session_id: str | None, source_session_id: str | None = None) -> bool:
        recipients = self._recipients
        # Another Run in the same Session, or a letter it sent which never
        # reached its destination, can be the last thing holding a notice back.
        if recipients is None:
            return True
        if not session_id:
            return bool(recipients)
        return session_id in recipients or source_session_id in recipients

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        store = self.service.request_store.sqlite_backend
        if store is None:
            return [], False
        if cursor is None:
            self._collecting = set()
            self._recipients = None
        if occupied:
            # Excluded rows can be anywhere, including an earlier page.
            self._collecting = None
        with store.engine.connect() as conn:
            rows = list(conn.execute(candidate_query(limit=limit + 1, cursor=cursor, occupied=occupied)).mappings())
            page = rows[:limit]
            if self._collecting is not None:
                self._collecting.update(row["recipient_session_id"] for row in page)
            cache = _ScanCache()
            sids_to_prefetch = [
                sid
                for row in page
                if not dispatch_still_busy(row)
                for sid in (row["sender_session_id"], row["recipient_session_id"])
            ]
            if sids_to_prefetch:
                cache.prefetch_session_statuses(conn, sids_to_prefetch)
            items = []
            for row in page:
                observation = {column.name: row[column.name] for column in session_delegations.c}
                pair = None if dispatch_still_busy(row) else eligible_pair(conn, observation, prefetched=row, cache=cache)
                held = pair is None or not pair.get("unavailable") and self._may_still_answer(str(row["run_id"]))
                items.append(RuntimeWorkItem(str(row["run_id"]), observation,
                                             rearm_after_process=False, cursor_only=held))
            self._met.update(str(row["run_id"]) for row in rows[:limit])
        if len(rows) <= limit:  # Through all that are open: the others have been answered or told.
            self._since = {run: at for run, at in self._since.items() if run in self._met or run in occupied}
            self._met = set()
            if self._collecting is not None:
                self._recipients = frozenset(self._collecting)
                self._collecting = None
        return items, len(rows) > limit

    def _may_still_answer(self, run_id: str) -> bool:
        now = time.monotonic()
        return now - self._since.setdefault(run_id, now) < WAITS_SECONDS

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
            if pair.get("unavailable"):
                conn.execute(update(session_delegations).where(
                    session_delegations.c.sender_session_id == pair["sender_session_id"],
                    session_delegations.c.recipient_session_id == pair["recipient_session_id"],
                ).values(state="unavailable"))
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
                # What a person reads in the chat, below the title of the other one; to its Agent the line above says it all.
                "prompt": self.service._t("harness.idleOwesAnswer" if number else "harness.idleOwesWork"),
                "metadata_json": json.dumps(metadata), "created_at": now, "updated_at": now,
            })
            # Once and outbox commit together. The queued notice now wakes A;
            # it is not an unanswered delegation from B to A.
            conn.execute(update(session_delegations).where(
                session_delegations.c.sender_session_id == pair["sender_session_id"],
                session_delegations.c.recipient_session_id == recipient,
            ).values(state="notified", notice_run_id=notice_id, updated_at=now))
        return True
