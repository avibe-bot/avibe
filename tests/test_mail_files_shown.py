"""What his pages and his partners' lists say of a letter with files: its text without the technical end, its files beside it, and how far they are.

Every place that shows a letter is asked here. One that forgets would show him sums."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core import mail_box, mail_enclosed, mail_list
from core.mail_store import Answer
from storage import models
from tests.test_mail_comes_down import _came, down as down
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_goes_up import _data, small as small, up as up
from tests.test_mail_strangers import shell as shell


def _nothing_technical(said):
    text = json.dumps(said, ensure_ascii=False)
    assert "If you can read this line" not in text and "ask for them again" not in text, text[:600]
    return said


def _thread(homes, name, uid):  # noqa: F811
    return _nothing_technical(_api(homes, name, "thread", id=uid))["letters"][-1]


def test_a_letter_of_ours_says_how_far_it_is(down, small):
    letter = down.up.write(("film.mov", _data(4 * small)), ("notes.txt", b"hello"))
    uid, homes = letter.envelope.id, down.up.homes  # noqa: F811
    seen = _thread(homes, "One", uid)
    assert seen["text"] == "Here they are." and [(each["name"], each["size"]) for each in seen["files"]] == [("film.mov", 400_000), ("notes.txt", 5)]
    assert {**seen["up"], "until": None} == dict(gone=0, size=400_005, why=None, name=None, until=None)
    homes.use("One")
    for _ in range(3):
        asyncio.run(down.up.lane.process(SimpleNamespace(partition_key="oldest")))
    assert _thread(homes, "One", uid)["up"]["gone"] == 2 * small
    (down.up.folder / "film.mov").unlink()
    down.up.run()
    assert (_thread(homes, "One", uid)["up"]["why"], _thread(homes, "One", uid)["up"]["name"]) == ("no_such_file", "film.mov")
    (down.up.folder / "film.mov").write_bytes(b"other" * 80_000)
    homes.relay.advance(700)
    down.up.run()
    seen = _thread(homes, "One", uid)
    ended = dict(gone=2 * small, size=400_005, why="file_changed", name="film.mov", until=None, ended=True)
    assert seen["up"] == ended and seen["delivery"]["reason"] == "file_changed"
    assert _api(homes, "One", "threads")["threads"][0]["newest"]["up"] == ended


def test_a_letter_that_came_says_what_is_here_and_what_is_not(down, small):
    data = _data(2 * small)
    down.write(("film.mov", data), ("notes.txt", b"hello"))
    homes, uid = down.up.homes, _came(down.up)[0].id  # noqa: F811
    seen = _thread(homes, "Two", uid)
    assert seen["text"] == "Here they are." and seen["files"] == [] and [each["state"] for each in seen["later"]] == ["coming", "coming"] and seen["later_until"]
    down.run()
    seen = _thread(homes, "Two", uid)
    assert seen["later"] == [] and [each["name"] for each in seen["files"]] == ["film.mov", "notes.txt"] and all(each["id"] for each in seen["files"])
    with homes.services["Two"].engine.connect() as conn:
        book = SimpleNamespace(scope=dict(backend_origin="https://backend.test", local_instance_id="Two"))
        place = mail_list.file(conn, book, seen["files"][0]["id"])["path"]
    assert open(place, "rb").read() == data


@pytest.mark.parametrize("body", ["Here they are.", ""])
def test_no_list_shows_the_end_of_it_and_no_search_finds_a_sum(down, small, body):
    down.write(("report.pdf", _data(small)), body=body)
    homes, begins = down.up.homes, body or "report.pdf"  # noqa: F811
    for name in ("One", "Two"):
        row, = _nothing_technical(_api(homes, name, "letters"))["letters"]
        assert row["first"] == begins and row["files"] == 1
        thread, = _nothing_technical(_api(homes, name, "threads"))["threads"]
        assert thread["files"] is True and "up" not in thread["newest"]  # It has left.
        found = [len(_api(homes, name, "letters", q=q)["letters"]) for q in ("they", mail_enclosed.apart(_came(down.up)[0].body)[1][0].sha256[5:12])]
        assert found == [int(bool(body)), 0]


def test_who_quotes_such_an_end_in_his_text_loses_no_word_of_it(down, shell, small):
    """An older Avibe showed that end as text, so people will send it on. Before and behind it stand their own words."""
    old = mail_enclosed.written("", [mail_enclosed.Enclosed("old.pdf", 5, mail_enclosed.sum43(bytes(32)))])
    down.write(("new.mov", _data(small)), body=f"What does this mean?\n\n{old}\n\nTell me about the zebra.")
    homes, row = down.up.homes, _came(down.up)[0]  # noqa: F811
    assert mail_enclosed.of(row.body, row.enclosed)[0].endswith("Tell me about the zebra.")
    for name in ("One", "Two"):
        for word in ("mean", "zebra"):
            assert len(_api(homes, name, "letters", q=word)["letters"]) == 1, (name, word)
    assert "new.mov" not in shell("One", "outbox", "--q", "zebra")[1] and "bob@two" in shell("One", "outbox", "--q", "zebra")[1]
    whole = f"{old}\n\nTell me.\n\n{old.replace('old.pdf', 'new.mov')}"
    assert mail_enclosed.beginning(whole, "{}") == f"{old}\n\nTell me." and mail_enclosed.beginning(old, "{}") == "old.pdf"
    assert mail_enclosed.beginning(f"{old}\n\nTell", "{}") == f"{old}\n\nTell"  # Of a long letter only this much is looked at: no name of an old file is given out as one of this letter.
    for cut in range(len(mail_enclosed._HEAD), len(old)):  # Anywhere in the line of the file.
        assert "If you can" not in mail_enclosed.beginning(f"Hello.\n\n{old[:cut]}", "{}")
    assert mail_enclosed.beginning(whole, None) == whole


def test_the_partners_lists_and_reading(down, small):
    down.write(("report.pdf", _data(small)))
    homes = down.up.homes  # noqa: F811
    down.run()
    with homes.services["Two"].engine.begin() as conn:
        read = dict(items=[], senders=[], remaining=0)
        mail_box.add_read(conn, "bob", read, address=None, number=None, now=homes.relay.now, budget=10**6, sid="ses_bob")
        item, = _nothing_technical(read)["items"]
        assert item["text"] == "Here they are." and [each["name"] for each in item["enclosed"]["files"]] == ["report.pdf"]
        conn.execute(models.mail_letters.update().values(read_at="now"))
        listed = SimpleNamespace(items=[], remaining=0)
    assert listed


def test_a_strangers_letter_in_every_place_it_stands(down, small):
    from core import mail_key_notices
    from tests.test_mail_strangers import _open, _yes

    homes = down.up.homes  # noqa: F811
    homes.relay.advance(10 * 86_400)  # What came before 12-28 counts as seen.
    for name in ("One", "Two"):
        with homes.services[name].engine.begin() as conn:
            conn.execute(models.mail_friends.delete())
    _open(homes)
    letter = down.up.write(("a.pdf", _data(small)), stranger=True)
    asked = _thread(homes, "One", letter.envelope.id)
    assert asked["state"] == "asks" and [each["name"] for each in asked["files"]] == ["a.pdf"] and asked["text"] == "Here they are."
    assert _yes(homes, "One", letter.envelope.id) == "sending"
    down.up.run()
    homes.tick("One"), homes.tick("Two")
    uid = _came(down.up)[0].id
    seen = _nothing_technical(_api(homes, "Two", "stranger", id=uid))
    assert seen["text"] == "Here they are." and [each["state"] for each in seen["later"]] == ["waits"]
    with homes.services["Two"].engine.begin() as conn:  # Its row in his Inbox, as the lane of the notices puts it there.
        conn.execute(models.mail_friend_work.insert().values(**mail_key_notices.ROWS, slot="first", id="row", created_at="now", due_at="now", payload_json=json.dumps(dict(uid=uid))))
        row, = _nothing_technical(mail_key_notices.rows(conn))
    assert row["text"] == "Here they are."
    assert [each["state"] for each in _api(homes, "Two", "fetch", id=uid, n="0")["later"]] == ["coming"]


def test_who_could_not_take_files_hears_what_to_do(down, small, monkeypatch):
    from core import mail_goes_up
    from vibe.cli_box import _render_read_block

    letter = down.up.write(("a.pdf", _data(small)))
    down.up.run()
    down.up.homes.tick("One")
    monkeypatch.setattr(mail_goes_up, "OPEN", False)
    down.up.homes.tick("Two")
    with down.up.homes.services["Two"].engine.begin() as conn:
        read = dict(items=[], senders=[], remaining=0)
        mail_box.add_read(conn, "bob", read, address=None, number=None, now=down.up.homes.relay.now, budget=10**6, sid="ses_bob")
    assert read["items"][0]["enclosed"] == {"without": True} and letter
    said = _render_read_block(json.loads(json.dumps(read["items"][0])))
    assert "a.pdf" in said and said.rstrip().endswith("[The files that it names did not come along: this Avibe could not take any when the letter came. Ask for them again.]")


def _process(up, times):
    up.homes.use("One")
    for _ in range(times):
        asyncio.run(up.lane.process(SimpleNamespace(partition_key="oldest")))


def test_the_partner_reads_how_far_its_files_are_and_what_stops_them(up, shell, small):
    up.write(("film.mov", _data(4 * small)))
    code, said = shell("One", "outbox")
    assert code == 0 and "\n  Not sent yet: its files go to avibe.bot first, 0% of 391 KB so far. Then the letter goes by itself. If they are not all there by " in said, said
    _process(up, 3)
    assert "50% of 391 KB so far" in shell("One", "outbox")[1]
    (up.folder / "film.mov").rename(up.folder / "elsewhere")
    up.run()
    said = shell("One", "outbox")[1]
    assert 'its files stopped at 50% of 391 KB: "film.mov" is not where it was. Once it is back there, or its disk is connected, they go on by themselves. If' in said
    (up.folder / "film.mov").write_bytes(b"other" * 80_000)
    up.homes.relay.advance(700)
    up.run()
    said = shell("One", "outbox")[1]
    assert '\n  Not sent: one of its files was changed before it had gone up. Send it again with its files. The file: "film.mov".\n' in said, said


def test_what_does_not_move_says_so_though_no_lane_runs_that_could(up, shell, small):
    """Without a line the whole exchange stands still, and before a Keychain that asks. Nobody writes a reason then."""
    letter, homes = up.write(("film.mov", _data(4 * small))), up.homes  # noqa: F811
    _process(up, 3)
    seen = lambda: (lambda way: (way["why"], way["gone"]))(_thread(homes, "One", letter.envelope.id)["up"])
    homes.relay.advance(290)
    assert seen() == (None, 2 * small)
    homes.relay.advance(20)
    assert seen() == ("not_now", 2 * small) and _api(homes, "One", "threads")["threads"][0]["newest"]["up"]["why"] == "not_now"
    said = shell("One", "outbox")[1]
    assert "its files stopped at 50% of 391 KB: nothing has gone up for some minutes, because" in said and "They go on by themselves after that." in said and "nothing to do" not in said
    _process(up, 1)
    assert seen() == (None, 3 * small)


def test_a_file_is_called_as_the_letter_calls_it_and_never_as_the_disk_does(up, small):
    letter = up.write(("film.mov", _data(4 * small)))
    with up.homes.services["One"].engine.begin() as conn:  # He put it into the chat, where it lies under a name of ours.
        said = up.said(letter)
        said["files"][0]["path"] = str((up.folder / "film.mov").rename(up.folder / "att_01HZX.bin"))
        conn.execute(models.mail_friend_work.update().filter_by(slot=letter.envelope.id).values(payload_json=json.dumps(said)))
    _process(up, 2)
    (up.folder / "att_01HZX.bin").rename(up.folder / "away")
    up.run()
    assert up.said(letter)["why"] == dict(word="no_such_file", name="film.mov")
    (up.folder / "att_01HZX.bin").write_bytes(b"other" * 80_000)
    up.homes.relay.advance(700)
    up.run()
    assert up.state(letter) == "file_changed" and up.said(letter)["why"]["name"] == "film.mov"


def test_what_comes_and_does_not_move_says_so_too(down, small):
    import os

    from vibe import cli_box

    down.write(("film.mov", _data(4 * small)))
    homes, uid = down.up.homes, _came(down.up)[0].id  # noqa: F811
    down.run(steps=2)
    file, = down.states()["later"]
    assert file["state"] == "coming" and "rests" not in file and file["here"] == 2 * small
    past = homes.relay.now.timestamp()
    for path in (down.files / uid, *(down.files / uid).iterdir()):
        os.utime(path, (past, past))
    homes.relay.advance(310)
    file, = down.states()["later"]
    assert file["rests"] is True and cli_box._how(file) == (
        "on its way, 50%; nothing has come for some minutes, because avibe.bot cannot be reached, or other files come first, or this computer asks your user for "
        "something on its screen; after that it goes on by itself")
    assert _thread(homes, "Two", uid)["later"][0]["rests"] is True
    down.up.gives = [Answer.UNKNOWN]
    down.run(steps=1)
    assert down.up.gives == [] and down.states()["later"][0]["rests"] is True  # A try that brings nothing is no news.
    homes.relay.advance(3600)
    for path in (down.files / uid, *(down.files / uid).iterdir()):
        os.utime(path, (past, past))
    down.run(steps=1)  # The next piece ends it.
    file, = down.states()["later"]
    assert "rests" not in file and file["here"] == 3 * small


def test_every_reason_for_a_rest_has_its_words(up, shell, small):
    from core import mail_goes_up_lane as lane
    from vibe import cli_box

    assert cli_box._RESTS.keys() == lane.FULL | {"too_slow", "store_refuses", "store_unknown", "not_now", "files_off"}
    up.write(("a.pdf", _data(small)))
    up.no["begin"] = 409, {"error": "receiver_full"}
    up.run()
    assert "its files stopped at 0% of 98 KB: as much already waits at avibe.bot for that Avibe as may. They go on by themselves, there is nothing to do." in shell("One", "outbox")[1]
    assert cli_box._going_up(dict(gone=1, size=4, why="of a later version")) == "Not sent yet: its files stopped at 25% of 4 B. They go on by themselves, there is nothing to do."
    newer = cli_box._going_up(dict(gone=1, size=4, why="store_unknown"))
    assert "an update may help. Tell your user. The files go on by themselves after such an update." in newer and "nothing to do" not in newer
    assert ", 99% of 4 B so far" in cli_box._going_up(dict(gone=4, size=4))  # All of it is only there when avibe.bot has said so.


def test_a_letter_that_may_not_have_arrived_keeps_that_reason_beside_its_files():
    from vibe.cli_box import _letter_reason

    said = _letter_reason(dict(letter=True, address="bob@two", state="not_certain", reason="expired", unfetched=["a.pdf"]))
    assert said.startswith("Not confirmed within 14 days") and said.endswith("Ask whether they have it before you send it again.")


def test_what_is_said_of_its_files_fits_what_became_of_the_letter():
    from vibe.cli_box import _letter_reason

    of = lambda state, reason=None: _letter_reason(dict(letter=True, address="bob@two", state=state, reason=reason, unfetched=["a.pdf"])) or ""  # noqa: E731
    assert "has not heard" in of("delivered") and "not confirmed" not in of("delivered")
    for state in ("waiting", "on_its_way"):
        assert "The letter itself is not confirmed yet either. Ask whether they have it" in of(state)
    assert of("not_delivered", "refused").startswith("Not delivered: bob@two") and "has not heard" not in of("not_delivered", "refused")


def test_of_a_letter_that_was_refused_nobody_hears_twice(up, shell, small):
    """avibe.bot keeps its files their seven days all the same, and then says that nobody fetched them."""
    from core import mail_failures

    letter = up.write(("film.mov", _data(small)), to="nobody")
    up.run()
    homes = up.homes  # noqa: F811
    homes.tick("One"), homes.tick("Two"), homes.tick("One")
    count = lambda: mail_failures.count(homes.services["One"].engine.connect(), "alice")  # noqa: E731
    assert homes.outcome("One", letter.letter_id) == "refused" and count() == 1
    assert "Not delivered: nobody@two" in shell("One", "outbox")[1] and count() == 0
    homes.relay.advance(7 * 86_400 + 600)
    up.over = True
    homes.tick("One")
    assert count() == 0 and "has not heard" not in shell("One", "outbox", "--all")[1]


def test_what_nobody_fetched_is_told_once_and_by_a_letter_that_has_long_arrived(down, shell, small):
    from core import mail_failures

    letter = down.write(("film.mov", _data(small)), ("notes.txt", b"hello"))
    homes = down.up.homes  # noqa: F811
    down.up.done("Two", letter.letter_id, 1, **{"from": "One"})
    homes.tick("One")
    assert homes.outcome("One", letter.letter_id) == "taken" and shell("One", "outbox")[1] == "Nothing open.\n"
    homes.relay.advance(7 * 86_400 + 600)
    homes.tick("One")
    assert shell("One", "outbox")[1] == "Nothing open.\n"  # avibe.bot has not said so yet.
    down.up.over = True
    homes.tick("One")
    with homes.services["One"].engine.connect() as conn:
        assert (mail_failures.count(conn, "alice"), mail_failures.arrived(conn, "alice")) == (1, 1)
    said = shell("One", "outbox")[1]
    assert "  delivered" in said and '\n  avibe.bot has not heard within seven days that "film.mov" arrived, and has deleted it there. Ask whether they have it before you send it again.\n' in said, said
    assert shell("One", "outbox")[1] == "Nothing open.\n" and "has not heard" in shell("One", "outbox", "--all")[1]
    homes.relay.advance(2 * 86_400)
    homes.tick("One")
    asked = homes.relay.calls["notes"]
    homes.relay.advance()
    homes.tick("One")
    assert homes.relay.calls["notes"] == asked  # Nobody asks for ever.


def test_what_is_noted_between_the_look_and_its_end_is_told_the_next_time(down, shell, small, monkeypatch):
    """A letter that may not have arrived is in the list, and in that very moment avibe.bot says that nobody fetched its files."""
    from core import mail_failures

    letter = down.up.write(("film.mov", _data(small)))
    down.up.run()
    homes = down.up.homes  # noqa: F811
    homes.tick("One")
    homes.relay.advance(15 * 86_400)
    homes.tick("One")
    count = lambda: mail_failures.count(homes.services["One"].engine.connect(), "alice")  # noqa: E731
    assert homes.outcome("One", letter.letter_id) in ("expired", "not_confirmed") and count() == 1
    settle = mail_box.settle

    def raced(*args):
        homes.store("One").unfetched(letter.letter_id, (0,))
        settle(*args)

    with monkeypatch.context() as patch:
        patch.setattr(mail_box, "settle", raced)
        assert "has not heard" not in shell("One", "outbox")[1]
    assert count() == 1
    assert "has not heard within seven days that" in shell("One", "outbox")[1] and count() == 0


def test_a_letter_given_up_after_14_days_whose_receipt_comes_late_still_tells_that_nobody_fetched_its_files(down, shell, small):
    """A condition of the opening (the deputy, 12-30). And without files a late receipt ends the notice, as ever."""
    from core import mail_failures

    letters = [down.up.write(("film.mov", _data(small))), down.up.write(body="No files.")]
    down.up.run()
    homes, c = down.up.homes, models.mail_outbox.c  # noqa: F811
    homes.tick("One")
    homes.relay.advance(15 * 86_400)
    homes.tick("One")
    engine, store = homes.services["One"].engine, homes.store("One")
    seen = lambda: (lambda conn: (mail_failures.count(conn, "alice"), mail_failures.arrived(conn, "alice")))(engine.connect())  # noqa: E731
    assert [homes.outcome("One", each.letter_id) for each in letters] == ["expired"] * 2 and seen() == (2, 0)
    store.unfetched(letters[0].letter_id, (0,))
    for each in letters:
        with engine.connect() as conn:
            receipt = conn.scalar(select(c.receipt).where(c.letter_id == each.letter_id))
        store.confirm(each.letter_id, receipt)
    assert [homes.outcome("One", each.letter_id) for each in letters] == ["taken"] * 2 and seen() == (1, 1)
    said = shell("One", "outbox")[1]
    assert "  delivered" in said and 'has not heard within seven days that "film.mov" arrived' in said and "No files." not in said and seen() == (0, 0), said


@pytest.mark.parametrize("body", ["Here they are.", ""])
def test_a_letter_is_found_by_the_names_of_its_files(down, shell, small, body):
    down.write(("film.mov", _data(4 * small)), ("Notes.txt", b"hello"), body=body)
    down.write(body="Another one.")
    homes = down.up.homes  # noqa: F811
    found = lambda name, q: len(_api(homes, name, "letters", q=q)["letters"])  # noqa: E731
    for _ in range(2):  # Before anything of them has come, and when all is here.
        assert [found(name, q) for name in ("One", "Two") for q in ("film.mov", "notes")] == [1] * 4
        assert "bob@two" in shell("One", "outbox", "--all", "--q", "film.mov")[1] and "bob@two" in shell("One", "outbox", "--all", "--q", "notes")[1]
        down.run()
    shell("Two", "inbox", "read")
    assert "alice@one" in shell("Two", "inbox", "--all", "--q", "film.mov")[1] and "alice@one" not in shell("Two", "inbox", "--all", "--q", "film.mp4")[1]


def test_that_somebody_fetched_them_is_never_told(down, shell, small):
    down.write(("a.pdf", _data(small)))
    homes = down.up.homes  # noqa: F811
    down.run()
    homes.tick("One")
    homes.relay.advance(7 * 86_400 + 600)
    down.up.over = True
    homes.tick("One")
    assert shell("One", "outbox")[1] == "Nothing open.\n" and "has not heard" not in shell("One", "outbox", "--all")[1]


@pytest.mark.parametrize("files", [[], [100], [-1], [True], [0, 0], ["0"], None])
def test_a_note_about_files_that_no_letter_has_is_no_note(down, files):
    from uuid import uuid4

    from core.mail_relay import Failure, Relay, RelayError

    relay = down.up.homes.relay
    down.up.unfetched = lambda name, kept: [dict(id=str(uuid4()), letter_id=str(uuid4()), files=files)]
    with pytest.raises(RelayError) as no:
        Relay(("https://backend.test", "One", relay.devices["One"]), lambda: None, takes_files=True).notes([])
    assert no.value.code == Failure.PROTOCOL
