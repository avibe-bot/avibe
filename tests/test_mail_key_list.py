"""The rules of the public key list, against a second reading of the contract and against avibe.bot's own arithmetic."""
import base64
import hashlib
import json
from pathlib import Path
import random

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import mail_key_list as rules
from core.mail_key_list import BACK, FIRST, GIVEN_UP, NAME, NEW, OVER, WAIT, Head, Heads, Line, Pair
from vibe.mail_custody import decode_field, encode_field

KEY = bytes(range(32))
#: docs/mail-key-list-vectors.json of avibe-backend, as it is: made there by its own codec, its database and its signing job.
THEIRS = json.loads((Path(__file__).parent / "fixtures/mail_key_list.json").read_text(encoding="utf-8"))


def _raw(line, kind=None):
    number = line.number.encode()
    seal, sign = line.pair or (bytes(32), bytes(32))
    return bytes([kind or line.kind]) + len(number).to_bytes(4, "big") + number + seal + sign + (line.mark or bytes(32))


def _pair(n):
    return Pair(hashlib.sha256(b"x%d" % n).digest(), hashlib.sha256(b"a%d" % n).digest())


def test_the_arithmetic_is_that_of_avibe_bot():
    key, number = decode_field(THEIRS["list_key"], 32), THEIRS["instance_id"]
    assert encode_field(rules.fingerprint(key)) == THEIRS["fingerprint"]
    value, chain = rules.START, [encode_field(rules.START)]
    for encoded, label in zip(THEIRS["page"]["lines"], THEIRS["labels"], strict=True):
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        line, value = rules.parse(raw), rules.link(value, raw)
        chain.append(encode_field(value))
        assert line.number == number and _raw(line) == raw and line.mark == (rules.mark(key, number, label) if label else None)
    assert chain == THEIRS["chain"]
    for each in THEIRS["heads"]:
        head, signature = Head(each["n"], decode_field(each["head"], 32), each["time"]), decode_field(each["sig"], 64)
        job, other = (decode_field(THEIRS["witnesses"][n], 32) for n in (each["key"] - 1, 2 - each["key"]))
        assert rules.signed(head, signature, job, rules.fingerprint(key)) and not rules.signed(head, signature, other, rules.fingerprint(key))


def test_a_line_is_read_only_as_it_is_written():
    mark = b"m" * 32
    for line in (Line(FIRST, "inst_One", _pair(1), mark), Line(NEW, "i", _pair(2), mark), Line(NAME, "i", None, mark), Line(GIVEN_UP, "i", _pair(1), None),
                 Line(OVER, "i", _pair(1), None), Line(OVER, "i", None, None), Line(BACK, "i", _pair(1), mark)):
        raw = _raw(line)
        assert rules.parse(raw) == line
        assert all(rules.parse(wrong) is None for wrong in (raw[:-1], raw + b"\0", b"\x07" + raw[1:], b"\0" + raw[1:], raw[:1] + b"\xff" * 4 + raw[5:], b""))
    for wrong in (Line(FIRST, "i", None, mark), Line(FIRST, "i", _pair(1), None), Line(NAME, "i", _pair(1), mark), Line(NAME, "i", None, None),
                  Line(GIVEN_UP, "i", None, None), Line(OVER, "i", None, mark), Line(NEW, "i", Pair(bytes(32), b"s" * 32), mark), Line(FIRST, "\u00e9", _pair(1), mark), Line(FIRST, "a/b", _pair(1), mark), Line(FIRST, "a\n", _pair(1), mark)):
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

def _valid(lines, at, accepted):
    """Has this line a meaning? "A 06 brings back only a pair that stood on a 01 or 02 of the number since its last END." """
    line = lines[at][1]
    if line.kind in (NAME, GIVEN_UP, OVER) or line.pair not in accepted:
        return line.kind in (NAME, GIVEN_UP, OVER)
    mine = [other for _, other in lines[:at] if other.number == line.number]
    ends = [k for k, other in enumerate(mine) if other.kind in (GIVEN_UP, OVER)]
    # "A pair that an END has ended never has a meaning again": one that stood there before it, or that it names.
    if ends and any(other.pair == line.pair and (other.kind in (FIRST, NEW) or k in ends) for k, other in enumerate(mine[:ends[-1] + 1])):
        return False
    return line.kind != BACK or any(other.kind in (FIRST, NEW) and other.pair == line.pair for other in mine[ends[-1] + 1 if ends else 0:])


def _key_of(number, lines, heads, name_of, pinned, accepted):
    """"THE PAIR OF A NUMBER is the one shown last since its last END, if that line counts; else it has none." """
    covered = [at for at, (n, _) in enumerate(lines) if any(head.n >= n for head in heads)]
    mine = [at for at in covered if lines[at][1].number == number]
    ends = [at for at in mine if lines[at][1].kind in (GIVEN_UP, OVER)]
    pairs = [at for at in mine if at > max(ends, default=-1) and lines[at][1].kind in (FIRST, NEW, BACK) and _valid(lines, at, accepted)]
    if not pairs:
        return None
    pair = lines[pairs[-1]][1].pair
    first = pairs[-1]  # "The same pair again changes nothing": the line that showed it is the first of the last run of them.
    for at in reversed(pairs):
        if lines[at][1].pair != pair:
            break
        first = at
    n, line = lines[first]
    another_pair = any(other.pair and other.pair != pair and other.pair in accepted for _, other in lines[:first] if other.number == number)
    another_number = any(other.mark and other.number != number and name_of[id(other)] == name_of[id(line)] for _, other in lines[:first])
    waits = pair != pinned if line.kind == BACK else another_pair or another_number
    old = min(head.time for head in heads if head.n >= n) < max(head.time for head in heads) - WAIT
    return pair if old or not waits else None


@pytest.mark.parametrize("seed", range(40))
def test_the_pair_of_a_number_is_what_a_second_reading_of_the_contract_says(seed):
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
        for number in numbers:
            def elsewhere(n, line):
                return any(other.mark and other.number != line.number and name_of[id(other)] == name_of[id(line)] for place, other in lines if place < n)

            said = rules.standing([each for each in lines if each[1].number == number], have, elsewhere=elsewhere, pinned=pinned, accepts=accepted.__contains__)
            assert said.pair == _key_of(number, lines, heads, name_of, pinned, accepted), (number, lines, heads)
            seen["counted"] += said.pair is not None
            if said.coming:  # From the moment that is named it counts, if nothing new is shown until then. And not a second before.
                seen["coming"] += 1
                pair, at = said.coming
                assert said.pair is None and at > have.newest
                for moment, there in ((at - 1, False), (at, True)):
                    if moment > have.newest:
                        later = [*heads, Head(max(head.n for head in heads), b"", moment)]
                        assert (_key_of(number, lines, later, name_of, pinned, accepted) == pair) is there
            seen["back"] += any(line.kind == BACK and line.number == number and line.pair == said.pair for _, line in lines)
    assert all(count > 2 for count in seen.values()), seen


# What it is all for.

@pytest.mark.parametrize("seed", range(60))
def test_no_pair_but_his_own_reaches_anybody_new_if_he_answers_within_the_day(seed):
    """avibe.bot writes whatever it likes, whenever it likes, and leaves out what it should write. The owner reads the list within the
    day and answers what is not his. At no moment does somebody new get a pair that he has not made; and when all is quiet for a day, they get his."""
    draw = random.Random(seed)
    mark, false = rules.mark(KEY, "One", "harbor"), [_pair(100 + n) for n in range(4)]
    for _ in range(25):
        mine, made, gone = [_pair(0)], 1, {}
        lines, times, now = [Line(FIRST, "One", mine[0], mark)], [0], 10 * WAIT

        def write(line):
            lines.append(line)
            times.append(now)

        def check(at):
            """At every head that was signed up to then, and one more."""
            numbered = list(enumerate(lines, 1))
            heads = [Head(n, b"", time) for n, time in enumerate(times, 1) if time <= at]
            heads.append(Head(heads[-1].n, b"", at))
            said = rules.standing(numbered, Heads(heads), elsewhere=lambda n, line: True)
            assert said.pair is None or said.pair in mine, (lines, times, at)
            assert at < gone.get(said.pair, at + 1), (lines, times, at)  # What he gave up himself is nobody's any more.
            assert rules.standing(numbered, Heads(heads), elsewhere=lambda n, line: True, pinned=mine[-1]).pair in (None, *mine)
            return said.pair

        for _ in range(draw.randint(1, 5)):
            for _ in range(draw.randint(1, 3)):  # Its lines, some hours apart.
                pair = draw.choice([*false, *mine])
                kind = draw.choice([FIRST, NEW, NEW, BACK, GIVEN_UP, OVER, NAME])
                if pair in mine and pair not in gone and kind in (FIRST, NEW, BACK) and pair != mine[-1]:
                    pair = draw.choice(false)  # An older pair of his own that he never gave up is his as well. It proves nothing here.
                write(Line(kind, "One", None if kind == NAME else pair, None if kind in (GIVEN_UP, OVER) else mark))
                now += draw.randint(1, 7) * 3600
                check(now - 1)
            now += draw.randint(0, 2) * 3600  # He has seen it: never more than a day after the first of them.
            ended = max((k for k, line in enumerate(lines) if line.kind in (GIVEN_UP, OVER)), default=-1)
            his = next(k for k, line in enumerate(lines) if line.pair == mine[-1])
            if ended < his and draw.random() < 0.7:  # Only as long as no END stands behind his own pair.
                write(Line(BACK, "One", mine[-1], mark))
            else:  # A new pair of his own. The end of the one before may well be left out.
                if draw.random() < 0.5:
                    write(Line(GIVEN_UP, "One", mine[-1], None))
                    gone[mine[-1]] = now
                mine.append(_pair(made))
                made += 1
                write(Line(NEW, "One", mine[-1], mark))
            for hours in sorted(draw.sample(range(1, 24), 4)):
                check(now + hours * 3600)
            if draw.random() < 0.5:
                now += WAIT + 1
                assert check(now) == mine[-1]
            now += draw.randint(1, 10) * 3600


@pytest.mark.parametrize("end", [GIVEN_UP, OVER])
@pytest.mark.parametrize("again", [FIRST, NEW, BACK])
def test_a_pair_that_was_given_up_never_comes_back(end, again):
    """The computer is lost, and whoever has it holds the pair. Its owner has given it up: that is the very case the END is made for."""
    mark, lost = rules.mark(KEY, "One", "harbor"), _pair(1)
    for named in (True, False) if end == OVER else (True,):
        lines = [(1, Line(FIRST, "One", lost, mark)), (2, Line(end, "One", lost if named else None, None)), (3, Line(again, "One", lost, mark))]
        heads = Heads([Head(1, b"", 0), Head(2, b"", 1000), Head(3, b"", 2000), Head(3, b"", 2000 + 9 * WAIT)])
        for pinned in (None, lost):
            assert rules.standing(lines, heads, elsewhere=lambda n, line: False, pinned=pinned) == rules.Standing(ended=end)
        # Nor does it stand in the way of the new one, or bring a name along.
        after = [*lines, (4, Line(NEW, "One", _pair(2), mark)), (5, Line(again, "One", lost, rules.mark(KEY, "One", "studio")))]
        heads = Heads([Head(5, b"", 0), Head(5, b"", 2 * WAIT)])
        assert rules.standing(after, heads, elsewhere=lambda n, line: False).pair == _pair(2)
        assert rules.holder(after, heads, lambda line: line.mark == mark) == "One"


@pytest.mark.parametrize("said", [
    [(NEW, 9, 0), (BACK, 1, 10)], [(FIRST, 9, 0), (BACK, 1, 10)], [(NEW, 9, 0), (NEW, 2, 10)], [(NEW, 9, 0), (NEW, 1, 10)], [(FIRST, 9, 0), (NEW, 8, 5), (BACK, 1, 20)]])
def test_a_false_pair_that_was_answered_in_time_never_counts(said):
    """The orders of lines that got through before: a 01 in place of a 02, and one that is overtaken while it waits."""
    mark = rules.mark(KEY, "One", "harbor")
    lines = [(n, Line(kind, "One", _pair(pair), mark)) for n, (kind, pair, _) in enumerate([(FIRST, 1, -900), *said], 1)]

    def pair(hour, pinned=None):
        signed = [Head(n, b"", (at + 1000) * 3600) for n, (_, _, at) in enumerate([(FIRST, 1, -900), *said], 1) if at <= hour]
        return rules.standing(lines, Heads([*signed, Head(signed[-1].n, b"", (hour + 1000) * 3600 + 1)]), elsewhere=lambda n, line: False, pinned=pinned).pair

    his, answered = _pair(said[-1][1]), said[-1][2]
    assert {pair(hour) for hour in range(answered + 24)} == {None} and pair(answered + 24) == his
    if said[-1][0] == BACK:
        assert all(pair(hour, his) == his for hour in range(answered, answered + 48))  # Who has it pinned goes on at once.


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
    # A 06 that brings nothing back moves no name, neither away nor to its own number.
    assert leads(lines(one, (BACK, "One", "studio", 9)), (2, 5)) == "One"
    assert leads(lines(one, (BACK, "Two", "harbor", 9)), (2, 5), (2, 6 + WAIT)) == "One"
    assert leads(lines(one, (NEW, "One", "harbor", 3), (BACK, "One", "studio", 1)), (3, 5)) is None
