"""Control files a stand-in process writes for a test to read.

A file that has been created is not a file that has been written: `write_text` and a shell redirection create it
empty and fill it a moment later, so a reader that treats "exists" as "ready" can read nothing, or part of it.
The rule for every control file that carries content:

- the writer publishes it atomically (`publish`: a temporary name in the same directory, then a rename), and the
  content ends with a newline;
- the reader takes the content only through `complete`, which returns it for a file that is whole and None for a
  file that is missing, empty or does not end with the newline.

A file that carries no content (a gate the test releases) is an event, and its existence is the whole signal.
"""
from __future__ import annotations

from collections.abc import Callable
import errno
import os
from pathlib import Path
from sys import platform
from time import monotonic, sleep


def publish(path, text):
    """Make `text` appear at `path` all at once, newline-terminated."""
    path = Path(path)
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    partial.write_text(f"{text}\n", encoding="utf-8")
    os.replace(partial, path)


def complete(path):
    """The content of a whole control file, else None: missing, empty and unterminated all mean "not there yet"."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return text if text.endswith("\n") else None


def wait_for_file(
    path: Path, *, timeout: float = 20, poll: Callable[[], int | None] = lambda: None,
) -> str:
    """Read one terminated record. Pass poll only if the writer must stay alive."""
    budget = timeout * (2 if os.environ.get("CI") else 1)
    message = wait_for_owner_witness(path, deadline=monotonic() + budget, poll=poll)
    if message is None:
        exit_code = poll()
        reason = f"writer exited with {exit_code}" if exit_code is not None else f"timed out after {budget:g}s"
        raise AssertionError(f"No complete record in {path.name}: {reason}")
    return message.removesuffix("\n")


def wait_for_owner_witness(path: Path, *, deadline: float, poll: Callable[[], int | None]) -> str | None:
    """Poll a live owner's witness without mistaking a Windows sharing denial for absence."""
    denial_deadline = None
    while True:
        try:
            message = complete(path)
        except PermissionError as exc:
            # The renamed file can be visible before a Windows open succeeds.
            # CRT-backed io.open may expose only EACCES, without a winerror.
            winerror = getattr(exc, "winerror", None)
            if platform != "win32" or not (
                winerror in {5, 32, 33} or (winerror is None and exc.errno == errno.EACCES)
            ):
                raise
            now = monotonic()
            if denial_deadline is None:
                denial_deadline = min(now + 1.0, deadline)
            if poll() is not None or now >= denial_deadline:
                raise  # retain the denied filename and OS error
            sleep(min(0.01, denial_deadline - now))
            continue
        if message is not None or poll() is not None or monotonic() >= deadline:
            return message
        sleep(0.01)
