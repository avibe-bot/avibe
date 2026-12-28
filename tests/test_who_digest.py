"""`vibe who` reads the caller's own tree, seeks by session, and keeps parser/doc examples valid."""

from pathlib import Path
import re
import shlex

import pytest
from sqlalchemy import event

from core.services.who import Roster
from tests.test_who import AT, NOW, db, message, run, session  # noqa: F401 -- `db` is a fixture
from vibe.who_output import render


def tree(db, **kinds):
    """A caller ``lead`` that dispatched one child per name; ``kinds`` maps a name to its backend."""
    session(db, "lead")
    for name, backend in kinds.items():
        session(db, name)
        db.exec_driver_sql("UPDATE agent_sessions SET agent_backend=? WHERE id=?", (backend, name))
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES('lead',?,'m','r','answered',NULL,?)", (name, AT)
        )


def test_dispatched_rows_keep_null_digest_in_json_and_show_no_digest_text(db):
    tree(db, a="vibey", b="vibey")
    payload = Roster(db, "lead", NOW).snapshot()
    assert all(r["digest"] is None for r in (*payload["dispatched"], *payload["recent_dispatched"]))
    assert "digest" not in render(payload).lower()
    assert "digest" not in render(Roster(db, "lead", NOW).snapshot(session_id="a")).lower()


def test_what_waits_on_the_caller_and_what_the_caller_waits_on(db):
    for sid in ("me", "boss", "worker"):
        session(db, sid)
    message(db, "me", "ask1", "harness", "Please review the plan before noon.\nSecond line.", "2026-11-29T11:50:00Z")
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('boss','me','ask1','r1','open',NULL,?)", (AT,))
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('me','worker','m','r2','open',NULL,?)", (AT,))
    run(db, "r2", "worker", "agent_run", "running", "me")
    payload = Roster(db, "me", NOW).snapshot()
    (waiting,) = payload["waiting_on_you"]
    assert waiting["session_id"] == "boss" and waiting["ask"]["text"] == "Please review the plan before noon."
    assert waiting["ask"]["age_seconds"] == 600
    assert [r["session_id"] for r in payload["dispatched"]] == ["worker"]
    assert payload["waiting_on"]["waits"] == ["#<worker>"]
    out = render(payload)
    assert "Waiting on you (1)" in out and 'asked 10m ago: "Please review the plan before noon."' in out
    assert "You wait on: #<worker>" in out
    # Not nothing else: a quiet tree says so in one line each.
    quiet = render(Roster(db, "worker", NOW).snapshot())
    assert "You dispatched: nothing" in quiet and "You wait on: nothing" in quiet


def test_a_person_at_a_terminal_keeps_the_global_view(db):
    tree(db, a="vibey")
    run(db, "ra", "a", "agent_run", "running", "lead")
    out = render(Roster(db, None, NOW).snapshot())
    assert "Waiting on you" not in out and "You dispatched" not in out
    assert "Others, live" in out


def test_all_adds_the_old_lists_after_the_tree_without_repeating_it(db):
    tree(db, kid="vibey")
    session(db, "stranger")
    run(db, "rs", "stranger", "agent_run", "running", "elsewhere")
    payload = Roster(db, "lead", NOW).snapshot(all_rows=True)
    assert [r["session_id"] for r in payload["recent_dispatched"]] == ["kid"]
    listed = {r["session_id"] for rows in payload["sessions"].values() for r in rows}
    assert "stranger" in listed and "kid" not in listed and "lead" not in listed
    out = render(payload)
    assert out.index("Active in the last 24 hours") < out.index("Bots") if payload["bots"] else True
    default = Roster(db, "lead", NOW).snapshot()
    assert "sessions" not in default and "bots" not in default and default["others"] == 1


def test_tree_sql_is_seeked_by_session_not_scanned(db):
    tree(db, a="vibey", b="vibey")
    session(db, "boss")
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('boss','lead','m','r','open',NULL,?)", (AT,))
    statements = []
    event.listen(db, "before_cursor_execute", lambda c, cu, s, p, *_: statements.append((s, p)))
    Roster(db, "lead", NOW).snapshot()
    seen = 0
    for sql, params in statements:
        if "session_delegations" in sql and "recipient_session_id=?" in sql and sql.lstrip().upper().startswith("SELECT"):
            seen += 1
            plan = [r[3] for r in db.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
            assert any("ix_delegations_recipient_message" in step for step in plan), plan
    assert seen


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("doc", ["docs/CLI.md", "docs/CLI_ZH.md", "docs/COMMANDS.md", "docs/COMMANDS_ZH.md"])
def test_who_examples_in_the_docs_parse_against_the_real_cli(doc):
    from vibe import cli

    text = (ROOT / doc).read_text(encoding="utf-8")
    examples = [m.group(1).split("  #")[0].strip() for m in re.finditer(r"^(vibe who\b.*)$", text, re.M)]
    parser = cli.build_parser()
    for example in examples:
        argv = shlex.split(re.sub(r"\s*<<'MSG_END'$", "", re.sub(r"\s+#.*$", "", example)))[1:]  # the heredoc text is no argument
        parser.parse_args(argv)


def test_who_examples_in_the_prompt_parse_against_the_real_cli():
    from vibe import cli

    text = (ROOT / "core/prompts/harness-agents.md").read_text(encoding="utf-8")
    examples = re.findall(r"`(vibe who[^`]*)`", text)
    assert examples
    parser = cli.build_parser()
    for example in examples:
        parser.parse_args(shlex.split(re.sub(r"<[^>]+>", "x", re.sub(r"\s*<<'MSG_END'$", "", example)))[1:])


def test_cli_default_for_a_caller_session_is_the_tree_and_its_json_keeps_the_new_keys(tmp_path, monkeypatch, capsys):
    import json

    from core.bots import BotService
    from core.caller_context import CALLER_CONTEXT_ENV_NAMES
    from storage.importer import ensure_sqlite_state
    from vibe import cli

    for name in CALLER_CONTEXT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    with BotService() as service, service.engine.begin() as conn:
        session(conn, "lead")
        session(conn, "kid")
        conn.exec_driver_sql("INSERT INTO session_delegations VALUES('lead','kid','m','r','answered',NULL,?)", (AT,))
    monkeypatch.setenv("AVIBE_SESSION_ID", "lead")
    parser = cli.build_parser()

    def read(*argv):
        assert cli.cmd_who(parser.parse_args(["who", *argv])) == 0
        return capsys.readouterr().out

    payload = json.loads(read("--json"))
    assert set(payload) >= {"you", "waiting_on_you", "dispatched", "waiting_on", "others"}
    assert "bots" not in payload and "sessions" not in payload
    assert payload["you"]["session_id"] == "lead" and payload["you"]["digest"] is None
    assert "Waiting on you: nothing" in read()
    assert {"bots", "sessions", "dispatched"} <= set(json.loads(read("--all", "--json")))
    assert "digest" not in read("--session-id", "kid").lower()


def test_the_who_sentence_in_the_prompt_names_flags_the_real_parser_takes():
    from vibe import cli

    roster = (ROOT / "core/prompts/harness-agents.md").read_text(encoding="utf-8")
    (cli_line,) = [ln for ln in roster.splitlines() if ln.startswith("Collaborating via CLI:")]
    skill = (ROOT / "skills/use-avibe-harness/SKILL.md").read_text(encoding="utf-8")
    (who_row,) = [ln for ln in skill.splitlines() if ln.startswith("|") and "`vibe who`" in ln]
    parser = cli.build_parser()
    parser.parse_args(["who", "--all"])
    parser.parse_args(["who", "set", "x"])
    for flag in re.findall(r"`(--[a-z-]+)(?: <id>)?`", who_row):
        argv = ["who", flag] + (["x"] if flag == "--session-id" else [])
        parser.parse_args(argv)
    assert "`vibe who --all`" in cli_line and "`vibe who set '<line>'`" in cli_line
    assert "--all" in who_row and "--session-id" in who_row


def test_tree_statement_count_does_not_grow_with_the_number_of_children(db):
    def count(first, last):
        kinds = {f"kid{n}": "vibey" for n in range(first, last)}
        if "lead" not in {r[0] for r in db.exec_driver_sql("SELECT id FROM agent_sessions")}:
            tree(db, **kinds)
        else:
            for name, backend in kinds.items():
                session(db, name)
                db.exec_driver_sql("UPDATE agent_sessions SET agent_backend=? WHERE id=?", (backend, name))
                db.exec_driver_sql("INSERT INTO session_delegations VALUES('lead',?,'m','r','answered',NULL,?)", (name, AT))
        seen = []
        listener = lambda c, cu, s, p, *_: seen.append(s)
        event.listen(db, "before_cursor_execute", listener)
        try:
            Roster(db, "lead", NOW).snapshot()
        finally:
            event.remove(db, "before_cursor_execute", listener)
        return len(seen)

    small = count(0, 3)
    large = count(3, 11)
    assert large <= small + 2, (small, large)


def test_each_sender_is_shown_its_own_request_even_when_one_message_merged_them(db):
    for sid in ("me", "a", "b"):
        session(db, sid)
    # The delivery merged two accepted requests into one Message body; each pair points at it.
    message(db, "me", "merged", "harness", "Request from A\nRequest from B", "2026-11-29T11:50:00Z")
    for sender, text in (("a", "Request from A"), ("b", "Request from B")):
        run(db, f"run-{sender}", "me", "agent_run", "succeeded", sender)
        db.exec_driver_sql("UPDATE agent_runs SET message=? WHERE id=?", (text, f"run-{sender}"))
        db.exec_driver_sql(
            "INSERT INTO session_delegations VALUES(?,'me','merged',?,'open',NULL,?)", (sender, f"run-{sender}", AT)
        )
    asks = {r["session_id"]: r["ask"]["text"] for r in Roster(db, "me", NOW).snapshot()["waiting_on_you"]}
    assert asks == {"a": "Request from A", "b": "Request from B"}


def test_an_archived_session_with_an_open_pair_takes_no_row_in_the_tree(db):
    for sid in ("me", "gone", "boss", "kept"):
        session(db, sid)
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id IN ('gone','boss')")
    message(db, "me", "ask", "harness", "Please decide", AT)
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('me','gone','m','r1','open',NULL,?)", (AT,))
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('me','kept','m','r2','open',NULL,?)", (AT,))
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('boss','me','ask','r3','open',NULL,?)", (AT,))
    payload = Roster(db, "me", NOW).snapshot()
    assert [r["session_id"] for r in payload["dispatched"]] == ["kept"] and payload["dispatched_more"] == 0
    assert payload["waiting_on_you"] == []


def test_the_default_view_names_each_wait_of_the_caller_once(db):
    tree(db, kid="vibey")
    db.exec_driver_sql("UPDATE session_delegations SET state='open' WHERE recipient_session_id='kid'")
    run(db, "rk", "kid", "agent_run", "running", "lead")
    out = render(Roster(db, "lead", NOW).snapshot())
    assert out.count("#<kid>") == 2  # its own row, and the one "You wait on" line
    assert "  waits:" not in out and "You wait on: #<kid>" in out


def test_counts_of_one_are_singular_and_an_ask_without_text_has_no_dangling_colon(db):
    for sid in ("me", "boss", "other"):
        session(db, sid)
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('boss','me','gone','r1','open',NULL,?)", (AT,))
    run(db, "ro", "other", "agent_run", "running", "elsewhere")
    out = render(Roster(db, "me", NOW).snapshot())
    asked = [ln for ln in out.splitlines() if "asked " in ln]
    assert len(asked) == 1 and not asked[0].rstrip().endswith(":")
    assert "1 other Session live or active in the last 6 h" in out and "1 other Sessions" not in out


def test_an_idle_open_child_older_than_the_window_takes_no_row_but_a_live_one_does(db):
    for sid in ("me", "idle_old", "live_old", "recent"):
        session(db, sid)
    old = "2026-11-28T00:00:00Z"
    db.exec_driver_sql("UPDATE agent_sessions SET last_active_at=?,created_at=? WHERE id IN ('idle_old','live_old')", (old, old))
    for sid in ("idle_old", "live_old", "recent"):
        db.exec_driver_sql("INSERT INTO session_delegations VALUES('me',?,'m','r','open',NULL,?)", (sid, AT))
    run(db, "r-live", "live_old", "agent_run", "running", "me")
    payload = Roster(db, "me", NOW).snapshot()
    assert {r["session_id"] for r in payload["dispatched"]} == {"live_old", "recent"}
    # --all widens the window to 24 h, not to forever.
    assert "idle_old" not in {r["session_id"] for r in Roster(db, "me", NOW).snapshot(all_rows=True)["dispatched"]}
