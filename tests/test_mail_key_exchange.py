"""The public key list on its way to our copy, from an avibe.bot that may be old, broken or lying."""
import json

import pytest
from sqlalchemy import select

from core import mail_key_exchange, mail_key_file, mail_key_list as rules
from core.mail_exchange import State
from core.mail_key_list import FIRST, Line
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_key_file import JOB, _head, _lines, _values
from tests.test_mail_key_list import KEY, _pair, _raw

W = models.mail_friend_work


@pytest.fixture
def listed(homes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mail_key_file, "WITNESSES", (JOB.public_key().public_bytes_raw(),))
    homes.start()
    lines = _lines(*(f"inst_{n}" for n in range(7)))
    values = _values(lines)
    homes.relay.list_key = KEY
    homes.relay.listed = [lines, [_head(5, values[5], 1000), _head(7, values[7], 2000)], 3]
    homes.values = values
    return homes


def _hour(homes, name="One", restart=False):  # noqa: F811
    homes.relay.advance(3601)
    for _ in range(4):
        assert homes.tick(name, restart=restart) == State.READY
        restart = False


def _file(homes, name="One"):  # noqa: F811
    folder = homes.use(name) and homes.root / name / "state"
    found = list(folder.glob("mail-key-list-*.db"))
    assert len(found) <= 1
    return mail_key_file.KeyFile(found[0], rules.fingerprint(KEY)) if found else None


def _said(homes, name="One"):  # noqa: F811
    with homes.use(name).engine.connect() as conn:
        return {row.slot.partition(":")[2]: json.loads(row.payload_json) for row in conn.execute(select(W).filter_by(kind=mail_key_exchange.KIND))}


def test_it_comes_page_by_page_and_then_once_an_hour(listed):
    _hour(listed)
    file = _file(listed)
    assert file.tip() == 7 and listed.relay.calls["list"] == 3 and file.heads().newest == 2000 and _said(listed)[""]["n"] == 7
    for _ in range(5):
        listed.tick("One")
    assert listed.relay.calls["list"] == 3
    _hour(listed)
    assert listed.relay.calls["list"] == 4
    listed.relay.listed[0].append(_raw(Line(FIRST, "inst_new", _pair(9), rules.mark(KEY, "inst_new", "new"))))
    listed.relay.listed[1].append(_head(8, _values(listed.relay.listed[0])[8], 3000))
    _hour(listed, restart=True)
    assert file.tip() == 8 and file.heads().since(8) == 3000


def test_a_build_without_the_keys_of_the_job_asks_nothing_and_writes_nothing(listed, monkeypatch):
    monkeypatch.setattr(mail_key_file, "WITNESSES", ())
    before = listed.relay.calls["get"]
    _hour(listed)
    assert listed.relay.calls["list"] == 0 and listed.relay.calls["get"] == before and _file(listed) is None


@pytest.mark.parametrize("answer", [None, (404, {"error": "not_found"}), (409, {"error": "head_conflict"}), (503, {"error": "unavailable"}), (200, {"lines": [], "heads": []}), (200, {"lines": ["!"], "heads": [], "more": False}),
                                    (200, {"lines": [], "heads": [{"n": 1}], "more": True}), (200, {"lines": [], "heads": [], "more": True}), (200, {"lines": [""], "heads": [], "more": True})])
def test_an_answer_that_is_none_costs_no_letter_and_little_asking(listed, answer):
    """Letters go on beside it. And however it answers, nobody keeps us asking."""
    if answer is None:
        listed.relay.list_key = None  # An older avibe.bot.
    else:
        listed.relay.override["list"] = answer
    sent = listed.send()
    _hour(listed)
    for _ in range(20):
        listed.tick("One")
    assert listed.relay.calls["list"] <= 4 and listed.outcome("One", sent.letter_id) == "accepted"
    listed.tick("Two")
    assert len(listed.received()) == 1


def test_lies_are_gone_with_the_next_hour_and_the_true_list_comes(listed):
    lines, heads, page = listed.relay.listed
    listed.relay.listed = [_lines("inst_0", *(f"inst_X{n}" for n in range(6))), heads, page]
    _hour(listed)
    assert _file(listed).newest() is None and "two" not in _said(listed)
    listed.relay.listed = [lines, heads, page]
    _hour(listed)
    file = _file(listed)
    assert file.tip() == 7 and [line.number for _, line in file.all()] == [f"inst_{n}" for n in range(7)] and "two" not in _said(listed)


def _flood(listed, heads):
    """Two thousand lines to every question, for ever, whatever we have."""
    def answer(start):
        listed.relay.calls["list"] += 1
        text = mail_key_exchange.encode_field
        return 200, dict(lines=[text(raw) for raw in _lines(*(f"inst_{start}-{n}" for n in range(50)))], more=True, heads=[
            dict(n=each.head.n, head=text(each.head.value), time=each.head.time, key=1, sig=text(each.sig)) for each in heads])

    listed.relay.key_list = answer


@pytest.mark.parametrize("promise", [False, True])
def test_no_avibe_bot_fills_the_disk_or_keeps_us_busy(listed, promise):
    """It has a true head of the job, or none: more than that head says is never written, and nobody asks on and on."""
    _flood(listed, listed.relay.listed[1] if promise else [])
    before = listed.relay.calls["list"]
    listed.relay.advance(3601)
    for _ in range(40):  # Within the hour. Quicker than that the letters' own questions would be held back.
        assert listed.tick("One") == State.READY
        listed.relay.advance(80)
    assert listed.relay.calls["list"] - before <= 2
    file = _file(listed)
    assert (file.tip() <= 7) if promise else file is None


def test_a_list_that_comes_line_by_line_ends_the_hour_too(listed, monkeypatch):
    """Under a true head of a long list, one false line to each question."""
    from tests.test_mail_key_file import _head

    monkeypatch.setattr(mail_key_exchange, "_PAGES", 5)
    long = _head(300_000, b"v" * 32, 5000)

    def answer(start):
        listed.relay.calls["list"] += 1
        text = mail_key_exchange.encode_field
        return 200, dict(lines=[text(_lines(f"inst_{start}")[0])], more=True, heads=[dict(n=300_000, head=text(long.head.value), time=5000, key=1, sig=text(long.sig))])

    listed.relay.key_list = answer
    for hour in range(1, 4):
        listed.relay.advance(3601)
        for _ in range(30):
            assert listed.tick("One") == State.READY
            listed.relay.advance(60)
        assert listed.relay.calls["list"] == 5 * hour and _file(listed).tip() == 5 * hour


def test_a_small_fault_now_and_then_does_not_begin_the_count_anew(listed, monkeypatch):
    monkeypatch.setattr(mail_key_exchange, "_PAGES", 4)
    true, count = listed.relay.key_list, [0]
    listed.relay.listed[2] = 1

    def now_and_then(start):
        count[0] += 1
        return (503, {"error": "unavailable"}) if count[0] % 2 else true(start)

    listed.relay.key_list = now_and_then
    listed.relay.advance(3601)
    for _ in range(50):
        listed.tick("One")
        listed.relay.advance(60)
    assert count[0] == 4  # Two faults and two pages, and then the hour.


def test_a_slow_answer_leaves_the_lane_to_everybody_else(listed, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(mail_key_exchange.time, "monotonic", lambda: clock[0])
    true = listed.relay.key_list

    def slow(start):
        clock[0] += 19
        return true(start)

    listed.relay.key_list = slow
    listed.relay.advance(3601)
    listed.tick("One")
    for seconds, asked in ((50, 1), (10, 2)):
        listed.relay.advance(seconds)
        listed.tick("One")
        assert listed.relay.calls["list"] == asked


def test_a_list_key_that_the_job_has_not_signed_leaves_nothing_behind(listed):
    for n in range(4):
        listed.relay.list_key = bytes([n]) * 32
        _hour(listed, restart=True)
        assert _file(listed) is None and _said(listed) == {}


def test_two_lists_signed_by_the_job_are_kept_as_proof_and_the_first_proof_stays(listed):
    _hour(listed)
    other = _lines(*(f"other_{n}" for n in range(7)))
    listed.relay.listed[1].append(_head(6, _values(other)[6], 3000))
    _hour(listed)
    said = _said(listed)["two"]
    assert (said["ours"]["n"], said["theirs"]["n"], said["theirs"]["time"]) == (7, 6, 3000) and said["ours"]["sig"] and said["theirs"]["sig"]
    listed.relay.listed[1][-1] = _head(5, _values(other)[5], 4000)
    _hour(listed)
    assert _said(listed)["two"] == said and _file(listed).heads().newest == 2000


@pytest.mark.parametrize("lost", ["gone", "broken", "older", "another", "signed"])
def test_a_lost_file_comes_again_and_no_older_or_other_list_in_its_place(listed, lost):
    _hour(listed)
    file = _file(listed)
    lines, heads, page = listed.relay.listed
    if lost == "broken":
        file.path.write_bytes(b"no database at all" * 100)
    else:
        for path in file.path.parent.glob("mail-key-list-*"):
            path.unlink()
    other = [*lines[:5], *_lines("inst_X", "inst_Y")]
    if lost == "older":
        listed.relay.listed = [lines[:5], heads[:1], page]
    elif lost in ("another", "signed"):
        listed.relay.listed = [other, [heads[0], _head(7, _values(other)[7], 1500)] if lost == "signed" else heads[:1], page]
    _hour(listed, restart=True)
    said = _said(listed)
    assert said[""]["n"] == 7 and said[""]["time"] == 2000 and said[""]["value"] == mail_key_exchange.encode_field(listed.values[7])  # Never back.
    if lost in ("gone", "broken"):
        assert _file(listed).tip() == 7 and "two" not in said
    else:  # We know that the list went on to another end. The job's word on that is proof only where there are two of them.
        assert (_file(listed) is None or _file(listed).tip() <= 5) and ("two" in said) is (lost == "signed")


def test_a_full_disk_and_a_dead_line_change_nothing_for_letters(listed, monkeypatch):
    import sqlite3

    sent = listed.send()
    monkeypatch.setattr(mail_key_file.KeyFile, "take", lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("database or disk is full")))
    _hour(listed)
    assert listed.relay.calls["list"] == 1 and listed.outcome("One", sent.letter_id) == "accepted"


def test_after_the_second_lie_in_a_row_the_copy_begins_anew(listed):
    """We have followed another list, and avibe.bot serves the true one again. Asked only from our end on, it would be a lie for ever."""
    lines, heads, page = listed.relay.listed
    other = [*lines[:2], *_lines("inst_X")]
    listed.relay.listed = [other, [_head(3, _values(other)[3], 500)], page]
    _hour(listed)
    assert _file(listed).tip() == 3
    listed.relay.listed = [lines, heads[1:], page]
    _hour(listed)
    assert _file(listed).tip() == 3 and "two" not in _said(listed)  # Once can be a lie of avibe.bot alone: our copy stays.
    asked = listed.relay.calls["list"]
    _hour(listed)
    listed.tick("One")
    assert listed.relay.calls["list"] - asked == 5  # Two pages to the second lie, and at once three from the first line on.
    said = _said(listed)["two"]
    assert {said["ours"]["n"], said["theirs"]["n"]} == {3, 7}


def test_a_lie_is_not_held_against_another_list(listed):
    """Another key of the list is another list, and another file. What the one before it did is no concern of it."""
    lines, heads, page = listed.relay.listed
    service = listed.services["One"]
    service.list_lied = "another list"
    listed.relay.listed = [[*lines[:5], *_lines("inst_X", "inst_Y")], heads, page]
    _hour(listed)
    assert _file(listed).tip() == 5 and service.list_lied not in (None, "another list")  # The first of this one.


def test_a_liar_does_not_keep_us_busy_and_the_true_list_comes_after_him(listed):
    lines, heads, page = listed.relay.listed
    _hour(listed)
    more = [*lines, *_lines("inst_7", "inst_8")]
    end = _head(9, _values(more)[9], 3000)
    listed.relay.listed = [[*lines, *_lines("inst_X", "inst_Y")], [*heads, end], page]
    for _ in range(6):
        before = listed.relay.calls["list"]
        _hour(listed)
        assert listed.relay.calls["list"] - before <= 6 and "two" not in _said(listed)
    listed.relay.listed = [more, [*heads, end], page]
    for _ in range(3):
        _hour(listed)
    assert _file(listed).tip() == 9 and _file(listed).heads().newest == 3000 and "two" not in _said(listed)


def test_two_lies_with_something_confirmed_between_them_are_not_in_a_row(listed, monkeypatch):
    lines, heads, page = listed.relay.listed
    false = [*lines[:5], *_lines("inst_X", "inst_Y")]
    _hour(listed)
    listed.relay.listed[0], file = [*lines], _file(listed)
    monkeypatch.setattr(mail_key_file.KeyFile, "forget", lambda each: pytest.fail("not in a row"))
    for n in range(1, 4):
        longer = [*lines, *_lines(*(f"inst_more{k}" for k in range(n)))]
        end = _head(7 + n, _values(longer)[7 + n], 3000 + n)
        listed.relay.listed = [[*longer[:-1], *false[-1:]], [end], page]
        _hour(listed)
        listed.relay.listed = [longer, [end], page]
        _hour(listed)
        assert file.tip() == 7 + n


def test_the_newest_head_never_goes_back(listed):
    _hour(listed)
    lines, heads, page = listed.relay.listed
    for path in _file(listed).path.parent.glob("mail-key-list-*"):
        path.unlink()
    listed.relay.listed = [lines[:5], [_head(5, listed.values[5], 9000)], page]  # Signed later, for a shorter list. The job never does that.
    _hour(listed, restart=True)
    said = _said(listed)
    assert said[""]["n"] == 7 and (said["two"]["ours"]["n"], said["two"]["theirs"]["n"]) == (7, 5)  # Both words together are the proof.
