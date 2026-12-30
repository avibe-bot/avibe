"""Transcript page correctness and actual SQLite reads, not a stand-in SELECT."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import event

from storage import context_return, messages_service as service
from storage.models import messages
from tests.test_context_return import _turn, transcript  # noqa: F401
from tests.test_restore_points import _save, engine, session  # noqa: F401
from tests.test_vibey_agent import _SCOPES, _insert_session


def _row(sid, mid, created, delivered=None, author="agent", kind="result"):
    return dict(id=mid, session_id=sid, platform="avibe", author=author, type=kind,
                created_at=created, delivered_at=delivered, updated_at=created, content_text=mid,
                content_json=json.dumps({"text": mid, "model": "private"}),
                metadata_json='{"tag":1,"resource_user_context":"private"}')


@pytest.mark.parametrize("missing_index", [False, True])
def test_windows_preserve_payloads_order_and_cursors(engine, session, missing_index):
    with engine.begin() as conn:
        if missing_index:
            conn.exec_driver_sql("DROP INDEX ix_who_messages_legacy")
        _insert_session(conn, "other", _SCOPES["avibe"])
        rows = [
            _row(session, "z", "01", author="user", kind="user"),
            _row(session, "d", "02", "05"),
            _row(session, "b", "04", "05"),
            _row(session, "c", "05", author="legacy"),
            _row(session, "h", "06", kind="assistant"),
            _row(session, "a", "03", "07"),
            _row("other", "x", "05"),
        ]
        conn.execute(messages.insert(), rows)
        expected = {row["id"]: service.get_message(conn, row["id"]) for row in rows}
        assert expected["c"]["content"] == {"text": "c"}
        assert expected["c"]["metadata"] == {"tag": 1}

        def check(ids, *, before=None, after=None, anchor=None, sid=session, **kwargs):
            result = service.list_session_messages(conn, session_id=sid, limit=2, **kwargs)
            assert result == {"messages": [expected[mid] for mid in ids], "next_before_id": before,
                              "next_after_id": after, **({"anchor_id": anchor} if anchor else {})}

        check("", sid="empty")
        check("x", sid="other", tail=True)
        check("", types=[])
        check("zb", after="b")
        check("ha", tail=True, before="h")
        check("da", tail=True, before="d", types=service.TRANSCRIPT_TYPES)
        check("bc", before_id="d", before="b")
        check("dh", after_id="c", after="h")
        check("da", after_id="c", types=["result"])
        check("bcdha", around_id="d", anchor="d", before="b")
        check("cda", around_id="h", anchor="h", before="c", types=service.TRANSCRIPT_TYPES)
        check("zbcdh", around_id="c", anchor="c", after="h")
        for invalid in ("missing", "x"):
            check("", around_id=invalid)
            check("ha", before_id=invalid, before="h")
            check("zb", after_id=invalid, after="b")


def test_imported_prefix_batches_merge_before_limit(engine, session):
    with engine.begin() as conn:
        conn.execute(messages.insert(), [
            _row(session, f"m{i:03}", "01", author=f"legacy-{(i * 17) % 70:03}") for i in range(70)
        ])
        page = service.list_session_messages(conn, session_id=session, limit=2, around_id="m035")
        assert [m["id"] for m in page["messages"]] == ["m033", "m034", "m035", "m036", "m037"]
        assert (page["next_before_id"], page["next_after_id"]) == ("m033", "m037")


def _capture(conn):
    calls = []

    @event.listens_for(conn, "before_cursor_execute")
    def capture(_conn, _cursor, sql, params, *_):
        if "messages" in sql and not sql.startswith("EXPLAIN"):
            calls.append((sql, params))

    return calls


def test_window_queries_are_covering_then_bounded_pk_seeks(engine, session):
    with engine.begin() as conn:
        conn.execute(messages.insert(), [
            _row(session, f"m{i:04}", f"{i:04}", f"{i+3:04}" if i % 3 else None,
                 ("user", "agent")[i % 2], ("user", "result", "assistant")[i % 3])
            for i in range(1200)
        ])
        root = conn.exec_driver_sql("SELECT rootpage FROM sqlite_master WHERE name='messages'").scalar_one()
        calls = _capture(conn)
        for analyzed in (False, True):
            if analyzed:
                conn.exec_driver_sql("ANALYZE")
            for types in (None, service.TRANSCRIPT_TYPES, ["result"]):
                for opts in ({"tail": True}, {"before_id": "m0600"}, {"after_id": "m0600"}, {"around_id": "m0600"}):
                    calls.clear()
                    page = service.list_session_messages(conn, session_id=session, types=types, limit=5, **opts)
                    assert page["messages"]
                    selects = hydrations = 0
                    for sql, params in calls:
                        plan = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()]
                        if any("ix_who_messages_legacy" in p for p in plan):
                            # Some SQLite versions don't spell out COVERING. No table cursor is stronger.
                            assert not any(r[1] == "OpenRead" and r[3] == root
                                           for r in conn.exec_driver_sql("EXPLAIN " + sql, params).all()), plan
                            assert not any("SCAN messages" in p for p in plan), plan
                            if "ORDER BY" in sql.upper():
                                selects += 1
                                seeks = [p for p in plan if "SEARCH messages" in p]
                                assert seeks and all("ix_who_messages_legacy (author=? AND session_id=? AND type=?"
                                                     in p for p in seeks), plan
                                assert not any(p == "USE TEMP B-TREE FOR ORDER BY" for p in plan), plan
                        elif 'JOIN agent_messages n' in sql:
                            assert any('ix_agent_messages_room (room_message_id=?)' in p for p in plan), plan
                            assert not any('SCAN n' in p for p in plan), plan
                        else:
                            assert any("sqlite_autoindex_messages_1 (id=?)" in p for p in plan), plan
                            if "id IN (" in sql:
                                assert len(params) == 6
                                hydrations += 1
                    assert selects == hydrations == (2 if "around_id" in opts else 1)


def test_activity_covers_keys_and_refills_filtered_pages(engine, session, monkeypatch):
    from storage import agent_activity_service as activity

    monkeypatch.setattr(activity, "MESSAGE_SCAN_LIMIT", 5)
    with engine.begin() as conn:
        rows = [_row(session, f"m{i:03}", f"{i:03}", "070" if i % 2 else None, kind="assistant")
                for i in range(70)]
        rows.extend(_row(session, f"stop:{i}", "080", kind="user") for i in range(8))
        rows.extend(_row(session, f"continue:{i}", "081", kind="agent_initiated") for i in range(8))
        rows.extend(dict(_row(session, f"mirror{i}", "090", kind="assistant"),
                         metadata_json='{"reply_tool_envelope":true}') for i in range(20))
        conn.execute(messages.insert(), rows)
        root = conn.exec_driver_sql("SELECT rootpage FROM sqlite_master WHERE name='messages'").scalar_one()
        calls = _capture(conn)
        expected = ["m061", "m063", "m065", "m067", "m069"]

        def read():
            return (activity._timeline_summary(conn, session),
                    service.activity_tail(conn, session, activity._RELEVANT_MESSAGE_TYPES, 5, None, None))

        for analyzed in (False, True):
            if analyzed:
                conn.exec_driver_sql("ANALYZE")
            calls.clear()
            result = read()
            assert [[row["id"] for row in page] for page in result] == [expected, expected]
            merges = hydrations = 0
            for sql, params in calls:
                plan = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()]
                if "ix_who_messages_legacy" in sql:
                    assert not any(r[1] == "OpenRead" and r[3] == root
                                   for r in conn.exec_driver_sql("EXPLAIN " + sql, params).all()), plan
                    if "ORDER BY" in sql:
                        assert any("MERGE" in p for p in plan), plan
                        assert not any(p == "USE TEMP B-TREE FOR ORDER BY" for p in plan), plan
                        merges += 1
                elif "sqlite_autoindex_messages_1" in sql:
                    assert any("sqlite_autoindex_messages_1 (id=?)" in p for p in plan), plan
                    hydrations += 1
            # The index leaves the Stop lines out by itself. Each of the two reads still refills after the mirrors.
            assert merges == hydrations >= 8
        conn.exec_driver_sql("DROP INDEX ix_who_messages_legacy")
        assert read() == result


async def test_returned_window_filters_before_limit_and_sorts_without_bodies(engine, session, transcript):
    kept = await _turn(engine, transcript, session, "kept")
    point = _save(engine, session)
    lost = await _turn(engine, transcript, session, "lost")
    context_return.switch(engine, session, point, save_present=False)
    await _turn(engine, transcript, session, "new")
    with engine.connect() as conn:
        calls = _capture(conn)
        page = service.list_session_messages(conn, session_id=session, around_id=kept.row_id, limit=1)
        assert [m["text"] for m in page["messages"]] == ["kept", "answer kept", "new"]
        assert page["next_after_id"] == page["messages"][-1]["id"]
        assert page["next_before_id"] is None
        windows = [sql for sql, _ in calls if "ORDER BY" in sql.upper()]
        assert len(windows) == 2
        assert all("visible_message" in sql and "content_json" not in sql and "metadata_json" not in sql
                   and "content_text" not in sql for sql in windows)
        assert not service.list_session_messages(conn, session_id=session, around_id=lost.row_id)["messages"]
