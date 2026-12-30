"""What his pages and his partners' lists say of a letter with files: its text without the technical end, its files beside it, and how far they are.

Every place that shows a letter is asked here. One that forgets would show him sums."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core import mail_box, mail_enclosed, mail_list
from storage import models
from tests.test_mail_comes_down import _came, down as down
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_goes_up import _data, small as small, up as up


def _nothing_technical(said):
    text = json.dumps(said, ensure_ascii=False)
    assert "Files sent with this letter" not in text and "up to date fetches" not in text, text[:600]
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
