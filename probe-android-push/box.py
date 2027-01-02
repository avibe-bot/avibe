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

BOX, RUN = os.environ["WALK_BOX"], os.environ["GITHUB_RUN_ID"]
KEY = Path(os.environ["WALK_KEY"])
REPOSITORY = "https://github.com/avibe-bot/avibe.git"
RAW = "https://raw.githubusercontent.com/avibe-bot/avibe"


class Stop(Exception):
    """Its text is one of this walk's own sentences."""


def say(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}", flush=True)


def box_head() -> str | None:
    with urllib.request.urlopen(f"{REPOSITORY}/info/refs?service=git-upload-pack", timeout=40) as reply:
        found = re.search(rb"([0-9a-f]{40}) refs/heads/" + re.escape(BOX.encode()) + rb"\n", reply.read())
    return found[1].decode() if found else None


def laid(name: str, head: str) -> str:
    return urllib.request.urlopen(f"{RAW}/{head}/{name}", timeout=30).read(2000).decode().strip()


def word(expected: str, minutes: int) -> None:
    say(f"waits for the word {expected}")
    end = time.monotonic() + minutes * 60
    while time.monotonic() < end:
        try:
            if (head := box_head()) and laid("go.txt", head).split() == [RUN, expected] and time.monotonic() < end:
                return say(f"the word {expected} is there")
        except Exception:  # noqa: BLE001  # A commit without the file, or a line that broke.
            pass
        time.sleep(6)
    raise Stop(f"the word {expected} did not come in {minutes} minutes")


def opened(name: str, head: str) -> str:
    return subprocess.run(
        ["openssl", "pkeyutl", "-decrypt", "-inkey", str(KEY), "-pkeyopt", "rsa_padding_mode:oaep",
         "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256"],
        input=base64.b64decode(laid(name, head)), capture_output=True, check=True,
    ).stdout.decode().strip()


def account() -> str:
    """The address, sealed for this run alone like a code: a workflow can be read by its number for ever."""
    say("waits for the sealed address")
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


def code(number: int, before: str | None) -> str:
    """The six digits of this run's mail NUMBER. Each mail of each run has a file of its own, so an earlier code can never be taken
    for a later one, and only a commit counts that came after the question. What is read too late is not used."""
    if before is None:
        raise Stop("the box could not be read before the question, so nothing in it is known to be new")
    end = time.monotonic() + 1200
    while time.monotonic() < end:
        try:
            if (head := box_head()) and head != before:
                digits = opened(f"{RUN}-code-{number}.b64", head)
                if re.fullmatch(r"[0-9]{6}", digits) and time.monotonic() < end:
                    return digits
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5)
    raise Stop("no sealed code came in 20 minutes")
