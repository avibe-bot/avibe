"""A partner is told in which Project a topic stands: with its first input, and with the next one after a move.

Owner, 2026-12-27: the working directory never follows a move, so the Agent has to be told; and only then, never again.
"""
import asyncio
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from core.handlers.message_handler import MessageHandler
from core.session_turns import SessionTurnManager
from storage import message_deliveries as store, projects_service, topic_list, topic_place
from tests.test_partner_topic_talk import accept, create, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import _context
from vibe.authorization import instance_owner_context
from vibe.network_position import position_snapshot


@pytest.fixture
def topic(talk, tmp_path):  # noqa: F811
    engine, owner, wakes = talk
    sid = create(owner)
    projects = {None: None}
    with engine.begin() as conn:
        for name in ("avibe", "docs"):
            (tmp_path / name).mkdir()
            projects[name] = projects_service.create_project(conn, str(tmp_path / name), name)["id"]

    def move(where):
        with engine.begin() as conn:
            topic_list.move(conn, instance_owner_context(), sid, {"project_id": projects[where], "confirm_shared": True},
                            position_snapshot(), actor="person")

    turns = iter(range(100))

    def hear(read=True):
        """One input of his: what its line says of the place, and whether the model then has read it."""
        n = next(turns)
        send(owner, sid, f"words {n}", key=f"k{n}")
        row = wakes[-1]
        with engine.connect() as conn:
            told = topic_place.told_with(conn, row)
        if read:
            tid = start(engine, [row], tid=f"turn_{n}")
            with engine.begin() as conn:
                accept(conn, tid)
                store.terminalize_turn(conn, tid, outcome="completed", settled_by="terminal_result",
                                       evidence_kind="terminal_result", evidence={})
        return told

    return SimpleNamespace(engine=engine, owner=owner, wakes=wakes, sid=sid, move=move, hear=hear, folder=tmp_path)


def test_the_place_is_told_with_the_first_input_and_after_a_move_only(topic):
    where = f"Project \"avibe\" ({topic.folder}/avibe)"
    topic.move("avibe")
    assert topic.hear() == f"in {where}"  # Its first input: where it stands, not that it came there.
    assert topic.hear() is None
    topic.move("docs")
    assert topic.hear() == f"now in Project \"docs\" ({topic.folder}/docs)"
    assert topic.hear() is None and topic.hear() is None
    topic.move(None)
    assert topic.hear() == "now in no Project"
    topic.move("docs")
    topic.move("avibe")  # Moved twice: the last place.
    assert topic.hear() == f"now in {where}"
    topic.move("docs")
    topic.move("avibe")  # There and back again: nothing.
    assert topic.hear() is None


def test_however_often_it_was_moved_the_first_move_it_does_not_know_counts(topic):
    assert topic.hear() is None
    topic.move("avibe")
    for _ in range(12):
        topic.move("docs")
        topic.move("avibe")
    assert topic.hear() == f"now in Project \"avibe\" ({topic.folder}/avibe)" and topic.hear() is None


def test_a_name_stands_as_it_is_and_cannot_end_its_quotes(topic):
    with topic.engine.begin() as conn:
        conn.execute(text("UPDATE scopes SET display_name = :name WHERE display_name = 'docs'"), {"name": 'A=B "x"\n[y]'})
    topic.move("docs")
    assert topic.hear() == f"in Project \"A=B 'x' (y)\" ({topic.folder}/docs)"


def test_outside_of_every_project_there_is_nothing_to_say(topic):
    assert topic.hear() is None and topic.hear() is None


def test_an_input_the_model_never_got_has_told_it_nothing(topic):
    topic.hear()
    topic.move("avibe")
    assert topic.hear(read=False) == topic.hear(read=False) == f"now in Project \"avibe\" ({topic.folder}/avibe)"


def test_what_avibe_writes_into_the_memory_itself_has_told_nothing(topic):
    """He moves the topic while it works, and stops it: that it was stopped stands in the memory, later than the move."""
    from storage import messages_service

    assert topic.hear() is None
    topic.move("docs")
    with topic.engine.begin() as conn:
        row = messages_service.append(conn, scope_id=None, session_id=topic.sid, platform="avibe", author="harness", message_type="agent_initiated",
                                      text="Stopped.", source="harness")
        conn.execute(text("UPDATE messages SET id = 'stop:turn_0' WHERE id = :id"), {"id": row["id"]})
    assert topic.hear() == f"now in Project \"docs\" ({topic.folder}/docs)" and topic.hear() is None


def test_a_chat_from_before_deliveries_goes_by_when_it_was_written(topic):
    assert topic.hear() is None
    with topic.engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("DELETE FROM message_deliveries")
    assert topic.hear(read=False) is None
    topic.move("docs")
    assert topic.hear() == f"now in Project \"docs\" ({topic.folder}/docs)"


def test_an_input_that_waited_does_not_hide_a_move(topic):
    """Written before the move and taken after it, it tells; the next one, written after it, does not again."""
    topic.hear()
    send(topic.owner, topic.sid, "waits", key="waits")
    waiting = topic.wakes[-1]
    topic.hear()
    topic.move("avibe")
    with topic.engine.connect() as conn:
        assert topic_place.told_with(conn, waiting).startswith('now in Project "avibe"')
    tid = start(topic.engine, [waiting], tid="turn_waited")
    with topic.engine.begin() as conn:
        accept(conn, tid)
    assert topic.hear(read=False) is None


def test_a_steer_has_told_what_was_so_when_it_was_prepared(topic):
    """It can wait for minutes until the model takes it. A move in the meantime is told with the next input."""
    topic.hear()
    send(topic.owner, topic.sid, "runs", key="runs")
    tid = start(topic.engine, [topic.wakes[-1]], tid="turn_runs")
    with topic.engine.begin() as conn:
        accept(conn, tid)
    send(topic.owner, topic.sid, "a steer", key="steer")
    with topic.engine.begin() as conn:
        assert store.open_steer_attempt_batch(conn, deliveries=[topic.wakes[-1]], turn_id=tid, attempt_id="att", expected_native_turn_id="native")
        conn.execute(text("UPDATE session_turns SET created_at = '2026-12-01T00:00:00.000000Z'"))
        conn.execute(text("UPDATE message_deliveries SET delivery_history_json = replace(delivery_history_json, '\"at\":\"', '\"at\":\"2026-12-02T00:00:00Z\",\"was\":\"') "
                          "WHERE id = :id"), {"id": topic.wakes[-1]["id"]})
    topic.move("avibe")
    with topic.engine.begin() as conn:
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=topic.wakes[-1]["id"], expected_attempt_id="att", turn_id=tid, evidence={})
    assert topic.hear(read=False).startswith('now in Project "avibe"')


def test_a_move_told_with_a_steer_is_not_told_again(topic):
    """The Turn it went into began before the move."""
    topic.hear()
    send(topic.owner, topic.sid, "runs", key="runs")
    tid = start(topic.engine, [topic.wakes[-1]], tid="turn_runs")
    with topic.engine.begin() as conn:
        accept(conn, tid)
        conn.execute(text("UPDATE session_turns SET created_at = '2026-12-01T00:00:00.000000Z'"))
    topic.move("avibe")
    with topic.engine.begin() as conn:
        conn.execute(text("UPDATE agent_events SET created_at = '2026-12-02T00:00:00.000000Z' WHERE event_type = 'topic_moved'"))
    send(topic.owner, topic.sid, "a steer", key="steer")
    steer = topic.wakes[-1]
    with topic.engine.begin() as conn:
        assert store.open_steer_attempt_batch(conn, deliveries=[steer], turn_id=tid, attempt_id="att", expected_native_turn_id="native")
        assert topic_place.told_with(conn, steer).startswith('now in Project "avibe"')
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=steer["id"], expected_attempt_id="att", turn_id=tid, evidence={})
    assert topic.hear(read=False) is None


@pytest.mark.parametrize(("human", "begins"), [(True, "[Now: 20"), (False, "[Harness: background input, in Project \"avibe\" (")])
def test_every_kind_of_input_says_it_in_its_line(topic, human, begins):
    """The Agent of an ordinary Session as well, whoever writes the first input, on every backend."""
    topic.move("avibe")
    send(topic.owner, topic.sid, "hello", key="one")
    row = topic.wakes[-1]
    context = _context("avibe", row["session_id"], turn_id="", delivery_id="")
    manager = SessionTurnManager(SimpleNamespace(), build_context=lambda _sid: context)
    manager._engine = topic.engine
    manager._hydrate_delivery_batch_context(context, [row])
    handler = SimpleNamespace(_input_user_name=lambda _context: asyncio.sleep(0, "Max"))
    metadata = asyncio.run(MessageHandler.prepare_input_metadata(handler, context, human=human))
    line = metadata.render("hello", SimpleNamespace(include_time_info=True, include_user_info=True)).splitlines()[0]
    assert line.startswith(begins) and f", in Project \"avibe\" ({topic.folder}/avibe)" in line


def test_a_place_that_cannot_be_read_holds_no_input_back(topic, monkeypatch):
    monkeypatch.setattr(topic_place, "told_with", lambda *_: (_ for _ in ()).throw(RuntimeError("locked")))
    assert SessionTurnManager._topic_place(None, {"session_id": "x"}) is None


def test_a_long_past_is_not_read_for_it(topic):
    """It is asked for every input: where nothing was moved, one look at the Session and one at its moves."""
    topic.move("avibe")
    topic.hear()
    send(topic.owner, topic.sid, "last", key="last")
    asked = []
    with topic.engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", lambda _c, _cur, statement, params, *_: asked.append((statement, params)))
        topic_place.told_with(conn, topic.wakes[-1])
        plans = ["\n".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)) for statement, params in list(asked)]
    # Rows of a table are only sought, and inputs by their kind, never through all that was written between two of them.
    assert not any(re.search(r"SCAN (?!i VIRTUAL|\(subquery)", plan) or "ix_messages_session_created_id" in plan for plan in plans), plans
