"""PERMISSIONS-013: what an ordinary mail shows is what stood on his card, and what stands in its text. The table of cases is held by avibe.bot too."""
import html
import json
from pathlib import Path
import re
import time
import unicodedata

import pytest

from core import mail_html

FILES = lambda case: [mail_html.Shown(*file) for file in case.get("files", ())]  # noqa: E731
CASES = json.loads((Path(__file__).parent / "fixtures/mail_html.json").read_text())


@pytest.mark.parametrize("case", CASES["shown"], ids=lambda case: case["name"])
def test_a_text_is_shown_whole_or_not_at_all(case):
    text = mail_html.clean(case["text"])
    page, _ = mail_html.render(text, FILES(case))
    assert page == case["html"]
    if page is not None:
        assert mail_html.check(page, FILES(case))
        shown = html.unescape(re.sub(r"<[^>]*>", "", re.sub(r'<img [^>]* alt="([^"]*)">', r"\1", page)))
        for word in re.findall(r"[^\W\d_]{2,}", text):
            assert word in shown or word == "mailto"


@pytest.mark.parametrize("page", CASES["refused"])
def test_a_changed_avibe_gets_nothing_else_through(page):
    assert not mail_html.check(page)


@pytest.mark.parametrize("page", CASES["refused_with_files"]["pages"])
def test_a_picture_is_one_of_this_mail_and_stands_once(page):
    assert not mail_html.check(page, FILES(CASES["refused_with_files"]))


@pytest.mark.parametrize("head, kind", [(b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff\xe0", "image/jpeg"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"), (b"RIFF\1\2\3\4WEBPVP8 ", "image/webp"), (b"RIFF\1\2\3\4WAVEfmt ", None),
                                        (b"<svg xmlns=", None), (b"\0\0\0\x18ftypheic", None), (b"\x89PNG\n", None), (b"GIF88a", None), (b"BM", None), (b"", None)])
def test_a_picture_is_told_by_its_first_bytes(head, kind):
    assert mail_html.picture(head) == kind


K = 32 * 1024
HEAVY = {
    "words": "words and more. " * 2048, "stars": "*a " * 1990, "pairs": "**a** " * 1000, "nested stars": "*a **b " * 1000 + " c** d*" * 1000, "quotes": ">" * K, "lists": "- " * 16000 + "a", "numbers": "1. " * 10000 + "a",
    "stairs": "\n".join("  " * n + "- a" for n in range(170)), "a wide table": "|a" * 1000 + "|\n" + "|-" * 1000 + "|\n" + "|\n" * 2000, "cells": "|a" * 8 + "|\n" + "|-" * 8 + "|\n" + "|" * 4000, "tables": "|a|b|\n|-|-|\n" + "|1|2|\n" * 1660,
    "links": "[a](" * 8000, "brackets": "[" * 1000 + "a" + "]" * 1000, "ticks": "".join("`" * n + " " for n in range(1, 250)), "ten deep": ("> " * 10 + "a\n") * 1400, "escapes": "\\*" * 16000, "angles": "<a " * 10000,
    "ampersands": "&" * K, "addresses": "<https://a.example/> " * 1500, "at": "a@" * 16000,
}


@pytest.mark.parametrize("text", HEAVY.values(), ids=HEAVY)
def test_no_text_holds_up_the_computer_it_is_written_on(text):
    began = time.perf_counter()
    page, _ = mail_html.render(mail_html.clean(text[:K]))
    assert page is None or mail_html.check(page) and len(page) <= mail_html.SIZE
    assert time.perf_counter() - began < 5  # On this Mac the worst takes half a second.


def test_an_address_too_long_to_be_followed_is_words():
    page, _ = mail_html.render("[a](https://a.example/" + "x" * 5000 + ")")
    assert page.startswith("<p>a (https://a.example/xxx") and "<a" not in page


def test_no_sign_that_turns_the_writing_is_kept():
    assert mail_html.clean("a\u202eb\u2066c\ufeff\x07\r\nd\re") == "abc\nd\ne" and mail_html.clean("👨\u200d👩\u200d👧") == "👨\u200d👩\u200d👧"


def test_no_word_can_be_hidden_in_signs_that_nobody_sees():
    """Of each family of them a whole letter can be made: one sign, or a few, for every letter of it. Behind an emoji too."""
    secret = "PIN 4711"
    hidden = ("".join(chr(0xE0000 + ord(ch)) for ch in secret), "".join(chr(0xE0100 + ord(ch)) for ch in secret), "".join(chr(0xFE00 + n) for ch in secret for n in divmod(ord(ch), 16)),
              "".join("\u200c\u200d"[int(bit)] for ch in secret for bit in f"{ord(ch):08b}"), "".join("\ufe0e\ufe0f"[int(bit)] for ch in secret for bit in f"{ord(ch):08b}"))
    for each in hidden:
        assert mail_html.clean(f"At three.{each}") == "At three." and mail_html.clean("".join(a + b for a, b in zip("At three", each))) == "At three"
        assert len(mail_html.clean(f"😀{each}")) <= 2  # One of them may belong to it.
        assert mail_html.clean("".join(a + b for a, b in zip("─" * 64, each))) == "─" * min(64, len(each))
    drawn = {*range(0x600, 0x606), 0x6DD, 0x70F, 0x890, 0x891, 0x8E2, 0x110BD, 0x110CD}  # These have a shape of their own. Python 3.10 does not know 0x890 and 0x891 yet.
    assert {n for n in range(0x110000) if (unicodedata.category(chr(n)) == "Cf" or n in drawn) and mail_html.clean(f"a{chr(n)}b") != "ab"} == drawn


@pytest.mark.parametrize("text", ["👨\u200d👩\u200d👧", "👁\ufe0f\u200d🗨\ufe0f", "❤\ufe0f\u200d🔥", "🧑🏽\u200d💻", "🏳\ufe0f\u200d🌈", "1\ufe0f\u20e3 #\ufe0f\u20e3", "☎\ufe0f ©\ufe0f ㊗\ufe0f ↔\ufe0e ⏏\ufe0f ⭐\ufe0f", "🙂\u200d↔\ufe0f", "⛓\ufe0f\u200d💥", "می\u200cخواهم", "क्\u200dष"])
def test_what_joins_or_shapes_something_stays(text):
    assert mail_html.clean(text) == text


@pytest.mark.parametrize("end", ["\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"])
def test_two_lines_never_grow_into_one_word(end):
    assert mail_html.clean(f"one{end}two") == "one\ntwo"


def test_one_text_too_long_is_not_shown():
    assert mail_html.render("é" * (K // 2))[0] and mail_html.render("é" * (K // 2 + 1)) == (None, None)


@pytest.mark.parametrize("text, line", [("a\n\n01. x", 3), ("a\n\n\n![a](b.png 'c')", 4), ("| a |\n|---|\n| 1 |\n| 1 | 2 |", 4), ("> a\n>\n> [b](https://a.example 'c')", 3), ("a" * 40000, None)], ids=range(5))
def test_what_cannot_be_shown_says_from_which_line_on(text, line):
    assert mail_html.render(text) == (None, line)


@pytest.mark.parametrize("text, line", [("a\n\n[b](https://a.example/?x=1&lt;y=2)\n\nc", 3), ("[1] " * 1100, None), ("a_b " * 2100, None), ("```\n" + "[INFO]\n" * 1100 + "```", None), ("> " * 12 + "x", None), ("- - - - - - - - - - - - x", None), ("|a|b|c|d|e|f|g|h|i|j|\n|-|-|-|-|-|-|-|-|-|-|\n" + "|1|\n" * 600, None)], ids=range(7))
def test_too_much_is_told_from_a_line_that_cannot_be_shown(text, line):
    assert mail_html.render(text) == (None, line)
