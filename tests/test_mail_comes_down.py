"""The way down of a letter's files (contract, part F, 2, 6, 9, 19, 26 to 30): what arrives, when the end of a letter counts as files, and how they come."""
import asyncio
import json
import os
import shutil
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core import mail, mail_box, mail_comes_down, mail_enclosed, mail_fetch, mail_files, mail_goes_up, mail_store
from core.mail_enclosed import Enclosed, sum43
from storage import models
from tests.test_mail_exchange import homes as homes
from core.mail_store import Answer
from tests.test_mail_goes_up import _data, _run_sync, small as small, up as up


@pytest.fixture
def sent(up, small):
    """A letter with two files, all of it at avibe.bot."""
    letter = up.write(("report.pdf", _data(2 * small)), ("notes.txt", b"hello"))
    up.run()
    up.homes.tick("One")
    return letter


def _came(up, name="Two"):
    c = models.mail_letters.c
    with up.homes.services[name].engine.connect() as conn:
        return conn.execute(select(c.id, c.body, c.enclosed, c.outside, c.route).where(c.route == "incoming").order_by(c.id)).all()


def test_what_avibe_bot_has_and_what_the_letter_names_make_files(up, sent):
    up.homes.tick("Two")
    row, = _came(up)
    facts, one = json.loads(row.enclosed), up.homes.relay.keys["One"]
    assert [(each["name"], each["size"]) for each in facts["later"]["files"]] == [("report.pdf", 200_000), ("notes.txt", 5)] and row.outside is None
    assert facts["later"]["letter"] == sent.letter_id and facts["later"]["key"] == up.homes.relay.keys["Two"].key_id and facts["later"]["sender"] == ["One", *one.keys()]
    text, files = mail_enclosed.of(row.body, row.enclosed)
    assert text == "Here they are." and [each.name for each in files] == ["report.pdf", "notes.txt"]


def test_who_cannot_take_files_reads_the_whole_letter_as_text(up, sent, monkeypatch):
    monkeypatch.setattr(mail_goes_up, "OPEN", False)
    up.homes.tick("Two")
    row, = _came(up)
    assert row.enclosed is None and mail_enclosed.of(row.body, row.enclosed) == (row.body, []) and "report.pdf" in row.body


def test_nobody_makes_files_appear_by_writing_them(up, small):
    """A changed client writes the block by hand. avibe.bot has nothing for that letter, or something else."""
    block = mail_enclosed.written("Look.", [Enclosed("a.pdf", 5, sum43(b"\1" * 32))])
    store, peer = up.homes.store("One"), up.homes.relay.keys["Two"]
    store.queue("ses_alice", peer, "bob", "", block)
    up.homes.tick("One"), up.homes.tick("Two")
    row, = _came(up)
    assert row.body == block and row.enclosed is None


@pytest.mark.parametrize("change", [lambda lengths: lengths[:1], lambda lengths: lengths[::-1], lambda lengths: [*lengths, 65_584]])
def test_a_word_of_avibe_bot_that_does_not_fit_leaves_it_text(up, sent, change, monkeypatch):
    real = up.beside
    monkeypatch.setattr(up, "beside", lambda name, letter: (lambda said: dict(said, files=dict(said["files"], lengths=change(said["files"]["lengths"]))) if "files" in said else said)(real(name, letter)))
    up.homes.tick("Two")
    row, = _came(up)
    assert row.enclosed is None


@pytest.mark.parametrize("names", [("a/b.pdf",), ("..",), ("con.txt",), ("A.pdf", "a.pdf"), ("\u00e9.pdf", "e\u0301.pdf"), ("x\u202efdp.exe",)])
def test_one_name_that_no_avibe_writes_makes_all_of_it_text(names):
    lines = "\n".join(f"- 5 {sum43(bytes([n]) * 32)} {name}" for n, name in enumerate(names))
    body = f"x\n\n{mail_enclosed._HEAD}{lines}"
    assert mail_enclosed.came(body, [mail_enclosed.lies(5)] * len(names)) == (body, [])


def test_that_nobody_could_look_at_the_vault_is_no_no(up, small, homes):  # noqa: F811
    """The deputy, 12-30: a letter of that very minute would lose its files for good, and everybody would hear that he takes none."""
    homes.tick("Two")
    assert homes.relay.word == "files"
    for seen, says in ((None, "files"), (False, None), (None, None), (True, "files"), (None, "files")):
        up.ready = seen
        mail_goes_up._looked.clear()  # Ten minutes later, or after a restart.
        homes.elapsed += 60
        homes.relay.advance(600)
        homes.tick("Two", restart=True)
        assert homes.relay.word == says, seen


def test_one_row_stops_files_on_this_computer(up, sent):
    with up.homes.services["Two"].engine.begin() as conn:
        conn.execute(models.state_meta.insert().values(key="letters.files", value_json="false", updated_at="now"))
    up.homes.tick("Two")
    assert _came(up)[0].enclosed is None and up.homes.relay.word is None


@pytest.fixture
def down(up, small, monkeypatch, tmp_path):
    """The lane of the one who receives. `room`: what is free on his disk."""
    monkeypatch.setattr(mail_files, "root", lambda: tmp_path / "files")
    monkeypatch.setattr(mail_comes_down.FromAvibes, "_full", staticmethod(lambda: small))
    room = SimpleNamespace(free=1 << 40)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: room)
    service = up.homes.services["Two"]
    work = SimpleNamespace(engine=service.engine, service=service, stopped=False, beside=[], supervisor=SimpleNamespace(run_sync=_run_sync))
    lane = mail_comes_down.FromAvibes(work)

    def run(steps=60):
        up.homes.use("Two")
        for done in range(steps):
            items, _ = lane.scan(limit=8, occupied=frozenset(), cursor=None)
            if not items:
                return done
            asyncio.run(lane.process(items[0]))
        return steps

    def states():
        row = _came(up)[-1]
        with service.engine.connect() as conn:
            stranger = conn.scalar(select(models.mail_letters.c.stranger).where(models.mail_letters.c.id == row.id))
            return mail_comes_down.shown(conn, row.id, row.body, row.enclosed, stranger)

    def write(*files, **more):
        letter = up.write(*files, **more)
        up.run()
        up.homes.tick("One"), up.homes.tick("Two")
        return letter

    lane.run, lane.states, lane.write, lane.room, lane.up, lane.files = run, states, write, room, up, tmp_path / "files"
    return lane


def test_a_contacts_files_come_by_themselves_whole_and_are_dropped_there(down, small):
    data = _data(2 * small + 7)
    down.write(("report.pdf", data), ("notes.txt", b"hello"))
    assert [each["state"] for each in down.states()["later"]] == ["coming", "coming"]
    down.run()
    seen, uid = down.states(), _came(down.up)[0].id
    assert seen["text"] == "Here they are." and seen["later"] == [] and [(each["name"], each["size"]) for each in seen["files"]] == [("report.pdf", len(data)), ("notes.txt", 5)]
    assert (down.files / uid / "report.pdf").read_bytes() == data and not list((down.files / uid).glob(".coming-*"))
    assert not down.up.lies and down.up.asked.count("done") == 2 and len(down.up.gets) == 4


def test_a_piece_whose_line_crawls_is_asked_for_once_more_and_then_has_all_the_time(down, small, monkeypatch):
    """01-02: one piece of 1.2 GB took 170 seconds, and those around it two."""
    data, up, now = _data(4 * small), down.up, SimpleNamespace(at=1000.0)
    monkeypatch.setattr(mail_comes_down, "time", SimpleNamespace(monotonic=lambda: now.at))
    real = mail_store.get

    def get(address, length, stop, moving, patience=None):
        now.at += took.pop(0)
        return real(address, length, stop, moving, patience)

    monkeypatch.setattr(mail_store, "get", get)
    down.write(("film.mov", data))
    took = [2, 2, 21, 9, 5]
    up.gives = [None, None, Answer.TOO_SLOW]
    down.run()
    assert (down.files / _came(up)[0].id / "film.mov").read_bytes() == data and took == []
    assert up.patience == [None, 20, 20, None, pytest.approx(72)]  # Of nobody's pace before the first. The last waits by what the one before it took.
    assert up.gets[2] == up.gets[3] and len(up.gets) == 5


def test_switched_off_here_what_is_under_way_rests_and_goes_on_later(down, small):
    row, engine = models.state_meta, down.up.homes.services["Two"].engine
    down.write(("film.mov", _data(5 * small)))
    down.run(2)
    before = len(down.up.gets)
    assert 0 < before < 5
    with engine.begin() as conn:
        conn.execute(row.insert().values(key="letters.files", value_json="false", updated_at="now"))
    assert down.run() == 0 and len(down.up.gets) == before
    with engine.begin() as conn:
        conn.execute(row.delete().where(row.c.key == "letters.files"))
    down.run()
    assert down.states()["later"] == [] and len(down.up.gets) == 5


def test_after_a_break_it_goes_on_where_it_was(down, small):
    down.write(("film.mov", _data(5 * small)))
    down.up.gives = [None, None, Answer.UNKNOWN]
    down.run()
    assert len(down.up.gets) == 3 and down.states()["later"][0]["here"] == 2 * small
    down.up.homes.relay.advance(700)
    down.run()
    assert down.states()["later"] == [] and len(down.up.gets) == 6


def test_zeros_after_a_power_cut_are_found_and_the_file_comes_anew(down, small):
    """The length was right and the bytes were nothing, in the last piece but one. Every piece had been the right one when it came."""
    data = _data(4 * small)
    down.write(("film.mov", data))
    down.run(steps=3)
    part, = down.files.rglob(".coming-0")
    with open(part, "r+b") as file:
        file.seek(2 * small)
        file.write(bytes(small))
    down.run()
    file, = down.states()["later"]
    assert (file["state"], file["here"]) == ("coming", 0) and down.states()["files"] == []  # Never handed over as whole.
    down.up.homes.relay.advance(700)
    down.run()
    file, = down.states()["files"]
    assert open(file["path"], "rb").read() == data and len(down.up.gets) == 8


def test_what_is_not_that_piece_of_that_pair_is_refused(down, small):
    """Another piece, another file, another sender: three times, and it is gone for good and nothing of it stays."""
    letter = down.write(("a.bin", _data(2 * small)))
    keys = sorted(key for key in down.up.lies)
    down.up.lies[keys[0]] = down.up.lies[keys[1]]
    for _ in range(4):
        down.run()
        down.up.homes.relay.advance(4000)
    assert down.states()["later"][0]["state"] == "gone" and down.states()["files"] == [] and letter
    assert not [path for path in down.files.rglob("*") if path.is_file()]


def test_a_vault_that_does_not_answer_makes_no_file_bad(down, small):
    down.write(("a.bin", _data(small)))
    down.up.ready = None
    for _ in range(6):
        down.run()
        down.up.homes.relay.advance(4000)
    assert down.states()["later"][0]["state"] == "coming"
    down.up.ready = True
    down.run()
    assert down.states()["later"] == []


def test_without_room_it_rests_and_says_how_much_is_missing(down, small):
    down.write(("a.bin", _data(3 * small)))
    down.room.free = mail_comes_down.FREE + small
    down.run()
    later, = down.states()["later"]
    assert (later["state"], later["need"]) == ("no_room", 2 * small) and not down.up.gets
    down.room.free = 1 << 40
    down.up.homes.relay.advance(601)
    down.run()
    assert down.states()["later"] == []


def test_one_without_room_holds_up_none_of_the_others(down, small):
    down.write(("film.mov", _data(9 * small)), ("report.pdf", _data(2 * small)), ("notes.txt", b"hello"))
    down.room.free = mail_comes_down.FREE + 3 * small
    assert down.run() < 10
    later, = down.states()["later"]
    assert (later["name"], later["state"], later["need"]) == ("film.mov", "no_room", 6 * small) and len(down.up.gets) == 3
    down.up.homes.relay.advance(300)
    assert down.run() == 0  # It rests its own time.
    down.room.free = 1 << 40
    down.up.homes.relay.advance(301)
    down.run()
    assert down.states()["later"] == [] and len(down.up.gets) == 12


def test_beside_one_that_rests_a_failure_waits_as_always(down, small):
    """Otherwise the two would take turns without a pause."""
    down.write(("film.mov", _data(9 * small)), ("report.pdf", _data(2 * small)))
    down.room.free, down.up.gives = mail_comes_down.FREE + 3 * small, [Answer.UNKNOWN] * 4
    for tries in range(1, 5):
        assert down.run() <= 2 and len(down.up.gets) == tries and [each["state"] for each in down.states()["later"]] == ["no_room", "coming"]
        down.up.homes.relay.advance(15 * 2 ** tries - 1)
        assert down.run() <= 1 and len(down.up.gets) == tries  # At most the one that rests is looked at again.
        down.up.homes.relay.advance(1)
    down.run()
    assert [each["name"] for each in down.states()["later"]] == ["film.mov"]


def test_who_asks_again_does_not_wait_for_the_rest(down, small):
    down.write(("film.mov", _data(2 * small)))
    down.room.free = 0
    down.run()
    down.room.free, uid = 1 << 40, _came(down.up)[0].id
    with down.engine.begin() as conn:
        mail_comes_down.wanted(conn, uid, [0], mail._now())
    down.run()
    assert down.states()["later"] == []


def test_whoever_asks_every_few_seconds_wipes_nobodys_pause(down, small):
    """`vibe inbox fetch` asks for all of them again and again while it waits."""
    down.write(("film.mov", _data(9 * small)), ("report.pdf", _data(2 * small)))
    down.room.free, down.up.gives = mail_comes_down.FREE + 3 * small, [Answer.UNKNOWN]
    down.run()
    assert len(down.up.gets) == 1 and [each["state"] for each in down.states()["later"]] == ["no_room", "coming"]

    def asks():
        with down.engine.begin() as conn:
            mail_comes_down.wanted(conn, _came(down.up)[0].id, [0, 1], down.up.homes.relay.now)

    for _ in range(10):
        asks()
        assert down.run() == 0 and len(down.up.gets) == 1
        down.up.homes.relay.advance(2)
    down.room.free = 1 << 40
    asks()  # Now there is room: that one goes at once, and the other still has its own time.
    down.run()
    assert len(down.up.gets) == 10 and [each["name"] for each in down.states()["later"]] == ["report.pdf"]
    down.up.homes.relay.advance(11)
    down.run()
    assert down.states()["later"] == []


def test_without_room_until_the_end_it_says_why_it_is_gone(down, small):
    down.write(("a.bin", _data(small)))
    down.room.free = 0
    down.run()
    down.up.homes.relay.advance(8 * 86_400)
    down.run()
    later, = down.states()["later"]
    assert later["state"] == "gone" and later["no_room"] is True


def test_another_key_of_ours_ends_them_for_good(down, small):
    down.write(("a.bin", _data(small)))
    with down.up.homes.services["Two"].engine.begin() as conn:
        c = models.mail_letters.c
        facts = json.loads(conn.scalar(select(c.enclosed).where(c.enclosed.is_not(None))))
        facts["later"]["key"] = "x" * 43
        conn.execute(models.mail_letters.update().where(c.enclosed.is_not(None)).values(enclosed=json.dumps(facts)))
    down.run()
    assert down.states()["later"][0]["state"] == "again" and not down.up.gets


def test_what_comes_by_itself_fits_into_the_day_and_the_rest_waits(down, small, monkeypatch):
    monkeypatch.setattr(mail_fetch, "PER_DAY", 2 * small)
    down.write(("a.bin", _data(small)), ("b.bin", _data(2 * small)), ("c.bin", _data(small)))
    assert [each["state"] for each in down.states()["later"]] == ["coming", "waits", "coming"]
    down.run()
    with down.up.homes.services["Two"].engine.begin() as conn:
        number = conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=_came(down.up)[0].id))
        said = mail_box.fetch(conn, "bob", address=None, number=number, now=down.up.homes.relay.now)
    assert [each["state"] for each in said["later"]] == ["coming"] and len(said["files"]) == 2
    down.run()
    assert down.states()["later"] == []


@pytest.mark.parametrize("state,code", [("coming", 75), ("no_room", 75), ("waits", 0), ("again", 0), ("program", 0), ("gone", 0)])
def test_whoever_waits_for_files_waits_on_while_one_of_them_comes_by_itself(monkeypatch, capsys, state, code):
    """A Watch on `vibe inbox fetch` ends with 0. One that waits for room goes on by itself, so it is not the end."""
    from vibe import cli_box, internal_client

    later = [dict(n=0, name="a.bin", size=5, state=state, **(dict(need=7) if state == "no_room" else {})), dict(n=1, name="b.bin", size=5, state="gone")]
    monkeypatch.setattr(cli_box, "_WAIT_SECONDS", 0)
    monkeypatch.setattr(internal_client, "control_request_sync", lambda *args, **kwargs: dict(exit_code=0, payload=dict(number=3, files=[], later=later, until="2026-12-30T00:00:00+00:00")))
    assert cli_box._cmd_fetch(SimpleNamespace(address="alice@one/3")) == code
    said = capsys.readouterr()
    assert "a.bin" in said.out and said.err == ("Not all of them yet.\n" if code else "")


def test_a_strangers_files_wait_for_a_word_and_his_programs_for_nobody(down, small):
    from tests.test_mail_strangers import _open, _yes

    homes = down.up.homes  # noqa: F811
    for name in ("One", "Two"):
        with homes.services[name].engine.begin() as conn:
            conn.execute(models.mail_friends.delete())
    _open(homes)
    letter = down.up.write(("a.pdf", _data(small)), ("tool.exe", b"MZ"), stranger=True)
    assert _yes(homes, "One", letter.envelope.id) == "sending"
    down.up.run()
    homes.tick("One"), homes.tick("Two")
    assert [each["state"] for each in down.states()["later"]] == ["waits", "program"] and down.run() == 0
    uid = _came(down.up)[0].id
    with homes.services["Two"].engine.begin() as conn:
        mail_comes_down.wanted(conn, uid, [0, 1], homes.relay.now)
    down.run()
    assert [each["name"] for each in down.states()["files"]] == ["a.pdf"] and [each["state"] for each in down.states()["later"]] == ["program"]


@pytest.mark.parametrize("own", [False, True])
def test_a_strangers_letter_that_turns_out_to_be_from_his_own_avibe_has_all_of_its_files(down, small, monkeypatch, own):
    """Beside a contact's, of which only what fits into the day comes by itself."""
    from core import mail_friends as grants, mail_own
    from tests.test_mail_strangers import _open, _yes

    homes = down.up.homes  # noqa: F811
    monkeypatch.setattr(mail_fetch, "PER_DAY", 2 * small)
    for name in ("One", "Two"):
        with homes.services[name].engine.begin() as conn:
            conn.execute(models.mail_friends.delete())
    _open(homes)
    letter = down.up.write(("a.bin", _data(small)), ("b.bin", _data(5 * small)), stranger=True)
    assert _yes(homes, "One", letter.envelope.id) == "sending"
    down.up.run()
    homes.tick("One"), homes.tick("Two")
    assert [each["state"] for each in down.states()["later"]] == ["waits", "waits"]
    book, peer = grants.Friends(homes.store("Two")), homes.relay.keys["One"]
    if own:
        mail_own.OwnAvibes(book).meet(peer, open_door=True)
    else:
        book.add(peer, "alice")
    assert [each["state"] for each in down.states()["later"]] == ["coming", "coming" if own else "waits"]
    down.run()
    assert [each["name"] for each in down.states()["later"]] == ([] if own else ["b.bin"])


def test_a_letter_of_his_own_avibe_has_all_of_its_files(down, small, monkeypatch):
    monkeypatch.setattr(mail_fetch, "PER_DAY", small)
    with down.up.homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(added_by="@own", same_owner=True))
    down.write(("a.bin", _data(small)), ("b.bin", _data(5 * small)))
    assert [each["state"] for each in down.states()["later"]] == ["coming", "coming"]


def test_a_block_ends_what_is_on_its_way(down, small):
    down.write(("a.bin", _data(3 * small)))
    with down.up.homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(quiet="blocked"))
    down.run()
    assert not down.up.gets and down.states()["later"][0]["state"] == "gone"


def test_a_new_pairing_takes_no_facts_away(down, small):
    """The deputy, 12-30: it empties the work table. The files on his disk, and that the letter has them, stay."""
    down.write(("a.bin", _data(small)))
    down.run()
    with down.up.homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_friend_work.delete())
    assert [each["name"] for each in down.states()["files"]] == ["a.bin"] and down.states()["text"] == "Here they are."


def _wish(down):
    with down.up.homes.services["Two"].engine.connect() as conn:
        raw = conn.scalar(select(models.mail_friend_work.c.payload_json).filter_by(kind=mail_comes_down.AVIBES.kind))
        return json.loads(raw) if raw else None


def _lost(down, monkeypatch, times):
    """avibe.bot does not hear that a file is here, so many times."""
    from core.mail_relay import Failure, Relay, RelayError

    said, done = [], Relay.done_files

    def hears(self, *args):
        said.append(args[-1])
        if len(said) <= times:
            raise RelayError(Failure.NETWORK)
        return done(self, *args)

    monkeypatch.setattr(Relay, "done_files", hears)
    return said


def test_that_a_file_is_here_is_said_until_avibe_bot_has_heard_it(down, small, monkeypatch):
    """Else its sender is told after seven days that nobody has said to have it."""
    said = _lost(down, monkeypatch, 3)
    down.write(("a.bin", _data(small)), ("b.bin", _data(small)))
    down.run()
    assert down.states()["later"] == [] and said == [0, 1] and [one["n"] for one in _wish(down)["owed"]] == [0, 1]
    for _ in range(4):
        down.up.homes.relay.advance(700)
        down.run()
    assert said == [0, 1, 0, 1, 0] and _wish(down) is None and not down.up.lies
    down.up.homes.relay.advance(700)
    down.run()
    assert len(said) == 5


def test_what_is_still_to_be_said_outlives_another_wish_and_holds_up_nothing(down, small, monkeypatch):
    said = _lost(down, monkeypatch, 1)
    down.write(("a.bin", _data(small)))
    down.run()
    uid = _came(down.up)[0].id
    with down.up.homes.services["Two"].engine.begin() as conn:
        mail_fetch.want(conn, uid, [5], mail._now(), mail_comes_down.AVIBES)  # Of a page left open.
    assert [one["n"] for one in _wish(down)["owed"]] == [0]
    down.write(("c.bin", _data(small)))
    down.run()
    assert all(not row["later"] for row in [down.states()]) and said[:2] == [0, 0]


def test_it_is_said_no_more_when_its_days_are_over_or_our_pair_is_another(down, small, monkeypatch):
    said = _lost(down, monkeypatch, 99)
    down.write(("a.bin", _data(small)))
    down.run()
    down.up.homes.relay.advance(8 * 86400)
    down.run()
    assert len(said) == 1 and _wish(down) is None


def _old(path):
    os.utime(path, (time.time() - 7200,) * 2)


def test_what_lies_half_here_goes_once_nobody_waits_for_it(down, small):
    down.write(("film.mov", _data(5 * small)))
    down.up.gives = [None, None, Answer.UNKNOWN]
    down.run()
    half, = down.files.glob("*/.coming-*")
    engine = down.up.homes.services["Two"].engine
    _old(half)
    mail_files.sweep(engine)
    assert half.exists()  # It is on its way.
    with engine.begin() as conn:  # He has unbound this Avibe.
        conn.execute(models.mail_friend_work.delete())
    os.utime(half)
    mail_files.sweep(engine)
    assert half.exists()  # Too young: a step may be at it.
    _old(half)
    beside = half.parent / "report.pdf"
    beside.write_bytes(b"his")
    _old(beside)
    mail_files.sweep(engine)
    assert not half.exists() and beside.read_bytes() == b"his"


def test_a_row_that_nobody_can_read_ends_no_sweep(down, small):
    """The files of a deleted letter go all the same, and what lies half there of the one that cannot be read stays."""
    down.write(("film.mov", _data(5 * small)))
    down.up.gives = [None, None, Answer.UNKNOWN]
    down.run()
    half, = down.files.glob("*/.coming-*")
    gone = down.files / "01MAC7J3G0DELETEDLETTER000"
    gone.mkdir()
    _old(half), _old(gone)
    engine = down.up.homes.services["Two"].engine
    with engine.begin() as conn:
        conn.execute(models.mail_friend_work.update().filter_by(kind=mail_comes_down.AVIBES.kind).values(payload_json="no json"))
    mail_files.sweep(engine)
    assert half.exists() and not gone.exists()


def test_days_that_end_within_a_piece_leave_nothing_half(down, small, monkeypatch):
    down.write(("film.mov", _data(5 * small)))
    lane, fetched = type(down), type(down)._fetched

    def late(self, *args):
        data = fetched(self, *args)
        if len(down.up.gets) == 2:
            down.up.homes.relay.advance(7 * 86400)
        return data

    monkeypatch.setattr(lane, "_fetched", late)
    down.run()
    halves = list(down.files.glob("*/.coming-*"))
    assert down.states()["later"][0]["state"] == "gone" and _wish(down) is None
    for half in halves:
        _old(half)
    mail_files.sweep(down.up.homes.services["Two"].engine)
    assert halves and not list(down.files.glob("*/.coming-*"))
