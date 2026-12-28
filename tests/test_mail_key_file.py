"""Our own copy of the public key list, fed by an avibe.bot that may say anything."""
import base64
import random
import sqlite3

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import mail_key_file, mail_key_list as rules
from core.mail_key_file import KeyFile, NotThis, Signed, TwoLists
from core.mail_key_list import FIRST, NAME, NEW, OVER, Head, Line
from tests.test_mail_key_list import KEY, THEIRS, _pair, _raw
from vibe.mail_custody import decode_field

JOB = Ed25519PrivateKey.from_private_bytes(b"j" * 32)
PRINT = rules.fingerprint(KEY)


def _head(n, value, time, job=JOB, key=1):
    said = b"avibe-list:head:v1\0" + n.to_bytes(8, "big") + value + time.to_bytes(8, "big") + PRINT
    return Signed(Head(n, value, time), key, job.sign(said))


def _lines(*numbers):
    return [_raw(Line(FIRST, number, _pair(n), rules.mark(KEY, number, f"name-{n}"))) for n, number in enumerate(numbers)]


def _values(lines, value=rules.START):
    values = [value]
    for raw in lines:
        values.append(rules.link(values[-1], raw))
    return values


@pytest.fixture
def copy(tmp_path):
    return KeyFile(tmp_path / "list.db", PRINT, [JOB.public_key().public_bytes_raw()])


def test_avibe_bots_own_page_is_taken(tmp_path):
    raw = [base64.urlsafe_b64decode(line + "=" * (-len(line) % 4)) for line in THEIRS["page"]["lines"]]
    heads = [Signed(Head(each["n"], decode_field(each["head"], 32), each["time"]), each["key"], decode_field(each["sig"], 64)) for each in THEIRS["heads"]]
    theirs = KeyFile(tmp_path / "list.db", decode_field(THEIRS["fingerprint"], 32), [decode_field(each, 32) for each in THEIRS["witnesses"]])
    assert theirs.take(0, raw, heads) == len(raw) == theirs.tip()
    assert [_raw(line) for _, line in theirs.of(THEIRS["instance_id"])] == raw == [_raw(line) for _, line in theirs.all()]
    assert theirs.heads().newest == max(each["time"] for each in THEIRS["heads"])
    for n in range(1, len(raw) + 1):
        assert theirs.heads().since(n) == min((each["time"] for each in THEIRS["heads"] if each["n"] >= n), default=None)


def test_pages_follow_on_each_other_and_a_page_that_does_not_is_not_taken(copy):
    lines = _lines("A", "B", "C", "D")
    values = _values(lines)
    assert copy.take(0, lines[:2], [_head(4, values[4], 1000)]) == 2 and copy.heads().newest is None  # It speaks of lines that are not here yet.
    for start, more in ((0, lines[:2]), (1, lines[1:]), (3, lines[3:]), (2, [b""]), (2, [b"x" * 300])):
        with pytest.raises(NotThis):
            copy.take(start, more, [])
    assert copy.tip() == 2
    assert copy.take(2, [*lines[2:3], b"\x09odd"], []) == 4  # A line without a meaning belongs to the list all the same.
    assert [line.number for _, line in copy.all()] == ["A", "B", "C"] and copy.of("D") == []
    assert copy.take(4, [], [_head(4, _values([b"\x09odd"], values[3])[1], 2000)]) == 4 and copy.heads().since(4) == 2000


def test_only_the_job_says_how_far_it_goes(copy):
    lines = _lines("A", "B")
    values = _values(lines)
    other = Ed25519PrivateKey.generate()
    good = _head(2, values[2], 1000)
    wrong = [_head(2, values[2], 1000, job=other), good._replace(key=2), good._replace(key=0), good._replace(head=Head(2, values[2], 1001)), good._replace(sig=b"s" * 64), good._replace(sig=b"")]
    assert copy.take(0, lines, wrong) == 2 and copy.heads().newest is None
    assert copy.take(2, [], [good]) == 2 and copy.heads().newest == 1000
    asleep = KeyFile(copy.path.with_name("other.db"), PRINT)
    assert mail_key_file.WITNESSES == () and asleep.take(0, lines, [good]) == 2 and asleep.heads().newest is None  # No key of the job in this build.


def test_what_nobody_signed_was_a_lie_and_goes_and_what_was_signed_twice_is_said(copy):
    true, false = _lines("A", "B", "C"), _lines("A", "X", "Y")
    values = _values(true)
    copy.take(0, true[:1], [_head(1, values[1], 1000)])
    copy.take(1, false[1:], [])  # avibe.bot shows us other lines than everybody else. The job has not signed them.
    with pytest.raises(TwoLists) as two:
        copy.take(3, [], [_head(3, values[3], 2000)])
    assert not two.value.settled and copy.tip() == 3
    assert copy.forget_unsigned() == 1
    assert copy.take(1, true[1:], [_head(3, values[3], 2000)]) == 3 and [line.number for _, line in copy.all()] == ["A", "B", "C"]
    # Two words of the job about the same line: that is no lie of avibe.bot alone.
    with pytest.raises(TwoLists) as two:
        copy.take(3, [], [_head(2, _values(false)[2], 3000)])
    assert two.value.settled and two.value.theirs.head.n == 2 and copy.heads().newest == 2000


def test_a_shorter_list_later_moves_no_clock(copy):
    lines = _lines("A", "B")
    values = _values(lines)
    copy.take(0, lines, [_head(2, values[2], 1000)])
    copy.take(2, [], [_head(1, values[1], 5000), _head(2, values[2], 500), _head(0, rules.START, 6000)])
    assert copy.heads().newest == 1000 and copy.heads().since(1) == 500


def test_quiet_hours_leave_two_heads_and_not_one_for_each(copy):
    lines = _lines("A", "B")
    values = _values(lines)
    copy.take(0, lines[:1], [_head(1, values[1], 1000)])
    for hour in range(1, 50):
        copy.take(1, [], [_head(1, values[1], 1000 + hour)])
    copy.take(1, lines[1:], [_head(2, values[2], 2000)])
    with sqlite3.connect(copy.path) as db:
        assert db.execute("SELECT time FROM heads ORDER BY time").fetchall() == [(1000,), (1049,), (2000,)]
    assert (copy.heads().since(1), copy.heads().since(2), copy.heads().newest) == (1000, 2000, 2000)


def test_a_name_is_looked_for_among_those_who_ever_had_it(copy):
    """It leads to the same number as when all lines are asked, which would take seconds in a long list."""
    draw = random.Random(3)
    for _ in range(30):
        numbers, names = ["A", "B", "C"], ["harbor", "studio"]
        lines = []
        for _ in range(8):
            kind, number = draw.choice([FIRST, NEW, NAME, NAME, OVER]), draw.choice(numbers)
            lines.append(_raw(Line(kind, number, None if kind in (NAME, OVER) else _pair(draw.randint(0, 2)), None if kind == OVER else rules.mark(KEY, number, draw.choice(names)))))
        copy.path.unlink(missing_ok=True)
        values = _values(lines)
        copy.take(0, lines, [_head(5, values[5], 1000), _head(8, values[8], 1000 + rules.WAIT * draw.randint(0, 2) + 1)])
        for name in (*names, "nobody"):
            def called(line):
                return line.mark == rules.mark(KEY, line.number, name)

            some = copy.named(KEY, name)
            assert rules.holder(some, copy.heads(), called) == rules.holder(copy.all(), copy.heads(), called) and bool(some) == any(map(called, (line for _, line in copy.all())))


@pytest.mark.parametrize("seed", range(20))
def test_whatever_avibe_bot_answers_our_copy_is_the_list_that_was_signed(copy, seed):
    """Pages cut, repeated, reordered or forged. What our copy says counts is always a beginning of the list that the job has seen."""
    draw = random.Random(seed)
    true = [_raw(Line(draw.choice([FIRST, NEW]), draw.choice("ABC"), _pair(draw.randint(0, 5)), b"m" * 32)) if draw.random() < 0.8 else
            _raw(Line(*draw.choice([(NAME, "A", None, b"n" * 32), (OVER, "B", None, None)]))) for _ in range(12)]
    values, signs = _values(true), []
    for n in sorted(draw.sample(range(13), 6)):
        signs.append(_head(n, values[n], 1000 * (len(signs) + 1)))
    for _ in range(40):
        start = copy.tip() if draw.random() < 0.8 else draw.randint(0, 12)
        more = true[start:start + draw.randint(0, 4)]
        if more and draw.random() < 0.3:
            more = [*more[:-1], draw.choice([_raw(Line(FIRST, "X", _pair(9), b"m" * 32)), draw.choice(true), b"\x01short"])]
        try:
            copy.take(start, more, draw.sample(signs, draw.randint(0, 6)))
        except NotThis:
            assert start != copy.tip()
        except TwoLists as two:
            assert not two.settled
            copy.forget_unsigned()
        heads = copy.heads()
        counted = [(n, _raw(line)) for n, line in copy.all() if heads.since(n) is not None]
        assert counted == [(n, raw) for n, raw in enumerate(true[:max((n for n, _ in counted), default=0)], 1)]
    copy.forget_unsigned()
    copy.take(copy.tip(), true[copy.tip():], signs)
    assert copy.tip() == 12 and copy.heads().newest == signs[-1].head.time
