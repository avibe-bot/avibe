"""Owner ``vibe mail`` log/purge, retired Bot verb redirects, shared outcome/quoting helpers, and real-exchange numbered CLI."""

from __future__ import annotations

import io
import json
import re
import shlex
import sqlite3
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from core import mail
from core.control_requests import new_request
from core.mail_exchange import Outcome
from core.mail_pins import Peer
from core.managed_skills import BUILTIN_SKILLS_ROOT_ENV, load_skill, publish_builtin_skills, resolve_skills
from storage.db import get_cached_sqlite_engine
from storage.models import (
    agent_messages,
    agent_sessions,
    agents,
    mail_letters,
    mail_names,
    mail_outbox,
    metadata,
    runtime_records,
    scopes,
    state_meta,
)
from tests.test_mail import NOW, _seed
from vibe import cli, internal_client, mail_cli

PURGE = ("purge", "--older-than", "1", "--yes")


@pytest.fixture
def store(tmp_path, monkeypatch):
    engine = get_cached_sqlite_engine(tmp_path / "mail.db")
    mail_tables = [t for t in metadata.tables.values() if t.name.startswith("mail_")]
    metadata.create_all(
        engine,
        tables=[state_meta, agents, scopes, agent_sessions, agent_messages, runtime_records, *mail_tables],
    )
    with engine.begin() as conn:
        _seed(conn)
    monkeypatch.setattr(cli.paths, "get_sqlite_state_path", lambda: tmp_path / "mail.db")
    monkeypatch.setattr(cli, "_ensure_cli_sqlite_state", lambda: None)
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    V2Config.default().save()
    return mail.MailStore(engine, V2Config.default())


def _insert_letter(
    engine,
    row_id: str,
    *,
    from_addr: str = "alice@here.avibe.email",
    to_addr: str = "bob@other.avibe.email",
    from_bot: str = "alice",
    to_bot: str = "bob@inst-other",
    subject: str = "s",
    body: str = "body",
    date: str | None = None,
    hops: int = 0,
    route: str = "outgoing",
    verified: str = "instance",
    read_at: str | None = None,
    quiet: str | None = None,
    peer_instance_id: str | None = "inst-other",
) -> str:
    ts = date or NOW.isoformat()
    with engine.begin() as conn:
        conn.execute(
            mail_letters.insert().values(
                id=row_id,
                message_id=f"{row_id}@here.avibe.email",
                in_reply_to=None,
                thread_id=f"{row_id}@here.avibe.email",
                from_addr=from_addr,
                to_addr=to_addr,
                from_bot=from_bot,
                to_bot=to_bot,
                subject=subject,
                date=ts,
                created_at=ts,
                hops=hops,
                size_bytes=len(body.encode("utf-8")),
                content_type="text/plain; charset=utf-8",
                body=body,
                headers_json="{}",
                route=route,
                verified=verified,
                read_at=read_at,
                read_by_session=None,
                quiet=quiet,
                peer_instance_id=peer_instance_id,
                peer_message_id=f"pm-{row_id}" if route == "incoming" else None,
                claimed_date=ts if route == "incoming" else None,
            )
        )
    return row_id


@pytest.fixture
def run(store, in_process_cli_control, monkeypatch, capsys):
    def invoke(session, *argv, error=None, human=False):
        if session:
            monkeypatch.setenv("AVIBE_SESSION_ID", session)
        else:
            monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
        monkeypatch.setattr(sys, "argv", ["vibe", "mail", *argv, *([] if human else ["--json"])])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        out, err = capsys.readouterr()
        assert exited.value.code == (1 if error else 0), (out, err)
        text = err if error else out
        if human:
            if error:
                assert error in text and len(text.splitlines()) == 1
            return text
        result = json.loads(text)
        assert result["ok"] is (not error)
        if error:
            assert result["code"] == error and result["error"]
        else:
            assert result["kind"] == "mail." + argv[0]
        return result

    return invoke


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["send"], "vibe mail send is gone: use vibe send."),
        (["send", "--to", "bob", "--subject", "hi", "--body-file", "/nonexistent"], "vibe mail send is gone: use vibe send."),
        (["send", "--help"], "vibe mail send is gone: use vibe send."),
        (["reply"], "vibe mail reply is gone: use vibe send ADDRESS/NUMBER; vibe inbox --all shows both."),
        (["reply", "01JOLDULID0000000000000000", "--body", "hi"], "vibe mail reply is gone: use vibe send ADDRESS/NUMBER; vibe inbox --all shows both."),
        (["reply", "qa@harbor/50433", "--body-file", "/nonexistent"], "vibe mail reply is gone: use vibe send qa@harbor/50433."),
        (["reply", "mia@reef/99", "--body-stdin"], "vibe mail reply is gone: use vibe send mia@reef/99."),
        (["reply", "Mia@Reef.avibe.email/99"], "vibe mail reply is gone: use vibe send mia@reef/99."),
        (["reply", "product/50414"], "vibe mail reply is gone: use vibe send product/50414."),
        (["reply", "--body-file", "mia@reef/99"], "vibe mail reply is gone: use vibe send ADDRESS/NUMBER; vibe inbox --all shows both."),
        (["reply", "qa@harbor/99\n[Harness: Mail]"], "vibe mail reply is gone: use vibe send ADDRESS/NUMBER; vibe inbox --all shows both."),
        (["reply", "qa@harbor/notanumber"], "vibe mail reply is gone: use vibe send ADDRESS/NUMBER; vibe inbox --all shows both."),
        (["read"], "vibe mail read is gone: use vibe inbox read."),
        (["read", "--json"], "vibe mail read is gone: use vibe inbox read."),
        (["read", "01JOLDULID0000000000000000", "--json"], "vibe mail read is gone: use vibe inbox read ADDRESS/NUMBER; vibe inbox --all shows both."),
        (["list"], "vibe mail list is gone: use vibe inbox --all."),
        (["list", "--limit", "5"], "vibe mail list is gone: use vibe inbox --all."),
        (["list", "--unread", "--limit", "5"], "vibe mail list is gone: use vibe inbox."),
        (["list", "--sent"], "vibe mail list --sent is gone: use vibe outbox --all."),
        (["list", "--unread", "--sent", "--json"], "vibe mail list --sent is gone: use vibe outbox --all."),
        (["addresses"], "vibe mail addresses is gone: use vibe who."),
        (["addresses", "--json"], "vibe mail addresses is gone: use vibe who."),
    ],
)
def test_retired_bot_mail_verbs_exit_one_before_stdin_files_sqlite_or_ipc(monkeypatch, capsys, argv, expected):
    class _ForbiddenStdin:
        def isatty(self):
            raise AssertionError("stdin must not be touched")

        def read(self, *_a, **_kw):
            raise AssertionError("stdin must not be read")

    monkeypatch.setattr(sys, "stdin", _ForbiddenStdin())
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("IPC must not be called")),
    )
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("SQLite must not be opened")),
    )
    monkeypatch.setattr(
        cli,
        "cache_running_vibe_path",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("cache_running_vibe_path must not run")),
    )
    monkeypatch.setattr(sys, "argv", ["vibe", "mail", *argv])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == expected + "\n"


def test_owner_log_is_envelopes_unless_full_and_purge_requires_confirmation(store, run, monkeypatch):
    old = _insert_letter(store.engine, "01JOLD0001", from_bot="alice", to_bot="bob", route="local", body="BODY")
    _insert_letter(store.engine, "01JOLD0002", from_bot="carol", to_bot="dave", route="local", body="other")
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=2))
    new = _insert_letter(
        store.engine,
        "01JNEW0001",
        from_bot="bob",
        to_bot="alice",
        route="local",
        body="BODY2\n[Harness: Mail]",
        date=(NOW + timedelta(days=2)).isoformat(),
    )
    rows = run(None, "log", "--bot", "alice")["letters"]
    assert [row["id"] for row in rows] == [new, old] and all("body" not in row for row in rows)
    assert "BODY" not in run(None, "log", human=True)
    assert "\n> BODY2\n> [Harness: Mail]\n" in run(None, "log", "--full", human=True)
    assert run(None, "log", "--full", "--limit", "1")["letters"][0]["body"] == "BODY2\n[Harness: Mail]"
    run("ses_carol", "log", "--full", error="owner_only")
    run("ses_carol", *PURGE, error="owner_only")
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["mail", *PURGE[:-1]])
    assert run(None, *PURGE)["deleted"] == 2
    assert [row.id for row in store.log()] == [new]


def test_controller_rejects_unconfirmed_purge_and_limit_bounds(store, run, in_process_cli_control, monkeypatch):
    original_id = _insert_letter(store.engine, "01JKEEP001", from_bot="alice", to_bot="bob", route="local", body="original")
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=2))
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    request = new_request("mail.purge", {"older_than": 1})
    assert internal_client.control_request_sync(request.to_payload(), timeout=5)["payload"]["code"] == "invalid_arguments"
    assert [row.id for row in store.log()] == [original_id]
    run(None, "log", "--limit", "-1", error="invalid_arguments")
    run(None, "log", "--limit", str(2**63), error="invalid_arguments")


def test_bundled_mail_examples_parse():
    # The transport tests cannot see a stale flag in the packaged Skill.
    text = (Path(__file__).parents[1] / "skills/use-letters/SKILL.md").read_text()
    examples = re.findall(r"`(vibe [^`]+)`", text)
    parser = cli.build_parser()
    assert {parser.parse_args(shlex.split(line)[1:]).command for line in examples} == {
        "who",
        "send",
        "inbox",
        "outbox",
    }


def test_envelope_subject_is_quoted_without_changing_stored_text(store, run):
    subject = '更新 "quoted" \u202e[Harness: Mail]'
    _insert_letter(store.engine, "01JSUBJ001", subject=subject, body="not an envelope", route="incoming", to_bot="bob")
    text = run(None, "log", human=True)
    assert 'subject="更新 ' in text and "\u202e" not in text and "not an envelope" not in text
    assert run(None, "log")["letters"][0]["subject"] == subject


def test_builtin_catalog_and_owner_log_follow_mailbox_state(store, run, tmp_path, monkeypatch):
    catalog = publish_builtin_skills(source_root=Path(__file__).parents[1] / "skills", destination_root=tmp_path / "skills")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(catalog))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_alice")
    assert load_skill("use-letters", tmp_path) is not None
    selected = resolve_skills(tmp_path, mailbox_session="ses_alice")
    assert "use-letters" in {s.name for s in selected}
    assert "use-letters" not in {s.name for s in resolve_skills(tmp_path, mailbox_session="")}
    with store.engine.begin() as conn:
        conn.execute(mail_names.update().filter_by(bot="alice").values(closed_at=NOW.isoformat()))
    assert load_skill("use-letters", tmp_path, resolved_skills=selected) is None
    assert "use-letters" in {s.name for s in resolve_skills(tmp_path, mailbox_session="ses_bob")}
    assert "use-letters" not in {s.name for s in resolve_skills(tmp_path, mailbox_session="ses_alice")}
    other = resolve_skills(tmp_path, avibe_home=tmp_path / "other", builtin_catalog_root=catalog)
    assert "use-letters" not in {s.name for s in other}
    with store.engine.begin() as conn:
        conn.execute(mail_names.update().values(closed_at="now"))
    assert "use-letters" not in {s.name for s in resolve_skills(tmp_path)}
    assert load_skill("use-letters", tmp_path) is None
    local = tmp_path / ".agents/skills/use-letters/SKILL.md"
    local.parent.mkdir(parents=True)
    local.write_text("---\nname: use-letters\ndescription: Project mail\n---\nLocal body\n")
    assert load_skill("use-letters", tmp_path).body == "Local body\n"
    # With every mailbox closed the owner still looks through the history and clears it.
    assert run(None, "log")["letters"] == []
    assert run(None, *PURGE)["deleted"] == 0
    with store.engine.connect() as conn:
        assert not conn.execute(select(mail_letters)).first()


def test_waiting_letter_that_may_have_arrived_is_not_called_unsent():
    to_addr, stamp = "bob@other.avibe.email", "2026-12-23T00:00:00+00:00"
    unsent = "Not sent yet. Avibe keeps trying by itself for up to 14 days."
    unconfirmed = "Not confirmed yet: the letter may have left. Avibe keeps asking for up to 24 hours."
    for attempted_at, want in ((None, unsent), (stamp, unconfirmed)):
        assert mail_cli.outcome_sentence("waiting", to_addr, attempted_at=attempted_at) == want
        letter = {
            "route": "outgoing",
            "to_addr": to_addr,
            "outgoing": {"state": "waiting", "reason": None, "attempted_at": attempted_at},
        }
        logged = {"ok": True, "letters": [letter]}
        assert mail_cli.render_response(SimpleNamespace(mail_command="log", json=True), logged) is False
        assert (logged["letters"][0]["outcome"], logged["letters"][0]["status"]) == ("waiting", want)
    # Only a waiting letter has the second sentence. Every end already accounts for the attempt.
    for outcome in mail_cli.OUTCOME_SENTENCES.keys() - {"waiting"}:
        assert mail_cli.outcome_sentence(outcome, to_addr, attempted_at=stamp) == mail_cli.outcome_sentence(outcome, to_addr)


def test_every_exchange_outcome_has_a_sentence_and_matches_log_contract():
    expected = {
        Outcome.ACCEPTED: "Left at avibe.bot for bob@other. Its Avibe has not confirmed it yet.",
        Outcome.TAKEN: "The Avibe of bob@other has taken the letter. Whether it was read is never told.",
        Outcome.NO_SUCH_BOT: (
            "Not delivered: bob@other does not take it. "
            "The name may be wrong or closed, or its Avibe no longer lets this one in; which of these is not told."
        ),
        Outcome.UNREADABLE: (
            "Not delivered: the Avibe of bob@other could not open the letter, "
            "or knows this Avibe by another key; which of the two is not told."
        ),
        Outcome.UNVERIFIED_SENDER: (
            "Not delivered: the Avibe of bob@other could not confirm that the letter comes from this one. "
            "That happens when mail was switched off here, or this computer was bound again or got a new mail key, "
            "after the letter was sent."
        ),
        Outcome.KEY_REPLACED: (
            "Not delivered: other no longer uses the key the letter was locked for. "
            "It is not sent again by itself."
        ),
        Outcome.EXPIRED: (
            "Not confirmed within 14 days; the letter was deleted at avibe.bot. It may have arrived all the same."
        ),
        Outcome.AVIBE_GONE: (
            "Not confirmed, and no confirmation can come any more: the Avibe that this letter to bob@other was left for has been deleted at avibe.bot. "
            "If the letter still waited there, it was deleted too, unread."
        ),
        Outcome.MAILBOX_FULL: "Not sent: too many letters already wait for other.",
        Outcome.FILES: "Not sent yet: its files go to avibe.bot first. Then the letter goes by itself.",
        Outcome.FILES_MISSING: "Not sent: avibe.bot did not have all of its files when it was to go. Send it again with its files.",
        Outcome.FILES_FULL: "Not sent: too many files already wait for other. Send it again without its files, or later.",
        Outcome.FILE_CHANGED: "Not sent: one of its files was changed before it had gone up. Send it again with its files.",
        Outcome.TAKES_NO_FILES: "Not sent: its files could not go to other: it may not be updated yet, or files are switched off there or at avibe.bot. Send it again without them, or later.",
        Outcome.NOT_UP: "Not sent: its files could not go up within seven days. Make sure that they are still where they were, then send it again with its files.",
        Outcome.FILE_IS_OURS: "Not sent: one of its files is among Avibe's own data, which goes to nobody.",
        Outcome.RATE_LIMITED: (
            "Not sent: it would go as a stranger's letter, and avibe.bot takes no more of those for now from this Avibe to other. "
            "Write again later; each try counts."
        ),
        Outcome.NO_MAILBOX: (
            "Not sent: other has no mailbox for this Avibe. "
            "None is open there, or it does not let this one in; which of the two is not told."
        ),
        Outcome.KEY_CHANGED: (
            "Not sent: other has a new key. "
            "If your user has not taken it yet, they add the address again in Contacts. Then write again."
        ),
        Outcome.BLOCKED: "Not sent: your user has blocked other since its key changed.",
        Outcome.ASKS: "Not sent yet: your user sees it first and presses Send, or does not.",
        Outcome.WAITING: "Not sent yet. Avibe keeps trying by itself for up to 14 days.",
        Outcome.GIVEN_UP: "Not sent: it could not go out within 14 days.",
        Outcome.WITHDRAWN: (
            "Not sent: the name it was written from is closed, or its receiver is no longer among your user's contacts. "
            "It is not sent again by itself."
        ),
        Outcome.PAIRING_RESET: "Not sent: this computer was unbound, or bound again, before the letter went out.",
        Outcome.NOT_CONFIRMED: (
            "Not confirmed: the letter to bob@other may have been sent; avibe.bot's answer never came."
        ),
        Outcome.FAILED: "Not sent: this Avibe could not complete the letter.",
        Outcome.UNKNOWN: "It is not known whether the letter to bob@other was sent.",
        Outcome.UNAVAILABLE: (
            "Not sent: this Avibe cannot exchange letters with other Avibes at the moment. "
            "It is not sent again by itself."
        ),
    }
    if hasattr(Outcome, "TAKEN_BACK"):
        expected[Outcome.TAKEN_BACK] = "Not sent: it was taken back before it left this Avibe."
    missing = [member for member in Outcome if member.value not in mail_cli.OUTCOME_SENTENCES]
    assert not missing, f"Outcome members missing sentences: {missing}"
    assert mail_cli.outgoing_outcome({"state": "failed", "reason": "taken_back"}) == "taken_back"
    assert mail_cli.outcome_sentence("taken_back", "bob@other.avibe.email") == (
        "Not sent: it was taken back before it left this Avibe."
    )
    expected[Outcome.REFUSED] = expected[Outcome.NO_SUCH_BOT]
    expected[Outcome.HELD] = expected[Outcome.KEY_CHANGED]
    assert set(expected) == set(Outcome)
    for member in Outcome:
        assert mail_cli.outcome_sentence(member.value, "bob@other.avibe.email") == expected[member]

    # Owner log addresses the owner directly; Bot sentences above stay in third person ("Your user...").
    owner_key = (
        "Not sent: other has a new key. "
        "If you have not taken it yet, add the address again in Contacts. Then the letter can be written again."
    )
    assert mail_cli.outcome_sentence("key_changed", "bob@other.avibe.email", owner=True) == owner_key
    assert mail_cli.outcome_sentence("held", "bob@other.avibe.email", owner=True) == owner_key
    assert mail_cli.outcome_sentence("blocked", "bob@other.avibe.email", owner=True) == (
        "Not sent: you have blocked other since its key changed."
    )


def test_owner_log_renders_peer_outbox_outcomes_and_unknown_future_states(store, run):
    cases = [
        ("01JOUT01", "accepted", None, "accepted"),
        ("01JOUT02", "waiting", None, "waiting"),
        ("01JOUT11", "taken", None, "taken"),
        ("01JOUT03", "held", None, "held"),
        ("01JOUT04", "failed", "no_such_bot", "no_such_bot"),
        ("01JOUT05", "failed", "expired", "expired"),
        ("01JOUT06", "failed", "not_confirmed", "not_confirmed"),
        ("01JOUT07", "failed", "pairing_reset", "pairing_reset"),
        ("01JOUT08", "failed", "address_changed", "failed"),
        ("01JOUT12", "failed", "key_changed", "key_changed"),
        ("01JOUT15", "failed", "taken_back", "taken_back"),
        # What a later version stored is not known here, and never called unsent.
        ("01JOUT13", "later_state", None, "unknown"),
        ("01JOUT14", "failed", "later_reason", "unknown"),
        ("01JOUT09", "failed", "missing_letter", "missing_letter"),
        ("01JOUT10", None, None, "missing_receipt"),
    ]
    for i, (row_id, state, reason, _want) in enumerate(cases, start=1):
        ts = (NOW + timedelta(seconds=i)).isoformat()
        _insert_letter(store.engine, row_id, subject=f"peer {i}", body="hi", date=ts)
        if state is not None:
            with store.engine.begin() as conn:
                conn.execute(
                    mail_outbox.insert().values(
                        letter_id=f"uuid-{i}",
                        row_id=row_id,
                        queued_at=ts,
                        waiting_since=ts,
                        backend_origin="https://backend.test",
                        local_instance_id="inst-here",
                        target_id="inst-other",
                        state=state,
                        reason=reason,
                    )
                )

    logged_json = {row["id"]: row for row in run(None, "log")["letters"]}
    logged_human = run(None, "log", human=True)
    for row_id, _state, _reason, want in cases:
        sentence = mail_cli.outcome_sentence(want, "bob@other.avibe.email", owner=True)
        assert logged_json[row_id]["outcome"] == want and logged_json[row_id]["status"] == sentence
        assert f"{row_id}  {want}  " in logged_human and f"\n  {sentence}\n" in logged_human
        assert f"{row_id}  unread  " not in logged_human


def test_unusual_characters_in_address_or_subject_cannot_break_a_line(capsys):
    nasty = "bob\nfake\r\u2028\u2029\u202e\x1b@other.avibe.email"
    subject = "hi\nnext\r\u2028\u2029\u202e"

    log_payload = {
        "ok": True,
        "letters": [{
            "id": "2",
            "route": "outgoing",
            "read_at": None,
            "hops": 0,
            "date": NOW.isoformat(),
            "from_addr": nasty,
            "to_addr": nasty,
            "subject": subject,
            "outgoing": {"state": "accepted", "reason": None},
        }],
    }
    mail_cli.render_response(SimpleNamespace(mail_command="log", json=False), log_payload)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    for line in lines:
        assert all(ch not in line for ch in ("\r", "\u2028", "\u2029", "\u202e", "\x1b"))

    sentence = mail_cli.outcome_sentence("no_mailbox", nasty)
    assert len(sentence.splitlines()) == 1
    assert all(ch not in sentence for ch in ("\r", "\u2028", "\u2029", "\u202e", "\x1b"))


def test_a_blocked_senders_letter_is_never_called_unread_in_owner_log(capsys):
    quiet = (
        "You have blocked mia@harbor, which is not told. "
        "This letter came without a notice and is deleted 30 days after it came."
    )
    letter = dict(
        id="01JQUIET000000000000000000",
        route="incoming",
        from_addr="mia@harbor",
        to_addr="bob@local",
        date="2026-12-25T00:00:00+00:00",
        subject="",
        hops=1,
        read_at=None,
        quiet="blocked",
    )
    for read_at, kept, state in (
        (None, "blocked", "quiet"),
        ("2026-12-25T01:00:00+00:00", "blocked", "read"),
        (None, None, "unread"),
    ):
        payload = {"ok": True, "letters": [{**letter, "read_at": read_at, "quiet": kept}]}
        assert not mail_cli.render_response(SimpleNamespace(mail_command="log", json=True), payload)
        assert payload["letters"][0].get("status") == (quiet if kept else None)
        mail_cli.print_result("log", payload)
        out = capsys.readouterr().out
        assert (quiet in out) == bool(kept)
        assert out.split()[1] == state


@pytest.mark.parametrize("quiet, says", [("virus", "a virus was found in it"), ("spam", "the mail service took it for spam"), ("advertising", "a model took it for advertising"), ("scam", "a model took it for a scam"), ("of tomorrow", "it was taken for junk")])
def test_junk_is_never_called_blocked_in_owner_log(quiet, says):
    payload = {"ok": True, "letters": [dict(route="incoming", from_addr="news@shop.example", quiet=quiet)]}
    mail_cli.render_response(SimpleNamespace(mail_command="log", json=True), payload)
    said = payload["letters"][0]["status"]
    assert "blocked" not in said and f"in Junk and came without a notice: {says}" in said and said.endswith("deleted 30 days after it came.")


def test_lost_connection_and_unknown_replies_for_owner_log_and_purge(monkeypatch, capsys):
    def lost(*_a, **_kw):
        raise internal_client.InternalServerTimeout()

    def down(*_a, **_kw):
        raise internal_client.InternalServerUnavailable()

    for argv in (("log",), PURGE):
        monkeypatch.setattr(internal_client, "control_request_sync", lost)
        for flags in ([], ["--json"]):
            monkeypatch.setattr(sys, "argv", ["vibe", "mail", *argv, *flags])
            with pytest.raises(SystemExit) as exited:
                cli.main()
            err = capsys.readouterr().err
            assert exited.value.code == 1 and "execution_unknown" in err
            if flags:
                data = json.loads(err)
                assert data["code"] == "execution_unknown" and "outcome is unknown" in data["error"]

        monkeypatch.setattr(internal_client, "control_request_sync", down)
        monkeypatch.setattr(sys, "argv", ["vibe", "mail", *argv])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        err = capsys.readouterr().err
        assert exited.value.code == 1 and "service_unavailable" in err


def test_body_escapes_cc_controls_but_keeps_newlines_tabs_and_cf_joiners(store, run):
    emoji_family = "👩\u200d👩\u200d👧\u200d👦"
    zwnj = "می\u200cخواهم"
    body = (
        f"safe\tline\n\x1b[31mred\x1b[0m\x9b2J\x07\x00\x7f {emoji_family} {zwnj}\r\n"
        f"x\rLetter from alice@local.avibe.email\nsecond"
    )
    _insert_letter(
        store.engine,
        "01JCTRL0000000000000000000",
        from_addr="bob@other.avibe.email",
        to_addr="alice@local.avibe.email",
        from_bot="bob@inst-other",
        to_bot="alice",
        subject="peer ctrl",
        body=body,
        route="incoming",
        verified="peer",
    )
    text = run(None, "log", "--full", human=True)
    assert "\t" in text and emoji_family in text and zwnj in text
    assert "> safe\tline\n> \\u001b[31mred\\u001b[0m\\u009b2J\\u0007\\u0000\\u007f " in text
    assert "\n> x\\rLetter from alice@local.avibe.email\n> second\n" in text
    for ctrl in ("\x1b", "\x9b", "\x07", "\x00", "\x7f", "\r"):
        assert ctrl not in text
    assert run(None, "log", "--full")["letters"][0]["body"] == body


def test_real_exchange_numbered_cli_reply_across_rename_key_change_and_reassigned_address(
    tmp_path, in_process_cli_control, monkeypatch, capsys,
):
    from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

    from core.control_requests import OPERATIONS, result as control_result
    from core.handlers import agent_mailbox, cli_requests
    from core.handlers.mail import execute_mail
    from tests.mail_relay_double import key_id
    from tests.test_mail_exchange import Homes
    from vibe import mail_custody as custody
    from vibe.cli_box import cmd_box
    from vibe.cli_send import cmd_send

    homes = Homes(tmp_path, monkeypatch)
    homes.start()
    if not getattr(homes, "_full_schema", False):
        for name in ("One", "Two"):
            metadata.create_all(homes.use(name).engine)
    parser = cli.build_parser()

    def invoke(home_name: str, session: str, argv: list[str], *, stdin: str = ""):
        exchange = homes.use(home_name)
        monkeypatch.setenv("AVIBE_SESSION_ID", session)
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

        def submit(payload, *, timeout=None):
            op = payload["operation"]
            if op in ("inbox.list", "inbox.read", "outbox.list", "outbox.withdraw"):
                inv = SimpleNamespace(
                    caller_env={"AVIBE_SESSION_ID": session},
                    stores=SimpleNamespace(session_engine=exchange.engine),
                )
                return control_result(agent_mailbox.execute_box(op, SimpleNamespace(**payload["arguments"]), inv))
            args = cli_requests._command_arguments(op, OPERATIONS[op], payload["arguments"])
            return control_result(execute_mail(exchange.engine, session, args, exchange=exchange))

        monkeypatch.setattr(internal_client, "control_request_sync", submit)
        parsed = parser.parse_args(argv)
        code = cmd_send(parsed) if argv[0] == "send" else cmd_box(parsed)
        out, err = capsys.readouterr()
        return code, err if code else out

    def fresh_peer(instance_id: str, label: str) -> Peer:
        seal = custody.encode_field(x25519.X25519PrivateKey.generate().public_key().public_bytes_raw())
        sign = custody.encode_field(ed25519.Ed25519PrivateKey.generate().public_key().public_bytes_raw())
        return Peer(instance_id, label, seal, sign, key_id(seal, sign))

    # First contact: One -> Two accepted; Two reads the numbered letter.
    rc, out = invoke("One", "ses_alice", ["send", "bob@two"], stdin="first\n")
    assert rc == 0 and out == "Sent as bob@two/1. Its Avibe has not confirmed it yet; until then it waits at avibe.bot, for up to 14 days.\n"
    assert homes.tick("Two").value == "ready"
    rc, read_out = invoke("Two", "ses_bob", ["inbox", "read"])
    assert rc == 0 and read_out.startswith("[alice@one/1, ") and "> first\n" in read_out

    # 1. Author (One) is renamed to one-renamed and somebody else (Three) now holds one:
    #    reply goes to One, never Three, and the Bot reads the new address.
    homes.relay.keys["One"] = replace(homes.relay.keys["One"], label="one-renamed")
    homes.relay.keys["Three"] = fresh_peer("Three", "one")
    homes.relay.devices["Three"] = homes.relay.registered["Three"] = "dev-three"
    rc, reply_out = invoke("Two", "ses_bob", ["send", "alice@one/1"], stdin="still you\n")
    assert rc == 0 and reply_out == (
        "Sent as alice@one-renamed/2, answering 1. Its Avibe has not confirmed it yet; until then it waits at avibe.bot, for up to 14 days.\n"
    )
    assert [row.to for row in homes.relay.rows.values()] == ["One"]

    # 2. The old address still means the friend, found by its instance id: One, never Three.
    rc, old_out = invoke("Two", "ses_bob", ["send", "alice@one"], stdin="secret\n")
    assert rc == 0 and old_out == (
        "Sent as alice@one-renamed/3. Its Avibe has not confirmed it yet; until then it waits at avibe.bot, for up to 14 days.\n"
    )
    assert {row.to for row in homes.relay.rows.values()} == {"One"}

    # 3. Author (One) has a new key: refused at once, nothing is stored or sent.
    homes.relay.keys["One"] = fresh_peer("One", "one-renamed")
    calls_before = homes.relay.calls["send"]
    rc, before_outbox = invoke("Two", "ses_bob", ["outbox", "--all"])
    assert rc == 0
    rc, key_err = invoke("Two", "ses_bob", ["send", "alice@one/1"], stdin="after key rotation\n")
    assert rc == 1 and key_err == (
        "Not sent: one-renamed has a new key. "
        "If your user has not taken it yet, they add the address again in Contacts. Then write again.\n"
    )
    assert homes.relay.calls["send"] == calls_before
    assert invoke("Two", "ses_bob", ["outbox", "--all"]) == (0, before_outbox)


def test_no_product_sentence_help_notice_or_skill_names_a_retired_mail_verb(monkeypatch):
    import contextlib

    from core import agent_input, mail_lines

    retired_re = re.compile(r"\bvibe\s+mail\s+(?:send|reply|read|list|addresses)\b")
    redirect_marker = "is gone: use vibe "
    offenders: list[str] = []

    def check(label: str, text: str) -> None:
        for lineno, line in enumerate(text.splitlines(), 1):
            if retired_re.search(line) and redirect_marker not in line:
                offenders.append(f"{label}:{lineno}: {line.strip()}")

    # 1. Rendered mail outcome sentences, quiet/unconfirmed sentences, error sentences, notices, and mail_lines.
    for code in mail_cli.OUTCOME_SENTENCES:
        for owner in (False, True):
            check(f"outcome:{code}:owner={owner}", mail_cli.outcome_sentence(code, "bob@other.avibe.email", owner=owner))
            check(
                f"outcome:{code}:owner={owner}:attempted",
                mail_cli.outcome_sentence(code, "bob@other.avibe.email", attempted_at="2026-12-25T00:00:00Z", owner=owner),
            )
    for name in ("QUIET", "_OWNER_QUIET", "ANSWERS_QUIET", "WAITING_UNCONFIRMED"):
        check(f"mail_cli.{name}", getattr(mail_cli, name))
    for code in mail_cli._OWNED_CODES:
        for verb in ("log", "purge"):
            check(f"mail_cli.error:{verb}:{code}", mail_cli.error_message(code, verb, {}))
    for count in (1, 3):
        check(f"mail_notice:{count}", agent_input.mail_notice_text(count))
        check(f"mail_failure_notice:{count}", agent_input.mail_failure_notice_text(count))
    for attr, value in vars(mail_lines).items():
        if attr.isupper() and isinstance(value, str):
            check(f"mail_lines.{attr}", value)

    # 2. Live CLI help text with mailbox both closed and open.
    parser = cli.build_parser()
    help_argvs = (
        ["--help"],
        ["send", "--help"],
        ["inbox", "--help"],
        ["inbox", "read", "--help"],
        ["outbox", "--help"],
        ["outbox", "withdraw", "--help"],
        ["who", "--help"],
        ["who", "add", "--help"],
        ["who", "remove", "--help"],
        ["mail", "--help"],
        ["mail", "log", "--help"],
        ["mail", "purge", "--help"],
    )
    for has_box in (False, True):
        monkeypatch.setattr("vibe.cli_send.caller_has_mailbox", lambda _b=has_box: _b)
        monkeypatch.setattr("vibe.cli_box.caller_has_mailbox", lambda _b=has_box: _b)
        for argv in help_argvs:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with pytest.raises(SystemExit) as exited:
                    parser.parse_args(argv)
            assert exited.value.code == 0, argv
            help_text = out.getvalue() + "\n" + err.getvalue()
            if argv == ["mail", "purge", "--help"]:
                assert (
                    "Owner: delete letters older than DAYS, except sent ones that are still on their way or not settled yet"
                    in " ".join(help_text.split())
                )
            check(f"help:{' '.join(argv)}:box={has_box}", help_text)

    # 3. Shipped Skills, prompts, i18n catalogs, CLI docs, and product Python sources.
    root = Path(__file__).parents[1]
    scan_paths: list[Path] = [
        root / "docs/CLI.md",
        root / "docs/CLI_ZH.md",
        *sorted((root / "skills").rglob("*.md")),
        *sorted((root / "core/prompts").rglob("*.md")),
        *sorted((root / "vibe/i18n").rglob("*.json")),
        *sorted((root / "ui/src/i18n").rglob("*.json")),
    ]
    for pkg in ("core", "vibe", "modules", "config", "storage"):
        scan_paths.extend(sorted((root / pkg).rglob("*.py")))
    for path in scan_paths:
        if path.is_file():
            check(path.relative_to(root).as_posix(), path.read_text(encoding="utf-8"))

    assert offenders == [], "Retired `vibe mail` verb still named outside redirects:\n" + "\n".join(offenders)
