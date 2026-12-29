"""Mailbox ownership and the release gate. PERMISSIONS-013."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from core import mail_lines, mail_names
from core.bots import BotError, BotService, bot_directory
from storage import migrations, models
from storage.db import create_sqlite_engine, get_cached_sqlite_engine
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


def test_upgrade_keeps_the_old_writer_off_and_preserves_history_on_reopen(tmp_path):
    path = tmp_path / "letters.sqlite"
    parent, revision = "20261223_0138", "20261224_0139"
    versions = Path(__file__).parents[1] / "storage/alembic/versions"
    for name in ("20261224_0139_mail_names.py", "20261225_0141_mail_retry.py"):
        source = (versions / name).read_text()
        assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO state_meta VALUES ('another', ?, 'before')", ('{"enabled":true}',))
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
    migrations.run_migrations(path, revision="20261225_0141")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT sealed, sealed_at, sealed_for FROM mail_outbox").fetchone() == (None, None, None)
        assert db.execute("SELECT bot, note FROM mail_names").fetchall() == [("main", "note")]
        assert db.execute("SELECT receipt, request FROM mail_outbox").fetchone() == (None, None)
        later = {models.mail_friends: {"entry_id", "name", "since", "added_by", "note", "key_changed", "same_owner",
                                        "nickname", "display_name", "remark", "asked_us", "proposal_bot", "blocked_at"},
                 models.mail_outbox: {"stranger"}}
        for table in (models.mail_names, models.mail_friends, models.mail_decisions, models.mail_outbox):
            assert {r[1] for r in db.execute(f"PRAGMA table_info({table.name})")} == set(table.c.keys()) - later.get(table, set())
            with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized|denied"):
                run_read_only_query(f"SELECT * FROM {table.name}", db_path=path, page_request=None)


def test_pending_friend_work_survives_migration_retry_and_is_private(tmp_path):
    path = tmp_path / "friends.db"
    parent, revision = "20261225_0141", "20261225_0142"
    source = (Path(__file__).parents[1] / f"storage/alembic/versions/{revision}_mail_friend_work.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO mail_friends VALUES ('origin','one','two','peer','seal','sign','pair','request','friend')")
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT request, since, key_changed FROM mail_friends").fetchall() == [("request", None, None)]
        assert not db.execute("SELECT 1 FROM mail_friend_work").fetchall()
        db.execute("INSERT INTO mail_friend_work VALUES ('id','origin','one','yes','two','now','now','{}')")
    command.downgrade(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT kind, slot FROM mail_friend_work").fetchall() == [("yes", "two")]
        for table in (models.mail_friends, models.mail_friend_work):
            assert {row[1] for row in db.execute(f"PRAGMA table_info({table.name})")} == set(table.c.keys()) - {"blocked_at"}
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query("SELECT * FROM mail_friend_work", page_request=None, db_path=path)


def test_numbering_requires_no_history_rewrite_and_survives_a_retry(tmp_path):
    path = tmp_path / "numbers.db"
    parent, revision = "20261225_0146", "20261225_0147"
    source = (Path(__file__).parents[1] / f"storage/alembic/versions/{revision}_mail_numbers.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        history = db.execute("SELECT sql FROM sqlite_master WHERE tbl_name='mail_letters'").fetchall()
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT * FROM mail_numbers").fetchall()
        db.execute("INSERT INTO mail_numbers(number,row_id) VALUES (7,'one')")
    command.downgrade(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT sql FROM sqlite_master WHERE tbl_name='mail_letters'").fetchall() == history
        assert db.execute("SELECT * FROM mail_numbers").fetchall() == [(7, "one", None)]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO mail_numbers(number,row_id) VALUES (8,'one')")
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query("SELECT * FROM mail_numbers", page_request=None, db_path=path)


def test_closed_name_reservation_is_per_bot_and_does_not_transfer_the_note(management_http, monkeypatch):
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
        from vibe import internal_client

        events = []
        monkeypatch.setattr(internal_client, "publish_event_sync", lambda topic, data, **kw: events.append((topic, data)))
        bot = bots.remove_bot(other)
        assert {topic for topic, _ in events} == {"bots.changed", "mail.mailboxes.updated"}
        assert [set(data) for topic, data in events if topic == "mail.mailboxes.updated"] == [{"_event_id"}]
        bots.set_bot(bot.agent.name, display_name="Other")
        with engine.connect() as conn:
            result = mail_names.mailbox(conn, other)
            assert not result["open"] and all(n["closed_at"] for n in result["names"])


def test_handle_stays_reserved_when_only_a_closed_mailbox_remains(management_http, tmp_path):
    with BotService() as bots:
        gone = bots.create_bot(display_name="Gone")
        with bots.engine.begin() as conn:
            mail_names.edit(conn, "open", {"bot": gone.handle, "name": "desk", "note": "old"})
            mail_lines.enqueue(conn, gone.handle, mail_lines.FRIEND.format(to="desk@site"))
        bots.remove_bot(gone.handle)
        with bots.engine.connect() as conn:
            assert not conn.scalar(mail_lines.pending(gone.handle))
        assert bots.store.remove(gone.agent.name)
        with bots.engine.begin() as conn:
            conn.execute(models.agent_sessions.delete().filter_by(id=gone.session_id))
        directory = bot_directory(gone.handle)
        assert directory.is_relative_to(tmp_path)
        directory.rename(tmp_path / "retired")
        with pytest.raises(BotError) as exc:
            bots.create_bot(display_name="Next", handle=gone.handle)
        assert exc.value.code == "bot_handle_taken"


def test_reset_probe_reads_open_names_even_when_paused_without_creating_or_waiting(tmp_path, monkeypatch):
    from config import paths
    from contextlib import closing

    path = tmp_path / "local #1.db"
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: path)
    assert not mail_names.has_open_mailbox() and not path.exists()
    path.write_bytes(b"not a database")
    assert not mail_names.has_open_mailbox() and path.read_bytes() == b"not a database"
    path.unlink()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE state_meta (key TEXT)")
        assert not mail_names.has_open_mailbox()
        db.execute("CREATE TABLE mail_names (closed_at TEXT)")
        db.execute("INSERT INTO mail_names VALUES ('closed')")
        db.commit()
        assert not mail_names.has_open_mailbox()
        db.execute("CREATE TABLE mail_friends (instance_id TEXT)")
        db.execute("INSERT INTO mail_friends VALUES ('two')")
        db.commit()
        assert mail_names.has_open_mailbox()
        db.execute("DELETE FROM mail_friends")
        db.execute("INSERT INTO mail_names VALUES (NULL)")
        db.commit()
        assert mail_names.has_open_mailbox()
        db.execute("BEGIN EXCLUSIVE")
        assert not mail_names.has_open_mailbox()


def test_names_have_one_exact_spelling_and_no_implicit_handles():
    for name in ("a", "", "9" * 33, "éx", "UP", "aa\n", "a_b", "-a", "a-"):
        with pytest.raises(mail_names.Refused, match="name_invalid"):
            mail_names.check_name(name)
    for name in ("0a", "22", "0" + "-" * 30 + "1"):
        mail_names.check_name(name)


def test_what_the_page_takes_can_write():
    """avibe.bot holds the same table, byte for byte (its tests/fixtures/mail_outgoing.json): on 12-29 the first mail of all was refused there, for `bot`."""
    table = json.loads((Path(__file__).parent / "fixtures/mail_outgoing.json").read_text())["names"]
    assert mail_names._RESERVED == set(table["words"]) and table["part"] == "avibe"
    for name in table["writes"] + table["never"]:
        mail_names.check_name(name)
        assert mail_names.reserved(name) == (name in table["never"])


def test_service_names_and_avibe_cannot_be_claimed_but_a_name_somebody_has_keeps_working(management_http):
    now, data = datetime.now(timezone.utc), dict(bot="main", note="")
    for name in ("postmaster", "hostmaster", "webmaster", "abuse", "mailer", "mailer-daemon", "noreply", "no-reply",
                 "donotreply", "do-not-reply", "root", "avibe", "avibe-support", "my-avibe", "av-ibe"):
        assert mail_names.reserved(name)
        mail_names.check_name(name)  # Still a name: in a letter, in the inbox, in a friend's address.
        with pytest.raises(mail_names.Refused, match="name_reserved"):
            mail_names._claim(None, "main", name, None, True, now)
    # The part behind the @ says whose they are.
    assert not any(map(mail_names.reserved, ("support", "billing", "rooty", "mailers")))
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    with BotService() as bots:
        bots.ensure_main_bot()
    with get_cached_sqlite_engine().begin() as conn:
        # Open since before the rule: it can be renamed away and closed.
        for name, writes in (("root", True), ("no-reply", False)):
            conn.execute(models.mail_names.insert().values(name=name, bot="main", note="", writes_from=writes, removed=False,
                                                           since=now.isoformat(), closed_at=None, generation=name))
        mail_names.edit(conn, "close", dict(bot="main", name="no-reply"))
        mail_names.edit(conn, "change", dict(data, name="root", new_name="desk"))
        assert mail_names.writer(conn, "main") == "desk"


def test_owner_mailbox_endpoints_refuse_without_preview_and_preserve_open_names(management_http):
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    with BotService() as bots:
        bots.ensure_main_bot()
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    engine = get_cached_sqlite_engine()
    setting = models.state_meta
    key = "letters.preview"

    def unavailable():
        assert "letters" not in client.get("/api/session").get_json()
        assert client.get(ROOT).get_json() == {"available": False, "reason": "not_offered", "avibe": None, "bots": []}
        for action in ("open", "add", "change", "close"):
            response = client.request("POST", ROOT + "/" + action, json={"bot": "main", "name": "desk"}, headers=headers)
            assert response.status_code == 409 and response.get_json() == {"error": "not_offered"}

    unavailable()
    with engine.begin() as conn:
        assert not conn.scalar(select(setting.c.key).filter_by(key=key))
        assert not conn.scalar(select(models.mail_names.c.name))
        conn.execute(setting.insert().values(key=key, value_json='{"enabled":true}', updated_at="t"))
    unavailable()
    with engine.begin() as conn:
        conn.execute(setting.update().filter_by(key=key).values(value_json="true"))
    assert client.get("/api/session").get_json()["letters"]
    result = client.request("POST", ROOT + "/open", json={"bot": "main", "name": "desk"}, headers=headers)
    assert result.status_code == 200 and result.get_json()["open"]
    with engine.begin() as conn:
        conn.execute(setting.delete().filter_by(key=key))
    unavailable()
    with engine.connect() as conn:
        assert mail_names.writer(conn, "main") == "desk"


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
    assert call("GET", ROOT).get_json() == {"available": False, "reason": "not_offered", "avibe": None, "bots": []}
    assert call("POST", ROOT + "/open", payload={"bot": "main", "name": "desk"}).status_code == 409
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    assert call("GET", "/api/session").get_json()["letters"]
    assert call("GET", ROOT).get_json()["bots"] == [{"bot": "main", "open": False, "names": [], "sent_open": 0}]
    assert call("GET", ROOT + "/suggest?bot=main").get_json()["name"] != "main"
    events = []
    from core.runtime_work import RuntimeWorkLane, _EVENT_LANES
    from vibe import internal_client
    monkeypatch.setattr(internal_client, "publish_event_sync", lambda topic, data, **kw: events.append((topic, data)))
    wakes = []

    class Ring:
        def nudge(self, *, wake):
            wakes.append(wake)
            raise RuntimeError  # An unavailable wake must not change the committed answer.

    monkeypatch.setattr(ui_server.app, "mail_ring", Ring())

    def post(action, status=200, **kwargs):
        response = call("POST", ROOT + "/" + action, payload={"bot": "main", **kwargs})
        assert response.status_code == status, response.get_json()
        assert response.headers["Cache-Control"] == "private, no-store"
        return response.get_json()

    assert post("open", 409)["error"] == "changed"
    post("open", name="desk", note="first")
    (topic, data), = events
    assert topic == "mail.mailboxes.updated" and set(data) == {"_event_id"}
    assert _EVENT_LANES[topic] == (RuntimeWorkLane.MAIL_EXCHANGE, RuntimeWorkLane.MAIL_NOTICES)
    assert post("close", 409, name="desk")["error"] == "last_name"
    post("add", name="second")
    post("change", 409, name="second", new_name="desk", writes_from=True)
    assert len(events) == 2
    assert post("close", 409, name="desk")["error"] == "writes_from"
    post("change", name="second", writes_from=True, new_name="second-2")
    post("close", name="desk")
    closed = post("close")
    assert not closed["open"]
    assert {n["name"]: n["returns"] for n in closed["names"]} == {"desk": False, "second": False, "second-2": True}
    restored = post("open")
    assert [n["name"] for n in restored["names"] if not n["closed_at"]] == ["second-2"]
    again = post("add", name="desk")
    assert [n["name"] for n in again["names"] if n["writes_from"]] == ["second-2"]
    assert next(n for n in again["names"] if n["name"] == "desk")["note"] == "first"
    for entry in again["names"]:
        entry["used"] = 0
    assert call("GET", ROOT).get_json()["bots"] == [{**again, "sent_open": 0}]
    from core import mail
    import json

    label = mail.instance_label(config)
    with get_cached_sqlite_engine().connect() as conn:
        work = mail_lines.work
        lines = [json.loads(raw) for raw in conn.scalars(select(work.c.payload_json).filter_by(
            backend_origin="", local_instance_id="main", kind="notice").order_by(work.c.due_at))]
    assert lines == [f"You have a mailbox now: second-2@{label}.",
                     f'You have another address now: desk@{label} (note: "first").']
    post("add", 422, name="another", writes_from=1)
    post("close", 403, session_id="ses_main")
    assert call("GET", ROOT + "?session=ses_main").status_code == 403
    assert wakes == [True] * 7


def test_released_session_flag_needs_ownership_not_pairing(management_http, monkeypatch):
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = ""
    config.save()
    client = ui_server.app.test_client()
    assert client.get("/api/session").get_json()["letters"]
    assert client.get(ROOT).get_json() == {"available": False, "reason": "not_paired", "avibe": None, "bots": []}


def test_authorization_precedes_release_and_validation(management_http, monkeypatch):
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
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
    assert can_receive_workbench_event(direct, "mail.mailboxes.updated")
    with invocation_authority(owner), pytest.raises(InstanceAuthorizationError):
        mailboxes.authorize(owner, True, {})
    for local, headers in ((False, {}), (True, {"X-Vibe-Session-Id": "ses_main"})):
        with pytest.raises(InstanceAuthorizationError):
            mailboxes.authorize(owner, local, headers)


def test_owner_is_checked_before_parsing_the_body(management_http):
    client = ui_server.app.test_client()
    headers = {**csrf_headers(client), "Content-Type": "application/json"}
    for extra, status in (({"X-Vibe-Session-Id": "ses_main"}, 403), ({}, 400)):
        response = client.request("POST", ROOT + "/open", headers={**headers, **extra}, content=b"{")
        assert response.status_code == status
        assert response.headers["Cache-Control"] == "private, no-store"


def test_remote_organization_policy_wins_over_a_legacy_config(management_http, monkeypatch):
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_kind = ""
    for kind, error in (("personal", None), ("organization", "not_offered")):
        remote = AuthorizationContext(is_remote=True, instance_kind=kind, instance_role="owner", instance_id=cloud.instance_id)
        assert mailboxes.availability(remote, config) == error


@pytest.mark.parametrize("failure, code, status", [(FileNotFoundError, "not_paired", 409), (ValueError, "later", 503)])
def test_settings_require_a_readable_config(management_http, monkeypatch, failure, code, status):
    def fail(**kwargs):
        raise failure

    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    monkeypatch.setattr(V2Config, "load", fail)
    owner = instance_owner_context()
    assert mailboxes.request_mailbox(get_cached_sqlite_engine, owner, "list", {}) == (
        {"available": False, "reason": code, "avibe": None, "bots": []}, 200)
    assert mailboxes.request_mailbox(get_cached_sqlite_engine, owner, "open", {}) == ({"error": code}, status)


def test_newer_address_facts_replace_only_superseded_mailbox_lines(management_http):
    with BotService() as bots:
        bots.ensure_main_bot()
        with bots.engine.begin() as conn:
            def edit(verb, **options):
                mail_names.edit(conn, verb, {"bot": "main", **options}, label="home")

            edit("open", name="desk")
            edit("add", name="other")
            edit("add", name="notes", note="old")
            edit("change", name="notes", note='a"b\u202e')
            edit("close", name="notes")
            edit("add", name="notes")
            assert mail_lines.take(conn, "main") == "You have a mailbox now: desk@home."
            assert mail_lines.take(conn, "main") == "You have another address now: other@home."
            assert mail_lines.take(conn, "main") == r'You have another address now: notes@home (note: "a\"b\u202e").'
            assert not mail_lines.take(conn, "main")
            edit("close", name="other")
            mail_lines.enqueue(conn, "main", "fact")
            edit("close")
            assert mail_lines.take(conn, "main") == "fact"
            assert mail_lines.take(conn, "main") == mail_lines.CLOSED
            assert not mail_lines.take(conn, "main")


def test_quiet_columns_are_additive_do_not_scan_history_and_preserve_deadlines(tmp_path):
    path = tmp_path / "quiet.db"
    parent, revision = "20261225_0143", "20261225_0144"
    source = (Path(__file__).parents[1] / f"storage/alembic/versions/{revision}_mail_quiet.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        indexes = db.execute("PRAGMA index_list(mail_letters)").fetchall()
        db.execute("INSERT INTO mail_friends (backend_origin,local_instance_id,instance_id,label,seal_key,sign_key,"
                   "key_id,request,state) VALUES ('origin','one','two','peer','seal','sign','pair','request','friend')")
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT blocked_at FROM mail_friends").fetchall() == [(None,)]
        db.execute("UPDATE mail_friends SET blocked_at='then'")
        db.execute("INSERT INTO mail_friend_work VALUES ('id','','','quiet','id','now','later','{}')")
    command.downgrade(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        for table in (models.mail_friends, models.mail_letters):
            assert {row[1] for row in db.execute(f"PRAGMA table_info({table.name})")} == set(table.c.keys()) - {"stranger", "outside"}
        assert db.execute("PRAGMA index_list(mail_letters)").fetchall() == indexes
        assert db.execute("SELECT blocked_at FROM mail_friends").fetchall() == [("then",)]
        assert db.execute("SELECT due_at FROM mail_friend_work").fetchall() == [("later",)]
