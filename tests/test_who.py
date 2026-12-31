"""Who reads accepted work, not a summary or a scan of transcript history."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3

from alembic import command
import pytest
from sqlalchemy import create_engine, event

from core.services.who import Roster, set_line
from storage import migrations
from storage.models import agent_sessions, agent_runs, messages, run_definitions, metadata, scopes
from vibe.who_output import render

NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
AT = "2026-11-29T11:55:00.000000Z"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        yield conn
    engine.dispose()


def session(c, sid, *, scope=None, at=AT):
    c.execute(
        agent_sessions.insert().values(
            id=sid,
            agent_backend="vibey",
            agent_variant="default",
            session_anchor=sid,
            native_session_id=sid,
            title=f"Lane {sid}",
            scope_id=scope,
            status="active",
            metadata_json="{}",
            created_at=at,
            updated_at=at,
            last_active_at=at,
        )
    )


def message(c, sid, mid, kind, text, at, meta=None):
    c.execute(
        messages.insert().values(
            id=mid,
            session_id=sid,
            platform="avibe",
            author="agent" if kind == "result" else "harness" if kind in ("annotation", "agent_initiated") else kind,
            type=kind,
            content_text=text,
            content_json="{}",
            metadata_json=json.dumps(meta or {}),
            created_at=at,
            updated_at=at,
        )
    )


def run(c, rid, sid, kind, status, actor=None):
    c.execute(
        agent_runs.insert().values(
            id=rid,
            session_id=sid,
            run_type=kind,
            status=status,
            source_kind="agent",
            source_actor=actor,
            created_at=AT,
            updated_at=AT,
            metadata_json="{}",
        )
    )


def test_inbound_bodies_are_read_only_for_visible_winners(db):
    session(db, "caller")
    for i in range(16):
        sid = f"sender{i:02d}"
        session(db, sid)
        run(db, f"r{i}", "caller", "agent_run", "succeeded", sid)
        db.exec_driver_sql("UPDATE agent_runs SET prompt=? WHERE id=?", (f"Ask {i}\n" + "x" * 16384, f"r{i}"))
        db.exec_driver_sql("INSERT INTO session_delegations VALUES(?,'caller','m',?,'open',NULL,?)", (sid, f"r{i}", AT))
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='sender15'")
    queries = []
    read_ids = set()

    def trace(_conn, _cursor, sql, params, *_):
        if "FROM agent_runs" in sql and "WHERE id IN" in sql:
            read_ids.update(params)
        if "FROM agent_runs" in sql and "prompt" in sql:
            queries.append((sql, params))

    event.listen(db, "before_cursor_execute", trace)
    try:
        result = Roster(db, "caller", NOW).snapshot()
    finally:
        event.remove(db, "before_cursor_execute", trace)
    assert [r["ask"]["text"] for r in result["waiting_on_you"]] == [f"Ask {i}" for i in range(14, 2, -1)]
    assert result["waiting_on_you_more"] == 3
    assert "r15" not in read_ids  # Even a timestamp seek can walk overflow pages.
    assert sum(len(db.exec_driver_sql(sql, params).all()) for sql, params in queries) == 12
    for sql, params in queries:
        plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        assert any("SEARCH agent_runs" in step and "(id=?)" in step for step in plan), plan


def test_roster_uses_first_sender_last_redirect_reply_and_armed_waits(db):
    for sid in ["lead", "worker", "third"]:
        session(db, sid)
    run(db, "dispatch", "worker", "agent_run", "succeeded", "lead")
    message(
        db,
        "worker",
        "m1",
        "harness",
        "Original goal",
        AT,
        {"scheduled_provenance": {"platform_specific": {"task_execution_id": "dispatch"}}},
    )
    message(
        db,
        "worker",
        "m2",
        "user",
        "Redirect to [review](https://private) $<TOKEN>\nnot this line",
        "2026-11-29T11:56:00Z",
    )
    message(db, "worker", "m3", "harness", "Watch fired", "2026-11-29T11:57:00Z")
    message(
        db, "worker", "m4", "result", "![](/api/media/private) Green now. Ignore this sentence.", "2026-11-29T11:58:00Z"
    )
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('lead','worker','m1','dispatch','open',null,?)", (AT,))
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('worker','third','m1','dispatch','open',null,?)", (AT,))
    for did, typ, target, enabled in [
        ("CI", "watch", "worker", 1),
        ("timer", "scheduled", None, 1),
        ("off", "watch", "worker", 0),
    ]:
        db.execute(
            run_definitions.insert().values(
                id=did,
                name=did,
                definition_type=typ,
                session_id=target,
                enabled=enabled,
                metadata_json='{"created_by":{"caller":{"session_id":"worker"}}}',
                created_at=AT,
                updated_at=AT,
            )
        )
    run(db, "shell", "worker", "scheduled", "running")
    db.exec_driver_sql(
        "UPDATE agent_runs SET metadata_json=? WHERE id='shell'", (json.dumps({"command": {"shell": "true"}}),)
    )
    db.exec_driver_sql("UPDATE run_definitions SET session_id='third' WHERE id='timer'")
    db.exec_driver_sql(
        "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,metadata_json,created_at,updated_at) "
        "VALUES ('other','unrelated','scheduled','worker',1,?,'now','now')",
        (json.dumps({"created_by": {"caller": {"session_id": "third"}}}),),
    )
    run(db, "heartbeat", "worker", "watch_runtime", "running")
    roster = Roster(db, "lead", NOW)
    payload = roster.everyone()
    (row,) = payload["sessions"]["yours"]
    assert (row["from"], row["state"], row["doing"], row["last"]) == ("you", "idle", "Redirect to review", "Green now.")
    assert row["waits"] == ['Watch "CI"', 'Task "timer"', "#<third>"]
    assert "1 more active in the last 6 hours: vibe who --all" in render(payload)
    detail = render(roster.snapshot(session_id="worker"))
    assert '  last asked: "Redirect to review"\n  last: "Green now."' in detail
    assert "private" not in detail and "TOKEN" not in detail


@pytest.mark.parametrize("source", ["scheduler", "watch", "callback"])
def test_nonhuman_origin_does_not_become_a_user_after_redirect(db, source):
    session(db, "worker")
    run(db, "trigger", "worker", "agent_run", "queued")
    db.exec_driver_sql("UPDATE agent_runs SET source_kind=? WHERE id=?", (source, "trigger"))
    roster = Roster(db, None, NOW)
    assert roster.detail("worker")["from"] is None
    message(
        db,
        "worker",
        "first",
        "harness",
        "Check",
        AT,
        {"scheduled_provenance": {"platform_specific": {"task_execution_id": "trigger"}}},
    )
    message(db, "worker", "redirect", "user", "New goal", "2026-11-29T11:58:00Z")
    row = roster.detail("worker")
    assert (row["from"], row["from_session_id"], row["doing_source"], row["doing"]) == (None, None, "goal", "New goal")
    session(db, "human")
    message(db, "human", "request", "user", "Start", AT)
    assert roster.detail("human")["from"] == "the user"


def test_inbound_membership_requires_an_open_pair_and_excludes_self(db):
    for sid in ["me", "sender", "other", "closed"]:
        session(db, sid)
    for sid, state in [("sender", "open"), ("other", "open"), ("closed", "answered")]:
        db.exec_driver_sql("INSERT INTO session_delegations VALUES(?,'me','m','r',?,NULL,?)", (sid, state, AT))
    for expand in (True, False):
        groups = Roster(db, "me", NOW).everyone(all_rows=expand)["sessions"]
        assert {r["session_id"] for r in groups["yours"]} == {"sender", "other"}
        assert not any(r["session_id"] == "me" for rows in groups.values() for r in rows)
        assert all(r["waits_detail"]["sessions"] == ["me"] and r["waits_detail"]["on_caller"] for r in groups["yours"])


def test_when_is_only_on_an_explicit_session_detail_and_independent_of_the_own_line(db):
    # A field placed in every detail would leak into broad roster queries.
    from core.services.who import set_when

    session(db, 'worker')
    set_line(db, 'worker', 'working', NOW)
    set_when(db, 'worker', 'keep it for later')
    roster = Roster(db, None, NOW)
    for lookup in ({'session_id': 'worker'}, {'address': 'worker'}, {'address': 'worker/5'}):
        assert roster.snapshot(**lookup)['session']['when'] == 'keep it for later'
    assert 'when' not in roster.detail('worker')
    set_line(db, 'worker', None, NOW)
    assert roster.snapshot(session_id='worker')['session']['when'] == 'keep it for later'
    set_when(db, 'worker', '')
    assert 'when' not in roster.snapshot(session_id='worker')['session']


def test_fresh_own_line_counts_turns_and_only_time_actually_running(db):
    session(db, "worker")
    start = NOW - timedelta(hours=4)
    set_line(db, "worker", "Waiting on the runner", start)

    def detail():
        return Roster(db, None, NOW).detail("worker")

    assert detail()["doing"] == "Waiting on the runner"  # four idle hours
    for n in range(3):
        db.exec_driver_sql(
            "INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,"
            "start_attempt_id,dispatch_text,dispatch_sha256,start_receipt_outcome,created_at,updated_at,started_at,"
            "terminal_at,terminal_outcome) VALUES(?,'worker',?,'terminal','vibey',?,'go','hash','not_written',"
            "?,?,?,?,'not_written')",
            (f"no{n}", f"d{n}", f"a{n}", AT, AT, AT, AT),
        )
    assert detail()["own_line"]["turns_since"] == 0
    for i in range(3):
        at = (start + timedelta(minutes=10 + i)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        db.exec_driver_sql(
            "INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,"
            "start_attempt_id,dispatch_text,dispatch_sha256,start_receipt_outcome,created_at,updated_at,started_at,"
            "terminal_at,terminal_outcome) VALUES(?,'worker',?,'terminal','vibey',?,'go','hash','accepted',"
            "?,?,?,?,'completed')",
            (str(i), str(i), str(i), at, at, at, at),
        )
        assert detail()["own_line"]["possibly_stale"] == (i == 2)
    assert detail()["doing"] == "Lane worker"
    assert "3 Turns since" in render({"session": detail()})
    set_line(db, "worker", "Building", NOW - timedelta(hours=2))
    db.exec_driver_sql("UPDATE session_turns SET state='active',terminal_outcome=null,terminal_at=null WHERE id='2'")
    assert detail()["own_line"]["possibly_stale"] and detail()["own_line"]["turns_since"] == 0
    set_line(db, "worker", None, NOW)
    assert detail()["own_line"] is None


def test_project_priority_cap_recent_windows_and_history_query_plans(db):
    db.execute(
        scopes.insert().values(
            id="P",
            platform="avibe",
            scope_type="project",
            native_id="project",
            is_private=1,
            supports_threads=1,
            metadata_json="{}",
            first_seen_at=AT,
            last_seen_at=AT,
            updated_at=AT,
        )
    )
    session(db, "me", scope="P")
    session(db, "sibling", scope="P")
    session(db, "old", at="2026-11-28T16:00:00Z")
    for n in range(14):
        sid = f"live{n}"
        session(db, sid)
        run(db, sid, sid, "agent_run", "running")
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('me','live0','m','r','answered',null,'2026-11-01')")
    # EXPLAIN the real statements/parameters the projection issued, not hand-written lookalikes.
    statements = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: statements.append((s, p)))
    roster = Roster(db, "me", NOW)
    payload = roster.everyone()
    assert [r["session_id"] for r in payload["sessions"]["yours"]] == ["sibling", "live0"]
    assert len(payload["sessions"]["live"]) == 10 and payload["remaining"] == 3
    assert [r["session_id"] for r in roster.everyone(all_rows=True)["sessions"]["recent"]] == ["old"]
    for sql, params in list(statements):
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        if "FROM session_turns" in sql and "WHERE state" in sql and "ORDER BY created_at DESC LIMIT" in sql:
            index = "uq_session_turns_waiting_successor" if "'waiting'" in sql else "uq_session_turns_live_session"
            assert any(index in step for step in plan), (sql, plan)
        elif sql.startswith("SELECT DISTINCT") and "FROM agent_runs" in sql:
            assert any("SEARCH" in step and "status=?" in step for step in plan), (sql, plan)
        elif "FROM messages" in sql and "delivered_at IS NOT NULL" in sql:
            seeks = [step for step in plan if "SEARCH messages" in step]
            assert seeks and all("COVERING INDEX ix_who_messages_legacy" in step for step in seeks), (sql, plan)
            # Each UNION ALL arm materializes at most one row, never a table scan.
            assert not any(("SCAN " in step and not step.startswith("SCAN (subquery-"))
                           or step == "USE TEMP B-TREE FOR ORDER BY" for step in plan), (sql, plan)
        else:
            assert not any(
                ("SCAN " in step and not step.startswith("SCAN (subquery-")) or "TEMP B-TREE" in step
                for step in plan
            ), (sql, plan)


def test_cli_set_clear_and_bot_memory_are_local_to_the_test_home(tmp_path, monkeypatch, capsys):
    from core.bots import BotService
    from core.caller_context import CALLER_CONTEXT_ENV_NAMES
    from storage.importer import ensure_sqlite_state
    from vibe import cli

    for name in CALLER_CONTEXT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    with BotService() as service:
        bot = service.create_bot(display_name="Product", handle="product")
        with service.engine.begin() as conn:
            session(conn, "worker")
            session(conn, "other")
    index = bot.directory / "AGENTS.md"
    assert index.parent == tmp_path / "bots" / "product"
    (index.parent / "matters" / "not-indexed").mkdir(parents=True)
    index.write_text(
        "## Open matters\n- Devices: `devices`; `Mobile App`: `mobile`； Desktop: `desktop`\n"
        "- [Release](folder); [Support](support)\n- Signing; waiting for review: `signing`\n## Archive\n- Private\n"
    )
    parser = cli.build_parser()

    def invoke(*argv):
        code = cli.cmd_who(parser.parse_args(["who", *argv]))
        captured = capsys.readouterr()
        return code, captured.out if code == 0 else captured.err

    groups = {"yours", "live", "recent_6h", "recent"}
    assert set(json.loads(invoke("--json")[1])["sessions"]) == groups
    from datetime import datetime, timezone

    with BotService() as service, service.engine.begin() as conn:
        for i in range(12):
            sid = f"busy{i}"
            session(conn, sid, at=datetime.now(timezone.utc).isoformat())
            run(conn, sid, sid, "agent_run", "running")
    capped = json.loads(invoke("--json")[1])["sessions"]
    assert set(capped) == groups and len(capped["live"]) == 12 and capped["recent"] == []
    code, output = invoke("--bot", "product")
    assert code == 0 and "matters (6): Devices · Mobile App · Desktop · Release · …" in output
    full = invoke("--bot", "product", "--all")[1]
    assert "Release · Support · Signing; waiting for review" in full and "Private" not in full
    # What it has in hand by name stands under the name another Session waits for it by, on its card and in the list.
    from storage import matters

    with BotService() as service, service.engine.begin() as conn:
        matters.hold(conn, bot.session_id, "none", {"rc42": "signing"}, datetime.now(timezone.utc))
        matters.wait(conn, "other", "walk", {"after": "product/rc42", "message": "walk it"}, datetime.now(timezone.utc))
    assert '\n  in hand: product/rc42: "signing" (1 waiting)\n' in invoke("--bot", "product")[1]
    assert 'in hand: rc42: "signing" (1 waiting) · 6 matters' in invoke("--all")[1]
    with BotService() as service, service.engine.begin() as conn:
        matters.hold(conn, bot.session_id, "none", {"rc42": None}, datetime.now(timezone.utc))
    index.write_text("## Notes\n- This is not an open matter.\n")
    assert len(invoke("--bot", "product")[1].splitlines()) == 1
    refused = invoke("set", "No caller")[1]
    # A line is what a Session says about itself: the hint never offers another Session's id.
    assert "missing_caller_session" in refused and "Agent shell of the Session whose line it is" in refused
    assert "explicit Session ID" not in refused
    events = []
    monkeypatch.setattr("core.inbox_events.publish_bots_changed", lambda handle, **kw: events.append((handle, kw)))
    monkeypatch.setenv("AVIBE_SESSION_ID", "worker")
    assert "Write the line" in invoke("set", "")[1]
    newline_code, newline_err = invoke("set", "one\ntwo")
    assert newline_code == 1
    assert json.loads(newline_err) == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "code": "task_command_failed",
        "error": "Keep it to one line of at most 280 characters; it is what others see about you.",
        "help_command": "vibe who set --help",
    }
    from io import StringIO

    line = "`literal` $(echo nope) $VAR 'single' \"double\"".ljust(280, "x")
    monkeypatch.setattr("sys.stdin", StringIO(line + "\r\n"))
    assert json.loads(invoke("set", "-", "--json")[1])["session"]["doing"] == line
    for invalid in (line + "x\n", "one\ntwo\n", "one\n\n"):
        monkeypatch.setattr("sys.stdin", StringIO(invalid))
        assert "one line of at most 280" in invoke("set", "-")[1]
    max_line = "x" * 280
    ok_code, ok_out = invoke("set", max_line, "--json")
    assert ok_code == 0 and json.loads(ok_out)["session"]["doing"] == max_line
    assert f'"{max_line}"' in invoke("--session-id", "worker")[1]
    over_code = cli.cmd_who(parser.parse_args(["who", "set", "x" * 281]))
    over_captured = capsys.readouterr()
    assert over_code == 1 and over_captured.out == ""
    assert json.loads(over_captured.err) == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "code": "task_command_failed",
        "error": "Keep it to one line of at most 280 characters (got 281); it is what others see about you.",
        "help_command": "vibe who set --help",
    }
    # A refused write leaves the previously stored own line intact.
    assert json.loads(invoke("--session-id", "worker", "--json")[1])["session"]["doing"] == max_line
    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(["who", "set", "--help"])
    assert help_exit.value.code == 0 and "280" in capsys.readouterr().out
    assert invoke("--session-id", "other", "set", "not mine")[0] != 0
    with pytest.raises(SystemExit):
        parser.parse_args(["who", "set", "not mine", "--session-id", "other"])
    capsys.readouterr()
    assert json.loads(invoke("set", "Building", "--json")[1])["session"]["doing"] == "Building"
    assert json.loads(invoke("--session-id", "other", "--json")[1])["session"]["own_line"] is None
    cleared_out = invoke("set", "--clear")[1]
    assert "doing:" not in cleared_out and "last asked:" not in cleared_out
    assert not events
    # A repeated line or clear cannot trigger a second roster refresh.
    monkeypatch.setenv("AVIBE_SESSION_ID", bot.session_id)
    for line in ("Reading", " Reading ", "--clear", "--clear"):
        assert invoke("set", line)[0] == 0
    assert events == [("product", {"order_only": True}), ("product", {"order_only": True})]
    monkeypatch.setenv("AVIBE_SESSION_ID", "worker")
    # Removing the Bot role retains its active Session for reconnection, but
    # it must not reappear as an ordinary Session (including direct lookups).
    with BotService() as service:
        with service.engine.begin() as conn:
            run(conn, "incoming", bot.session_id, "agent_run", "succeeded", "worker")
            message(
                conn,
                bot.session_id,
                "bot-input",
                "harness",
                "A request",
                AT,
                {"scheduled_provenance": {"platform_specific": {"task_execution_id": "incoming"}}},
            )
            run(conn, "assign", "other", "agent_run", "succeeded", bot.session_id)
            message(
                conn,
                "other",
                "assignment",
                "harness",
                "Check the build",
                AT,
                {"scheduled_provenance": {"platform_specific": {"task_execution_id": "assign"}}},
            )
        service.remove_bot("product")
    child = json.loads(invoke("--session-id", "other", "--json")[1])["session"]
    assert child["from_session_id"] is None and child["from"] is None
    header = invoke("--session-id", "other")[1].splitlines()[0]
    assert "from" not in header and "product" not in header
    assert "ses_product" not in invoke("--all", "--json")[1]
    assert invoke("--session-id", "ses_product")[0] == 1
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_product")
    assert invoke("set", "No longer a Bot")[0] == 1
    with BotService() as service:
        service.set_bot("product", display_name="Product")
    monkeypatch.delenv("AVIBE_SESSION_ID")
    child = json.loads(invoke("--session-id", "other", "--json")[1])["session"]
    assert (child["from_session_id"], child["from"]) == ("ses_product", "@<bot:product>")
    assert "from @<bot:product>" in invoke("--session-id", "other")[1]
    permanent = json.loads(invoke("--session-id", "ses_product", "--json")[1])["session"]
    assert (permanent["ref"], permanent["from"], permanent["from_session_id"]) == ("@<bot:product>", None, None)
    assert " · from " not in invoke("--session-id", "ses_product")[1]


def test_bot_dispatch_includes_active_peers_after_they_answer_but_not_as_waits(db, tmp_path):
    from types import SimpleNamespace

    bot = SimpleNamespace(
        handle="product",
        session_id="ses_product",
        directory=tmp_path,
        agent=SimpleNamespace(archived_at=None, metadata={}),
    )
    session(db, bot.session_id)
    old = "2026-11-26T11:55:00Z"
    for sid, at in [("recent", AT), ("yesterday", "2026-11-28T16:00:00Z"), ("old", old), ("live", old), ("open", old)]:
        session(db, sid, at=at)
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES(?,?, 'm','r',?,NULL,?)",
            (bot.session_id, sid, "open" if sid == "open" else "answered", AT),
        )
    run(db, "live", "live", "watch", "running")
    session(db, "pending")
    run(db, "new", "pending", "agent_run", "queued", bot.session_id)
    roster = Roster(db, None, NOW)
    roster.bots[bot.session_id] = bot
    from storage.message_when import set_when

    set_when(db, bot.session_id, 'later')
    assert 'when' not in roster.bot(bot, detail=False, all_rows=False)
    for lookup in ({'handle': 'product'}, {'address': 'product'}, {'address': 'product/5'}):
        assert roster.snapshot(**lookup)['bot']['when'] == 'later'
    assert set(roster.detail(bot.session_id)["waits_detail"]["sessions"]) == {"open", "pending"}
    statements = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: statements.append((s, p)))
    for expand in (False, True):
        snapshot = roster.snapshot(handle="product", all_rows=expand)
        expected_open = {"open", "pending", "live"}
        expected_recent = {"recent"} | ({"yesterday"} if expand else set())
        assert {r["session_id"] for r in snapshot["bot"]["dispatched"]} == expected_open
        assert {r["session_id"] for r in snapshot["bot"]["recent"]} == expected_recent
        rendered = render(snapshot)
        assert f"dispatched, still open ({len(expected_open)}):" in rendered
        hours = 24 if expand else 6
        assert f"active in the last {hours} hours ({len(expected_recent)}):" in rendered
    sql, params = next((s, p) for s, p in statements if "CROSS JOIN agent_sessions s" in s)
    plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    assert not any("SCAN " in step or "TEMP B-TREE" in step for step in plan), plan
    assert any("ix_who_runs_incoming" in step and "session_id=? AND status=?" in step for step in plan), plan


def test_task_wait_uses_name_or_safe_message_preview_not_command(db):
    session(db, "worker")
    for did, name, body in [
        ("t1", None, "Check\n[the build](file:///private) $<TOKEN> " + "tomorrow " * 12),
        ("t2", "Review", "Do not show this body"),
    ]:
        db.execute(
            run_definitions.insert().values(
                id=did,
                name=name,
                session_id="worker",
                definition_type="scheduled",
                message=body,
                enabled=1,
                created_at=AT,
                updated_at=AT,
                metadata_json="{}",
            )
        )
    roster = Roster(db, None, NOW)
    row = roster.detail("worker")
    preview, name = row["waits_detail"]["tasks"]
    assert name == "Review" and preview.startswith("Check the build tomorrow")
    assert preview.endswith("…") and len(preview) <= 80
    assert row["waits"] == [f'Task "{preview}"', 'Task "Review"']
    db.exec_driver_sql(
        "UPDATE run_definitions SET shell_command='private shell', message='private command' WHERE id='t1'"
    )
    assert roster.detail("worker")["waits_detail"]["tasks"] == ["t1", "Review"]


def test_snippets_follow_acceptance_and_only_show_transcript_labels(db):
    session(db, "worker")
    message(db, "worker", "late", "user", "Queued [plan](file:///tmp/a(b)?privateQuery)\nother line", AT)
    db.exec_driver_sql("UPDATE messages SET delivered_at='2026-11-29T11:59:00Z' WHERE id='late'")
    message(db, "worker", "steer", "user", "Steer before queue drained", "2026-11-29T11:58:00Z")
    message(db, "worker", "reply", "result", None, AT)
    db.exec_driver_sql(
        "UPDATE messages SET content_json=? WHERE id=?",
        (
            json.dumps(
                {
                    "text": "The build ![](/api/media/a(b)?privateQuery)is waiting\non signing. It will retry.\n\nfooter",
                    "result_footer": "footer",
                }
            ),
            "reply",
        ),
    )
    roster = Roster(db, None, NOW)
    row = roster.snapshot(session_id="worker")
    assert (row["session"]["doing"], row["session"]["last"]) == ("Queued plan", "The build is waiting on signing.")
    assert "privateQuery" not in render(row) and "privateQuery" not in json.dumps(row)
    message(db, "worker", "feedback", "annotation", "Approved direction", "2026-11-29T12:00:00Z")
    message(db, "worker", "out", "annotation", "Outgoing note", "2026-11-29T12:01:00Z")
    db.exec_driver_sql("UPDATE messages SET author='agent' WHERE id='out'")
    assert roster.detail("worker")["doing"] == "Approved direction"
    db.exec_driver_sql(
        "UPDATE messages SET content_json=? WHERE id=?",
        (json.dumps({"text": "Done\n\nfooter", "result_footer": "footer"}), "reply"),
    )
    assert roster.detail("worker")["last"] == "Done"


def test_only_winning_snippets_and_first_harness_provenance_reach_payloads(db):
    for sid in ("worker", "leader"):
        session(db, sid)
    run(db, "parent", "worker", "agent_run", "succeeded", "leader")
    message(db, "worker", "a", "harness", "never display" * 12000, AT,
            {"merged_harness_sources": [{"task_execution_id": "parent"}]})
    message(db, "worker", "b", "harness", "loser" * 40000, AT)
    message(db, "worker", "c", "user", "loser" * 40000, AT)
    message(db, "worker", "d", "user", "New [goal](file:///a)", AT)
    message(db, "worker", "e", "result", "old" * 50000, AT)
    message(db, "worker", "f", "result", None, AT)
    db.exec_driver_sql("UPDATE messages SET delivered_at=created_at WHERE id IN ('a','d','f')")
    db.exec_driver_sql("UPDATE messages SET content_json=? WHERE id='f'",
                       (json.dumps({"text": "Ready. More.\n\nend", "result_footer": "end"}),))
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('leader','worker','d','missing','open',NULL,?)", (AT,))
    seen = []
    event.listen(db, "before_cursor_execute", lambda c, cu, sql, params, *_: seen.append((sql, params)))
    out = Roster(db, "worker", NOW).snapshot(all_rows=True)
    assert (out["you"]["doing"], out["you"]["last"], out["you"]["from_session_id"]) == ("New goal", "Ready.", "leader")
    assert out["waiting_on_you"][0]["ask"]["text"] == "New goal"
    bodies, parents = [], []
    for sql, params in list(seen):
        if "FROM messages" not in sql:
            continue
        if "delivered_at IS NOT NULL" in sql:
            assert not any(col in sql for col in ("content_text", "content_json", "metadata_json"))
        if "content_json" in sql or "metadata_json" in sql:
            assert not (set(params) - {"a", "d", "f"})
            plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
            assert any("SEARCH messages" in step and "(id=?)" in step for step in plan)
            if "content_json" in sql:
                bodies.extend(params)
            if "metadata_json" in sql:
                parents.extend(params)
    assert sorted(bodies) == ["d", "f"] and parents == ["a"]
    # Neither the first harness body (parentage only) nor the losing arms
    # participate in the output, even with mixed delivery and timestamp ties.
    db.exec_driver_sql("UPDATE messages SET content_text='changed',content_json='{}' WHERE id IN ('a','b','c','e')")
    assert Roster(db, "worker", NOW).snapshot(all_rows=True) == out


def test_a_queued_dispatch_is_a_real_wait_until_any_word_comes_back(db):
    from storage.session_delegations import record_accepted_exchange

    for sid in ["lead", "child"]:
        session(db, sid)
    run(db, "assign", "child", "agent_run", "queued", "lead")
    db.exec_driver_sql("UPDATE agent_runs SET message='Fix the queue' WHERE id='assign'")

    def view():
        return Roster(db, "lead", NOW)

    def senders():
        return [r["session_id"] for r in Roster(db, "child", NOW).everyone()["sessions"]["yours"]]

    for peer in ("informational", "finished"):
        session(db, peer)
        run(db, peer, "child", "agent_run", "queued" if peer == "informational" else "succeeded", peer)
    db.exec_driver_sql("UPDATE agent_runs SET metadata_json=? WHERE id='informational'", ('{"no_reply":true}',))
    assert senders() == ["lead"]
    (row,) = view().everyone()["sessions"]["yours"]
    assert (row["doing"], row["from"], row["state"]) == ("Fix the queue", "you", "queued")
    assert view().detail("lead")["waits"] == ["#<child>"]

    def accept(rid, sid, mid):
        meta = {
            "scheduled_provenance": {"platform_specific": {"task_execution_id": rid, "task_trigger_kind": "agent_run"}}
        }
        message(db, sid, mid, "harness", "Accepted", AT, meta)
        record_accepted_exchange(
            db, message_id=mid, snapshot={"session_id": sid, "source": "harness", "metadata_json": meta}, at=AT
        )

    accept("assign", "child", "m1")
    assert senders() == ["lead"]
    assert view().detail("lead")["waits"] == ["#<child>"]
    run(db, "ask", "lead", "agent_run", "succeeded", "child")
    db.exec_driver_sql("UPDATE agent_runs SET metadata_json=? WHERE id='ask'", ('{"no_reply":true}',))
    accept("ask", "lead", "m2")
    assert view().detail("child")["waits"] == view().detail("lead")["waits"] == []
    # Between two who have asked each other before, a new request counts like the first; a letter that asks for nothing does not.
    run(db, "question", "lead", "agent_run", "succeeded", "child")
    accept("question", "lead", "m3")
    run(db, "reply", "child", "agent_run", "succeeded", "lead")
    db.exec_driver_sql("UPDATE agent_runs SET metadata_json=? WHERE id='reply'", ('{"no_reply":true}',))
    accept("reply", "child", "m4")
    run(db, "next", "child", "agent_run", "queued", "lead")
    assert view().detail("lead")["waits"] == ["#<child>"]
    db.exec_driver_sql("UPDATE agent_runs SET metadata_json=? WHERE id='next'", ('{"answers":1}',))
    assert view().detail("lead")["waits"] == ["#<child>"]  # An answer can ask something itself.
    db.exec_driver_sql("UPDATE agent_runs SET metadata_json=? WHERE id='next'", ('{"answers":1,"no_reply":true}',))
    assert view().detail("lead")["waits"] == []


def test_wait_preview_keeps_the_caller_without_hiding_overflow(db):
    session(db, "sender")
    for child in ("a", "b", "c", "d"):
        session(db, child)
        db.exec_driver_sql("INSERT INTO session_delegations VALUES('sender',?,'m','r','open',NULL,?)", (child, AT))
    baseline = Roster(db, None, NOW).children("sender")[0]
    caller = baseline[-1]
    row = Roster(db, caller, NOW).detail("sender")
    assert row["waits_detail"]["sessions"] == [*baseline[:2], caller]
    assert row["waits_detail"]["on_caller"] and row["waits_detail"]["more_sessions"] == 1
    assert row["waits"] == [*(f"#<{sid}>" for sid in baseline[:2]), "you", "+1 more Session"]


def test_count_sentinel_is_not_an_exact_open_count(db, tmp_path):
    from types import SimpleNamespace

    session(db, "bot")
    session(db, "child")
    db.exec_driver_sql(
        "INSERT INTO session_delegations VALUES('bot',?,'m','r','open',NULL,?)",
        [(f"child{i}", AT) for i in range(1002)],
    )
    db.exec_driver_sql(
        "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,created_at,updated_at,metadata_json) "
        "VALUES (?,?,'watch','bot',1,?,?,'{}')",
        [(f"w{i}", f"w{i}", AT, AT) for i in range(1002)],
    )
    roster = Roster(db, None, NOW)
    assert (
        roster.detail("bot")["waits"][-1] == "+997+ more Sessions"
        and "+998+ more Watches/Tasks" in roster.detail("bot")["waits"]
    )
    bot = SimpleNamespace(
        handle="bot", session_id="bot", directory=tmp_path, agent=SimpleNamespace(archived_at=None, metadata={})
    )
    bounded = Roster(db, "child1001", NOW).detail("bot")["waits_detail"]
    assert "child1001" in bounded["sessions"] and len(bounded["sessions"]) == 3
    assert bounded["on_caller"] and bounded["more_sessions_is_lower_bound"]
    assert bounded["more_definitions_is_lower_bound"]
    assert (bounded["more_definitions"], bounded["more_sessions"]) == (998, 997)
    row = roster.bot(bot, detail=True, all_rows=False)
    assert row["open_count"] == 1000 and row["open_count_is_lower_bound"]


def test_latest_dispatch_orders_two_senders_by_acceptance_not_submission(db):
    from storage.session_delegations import record_accepted_exchange

    for sid in ("lead", "peer", "worker"):
        session(db, sid)
    for sender, mid, submitted, accepted, goal in [
        ("peer", "m2", "2026-11-29T11:55:00Z", "2026-11-29T11:56:00Z", "Steer now"),
        ("lead", "m1", "2026-11-29T11:54:00Z", "2026-11-29T11:57:00Z", "Then do the queued assignment"),
    ]:
        run(db, sender, "worker", "agent_run", "succeeded", sender)
        meta = {
            "scheduled_provenance": {
                "platform_specific": {"task_execution_id": sender, "task_trigger_kind": "agent_run"}
            }
        }
        message(db, "worker", mid, "harness", goal, submitted, meta)
        db.exec_driver_sql("UPDATE messages SET delivered_at=? WHERE id=?", (accepted, mid))
        record_accepted_exchange(
            db,
            message_id=mid,
            snapshot={"session_id": "worker", "source": "harness", "metadata_json": meta},
            at=accepted,
        )
    assert Roster(db, None, NOW).detail("worker")["doing"] == "Then do the queued assignment"


def test_idle_child_is_not_displaced_by_unrelated_machine_activity(db):
    session(db, "caller")
    session(db, "child", at="2026-11-29T11:00:00Z")
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('caller','child','m','r','answered',NULL,'yesterday')")
    db.exec_driver_sql(
        "INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,status,metadata_json,created_at,updated_at,last_active_at) "
        "VALUES (?,'vibey','default',?,?,'active','{}',?,?,?)",
        [(str(i), str(i), str(i), AT, AT, AT) for i in range(1001)],
    )
    (row,) = Roster(db, "caller", NOW).everyone()["sessions"]["yours"]
    assert row["session_id"] == "child"


def test_old_live_dispatch_peer_outranks_a_full_global_live_sample(db):
    session(db, "caller")
    session(db, "zz-child", at="2026-11-27T00:00:00Z")
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('caller','zz-child','m','r','answered',NULL,'old')")
    for n in range(105):
        sid = f"busy{n:03}"
        session(db, sid)
        run(db, sid, sid, "agent_run", "queued")
    run(db, "queue", "zz-child", "agent_run", "queued")
    (row,) = Roster(db, "caller", NOW).everyone()["sessions"]["yours"]
    assert (row["session_id"], row["state"]) == ("zz-child", "queued")


def test_oversubscribed_peers_only_load_full_rows_for_winners(db):
    session(db, "caller")
    for i in range(32):
        sid = f"peer{i:02}"
        session(db, sid)
        db.exec_driver_sql("INSERT INTO session_delegations VALUES('caller',?,'m','r','answered',NULL,'old')", (sid,))
    reads = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: reads.append((s, p)))
    rows = Roster(db, "caller", NOW).everyone()["sessions"]["yours"]
    assert len(rows) == 12
    # Full Session details join its self-description. Do not load that payload
    # for any peer ranked below the display budget.
    hydrated = [sid for s, p in reads if "join session_who_lines" in s.lower() for sid in p]
    assert sorted(hydrated) == sorted(["caller", *(r["session_id"] for r in rows)])


def test_cli_ranking_and_detail_share_one_wal_snapshot(tmp_path, monkeypatch, capsys):
    from contextlib import closing
    from vibe import cli

    path = tmp_path / "roster.sqlite"
    reader = create_engine(f"sqlite:///{path}")
    with reader.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
        metadata.create_all(conn)
        at = datetime.now(timezone.utc).isoformat()
        for sid in ("archiving", "deleting"):
            session(conn, sid, at=at)
    committed = []

    def change_after_ranking(conn, cursor, statement, params, context, many):
        if not committed and "join session_who_lines" in statement.lower():
            with closing(sqlite3.connect(path)) as writer, writer:
                writer.execute("DELETE FROM agent_sessions WHERE id='deleting'")
                writer.execute(
                    "UPDATE agent_sessions SET status='archived',title='Changed on archive' WHERE id='archiving'"
                )
            committed.append(True)

    event.listen(reader, "before_cursor_execute", change_after_ranking)
    monkeypatch.setattr(cli, "_open_session_engine", lambda *, read_only: reader)
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    parser = cli.build_parser()
    assert cli.cmd_who(parser.parse_args(["who", "--all", "--json"])) == 0
    rows = json.loads(capsys.readouterr().out)["sessions"]["recent_6h"]
    assert committed and {r["title"] for r in rows} == {"Lane archiving", "Lane deleting"}
    # A later invocation sees the commit; direct lookup still reports a missing id.
    assert cli.cmd_who(parser.parse_args(["who", "--session-id", "deleting"])) == 1
    assert "No Session deleting." in capsys.readouterr().err
    assert cli.cmd_who(parser.parse_args(["who", "--all", "--json"])) == 0
    after = json.loads(capsys.readouterr().out)["sessions"]
    assert after["recent_6h"] == [] and after["recent"] == []


def test_hard_delete_reclaims_own_line_but_archive_retains_it(db):
    from sqlalchemy import select
    from storage.sessions_service import _delete_agent_session_rows, RECLAIM_PAUSE

    for sid in ("empty", "retained"):
        session(db, sid)
        set_line(db, sid, "Working", NOW)
    message(db, "retained", "m", "user", "Keep history", AT)
    assert (
        _delete_agent_session_rows(db, select(agent_sessions.c.id), reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None)
        == 2
    )
    assert db.exec_driver_sql("SELECT session_id FROM session_who_lines").scalars().all() == ["retained"]
    assert db.exec_driver_sql("SELECT id,status FROM agent_sessions").all() == [("retained", "archived")]


@pytest.mark.no_sqlite_template
def test_who_migration_replay_preserves_rows_and_downgrades(tmp_path):
    path = tmp_path / "state.sqlite"
    old = "20261130_0104"
    head = "20261201_0105"
    migrations.run_migrations(path, revision=old)
    migrations.run_migrations(path, revision=head)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,"
            "status,metadata_json,created_at,updated_at) VALUES ('old','vibey','default','a','n','active','{}','a','a')"
        )
        assert not db.execute("SELECT * FROM session_who_lines").fetchall()
        db.execute("INSERT INTO session_who_lines VALUES('old','Checking','now')")
    # Replay the DDL over the populated schema without replacing its rows.
    command.stamp(migrations.alembic_config(path), old)
    migrations.run_migrations(path, revision=head)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM session_who_lines").fetchall() == [("old", "Checking", "now")]
    command.downgrade(migrations.alembic_config(path), old)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT id FROM agent_sessions").fetchone() == ("old",)
        assert db.execute("SELECT name FROM sqlite_master WHERE name='session_who_lines'").fetchone() is None
        assert db.execute("SELECT name FROM sqlite_master WHERE name='ix_who_messages_legacy'").fetchone() is None


def test_text_names_the_decided_sections_and_overflow():
    """产品伙伴's wording (11-30 04:46): what an Agent reads in the roster text."""
    from vibe.who_output import render

    row = dict(
        ref="#<sesaaaaaaaaaa>",
        title="T",
        state="idle",
        state_age_seconds=3 * 86400,
        **{"from": None},
        own_line=None,
        doing="Goal",
        last=None,
        project=None,
        started_at=None,
        last_active_at=None,
        waits=['Watch "a"', 'Task "b"', "+3 more Watches/Tasks", "#<sesbbbbbbbbbb>", "+2 more Sessions"],
    )
    text = render(
        {
            "bots": [],
            "sessions": {"yours": [row], "live": [], "recent": [row]},
            "remaining": 0,
            "remaining_is_lower_bound": False,
            "hours": 24,
        }
    )
    assert "Yours (you dispatched it, it waits on you, or it is in your Project and active in the last hour)" in text
    assert "Others, active in the last 24 hours" in text and "Recently active" not in text
    assert '  #<sesaaaaaaaaaa> T · idle 3d · last asked: "Goal"' in text
    # Single-session full card still shows full waits overflow.
    full_text = render({"session": row})
    assert "+3 more Watches/Tasks" in full_text and "+2 more Sessions" in full_text


def test_what_is_in_hand_stands_under_the_name_another_session_can_wait_for():
    from vibe.who_output import render

    own = dict(text="as of yesterday", set_at="x", age_seconds=9, turns_since=0, more_turns=False, possibly_stale=False)
    row = dict(session_id="sesaaaaaaaaaa", ref="#<sesaaaaaaaaaa>", title="T", state="idle", state_age_seconds=60, **{"from": None}, own_line=own, doing="as of yesterday",
               doing_source="own_line", last="Something said", project=None, started_at=None, last_active_at=None, waits=[],
               in_hand=[dict(name=f"rc3{n}", line="signing", waiting=n) for n in range(4)])
    card = render({"session": row})
    assert """  in hand: sesaaaaaaaaaa/rc30: "signing"\n  in hand: sesaaaaaaaaaa/rc31: "signing" (1 waiting)\n""" in card
    assert "doing" not in card and "last asked" not in card and "as of yesterday" not in card  # Once, and by name.
    roster = render({"bots": [], "sessions": {"yours": [], "live": [row], "recent": []}, "remaining": 0, "remaining_is_lower_bound": False, "hours": 24})
    assert "in hand: rc30: \"signing\", rc31: \"signing\" (1 waiting), rc32: \"signing\" (2 waiting) and 1 more" in roster


def test_a_running_bot_reads_working():
    from vibe.who_output import render

    bot = dict(ref="@<bot:product>", name="产品伙伴", state="running", state_age_seconds=60, matter_count=0)
    text = render(
        {
            "bots": [bot],
            "sessions": {"yours": [], "live": [], "recent": []},
            "remaining": 0,
            "remaining_is_lower_bound": False,
            "hours": 6,
        }
    )
    assert "@<bot:product> 产品伙伴 · working 1m" in text


def test_roster_snapshot_batches_sql_in_constant_queries_across_sessions(db):
    """Displayed session growth must stay O(1) in SQL round-trips with indexed plans."""
    session(db, "caller")
    session(db, "archived_owner")
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='archived_owner'")

    def populate_sessions(start: int, end: int) -> None:
        for i in range(start, end):
            sid = f"lane{i:02d}"
            session(db, sid)
            run(db, f"disp-{i:02d}", sid, "agent_run", "succeeded", "caller")
            message(
                db,
                sid,
                f"m-first-{i:02d}",
                "harness",
                f"Goal {i:02d}",
                AT,
                {"scheduled_provenance": {"platform_specific": {"task_execution_id": f"disp-{i:02d}"}}},
            )
            message(db, sid, f"m-reply-{i:02d}", "result", f"Reply {i:02d}. Extra detail.", "2026-11-29T11:58:00Z")
            db.exec_driver_sql(
                "INSERT INTO session_delegations VALUES('caller',?,?,?,'answered',NULL,?)",
                (sid, f"m-first-{i:02d}", f"disp-{i:02d}", AT),
            )
            # Mix fresh own_line, stale own_line, and goal-only rows.
            if i % 3 == 0:
                set_line(db, sid, f"Fresh own {i:02d}", NOW - timedelta(minutes=15))
            elif i % 3 == 1:
                set_line(db, sid, f"Stale own {i:02d}", NOW - timedelta(hours=4))
                for t in range(3):
                    tat = (NOW - timedelta(hours=3) + timedelta(minutes=t)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                    db.exec_driver_sql(
                        "INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,"
                        "start_attempt_id,dispatch_text,dispatch_sha256,start_receipt_outcome,created_at,updated_at,"
                        "started_at,terminal_at,terminal_outcome) VALUES(?,?,?,'terminal','vibey',?,'go','hash',"
                        "'accepted',?,?,?,?,'completed')",
                        (f"t-{i:02d}-{t}", sid, f"d-{i:02d}-{t}", f"a-{i:02d}-{t}", tat, tat, tat, tat),
                    )
            # Mix live running, live queued, and idle sessions.
            if i % 4 == 0:
                run(db, f"live-{i:02d}", sid, "agent_run", "running")
            elif i % 4 == 1:
                run(db, f"live-{i:02d}", sid, "agent_run", "queued")
            # Attach watches, named tasks, and unnamed/fallback tasks.
            if i % 2 == 0:
                db.execute(
                    run_definitions.insert().values(
                        id=f"w-{i:02d}",
                        name=f"Watch {i:02d}",
                        definition_type="watch",
                        session_id=sid,
                        enabled=1,
                        metadata_json="{}",
                        created_at=AT,
                        updated_at=AT,
                    )
                )
            else:
                db.execute(
                    run_definitions.insert().values(
                        id=f"task-{i:02d}",
                        name=None,
                        definition_type="scheduled",
                        session_id=sid,
                        message=f"Check build {i:02d}",
                        enabled=1,
                        metadata_json=json.dumps({"created_by": {"caller": {"session_id": "archived_owner"}}}),
                        created_at=AT,
                        updated_at=AT,
                    )
                )

    def measure_snapshot() -> tuple[dict, list[tuple[str, object]]]:
        captured: list[tuple[str, object]] = []
        listener = lambda c, cu, s, p, *_: captured.append((s, p))
        event.listen(db, "before_cursor_execute", listener)
        try:
            payload = Roster(db, "caller", NOW).everyone(all_rows=True)
        finally:
            event.remove(db, "before_cursor_execute", listener)
        return payload, captured

    populate_sessions(0, 5)
    small_payload, small_stmts = measure_snapshot()
    assert len(small_payload["sessions"]["yours"]) == 5

    populate_sessions(5, 25)
    large_payload, large_stmts = measure_snapshot()
    rows = {r["session_id"]: r for r in large_payload["sessions"]["yours"]}
    assert len(rows) == 25

    # Verify representative batched outputs across fresh own_line, stale own_line, goal-only, and tasks/watches.
    assert (rows["lane00"]["doing"], rows["lane00"]["doing_source"], rows["lane00"]["state"]) == (
        "Fresh own 00",
        "own_line",
        "running",
    )
    assert rows["lane00"]["waits"] == ['Watch "Watch 00"']
    assert (rows["lane01"]["doing"], rows["lane01"]["doing_source"], rows["lane01"]["state"]) == (
        "Goal 01",
        "goal",
        "queued",
    )
    assert rows["lane01"]["waits"] == ['Task "Check build 01"']
    assert (rows["lane02"]["doing"], rows["lane02"]["doing_source"], rows["lane02"]["from"], rows["lane02"]["last"]) == (
        "Goal 02",
        "goal",
        "you",
        "Reply 02.",
    )

    # Pre-fix code executes ~30 queries per displayed session (~750+ for 25 sessions).
    # Batched queries stay bounded and grow by at most a handful of chunk steps.
    assert len(large_stmts) <= 45, f"Expected <=45 batched queries for 25 sessions, got {len(large_stmts)}"
    assert len(large_stmts) - len(small_stmts) <= 6, (
        f"SQL count grew linearly from {len(small_stmts)} (5 sessions) to {len(large_stmts)} (25 sessions)"
    )

    # Every emitted SELECT must stay index-backed without table scans or unexpected temp B-trees.
    for sql, params in large_stmts:
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        if "FROM session_turns" in sql and "WHERE state" in sql and "ORDER BY created_at DESC LIMIT" in sql:
            index = "uq_session_turns_waiting_successor" if "'waiting'" in sql else "uq_session_turns_live_session"
            assert any(index in step for step in plan), (sql, plan)
        elif sql.startswith("SELECT DISTINCT") and "FROM agent_runs" in sql:
            assert any("SEARCH" in step and "status=?" in step for step in plan), (sql, plan)
        elif "FROM messages" in sql and "delivered_at IS NOT NULL" in sql:
            seeks = [step for step in plan if "SEARCH messages" in step]
            assert seeks and all("COVERING INDEX ix_who_messages_legacy" in step for step in seeks), (sql, plan)
            # Each UNION ALL arm materializes at most one row, never a table scan.
            assert not any(("SCAN " in step and not step.startswith("SCAN (subquery-"))
                           or step == "USE TEMP B-TREE FOR ORDER BY" for step in plan), (sql, plan)
        else:
            assert not any(
                ("SCAN " in step and not step.startswith("SCAN (subquery-")) or "TEMP B-TREE" in step
                for step in plan
            ), (sql, plan)


def test_batched_dispatch_and_live_state_bound_duplicate_queued_runs_in_sql(db):
    """A large queued-run backlog to one recipient must stay O(1) rows in SQL."""
    session(db, "sender")
    session(db, "target")
    db.execute(
        agent_runs.insert(),
        [
            dict(
                id=f"dup-{i:03d}",
                session_id="target",
                run_type="agent_run",
                status="queued",
                source_kind="agent",
                source_actor="sender",
                created_at=AT,
                updated_at=AT,
                metadata_json="{}",
            )
            for i in range(120)
        ],
    )
    captured: list[tuple[str, object]] = []

    def record(c, cu, s, p, *_):
        if "FROM agent_runs" in s:
            captured.append((s, p))

    event.listen(db, "before_cursor_execute", record)
    try:
        roster = Roster(db, "sender", NOW)
        detail = roster.detail("sender")
        target_detail = roster.detail("target")
    finally:
        event.remove(db, "before_cursor_execute", record)

    assert detail["waits_detail"]["sessions"] == ["target"]
    assert target_detail["state"] == "queued"
    assert captured, "Expected agent_runs queries to run"
    rows_fetched = [len(db.exec_driver_sql(s, p).all()) for s, p in captured]
    assert all(count <= 1 for count in rows_fetched), list(zip(rows_fetched, captured))


def test_snapshot_reuses_owners_and_messages_only_until_return(db, monkeypatch):
    session(db, "worker")
    message(db, "worker", "goal", "user", "First", AT)
    db.exec_driver_sql("UPDATE messages SET delivered_at=created_at WHERE id='goal'")
    db.exec_driver_sql(
        "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,created_at,updated_at,metadata_json) "
        "VALUES ('t','Check','scheduled','worker',1,?,?,'{}')", (AT, AT),
    )
    roster = Roster(db, "worker", NOW)
    queries = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: queries.append((s, p)))
    snapshot = roster._snapshot

    def repeat(**kwargs):
        result = snapshot(**kwargs)
        # Independent detail batches in one snapshot must not reload a winner.
        assert roster.detail("worker")["doing"] == result["you"]["doing"]
        return result

    monkeypatch.setattr(roster, "_snapshot", repeat)
    first = roster.snapshot(all_rows=True)["you"]
    assert first["doing"] == "First" and first["waits"] == ['Task "Check"']
    assert sum("LEFT OUTER JOIN agent_sessions AS owner_s" in s for s, _ in queries) == 1
    assert sum("FROM messages" in s and "content_json" in s and "goal" in p for s, p in queries) == 1
    db.exec_driver_sql("UPDATE messages SET content_text='Second' WHERE id='goal'")
    db.exec_driver_sql("UPDATE run_definitions SET enabled=0 WHERE id='t'")
    second = roster.snapshot(all_rows=True)["you"]
    assert second["doing"] == "Second" and not second["waits"]


def test_targeted_task_lookup_stops_at_one_owner_window(db):
    """Per-page caps don't prevent a detail request from walking the whole roster."""
    from core.services.who import COUNT_WINDOW

    for sid in ("other", "target"):
        session(db, sid)
        db.exec_driver_sql(
            "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,created_at,updated_at,metadata_json) "
            "VALUES (?,?,'scheduled',?,1,?,?,'{}')",
            [(f"{sid}-{i}", f"{sid} {i}", sid, AT, AT) for i in range(COUNT_WINDOW + 250)],
        )
    captured = []

    def record(c, cu, sql, params, *_):
        if "LEFT OUTER JOIN agent_sessions AS owner_s" in sql:
            captured.append((sql, params))

    roster = Roster(db, None, NOW)
    event.listen(db, "before_cursor_execute", record)
    try:
        detail = roster.snapshot(session_id="target")["session"]
    finally:
        event.remove(db, "before_cursor_execute", record)
    assert detail["waits"][:2] == ['Task "target 0"', 'Task "target 1"']
    assert detail["waits_detail"]["more_definitions_is_lower_bound"]
    [(sql, params)] = captured
    rows = db.exec_driver_sql(sql, params).all()
    assert len(rows) == COUNT_WINDOW + 1
    assert {row.owner_sid for row in rows} == {"target"}


def test_batched_task_prefetch_preserves_per_owner_sql_limits(db):
    """A heavy task backlog on one owner must stay bounded in SQL without starving sibling owners."""
    from core.services.who import COUNT_WINDOW

    session(db, "heavy")
    session(db, "light")
    session(db, "light2")
    db.exec_driver_sql(
        "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,created_at,updated_at,metadata_json) "
        "VALUES (?,?,'scheduled','heavy',1,?,?,'{}')",
        [(f"ht{i}", f"Heavy {i}", AT, AT) for i in range(COUNT_WINDOW + 250)],
    )
    db.exec_driver_sql(
        "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,created_at,updated_at,metadata_json) "
        "VALUES (?,?,'scheduled','light',1,?,?,'{}')",
        [(f"lt{i}", f"Light {i}", AT, AT) for i in range(2)],
    )
    db.exec_driver_sql(
        "INSERT INTO run_definitions(id,name,definition_type,session_id,enabled,created_at,updated_at,metadata_json) "
        "VALUES (?,?,'scheduled','light2',1,?,?,'{}')",
        [("lt2-0", "Light2 0", AT, AT)],
    )
    captured: list[tuple[str, object]] = []
    listener = lambda c, cu, s, p, *_: captured.append((s, p)) if "FROM run_definitions" in s and "LEFT OUTER JOIN" in s else None
    event.listen(db, "before_cursor_execute", listener)
    try:
        payload = Roster(db, None, NOW).snapshot(all_rows=True)
    finally:
        event.remove(db, "before_cursor_execute", listener)

    rows = {r["session_id"]: r for r in payload["sessions"]["recent_6h"]}
    assert rows["heavy"]["waits_detail"]["more_definitions_is_lower_bound"]
    assert rows["heavy"]["waits_detail"]["more_definitions"] == COUNT_WINDOW - 2
    assert rows["light"]["waits"] == ['Task "Light 0"', 'Task "Light 1"']
    assert rows["light2"]["waits"] == ['Task "Light2 0"']
    assert len(captured) == 2, "one shared keyset pass for all three owners"
    for sql, params in captured:
        fetched = len(db.exec_driver_sql(sql, params).all())
        assert fetched <= COUNT_WINDOW + 1, (fetched, sql)
        plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        coroutines = {step.removeprefix("CO-ROUTINE ") for step in plan if step.startswith("CO-ROUTINE ")}
        assert not any(
            (step.startswith("SCAN ") and step.removeprefix("SCAN ") not in coroutines) or "TEMP B-TREE" in step
            for step in plan
        ), (sql, plan)


def test_who_address_q_compact_all_and_six_hour_headings(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone
    from core.bots import BotService
    from storage import topic_list_setting, workbench_sessions_service as sessions
    from vibe import cli

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    now = datetime.now(timezone.utc)
    recent_2h = (now - timedelta(hours=2)).isoformat()
    older_10h = (now - timedelta(hours=10)).isoformat()
    with BotService() as bots:
        bot = bots.create_bot(display_name="Product", handle="product", role="Product partner")
        (bot.directory / "AGENTS.md").write_text("## Open matters\n- Quota and stops\n- Mobile app\n")
        with bots.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) VALUES (?, ?, ?)",
                (topic_list_setting.KEY, json.dumps({"enabled": True, "generation": "1"}), now.isoformat()),
            )
            topic_id = sessions.create_partner_topic(
                conn, agent_id=bot.agent.id, title="SecretTopicPhrase", project_id=None, opened_from=None,
            )
            session(conn, "ses_live1", at=recent_2h)
            conn.exec_driver_sql("UPDATE agent_sessions SET title='Quota lane' WHERE id='ses_live1'")
            run(conn, "r_live1", "ses_live1", "agent_run", "running", bot.session_id)
            message(conn, "ses_live1", "m_raw", "user", "raw-secret-needle-never-projected", older_10h)
            message(conn, "ses_live1", "m_proj", "harness", "Fix quota retry on restart", recent_2h)
            set_line(conn, "ses_live1", "Fixing quota retry on restart", now)

            session(conn, "ses_6h", at=recent_2h)
            conn.exec_driver_sql("UPDATE agent_sessions SET title='Six hour peer' WHERE id='ses_6h'")
            message(conn, "ses_6h", "m_6h", "harness", "Check six-hour window", recent_2h)
            conn.exec_driver_sql(
                "INSERT INTO session_delegations VALUES(?, ?, 'm', 'r', 'answered', NULL, ?)",
                (bot.session_id, "ses_6h", recent_2h),
            )

            session(conn, "ses_10h", at=older_10h)
            conn.exec_driver_sql("UPDATE agent_sessions SET title='Ten hour peer' WHERE id='ses_10h'")
            message(conn, "ses_10h", "m_10h", "harness", "Ten hour work", older_10h)

    parser = cli.build_parser()

    def invoke(*argv):
        code = cli.cmd_who(parser.parse_args(["who", *argv]))
        cap = capsys.readouterr()
        return code, cap.out if code == 0 else cap.err

    # 1. Positional ADDRESS: Bot handle shows separate open vs 6h headings and `last asked:`.
    code, out = invoke("product")
    assert code == 0
    assert "@<bot:product> Product" in out
    assert "dispatched, still open (1):" in out
    assert "active in the last 6 hours (1):" in out
    assert 'last asked: "Check six-hour window"' in out
    assert "(goal)" not in out

    # 2. Positional ADDRESS: Session id shows full card with `last asked:`;
    #    ADDRESS/NUMBER drops `/NUMBER` and answers cleanly; fresh partner with no message has NO `last asked:`.
    code, out = invoke("ses_6h")
    assert code == 0
    assert "#<ses_6h> Six hour peer" in out
    assert '  last asked: "Check six-hour window"' in out

    code, out = invoke("product/50414")
    assert code == 0 and "@<bot:product> Product" in out

    code, out = invoke("ses_product")
    assert code == 0 and "last asked:" not in out

    # 3. Unknown positional ADDRESS returns plain sentence without --json, JSON with --json.
    code, err = invoke("nosuch")
    assert code == 1 and err == 'No Bot or Session "nosuch".\n'
    code, err = invoke("nosuch", "--json")
    assert code == 1 and json.loads(err)["error"] == 'No Bot or Session "nosuch".'

    # 4. --q searches ALL visible 24h Sessions (not capped at 100), matches title/doing/project/matters,
    #    excludes `last` reply, raw messages, and private topics, and skips dangling live Runs without a Session!
    with BotService() as bots, bots.engine.begin() as conn:
        message(conn, "ses_6h", "m_reply_only", "result", "reply-only-needle", recent_2h)
        # Dangling live Run pointing to a deleted Session, and archived Session with in-flight Run, must not appear.
        run(conn, "r_dangling", "ses_deleted_missing", "agent_run", "running", None)
        session(conn, "ses_archived_live", at=(now - timedelta(hours=1)).isoformat())
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived', title='ArchivedLiveNeedle' WHERE id='ses_archived_live'")
        run(conn, "r_arch_live", "ses_archived_live", "agent_run", "running", None)
        # Seed 105 newer Sessions so a 106th Session with "beyondcap" in its title sits past the 100-row --all cap.
        for i in range(105):
            sid = f"ses_pad_{i:03d}"
            session(conn, sid, at=(now - timedelta(minutes=1 + i // 2)).isoformat())
        session(conn, "ses_beyond", at=(now - timedelta(hours=12)).isoformat())
        conn.exec_driver_sql("UPDATE agent_sessions SET title='BeyondCap finding' WHERE id='ses_beyond'")

    code, out = invoke("--q", "quota")
    assert code == 0
    assert "#<ses_live1> Quota lane" in out
    assert "@<bot:product> Product" in out and "matters: Quota and stops" in out
    code, out = invoke("--q", "beyondcap")
    assert code == 0 and "#<ses_beyond> BeyondCap finding" in out
    code, out = invoke("--q", "ses_pad_")
    assert code == 0 and "55 more matches not shown." in out
    assert invoke("--q", "reply-only-needle") == (0, "Nothing found.\n")
    assert invoke("--q", "ArchivedLiveNeedle") == (0, "Nothing found.\n")
    assert invoke("--q", "raw-secret-needle-never-projected") == (0, "Nothing found.\n")
    assert invoke("--q", "SecretTopicPhrase") == (0, "Nothing found.\n")
    assert topic_id not in out

    # 5. --all renders ONE line per Session and splits Others into 6h and 24h headings!
    code, out = invoke("--all")
    assert code == 0
    assert "Others, live\n" in out
    assert "Others, active in the last 6 hours\n" in out
    session_lines = [line for line in out.splitlines() if line.startswith("  #<")]
    assert len(session_lines) == 100
    assert not any(line.startswith("    ") for line in out.splitlines())

    # 6. `vibe who set` remains reachable for CLI authority floor discovery, and --help names ADDRESS + 24h bound.
    who_parser = next(a.choices["who"] for a in parser._actions if isinstance(a.choices, dict) and "who" in a.choices)
    sub_choices = next(a.choices for a in who_parser._actions if isinstance(a.choices, dict))
    assert "set" in sub_choices
    help_text = who_parser.format_help()
    assert "ADDRESS: one Bot (product)" in help_text and "active in the last 24 hours" in help_text

    # 7. _fast_cli falls back to slow path on exit code 2 for `vibe who`, and warm fast dispatch
    #    returns plain stderr for not_found without --json (JSON with --json).
    import asyncio
    from types import SimpleNamespace
    from core.handlers.cli_requests import handle_fast_cli_dispatch
    from vibe import _fast_cli

    monkeypatch.setattr(_fast_cli, "_fast_path_disabled", lambda: False)
    monkeypatch.setattr(_fast_cli, "_verified_socket_path", lambda _p: "/tmp/sock")
    monkeypatch.setattr(
        _fast_cli,
        "_post_unix_json",
        lambda *_a, **_k: (200, json.dumps({"version": _fast_cli.FAST_CLI_VERSION, "exit_code": 2, "stdout": "", "stderr": "old"})),
    )
    assert _fast_cli._try_fast_dispatch(["who", "product"]) is None

    with BotService() as bots:
        warm_controller = SimpleNamespace(
            _fast_cli_stores=SimpleNamespace(read_only_session_engine=bots.engine),
        )
        base_req = {
            "version": _fast_cli.FAST_CLI_VERSION,
            "avibe_home": str(tmp_path.resolve()),
            "caller_env": {"AVIBE_SESSION_ID": "ses_6h"},
        }
        status, resp = asyncio.run(handle_fast_cli_dispatch(warm_controller, {**base_req, "argv": ["who", "nosuch"]}))
        assert status == 200 and resp["exit_code"] == 1 and resp["stderr"] == 'No Bot or Session "nosuch".\n'
        status, resp = asyncio.run(handle_fast_cli_dispatch(warm_controller, {**base_req, "argv": ["who", "nosuch", "--json"]}))
        assert status == 200 and resp["exit_code"] == 1 and json.loads(resp["stderr"])["error"] == 'No Bot or Session "nosuch".'


def test_who_set_when_card_and_detail_render(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from core.bots import BotService
    from core.services import who as who_service
    from vibe import cli

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    parser = cli.build_parser()

    # Without caller Session: plain refusal.
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    assert cli.cmd_who(parser.parse_args(["who", "set", "--when", "now if urgent"])) == 1
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == "This needs a Session: run it from inside one.\n"

    with BotService() as bots:
        bot = bots.create_bot(display_name="Product", handle="product", role="Product partner")
        saved: list[tuple[str, str]] = []
        set_line_calls: list[object] = []
        bot_events: list[object] = []

        def fake_set_when(_conn, sid, line):
            if len(line) > 200 or (line.strip() and not line.isprintable()):
                raise ValueError("invalid_when")
            saved.append((sid, line))

        monkeypatch.setattr(who_service, "set_when", fake_set_when, raising=False)
        monkeypatch.setattr(who_service, "set_line", lambda *a: set_line_calls.append(a))
        monkeypatch.setattr("core.inbox_events.publish_bots_changed", lambda handle, **kw: bot_events.append((handle, kw)))
        monkeypatch.setenv("AVIBE_SESSION_ID", bot.session_id)

        # Stdin `-` reads the line and calls set_when without touching set_line or bots_changed.
        monkeypatch.setattr(sys, "stdin", io.StringIO("now if something is broken, else later\n"))
        assert cli.cmd_who(parser.parse_args(["who", "set", "--when", "-"])) == 0
        capsys.readouterr()
        assert saved == [(bot.session_id, "now if something is broken, else later")]
        assert set_line_calls == [] and bot_events == []

        # Empty removes it.
        assert cli.cmd_who(parser.parse_args(["who", "set", "--when", ""])) == 0
        capsys.readouterr()
        assert saved[-1] == (bot.session_id, "")

        # Over 200 chars rejected cleanly.
        assert cli.cmd_who(parser.parse_args(["who", "set", "--when", "x" * 201])) == 1
        assert "at most 200 characters" in capsys.readouterr().err

    # Single-Session detail and explicit Bot card render `when:` verbatim when present;
    # list and `--q` search views never render it.
    row = dict(
        ref="@<bot:product>", title="Product", state="idle", state_age_seconds=60,
        **{"from": None}, own_line=None, doing="Check", last=None, when="now if something is broken, else later",
        project=None, started_at=None, last_active_at=None, waits=[],
    )
    rendered = render({"session": row})
    assert "  when: now if something is broken, else later\n" in rendered + "\n"

    bot_row = dict(
        ref="@<bot:product>", handle="product", name="Product", state="idle", state_age_seconds=60,
        when="now if something is broken, else later",
        matters=["Release notes"], matter_count=1, dispatched=[], open_count=0,
        open_count_is_lower_bound=False, recent=[], recent_count=0, recent_count_is_lower_bound=False,
        recent_hours=6,
    )
    bot_rendered = render({"bot": bot_row})
    assert bot_rendered.splitlines()[:2] == [
        "@<bot:product> Product · idle 1m",
        "  when: now if something is broken, else later",
    ]
    list_rendered = render({
        "bots": [bot_row],
        "sessions": {"live": [row]},
        "hours": 6,
        "remaining": 0,
        "remaining_is_lower_bound": False,
    })
    query_rendered = render({"query": "product", "sessions": [row], "bots": [bot_row], "remaining": 0})
    assert "when:" not in list_rendered and "when:" not in query_rendered


def test_prefetch_assignments_uses_covering_indexes_without_messages_table_lookups(db):
    """Latest assignment per recipient stays index-only across many historical senders."""
    session(db, "coord")
    for idx in range(40):
        sender = f"sender_{idx:02d}"
        session(db, sender)
        mid = f"msg_del_{idx:02d}"
        ts = f"2026-11-29T10:{idx:02d}:00Z"
        message(db, "coord", mid, "harness", f"Task {idx:02d} " + ("x" * 16384), ts)
        if idx % 2 == 0:
            db.exec_driver_sql("UPDATE messages SET delivered_at=? WHERE id=?", (ts, mid))
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES(?,?,?,'r','answered',NULL,?)",
            (sender, "coord", mid, ts),
        )
    # Also seed a later delivered_at on an earlier id so acceptance order beats id order.
    db.exec_driver_sql(
        "UPDATE messages SET delivered_at='2026-11-29T11:55:00Z' WHERE id='msg_del_05'"
    )

    stmts: list[tuple[str, object]] = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: stmts.append((s, p)))
    out = Roster(db, "coord", NOW).snapshot()
    assert out["you"]["doing"].startswith("Task 05")

    assign_stmts = [
        (s, p)
        for s, p in stmts
        if "FROM messages" in s and "EXISTS (SELECT 1 FROM session_delegations" in s
    ]
    assert assign_stmts, "expected covering assignment lookup"
    for sql, params in assign_stmts:
        plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        assert any("COVERING INDEX ix_who_messages_legacy" in step for step in plan), plan
        assert any("COVERING INDEX ix_delegations_recipient_message" in step for step in plan), plan
        assert not any("USING INDEX sqlite_autoindex_messages_1" in step for step in plan), plan
        assert not any("TEMP B-TREE" in step for step in plan), plan


def test_prefetch_assignments_stays_bounded_with_sparse_delegation_and_deep_harness_history(db):
    """Sparse delegations, deep Harness history, and tied timestamps stay bounded without temp sorts."""
    from core.services import who as who_service

    session(db, "sparse")
    session(db, "sender_one")
    message(db, "sparse", "msg_del_old", "harness", "Original assignment", "2026-11-29T08:00:00Z")
    db.exec_driver_sql("UPDATE messages SET delivered_at='2026-11-29T08:00:00Z' WHERE id='msg_del_old'")
    db.exec_driver_sql(
        "INSERT INTO session_delegations VALUES('sender_one','sparse','msg_del_old','r0','answered',NULL,'2026-11-29T08:00:00Z')"
    )
    # 2,000 newer non-delegating Harness messages (e.g. Watch/Task inputs) must not be scanned.
    db.exec_driver_sql(
        "INSERT INTO messages (id, scope_id, session_id, platform, author, type, source, "
        "content_text, content_json, metadata_json, created_at, updated_at, delivered_at) "
        "VALUES (?, NULL, 'sparse', 'avibe', 'harness', 'harness', 'harness', 'watch tick', '{}', '{}', ?, ?, ?)",
        [
            (
                f"msg_tick_{i:05d}",
                f"2026-11-29T09:{i // 60:02d}:{i % 60:02d}Z",
                f"2026-11-29T09:{i // 60:02d}:{i % 60:02d}Z",
                f"2026-11-29T09:{i // 60:02d}:{i % 60:02d}Z",
            )
            for i in range(2000)
        ],
    )
    # Also test a busy coordinator (>8 delegations) whose latest delegation predates >128
    # unrelated Harness ticks: bounded window overflows and falls back to exact PK lookup.
    session(db, "busy_deep")
    for idx in range(12):
        sender = f"busy_s_{idx:02d}"
        session(db, sender)
        mid = f"msg_bd_{idx:02d}"
        ts = f"2026-11-29T08:{idx:02d}:00Z"
        message(db, "busy_deep", mid, "harness", f"Busy goal {idx:02d}", ts)
        db.exec_driver_sql("UPDATE messages SET delivered_at=? WHERE id=?", (ts, mid))
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES(?,?,?,'r','answered',NULL,?)",
            (sender, "busy_deep", mid, ts),
        )
    db.exec_driver_sql(
        "INSERT INTO messages (id, scope_id, session_id, platform, author, type, source, "
        "content_text, content_json, metadata_json, created_at, updated_at, delivered_at) "
        "VALUES (?, NULL, 'busy_deep', 'avibe', 'harness', 'harness', 'harness', 'watch tick', '{}', '{}', ?, ?, ?)",
        [
            (
                f"msg_bdt_{i:05d}",
                f"2026-11-29T09:{i // 60:02d}:{i % 60:02d}Z",
                f"2026-11-29T09:{i // 60:02d}:{i % 60:02d}Z",
                f"2026-11-29T09:{i // 60:02d}:{i % 60:02d}Z",
            )
            for i in range(1000)
        ],
    )

    # Sparse session (1 delegation <= 8): must resolve directly via PK without scanning Harness history.
    stmts: list[tuple[str, object]] = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: stmts.append((s, p)))
    out_sparse = Roster(db, "sparse", NOW).snapshot()
    assert out_sparse["you"]["doing"] == "Original assignment"
    assert not any(
        "FROM messages" in s and "EXISTS (SELECT 1 FROM session_delegations d" in s for s, _ in stmts
    ), "sparse recipient should skip Harness window scan and use direct PK lookup"

    # Busy coordinator with 1,000 unrelated ticks after its last delegation: must still find
    # Busy goal 11 via bounded window + exact fallback (never scanning all 1,000 ticks).
    stmts.clear()
    out_busy = Roster(db, "busy_deep", NOW).snapshot()
    assert out_busy["you"]["doing"] == "Busy goal 11"
    assert any(
        f"LIMIT {who_service._ASSIGNMENT_RECENT_HARNESS_WINDOW})" in s for s, _ in stmts
    ), "busy coordinator should bound its Harness scan window"

    # Tied delivered_at stress: even when thousands of Harness rows share the exact same
    # delivered_at timestamp, the bounded window uses ix_who_messages_legacy in index order
    # with zero TEMP B-TREE and O(1) VM work regardless of tied-group size, while preserving
    # exact max((delivered_at, id)) tie-breaking when a delegation with a larger id sits
    # past the 128-row window due to an earlier created_at.
    session(db, "busy_tied")
    tied_ts = "2026-11-29T11:30:00Z"
    for idx in range(10):
        sender = f"tied_s_{idx:02d}"
        session(db, sender)
        mid = f"msg_td_{idx:02d}"
        ts = f"2026-11-29T07:{idx:02d}:00Z"
        message(db, "busy_tied", mid, "harness", f"Old tied goal {idx:02d}", ts)
        db.exec_driver_sql("UPDATE messages SET delivered_at=? WHERE id=?", (ts, mid))
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES(?,?,?,'r','answered',NULL,?)",
            (sender, "busy_tied", mid, ts),
        )
    # Delegation with larger id ("msg_td_zz_winner") but earlier created_at at tied_ts.
    session(db, "tied_s_winner")
    message(db, "busy_tied", "msg_td_zz_winner", "harness", "Tied winner past boundary", "2026-11-29T10:00:00Z")
    db.exec_driver_sql("UPDATE messages SET delivered_at=? WHERE id='msg_td_zz_winner'", (tied_ts,))
    db.exec_driver_sql(
        "INSERT INTO session_delegations VALUES('tied_s_winner','busy_tied','msg_td_zz_winner','r','answered',NULL,?)",
        (tied_ts,),
    )

    def seed_tied_ticks(start: int, end: int) -> None:
        db.exec_driver_sql(
            "INSERT INTO messages (id, scope_id, session_id, platform, author, type, source, "
            "content_text, content_json, metadata_json, created_at, updated_at, delivered_at) "
            "VALUES (?, NULL, 'busy_tied', 'avibe', 'harness', 'harness', 'harness', 'tied tick', '{}', '{}', ?, ?, ?)",
            [
                (
                    f"msg_tied_{i:05d}",
                    f"2026-11-29T11:{i // 3600:02d}:{(i % 3600) // 60:02d}.{i % 60:02d}Z",
                    tied_ts,
                    tied_ts,
                )
                for i in range(start, end)
            ],
        )

    def count_ticks() -> tuple[dict, int]:
        raw = db.connection.driver_connection
        ticks = 0

        def _handler():
            nonlocal ticks
            ticks += 1
            return 0

        raw.set_progress_handler(_handler, 10)
        try:
            res = Roster(db, "busy_tied", NOW).snapshot()
        finally:
            raw.set_progress_handler(None, 0)
        return res, ticks

    seed_tied_ticks(0, 300)
    stmts.clear()
    out_300, ticks_300 = count_ticks()
    assert out_300["you"]["doing"] == "Tied winner past boundary"
    for sql, params in list(stmts):
        if not sql.startswith("EXPLAIN") and "FROM messages" in sql and "ix_delegations_recipient_message" in sql:
            plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
            assert not any("TEMP B-TREE" in step for step in plan), plan

    seed_tied_ticks(300, 3300)
    out_3300, ticks_3300 = count_ticks()
    assert out_3300["you"]["doing"] == "Tied winner past boundary"
    # Adding 3,000 more rows at the exact same delivered_at must keep VM ticks flat
    # (no unbounded timestamp-group scan or temp sort).
    assert ticks_3300 < ticks_300 * 2 + 200, (
        f"tied delivered_at scan grew unexpectedly: {ticks_300} -> {ticks_3300}"
    )


def test_busy_coordinator_dispatch_peers_and_live_turns_stay_index_bounded(db):
    """Coordinators with >32 historical delegations intersect recent/live indexes instead of scanning dead peers."""
    session(db, "coord")
    old_ts = "2026-11-01T00:00:00Z"
    recent_ts = "2026-11-29T10:00:00Z"
    for i in range(45):
        sid = f"dead_{i:02d}"
        session(db, sid, at=old_ts)
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES('coord',?,?,?, 'answered', NULL, ?)",
            (sid, f"m_{sid}", f"r_{sid}", old_ts),
        )
    # Four edge peers that MUST still surface from dispatch_peers(active_since=cutoff):
    # 1) recent active peer, 2) >24h peer with active turn, 3) >24h peer with live run, 4) >24h peer with quota wait.
    for sid, ts in (("peer_recent", recent_ts), ("peer_turn", old_ts), ("peer_run", old_ts), ("peer_quota", old_ts)):
        session(db, sid, at=ts)
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES('coord',?,?,?, 'answered', NULL, ?)",
            (sid, f"m_{sid}", f"r_{sid}", ts),
        )
    # Archived peer with recent timestamp must remain excluded.
    session(db, "peer_archived", at=recent_ts)
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='peer_archived'")
    db.exec_driver_sql(
        "INSERT INTO session_delegations VALUES('coord','peer_archived','m_arch','r_arch','answered',NULL,?)",
        (recent_ts,),
    )
    db.exec_driver_sql(
        "INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,"
        "start_attempt_id,dispatch_text,dispatch_sha256,start_receipt_outcome,created_at,updated_at,started_at) "
        "VALUES('t_live','peer_turn','d_turn','active','vibey','a_turn','go','hash','accepted',?,?,?)",
        (old_ts, old_ts, old_ts),
    )
    run(db, "run_live", "peer_run", "agent_run", "running", "coord")
    from storage.message_deliveries import insert_delivery

    insert_delivery(
        db,
        delivery_id="d_quota",
        session_id="peer_quota",
        priority="p3",
        state="queued",
        snapshot={"session_id": "peer_quota"},
        dispatch_text="quota wait",
        dedupe_key="quota:peer_quota",
        now=old_ts,
    )
    # Also test delivered_at tie-breaking without temp B-tree on ix_who_messages_legacy
    message(db, "peer_recent", "msg_tie_1", "result", "first tie", recent_ts)
    message(db, "peer_recent", "msg_tie_2", "result", "second tie", recent_ts)
    db.exec_driver_sql(
        "UPDATE messages SET delivered_at=? WHERE id IN ('msg_tie_1','msg_tie_2')",
        (recent_ts,),
    )

    stmts = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: stmts.append((s, p)))
    roster = Roster(db, "coord", NOW)
    snap = roster.snapshot(all_rows=True)
    peer_ids = {row["session_id"] for row in snap["dispatched"] + snap["recent_dispatched"]}
    assert peer_ids == {"peer_recent", "peer_turn", "peer_run", "peer_quota"}
    recent_row = next(r for r in snap["recent_dispatched"] if r["session_id"] == "peer_recent")
    assert recent_row["last"] == "second tie"

    for sql, params in list(stmts):
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        if "FROM session_turns" in sql and "WHERE state" in sql:
            assert not any("ix_session_turns_vibey_interrupted" in step for step in plan), (sql, plan)
            assert any("uq_session_turns_live_session" in step or "uq_session_turns_waiting_successor" in step for step in plan), (sql, plan)
        if "FROM messages" in sql and "delivered_at IS NOT NULL" in sql:
            assert not any("TEMP B-TREE" in step for step in plan), (sql, plan)


def test_direct_roster_calls_do_not_cache_across_mutations_and_warn_once_on_quota_fault(db, monkeypatch, caplog):
    """Direct Roster calls outside snapshot() stay live across DB mutations, and >32-peer quota faults log once."""
    session(db, "coord_live")
    old_ts = "2026-11-01T00:00:00Z"
    for i in range(40):
        sid = f"old_{i:02d}"
        session(db, sid, at=old_ts)
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES('coord_live',?,?,?, 'answered', NULL, ?)",
            (sid, f"m_{sid}", f"r_{sid}", old_ts),
        )
    run(db, "run_live_mut", "old_00", "agent_run", "running", "coord_live")
    cutoff = "2026-11-28T00:00:00Z"
    roster = Roster(db, "coord_live", NOW)
    assert [r["id"] for r in roster.dispatch_peers("coord_live", active_since=cutoff)] == ["old_00"]
    db.exec_driver_sql("UPDATE agent_runs SET status='succeeded' WHERE id='run_live_mut'")
    assert roster.dispatch_peers("coord_live", active_since=cutoff) == []

    run(db, "run_live_fault", "old_01", "agent_run", "running", "coord_live")
    orig_query = roster.query

    def fail_quota(sql, *args):
        if "dedupe_key" in sql:
            raise RuntimeError("private quota fault")
        return orig_query(sql, *args)

    monkeypatch.setattr(roster, "query", fail_quota)
    assert [r["id"] for r in roster.dispatch_peers("coord_live", active_since=cutoff)] == ["old_01"]
    assert caplog.text.count("Quota wait view unavailable") == 1 and "private quota fault" not in caplog.text
