"""Ordinary mail with files that are too large for the one call: they go up to the store first, sealed for our mail server, and then the mail goes."""
import asyncio
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core import mail, mail_files, mail_goes_up, mail_goes_up_lane, mail_sending
from core.mail_store import Answer
from storage import models
from tests.mail_files_double import Files
from tests.mail_relay_double import run_sync
from tests.test_mail_exchange import homes as homes
from tests.test_mail_goes_up import small as small
from tests.test_mail_outside import post as post
from tests.test_mail_sending import LI, SCOPE, WU, out as out
from tests.test_mail_strangers import shell as shell
from vibe import mail_pieces

KEY = ("X" * 43, "K" * 43)


@pytest.fixture
def large(out, small, monkeypatch, tmp_path):
    """Pieces of 100 KB; from 150 KB on files go up first, and 1 MB is the most. avibe.bot has said that it takes them so."""
    monkeypatch.setattr(mail_pieces, "GATEWAY", KEY)
    monkeypatch.setattr(mail_sending, "FILES_BYTES", 150_000)
    monkeypatch.setattr(mail_sending, "MOST_BYTES", 1_000_000)
    store = Files(out.homes, monkeypatch)
    out.relay.lays, out.relay.scale = True, 25
    work = SimpleNamespace(engine=None, service=None, stopped=False, beside=[], supervisor=SimpleNamespace(run_sync=run_sync, notify_lane_after=lambda *a: None))
    lane = mail_goes_up_lane.GoesUp(work)

    def up(steps=60):
        work.service = out.homes.use("Two")
        work.engine = lane.engine = work.service.engine
        for done in range(steps):
            items, _ = lane.scan(limit=8, occupied=frozenset(), cursor=None)
            if not items:
                return done
            for item in items:
                asyncio.run(lane.process(item))
        return steps

    def file(name="plan.bin", size=250_000):
        path = tmp_path / name
        path.write_bytes(os.urandom(size))
        return path

    out.later(4000)
    return SimpleNamespace(out=out, up=up, file=file, store=store, send=lambda *paths, **more: out.send("Here it is.", *(w for path in paths for w in ("--file", str(path))), **more))


def _press(out, send=True):
    """What the card does with his answer."""
    with out.homes.use("Two").engine.begin() as conn:
        row = conn.execute(select(models.mail_sending).filter_by(state="asks")).one()
        return mail_sending.decide(conn, SCOPE, row.pairing_epoch, row.row_id, mail_sending.on_card(conn, row.row_id, row.digest), send)


def _work(out):
    with out.homes.use("Two").engine.connect() as conn:
        return conn.scalars(select(models.mail_friend_work.c.slot).filter_by(kind=mail_goes_up.KIND)).all()


def test_no_file_is_summed_while_the_one_writer_is_held(large, monkeypatch):
    """25 MB three times over is a tenth of a second on a fast computer, and everybody else who writes stands behind it."""
    import hashlib
    from contextlib import contextmanager

    held, summed, real, opens = [], [], hashlib.sha256, mail.MailStore._connection

    @contextmanager
    def connection(self, *args, **more):
        with opens(self, *args, **more) as conn:
            held.append(1) if more.get("write") else None
            try:
                yield conn
            finally:
                held.pop() if more.get("write") else None

    def sha256(data=b"", **more):
        if held and len(data) > 50_000:
            summed.append(len(data))
        return real(data, **more)

    one = large.file()
    monkeypatch.setattr(mail.MailStore, "_connection", connection)
    monkeypatch.setattr(hashlib, "sha256", sha256)
    assert large.send(one)[0] == 0
    assert not summed


def test_the_files_go_up_first_and_then_the_mail_once_with_all_of_them(large):
    out, one, two = large.out, large.file(), large.file("notes.txt", 10)
    code, said = large.send(one, two)
    assert (code, said) == (0, "Kept as li@acme.example/1, not sent yet: its 2 files (244 KB) go to avibe.bot first, then the letter goes by itself. You are told if it does not go.\n")
    assert out.standing() == ("files", None, False, "ready") and not out.relay.amazon and out.run() == 0  # The other lane does not take it.
    assert "Not sent yet: its files go to avibe.bot first, 0% of 244 KB so far. Then the letter goes by itself." in out.box()
    large.up()
    assert out.standing() == ("waiting", None, False, "ready") and len(large.store.puts) == len(set(large.store.puts)) == 4
    assert {each[3] for each in large.store.sealed} == {KEY[1]}
    out.run()
    call, = out.relay.amazon
    assert out.relay.unsealed[call["letter_id"]] == [one.read_bytes(), two.read_bytes()] and [(f["name"], f["type"], f["size"]) for f in call["files"]] == [("plan.bin", "application/octet-stream", 250_000), ("notes.txt", "text/plain", 10)]
    assert out.standing() == ("accepted", None, False, "sent") and not large.store.lies
    large.up()
    assert not _work(out) and out.run() == 0 and len(out.relay.amazon) == 1


def test_what_fits_into_the_call_goes_in_it_as_before(large):
    large.send(large.file(size=150_000))
    call, = large.out.relay.amazon
    assert "data" in call["files"][0] and not large.store.asked and not _work(large.out)


def test_until_avibe_bot_says_so_nothing_is_larger_than_before(large):
    large.out.relay.lays = False
    large.out.later(4000)
    code, said = large.send(large.file())
    assert code == 1 and "larger than" in said and not mail_files.root().exists()
    assert "at most 10 files" in large.send(*[large.file(f"{n}.txt", 1) for n in range(11)])[1]
    large.out.relay.lays = True
    large.out.later(4000)
    assert large.send(*[large.file(f"{n}.txt", 1) for n in range(11)])[0] == 0 and len(large.out.relay.amazon[0]["files"]) == 11
    code, said = large.send(large.file(size=1_000_001))
    assert code == 1 and "the files are larger than 1 MB together." in said


@pytest.mark.parametrize("why", ["no key in this version", "switched off here", "asleep", "an old Vault"])
def test_whoever_cannot_send_them_up_says_the_smaller_number(large, monkeypatch, why):
    if why == "no key in this version":
        monkeypatch.setattr(mail_pieces, "GATEWAY", None)
    elif why == "asleep":
        monkeypatch.setattr(mail_goes_up, "OPEN", False)
    elif why == "an old Vault":
        large.store.ready = False
        monkeypatch.setattr(mail_goes_up, "_looked", {})
        large.out.later(4000)
    else:
        with large.out.homes.use("Two").engine.begin() as conn:
            conn.execute(models.state_meta.insert().values(key="letters.files", value_json="false", updated_at="now"))
    code, said = large.send(large.file())
    assert code == 1 and "larger than" in said and not _work(large.out)


def test_before_his_yes_not_a_byte_goes_up(large):
    out = large.out
    code, said = large.send(large.file(), to=WU)
    assert code == 0 and "Once they press Send, its file (244 KB) goes to avibe.bot first, and the letter after it." in said
    assert large.up() == 0 and not large.store.asked and out.standing()[3] == "asks"
    assert _press(out) == "sending" and out.standing() == ("files", None, False, "ready")
    large.up(), out.run()
    assert out.standing()[0] == "accepted" and len(out.relay.amazon) == 1


def test_his_no_leaves_nothing(large):
    large.send(large.file(), to=WU)
    assert _press(large.out, send=False) == "declined"
    large.up()
    assert not large.store.asked and not _work(large.out) and large.out.standing()[:2] == ("failed", "declined")


def test_taken_back_on_the_way_what_lies_there_is_dropped(large):
    out = large.out
    large.send(large.file(size=900_000))
    large.up(3)
    assert large.store.lies
    assert out.shell("Two", "send", "--withdraw", f"{LI}/1")[0] == 0
    large.up(), out.run()
    assert not large.store.lies and not out.relay.amazon and not _work(out) and out.standing()[:2] == ("failed", "taken_back")


def test_a_break_puts_only_what_is_missing(large):
    large.send(large.file(size=600_000))
    large.store.says = [("lost", "it lies there"), Answer.UNKNOWN]
    large.up()
    for _ in range(4):
        large.out.relay.advance(700)
        large.up()
    large.out.run()
    assert len(large.store.puts) == 7 and large.out.standing()[0] == "accepted"


def test_what_rested_too_long_there_goes_up_once_more(large):
    out = large.out
    large.send(large.file())
    large.up()
    large.store.rows.clear(), large.store.lies.clear()
    out.run()
    assert out.standing() == ("files", None, False, "ready") and not out.relay.amazon
    large.up(), out.run()
    assert out.standing()[0] == "accepted" and len(out.relay.amazon) == 1


def test_a_store_that_keeps_nothing_has_an_end(large):
    out = large.out
    large.send(large.file())
    for _ in range(8):
        large.up()
        large.store.rows.clear(), large.store.lies.clear()
        out.run()
    assert out.standing()[:2] == ("failed", "files_missing") and not out.relay.amazon and len(large.store.puts) == 4 * 3
    assert "avibe.bot did not have all of its files when it was to go" in out.box("--all")


def test_files_that_our_mail_server_cannot_open_end_it_at_once(large):
    out = large.out
    large.send(large.file())
    large.up()
    out.relay.early = [(409, {"error": "files_unreadable"})]
    out.run()
    large.up()
    assert out.standing()[:3] == ("failed", "files_missing", False) and not out.relay.amazon and not large.store.lies


def test_a_lost_answer_is_asked_for_and_the_files_are_not_needed_again(large):
    out = large.out
    large.send(large.file())
    large.up()
    out.relay.lost_replies = {"outside/send"} if hasattr(out.relay, "lost_replies") else None
    out.run()
    call = out.relay.amazon[0]
    with out.homes.use("Two").engine.begin() as conn:  # As if nobody had heard the answer.
        conn.execute(models.mail_outbox.update().values(state="waiting", accepted_at=None, attempted_at="t"))
        conn.execute(models.mail_sending.update().values(state="sending", due_at=mail_sending.mail._now().isoformat()))
    out.run()
    assert out.standing()[0] == "accepted" and out.relay.amazon == [call]


def test_while_avibe_bot_takes_none_they_wait_and_nobody_blames_the_other_side(large):
    large.send(large.file())
    large.out.relay.lays = False
    large.up()
    assert large.out.standing()[0] == "files" and "the store at avibe.bot does not take them now" in large.out.box()
    large.out.relay.lays = True
    large.out.relay.advance(700)
    large.up(), large.out.run()
    assert large.out.standing()[0] == "accepted"


def test_sending_switched_off_here_holds_the_files_too(large):
    large.send(large.file())
    with large.out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.delete().filter_by(key="letters.sending"))
        conn.execute(models.state_meta.insert().values(key="letters.sending", value_json="false", updated_at="now"))
    assert large.up() == 0 and not large.store.asked and large.out.standing()[0] == "files"


def test_a_copy_that_was_changed_here_does_not_go(large):
    large.send(large.file())
    copy, = [path for path in mail_files.root().rglob("plan.bin")]
    data = bytearray(copy.read_bytes())
    data[-1] ^= 1
    copy.write_bytes(data)
    large.up(), large.out.run()
    assert large.out.standing()[:2] == ("failed", "file_changed") and not large.out.relay.amazon
