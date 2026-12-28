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


def test_lines_that_nobody_signed_go_once_an_hour_and_the_true_ones_come(listed):
    true = listed.relay.listed
    false = _lines("inst_0", "inst_X", "inst_Y", "inst_Z")
    listed.relay.listed = [false, [_head(1, _values(false)[1], 500)], 10]
    _hour(listed)
    assert _file(listed).tip() == 4
    listed.relay.listed = true
    asked = listed.relay.calls["list"]
    _hour(listed)
    file = _file(listed)
    assert file.tip() == 7 and [line.number for _, line in file.all()] == [f"inst_{n}" for n in range(7)] and "two" not in _said(listed)
    assert listed.relay.calls["list"] - asked <= 5


def test_an_avibe_bot_that_lies_again_and_again_gets_no_more_than_a_few_questions_an_hour(listed):
    values, count = listed.values, [0]

    def lie(start):
        listed.relay.calls["list"] += 1
        count[0] += 1
        text = mail_key_exchange.encode_field
        if start > 1:  # First lines that nobody signed, then the word of the job about others.
            return 200, dict(lines=[], more=True, heads=[dict(n=2, head=text(values[2]), time=2000, key=1, sig=text(_head(2, values[2], 2000).sig))])
        return 200, dict(lines=[text(raw) for raw in _lines("inst_0", "inst_X", "inst_Y")[start:]], more=True, heads=[])

    listed.relay.key_list = lie
    listed.relay.advance(3601)
    for _ in range(40):  # Within the hour. Quicker than that the letters' own questions would be held back.
        assert listed.tick("One") == State.READY
        listed.relay.advance(80)
    assert count[0] <= 6


def test_two_lists_signed_by_the_job_are_remembered(listed):
    _hour(listed)
    other = _lines(*(f"other_{n}" for n in range(7)))
    listed.relay.listed[1].append(_head(6, _values(other)[6], 3000))
    _hour(listed)
    said = _said(listed)["two"]
    assert said["n"] == 6 and said["time"] == 3000 and said["sig"] and _file(listed).heads().newest == 2000


@pytest.mark.parametrize("lost", ["gone", "broken", "older"])
def test_a_lost_file_comes_again_and_an_older_list_is_not_taken_for_the_newest(listed, lost):
    _hour(listed)
    file = _file(listed)
    lines, heads, page = listed.relay.listed
    if lost == "broken":
        file.path.write_bytes(b"no database at all" * 100)
    else:
        for path in file.path.parent.glob("mail-key-list-*"):
            path.unlink()
    if lost == "older":
        listed.relay.listed = [lines[:5], heads[:1], page]
    _hour(listed, restart=True)
    assert _file(listed).tip() == (5 if lost == "older" else 7)
    assert _said(listed)[""] == dict(n=7, value=mail_key_exchange.encode_field(listed.values[7]), time=2000)  # Never back.
    if lost == "older":  # And when the list that comes in its place is another one, that is two lists.
        listed.relay.listed = [[*lines[:5], *_lines("inst_X", "inst_Y")], heads[:1], page]
        _hour(listed)
        assert "two" in _said(listed)
