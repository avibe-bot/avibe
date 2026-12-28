"""The rules of the public key list, against a second reading of the contract and against avibe.bot's own arithmetic."""
import hashlib
import random

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import mail_key_list as rules
from core.mail_key_list import BACK, FIRST, GIVEN_UP, NAME, NEW, OVER, WAIT, Head, Heads, Line, Pair

KEY = bytes(range(32))
FINGERPRINT = "f366611adbf83d6a8360431afd894f81196634fa2e1db8315d26a2d08b8521c3"
MARK = "cf2046bf1fc2aa32eb9fb25dc51ae366a1cef754557ddc2dfd10b861ee5687e7"
ONE = "33d43368e07a1fc380d67997cfb4a7c85298fa58228d74146ca3871fc5ff6422"
TWO = "192531aa2ca0f265502166f60df89bc32c0a89982af7e06a8eeb5a0d63ef8f5e"


def _raw(line, kind=None):
    number = line.number.encode()
    seal, sign = line.pair or (bytes(32), bytes(32))
    return bytes([kind or line.kind]) + len(number).to_bytes(4, "big") + number + seal + sign + (line.mark or bytes(32))


def _pair(n):
    return Pair(hashlib.sha256(b"x%d" % n).digest(), hashlib.sha256(b"a%d" % n).digest())


def test_the_arithmetic_is_that_of_avibe_bot():
    """Made with its own lib/mail/list-codec.mjs, and in PostgreSQL with the expression of its migration 0110."""
    assert rules.fingerprint(KEY).hex() == FINGERPRINT
    assert rules.mark(KEY, "inst_One", "harbor").hex() == MARK
    line = Line(FIRST, "inst_One", _pair(1), rules.mark(KEY, "inst_One", "harbor"))
    value = rules.link(rules.START, _raw(line))
    assert value.hex() == ONE and rules.link(value, _raw(Line(OVER, "inst_One", None, None))).hex() == TWO


def test_a_line_is_read_only_as_it_is_written():
    mark = b"m" * 32
    for line in (Line(FIRST, "inst_One", _pair(1), mark), Line(NEW, "i", _pair(2), mark), Line(NAME, "i", None, mark), Line(GIVEN_UP, "i", _pair(1), None),
                 Line(OVER, "i", _pair(1), None), Line(OVER, "i", None, None), Line(BACK, "i", _pair(1), mark)):
        raw = _raw(line)
        assert rules.parse(raw) == line
        assert all(rules.parse(wrong) is None for wrong in (raw[:-1], raw + b"\0", b"\x07" + raw[1:], b"\0" + raw[1:], raw[:1] + b"\xff" * 4 + raw[5:], b""))
    for wrong in (Line(FIRST, "i", None, mark), Line(FIRST, "i", _pair(1), None), Line(NAME, "i", _pair(1), mark), Line(NAME, "i", None, None),
                  Line(GIVEN_UP, "i", None, None), Line(OVER, "i", None, mark), Line(NEW, "i", Pair(bytes(32), b"s" * 32), mark), Line(FIRST, "\u00e9", _pair(1), mark)):
        assert rules.parse(_raw(wrong)) is None


def test_a_head_is_signed_for_this_length_value_time_and_list_key():
    job, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    head, public, mark = Head(7, b"v" * 32, 1_800_000_000), job.public_key().public_bytes_raw(), rules.fingerprint(KEY)
    said = b"avibe-list:head:v1\0" + (7).to_bytes(8, "big") + b"v" * 32 + (1_800_000_000).to_bytes(8, "big") + mark
    good = job.sign(said)
    assert rules.signed(head, good, public, mark)
    for wrong in (Head(8, head.value, head.time), Head(7, b"w" * 32, head.time), Head(7, head.value, head.time + 1), Head(-1, head.value, head.time), Head(7, b"v", head.time)):
        assert not rules.signed(wrong, good, public, mark)
    assert not any((rules.signed(head, good + b"\0", public, mark), rules.signed(head, good[:63], public, mark), rules.signed(head, other.sign(said), public, mark),
                    rules.signed(head, good, public, bytes(32)), rules.signed(head, good, b"short", mark)))


# A second reading of the text, slow and without a look at the first.

def _counts(lines, heads, at, name_of, pinned, accepted):
    """Does the line at this place count? "WHEN A LINE COUNTS", sentence by sentence. None: a pair is brought back, and its day is not over."""
    place, line = lines[at]
    covering = [head.time for head in heads if head.n >= place]
    if not covering:
        return False
    old = min(covering) < max(head.time for head in heads) - WAIT
    before = [other for _, other in lines[:at]]
    if line.kind in (GIVEN_UP, OVER):
        return True
    if line.pair and line.pair not in accepted:
        return False
    mine = [other for other in before if other.number == line.number]
    if line.kind == BACK:
        ends = [k for k, other in enumerate(mine) if other.kind in (GIVEN_UP, OVER)]
        after = mine[ends[-1] + 1:] if ends else mine
        stood = [k for k, other in enumerate(after) if other.kind in (FIRST, NEW) and other.pair == line.pair]
        back = [k for k, other in enumerate(after) if other.kind in (FIRST, NEW, BACK) and other.pair == line.pair]
        pushed = [k for k, other in enumerate(after) if other.kind == NEW and other.pair != line.pair and other.pair in accepted]
        if not stood or not pushed or pushed[-1] < back[-1]:
            return False
        return line.pair == pinned or old or None
    another_pair = any(other.pair and other.pair != line.pair and other.pair in accepted for other in mine if other.kind != NAME)
    another_number = any(other.mark and other.number != line.number and name_of[id(other)] == name_of[id(line)] for other in before)
    return old if (line.kind in (FIRST, NEW) and another_pair) or another_number else True


def _key_of(number, lines, heads, name_of, pinned, accepted):
    """"THE KEY OF A NUMBER is its last counting line 01, 02 or 06 after its last 04 or 05." And while a 06 waits there is none."""
    key = None
    for at, (_, line) in enumerate(lines):
        counts = _counts(lines, heads, at, name_of, pinned, accepted) if line.number == number else False
        if counts is None or counts and line.kind in (GIVEN_UP, OVER):
            key = None
        elif counts and line.kind != NAME:
            key = line.pair
    return key


@pytest.mark.parametrize("seed", range(40))
def test_the_key_of_a_number_is_what_a_second_reading_of_the_contract_says(seed):
    draw = random.Random(seed)
    numbers, names, pairs = ["inst_A", "inst_B"], ["harbor", "studio", "attic"], [_pair(n) for n in range(3)]
    seen = {"counted": 0, "coming": 0, "back": 0}
    for _ in range(60):
        lines, name_of, refused = [], {}, {pair for pair in pairs if draw.random() < 0.1}
        accepted = set(pairs) - refused
        for place in range(1, draw.randint(2, 14)):
            kind, number, name = draw.choice([FIRST, NEW, NEW, NEW, NAME, BACK, BACK, BACK, draw.choice([GIVEN_UP, OVER])]), draw.choice(numbers), draw.choice(names)
            named = kind not in (GIVEN_UP, OVER)
            line = Line(kind, number, None if kind == NAME or kind == OVER and draw.random() < 0.5 else draw.choice(pairs), rules.mark(KEY, number, name) if named else None)
            name_of[id(line)] = name if named else None
            lines.append((place, line))
        time, heads = 1_800_000_000, []
        for n in sorted(draw.sample(range(len(lines) + 1), draw.randint(1, len(lines)))):
            time += draw.choice([600, 600, WAIT, WAIT + 1])
            heads.append(Head(n, b"", time))
        pinned, have = draw.choice([None, *pairs]), Heads(draw.sample(heads, len(heads)))
        assert rules.parse(_raw(lines[0][1])) == lines[0][1]
        for number in numbers:
            def elsewhere(n, line):
                return any(other.mark and other.number != line.number and name_of[id(other)] == name_of[id(line)] for place, other in lines if place < n)

            said = rules.standing([each for each in lines if each[1].number == number], have, elsewhere=elsewhere, pinned=pinned, accepts=accepted.__contains__)
            assert said.pair == _key_of(number, lines, heads, name_of, pinned, accepted), (number, lines, heads)
            seen["counted"] += said.pair is not None
            if said.coming:  # From the moment that is named it counts, if nothing new is shown until then.
                seen["coming"] += 1
                pair, at = said.coming
                assert at > have.newest
                later = [*heads, Head(max(head.n for head in heads), b"", at)]
                assert _key_of(number, lines, later, name_of, pinned, accepted) == pair, (number, lines, heads)
            seen["back"] += any(line.kind == BACK and line.number == number and line.pair == said.pair for _, line in lines)
    assert all(count > 2 for count in seen.values()), seen


def test_a_false_key_that_its_owner_has_answered_reaches_nobody_new():
    """avibe.bot writes a false pair, and within the day he brings his own one back. By the text of 12-24 the false one counted from hour
    24 until his own line had waited its day, at hour 34: for whoever became a friend in between."""
    hour, own, false = 3600, _pair(1), _pair(2)
    mark = rules.mark(KEY, "One", "harbor")
    lines = [(1, Line(FIRST, "One", own, mark)), (2, Line(NEW, "One", false, mark)), (3, Line(BACK, "One", own, mark))]

    def pair(now, pinned=None):
        signed = [(n, at * hour) for n, at in ((1, 0), (2, 100), (3, 110)) if at <= now]
        heads = Heads(Head(n, b"", time) for n, time in [*signed, (signed[-1][0], now * hour + 1)])
        return rules.standing(lines, heads, elsewhere=lambda n, line: False, pinned=pinned).pair

    assert [pair(now) for now in (101, 109)] == [own] * 2 and [pair(now) for now in (110, 124, 125, 133)] == [None] * 4 and pair(135) == own
    assert all(pair(now, own) == own for now in range(100, 140))  # Who had his pair goes on as if nothing had been.


def test_a_name_leads_to_whoever_has_it_now_and_never_back():
    def lines(*said):
        return [(n, Line(kind, number, None if kind in (NAME, OVER) else _pair(pair), rules.mark(KEY, number, name) if name else None))
                for n, (kind, number, name, pair) in enumerate(said, 1)]

    def leads(said, *times):
        return rules.holder(said, Heads(Head(n, b"", time) for n, time in times), lambda line: line.mark == rules.mark(KEY, line.number, "harbor"))

    one = (FIRST, "One", "harbor", 1)
    assert leads(lines(one)) is None and leads(lines(one), (0, 5)) is None and leads(lines(one), (1, 5)) == "One"
    assert leads(lines(one, (NAME, "One", "studio", 0)), (2, 5)) is None
    assert leads(lines(one, (OVER, "One", None, 0)), (2, 5)) is None
    taken = lines(one, (NAME, "One", "studio", 0), (FIRST, "Two", "harbor", 2))
    assert leads(taken, (3, 5)) is None and leads(taken, (3, 5), (3, 5 + WAIT)) is None and leads(taken, (3, 5), (3, 6 + WAIT)) == "Two"
    # Claimed while the first one still has it: for a day it leads to nobody.
    fight = lines(one, (FIRST, "Two", "harbor", 2))
    assert leads(fight, (1, 5), (2, 6)) is None and leads(fight, (1, 5), (2, 6), (2, 7 + WAIT)) == "Two"
    assert leads(lines(one, (NEW, "One", "harbor", 3)), (2, 5)) == "One"
