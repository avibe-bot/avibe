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

import os
from pathlib import Path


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
