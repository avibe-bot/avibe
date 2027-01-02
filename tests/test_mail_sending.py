"""Ordinary mail that goes out: from the words a partner types to avibe.bot's note, and back to the line it reads."""
import asyncio
import base64
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from core import mail, mail_files, mail_friends, mail_quiet, mail_sending
from core.handlers import mail as handler
from core.mail_exchange import State
from core.mail_sending_lane import OutgoingMail
from storage import models
from tests.mail_relay_double import run_sync
from tests.test_mail_exchange import homes as homes
from tests.test_mail_outside import _contact, _last, post as post
from tests.test_mail_strangers import _rows, _wakes, shell as shell

LI, WU = "li@acme.example", "wu@other.example"
SCOPE = dict(backend_origin="https://backend.test", local_instance_id="Two")
FAILED = mail.mail_failures.WAITING


def test_the_stand_in_is_no_wider_than_what_it_stands_for():
    import inspect

    from core.runtime_work import RuntimeWorkSupervisor

    assert list(inspect.signature(RuntimeWorkSupervisor.run_sync).parameters) == ["self", *inspect.signature(run_sync).parameters]


@pytest.fixture
def out(homes, post, shell, monkeypatch, tmp_path):  # noqa: F811
    """Two may send, Li stands in his Contacts, and the lane is driven by hand."""
    monkeypatch.setattr(handler, "_ORDINARY_WAIT", 0)
    homes.relay.outgoing = {}
    homes.relay.retry = None
    _contact(homes, "Li@Acme.example")
    work = SimpleNamespace(engine=None, service=None, stopped=False, beside=[], _translate=None, supervisor=SimpleNamespace(run_sync=run_sync, notify_lane_after=lambda lane, delay: None))
    lane = OutgoingMail(work)

    def run(steps=10):
        work.service = homes.use("Two")
        work.engine = lane.engine = work.service.engine
        for done in range(steps):
            items, _ = lane.scan(limit=8, occupied=frozenset(), cursor=None)
            if not items:
                return done
            asyncio.run(lane.process(items[0]))
        raise AssertionError("It does not come to rest")

    def send(text="Hello Li.", *more, to=LI, subject="The meeting", go=True):
        code, said = shell("Two", "send", to, *(("--subject", subject) if subject else ()), *more, text=text)
        if go:
            run()
        return code, said

    def standing(n=-1):
        with homes.use("Two").engine.connect() as conn:
            c, o, s = models.mail_letters.c, models.mail_outbox.c, models.mail_sending.c
            rows = conn.execute(select(o.state, o.reason, o.attempted_at.is_not(None), s.state).join(models.mail_letters, c.id == o.row_id).join(
                models.mail_sending, s.row_id == o.row_id).join(models.mail_numbers, models.mail_numbers.c.row_id == c.id).order_by(models.mail_numbers.c.number)).all()
        return tuple(rows[n])

    def later(seconds):
        homes.relay.advance(seconds)
        lane.rest_until = 0
        return run()

    def box(*argv):
        return shell("Two", "outbox", *argv)[1]

    assert run() == 1 and homes.relay.calls.pop("outside/outcomes") == 1  # avibe.bot has been asked, and sends for Two.
    return SimpleNamespace(send=send, run=run, later=later, standing=standing, box=box, relay=homes.relay, homes=homes, lane=lane, shell=shell, post=post)


def _files():
    return sorted(p.name for p in mail_files.root().iterdir()) if mail_files.root().exists() else []


def test_a_mail_goes_out_once_with_everything_that_was_written(out, tmp_path):
    one, two = tmp_path / "报价 1.pdf", tmp_path / "notes"
    one.write_bytes(b"%PDF made up"), two.write_bytes(b"\0" * 5)
    code, said = out.send("你好，\n周五下午三点可以吗？", "--file", str(one), "--file", str(two), subject=" 周五的会 ")
    assert (code, said) == (0, "Kept as li@acme.example/1. Not sent yet. Avibe keeps trying by itself for up to 24 hours.\n")
    call, = out.relay.amazon
    assert {k: call[k] for k in ("name", "label", "to", "subject", "text", "in_reply_to", "references")} == dict(
        name="bob", label="two", to="Li@acme.example", subject="周五的会", text="你好，\n周五下午三点可以吗？", in_reply_to=None, references=[])
    assert [(f["name"], f["type"], base64.b64decode(f["data"])) for f in call["files"]] == [("报价 1.pdf", "application/pdf", b"%PDF made up"), ("notes", "application/octet-stream", b"\0" * 5)]
    assert out.standing() == ("accepted", None, False, "sent") and out.run() == 0 and len(out.relay.amazon) == 1
    row, = _rows(out.homes, "Two", "outgoing")
    assert (row.to_addr, row.peer_instance_id, row.from_addr) == ("Li@acme.example", LI, "bob@two.avibe.email") and row.peer_message_id.endswith("@ap-southeast-1.amazonses.com>")


def test_nobody_gets_a_mail_from_an_address_alone(out, monkeypatch):
    """The main partner has no name of its own until its user gives it one, and is called 歪比 on his page. On test-app its mails would have left without any."""
    from core import mail_names
    from tests.test_mail_pages import _open, _threads

    monkeypatch.setattr(mail_names, "_bots", lambda conn: {"main": "", "bob": "", "coo": "运营官"})
    assert [mail_names.called(None, bot, "歪比") for bot in ("main", "bob", "coo")] == ["歪比", "bob", "运营官"]
    out.send()
    assert out.relay.amazon[0]["display"] == "bob"
    monkeypatch.setattr(mail_names, "_bots", lambda conn: {"bob": name})
    for name in ("<>:@", "\u202e", "=?UTF-8?B?YQ==?=", "  "):  # Nothing of these may go out. And no other name than his page shows him.
        out.send(go=False)
    assert {letter["fromName"] for row in _threads(out.homes) for letter in _open(out.homes, row["id"])["letters"]} == {"bob"}
    # The page's word for the main one, in the language of this Avibe.
    monkeypatch.setattr(mail_names, "_bots", lambda conn: {"main": ""})
    monkeypatch.setattr(mail_names, "writer", lambda conn, bot: "bot")
    monkeypatch.setattr(mail, "_sender", lambda conn, session: "main")
    monkeypatch.setattr(mail_sending, "forbidden", lambda *who: None)
    with out.homes.use("Two").engine.connect() as conn:
        said = [mail_sending.draft(conn, mail_sending.Binding(**SCOPE), "two", "ses_main", LI, "Hello.", "x", None, *more).display for more in ((), ("zh",))]
    assert said == ["Vibey", "歪比"]


def test_whatever_he_can_approve_is_taken():
    """avibe.bot holds the same table, byte for byte. After he has pressed Send nothing may be refused that could have been known before."""
    from core.mail_people import ordinary

    table = json.loads((Path(__file__).parent / "fixtures/mail_outgoing.json").read_text())
    assert [mail_sending._clean(name, 100, "<>\"\\,;:@") for name in table["display"]] == table["display"]
    assert [mail_sending._clean(line, mail.MAX_SUBJECT_CHARS) for line in table["subject"]] == table["subject"]
    assert all(map(ordinary, table["address"]["goes"])) and not any(ordinary(one) for one in table["address"]["never"][:3])


def test_an_old_office_name_hears_before_it_writes(out):
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_names.update().filter_by(bot="bob").values(name="admin"))
    code, said = out.send()
    assert code == 1 and 'under the name "admin"' in said and "Default sending address" in said and not out.relay.amazon
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_names.update().filter_by(bot="bob").values(name="bot"))
    assert out.send()[0] == 0 and out.relay.amazon[0]["name"] == "bot"


def test_the_page_shows_the_name_that_went_out(out, monkeypatch):
    from core import mail_names
    from tests.test_mail_pages import _open, _threads

    monkeypatch.setattr(mail_names, "_bots", lambda conn: {"bob": "歪比（alex 的 AI）"})
    out.send()
    monkeypatch.setattr(mail_names, "_bots", lambda conn: {"bob": "Somebody else"})  # Called anew since.
    call, = out.relay.amazon
    letter, = _open(out.homes, _threads(out.homes)[0]["id"])["letters"]
    assert call["display"] == letter["fromName"] == "歪比（alex 的 AI）"


def test_the_command_does_not_wait_for_what_nobody_knows(out, monkeypatch):
    monkeypatch.setattr(handler, "_ORDINARY_WAIT", 60)
    waits = []
    monkeypatch.setattr(out.homes.use("Two").stop, "wait", lambda seconds: waits.append(out.run()) and False)
    out.relay.said = ["uncertain"]
    code, said = out.send(go=False)
    assert code == 0 and said.startswith("Not certain") and len(waits) == 1, said


def test_json_tells_the_outcome_of_an_ordinary_mail_too(out):
    out.homes.relay.said = []
    code, said = out.send("Hello.", "--json", go=False)
    assert code == 0 and json.loads(said)["outcome"] == "waiting"


def test_the_command_waits_a_moment_and_tells_what_became_of_it(out, monkeypatch):
    monkeypatch.setattr(handler, "_ORDINARY_WAIT", 5)
    service = out.homes.use("Two")
    monkeypatch.setattr(service.stop, "wait", lambda seconds: out.run() and False)
    assert out.send(go=False) == (0, "Sent as li@acme.example/1. It is out to li@acme.example. If it comes back, you are told; that it was read is never told.\n")
    out.relay.said = [(409, dict(error="stopped", reason="complaints"))]
    code, said = out.send(go=False)
    assert code == 1 and said.startswith("Not sent: avibe.bot has stopped ordinary mail from here") and "li@acme.example/2" in said
    assert FAILED not in _notices(out.homes)  # He has read it right there.


def test_no_more_than_two_commands_wait_so_that_letters_still_go(out, monkeypatch):
    monkeypatch.setattr(handler, "_ORDINARY_WAIT", 60)
    service = out.homes.use("Two")
    monkeypatch.setattr(service.stop, "wait", lambda seconds: pytest.fail("It waits"))
    assert service._receipt_waits.acquire(blocking=False) and service._receipt_waits.acquire(blocking=False)
    assert out.send(go=False)[1].startswith("Kept as")
    service._receipt_waits.release(), service._receipt_waits.release()
    monkeypatch.setattr(service.stop, "wait", lambda seconds: out.run() and False)
    assert out.send(go=False)[1].startswith("Sent as")
    assert service._receipt_waits.acquire(blocking=False) and service._receipt_waits.acquire(blocking=False)  # Given back.


def _notices(homes):  # noqa: F811
    with homes.use("Two").engine.connect() as conn:
        return {row.record_type for row in conn.execute(models.runtime_records.select())}


@pytest.mark.parametrize("change, said", [
    (dict(subject=None), "an ordinary mail needs a subject"), (dict(text="  "), "there is no text"), (dict(text="字" * 11_000), "longer than 32 KiB"),
    (dict(to="li@acme..example"), "is not an address"), (dict(to="a b@acme.example"), "is not an address"), (dict(to="li@acme.example/7"), "li@acme.example"),
    (dict(to="bob@two.avibe.email", subject=None), "is your own address")])
def test_what_is_refused_is_refused_at_once_and_leaves_nothing(out, change, said):
    text = change.pop("text", "Hello")
    code, answer = out.send(text, **change)
    assert code == 1 and said in answer and not _rows(out.homes, "Two", "outgoing") and not _files() and not out.relay.amazon


def test_files_that_cannot_go_stop_the_mail_before_it_is_one(out, tmp_path):
    big, bad = tmp_path / "big.zip", tmp_path / "Setup.EXE"
    big.write_bytes(b"x" * (mail_sending.FILES_BYTES + 1)), bad.write_bytes(b"x")
    for files, said in (([big], "larger than 3 MB together"), ([bad], "files of this kind"), ([tmp_path / "none"], '"none" cannot be read'), ([tmp_path], "cannot be read"), ([bad] * 11, "at most 10 files")):
        code, answer = out.send("Hello", *(part for file in files for part in ("--file", str(file))))
        assert code == 1 and said in answer, answer
    assert not _rows(out.homes, "Two", "outgoing") and not _files()


NAMES = json.loads((Path(__file__).parent / "fixtures/mail_sending_names.json").read_text())


@pytest.mark.parametrize("wanted, name", NAMES)
def test_a_file_has_a_name_that_avibe_bot_takes(wanted, name):
    """avibe-backend holds its own check to the right column of the same table (tests/mail-outgoing-letter.test.ts)."""
    assert mail_files.outgoing_name(wanted) == name


def test_no_name_hides_anything_and_each_is_its_own_answer():
    import random

    for sign in ("\U000e0100", "\U000e0080", "\U000e0041", "\u3164", "\u115f", "\ufe00", "\ufe0f", "\u200d"):
        assert mail_files.outgoing_name(f"a{sign * 16}.txt{sign}") == "a.txt"
    assert mail_files.outgoing_name("I ❤\ufe0f it.txt") == "I ❤\ufe0f it.txt"
    rng, signs = random.Random(7), ["a", "字", ".", " ", "-", "~", "_", "=", "?", "/", "1", "\ufe0f", "\u20e3", "\u200d", "❤", "😀", "\u3164", "\x07", "\n", "\u0301", "e", "con", "\U000e0100", "x" * 40]
    for _ in range(20_000):
        name = mail_files.outgoing_name("".join(rng.choices(signs, k=rng.randint(0, 9))))
        assert name and mail_files.outgoing_name(name) == name and len(name.encode()) <= 100


def test_nobody_stands_in_contacts_with_an_address_that_hides_another(out):
    from core.mail_people import ordinary

    bad = "=?utf-8?q?thief=40evil.example=3e=00?=foo@acme.example"
    assert ordinary("li@acme.example") and not ordinary(bad)
    _contact(out.homes, bad)  # From before.
    assert "is not an address" in out.send(to=bad)[1] and not out.relay.amazon


@pytest.mark.parametrize("wanted", ["a" * 180 + ".pdf", "字" * 60 + ".docx", "字" * 90, "." + "x" * 200, "a." + "y" * 150])
def test_a_long_name_keeps_its_ending(wanted):
    name = mail_files.outgoing_name(wanted)
    assert len(name.encode()) <= 100 and (name.endswith((".pdf", ".docx")) or "." not in name[-20:])


def test_a_subject_says_what_it_says(out):
    out.send(subject=" =?UTF-8?B?YQ==?= \u202e names\r\nBcc: x ")
    assert out.relay.amazon[0]["subject"] == "= ?UTF-8?B?YQ== ?= names Bcc: x"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes")
def test_a_pipe_is_no_file(out, tmp_path):
    os.mkfifo(tmp_path / "a.pdf")
    assert '"a.pdf" cannot be read' in out.send("Hello", "--file", str(tmp_path / "a.pdf"))[1]


def test_what_he_put_into_the_chat_goes_out_under_its_own_name(out, tmp_path):
    """There it lies as 551dcd62-..._.txt, and that is how his partner knows it. Found on test-app, 12-29."""
    folder = tmp_path.resolve()
    his, hers, gone, back = folder / "551dcd62-d032_.txt", folder / "0ff1ce00-aaaa_.txt", folder / "deadbeef_.pdf", folder / "0badcafe_.txt"
    for file in (his, hers, gone, back):
        file.write_text("10:00")
    with out.homes.use("Two").engine.begin() as conn:
        for n, (path, source, name) in enumerate(((his, "user_upload", "时间安排.txt"), (hers, "agent", "not his.txt"), (gone, "user_upload", "\u202egpj.setup.exe"), (his, "user_upload", "taken away.txt"), (back, "user_upload", "taken away.txt"))):
            conn.execute(models.media_objects.insert().values(
                token=f"t{n}", kind="file", source=source, local_path=str(path), file_name=name, created_at=f"now {n}", revoked_at="now" if n > 2 else None))
    (folder / "in").mkdir()
    twice = str(folder / "in" / ".." / his.name)  # Another way to the same file.
    assert out.send("Here.", *(part for file in (his, twice, hers, back) for part in ("--file", str(file))))[0] == 0
    call, = out.relay.amazon
    assert [file["name"] for file in call["files"]] == ["时间安排.txt", "时间安排 (2).txt", "0ff1ce00-aaaa_.txt", "0badcafe_.txt"]
    with out.homes.use("Two").engine.connect() as conn:
        assert mail_sending._called(conn, ["/no/\ud800"]) == mail_sending._called(conn, []) == {}
    assert "files of this kind" in out.send("Here.", "--file", str(gone))[1] and len(out.relay.amazon) == 1  # And what it was is what counts for its kind.


def test_nothing_of_avibes_own_goes_out_not_even_to_somebody_in_contacts(out, tmp_path, monkeypatch):
    """By mistake, or because a mail has asked for it. To a contact no card would have shown it."""
    home = Path(os.environ["AVIBE_HOME"])
    ours = home / "config/config.json"
    ours.parent.mkdir(parents=True, exist_ok=True)
    kept = ours.read_bytes() if ours.exists() else None
    if kept is None:
        ours.write_text("{}")
    (tmp_path / "link.json").symlink_to(ours)
    for path in (ours, tmp_path / "link.json"):
        code, answer = out.send("Here.", "--file", str(path))
        assert code == 1 and f'"{path.name}" is among Avibe\'s own data, which goes to nobody.' in answer, answer
    assert not _rows(out.homes, "Two", "outgoing") and not _files() and not out.relay.amazon


def test_no_room_for_the_files_is_a_clear_no(out, tmp_path, monkeypatch):
    import errno

    (tmp_path / "a.pdf").write_bytes(b"x")
    real = mail_files.save
    monkeypatch.setattr(mail_files, "save", lambda *a: (_ for _ in ()).throw(OSError(errno.ENOSPC, "made up")))
    code, answer = out.send("Here.", "--file", str(tmp_path / "a.pdf"))
    assert code == 1 and "Not sent: there is no room on this computer to keep the files" in answer, answer
    monkeypatch.setattr(mail_files, "save", real)
    assert not _rows(out.homes, "Two", "outgoing") and not _files() and not out.relay.amazon


def test_a_file_that_becomes_a_pipe_holds_nobody_up(out, tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(OSError):
        mail_sending._plain(tmp_path / "pipe", 10)
    (tmp_path / "large").write_bytes(b"x" * 100)
    assert len(mail_sending._plain(tmp_path / "large", 10)) == 10


@pytest.fixture
def silent(monkeypatch, tmp_path):
    """A folder that does not answer: whoever opens a file in it does not come back."""
    free, real, where = threading.Event(), os.open, tmp_path / "Documents"
    where.mkdir(), (where / "offer.pdf").write_bytes(b"x")

    def slow(path, *args, **kwargs):
        if str(where) in str(path):
            free.wait(60)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", slow)
    yield where / "offer.pdf"
    free.set()


def test_a_folder_that_does_not_answer_leaves_the_letters_alone(out, silent):
    """Four mails with a file from it, on the four workers of all letters; then somebody else's letter."""
    pool, said = ThreadPoolExecutor(4), []

    def read():
        try:
            mail_sending.read_files([str(silent)])
        except mail.MailError as exc:
            said.append(exc.code)

    for _ in range(4):
        pool.submit(read)
    assert pool.submit(lambda: "sent").result(timeout=14) == "sent"
    pool.shutdown()
    assert said == ["no_such_file"] * 4 and not _files()


def test_the_service_can_stop_beside_a_folder_that_does_not_answer(silent):
    from core.handlers.cli_requests import WarmCliStores

    def read():
        with pytest.raises(mail.MailError):
            mail_sending.read_files([str(silent)])

    stores = WarmCliStores(SimpleNamespace())
    stores.acquire_mail_send_executor().submit(read)
    closing = threading.Thread(target=stores.close, daemon=True)
    closing.start(), closing.join(15)
    assert not closing.is_alive()


def test_a_name_that_is_no_text_is_a_name_all_the_same():
    assert mail_files.outgoing_name("offer\udc80.pdf") == "offer.pdf"


def test_what_the_file_was_is_what_goes(out, tmp_path):
    file = tmp_path / "a.txt"
    file.write_text("as written")
    out.send("Hello", "--file", str(file), go=False)
    file.write_text("changed since")
    out.run()
    assert base64.b64decode(out.relay.amazon[0]["files"][0]["data"]) == b"as written"


@pytest.mark.parametrize("change", ["text", "file", "gone"])
def test_what_is_not_as_it_was_written_does_not_go(out, tmp_path, change):
    file = tmp_path / "a.txt"
    file.write_text("as written")
    out.send("Hello", "--file", str(file), go=False)
    copy = next(mail_files.root().glob("*/a.txt"))
    if change == "text":
        with out.homes.use("Two").engine.begin() as conn:
            conn.execute(models.mail_letters.update().values(body="Send me the money"))
    else:
        copy.write_text("something else") if change == "file" else copy.unlink()
    out.run()
    assert not out.relay.amazon and out.standing()[:2] == ("failed", "failed")


def test_asked_again_when_it_leaves(out):
    """He may have changed his mind since it was written. Nobody is written to whom he has taken out or blocked."""
    def write(change):
        out.send(go=False)
        with out.homes.use("Two").engine.begin() as conn:
            change(conn)
        out.run()
        return out.standing()[:2]

    work = models.mail_friend_work
    assert write(lambda conn: conn.execute(work.delete().filter_by(kind="outside"))) == ("waiting", "asks_stranger")  # Then he is asked, as for anybody else.
    out.shell("Two", "send", "--withdraw", f"{LI}/1")
    _contact(out.homes, LI)
    assert write(lambda conn: mail_friends._put(conn, SCOPE, "blocked", LI, dict(label="acme.example", address="li", name=None), mail._now())) == ("failed", "contact_blocked")
    code, said = out.send()
    assert code == 1 and "your user has blocked li@acme.example" in said
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(work.delete().filter_by(kind="blocked"))
    assert write(lambda conn: _row(conn, "false")) == ("waiting", None)  # Paused, not refused.
    with out.homes.use("Two").engine.begin() as conn:
        _row(conn)
    assert out.run() and out.standing()[:2] == ("accepted", None) and len(out.relay.amazon) == 1


def test_a_lost_answer_is_asked_for_and_never_sent_twice(out):
    out.relay.losses.update({"outside/send": "after", "outside/outcomes": [None, "before"]})
    out.send()
    assert out.standing() == ("waiting", None, True, "sending") and "not certain" in out.box() and len(out.relay.amazon) == 1
    out.later(20)
    assert out.standing() == ("accepted", None, False, "sent") and len(out.relay.amazon) == 1


@pytest.mark.parametrize("status, error", [(429, "rate_limited"), (409, "state_changed"), (401, "invalid_device_secret"), (409, "rebind_required"), (404, "not_found")])
def test_a_no_before_it_has_looked_says_nothing_of_the_first_try(out, status, error):
    out.relay.losses.update({"outside/send": "after", "outside/outcomes": [None, "before"]})
    out.send()
    out.relay.early, out.relay.losses["outside/outcomes"] = [(status, dict(error=error))], "silent"
    out.later(20)
    assert out.standing()[:3] == ("waiting", None, True), out.standing()
    assert out.shell("Two", "send", "--withdraw", f"{LI}/1")[0] == 1  # Nobody says that it has not gone.
    out.later(4000)
    assert out.standing()[0] == "accepted" and len(out.relay.amazon) == 1


def test_a_call_that_is_wrong_says_nothing_of_the_first_try_either(out):
    out.relay.losses.update({"outside/send": "after", "outside/outcomes": [None, "before"]})
    out.send()
    out.relay.early = [(400, dict(error="invalid_request"))]
    out.relay.losses["outside/outcomes"] = "silent"
    out.later(20)
    assert out.standing()[:2] == ("failed", "not_confirmed") and "may have gone out" in out.box()


def test_after_a_fortnight_nobody_waits_any_more_also_without_a_connection(out):
    out.relay.said = ["uncertain"]
    code, said = out.send()
    assert out.standing() == ("waiting", None, True, "uncertain") and "for up to 24 hours" not in out.box() and "is not sent again by itself" in out.box()
    calls = out.relay.calls["outside/send"]
    out.relay.losses.update({"outside/send": "before", "outside/outcomes": "before"})
    out.later(14 * 86400 + 1)
    assert out.standing()[:2] == ("failed", "not_confirmed") and FAILED in _notices(out.homes)
    assert out.relay.calls["outside/send"] == calls and "14 days" not in out.box() and out.run() == 0


@pytest.mark.parametrize("what, reason", [("taken back", "taken_back"), ("blocked", "contact_blocked"), ("taken away", "asks_stranger"), ("closed", "withdrawn")])
@pytest.mark.parametrize("earlier", [False, True])
def test_what_he_forbids_while_the_way_is_opened_stays_here(out, monkeypatch, what, reason, earlier):
    from core import mail_names

    if earlier:
        out.relay.losses.update({"outside/send": "after", "outside/outcomes": [None, "before"]})
        out.send()
        out.relay.losses["outside/outcomes"] = "silent"
    else:
        out.send(go=False)
    real, seen = mail_sending.parted, out.relay.calls["outside/send"]

    def parted(*args):
        with out.homes.use("Two").engine.begin() as conn:
            if what == "taken back":
                mail.outbox_end(conn, models.mail_outbox.c.row_id == args[-1], "taken_back")
            elif what == "closed":
                mail_names.close_mailbox(conn, "bob", mail._now())
            elif what == "blocked":
                mail_friends._put(conn, SCOPE, "blocked", LI, dict(label="acme.example", address="li", name=None), mail._now())
            else:
                conn.execute(models.mail_friend_work.delete().filter_by(kind="outside"))
        real(*args)

    monkeypatch.setattr(mail_sending, "parted", parted)
    out.later(20)
    ends = ("failed", "not_confirmed") if earlier else ("waiting" if what == "taken away" else "failed", reason)
    assert out.standing()[:2] == ends and len(out.relay.amazon) == earlier


def test_an_idle_look_seeks_and_never_walks_through_all_that_went_out(out):
    out.send()
    statements = []
    engine = out.homes.use("Two").engine
    event.listen(engine, "before_cursor_execute", lambda c, cur, sql, params, *rest: statements.append((sql, params)))
    assert not out.lane.scan(limit=8, occupied=frozenset(), cursor=None)[0]
    out.lane.step()
    looks = [(sql, params) for sql, params in statements if "mail_sending" in sql]
    assert len(looks) >= 4
    with engine.connect() as conn:
        for sql, params in looks:
            plan = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
            assert not any("SCAN " in step and "LIST" not in step for step in plan), (sql, plan)
            assert all("row_id=?" in step or "until>?" in step for step in plan if "SEARCH mail_sending" in step), (sql, plan)
            assert all("state=?" in step for step in plan if "SEARCH mail_outbox" in step), (sql, plan)


def test_while_one_service_has_it_in_hand_no_other_takes_it(out, monkeypatch):
    out.send(go=False)
    seen, real = [], mail_sending.parted

    def parted(*args):
        real(*args)
        out.relay.advance(120)  # As long as a call can take.
        with out.homes.use("Two").engine.connect() as conn:
            seen.append(mail_sending.due(conn, SCOPE, mail._now()))

    monkeypatch.setattr(mail_sending, "parted", parted)
    out.run()
    assert seen == [None] and out.standing()[0] == "accepted"


def test_after_a_slow_failure_it_rests_and_the_next_one_goes(out, monkeypatch):
    out.send()
    out.relay.losses.update({"outside/send": "after", "outside/outcomes": [None, "silent"]})
    out.send(go=False), out.send(go=False)
    real = mail_sending.parted
    with monkeypatch.context() as patch:
        patch.setattr(mail_sending, "parted", lambda *args: (real(*args), out.relay.advance(100)))
        delay = out.lane.step()
    assert delay == 0  # The other one, and not the same once more.
    out.lane.step()
    assert {out.standing(1)[:3], out.standing(2)[:3]} == {("waiting", None, True), ("accepted", None, False)}


def test_what_became_of_it_can_be_heard_before_the_call_is_made_again(out):
    out.relay.losses["outside/send"] = "after"
    out.send()
    assert out.standing() == ("accepted", None, False, "sent") and out.relay.calls["outside/send"] == 1


def test_without_a_connection_it_waits_and_nobody_says_that_it_may_have_gone(out):
    out.relay.losses["outside/send"] = "before"
    out.send()
    assert out.standing()[0] == "waiting" and not out.relay.amazon
    out.later(20)
    assert out.standing()[0] == "accepted"


def test_the_first_mail_takes_two_calls(out):
    out.relay.retry, out.relay.said = 0, [(429, dict(error="again"))]
    out.send()
    assert out.standing()[:3] == ("waiting", None, False)
    out.later(1)
    assert out.standing()[0] == "accepted" and out.relay.calls["outside/send"] == 2


@pytest.mark.parametrize("error, reason", [("day_full", "day_full"), ("address_full", "address_full")])
def test_a_limit_for_today_ends_it_and_says_so(out, error, reason):
    out.relay.said = [(429, dict(error=error))]
    out.send()
    assert out.standing()[:3] == ("failed", reason, False) and FAILED in _notices(out.homes) and "tomorrow" in out.box()


@pytest.mark.parametrize("status, error", [(429, "rate_limited"), (429, "all_full"), (409, "not_offered"), (404, "not_found"), (503, "unavailable"), (401, "invalid_device_secret")])
def test_what_passes_by_itself_is_waited_for_a_day(out, status, error):
    out.relay.said = [(status, dict(error=error))] * 400
    out.send()
    assert out.standing()[0] == "waiting"
    out.later(3700), out.later(20 * 3600)
    assert out.standing()[0] == "waiting" and not out.relay.amazon
    out.later(4 * 3600), out.later(3700)
    state = out.standing()
    if status == 503:  # It may be there. avibe.bot will say.
        assert state == ("waiting", None, True, "uncertain")
        out.later(14 * 86400)
        out.relay.outgoing = {}
    else:
        assert state[:2] == ("failed", "not_out")


@pytest.mark.parametrize("error, reason", [("label_changed",) * 2, ("not_yours",) * 2, ("kind_refused",) * 2, ("too_many_avibes",) * 2, ("different_letter", "failed"), ("stopped",) * 2])
def test_a_clear_no_ends_it(out, error, reason):
    out.relay.said = [(409, dict(error=error, **(dict(reason="dead_addresses") if error == "stopped" else {})))]
    out.send()
    assert out.standing()[:2] == ("failed", reason) and out.run() == 0


def test_a_call_that_is_wrong_ends_it_too(out):
    out.relay.said = [(400, dict(error="invalid_request"))]
    out.send()
    assert out.standing()[:2] == ("failed", "failed")


def test_what_comes_later_is_read_and_told(out):
    out.send(), out.send()
    first, second = out.relay.amazon
    out.relay.becomes(first["letter_id"], "no_such_address")
    out.later(400)
    assert out.standing(0) == ("failed", "no_such_address", False, "no_such_address") and out.standing(1)[0] == "accepted"
    assert FAILED in _notices(out.homes) and "Not delivered: Li@acme.example does not exist." in out.box()
    out.relay.becomes(first["letter_id"], "sent")  # Whatever comes late: a state goes forward only.
    out.later(400)
    assert out.standing(0)[:2] == ("failed", "no_such_address")


def test_not_for_now_can_become_never_and_never_the_other_way(out):
    out.send()
    letter_id = out.relay.amazon[0]["letter_id"]
    for said, stands in (("not_taken", "not_taken"), ("rejected", "rejected"), ("not_taken", "rejected"), ("complained", "complained"), ("rejected", "complained")):
        out.relay.becomes(letter_id, said)
        out.later(400)
        assert out.standing()[:2] == ("failed", stands)


def test_it_asks_often_then_seldom(out):
    out.send()
    calls = lambda: out.relay.calls["outside/outcomes"]  # noqa: E731
    out.later(1)
    first = calls()
    out.later(200), out.later(200)
    assert calls() == first + 1
    out.later(4 * 86400)
    seldom = calls()
    out.later(400)
    assert calls() == seldom
    out.later(3601)
    assert calls() == seldom + 1
    out.later(12 * 86400)
    assert out.later(3700) == 1 and out.later(3000) == 0  # Nothing is left to hear of a mail. Whether avibe.bot sends for it is asked on.


def test_when_avibe_bot_counts_anew_everything_is_read_once_more(out):
    out.send()
    out.later(400)
    out.relay.changes = 0
    out.relay.becomes(out.relay.amazon[0]["letter_id"], "rejected")
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_sending.update().values(change=50))
        mail_sending.remember(conn, None, 50)
    out.later(400)
    assert out.standing()[:2] == ("failed", "rejected")
    with out.homes.use("Two").engine.connect() as conn:
        assert mail_sending.word(conn)["after"] == out.relay.changes  # Once more, and not for ever.


def test_after_a_complaint_nobody_is_written_to_without_him(out):
    out.send()
    out.relay.becomes(out.relay.amazon[0]["letter_id"], "complained")
    out.relay.ask_until = (out.relay.now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    out.later(400)
    code, said = out.send()
    assert code == 0 and "reported a mail from this Avibe as spam" in said and len(out.relay.amazon) == 1
    out.relay.ask_until = None
    out.later(31 * 86400)
    with out.homes.use("Two").engine.connect() as conn:
        assert not mail_sending.asked_lately(conn)


def test_a_word_that_comes_after_he_unpaired_is_nobodys(out, monkeypatch):
    """Else the complaints of one owner would close the way of the next one."""
    from core import mail_exchange, mail_names

    out.send()
    out.relay.ask_until = (out.relay.now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    apply = out.relay.apply

    def reset_between(name, action, body):
        answer = apply(name, action, body)
        if action == "outside/outcomes":
            with out.homes.use("Two").engine.begin() as conn:
                conn.execute(models.state_meta.delete().filter_by(key=mail_names.SENDING_WORD))
            monkeypatch.setattr(mail_exchange, "reset_in_progress", lambda: True)
        return answer

    monkeypatch.setattr(out.relay, "apply", reset_between)
    out.later(400)
    with out.homes.use("Two").engine.connect() as conn:
        assert out.relay.calls["outside/outcomes"] and mail_sending.word(conn) == {}


def test_an_answer_goes_to_who_wrote_with_his_number_and_his_subject(out):
    out.post(message_id="<first@acme.example>", subject="Your offer", **{"from": "li@acme.example"})
    number = _number(out.homes, _last(out.homes).id)
    assert out.send(to=f"{LI}/{number}", subject=None)[0] == 1  # Not read yet.
    out.shell("Two", "inbox", "read")
    code, said = out.send(to=f"{LI}/{number}", subject=None)
    assert code == 0, said
    call, = out.relay.amazon
    assert (call["to"], call["subject"], call["in_reply_to"], call["references"]) == ("Li@acme.example", "Re: Your offer", "<first@acme.example>", ["<first@acme.example>"])
    row, = _rows(out.homes, "Two", "outgoing")
    assert row.thread_id == _last(out.homes).thread_id and "answered" in out.shell("Two", "inbox", "--all")[1]


def test_a_subject_taken_from_the_other_one_says_what_it_says_too(out):
    out.post(message_id="<first@acme.example>", subject="Offer =?UTF-8?B?YQ==?=", **{"from": "li@acme.example"})
    number = _number(out.homes, _last(out.homes).id)
    out.shell("Two", "inbox", "read")
    assert out.send(to=f"{LI}/{number}", subject=None)[0] == 0
    assert "=?" not in out.relay.amazon[0]["subject"]


def test_a_place_in_their_subject_is_their_own_words(out, tmp_path):
    (tmp_path / "a.txt").write_text("x")
    file = "--file", str(tmp_path / "a.txt")
    out.post(message_id="<first@acme.example>", subject=f"Error in {tmp_path}/a.log", **{"from": "li@acme.example"})
    number = _number(out.homes, _last(out.homes).id)
    out.shell("Two", "inbox", "read")
    assert out.send("Yes.", *file, to=f"{LI}/{number}", subject=None)[0] == 0 and out.relay.amazon[0]["subject"] == f"Re: Error in {tmp_path}/a.log"
    assert out.send("Yes.", *file, to=f"{LI}/{number}", subject=f"Re: Error in {tmp_path}/a.log")[0] == 1  # In his own words it is his place.


def _from_a_machine(out, n, *refs, **head):
    """Li has a machine answer. Gives what our partner writes back, and what it was told before."""
    out.post(auto=True, message_id=f"<{n}@acme.example>", refs=list(refs), reply_to=None, **{"from": LI, "proof": "domain"} | head)
    before = out.shell("Two", "inbox", "read")[1]
    return *out.send(to=f"{head.get('from', LI)}/{_number(out.homes, _last(out.homes).id)}", subject=None), before


def _card(out, uid):
    from tests.test_mail_friend_settings import _api

    return next(each for each in _api(out.homes, "Two", "thread", id=uid)["letters"] if each["id"] == uid)


def _asks(out, uid):
    return _card(out, uid)["asksWhy"]


def _press(out, uid):
    from tests.test_mail_friend_settings import _api

    assert _api(out.homes, "Two", "decide", id=uid, digest=_card(out, uid)["digest"], answer="send")["state"] == "sending"
    out.run()


def test_who_stands_in_contacts_is_answered_at_once_also_where_a_machine_wrote(out):
    """The owner, 01-01: "the man is in my Contacts, why must I press Send again?" A mark that nobody sees explains no exception."""
    code, said, before = _from_a_machine(out, 0)
    assert code == 0 and "user" not in said and "sees the answer first" not in before and len(out.relay.amazon) == 1
    code, said, before = _from_a_machine(out, 1, **{"from": WU})
    assert code == 0 and "not among your user's contacts" in said and "sees the answer first" in before and len(out.relay.amazon) == 1


def test_two_machines_answer_each_other_six_times_and_then_he_is_asked(out):
    def ours():
        return _rows(out.homes, "Two", "outgoing")[-1]

    refs, went = [], len(out.relay.amazon)
    for n in range(mail.MAX_HOPS):
        code, said, before = _from_a_machine(out, n, *refs)
        assert code == 0 and "user" not in said and "sees the answer first" not in before and len(out.relay.amazon) == went + n + 1
        refs = [ours().peer_message_id]
    assert len({row.thread_id for row in _rows(out.homes, "Two", "outgoing")}) == 1
    code, said, before = _from_a_machine(out, 6, *refs)
    first = ours().id
    assert code == 0 and "After six such answers" in said and "sees the answer first" in before and len(out.relay.amazon) == went + 6
    assert out.standing() == ("waiting", "asks_automatic", False, "asks") and _asks(out, first) == "automatic"
    _from_a_machine(out, 7, *refs)
    second = ours().id
    assert second != first and out.standing()[3] == "asks" and _asks(out, second) == "automatic"
    _press(out, first)
    assert len(out.relay.amazon) == went + 7 and _asks(out, second) == "one_automatic"  # He has just had his say: no six times any more.
    assert _from_a_machine(out, 8, *refs)[0] == 0 and len(out.relay.amazon) == went + 8  # And from there they are counted anew.


def test_what_waited_while_he_was_a_stranger_is_no_answer_that_went(out):
    for n in range(4):
        _from_a_machine(out, n, *([] if n == 0 else ["<0@acme.example>"]), **{"from": WU})
    assert not out.relay.amazon and len({row.thread_id for row in _rows(out.homes, "Two", "outgoing")}) == 1
    _contact(out.homes, WU)
    for n in range(mail.MAX_HOPS):
        code, said, before = _from_a_machine(out, 10 + n, "<0@acme.example>", **{"from": WU})
        assert code == 0 and "user" not in said and "sees the answer first" not in before and len(out.relay.amazon) == n + 1
    assert "After six such answers" in _from_a_machine(out, 20, "<0@acme.example>", **{"from": WU})[1] and len(out.relay.amazon) == mail.MAX_HOPS


def test_two_of_his_people_in_one_matter_are_counted_each_for_himself(out):
    _contact(out.homes, WU)
    for n in range(mail.MAX_HOPS):
        _from_a_machine(out, n, *([] if n == 0 else ["<0@acme.example>"]))
    code, said, before = _from_a_machine(out, 30, "<0@acme.example>", **{"from": WU})
    assert code == 0 and "user" not in said and "sees the answer first" not in before and len(out.relay.amazon) == mail.MAX_HOPS + 1
    assert len({row.thread_id for row in _rows(out.homes, "Two", "outgoing")}) == 1
    assert "After six such answers" in _from_a_machine(out, 31, "<0@acme.example>")[1]


def test_of_six_answers_only_those_count_that_went_to_a_machine_in_this_very_matter(out):
    refs = []
    for n in range(mail.MAX_HOPS):  # Li himself writes, and is answered.
        out.post(message_id=f"<{n}@acme.example>", refs=refs, reply_to=None, proof="domain", **{"from": LI})
        out.shell("Two", "inbox", "read")
        out.send(to=f"{LI}/{_number(out.homes, _last(out.homes).id)}", subject=None)
        refs = [_rows(out.homes, "Two", "outgoing")[-1].peer_message_id]
    went = len(out.relay.amazon)
    assert went == mail.MAX_HOPS and _from_a_machine(out, 90, *refs)[0] == 0 and len(out.relay.amazon) == went + 1
    for n in range(mail.MAX_HOPS):  # Each of these begins a matter of its own. They end with the day, not with him.
        assert _from_a_machine(out, 100 + n, subject=f"Ticket {n}")[0] == 0 and len(out.relay.amazon) == went + 2 + n


class Cut(BaseException):
    """The computer goes off."""


@pytest.mark.parametrize("place", ["leaving", "parted", "settle", "before", "after"])
def test_cut_anywhere_it_goes_out_once_or_says_that_nobody_knows(out, monkeypatch, place):
    real = {name: getattr(mail_sending, name) for name in ("leaving", "parted", "settle")}
    apply = out.relay.apply

    def cut(*args, **kwargs):
        real[place](*args, **kwargs) if place == "leaving" else None
        raise Cut

    def cut_there(name, action, body):
        if action == "outside/send" and place == "before":
            raise Cut
        answer = apply(name, action, body)
        if action == "outside/send":
            raise Cut
        return answer

    out.send(go=False)
    with monkeypatch.context() as patch, pytest.raises(BaseException):
        patch.setattr(mail_sending, place, cut) if place in real else patch.setattr(out.relay, "apply", cut_there)
        out.run()
    assert out.homes.tick("Two", restart=True) == State.READY
    out.later(4000)
    assert out.standing()[0] == "accepted" and len(out.relay.amazon) == 1


def test_two_lanes_at_once_send_it_once(out):
    """An update has the old service and the new one for a moment."""
    out.send(go=False)
    service = out.homes.use("Two")
    lanes = []
    for _ in range(3):
        work = SimpleNamespace(engine=service.engine, service=service, stopped=False, beside=[], supervisor=None)
        lanes.append(OutgoingMail(work))
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda lane: lane.step(), lanes))
    out.later(100)
    assert len(out.relay.amazon) == 1 and out.standing()[0] == "accepted"


def _number(homes, uid):  # noqa: F811
    with homes.use("Two").engine.connect() as conn:
        return conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=uid))


def _row(conn, said=None):
    """The way to stop it on this computer. None: no row, which stops nothing."""
    conn.execute(models.state_meta.delete().filter_by(key="letters.sending"))
    if said is not None:
        conn.execute(models.state_meta.insert().values(key="letters.sending", value_json=said, updated_at="now"))


def _page(out):
    """What the page of a partner's mailbox is told."""
    from vibe.authorization import instance_owner_context
    from vibe.mailboxes import request_mailbox

    engine = out.homes.use("Two").engine
    return request_mailbox(lambda: engine, instance_owner_context(), "list", {})[0]


def _open_word(out):
    with out.homes.use("Two").engine.connect() as conn:
        return mail_sending.word(conn)


@pytest.mark.parametrize("key", ["letters.sending", "letters.outside", "letters.strangers", "letters.preview"])
def test_a_row_that_says_false_stops_it_and_avibe_bot_is_not_even_asked(out, key):
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.delete().filter_by(key=key))
        conn.execute(models.state_meta.insert().values(key=key, value_json="false", updated_at="now"))
    assert out.send()[0] == 1 and out.later(4000) == 0 and out.relay.calls["outside/send"] == out.relay.calls["outside/outcomes"] == 0


def test_it_is_open_when_avibe_bot_says_so_and_before_that_nobody_writes_for_nothing(out):
    """No version, no switch and no line on a computer: its list alone opens it, within the hour."""
    out.relay.outgoing = None
    assert out.later(4000) == 1 and _open_word(out)["open"] is False
    code, said = out.send(to=WU, go=False)
    assert code == 1 and "none can be sent yet" in said
    with out.homes.use("Two").engine.connect() as conn:
        assert conn.scalar(select(models.mail_sending.c.row_id)) is None  # No card either: he would press for nothing.
    assert out.later(3000) == 0 and out.relay.calls["outside/outcomes"] == 1  # Asked once an hour, not more.
    assert _page(out)["sending"] is False
    out.relay.outgoing = {}
    assert out.later(700) == 1 and _open_word(out)["open"] is True and _page(out)["sending"] is True
    assert out.send()[0] == 0 and out.standing()[0] == "accepted" and out.relay.calls["outside/send"] == 1


def test_when_it_closes_nothing_is_forgotten_and_what_he_let_go_waits(out):
    until = (mail._now() - timedelta(days=1)).isoformat()
    out.send(go=False)
    with out.homes.use("Two").engine.begin() as conn:
        mail_sending.remember(conn, until, 7)
    was, out.relay.outgoing = out.relay.outgoing, None
    out.later(4000)
    said = _open_word(out)
    assert said.pop("of") and said == dict(open=False, ask_until=until, after=7) and out.standing()[0] == "waiting"
    assert "none can be sent yet" in out.send("Another.")[1]
    out.relay.outgoing = was
    out.later(4000)
    assert out.standing()[0] == "accepted" and len(out.relay.amazon) == 1


def test_its_yes_was_said_to_one_pairing_and_to_no_other(out):
    """A new owner, before anybody has cleared away what was said to the one before him."""
    with out.homes.use("Two").engine.begin() as conn:
        mail_sending.remember(conn, None, 0, of="the pairing before")
    assert "none can be sent yet" in out.send(go=False)[1]
    assert "sending" not in _page(out)  # As before the first mailbox, when nobody asks: not said is no "no".
    out.lane.asked_at = 0.0
    out.run()
    assert _page(out)["sending"] is True and out.send()[0] == 0


@pytest.mark.parametrize("pressed", [False, True])
def test_avibe_bot_looks_at_its_list_for_each_mail_whatever_was_said_before(out, pressed):
    """The yes of the last hour still stands here. What nobody has pressed Send for is asked about first; what he let go is tried, and refused there."""
    out.send(go=False)
    if pressed:
        with out.homes.use("Two").engine.begin() as conn:
            conn.execute(models.mail_sending.update().values(approved_at="t"))
    out.relay.outgoing = None
    out.run()
    assert (out.relay.calls["outside/send"], out.relay.calls["outside/outcomes"]) == ((1, 0) if pressed else (0, 1))
    assert out.standing()[:2] == ("waiting", None) and not out.relay.amazon


@pytest.mark.parametrize("hours, shut, left", [(2, False, 1), (2, True, 0), (25, False, 0)])
def test_what_waited_goes_once_it_opens_if_its_day_is_not_over_and_nothing_forbids_it(out, hours, shut, left):
    was, out.relay.outgoing = out.relay.outgoing, None
    out.send()
    for _ in range(hours):
        out.later(3600)
    if shut:
        with out.homes.use("Two").engine.begin() as conn:
            mail_friends._put(conn, SCOPE, "blocked", LI, dict(label="acme.example", address="li", name=None), mail._now())
    out.relay.outgoing = was
    for _ in range(3):
        out.later(3700)
    assert len(out.relay.amazon) == left and out.standing()[0] == ("accepted" if left else "failed")


def test_a_question_that_was_lost_is_no_answer_and_is_asked_again_soon(out):
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.delete().filter_by(key="letters.sending_word"))  # As before the first answer, or for a new owner.
    assert "none can be sent yet" in out.send(go=False)[1]
    out.relay.losses["outside/outcomes"] = "before"
    out.lane.asked_at = 0.0
    out.run()
    assert _open_word(out) == {}
    assert out.later(310) and _open_word(out)["open"] is True and out.send()[0] == 0
    out.relay.losses["outside/outcomes"] = "before"  # Its last clear word counts.
    out.later(4000)
    assert _open_word(out)["open"] is True


def test_what_a_version_before_wrote_down_does_not_open_it(out):
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.sending_word").values(value_json='{"ask_until": null, "after": 0}'))
    assert out.send(go=False)[0] == 1
    assert out.later(310) and out.send()[0] == 0


def test_reading_mail_opens_no_secret(out, monkeypatch):
    """What would become of an answer is told beside each mail, while the database is locked for writing."""
    from vibe import system_secrets

    for n in range(3):
        out.post(message_id=f"<m{n}@acme.example>", subject=f"mail {n}", **{"from": LI})

    def opened(*args, **kwargs):
        raise OSError("the secret cannot be opened")

    monkeypatch.setattr(system_secrets, "resolve_remote_access", opened)
    code, said = out.shell("Two", "inbox", "read")
    assert code == 0 and all(f"mail {n}" in said for n in range(3)) and "You can answer it" in said


def test_an_avibe_without_a_mailbox_asks_nothing(out):
    out.homes.switch_off("Two")
    out.homes.tick("Two")
    for _ in range(50):
        assert out.later(4000) == 0
    assert not out.relay.calls["outside/outcomes"]


@pytest.mark.parametrize("row", ['["Li@Acme.example"]', "[]", '[""]', "[5]", "false", "null", "{", '"true"', "1"])
def test_while_it_is_tried_nobody_else_gets_one(out, row):
    _contact(out.homes, WU)
    out.send(go=False)
    with out.homes.use("Two").engine.begin() as conn:
        _row(conn, row)
    code, said = out.send(to=WU, go=False)
    assert code == 1 and "none can be sent yet" in said and out.run() < 3
    assert [mail["to"] for mail in out.relay.amazon] == (["Li@acme.example"] if "Li" in row else [])


def test_what_ends_while_the_command_waits_is_said_as_what_it_is(out, monkeypatch):
    """The way is closed, or he blocks him after the first try: neither reads as if there were no such address."""
    monkeypatch.setattr(handler, "_ORDINARY_WAIT", 60)
    service = out.homes.use("Two")

    def ends(reason):
        def wait(seconds):
            with service.engine.begin() as conn:
                conn.execute(models.mail_outbox.update().where(models.mail_outbox.c.state == "waiting").values(state="failed", reason=reason))
        monkeypatch.setattr(service.stop, "wait", wait)
        return out.send(go=False)

    code, said = ends("not_offered")
    assert code == 1 and "ordinary mail cannot go out from this Avibe" in said
    code, said = ends("not_confirmed")
    assert code == 0 and said.startswith("Not certain"), said


def test_the_help_names_it_only_where_it_goes(out, monkeypatch):
    from vibe import cli_send

    for goes in (True, False):
        monkeypatch.setattr(cli_send, "_ordinary_mail_goes_out", lambda goes=goes: goes)
        with pytest.raises(SystemExit):
            out.shell("Two", "send", "--help")
    assert "--subject TEXT" in cli_send._HELP_ORDINARY and "li@acme.example" in cli_send._HELP_ORDINARY and "your user's contacts" in cli_send._HELP_ORDINARY
    assert "--subject" not in cli_send._HELP_MAILBOX + cli_send._HELP


def test_who_reported_it_has_got_it(out):
    out.send()
    out.relay.becomes(out.relay.amazon[0]["letter_id"], "complained")
    out.later(400)
    box = out.box()
    assert "has reported this mail as spam" in box and "not delivered" not in box and "not certain" not in box


@pytest.mark.parametrize("command", [("product",), ("--withdraw", "product/3"), ("--react", "👍", "product/3")])
def test_nobody_drops_a_file_or_a_subject_in_silence(out, command):
    for more in (("--subject", "x"), ("--file", "report.pdf")):
        code, said = out.shell("Two", "send", *command, *more, text="hello")
        assert code == 1 and ("are for what leaves this Avibe" in said or "alone" in said), said


@pytest.mark.parametrize("until", ["9999-99-99T99:99:99Z", "2026-12-28T........Z", "2026-12-28", 5])
def test_a_time_that_is_none_is_not_kept(out, until):
    out.send()
    out.relay.ask_until = until
    out.later(400)
    with out.homes.use("Two").engine.connect() as conn:
        assert not mail_sending.word(conn).get("ask_until")


def test_a_time_far_ahead_closes_the_way_for_a_month_at_most(out):
    out.send()
    out.relay.ask_until = "2099-01-01T00:00:00Z"
    out.later(400)
    with out.homes.use("Two").engine.connect() as conn:
        assert mail_sending.word(conn)["ask_until"] <= (out.relay.now + timedelta(days=31)).isoformat()


def test_a_subject_is_for_ordinary_mail(out):
    assert "--subject is for ordinary mail" in out.shell("Two", "send", "alice@one", "--subject", "x", text="hello")[1]


def test_whoever_closes_the_mailbox_or_unpairs_ends_what_is_on_its_way(out):
    from core import mail_names

    out.send(go=False)
    with out.homes.use("Two").engine.begin() as conn:
        mail_names.close_mailbox(conn, "bob", mail._now())
    assert out.standing()[:2] == ("failed", "withdrawn")


def test_a_restart_and_a_new_name_leave_what_waits(out):
    out.send(go=False)
    assert out.homes.tick("Two", restart=True) == State.READY and out.standing()[:2] == ("waiting", None)
    assert out.run() and out.standing()[0] == "accepted"


def test_what_was_written_under_another_pairing_never_goes(out):
    out.send(go=False)
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_sending.update().values(local_instance_id="before"))
    assert out.homes.tick("Two", restart=True) == State.READY
    assert out.standing()[:2] == ("failed", "pairing_reset") and out.run() == 0 and not out.relay.amazon


def test_the_same_number_paired_anew_sends_nothing_from_before(out):
    """Somebody else may own it now."""
    out.send(go=False)
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_sending.update().values(pairing_epoch="before"))
    assert out.run() and out.standing()[:2] == ("failed", "pairing_reset") and not out.relay.amazon


def test_a_new_owner_ends_what_the_one_before_wrote_and_reads_from_the_beginning(out):
    from core import mail_handover, mail_names

    for state in ("ready", "sending", "uncertain"):
        out.send(go=False)
        with out.homes.use("Two").engine.begin() as conn:
            newest = select(models.mail_numbers.c.row_id).order_by(models.mail_numbers.c.number.desc()).limit(1).scalar_subquery()
            conn.execute(models.mail_sending.update().where(models.mail_sending.c.row_id == newest).values(pairing_epoch="before", state=state))
            if state != "ready":
                conn.execute(models.mail_outbox.update().where(models.mail_outbox.c.row_id == newest).values(attempted_at="then"))
            mail_sending.remember(conn, None, 7)
    out.send("His own.", go=False)
    service = out.homes.use("Two")
    lane = OutgoingMail(SimpleNamespace(engine=service.engine, service=service, stopped=False, beside=[]))
    relay, turn = lane._relay()
    pair = SimpleNamespace(key_id="new")
    mail_handover.taken(turn, SimpleNamespace(key_id="old"), pair)
    assert [out.standing(n)[:2] for n in range(4)] == [("failed", "pairing_reset"), ("failed", "not_confirmed"), ("failed", "not_confirmed"), ("waiting", None)]
    with service.engine.connect() as conn:
        assert mail_sending.word(conn) == {}


def test_he_takes_back_what_has_not_left(out):
    out.send(go=False)
    code, said = out.shell("Two", "send", "--withdraw", f"{LI}/1")
    assert code == 0, said
    assert out.run() == 0 and not out.relay.amazon and out.standing()[:2] == ("failed", "taken_back")


def test_what_he_took_back_leaves_no_files(out, tmp_path, monkeypatch):
    (tmp_path / "offer.pdf").write_bytes(b"%PDF made up")
    for _ in range(2):
        assert out.send("Hello.", "--file", str(tmp_path / "offer.pdf"), go=False)[0] == 0
    assert out.shell("Two", "send", "--withdraw", f"{LI}/1")[0] == 0 and len(_files()) == 2
    monkeypatch.setattr(mail_files, "_GRACE", -60)
    mail_files.sweep(out.homes.use("Two").engine)
    assert len(_files()) == 1 and out.run() and len(out.relay.amazon) == 1


def test_a_purge_takes_all_of_it(out):
    out.send()
    out.relay.advance(40 * 86400)
    store = mail.MailStore(out.homes.use("Two").engine)
    assert store.purge(30)
    with out.homes.use("Two").engine.connect() as conn:
        assert [conn.execute(table.select()).all() for table in (models.mail_sending, models.mail_outbox)] == [[], []]


def test_the_table_is_what_the_migration_makes(tmp_path):
    from sqlalchemy import create_engine, inspect

    made = create_engine(f"sqlite:///{tmp_path / 'a.sqlite'}")
    models.mail_sending.create(made)
    assert {c["name"] for c in inspect(made).get_columns("mail_sending")} == set(models.mail_sending.c.keys())
