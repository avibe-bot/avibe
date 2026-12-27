"""The database fails at each statement of publishing, and of saving a private step: all or nothing, and the next Turn goes on."""
import asyncio
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from core.agent_core.ai.provider import Done
from storage.agent_transcript import SQLiteTranscriptStore
from tests.agent_core.agent.test_compaction import CHECKPOINT, checkpoint_message, is_checkpoint
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401
from tests.test_vibey_agent_context import _texts, _turn, tokens
from tests.test_vibey_checkpoint_beside_chat import Beside
from tests.test_vibey_checkpoint_steps import mind_edit, setup_checkpoint


def state(engine):
    with engine.connect() as conn:
        folds = conn.exec_driver_sql("SELECT count(*) FROM agent_events WHERE session_id=? AND event_type='context_compaction'", (SESSION,)).scalar()
        work = conn.exec_driver_sql("SELECT count(*) FROM state_meta WHERE key=?", (f"checkpoint_work:{SESSION}",)).scalar()
        owner = conn.exec_driver_sql("SELECT count(*) FROM state_meta WHERE key=?", (f"checkpoint_owner:{SESSION}",)).scalar()
        return folds, work, owner


@pytest.mark.parametrize("where", ["append_payloads", "save_checkpoint_work", "claim_checkpoint"])
async def test_every_statement(engine, session, tmp_path, monkeypatch, where):  # noqa: F811
    seen = dict(on=False, n=0, at=None, hit=0, after=[])
    real = getattr(SQLiteTranscriptStore, where)

    async def watched(self, *a, **k):
        counts = where != "append_payloads" or k.get("checkpoint_guard")
        if where == "save_checkpoint_work":
            counts = k.get("owner") is not None
        if not counts or seen["hit"]:
            return await real(self, *a, **k)
        seen.update(on=True, n=0)
        try:
            return await real(self, *a, **k)
        except Exception:
            seen["after"].append(state(engine))
            raise
        finally:
            seen["on"] = False

    monkeypatch.setattr(SQLiteTranscriptStore, where, watched)

    @event.listens_for(engine, "before_cursor_execute")
    def fail(conn, cursor, statement, parameters, context, many):
        if seen["on"] and not seen["hit"]:
            seen["n"] += 1
            if seen["n"] == seen["at"]:
                seen["hit"] = 1
                raise OperationalError(statement, parameters, Exception("disk I/O error"))

    total = 0
    for at in range(1, 40):
        with engine.begin() as conn:  # a new life of the same Session
            for table in ("agent_events", "messages", "message_deliveries", "session_turns", "state_meta"):
                try:
                    conn.exec_driver_sql(f"DELETE FROM {table} WHERE " + ("key LIKE 'checkpoint_%'" if table == "state_meta" else "session_id=?"), () if table == "state_meta" else (SESSION,))
                except Exception as exc:
                    print("STATE cannot clear", table, str(exc)[:80])
        seen.update(on=False, n=0, at=at, hit=0, after=[])

        async def answer(request, cancel):
            yield Done(assistant(CHECKPOINT if is_checkpoint(request) else "answered"))
        h = setup_checkpoint(engine, tmp_path / str(at), *[answer] * 30)
        h.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": 4_096}
        first = {"done": False}

        async def work(request, cancel):
            if not first["done"]:
                first["done"] = True
                yield Done(assistant("", calls=[mind_edit(tmp_path / str(at))]))
                return
            yield Done(assistant(CHECKPOINT.replace("terse", "terse " + "word " * 3000)))
        b = Beside(h, *[work] * 30)
        await _turn(h, "Q1Z " + tokens(100_000))
        await _turn(h, "Q2Z " + tokens(66_000))
        await asyncio.wait_for(b.lane.join(SESSION), 10)
        b.lane._paused.clear()
        for k in range(3, 7):
            await asyncio.wait_for(_turn(h, f"Q{k}Z"), 20)
            await asyncio.wait_for(b.lane.join(SESSION), 10)
            b.lane._paused.clear()
        folds, saved, owner = state(engine)
        last = str(h.provider.requests[-1].messages)
        ok = folds == 1 and saved == 0 and all(f"Q{k}Z" in last for k in range(3, 7)) and all(a in ((0, 1, 0), (0, 1, 1), (0, 0, 0), (0, 0, 1), (1, 0, 0)) for a in seen["after"])
        await b.lane.close()
        if not seen["hit"]:
            break
        total += 1
        if not ok:
            print("STATE", where, "statement", at, "after the failure", seen["after"], "at the end", (folds, saved, owner), [f"Q{k}Z" for k in range(1, 7) if f"Q{k}Z" not in last], _texts(h, "result")[-3:])
            assert ok
    print("STATE", where, "statements failed one by one:", total, "all or nothing each time")
    assert total >= 2
