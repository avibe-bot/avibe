"""The way up of a letter's files (contract, part F, 11 to 16b): two real services, avibe.bot and the store as stand-ins (tests/mail_files_double.py).

What a break, a sleep, a restart, a changed file, a changed key or a full store does to the letter, and that it never goes without what it names."""
import asyncio
import json
import os
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core import mail_enclosed, mail_exchange, mail_goes_up, mail_goes_up_lane as lane, mail_sources
from core.mail_enclosed import Enclosed
from core.mail_goes_up import Parcel
from core.mail_store import Answer
from core.ulid import ulid
from storage import models
from tests.mail_files_double import Files
from tests.test_mail_exchange import homes as homes
from vibe.mail_pieces import PIECE


async def _run_sync(call):
    return call()


@pytest.fixture
def up(homes, monkeypatch, tmp_path):  # noqa: F811
    """Two friends, a folder with files, and the lane of the one who sends."""
    homes.start()
    made = Files(homes, monkeypatch)
    folder = tmp_path / "work"
    folder.mkdir()
    exchange = SimpleNamespace(engine=None, service=None, stopped=False, beside=[], supervisor=SimpleNamespace(run_sync=_run_sync, notify_lane_after=lambda *a: made.waits.append(a[1])))
    goes = lane.GoesUp(exchange)
    exchange.service, made.waits, made.lane, made.homes = homes.services["One"], [], goes, homes
    exchange.engine = goes.engine = exchange.service.engine
    monkeypatch.setattr(goes, "engine", exchange.engine)

    def write(*files, to="bob", stranger=False, body="Here they are."):
        """As the command will do it: summed first, then the letter with what it names, in one transaction."""
        homes.use("One")
        paths = []
        for name, data in files:
            path = folder / name
            path.write_bytes(data)
            paths.append(path)
        sources = tuple(mail_sources.take(str(path)) for path in paths)
        text = mail_enclosed.written(body, [Enclosed(path.name, source.size, source.sha256) for path, source in zip(paths, sources)])
        parcel = Parcel(ulid(homes.relay.now), tuple(path.name for path in paths), sources) if files else None
        store, peer = homes.store("One"), homes.relay.keys["Two"]
        if stranger:
            return store.queue_stranger("ses_alice", peer, to, "", text, epoch=homes.services["One"]._scope[0].pairing_epoch, parcel=parcel)
        return store.queue("ses_alice", peer, to, "", text, parcel=parcel)

    def run(steps=60, hands=lane.HANDS):
        """The lane, until it has nothing more to do now."""
        homes.use("One")
        for done in range(steps):
            items, _ = goes.scan(limit=8, occupied=frozenset(set(lane.HANDS) - set(hands)), cursor=None)
            if not items:
                return done
            for item in items:
                asyncio.run(goes.process(item))
        raise AssertionError("it never rests")

    def said(letter):
        with homes.services["One"].engine.connect() as conn:
            raw = conn.scalar(select(models.mail_friend_work.c.payload_json).filter_by(kind=mail_goes_up.KIND, slot=letter.envelope.id))
            return json.loads(raw) if raw else None

    made.write, made.run, made.said, made.folder = write, run, said, folder
    made.state = lambda letter: homes.outcome("One", letter.letter_id)
    return made


@pytest.fixture
def small(monkeypatch):
    """Pieces of a kilobyte, so that a file has many and the test has none of 16 MiB."""
    import tests.mail_files_double as double
    from vibe import mail_pieces

    sealed = lambda length: 48 + 65_536 * -(-(314 + length) // 65_536)
    monkeypatch.setattr(mail_pieces, "PIECE", 100_000)
    monkeypatch.setattr(mail_sources, "PIECE", 100_000)
    monkeypatch.setattr(mail_enclosed, "PIECE", 100_000)
    monkeypatch.setattr(double, "FULL", sealed(100_000))
    return 100_000


def _data(length):
    return os.urandom(1000) * (length // 1000) + b"x" * (length % 1000)


def _tick(up, *names):
    for name in names:
        up.homes.tick(name)


def test_a_letter_waits_for_its_files_and_then_goes(up, small):
    data = _data(3 * small + 5)
    letter = up.write(("report.pdf", data), ("empty.txt", b""))
    assert letter.state == up.state(letter) == "files"
    _tick(up, "One")
    assert up.state(letter) == "files" and not up.homes.relay.rows  # No exchange takes it.
    up.run()
    assert up.state(letter) == "waiting" and len(up.puts) == len(set(up.puts)) == 5
    source = mail_sources.take(str(up.folder / "report.pdf"))
    first, second = up.read("One", letter.letter_id)
    key = up.homes.relay.keys["Two"].key_id.encode()
    assert [each[:3] for each in first] == [(key, source.sha256.encode(), str(n).encode()) for n in range(4)] and len(second) == 1
    _tick(up, "One", "Two")
    came, = up.homes.received()
    assert mail_enclosed.apart(came.body) == ("Here they are.", [Enclosed("report.pdf", len(data), source.sha256), Enclosed("empty.txt", 0, mail_sources.take(str(up.folder / "empty.txt")).sha256)])
    _tick(up, "One")
    assert up.state(letter) == "taken"
    up.run()
    assert up.said(letter) is None and up.lies  # What went is the receiver's to fetch.


def test_a_break_puts_only_what_is_not_there(up, small):
    """The answer is lost, the line is cut, the place is taken: each is asked about and nothing is counted as gone that is not."""
    letter = up.write(("film.mov", _data(6 * small)))
    up.says = [("lost", "it lies there"), Answer.UNKNOWN, Answer.ASK, Answer.NOT_NOW]
    up.run()
    assert up.state(letter) == "files" and up.said(letter)["tries"] and up.said(letter)["gone"] <= 6 * small
    for _ in range(6):
        up.homes.relay.advance(700)
        up.run()
    # The first lay there and was not sent twice; the three that nobody had were, also the one that the store had said yes to.
    assert up.state(letter) == "waiting" and len(up.lies) == 6 and len(up.puts) == 9 and up.said(letter)["gone"] == 6 * small


def test_a_store_that_says_yes_and_has_it_not_is_found_out(up, small):
    letter = up.write(("film.mov", _data(2 * small)))
    up.says = [Answer.ASK]
    up.run()
    assert up.state(letter) == "files" and up.asked.count("whole") == 2 and up.waits[-1] == 5
    up.homes.relay.advance(6)
    up.run()
    assert up.state(letter) == "waiting" and len(up.puts) == 3


def test_a_disk_that_does_not_answer_is_left_and_the_next_letter_goes(up, small, monkeypatch):
    from core.folder_health import FolderTimeout

    real, hangs = mail_sources.read_folder_sync, []

    def slow(folder, call, **more):
        if hangs and "a.bin" in str(call.args[0]):
            hangs.append(more["timeout"])
            raise FolderTimeout("disk", started=True, seconds=30)
        return real(folder, call, **more)

    monkeypatch.setattr(mail_sources, "read_folder_sync", slow)
    first, second = up.write(("a.bin", _data(small))), up.write(("b.bin", _data(small)))
    hangs.append(0)
    up.run()
    assert hangs[1:] == [30.0] and up.state(first) == "files" and up.said(first)["why"]["word"] == "no_such_file" and up.state(second) == "waiting"


def test_a_hundred_small_files_ask_for_no_more_than_they_have_to(up, small):
    letter = up.write(*((f"{n}.txt", b"%d" % n) for n in range(100)), body="x")
    up.run(steps=300)
    assert len(up.lies) == 60 and up.state(letter) == "files"  # The minute is full.
    for _ in range(4):
        up.homes.relay.advance(61)
        up.run(steps=300)
    assert up.state(letter) == "waiting" and up.asked.count("put") == 100 == len(up.puts) and up.asked.count("whole") == 2 and up.asked.count("begin") == 1


def test_the_minute_is_full_and_nothing_is_lost(up, small):
    letter = up.write(("a.bin", _data(3 * small)))
    up.no["put"] = 429, {"error": "rate_limited"}
    up.run()
    assert up.waits[-1] == 73
    up.homes.relay.advance(80)
    up.run()
    assert up.state(letter) == "waiting" and len(up.puts) == 3


def test_the_pauses_grow_and_end_when_something_arrives(up, small):
    letter = up.write(("film.mov", _data(small)))
    seen = []
    up.says = [Answer.UNKNOWN] * 6
    for _ in range(6):
        up.run()
        with up.homes.services["One"].engine.connect() as conn:
            due = conn.scalar(select(models.mail_friend_work.c.due_at).filter_by(kind=mail_goes_up.KIND))
        seen.append(round(up.waits[-1]))
        up.homes.relay.now = mail_exchange.mail.datetime.fromisoformat(due)
    assert seen == [5, 30, 120, 600, 600, 600]
    up.run()
    assert up.state(letter) == "waiting" and up.said(letter)["tries"] == 0


def test_what_broke_stands_in_the_log_once_and_never_where(up, small, caplog):
    caplog.set_level("INFO", logger=lane.__name__)
    letter = up.write(("secret name.mov", _data(2 * small)))
    up.says = [Answer.NOT_NOW] * 3 + [Answer.ASK, Answer.NO_WAY]
    for _ in range(5):
        up.run()
        up.homes.relay.advance(700)
    said = [line for line in caplog.messages if line.startswith("The files of a letter wait")]
    assert said == ["The files of a letter wait: a stand-in says not now", "The files of a letter wait: a stand-in says no way"]
    assert up.said(letter)["why"] == {"word": "store_unknown"} and up.waits[-1] == 3600 and "secret" not in caplog.text


def test_an_error_that_nobody_expected_says_its_kind_alone(up, small, monkeypatch, caplog):
    caplog.set_level("INFO", logger=lane.__name__)
    letter = up.write(("a.bin", _data(small)))
    monkeypatch.setattr(lane.mail_sources, "read", lambda *a: (_ for _ in ()).throw(RuntimeError("/Users/li/secret")))
    up.run()
    assert "The files of a letter wait: RuntimeError" in caplog.messages and "secret" not in caplog.text and up.state(letter) == "files"


def test_after_a_restart_it_is_asked_what_lies_there(up, small):
    letter = up.write(("film.mov", _data(4 * small)))
    for _ in range(3):
        asyncio.run(up.lane.process(SimpleNamespace(partition_key="oldest")))
    assert len(up.lies) == 2
    up.lane.known.clear()  # All that a process knows.
    up.run()
    assert up.state(letter) == "waiting" and len(up.puts) == 4


def test_a_file_that_changed_ends_the_letter_and_what_lies_there(up, small):
    letter = up.write(("plan.txt", _data(4 * small)))
    for _ in range(3):
        asyncio.run(up.lane.process(SimpleNamespace(partition_key="oldest")))
    assert up.lies
    path = up.folder / "plan.txt"
    path.write_bytes((data := path.read_bytes())[:-1] + bytes([data[-1] ^ 1]))  # Never by chance what stood there.
    up.run()  # Each piece is compared when it is read: the first three are as they were, the last is not.
    assert up.state(letter) == "file_changed" and up.said(letter) == {"why": {"word": "file_changed", "name": "plan.txt"}, "gone": 3 * 100_000}
    assert not up.lies and not up.rows and up.asked[-1] == "drop"
    _tick(up, "One")
    assert not up.homes.relay.rows


def test_a_file_that_is_not_there_now_waits(up, small):
    """A disk that was pulled out: nobody can tell that from a file that was deleted."""
    letter = up.write(("a.bin", _data(small)))
    path = up.folder / "a.bin"
    data = path.read_bytes()
    path.unlink()
    up.run()
    assert up.state(letter) == "files" and up.said(letter)["why"] == {"word": "no_such_file", "name": "a.bin"} and up.waits[-1] == 600
    path.write_bytes(data)
    up.homes.relay.advance(700)
    up.run()
    assert up.state(letter) == "waiting" and up.said(letter)["why"] is None


@pytest.mark.parametrize("word, status", [("receiver_full", 409), ("store_full", 409), ("day_full", 429)])
def test_no_room_is_no_end(up, small, word, status):
    letter = up.write(("a.bin", _data(small)))
    up.no["begin"] = status, {"error": word}
    up.run()
    assert up.state(letter) == "files" and up.said(letter)["why"] == {"word": word} and up.waits[-1] >= 600
    up.homes.relay.advance(700)
    up.run()
    assert up.state(letter) == "waiting"


def test_who_cannot_take_files_gets_no_letter_that_names_some(up, small):
    letter = up.write(("a.bin", _data(small)))
    up.can.discard("Two")
    up.run()
    assert up.state(letter) == "takes_no_files" and not up.puts


def test_who_has_no_mailbox_any_more_ends_it_at_once(up, small, monkeypatch):
    letter = up.write(("a.txt", b"x"))
    monkeypatch.setattr(up.homes.relay, "live", lambda name: name != "Two")
    up.run()
    assert up.state(letter) == "no_mailbox" and not up.asked and not up.rows


def test_seven_days_and_it_is_given_up(up, small):
    letter = up.write(("a.bin", _data(small)))
    up.says = [Answer.NOT_NOW] * 100
    for _ in range(8):
        up.run()
        up.homes.relay.advance(86_400)
    up.run()
    assert up.state(letter) == "not_up" and not up.rows


def test_taken_back_on_its_way(up, small):
    from core import mail_box

    letter = up.write(("a.bin", _data(4 * small)))
    for _ in range(3):
        asyncio.run(up.lane.process(SimpleNamespace(partition_key="oldest")))
    with up.homes.services["One"].engine.begin() as conn:
        number = conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=letter.envelope.id))
        assert mail_box.withdraw(conn, "alice", number)["ok"]
    puts = len(up.puts)
    up.run()
    assert len(up.puts) == puts and not up.lies and up.said(letter) is None


def test_a_slow_letter_stops_no_quick_one(up, small):
    """The long one is first. The short one goes beside it and is through while the long one has only begun."""
    long, short = up.write(("film.mov", _data(12 * small))), up.write(("note.txt", b"hello"))
    for turn in range(3):
        for hand in lane.HANDS:
            asyncio.run(up.lane.process(SimpleNamespace(partition_key=hand)))
    assert up.state(short) == "waiting" and up.state(long) == "files" and 1 <= len(up.lies) - 1 <= 4


def test_one_that_rests_holds_up_nobody(up, small):
    waits, goes = up.write(("a.bin", _data(small))), up.write(("b.bin", _data(small)))
    (up.folder / "a.bin").unlink()
    up.run(hands=("oldest",))
    assert up.state(waits) == "files" and up.state(goes) == "waiting"


@pytest.mark.parametrize("steps", [0, 3, None], ids=["before", "in the middle", "when all is there"])
def test_a_new_key_of_the_receiver_ends_it_as_it_ends_every_letter(up, small, steps):
    """Nobody follows a new key without being asked. What lies there for the old one goes, and nothing leaves."""
    from tests.test_mail_strangers import _pair
    from vibe import mail_cli

    letter, homes = up.write(("a.bin", _data(5 * small))), up.homes  # noqa: F811
    if steps is None:
        up.run()
        assert up.state(letter) == "waiting"
    for _ in range(steps or 0):
        asyncio.run(up.lane.process(SimpleNamespace(partition_key="oldest")))
    assert bool(up.lies) == (steps != 0)
    homes.relay.keys["Two"] = replace(homes.relay.keys["Two"], **_pair())
    up.run()
    homes.tick("One")
    up.run()
    assert up.state(letter) == "key_changed" and not up.lies and not up.rows and not homes.relay.rows
    assert mail_cli.outgoing_outcome({"state": "files", "reason": None}) == "files"  # And one that waits is no error.


def test_a_strangers_letter_asks_first_and_not_a_byte_goes_before(up, small):
    from tests.test_mail_strangers import _open, _yes

    homes = up.homes  # noqa: F811
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friends.delete())
    _open(homes)
    letter = up.write(("a.bin", _data(small)), stranger=True)
    assert letter.state == "asks" and up.state(letter) == "asks_stranger"
    up.run()
    assert not up.asked and not up.puts
    homes.relay.advance(3 * 86_400)
    assert _yes(homes, "One", letter.envelope.id) == "sending"
    assert up.state(letter) == "files" and up.said(letter)["until"] == (homes.relay.now + timedelta(days=7)).isoformat()
    up.run()
    assert up.state(letter) == "waiting" and up.puts


@pytest.mark.parametrize("unpaired", [False, True], ids=["cleared by an older version", "unpaired under an older version"])
def test_a_letter_whose_files_nobody_knows_any_more_ends(up, small, unpaired):
    letter = up.write(("a.bin", _data(small)))
    with up.homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friend_work.delete().filter_by(kind=mail_goes_up.KIND))
        if unpaired:  # What the reset of rc48 leaves of it: it ends the states it knows, and takes the pairing from every row.
            conn.execute(models.mail_outbox.update().values(backend_origin=None, local_instance_id=None, peer_json=None, target_id=None, request=None, receipt=None))
    up.run()
    assert up.state(letter) == "failed"


def test_switched_off_here_what_is_under_way_rests_and_goes_on_later(up, small):
    from vibe.cli_box import _going_up

    letter, row, engine = up.write(("film.mov", _data(6 * small))), models.state_meta, up.homes.services["One"].engine
    with pytest.raises(AssertionError, match="never rests"):
        up.run(2)
    before = len(up.puts)
    assert 0 < before < 6
    with engine.begin() as conn:
        conn.execute(row.insert().values(key="letters.files", value_json="false", updated_at="now"))
    assert up.run() == 0 and len(up.puts) == before and up.state(letter) == "files"
    with engine.connect() as conn:
        way = mail_goes_up.standing(conn, letter.envelope.id, 6 * small)["up"]
    assert way["why"] == "files_off" and "is switched off on this one. They go on by themselves once it is on again." in _going_up(dict(way, until=None))
    with engine.begin() as conn:
        conn.execute(row.delete().where(row.c.key == "letters.files"))
    up.run()
    assert up.state(letter) == "waiting" and len(up.puts) == 6


def test_asleep_it_does_nothing(up, small, monkeypatch):
    letter = up.write(("a.bin", _data(small)))
    monkeypatch.setattr(mail_goes_up, "OPEN", False)
    assert up.run() == 0 and up.state(letter) == "files" and not up.asked


assert PIECE == 16 << 20
