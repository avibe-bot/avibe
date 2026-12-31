"""Mailbox ownership and the release gate. PERMISSIONS-013."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from time import monotonic
from types import SimpleNamespace

from alembic import command
import pytest
from sqlalchemy import func, select

from config.v2_config import V2Config
from core import mail_box, mail_lines, mail_names
from core.bots import BotError, BotService, bot_directory
from core.mail_relay import Failure, Relay, RelayError
from storage import migrations, models
from storage.db import create_sqlite_engine, get_cached_sqlite_engine
from storage.migration_policy import classify_migration_source, startup_migration_problem
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from storage.state_switches import enabled_switches
from tests.mail_relay_double import stopped
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import mailboxes, ui_server
from vibe.mail_custody import MailCustodyError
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


def test_the_name_it_goes_by_here_is_proposed_and_its_sounds_only_where_that_may_not_be(management_http):
    """On his Mac 运营官, whom everybody calls `coo`, was proposed as `yunyingguan`."""
    with BotService() as bots:
        bots.ensure_main_bot()
        bots.update_bot("main", display_name="歪比")
        for handle, display in (("coo", "运营官"), ("admin", "Ann"), ("webmaster", "Root")):
            bots.create_bot(display_name=display, handle=handle)
        with bots.engine.begin() as conn:
            assert [mail_names.suggest(conn, bot) for bot in ("coo", "main", "admin", "webmaster")] == ["coo", "waibi", "ann", "mail"]
            mail_names.edit(conn, "open", {"bot": "main", "name": "coo"})
            assert mail_names.suggest(conn, "coo") == "coo-2"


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


@pytest.fixture
def asked(monkeypatch):
    """avibe.bot, asked by the page before a mailbox opens. ``says``: None, or what comes instead of an answer. And the service, that registers the
    key while whoever has pressed waits: with his first nap, or after ``during``, or never. The clock goes by his naps."""
    seen = SimpleNamespace(times=0, says=None, naps=[], registers=True, during=None)

    def nap(seconds):
        seen.naps.append(seconds)
        if seen.during:
            seen.during()
        if seen.registers:
            with get_cached_sqlite_engine().begin() as conn:
                _registers(conn)

    monkeypatch.setattr(mailboxes, "sleep", nap)
    monkeypatch.setattr(mailboxes, "monotonic", lambda: sum(seen.naps))

    def get(relay):
        assert relay.deadline - monotonic() <= 5
        seen.times += 1
        if seen.says:
            raise seen.says

    monkeypatch.setattr(Relay, "get", get)
    return seen


def _personal():
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    with BotService() as bots:
        bots.ensure_main_bot()
    client = ui_server.app.test_client()
    return client, csrf_headers(client)


def test_everybody_may_open_a_mailbox_and_one_row_stops_letters_at_once(management_http, asked):
    client, headers = _personal()
    engine, setting = get_cached_sqlite_engine(), models.state_meta

    def unavailable():
        assert "letters" not in client.get("/api/session").get_json()
        assert client.get(ROOT).get_json() == {"available": False, "reason": "not_offered", "avibe": None, "bots": []}
        for action in ("open", "add", "change", "close"):
            response = client.request("POST", ROOT + "/" + action, json={"bot": "main", "name": "desk"}, headers=headers)
            assert response.status_code == 409 and response.get_json() == {"error": "not_offered"}

    def released():
        with engine.connect() as conn:
            return [f(conn) for f in (mail_names.letters_released, mail_names.strangers_released, mail_names.outside_released, mail_names.sending_released)]

    with engine.connect() as conn:
        assert not conn.scalar(select(setting.c.key).where(setting.c.key.like("letters.%")))
    assert released() == [True] * 4  # Whether ordinary mail goes out is avibe.bot's word beside it: tests/test_mail_sending.py.
    assert client.get("/api/session").get_json()["letters"]
    stopped(engine, "letters.preview")
    unavailable()
    assert not asked.times and released() == [False] * 4
    for anything in ("true", '{"enabled":true}', "0", "null", '"false"'):  # Also what an earlier version was switched on with.
        with engine.begin() as conn:
            conn.execute(setting.update().values(value_json=anything).filter_by(key="letters.preview"))
        assert released() == [True] * 4
    result = client.request("POST", ROOT + "/open", json={"bot": "main", "name": "desk"}, headers=headers)
    assert result.status_code == 200 and result.get_json()["open"] and asked.times == 1
    with engine.connect() as conn:
        assert mail_names.advertises_mail(conn, "main")
    stopped(engine, "letters.preview")
    unavailable()
    with engine.connect() as conn:
        assert mail_names.writer(conn, "main") == "desk" and not mail_names.advertises_mail(conn, "main")
    stopped(engine, "letters.strangers")
    assert released() == [True, False, False, False]
    stopped(engine, "letters.outside")
    assert released() == [True, True, False, False]


def _names():
    with get_cached_sqlite_engine().connect() as conn:
        return [tuple(row) for row in conn.execute(select(models.mail_names).order_by(models.mail_names.c.name))]


def _lines():
    with get_cached_sqlite_engine().connect() as conn:
        return [json.loads(line) for line in conn.scalars(select(models.mail_friend_work.c.payload_json).where(models.mail_friend_work.c.slot.startswith("mailbox:")))]


def _registers(conn):
    """What the running service writes when avibe.bot has the key."""
    from core.mail_exchange_work import binding_tag

    cloud = V2Config.load().remote_access.vibe_cloud
    made = dict(binding=binding_tag(cloud.backend_url.rstrip("/"), cloud.instance_id), withdraw=True, registered_label=mailboxes.instance_label(V2Config.load()))
    conn.execute(models.state_meta.delete().filter_by(key="mail.exchange"))
    conn.execute(models.state_meta.insert().values(key="mail.exchange", value_json=json.dumps(made), updated_at="now"))


def _forgets(conn):
    conn.execute(models.state_meta.delete().filter_by(key="mail.exchange"))


def _press(client, headers, action="open", **more):
    answer = client.request("POST", ROOT + "/" + action, json={"bot": "main", **more}, headers=headers)
    return answer.status_code, answer.get_json()


OPENED = "You have a mailbox now: desk@{}.avibe.email."


def _told():
    return OPENED.format(mailboxes.instance_label(V2Config.load()))


@pytest.mark.parametrize("why, waited", [("allow", True), ("no_key", True), ("later", True), ("pair_again", False), ("other_computer", False), (None, True)])
def test_an_opening_that_is_not_registered_never_was(management_http, asked, why, waited):
    """The owner, 12-29: an address that is shown and does not work contradicts itself."""
    client, headers = _personal()

    def service():
        if why:
            with get_cached_sqlite_engine().begin() as conn:
                mail_names.remember_waits(conn, why)

    asked.registers, asked.during = False, service
    assert _press(client, headers, name="desk") == (409, {"error": "not_registered", "why": why or "later"})
    assert (sum(asked.naps) >= mailboxes._WAIT) == waited and sum(asked.naps) < 21
    assert _names() == [] and _lines() == [] and not client.get(ROOT).get_json()["bots"][0]["open"]
    asked.registers, asked.during, asked.naps[:] = True, None, []  # The word of before does not end this try.
    assert _press(client, headers, name="desk")[0] == 200 and _lines() == [_told()]
    assert _press(client, headers, "close")[0] == 200
    with get_cached_sqlite_engine().begin() as conn:
        _forgets(conn)
    was, told = _names(), _lines()
    asked.registers = False
    assert _press(client, headers)[0] == 409 and _names() == was and _lines() == told and was[0][5]  # Closed as it was, to the day it can come back.


def test_a_name_that_was_anothers_goes_back_to_him(management_http, asked):
    client, headers = _personal()
    with BotService() as bots:
        bots.create_bot(display_name="Product", handle="product")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(models.mail_names.insert().values(name="desk", bot="product", note="his", writes_from=True, since="2026-01-01T00:00:00+00:00",
                                                       closed_at="2026-01-02T00:00:00+00:00", removed=False, generation="g"))
    was, asked.registers = _names(), False
    assert _press(client, headers, name="desk")[0] == 409 and _names() == was


def test_the_press_waits_until_it_is_registered_and_then_the_partner_is_told(management_http, asked):
    client, headers = _personal()

    def meanwhile():
        # From within the press, so not by the page itself, which is still busy with it.
        page, status = mailboxes.request_mailbox(get_cached_sqlite_engine, instance_owner_context(), "list", {})
        with get_cached_sqlite_engine().connect() as conn:
            shown = {}
            mail_box.describe(conn, shown, "main", own=True)
        assert _lines() == [] and status == 200 and page["registering"] and shown["letters"] == dict(open=False, addresses=[])

    asked.during = meanwhile
    status, answer = _press(client, headers, name="desk")
    assert status == 200 and answer["open"] and _lines() == [_told()] and len(asked.naps) == 1
    page = client.get(ROOT).get_json()
    assert not page["registering"] and "waits" not in page


def _service():
    """The running service, in a round in which avibe.bot had the key."""
    with get_cached_sqlite_engine().begin() as conn:
        _registers(conn)
        return mail_names.all_opened(conn)


@pytest.mark.parametrize("gone", ["the page was started anew", "it could not be looked up"])
def test_the_partner_is_told_also_where_nobody_waits_any_more(management_http, asked, monkeypatch, gone):
    client, headers = _personal()
    asked.registers = False
    with monkeypatch.context() as patch:
        patch.setattr(mailboxes, "_wait", lambda *a: (_ for _ in ()).throw(SystemExit if gone.startswith("the page") else RuntimeError))
        if gone.startswith("the page"):
            with pytest.raises(BaseException):
                _press(client, headers, name="desk")
        else:
            assert _press(client, headers, name="desk") == (503, {"error": "later"})
    assert _lines() == [] and client.get(ROOT).get_json()["registering"]  # Its card shows no address, and the service goes on.
    assert _service() and _lines() == [_told()] and not _service()
    assert _lines() == [_told()] and not client.get(ROOT).get_json()["registering"]


def test_a_second_window_goes_on_with_it_and_only_one_of_them_decides(management_http, asked):
    client, headers = _personal()
    asked.registers, inner = False, []

    def second():
        asked.during = None
        inner.append(mailboxes.request_mailbox(get_cached_sqlite_engine, instance_owner_context(), "open", {"bot": "main"}))

    asked.during = second
    # The second one fails and takes back what the first has begun: never does the first say that it is open.
    assert _press(client, headers, name="desk") == (409, {"error": "changed"})
    assert inner == [({"error": "not_registered", "why": "later"}, 409)] and _names() == [] and _lines() == []
    asked.during, asked.naps[:] = second, []

    def registered_for_the_second():
        asked.registers = True
        second()

    asked.during = registered_for_the_second
    assert _press(client, headers, name="desk")[0] == 200 and inner[1][1] == 200 and _lines() == [_told()]


def test_closed_and_opened_again_while_the_first_one_waits(management_http, asked):
    client, headers = _personal()
    asked.registers = False
    ask = lambda action, **more: mailboxes.request_mailbox(get_cached_sqlite_engine, instance_owner_context(), action, {"bot": "main", **more})  # noqa: E731

    def meanwhile():
        asked.during = None
        assert ask("close")[1] == 200 and _lines() == []  # Nobody hears of the end of what he never heard of.
        asked.registers = True
        assert ask("open")[1] == 200

    asked.during = meanwhile
    status, _ = _press(client, headers, name="desk")
    assert status == 200 and _lines() == [_told()] and not _names()[0][5]


@pytest.mark.parametrize("registered", [False, True])
def test_what_rc41_left_half_open_is_tried_again_or_closed(management_http, asked, registered):
    """Its partner was told of a mailbox by that version. If there is none after all, it is told that too, once."""
    client, headers = _personal()
    with get_cached_sqlite_engine().begin() as conn:
        mail_names.edit(conn, "open", {"bot": "main", "name": "desk"}, label="home")
    before, asked.registers = _names(), registered
    assert _press(client, headers)[0] == (200 if registered else 409)
    (name,), (was,) = _names(), before
    assert name[0] == "desk" and name[7] != was[7] and bool(name[5]) != registered  # Another generation: the exchange does not wait for its next try.
    assert _lines() == ["You have a mailbox now: desk@home." if registered else mail_lines.CLOSED]


def test_one_that_was_registered_is_never_closed_by_a_try(management_http, asked):
    """The Avibe has another name by now, and avibe.bot is not reached: that is no mailbox that never was."""
    client, headers = _personal()
    assert _press(client, headers, name="desk")[0] == 200
    with get_cached_sqlite_engine().begin() as conn:
        raw = json.loads(conn.scalar(select(models.state_meta.c.value_json).filter_by(key="mail.exchange")))
        conn.execute(models.state_meta.update().filter_by(key="mail.exchange").values(value_json=json.dumps(dict(raw, registered_label="another-name"))))
    was, asked.registers = _names(), False
    assert not client.get(ROOT).get_json()["registering"]  # Its address stays where it is.
    assert _press(client, headers) == (409, {"error": "changed"}) and _names() == was and _lines() == [_told()]


def test_a_second_partners_address_stands_nowhere_before_it_works_and_the_first_ones_stays(management_http, asked):
    """The Avibe has another name by now and avibe.bot is not reached: its key is known, and still this one is not open yet."""
    client, headers = _personal()
    with BotService() as bots:
        bots.create_bot(display_name="Product", handle="product")
    assert _press(client, headers, name="desk")[0] == 200
    with get_cached_sqlite_engine().begin() as conn:
        raw = json.loads(conn.scalar(select(models.state_meta.c.value_json).filter_by(key="mail.exchange")))
        conn.execute(models.state_meta.update().filter_by(key="mail.exchange").values(value_json=json.dumps(dict(raw, registered_label="another-name"))))
        mail_names.remember_waits(conn, "later")
        conn.execute(models.state_meta.update().filter_by(key=mail_names.WAITS).values(value_json='{"why": "later", "since": "2026-01-01"}'))
    asked.registers, seen = False, []

    def meanwhile():
        page, _ = mailboxes.request_mailbox(get_cached_sqlite_engine, instance_owner_context(), "list", {})
        with get_cached_sqlite_engine().connect() as conn:
            shown = [{}, {}]
            for each, bot in zip(shown, ("main", "product")):
                mail_box.describe(conn, each, bot, own=True)
        seen.append((page["waits"], page["registering"], [bot["bot"] for bot in page["bots"] if bot.get("registering")], [len(each["letters"]["addresses"]) for each in shown]))

    asked.during = meanwhile
    answer = client.request("POST", ROOT + "/open", json={"bot": "product", "name": "sales"}, headers=headers)
    assert answer.status_code == 409 and answer.get_json()["why"] == "later" and sum(asked.naps) >= mailboxes._WAIT  # The word of before does not end it.
    assert {json.dumps(each) for each in seen} == {json.dumps(("later", False, ["product"], [1, 0]))} and [name[0] for name in _names()] == ["desk"]


@pytest.mark.parametrize("left", ["main", "product"])
@pytest.mark.parametrize("half_open", [True, False], ids=["both left half open", "the first press of the other"])
def test_whichever_is_pressed_the_service_sees_it(management_http, asked, monkeypatch, left, half_open):
    client, headers = _personal()
    pressed = {"main": "product", "product": "main"}[left]
    with BotService() as bots:
        bots.create_bot(display_name="Product", handle="product")
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        for bot in (left, pressed) if half_open else (left,):
            mail_names.edit(conn, "open", {"bot": bot, "name": bot + "-desk"}, label="home")
        # The one left before is the one that the service looks at, whatever the other gets.
        conn.execute(mail_names.names.update().filter_by(bot=left).values(generation="0"))
        assert mail_names.open_generation(conn) == "0"
    seen = []

    def looks(engine, context, bot, token):
        with engine.connect() as conn:
            seen.append(mail_names.open_generation(conn))

    monkeypatch.setattr(mailboxes, "_wait", looks)
    body = {"bot": pressed} if half_open else {"bot": pressed, "name": pressed + "-desk"}
    assert client.request("POST", ROOT + "/open", json=body, headers=headers).status_code == 409
    assert len(seen) == 1 and seen[0] != "0"


def test_registered_at_the_last_moment_stays_open(management_http, asked, monkeypatch):
    client, headers = _personal()

    def late(engine, context, bot, token):
        with engine.begin() as conn:
            _registers(conn)

    monkeypatch.setattr(mailboxes, "_wait", late)
    assert _press(client, headers, name="desk")[0] == 200 and len(_names()) == len(_lines()) == 1


def test_the_page_says_what_is_in_the_way_after_a_minute(management_http, asked):
    client, headers = _personal()
    assert client.request("POST", ROOT + "/open", json={"bot": "main", "name": "desk"}, headers=headers).status_code == 200
    with get_cached_sqlite_engine().begin() as conn:
        assert mail_names.remember_waits(conn, "allow") and not mail_names.remember_waits(conn, "allow")
    assert "waits" not in client.get(ROOT).get_json()
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key=mail_names.WAITS).values(value_json='{"why": "allow", "since": "2026-01-01"}'))
    assert client.get(ROOT).get_json()["waits"] == "allow"


def test_nothing_opens_where_avibe_bot_carries_no_letters_for_this_avibe(management_http, asked):
    """Its address would lead nowhere, and its card would say for ever that it is being registered."""
    client, headers = _personal()

    def press(name="desk"):
        response = client.request("POST", ROOT + "/open", json={"bot": "main", "name": name}, headers=headers)
        return response.status_code, response.get_json().get("error")

    def there():
        with get_cached_sqlite_engine().connect() as conn:
            return conn.scalar(select(func.count()).select_from(models.mail_names)), conn.scalar(select(func.count()).select_from(models.mail_friend_work))

    asked.says = RelayError(Failure.ABSENT)
    assert press() == (409, "not_offered") and asked.times == 1 and there() == (0, 0)
    asked.says = None  # Taken onto the list meanwhile: the next press asks again.
    assert press() == (200, None) and asked.times == 2 and there()[0] == 1
    asked.says = RelayError(Failure.ABSENT)  # Off it again. A closed one stays closed.
    assert client.request("POST", ROOT + "/close", json={"bot": "main"}, headers=headers).status_code == 200
    assert press() == (409, "not_offered")
    with get_cached_sqlite_engine().connect() as conn:
        assert mail_names.open_generation(conn) is None


@pytest.mark.parametrize("says", [RelayError(each) for each in Failure if each != Failure.ABSENT] + [ValueError("no address of avibe.bot"), MailCustodyError()], ids=str)
def test_only_a_clear_no_keeps_a_mailbox_from_opening(management_http, asked, says):
    """Offline, busy, or another trouble that the exchange has its own words for: it opens as ever and is registered later."""
    client, headers = _personal()
    asked.says = says
    assert client.request("POST", ROOT + "/open", json={"bot": "main", "name": "desk"}, headers=headers).status_code == 200 and asked.times == 1


def test_an_organizations_avibe_gets_its_no_without_anybody_being_asked(management_http, asked):
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    assert client.get(ROOT).get_json()["reason"] == "not_offered"
    response = client.request("POST", ROOT + "/open", json={"bot": "main", "name": "desk"}, headers=headers)
    assert (response.status_code, response.get_json()) == (409, {"error": "not_offered"}) and not asked.times


def test_owner_mailbox_round_trip_and_rollback(management_http, monkeypatch, asked):
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    with BotService() as bots:
        bots.ensure_main_bot()
    client = ui_server.app.test_client()
    headers = csrf_headers(client)

    def call(method, path, *, payload=None):
        return client.request(method, path, json=payload, headers=headers)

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
    assert lines == [f"You have a mailbox now: second-2@{label}.avibe.email.",
                     f'You have another address now: desk@{label}.avibe.email (note: "first").']
    post("add", 422, name="another", writes_from=1)
    post("close", 403, session_id="ses_main")
    assert call("GET", ROOT + "?session=ses_main").status_code == 403
    assert wakes == [True] * 7


def test_released_session_flag_needs_ownership_not_pairing(management_http, monkeypatch):
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = ""
    config.remote_access.vibe_cloud.instance_kind = ""
    config.save()
    client = ui_server.app.test_client()
    assert client.get("/api/session").get_json()["letters"]
    assert client.get(ROOT).get_json() == {"available": False, "reason": "not_paired", "avibe": None, "bots": []}


def test_authorization_precedes_release_and_validation(management_http, monkeypatch):
    for role, source in (("viewer", None), ("owner", "organization_group")):
        call = management_http(role, access_source=source)
        assert not call("GET", "/api/session").get_json().get("letters")
        assert call("GET", ROOT).status_code == call("GET", ROOT + "/suggest?bot=main").status_code == 403
        for verb in ("open", "close", "change", "add"):
            assert call("POST", ROOT + "/" + verb, payload={}).status_code == 403
    for role in ("owner", "member"):
        call = management_http(role)
        assert not call("GET", ROOT).get_json()["available"]  # Organization.
        assert call("POST", ROOT + "/open", payload={}).status_code == 409
    owner = instance_owner_context()
    direct = AuthorizationContext(is_remote=True, instance_role="owner", instance_access_source="owner",
                                  instance_id="not-current", subject="subject")
    with pytest.raises(InstanceAuthorizationError):
        mailboxes.availability(direct, V2Config.load())
    assert not can_receive_workbench_event(direct, "mail.mailboxes.updated")
    personal_cfg = V2Config.load()
    personal_cfg.remote_access.vibe_cloud.instance_kind = "personal"
    personal_cfg.save()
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
            assert {row[1] for row in db.execute(f"PRAGMA table_info({table.name})")} == set(table.c.keys()) - {"stranger", "outside", "enclosed"}
        assert db.execute("PRAGMA index_list(mail_letters)").fetchall() == indexes
        assert db.execute("SELECT blocked_at FROM mail_friends").fetchall() == [("then",)]
        assert db.execute("SELECT due_at FROM mail_friend_work").fetchall() == [("later",)]


def test_whoever_waits_for_an_opening_holds_no_thread_of_the_other_pages(management_http, asked, monkeypatch):
    """On a small computer they share six (the gate deputy, 12-29)."""
    import threading

    client, headers = _personal()
    waits = []
    monkeypatch.setattr(mailboxes, "_wait", lambda *args: waits.append(threading.current_thread().name))
    assert _press(client, headers, name="desk")[0] == 409
    assert len(waits) == 1 and waits[0].startswith("mailbox-opening")
