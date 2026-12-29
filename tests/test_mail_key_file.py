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
    assert theirs.take(0, raw, heads) and theirs.tip() == len(raw)
    assert [_raw(line) for _, line in theirs.of(THEIRS["instance_id"])] == raw == [_raw(line) for _, line in theirs.all()]
    assert theirs.heads().newest == max(each["time"] for each in THEIRS["heads"]) == theirs.newest().head.time
    for n in range(1, len(raw) + 1):
        assert theirs.heads().since(n) == min((each["time"] for each in THEIRS["heads"] if each["n"] >= n), default=None)


def test_pages_follow_on_each_other_and_a_page_that_does_not_is_not_taken(copy):
    lines = [*_lines("A", "B", "C"), b"\x09odd"]  # A line without a meaning belongs to the list all the same.
    end = _head(4, _values(lines)[4], 1000)
    assert copy.take(0, lines[:2], [end]) and copy.tip() == 2 and copy.heads().newest is None  # It speaks of lines that are not here yet.
    for start, more in ((0, lines[:2]), (1, lines[1:]), (3, lines[3:]), (2, [b""]), (2, [b"x" * 1025])):
        with pytest.raises(NotThis):
            copy.take(start, more, [end])
    assert copy.tip() == 2 and copy.take(2, lines[2:], [end]) and copy.tip() == 4
    assert [line.number for _, line in copy.all()] == ["A", "B", "C"] and copy.of("D") == [] and copy.heads().since(4) == 1000


def test_only_the_job_says_how_far_it_goes_and_nothing_is_written_beyond_that(copy):
    lines = _lines("A", "B", "C")
    values, other = _values(lines), Ed25519PrivateKey.generate()
    good = _head(2, values[2], 1000)
    wrong = [_head(2, values[2], 1000, job=other), good._replace(key=2), good._replace(key=0), good._replace(head=Head(2, values[2], 1001)), good._replace(sig=b"s" * 64), good._replace(sig=b"")]
    assert copy.take(0, lines, wrong) and copy.take(0, lines, []) and copy.tip() == 0
    asleep = KeyFile(copy.path, PRINT)
    assert mail_key_file.WITNESSES == () and asleep.take(0, lines, [good])  # No key of the job in this build.
    assert not copy.path.exists() and copy.newest() is None and list(copy.all()) == copy.of("A") == copy.named(KEY, "name-0") == []
    assert copy.take(0, lines, [good]) and copy.tip() == 2  # The third line comes when somebody has signed that it is there.
    assert copy.take(2, lines[2:], [good]) and copy.tip() == 2


def test_a_lie_of_avibe_bot_goes_where_the_signed_head_is_reached(copy):
    true, false = _lines("A", "B", "C"), _lines("A", "X", "Y")
    values = _values(true)
    first, end = _head(1, values[1], 1000), _head(3, values[3], 2000)
    assert copy.take(0, true[:1], [first, end]) and copy.take(1, false[1:2], [end]) and copy.tip() == 2
    assert not copy.take(2, false[2:], [end]) and copy.tip() == 1 and copy.heads().newest == 1000
    assert copy.take(1, true[1:], [end]) and [line.number for _, line in copy.all()] == ["A", "B", "C"] and copy.heads().newest == 2000


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("n, far", [(3, 3), (2, 3), (3, 2), (5, 5)])
def test_two_lists_of_the_job_are_said_with_both_its_words(copy, n, far, order):
    """In one page or one after the other, whichever comes first, about the same line or about different ones."""
    true, false = _lines("A", "B", "C", "D", "E"), _lines("A", "X", "Y", "Z", "W")
    ours, theirs = _head(far, _values(true)[far], 2000), _head(n, _values(false)[n], 3000)
    once, twice = KeyFile(copy.path.with_name("other.db"), PRINT, copy.witnesses), copy
    with pytest.raises(TwoLists) as two:  # The lines of the longer one show it.
        once.take(0, true if n <= far else false, [ours, theirs][::order])
    assert {two.value.ours, two.value.theirs} == {ours, theirs} and once.tip() == 0
    if n <= far:
        assert twice.take(0, true, [ours])
        with pytest.raises(TwoLists) as two:
            twice.take(far, [], [theirs])
        assert (two.value.ours, two.value.theirs) == (ours, theirs) and twice.heads().newest == 2000


@pytest.mark.parametrize("size", [1, 2, 3, 4])
def test_a_list_that_forks_over_several_pages_is_followed_to_its_proof(copy, size):
    """Our newest head speaks of line 5, the file is lost, and another list comes that the job has signed up to line 7."""
    true, false = _lines(*"ABCDEFG"), _lines(*"ABVWXYZ")
    known, fork = _head(5, _values(true)[5], 1000), _head(7, _values(false)[7], 2000)
    with pytest.raises(TwoLists) as two:
        for _ in range(8):
            assert copy.take(copy.tip(), false[copy.tip():copy.tip() + size], [fork, known])
    assert {two.value.ours, two.value.theirs} == {known, fork}
    # The same lines without that word are a lie, and it ends where our head is.
    lie, taken = KeyFile(copy.path.with_name("lie.db"), PRINT, copy.witnesses), []
    for _ in range(8):
        taken.append(lie.take(lie.tip(), false[lie.tip():lie.tip() + size], [known]))
    assert not all(taken) and lie.newest() is None


@pytest.mark.parametrize("pages", [1, 2])
@pytest.mark.parametrize("order", [1, -1])
def test_of_two_heads_of_one_moment_the_longer_one_counts(copy, pages, order):
    lines = _lines("A", "B", "C")
    heads = [_head(2, _values(lines)[2], 1000), _head(3, _values(lines)[3], 1000)][::order]
    for some in ([heads] if pages == 1 else [[each] for each in heads]):
        copy.take(copy.tip(), lines[copy.tip():], some)
    assert copy.heads().since(3) == 1000 and copy.newest().head.n == 3


@pytest.mark.parametrize("known", ["before", "together", "with others", "the shorter first"])
def test_a_list_that_is_shorter_later_is_said_like_two_lists(copy, known):
    """An honest job never signs that. Taken in silence it would keep the clock fresh while the last lines never count."""
    lines = _lines(*"ABCDEFG")
    values = _values(lines)
    longer, shorter = _head(7, values[7], 1000), _head(5, values[5], 3000)
    before = {"before": [longer], "with others": [_head(5, values[5], 500), longer], "the shorter first": [shorter]}.get(known, [])
    if before:
        assert copy.take(0, lines[:max(each.head.n for each in before)], before)
    with pytest.raises(TwoLists) as two:
        copy.take(copy.tip(), lines[copy.tip():], [longer, shorter])
    assert (two.value.ours, two.value.theirs) == (longer, shorter)
    assert copy.newest() == (before[-1] if before else None)


@pytest.mark.parametrize("seed", range(40))
def test_later_and_shorter_is_found_among_any_heads(copy, seed):
    """Each two of them compared, as the contract says it. Of one moment there may be several."""
    draw = random.Random(seed)
    lines = _lines(*"ABCDEFG")
    values = _values(lines)
    heads = [_head(n := draw.randint(1, 7), values[n], 1000 * draw.randint(1, 5)) for _ in range(draw.randint(1, 4))]
    if any(one.head.time < other.head.time and one.head.n > other.head.n for one in heads for other in heads):
        with pytest.raises(TwoLists) as two:
            copy.take(0, lines, heads)
        assert two.value.ours.head.time < two.value.theirs.head.time and two.value.ours.head.n > two.value.theirs.head.n
    else:
        assert copy.take(0, lines, heads) and copy.tip() == max(each.head.n for each in heads)


def test_whoever_is_reading_while_it_is_forgotten_reads_one_list_and_not_two(copy):
    first, second = _lines("A", "B", "C"), _lines("X", "Y", "Z")
    copy.take(0, first, [_head(3, _values(first)[3], 1000)])
    file = copy.path.stat().st_ino
    with copy._open() as reader:
        assert reader.execute("SELECT count(*) FROM lines").fetchone() == (3,)
        copy.forget()
        assert copy.tip() == 0 and copy.newest() is None and list(copy.all()) == []
        assert copy.take(0, second, [_head(3, _values(second)[3], 2000)])
        assert [number for (number,) in reader.execute("SELECT number FROM lines ORDER BY n")] == ["A", "B", "C"]
    assert [line.number for _, line in copy.all()] == ["X", "Y", "Z"] and copy.path.stat().st_ino == file


def test_a_shorter_one_of_the_same_moment_is_not_forgotten(copy):
    lines = _lines(*"ABCDE")
    values = _values(lines)
    copy.take(0, lines, [_head(2, values[2], 1000)])
    copy.take(2, lines[2:], [_head(5, values[5], 1000)])
    assert copy.newest().head.n == 5 and copy.heads().since(5) == copy.heads().since(1) == 1000
    with pytest.raises(TwoLists):
        copy.take(5, [], [_head(3, values[3], 900)])


def test_reading_never_makes_a_file(copy, monkeypatch):
    lines = _lines("A")
    copy.take(0, lines, [_head(1, _values(lines)[1], 1000)])
    connect = sqlite3.connect

    def gone(*args, **kwargs):  # Taken away in the very moment in which somebody wants to read it.
        copy.path.unlink(missing_ok=True)
        return connect(*args, **kwargs)

    monkeypatch.setattr(mail_key_file.sqlite3, "connect", gone)
    assert (copy.tip(), copy.newest(), copy.of("A"), list(copy.all())) == (0, None, [], []) and not copy.path.exists()


def test_a_shorter_list_earlier_is_the_history_of_ours(copy):
    lines = _lines("A", "B")
    values = _values(lines)
    copy.take(0, lines, [_head(2, values[2], 1000)])
    copy.take(2, [], [_head(1, values[1], 400), _head(2, values[2], 500), _head(0, rules.START, 300)])
    assert copy.heads().newest == 1000 and (copy.heads().since(1), copy.heads().since(2)) == (400, 500) and copy.newest().head.n == 2


def test_a_line_of_a_kind_that_we_do_not_know_is_kept_with_whom_it_names(copy):
    """It has no meaning, and whoever it names can be told that this Avibe is too old to read it."""
    known = _lines("A", "B")
    strange = b"\x09" + known[0][1:]
    longer = b"\x0a" + known[0][1:] + b"m" * 900
    lines = [known[0], strange, known[1], longer, b"\x09odd", b"\x09\x00\x00\x00\x02A", b"\x09\x00\x00\x00\x01 "]
    copy.take(0, lines, [_head(7, _values(lines)[7], 1000)])
    assert copy.tip() == 7 and copy.strange("A") == [2, 4] and copy.strange("B") == copy.strange("C") == []
    assert [n for n, _ in copy.all()] == [1, 3] and [n for n, _ in copy.of("A")] == [1] and [n for n, _ in copy.named(KEY, "name-0")] == [1]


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


@pytest.mark.parametrize("seed", range(30))
def test_whatever_avibe_bot_answers_our_copy_is_the_list_that_was_signed(copy, seed):
    """Pages cut, repeated, reordered or forged, with heads left out. What counts in our copy is always a beginning of the list that the
    job has seen, it never grows beyond that, and an honest avibe.bot brings it to its end at any time."""
    draw = random.Random(seed)
    true = [_raw(Line(draw.choice([FIRST, NEW]), draw.choice("ABC"), _pair(draw.randint(0, 5)), b"m" * 32)) if draw.random() < 0.8 else
            _raw(Line(*draw.choice([(NAME, "A", None, b"n" * 32), (OVER, "B", None, None)]))) for _ in range(12)]
    values, signs = _values(true), []
    for n in sorted(draw.sample(range(13), 6)):
        signs.append(_head(n, values[n], 1000 * (len(signs) + 1)))
    end = signs[-1].head.n
    for _ in range(40):
        start = copy.tip() if draw.random() < 0.8 else draw.randint(0, 12)
        more = true[start:start + draw.randint(0, 4)]
        if draw.random() < 0.4:
            more = [*more, *[draw.choice([_raw(Line(FIRST, "X", _pair(9), b"m" * 32)), draw.choice(true), b"\x01short"]) for _ in range(draw.randint(1, 9))]]
        try:
            copy.take(start, more, draw.sample(signs, draw.randint(0, 6)))
        except NotThis:
            assert start != copy.tip()
        heads = copy.heads()
        counted = [(n, _raw(line)) for n, line in copy.all() if heads.since(n) is not None]
        assert counted == [(n, raw) for n, raw in enumerate(true[:max((n for n, _ in counted), default=0)], 1)] and copy.tip() <= end
    for _ in range(3):  # Page by page and honest: at most one of these ends in a lie of before.
        while copy.tip() < end and copy.take(copy.tip(), true[copy.tip():copy.tip() + 2], signs):
            pass
        copy.take(copy.tip(), [], signs)
    assert copy.tip() == end and copy.heads().newest == signs[-1].head.time
