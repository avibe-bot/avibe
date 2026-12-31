"""The end of a letter that names its files (mail contract, part F, 6 and 7): one spelling, and only what avibe.bot has as well."""
import hashlib
import time

import pytest

from core import mail_enclosed as e
from core.mail import MAX_BODY_BYTES, MailError
from core.mail_sending import KINDS


def _file(name="report final.pdf", size=3_145_728, data=b"x"):
    return e.Enclosed(name, size, e.sum43(hashlib.sha256(data).digest()))


TWO = [_file(), _file("海边 (2).jpg", 0, b"")]


def test_it_reads_as_a_letter_and_names_each_file():
    whole = e.written("Here they are.\n", TWO)
    assert whole == ("Here they are.\n\n-- \nIf you can read this line, the files of this letter did not come. Update this Avibe, then ask for them again:\n"
                     f"- 3145728 {TWO[0].sha256} report final.pdf\n- 0 47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU 海边 (2).jpg")
    assert e.apart(whole) == ("Here they are.", TWO)
    assert e.apart(e.written("", TWO)) == ("", TWO) and e.written("Hello.\n", []) == "Hello.\n"


@pytest.mark.parametrize("change", [lambda s: s + "\n", lambda s: s + " ", lambda s: s + "\n\nBye.", lambda s: s.replace("-- \n", "--\n"), lambda s: s.replace("\n\n-- ", "\n-- "), lambda s: s.replace("- 3145728", "- 03145728"),
                                    lambda s: s.replace("- 3145728", "- -1"), lambda s: s.replace("- 3145728", "-  3145728"), lambda s: s.replace("- 3145728", "* 3145728"), lambda s: s.replace(TWO[0].sha256, TWO[0].sha256[:-1]), lambda s: s.replace(TWO[0].sha256, TWO[0].sha256[:-1] + "B"),
                                    lambda s: s.replace("report final.pdf", "../report.pdf"), lambda s: s.replace("report final.pdf", ".pdf"), lambda s: s.replace("report final.pdf", "a  b.pdf"), lambda s: s.replace("report final.pdf", "海边 (2).JPG"), lambda s: s.replace("ask for them", "ask for it"),
                                    lambda s: s.replace("- 3145728", "- 2000000001"), lambda s: s.replace("- 0 ", "- 1999999999 ")], ids=range(18))
def test_anything_else_is_a_text_like_any_other(change):
    said = change(whole := e.written("Here they are.", TWO))
    assert said != whole and e.apart(said) == (said, [])


def test_only_the_last_one_counts():
    first = e.written("One.", [_file("a.pdf")])
    assert e.apart(first + "\n\n" + e.written("", TWO)) == (first, TWO)


def test_it_counts_only_if_avibe_bot_has_the_same():
    whole, there = e.written("Here.", TWO), [e.lies(3_145_728), e.lies(0)]
    assert e.came(whole, there) == ("Here.", TWO)
    for other in (None, [], there[:1], [*there, 65_584], there[::-1], [there[0] + 65_536, there[1]]):
        assert e.came(whole, other) == (whole, [])
    assert e.came("Here.", there) == ("Here.", [])


def test_nobody_makes_files_appear_by_writing_them():
    with pytest.raises(MailError) as refused:
        e.written(e.written("Look:", TWO), [])
    assert refused.value.code == "ends_like_files"


def test_what_does_not_fit_says_how_much_does():
    many = [_file(f"{n:03d} {'x' * 90}.jpg", 1) for n in range(100)]
    with pytest.raises(MailError) as refused:
        e.written("a" * 20_000, many)
    left = refused.value.details["left"]
    assert refused.value.code == "no_room_for_files" and 12_000 < left < 20_000
    assert len(e.written("a" * left, many).encode()) == MAX_BODY_BYTES and e.apart(e.written("a" * left, many))[1] == many
    for files, code in (([*many, _file("y", 1)], "too_many_files"), ([_file("a", 1_000_000_000), _file("b", 1_000_000_001)], "files_too_large")):
        with pytest.raises(MailError) as refused:
            e.written("Hello.", files)
        assert refused.value.code == code


@pytest.mark.parametrize("size, there", [(0, 65_584), (1, 65_584), (65_222, 65_584), (65_223, 131_120), (e.PIECE, 16_842_800), (e.PIECE + 1, 16_842_800 + 65_584), (2_000_000_000, 2_007_832_192)])
def test_how_long_it_is_where_it_waits(size, there):
    """The same numbers as in avault and at avibe.bot."""
    assert e.lies(size) == there


@pytest.mark.parametrize("text", ["-- \nIf you can read this line, the files of this letter did not come. Update this Avibe, then ask for them again:\n" * 400, "\n\n-- \n" * 5000, "- 1 " + "A" * 43 + " x\n" * 600, "\n" * 32_000], ids=range(4))
def test_no_text_holds_anybody_up(text):
    began = time.perf_counter()
    e.apart(text)
    assert time.perf_counter() - began < 0.5


def test_programs_are_named_like_everything_else():
    """Whether one goes, or is fetched, is asked elsewhere: of whom it is for, and of whom it is from."""
    name = f"setup.{sorted(KINDS)[0]}"
    assert e.apart(e.written("Here.", [_file(name)]))[1][0].name == name
