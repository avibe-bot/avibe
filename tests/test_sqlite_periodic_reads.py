"""HFR-078/133/134/148: changing loop order must not change who owns work."""

import asyncio
import json
import random
import re

import pytest
from sqlalchemy import event

from core import runtime_ownership as ownership
from core.session_turns import SessionTurnManager
from storage import background, message_deliveries as deliveries
from storage.delivery_states import DELIVERY_STATES
from storage.models import session_turns
from tests.test_runtime_ownership import _session, _target


_LIVE = "('pending','queued','running','processing')"
_SESSIONS = ("a", "b", "c")
_ANCHOR = "2026-07-29T00:05:00+00:00"


def test_ownership_state_partitions_are_exhaustive():
    live = set(ownership._NONTERMINAL_RAW_RUN_STATUSES)
    terminal = set(ownership._TERMINAL_RAW_RUN_STATUSES)
    assert live == {"queued", "pending", "running", "processing"}
    assert live.isdisjoint(terminal)
    assert background.TERMINAL_RUN_STATUSES == {"succeeded", "failed", "canceled"}
    assert terminal == {"completed", "succeeded", "failed", "canceled", "cancelled"}
    assert live | terminal == set(background.RUN_STATUS_ALIASES)
    assert set(background.RUN_STATUS_COUNTS) - {"all"} == set(background.RUN_STATUS_ALIASES.values())
    assert set(background.RUN_STATUS_ALIASES.values()) <= live | terminal
    open_deliveries = set(ownership._NONTERMINAL_DELIVERY_STATES)
    assert set(ownership._TERMINAL_DELIVERY_STATES) == {"accepted", "retired"}
    assert open_deliveries.isdisjoint({"accepted", "retired"})
    assert open_deliveries | {"accepted", "retired"} == set(DELIVERY_STATES)
    check = next(c for c in session_turns.constraints if c.name == "ck_session_turns_state")
    assert deliveries.TURN_OWNER_STATES == ("starting", "active")
    assert {*deliveries.TURN_OWNER_STATES, "waiting", "terminal"} == set(re.findall("'([^']+)'", str(check.sqltext)))


def _capture(store, sessions=_SESSIONS):
    # Capture at the DBAPI boundary: compiling with literal_binds would hide
    # partial-index misses. No owners yet, so neither sweep can settle anything.
    engine = store.engine
    with engine.begin() as conn:
        for key in (*sessions, "d"):  # d has history but is outside this batch
            _session(conn, key, anchor=key, workdir="/work")
    manager = SessionTurnManager()
    manager._engine = engine
    statements = []

    def record(_conn, _cursor, sql, params, _context, _many):
        if re.search(r"\bFROM (agent_runs|message_deliveries|session_turns)\b", sql):
            if (sql, params) not in statements:  # shutdown rechecks after draining
                statements.append((sql, params))

    event.listen(engine, "before_cursor_execute", record)
    try:
        manager._reconcile_terminal_agent_runs()
        asyncio.run(manager.release_for_service_shutdown())
        with engine.connect() as conn:
            for scope in (None, "a"):
                deliveries.recoverable_terminal_turn_agent_run_owners(conn, scope)
        ownership.RuntimeOwnershipProvider(engine).snapshot_many(
            tuple(_target(session_id=key, anchor=key) for key in sessions)
        )
        store.get_unsettled_watch_run("watch")
        for cap in (None, 300):
            store.earliest_unsettled_run_before(
                "watch", created_at=_ANCHOR, run_id="r0050", now=_ANCHOR, stale_after_seconds=cap
            )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return dict(zip(_legacy(), statements, strict=True))


def _seed(conn, seed):
    # Query fixture, not a writer: include future states, ties, NULL links,
    # backend switches, per-Turn siblings and both live and owed candidates.
    rng = random.Random(seed)
    statuses = [*background.RUN_STATUS_ALIASES, "dispatching", "zzz"]
    times = [f"2026-07-29T00:0{i}:00+00:00" for i in (0, 3, 5, 7)]
    turns, inputs, runs = [], [], []
    for i in range(600):
        sid = "abcd"[i % 4]
        turn_id = f"t{i:04}"
        state = {0: "starting", 1: "active", 4: "waiting", 5: "waiting", 6: "drift", 7: "zzz"}.get(i, "terminal")
        turns.append((turn_id, sid, f"d{i:04}", state, rng.choice(["codex", "old"]), rng.choice(times),
                      rng.choice([None, *times]), rng.choice(["failed", "completed"])))
        delivery = DELIVERY_STATES[i - 10] if 10 <= i < 10 + len(DELIVERY_STATES) else "accepted"
        inputs.append((f"d{i:04}", sid, "drift" if i == 8 else delivery, turn_id, 0, rng.choice(times)))
        status = statuses[i % len(statuses)] if i < 70 else rng.choice(["failed", "succeeded", "completed"])
        meta = {"watch_hook_outcome": rng.choice([None, "failure_retry", "retrying", "event"])}
        if i in (2, 80):
            meta["owed_failure_notice"] = {"state": "pending"}
        runs.append((f"r{i:04}", "watch" if i < 100 else f"def{i % 8}", rng.choice(["watch", "task", "watch_runtime"]),
                     status, rng.choice(["codex", "other", "", None]), sid if i % 9 else None,
                     None if i % 13 == 12 else f"d{i:04}", i % 2, rng.choice(times), json.dumps(meta)))
    for i, status in enumerate(("completed", "running", "failed")):
        inputs.append((f"s{i}", "c", "accepted", "t0002", i + 1, _ANCHOR))
        runs.append((f"s{i}", None, "task", status, "codex", "c", f"s{i}", 0, _ANCHOR, "{}"))
    # A tied pair straddling the anchor, a retry that sorts before them,
    # and a third predecessor just outside the inclusive staleness window.
    for key, instant, payload in (
        ("r0049-a", _ANCHOR, "{}"),
        ("r0050-a", _ANCHOR, "{}"),
        ("notice", times[0], '{"watch_hook_outcome":"failure_retry"}'),
        ("stale", "2026-07-28T23:59:59+00:00", "{}"),
    ):
        runs.append((key, "watch", "watch", "processing", "codex", None, None, 0, instant, payload))
    conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
    conn.exec_driver_sql("""INSERT INTO session_turns
        (id, session_id, initial_delivery_id, state, backend, created_at, terminal_at, terminal_outcome, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'now')""", turns)
    conn.exec_driver_sql("""INSERT INTO message_deliveries
        (id, session_id, state, turn_id, turn_position, submitted_at, priority, snapshot_sha256, dispatch_sha256, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'p1', '', '', 'now')""", inputs)
    conn.exec_driver_sql("""INSERT INTO agent_runs
        (id, definition_id, run_type, status, agent_backend, session_id, delivery_id, cancel_requested,
         created_at, metadata_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'now')""", runs)
    conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")


def _legacy():
    owners = f"""FROM agent_runs r JOIN message_deliveries d ON d.id=r.delivery_id
        JOIN session_turns t ON t.id=d.turn_id WHERE r.status IN {_LIVE} AND d.state='accepted'"""
    recovery = f"""SELECT t.id AS turn_id,t.initial_delivery_id,t.terminal_outcome,t.settled_by,t.terminal_evidence_kind,
        t.terminal_evidence_json,t.terminal_at,r.id AS run_id FROM session_turns t
        JOIN message_deliveries d ON d.turn_id=t.id JOIN agent_runs r ON r.delivery_id=d.id
        WHERE t.state='terminal' AND d.state='accepted' AND t.id IN (
            SELECT turn_id FROM message_deliveries WHERE state='accepted' AND id IN (
                SELECT delivery_id FROM agent_runs WHERE status IN {_LIVE}
                UNION SELECT delivery_id FROM agent_runs WHERE ({background.OWED_NOTICE_STATE_SQL})='pending'))"""
    earlier = f"""SELECT id,created_at,status FROM agent_runs WHERE definition_id='watch'
        AND (run_type IS NULL OR run_type!='watch_runtime') AND status IN {_LIVE}
        AND (created_at,id)<('{_ANCHOR}','r0050')"""
    first = " ORDER BY created_at,id LIMIT 1"
    return {
        "sweep": f"SELECT r.id AS run_id,d.turn_id {owners} AND t.state='terminal'",
        "shutdown": f"SELECT t.id AS turn_id,t.session_id,t.backend,t.control_mode,r.cancel_requested {owners} "
                    "AND t.state IN ('starting','active')",
        "startup": recovery + " ORDER BY t.terminal_at,t.id",
        "scoped": recovery + " AND t.session_id='a' ORDER BY t.terminal_at,t.id",
        "delivery": """SELECT * FROM message_deliveries WHERE session_id IN ('a','b','c')
            AND (state IS NULL OR state NOT IN ('accepted','retired')) ORDER BY session_id,submitted_at,id""",
        "turn": """SELECT * FROM session_turns WHERE session_id IN ('a','b','c')
            AND (state IS NULL OR state!='terminal') ORDER BY session_id,created_at,id""",
        "run": """SELECT r.*,a.backend AS resolved_agent_backend,s.agent_backend AS resolved_session_backend
            FROM agent_runs r LEFT JOIN agents a ON r.agent_id=a.id OR (r.agent_id IS NULL AND r.agent_name=a.name)
            LEFT JOIN agent_sessions s ON s.id=r.session_id
            WHERE r.status NOT IN ('completed','succeeded','failed','canceled','cancelled')
            AND (r.run_type IS NULL OR r.run_type!='watch_runtime') AND (r.agent_backend='codex' OR
              ((r.agent_backend IS NULL OR trim(r.agent_backend)='') AND
              (a.backend='codex' OR s.agent_backend='codex' OR r.agent_name='codex')))
            ORDER BY r.created_at,r.id""",
        "watch": f"""SELECT * FROM agent_runs WHERE definition_id='watch' AND run_type='watch'
            AND coalesce(json_extract(metadata_json,'$.watch_hook_outcome'),'') NOT IN ('retrying','failure_retry')
            AND status IN {_LIVE}""" + first,
        "before": earlier + first,
        "capped": earlier + " AND created_at >= '2026-07-29T00:00:00+00:00'" + first,
    }


def _compare(conn, queries, *, empty=False):
    for name, legacy in _legacy().items():
        expected = conn.exec_driver_sql(legacy)
        actual = conn.exec_driver_sql(*queries[name])
        assert set(actual.keys()) == set(expected.keys()), name
        rows = list(expected)
        assert bool(rows) == (not empty), name
        # Neither of the two settlement queries specifies an iteration order.
        if name in {"sweep", "shutdown"}:
            assert sorted(actual) == sorted(rows), name
        else:
            assert list(actual.mappings()) == [row._mapping for row in rows], name


@pytest.mark.parametrize("seed", [5724, 5736])
def test_periodic_reads_match_history_queries(tmp_path, sqlite_db_factory, seed):
    path = tmp_path / "parity.sqlite"
    sqlite_db_factory(path)
    store = background.SQLiteBackgroundTaskStore(path, track_changes=False)
    queries = _capture(store)
    with store.engine.connect() as conn:
        _compare(conn, queries, empty=True)
        _seed(conn, seed)
        _compare(conn, queries)
        conn.exec_driver_sql("ANALYZE")
        _compare(conn, queries)
        for index in ("ix_agent_runs_status_created", "ix_agent_runs_definition_status", "ix_agent_runs_owed_notice",
                      "uq_agent_runs_delivery", "uq_message_deliveries_turn_position",
                      "ix_message_deliveries_recovery_owner", "ix_message_deliveries_turn", "ix_session_turns_recovery_owner",
                      "uq_session_turns_live_session", "uq_session_turns_waiting_successor"):
            conn.exec_driver_sql(f"DROP INDEX {index}")
        _compare(conn, queries)


@pytest.mark.parametrize("analyzed", [False, True])
@pytest.mark.parametrize("legacy", [True, False])
def test_periodic_reads_seek_candidates(tmp_path, sqlite_db_factory, legacy, analyzed):
    path = tmp_path / "plans.sqlite"
    sqlite_db_factory(path)
    store = background.SQLiteBackgroundTaskStore(path, track_changes=False)
    # Exercise both a small batch and a full cleanup chunk.
    # test_snapshot_many_respects_legacy_sqlite_bind_limit covers larger batches.
    sessions = (*_SESSIONS, *(f"idle-{i}" for i in range(197))) if legacy else _SESSIONS
    queries = _capture(store, sessions)
    with store.engine.connect() as conn:
        if legacy:
            conn.exec_driver_sql("CREATE INDEX ix_background_runs_status ON agent_runs (status)")
        if analyzed:
            _seed(conn, 5724)
            conn.exec_driver_sql("ANALYZE")
        plans = {name: "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
                 for name, (sql, params) in queries.items()}
    for name, plan in plans.items():
        print(name, plan, sep="\n")
    status = "ix_background_runs_status" if legacy else "ix_agent_runs_status_created"
    for name, plan in plans.items():
        assert not re.search(r"SCAN (agent_runs|message_deliveries|session_turns|d|t)\b", plan), plan
        if name in {"sweep", "shutdown", "startup", "scoped", "run"}:
            assert f"SEARCH agent_runs USING INDEX {status} (status=?)" in plan, plan
        if name in {"sweep", "shutdown", "startup", "scoped"}:
            assert "CROSS JOIN" in queries[name][0]
            assert "ix_message_deliveries_recovery_owner" not in plan
            assert plan.index(status) < plan.index("sqlite_autoindex_message_deliveries_1 (id=?)") < plan.index(
                "sqlite_autoindex_session_turns_1 (id=?)")
        if name in {"startup", "scoped"}:
            assert "ix_agent_runs_owed_notice (<expr>>? AND <expr><?)" in plan, plan
            assert re.search(r"(ix_message_deliveries_turn|uq_message_deliveries_turn_position) \(turn_id=\?\)", plan), plan
            assert "uq_agent_runs_delivery (delivery_id=?)" in plan, plan
        if name in {"watch", "before", "capped"}:
            assert "ix_agent_runs_definition_status (definition_id=? AND status=?)" in plan, plan
            assert "ix_agent_runs_definition_streak" not in plan
    # Both state/session key orders are covering. Neither arm may seek just
    # session_id (the entire accepted history of a busy Session).
    assert "ix_message_deliveries_recovery_owner (state=? AND session_id=?)" in plans["delivery"]
    assert sum(plans["delivery"].count(keys) for keys in (
        "(state=? AND session_id=?)", "(session_id=? AND state=?)"
    )) == 2
    assert "(status>?)" in plans["run"] and "(state>?)" in plans["delivery"]
    for op in ("<", ">", "="):
        assert f"ix_session_turns_recovery_owner (backend=? AND state{op}?)" in plans["turn"]
    assert "uq_session_turns_live_session (session_id=?)" in plans["turn"]
    assert "uq_session_turns_waiting_successor (session_id=?)" in plans["turn"]


def test_startup_pre_335_omits_materialization_hint(tmp_path, sqlite_db_factory, monkeypatch):
    store = background.SQLiteBackgroundTaskStore(sqlite_db_factory(tmp_path / "older.sqlite"), track_changes=False)
    _capture(store)
    with store.engine.connect() as conn:
        _seed(conn, 5724)
        statements = []
        event.listen(conn, "before_cursor_execute", lambda _, cursor, sql, params, *args: statements.append((sql, params)))
        owners = []
        for version in ((3, 34, 1), (3, 35, 0)):
            monkeypatch.setattr(conn.dialect, "server_version_info", version)
            owners.append(deliveries.recoverable_terminal_turn_agent_run_owners(conn))
        (old, params), (new, _) = statements
        assert "MATERIALIZED" not in old and new.count("AS MATERIALIZED") == 2
        assert owners[0] and owners[0] == owners[1]
        plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + old, params))
        assert "ix_agent_runs_status_created (status=?)" in plan and "ix_agent_runs_owed_notice" in plan, plan
        assert not re.search(r"SCAN (agent_runs|message_deliveries|session_turns|d|t)\b", plan), plan


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("definitions,statuses", [(1, 1), (1, 2), (1, 3), (2, 3), (5, 3)])
def test_analyzed_terminal_history_with_no_owed_notices(tmp_path, sqlite_db_factory, legacy, definitions, statuses):
    """Average cardinality is worst when every notice key is NULL and few definitions own all history."""
    store = background.SQLiteBackgroundTaskStore(sqlite_db_factory(tmp_path / "skew.sqlite"), track_changes=False)
    queries = _capture(store)
    with store.engine.connect() as conn:
        if legacy:
            conn.exec_driver_sql("CREATE INDEX ix_background_runs_status ON agent_runs (status)")
        _seed(conn, 5724)
        conn.exec_driver_sql("""UPDATE agent_runs SET metadata_json='{}',
            definition_id=CASE WHEN rowid % ? = 0 THEN 'watch' ELSE 'def' || (rowid % ?) END,
            status=CASE rowid % ? WHEN 0 THEN 'succeeded' WHEN 1 THEN 'failed' ELSE 'canceled' END""",
            (definitions, definitions, statuses))
        for phase in ("before", "no notices", "pending"):
            if phase == "pending":
                for i, value in enumerate((None, "delivered", "pending", 1, True, [], {}), start=80):
                    conn.exec_driver_sql("UPDATE agent_runs SET metadata_json=? WHERE id=?",
                                         (json.dumps({"owed_failure_notice": {"state": value}}), f"r{i:04}"))
                conn.exec_driver_sql("UPDATE agent_runs SET metadata_json='malformed' WHERE id='r0090'")
            if phase != "before":
                conn.exec_driver_sql("ANALYZE")
            for key in ("startup", "watch", "before", "capped"):
                sql, params = queries[key]
                plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
                assert "SCAN agent_runs" not in plan, (phase, plan)
                if key == "startup":
                    assert "ix_agent_runs_owed_notice (<expr>>? AND <expr><?)" in plan, plan
                    rows = conn.exec_driver_sql(sql, params).all()
                    assert rows == conn.exec_driver_sql(_legacy()[key]).all()
                    assert [row.run_id for row in rows] == (["r0082"] if phase == "pending" else [])
                elif definitions == statuses == 1:
                    # SQLite 3.45 can seek status alone when every row belongs
                    # to the same definition. This still visits zero settled rows.
                    assert re.search(r"SEARCH agent_runs USING INDEX \w+ \((?:definition_id=\? AND )?status=\?\)", plan), plan
                else:
                    assert "ix_agent_runs_definition_status (definition_id=? AND status=?)" in plan, plan
