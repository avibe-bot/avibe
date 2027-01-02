"""The way of a code into a hosted run: the boundary, and nothing of the screen.

The account's address and a mail's six digits are sealed by the custodian with the public key of this one run and laid on a branch. Only this
machine holds the other half. Nothing here prints either; what goes wrong is named by one of this file's sentences.
"""
import base64
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from rows import write as row

BOX, RUN = os.environ["WALK_BOX"], os.environ["GITHUB_RUN_ID"]
KEY = Path(os.environ["WALK_KEY"])
REPOSITORY = "https://github.com/avibe-bot/avibe.git"
RAW = "https://raw.githubusercontent.com/avibe-bot/avibe"


class Stop(Exception):
    """Ends the walk with one of its own sentences, kept apart from the numbers and from whom it is about."""

    def __init__(self, sentence: str, *numbers: float, about: str = ""):
        super().__init__()
        self.sentence, self.numbers, self.about = sentence, numbers, about


def box_head() -> str | None:
    with urllib.request.urlopen(f"{REPOSITORY}/info/refs?service=git-upload-pack", timeout=40) as reply:
        found = re.search(rb"([0-9a-f]{40}) refs/heads/" + re.escape(BOX.encode()) + rb"\n", reply.read())
    return found[1].decode() if found else None


def laid(name: str, head: str) -> str:
    return urllib.request.urlopen(f"{RAW}/{head}/{name}", timeout=30).read(2000).decode().strip()


def word(expected: str, minutes: int) -> None:
    row("note", "waits for this word", about=expected)
    end = time.monotonic() + minutes * 60
    while time.monotonic() < end:
        try:
            if (head := box_head()) and laid("go.txt", head).split() == [RUN, expected] and time.monotonic() < end:
                return row("note", "the word is there", about=expected)
        except Exception:  # noqa: BLE001  # A commit without the file, or a line that broke.
            pass
        time.sleep(6)
    raise Stop("the word did not come in {count} minutes", minutes, about=expected)


def opened(name: str, head: str) -> str:
    return subprocess.run(
        ["openssl", "pkeyutl", "-decrypt", "-inkey", str(KEY), "-pkeyopt", "rsa_padding_mode:oaep",
         "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256"],
        input=base64.b64decode(laid(name, head), validate=True), capture_output=True, check=True, timeout=20,
    ).stdout.decode()


def account() -> str:
    """The address, sealed for this run alone like a code: a workflow can be read by its number for ever."""
    row("note", "waits for the sealed address")
    end = time.monotonic() + 2400
    while time.monotonic() < end:
        try:
            if head := box_head():
                address = json.loads(opened(f"{RUN}-names.b64", head))["email"]
                if re.fullmatch(r"[A-Za-z0-9+._-]+@[A-Za-z0-9.-]+", address) and time.monotonic() < end:
                    return address
        except Exception:  # noqa: BLE001
            pass
        time.sleep(6)
    raise Stop("no sealed address came in 40 minutes")


class Request:
    """One question for one mail: its number, the head of the box right before it, and until when its answer counts."""
    asked = 0

    def __init__(self, most: int):
        if Request.asked >= most:
            raise Stop("the codes agreed for this run are used")
        self.before = box_head()
        if self.before is None:
            raise Stop("the box cannot be read, so no code is asked for")
        Request.asked += 1
        self.number, self.end, self.used = Request.asked, time.monotonic() + 1200, False


def code(request: Request) -> str:
    """The six digits for this one question, once. Each mail of each run has a file of its own, sealed for this run's key,
    and only a commit counts that came after the question. What is read too late is not used."""
    if request.used or request.number != Request.asked:
        raise Stop("this question has had its answer")
    while time.monotonic() < request.end:
        try:
            if (head := box_head()) and head != request.before:
                digits = opened(f"{RUN}-code-{request.number}.b64", head)
                if re.fullmatch(r"[0-9]{6}", digits) and time.monotonic() < request.end:
                    request.used = True
                    return digits
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5)
    request.used = True
    raise Stop("no sealed code came in 20 minutes")


def once(pairs: list[tuple[str, object]]) -> dict:
    """A field that stands twice has no meaning."""
    if len(told := dict(pairs)) != len(pairs):
        raise ValueError
    return told


class Pairing:
    """One question for the key that binds one Avibe of this run, asked once. Like a code: the head before it, and a limit."""
    asked: set[str] = set()

    def __init__(self, which: str):
        if which not in ("walnut", "hazel") or which in Pairing.asked:
            raise Stop("no such Avibe, or it has asked for its key already")
        self.before = box_head()
        if self.before is None:
            raise Stop("the box cannot be read, so no key is asked for")
        Pairing.asked.add(which)
        self.which, self.end, self.used = which, time.monotonic() + 1200, False


def pairing(question: Pairing) -> tuple[str, str]:
    """The Avibe's name on avibe.bot and its key. The seal itself says to which question it belongs: this run, this Avibe, and
    the head on which the box stood when it was asked. Under another name, or laid again, it is no answer."""
    if question.used:
        raise Stop("this question has had its answer")
    belongs = {"run": RUN, "attempt": "1", "scene": question.which, "after": question.before}
    while time.monotonic() < question.end:
        try:
            if (head := box_head()) and head != question.before:
                told = json.loads(opened(f"{RUN}-pair-{question.which}.b64", head), object_pairs_hook=once)
                name, key = told.pop("name"), told.pop("key")
                if (told == belongs and re.fullmatch(r"[a-z0-9]{3,40}", name) and re.fullmatch(r"vrp_[A-Za-z0-9_-]{8,64}", key)
                        and time.monotonic() < question.end):
                    question.used = True
                    return name, key
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5)
    question.used = True
    raise Stop("no sealed key came in 20 minutes")
