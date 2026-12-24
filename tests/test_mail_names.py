"""Mailbox ownership and the release gate. PERMISSIONS-013."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from core import mail_names
from core.bots import BotService
from storage import migrations, models
from storage.db import create_sqlite_engine
from storage.migration_policy import classify_migration_source, startup_migration_problem
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from storage.state_switches import enabled_switches
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import mailboxes, ui_server
from vibe.authorization import (
    AuthorizationContext, InstanceAuthorizationError, can_receive_workbench_event, instance_owner_context, invocation_authority,
)

ROOT = "/api/mail/mailboxes"


def test_upgrade_disables_the_old_writer_and_preserves_history_on_reopen(tmp_path):
    path = tmp_path / "letters.sqlite"
    parent, revision = "20261223_0138", "20261224_0139"
    source = (Path(__file__).parents[1] / "storage/alembic/versions/20261224_0139_mail_names.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    for mutation in (source.replace("experimental.mailbox", "another"), source.replace(revision, "20261224_0140")):
        assert classify_migration_source(mutation).permitted == "breaking" and startup_migration_problem(mutation)
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        for key in ("another", "experimental.mailbox"):
            db.execute("INSERT INTO state_meta VALUES (?, ?, 'before')", (key, '{"enabled":true}'))
    migrations.run_migrations(path, revision=revision)
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        assert not conn.scalar(select(models.mail_names.c.name))
        assert not conn.scalar(select(models.mail_friends.c.instance_id))
        conn.execute(models.mail_names.insert().values(name="desk", bot="main", since="now", note="note",
                                                       writes_from=True, removed=False, generation="first"))
    engine.dispose()
    command.downgrade(migrations.alembic_config(path), parent)
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        assert enabled_switches(conn, {"another", "experimental.mailbox"}) == {"another"}
        conn.exec_driver_sql("INSERT INTO mail_outbox (letter_id,row_id,queued_at,waiting_since,state) "
                             "VALUES ('id','row','t','t','waiting')")
    engine.dispose()
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT bot, note FROM mail_names").fetchall() == [("main", "note")]
        assert db.execute("SELECT receipt, request FROM mail_outbox").fetchone() == (None, None)
        for table in (models.mail_names, models.mail_friends, models.mail_decisions, models.mail_outbox):
            assert {r[1] for r in db.execute(f"PRAGMA table_info({table.name})")} == set(table.c.keys())
            with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized|denied"):
                run_read_only_query(f"SELECT * FROM {table.name}", db_path=path, page_request=None)


def test_closed_name_reservation_is_per_bot_and_does_not_transfer_the_note(management_http):
    with BotService() as bots:
        bots.ensure_main_bot()
        other = bots.create_bot(display_name="Other").handle
        engine = bots.engine

        def edit(action, bot="main", **options):
            with engine.begin() as conn:
                return mail_names.edit(conn, action, {"bot": bot, **options})

        edit("open", name="desk", note="old")
        edit("add", name="second")
        edit("close")
        with pytest.raises(mail_names.Refused) as exc:
            edit("open", other, name="desk")
        assert exc.value.body["error"] == "name_kept" and exc.value.body["bot"] == "main"
        with engine.begin() as conn:
            old = datetime.now(timezone.utc) - timedelta(days=30)
            conn.execute(models.mail_names.update().filter_by(name="desk").values(closed_at=old.isoformat()))
        name, = edit("open", other, name="desk")["names"]
        assert name["name"] == "desk" and name["note"] == ""
        second, = edit("open")["names"]
        assert second["name"] == "second" and second["writes_from"]
        edit("add", other, name="more")
        bot = bots.remove_bot(other)
        bots.set_bot(bot.agent.name, display_name="Other")
        with engine.connect() as conn:
            result = mail_names.mailbox(conn, other)
            assert not result["open"] and all(n["closed_at"] for n in result["names"])


def test_names_have_one_exact_spelling_and_no_implicit_handles():
    for name in ("a", "", "9" * 33, "éx", "UP", "aa\n", "a_b", "-a", "a-", "postmaster", "abuse", "mailer-daemon", "noreply"):
        with pytest.raises(mail_names.Refused):
            mail_names.check_name(name)
    for name in ("0a", "22", "0" + "-" * 30 + "1"):
        mail_names.check_name(name)


def test_owner_mailbox_round_trip_and_rollback(management_http, monkeypatch):
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    with BotService() as bots:
        bots.ensure_main_bot()
    client = ui_server.app.test_client()
    headers = csrf_headers(client)

    def call(method, path, *, payload=None):
        return client.request(method, path, json=payload, headers=headers)

    assert not call("GET", "/api/session").get_json().get("letters")
    assert call("GET", ROOT).get_json() == {"available": False, "avibe": None, "bots": []}
    assert call("POST", ROOT + "/open", payload={"bot": "main", "name": "desk"}).status_code == 409
    monkeypatch.setattr(mailboxes, "LETTERS_RELEASED", True)
    assert call("GET", "/api/session").get_json()["letters"]
    assert call("GET", ROOT).get_json()["bots"] == [{"bot": "main", "open": False, "names": []}]
    assert call("GET", ROOT + "/suggest?bot=main").get_json()["name"] != "main"
    events = []
    monkeypatch.setattr(mailboxes.broker, "publish", lambda *args: events.append(args))

    def post(action, status=200, **kwargs):
        response = call("POST", ROOT + "/" + action, payload={"bot": "main", **kwargs})
        assert response.status_code == status, response.get_json()
        assert response.headers["Cache-Control"] == "private, no-store"
        return response.get_json()

    post("open", name="desk", note="first")
    assert events == [(mail_names.UPDATED, {})]
    post("add", name="second")
    post("change", 409, name="second", new_name="desk", writes_from=True)
    assert len(events) == 2
    assert post("close", 409, name="desk")["error"] == "last_name"
    post("change", name="second", writes_from=True, new_name="second-2")
    post("close", name="desk")
    assert not post("close")["open"]
    restored = post("open")
    assert [n["name"] for n in restored["names"] if not n["closed_at"]] == ["second-2"]
    again = post("add", name="desk")
    assert [n["name"] for n in again["names"] if n["writes_from"]] == ["second-2"]
    assert next(n for n in again["names"] if n["name"] == "desk")["note"] == "first"
    assert call("GET", ROOT).get_json()["bots"] == [again]
    post("add", 422, name="another", writes_from=1)
    post("close", 403, session_id="ses_main")
    assert call("GET", ROOT + "?session=ses_main").status_code == 403


def test_authorization_precedes_release_and_validation(management_http, monkeypatch):
    monkeypatch.setattr(mailboxes, "LETTERS_RELEASED", True)
    for role, source in (("member", None), ("viewer", None), ("owner", "organization_group")):
        call = management_http(role, access_source=source)
        assert not call("GET", "/api/session").get_json().get("letters")
        assert call("GET", ROOT).status_code == call("GET", ROOT + "/suggest?bot=main").status_code == 403
        for verb in ("open", "close", "change", "add"):
            assert call("POST", ROOT + "/" + verb, payload={}).status_code == 403
    assert not management_http("owner")("GET", ROOT).get_json()["available"]  # Organization.
    owner = instance_owner_context()
    direct = AuthorizationContext(is_remote=True, instance_role="owner", instance_access_source="owner",
                                  instance_id="not-current", subject="subject")
    with pytest.raises(InstanceAuthorizationError):
        mailboxes.availability(direct, V2Config.load())
    assert can_receive_workbench_event(direct, mail_names.UPDATED)
    with invocation_authority(owner), pytest.raises(InstanceAuthorizationError):
        mailboxes.authorize(owner, True, {})
    for local, headers in ((False, {}), (True, {"X-Vibe-Session-Id": "ses_main"})):
        with pytest.raises(InstanceAuthorizationError):
            mailboxes.authorize(owner, local, headers)
