"""A heredoc example an Agent copies must work as a whole shell snippet, not only parse as arguments.

A shell ends a heredoc only at a line that is exactly its terminator, and a quoted heredoc passes backticks and `$`
through untouched. Each example below runs in a real `bash` against a stub `vibe` that records its arguments and the
standard input it was given, so an indented terminator or an expanded `$` fails here and not in an Agent's shell.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_vibe_cli import _parser_leaves
from vibe import cli

ROOT = Path(__file__).resolve().parents[1]
_STUB = '#!/bin/sh\nprintf "%s\\n" "$@" > "$OUT/args"\ncat > "$OUT/stdin"\n'
_DOCS = [
    *(ROOT / "docs").glob("CLI*.md"),
    *(ROOT / "docs").glob("COMMANDS*.md"),
    *(ROOT / "skills").rglob("*.md"),
    *(ROOT / "core" / "prompts").glob("*.md"),
]


def _snippets(text: str) -> list[tuple[str, str]]:
    """(shell snippet, expected stdin) for every `vibe ... <<'MSG_END'` example in `text`."""
    lines = text.splitlines()
    found = []
    for start, line in enumerate(lines):
        if not re.match(r"^\s{0,2}vibe \S", line):
            continue
        end = start
        while lines[end].rstrip().endswith("\\") and end + 1 < len(lines):
            end += 1
        if not re.search(r"<<'MSG_END'\s*(#.*)?$", lines[end]):
            continue
        body = []
        for follow in lines[end + 1:]:
            if follow == "MSG_END":
                break
            body.append(follow)
        else:
            raise AssertionError(f"no column-zero MSG_END closes the example at: {line.strip()}")
        # A placeholder such as <waiter command> stands for a value; the shell needs one.
        command = [re.sub(r"(?<!<)<[^<>\n']+>", "x", piece.strip() if i == 0 else piece) for i, piece in enumerate(lines[start:end + 1])]
        found.append(("\n".join([*command, *body, "MSG_END"]) + "\n", "".join(f"{b}\n" for b in body)))
    return found


def _run(snippet: str, tmp_path: Path) -> tuple[list[str], str]:
    stub = tmp_path / "bin" / "vibe"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(_STUB)
    stub.chmod(0o755)
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    env = {"PATH": f"{stub.parent}:/usr/bin:/bin", "OUT": str(out)}
    done = subprocess.run([shutil.which("bash") or "bash", "-c", snippet], env=env, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    return (out / "args").read_text().splitlines(), (out / "stdin").read_text()


def _check(snippet: str, expected: str, tmp_path: Path) -> None:
    args, stdin = _run(snippet, tmp_path)
    assert stdin == expected
    assert args[:1] == ["send"] or args[:2] == ["topic", "new"] or "--message-file" in args or "-" in args
    assert "MSG_END" not in stdin.splitlines()


@pytest.mark.parametrize("doc", _DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_documented_heredoc_examples_run_as_written(doc, tmp_path):
    for snippet, expected in _snippets(doc.read_text(encoding="utf-8")):
        _check(snippet, expected, tmp_path)


def test_help_epilog_heredoc_examples_run_as_written(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    seen = 0
    for _path, parser in _parser_leaves(cli.build_parser()):
        for snippet, expected in _snippets(parser.epilog or ""):
            _check(snippet, expected, tmp_path)
            seen += 1
    assert seen >= 4


def test_the_show_reply_hint_runs_as_written(tmp_path):
    from core.show_session_events import _format_dispatch_text

    text = _format_dispatch_text(
        "human.annotation.created", {"intent": "question", "text": "Why?"}, {}, event_id="show_evt_1a2b3c4d", session_id="sesplain00000",
    )
    snippets = _snippets(text)
    assert len(snippets) == 1
    _check(*snippets[0], tmp_path)
