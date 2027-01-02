"""What a Session hears of a matter (``storage.matters``): that one it waits for has ended, that others wait for one of its own,
that the user has written where it still waits for his answer.

Each is an input of its own, made of written facts alone. The news stands in its table until the very transaction that queues
the input, so a restart in between neither loses it nor tells it twice.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any, Mapping
from uuid import uuid4

from sqlalchemy import text as sql

from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane
from storage import matters, turn_speech
from storage.agent_session_rows import reserve_write_lock
from storage.background import enqueue_run_in_connection, run_update_event_transaction
from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY
from storage.session_delegations import does_nothing

if TYPE_CHECKING:
    from core.scheduled_tasks import ScheduledTaskService

#: ``source_actor`` of such an input.
ACTOR = "matter"


class MatterNews:
    def __init__(self, service: ScheduledTaskService) -> None:
        self.service = service

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        store = self.service.request_store.sqlite_backend
        if store is None:
            return [], False
        with store.engine.connect() as conn:
            rows = conn.execute(sql(
                "SELECT min(id) AS id, session_id FROM matter_news GROUP BY session_id ORDER BY id LIMIT :limit"), {"limit": limit + len(occupied) + 1}).all()
            away = matters.away(conn)
            items = [RuntimeWorkItem(key, {"away": sid}) for sid in away if (key := f"away:{sid}") not in occupied]
            items += [RuntimeWorkItem(f"news:{row.session_id}", {"id": row.id, "session_id": row.session_id}) for row in rows if f"news:{row.session_id}" not in occupied]
            if len(items) <= limit and turn_speech.slip_enabled(conn):  # Switched off, nobody reads the answer.
                now = datetime.now(timezone.utc)
                items += [RuntimeWorkItem(f"his:{sid}", {"his": sid}) for sid in dict.fromkeys(row["session_id"] for row in matters.he_wrote_since(conn, now)) if f"his:{sid}" not in occupied]
                rested = now - matters.REST
                for row in conn.execute(sql(matters.SOMEBODY_WAITS)).mappings():
                    key = f"ask:{row['session_id']}"
                    # One who waits for something himself will be woken: he rests, and nothing is forgotten (``does_nothing``).
                    if key not in occupied and (row["turns"] >= matters.SAME_WORDS or (
                            all(datetime.fromisoformat(at.replace('Z', '+00:00')) <= rested for at in (row['set_at'], row['waiting_since'], row['last_end']) if at)
                            and does_nothing(conn, row["session_id"], row["set_at"]))):
                        items.append(RuntimeWorkItem(key, dict(row)))
        return items[:limit], len(items) > limit

    async def process(self, item: RuntimeWorkItem) -> bool:
        work = self._tell if "id" in item.observation else self._put_away if "away" in item.observation else self._ask
        if await self.service._run_runtime_sync(work, item.observation):
            self.service._wake_runtime_work(RuntimeWorkLane.REQUESTS)
        return True

    def _put_away(self, observation: Mapping[str, Any]) -> bool:
        """Whoever waits for somebody who is there no more is told, whatever put him away."""
        with run_update_event_transaction(self.service.request_store.sqlite_backend.engine) as conn:
            reserve_write_lock(conn)
            if observation["away"] in matters.away(conn):
                matters.session_ended(conn, observation["away"])
        self.service._wake_runtime_work(RuntimeWorkLane.MATTER_NEWS)
        return False

    def _ask(self, observation: Mapping[str, Any]) -> bool:
        """Once for each group of waits. The question is news like any other."""
        with run_update_event_transaction(self.service.request_store.sqlite_backend.engine) as conn:
            reserve_write_lock(conn)
            if "his" in observation:
                matters.ask_whether_it_came(conn, observation["his"], datetime.now(timezone.utc))
            else:
                matters.ask(conn, observation["session_id"], observation["key"], datetime.now(timezone.utc),
                            seen=observation["set_at"], waiting_since=observation["waiting_since"])
        self.service._wake_runtime_work(RuntimeWorkLane.MATTER_NEWS)
        return False

    def _words(self, facts: Mapping[str, Any]) -> str:
        """Below the line, where the Session wrote nothing for itself: with the very slip that answers a question. Nobody
        knows which of several waits he has answered: there one stands as an example, and the sentence says so."""
        if facts["kind"] == "his":
            key, slips = "harness.matterHis" if len(facts["waits"]) == 1 else "harness.matterHisSeveral", {"slip": {"next": {facts["waits"][0]["name"]: None}}}
        elif facts["kind"] == "ask":
            key, slips = "harness.matterAsk", {"going": {"doing": {facts["matter"]: "…"}}, "over": {"doing": {facts["matter"]: {"done": "…"}}}}
        else:
            key, slips = "harness.matterNobodyWaits", {}
        return self.service._t(key, **{name: json.dumps(slip, ensure_ascii=False) for name, slip in slips.items()})

    def _tell(self, observation: Mapping[str, Any]) -> bool:
        from core.message_priority import delivery_intent_for_trigger
        from core.scheduled_tasks import UnresolvableSessionTarget, resolve_session_id_target
        from core.send_address import sender_address

        store = self.service.request_store.sqlite_backend
        try:  # Before the writer: it reads the route of the Session.
            target = resolve_session_id_target(observation["session_id"], db_path=store.db_path)
        except UnresolvableSessionTarget:
            target = None
        with run_update_event_transaction(store.engine) as conn:
            reserve_write_lock(conn)
            # An id comes again once its row is gone, so it counts only together with its Session.
            raw = conn.execute(sql("DELETE FROM matter_news WHERE id = :id AND session_id = :sid RETURNING facts_json"),
                               {"id": observation["id"], "sid": observation["session_id"]}).scalar()
            if raw is None or target is None:
                return False  # Told by now, or there is nobody any more to tell.
            facts = json.loads(raw)
            own, letter = facts.pop("next", None), facts.pop("letter", None)
            # With the rights the words were written with: its own, or the maker's.
            authority = own["authority_json"] if own else facts.pop("authority_json", None)
            who = {sid: sender_address(conn, sid) for sid in {facts.get("of"), *(each.partition("/")[0] for each in facts.get("ring", ()))} if sid}
            news = {**facts, **({"of": who[facts["of"]]} if facts.get("of") else {}),
                    **({"ring": [who[sid] + slash + name for sid, slash, name in (each.partition("/") for each in facts["ring"])]} if facts.get("ring") else {})}
            if own:
                news["written_at"] = own["written_at"]
            metadata: dict[str, Any] = {"matter": news, "delivery_intent": delivery_intent_for_trigger("callback")}
            if authority is not None:
                metadata[RESOURCE_USER_CONTEXT_METADATA_KEY] = json.loads(authority)
            if letter:  # It is the word back to that one (``session_delegations.record_accepted_exchange``).
                metadata["source_session_id"] = facts["of"]
            now = datetime.now(timezone.utc).isoformat()
            enqueue_run_in_connection(conn, {
                "id": uuid4().hex[:12], "run_type": "agent_run", "status": "queued", "source_kind": "callback", "source_actor": ACTOR, "parent_run_id": letter,
                "session_policy": "existing", "session_id": target.session_id, "legacy_session_key": target.session_key.to_key(),
                "agent_id": target.agent_id, "agent_name": target.agent_name, "agent_backend": target.agent_backend,
                "model": target.model, "reasoning_effort": target.reasoning_effort,
                "prompt": own["message"] if own else self._words(facts),
                "metadata_json": json.dumps(metadata, ensure_ascii=False), "created_at": now, "updated_at": now,
            })
        return True
