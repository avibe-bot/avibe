"""PERMISSIONS-013: what an ordinary mail shows is what stood on his card, and what stands in its text. The table of cases is held by avibe.bot too."""
import html
import json
from pathlib import Path
import re
import time

import pytest

from core import mail_html

CASES = json.loads((Path(__file__).parent / "fixtures/mail_html.json").read_text())


@pytest.mark.parametrize("case", CASES["shown"], ids=lambda case: case["name"])
def test_a_text_is_shown_whole_or_not_at_all(case):
    text = mail_html.clean(case["text"])
    page = mail_html.render(text)
    assert page == case["html"]
    if page is not None:
        assert mail_html.check(page)
        shown = html.unescape(re.sub(r"<[^>]*>", "", page))
        for word in re.findall(r"[^\W\d_]{2,}", text):
            assert word in shown or word == "mailto"


@pytest.mark.parametrize("page", CASES["refused"])
def test_a_changed_avibe_gets_nothing_else_through(page):
    assert not mail_html.check(page)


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
    page = mail_html.render(mail_html.clean(text[:K]))
    assert page is None or mail_html.check(page) and len(page) <= mail_html.SIZE
    assert time.perf_counter() - began < 5  # On this Mac the worst takes half a second.


def test_no_sign_that_turns_the_writing_is_kept():
    assert mail_html.clean("a\u202eb\u2066c\ufeff\x07\r\nd\re") == "abc\nd\ne" and mail_html.clean("👨\u200d👩\u200d👧") == "👨\u200d👩\u200d👧"


def test_one_text_too_long_is_bare():
    assert mail_html.render("é" * (K // 2)) and mail_html.render("é" * (K // 2 + 1)) is None
