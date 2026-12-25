"""CLI parser, exact help, control envelope, output shaping, and offer-line tests for ``vibe room``."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import shlex
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import room_texts
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.agent_input import (
    HARNESS_SOURCE_FIELDS,
    VOICE_INPUT_LINE,
    AgentInputMetadata,
    harness_hints,
    harness_label,
)
from core.control_requests import failure, result as control_result
from vibe import cli, internal_client, room_cli


REAL_REF = "msg_000648a1f3c2e0b19d4e7a2@3"
NEXT_REF = "msg_000648a1f3c2e0b19d4e7a2@4"


def _run_cli(monkeypatch, capsys, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["vibe", *argv])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    out, err = capsys.readouterr()
    code = exited.value.code if isinstance(exited.value.code, int) else 1
    return code, out, err


# ---------------------------------------------------------------------------
# 1. Verbatim Product copy table (core/room_texts.py)
# ---------------------------------------------------------------------------


def test_room_texts_match_product_literals_for_every_key():
    """Guard every Product-owned string in core/room_texts.py against drift."""
    assert room_texts.OFFER == (
        "[The user has not replied to your last message ({ref}). A message you send now is added below it "
        "and can notify them. Rewriting replaces your last message in place and does not notify them:\n"
        "vibe room rewrite {ref} --text-file - <<'REWRITE_END'\n"
        "(the whole new text, buttons included)\n"
        "REWRITE_END\n"
        "vibe room withdraw {ref} takes its text off the chat.]"
    )
    assert room_texts.HELP == {
        "room": (
            "usage: vibe room {rewrite,withdraw} ...\n"
            "Change your latest message in a room until a person writes there after it.\n"
            "  rewrite REF [--text-file PATH]   Replace it in place (reads standard input by default)\n"
            "  withdraw REF                     Take its text off the chat\n"
            "REF is the ADDRESS/NUMBER printed when you sent it (for example product/50434 or topk7m2x9qf4c/2); "
            "msg_...@N also works. A message sent to an IM app cannot be changed.\n"
        ),
        "rewrite": (
            "usage: vibe room rewrite REF [--text-file PATH]\n"
            "Replace your latest message in a room in place. The whole new text, buttons included, is read from "
            'standard input, or from PATH when --text-file is given ("-" also reads standard input). '
            "No notification is sent. Refused once a person writes after it.\n"
            "Example:\n"
            "vibe room rewrite product/50434 <<'MSG_END'\n"
            "The new text.\n"
            "MSG_END\n"
        ),
        "withdraw": (
            "usage: vibe room withdraw REF\n"
            "Take the text and buttons of your latest message in a room off the chat. The row stays and says when "
            "it was withdrawn. A notification already shown on a device keeps the old words. Refused once a person "
            "writes after it.\n"
            "Example:\n"
            "vibe room withdraw product/50434\n"
        ),
    }
    assert room_texts.DONE == {
        "rewritten": (
            "Rewritten ({ref}). The user's chat shows the new text in its place; no notification was sent. "
            "A final message of this Turn would still be added below it; <silent>...</silent> adds none."
        ),
        "withdrawn": (
            "Withdrawn ({ref}). Its text is off the user's chat; a notification already shown keeps the old "
            "words. A final message of this Turn would still be added; <silent>...</silent> adds none."
        ),
    }
    assert room_texts.REPLAYED == {
        "rewritten": (
            "Already made ({ref}); this run changed nothing. "
            "A final message of this Turn would still be added below it; <silent>...</silent> adds none."
        ),
        "withdrawn": (
            "Already withdrawn ({ref}); this run changed nothing. "
            "A final message of this Turn would still be added; <silent>...</silent> adds none."
        ),
    }
    assert room_texts.REFUSED == {
        "not_partner": "Not changed. Only a partner's own Session can run vibe room.",
        "not_owner": (
            "Not changed. This requires the instance owner's authority; a member's Turn cannot change a sent message."
        ),
        "not_running": "Not changed. A partner can change a sent message only while its own Turn is running.",
        "not_yours": (
            "Not changed. There is no message of yours at {ref}. Use the address/number printed when you sent it."
        ),
        "frozen": (
            "Not changed. A person has written in that room since, so that message can no longer be changed. "
            "What you write next is a new message."
        ),
        "superseded": (
            "Not changed. {ref} is no longer the latest changeable message in that room. "
            "What you write next is a new message."
        ),
        "stale": "Not changed. {ref} is an older revision; the user's chat shows {current_ref}.",
        "disabled": "Not changed. Changing a sent message is turned off in this Avibe.",
        "im_not_editable": (
            "Not changed. This Turn has, or may have, input from a chat app, so main-chat messages cannot be changed "
            "in it (topics still can). What you write next is a new message."
        ),
        "unsupported_content": (
            "Not changed. A message with an attachment, an image, a card or a Vault marker cannot be rewritten "
            "or withdrawn, and a new text cannot contain one (`![`, `file://` and `$<` count as one). "
            "The old text is still shown."
        ),
        "invalid_text.empty": "Not changed. The new text has no words to show.",
        "invalid_text.too_long": "Not changed. The new text has {count} characters; the limit is {limit}.",
        "invalid_text.not_utf8": "Not changed. The new text is not valid UTF-8.",
        "invalid_request": (
            "Not changed. Expected: vibe room rewrite ADDRESS/NUMBER <<'MSG_END' (or --text-file PATH), "
            "or vibe room withdraw ADDRESS/NUMBER."
        ),
        "service_unavailable": (
            "This call changed nothing: a fault inside Avibe. The same command may work on a second try; "
            "if it fails again, what you write next is a new message."
        ),
        "execution_unknown": (
            "It is not known whether the change was made. If nothing else changed the message since, "
            "running the same command again is safe."
        ),
    }


# ---------------------------------------------------------------------------
# 2. Exact help pages and parser surface
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize(
    ("argv", "key"),
    [
        (["room"], "room"),
        (["room", "rewrite"], "rewrite"),
        (["room", "withdraw"], "withdraw"),
    ],
)
def test_room_help_pages_print_product_help_verbatim_without_rewrapping(monkeypatch, capsys, argv, key, flag):
    """Help pages print HELP[key] byte-for-byte even under narrow COLUMNS."""
    monkeypatch.setenv("COLUMNS", "40")
    code, out, err = _run_cli(monkeypatch, capsys, [*argv, flag])
    assert code == 0
    assert err == ""
    assert out == room_texts.HELP[key]


def test_top_level_help_hides_room_while_room_help_stays_exact(monkeypatch, capsys):
    """Top-level `vibe --help` must not list `room` in usage or commands."""
    code, out, err = _run_cli(monkeypatch, capsys, ["--help"])
    assert code == 0
    assert err == ""
    assert "==SUPPRESS==" not in out
    assert not re.search(r"[{,]room[,}]|^\s+room\s", out, re.MULTILINE)
    assert "Change the last message you sent" not in out

    code, room_out, room_err = _run_cli(monkeypatch, capsys, ["room", "--help"])
    assert code == 0
    assert room_err == ""
    assert room_out == room_texts.HELP["room"]


def test_room_rewrite_help_example_and_offer_commands_parse():
    """The quoted-heredoc example in HELP['rewrite'] and the commands in OFFER parse with the live CLI parser."""
    parser = cli.build_parser()
    examples = [
        line.strip()
        for line in room_texts.HELP["rewrite"].splitlines()
        if line.strip().startswith("vibe ")
    ]
    assert len(examples) == 1
    assert examples[0].endswith("<<'MSG_END'")
    cmd = re.sub(r"\s*<<'MSG_END'$", "", examples[0])
    parsed = parser.parse_args(shlex.split(cmd)[1:])
    assert parsed.command == "room"
    assert parsed.room_command == "rewrite"
    assert parsed.ref == "product/50434"
    assert parsed.text_file in (None, "-")

    offer = room_texts.OFFER.format(ref=REAL_REF)
    offer_lines = offer.splitlines()
    assert offer_lines[1] == f"vibe room rewrite {REAL_REF} --text-file - <<'REWRITE_END'"
    offer_rewrite = parser.parse_args(shlex.split(re.sub(r"\s*<<'REWRITE_END'$", "", offer_lines[1]))[1:])
    assert (offer_rewrite.command, offer_rewrite.room_command, offer_rewrite.ref, offer_rewrite.text_file) == (
        "room", "rewrite", REAL_REF, "-",
    )
    withdraw_match = re.match(r"^(vibe room withdraw \S+)\b", offer_lines[-1])
    assert withdraw_match is not None
    offer_withdraw = parser.parse_args(shlex.split(withdraw_match.group(1))[1:])
    assert (offer_withdraw.command, offer_withdraw.room_command, offer_withdraw.ref) == ("room", "withdraw", REAL_REF)


@pytest.mark.parametrize(
    "argv",
    [
        ["room"],
        ["room", "rewrite"],
        ["room", "rewrite", REAL_REF, "extra"],
        ["room", "rewrite", REAL_REF, "--text", "-"],
        ["room", "rewrite", REAL_REF, "--text-file", "-", "--json"],
        ["room", "rewrite", REAL_REF, "--text-file", "-", "--session-id", "ses_main"],
        ["room", "withdraw"],
        ["room", "withdraw", REAL_REF, "--text-file", "-"],
        ["room", "withdraw", REAL_REF, "--json"],
    ],
)
def test_room_parser_rejects_missing_or_extra_arguments(monkeypatch, capsys, argv):
    """Only the exact documented rewrite/withdraw argument shapes are accepted."""
    code, out, err = _run_cli(monkeypatch, capsys, argv)
    assert code == 2
    assert out == ""
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["code"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# 3. Both verbs, path & stdin reading, newline handling, and exact wire shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_bytes", "expected_text"),
    [
        (b"Updated text.\n", "Updated text."),
        (b"Updated text.\r\n", "Updated text."),
        (b"Updated text.\n\n", "Updated text.\n"),
        (b"Updated text.\r\n\r\n", "Updated text.\r\n"),
        (b"  keep spaces  \n", "  keep spaces  "),
        (b"no trailing newline", "no trailing newline"),
        (b"line1\r\nline2\n", "line1\r\nline2"),
        (b"bare cr\r", "bare cr\r"),
        (b"\n", ""),
        (b"", ""),
        ("你好\n---\n[👌 Continue] | [Cancel]\n".encode("utf-8"), "你好\n---\n[👌 Continue] | [Cancel]"),
    ],
)
def test_room_rewrite_reads_file_bytes_strips_one_final_newline_and_sends_exact_contract(
    monkeypatch, capsys, tmp_path, raw_bytes, expected_text
):
    """--text-file PATH decodes strict UTF-8, removes one final newline only, and sends exact keys."""
    path = tmp_path / "body.txt"
    path.write_bytes(raw_bytes)
    captured = []

    def fake_control(payload, *, timeout=None, socket_path=None):
        captured.append(payload)
        return control_result({"ok": True, "changed": True, "ref": NEXT_REF, "withdrawn": False})

    monkeypatch.setattr(internal_client, "control_request_sync", fake_control)
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", str(path)])
    assert code == 0
    assert err == ""
    assert len(captured) == 1
    assert captured[0]["operation"] == "room.rewrite"
    assert captured[0]["arguments"] == {
        "command": "room",
        "room_command": "rewrite",
        "ref": REAL_REF,
        "text": expected_text,
    }
    data = json.loads(out)
    assert data == {
        "schema_version": 1,
        "ok": True,
        "kind": "room.rewrite",
        "changed": True,
        "ref": NEXT_REF,
        "withdrawn": False,
        "message": (
            f"Rewritten ({NEXT_REF}). The user's chat shows the new text in its place; "
            "no notification was sent. A final message of this Turn would still be added below it; "
            "<silent>...</silent> adds none."
        ),
    }
    assert "<silent>...</silent>" in out


def test_room_rewrite_reads_stdin_bytes_and_preserves_silent_marker(monkeypatch, capsys):
    """--text-file - reads raw stdin bytes, removes one final newline, and formats DONE['rewritten']."""
    captured = []

    def fake_control(payload, *, timeout=None, socket_path=None):
        captured.append(payload)
        return control_result({"ok": True, "changed": True, "ref": NEXT_REF, "withdrawn": False})

    monkeypatch.setattr(internal_client, "control_request_sync", fake_control)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO("  body\r\nnext  \n\n".encode("utf-8"))))
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", "-"])
    assert code == 0
    assert err == ""
    assert captured[0]["operation"] == "room.rewrite"
    assert captured[0]["arguments"] == {
        "command": "room",
        "room_command": "rewrite",
        "ref": REAL_REF,
        "text": "  body\r\nnext  \n",
    }
    data = json.loads(out)
    assert data["ok"] is True
    assert data["changed"] is True
    assert data["withdrawn"] is False
    assert data["ref"] == NEXT_REF
    assert data["message"] == room_texts.DONE["rewritten"].format(ref=NEXT_REF)
    assert "<silent>...</silent>" in data["message"]


def test_room_withdraw_sends_exact_contract_and_formats_done(monkeypatch, capsys):
    """vibe room withdraw REF sends no text/text_file and prints DONE['withdrawn']."""
    captured = []

    def fake_control(payload, *, timeout=None, socket_path=None):
        captured.append(payload)
        return control_result({"ok": True, "changed": True, "ref": NEXT_REF, "withdrawn": True})

    monkeypatch.setattr(internal_client, "control_request_sync", fake_control)
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "withdraw", REAL_REF])
    assert code == 0
    assert err == ""
    assert captured[0]["operation"] == "room.withdraw"
    assert captured[0]["arguments"] == {
        "command": "room",
        "room_command": "withdraw",
        "ref": REAL_REF,
    }
    data = json.loads(out)
    assert data == {
        "schema_version": 1,
        "ok": True,
        "kind": "room.withdraw",
        "changed": True,
        "ref": NEXT_REF,
        "withdrawn": True,
        "message": (
            f"Withdrawn ({NEXT_REF}). Its text is off the user's chat; a notification already shown "
            "keeps the old words. A final message of this Turn would still be added; <silent>...</silent> adds none."
        ),
    }


# ---------------------------------------------------------------------------
# 4. Replays, refusals, invalid UTF-8, unreadable files, missing service, timeout, unknown codes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verb", "withdrawn", "expected_message"),
    [
        (
            "rewrite",
            False,
            f"Already made ({NEXT_REF}); this run changed nothing. "
            "A final message of this Turn would still be added below it; <silent>...</silent> adds none.",
        ),
        (
            "withdraw",
            True,
            f"Already withdrawn ({NEXT_REF}); this run changed nothing. "
            "A final message of this Turn would still be added; <silent>...</silent> adds none.",
        ),
    ],
)
def test_room_replay_uses_replayed_sentence_and_preserves_silent_marker(
    monkeypatch, capsys, verb, withdrawn, expected_message
):
    """Exact replay returns ok:true, changed:false, replayed:true with REPLAYED wording."""
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: control_result(
            {"ok": True, "changed": False, "replayed": True, "ref": NEXT_REF, "withdrawn": withdrawn}
        ),
    )
    if verb == "rewrite":
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"same\n")))
        argv = ["room", "rewrite", REAL_REF, "--text-file", "-"]
    else:
        argv = ["room", "withdraw", REAL_REF]
    code, out, err = _run_cli(monkeypatch, capsys, argv)
    assert code == 0
    assert err == ""
    data = json.loads(out)
    assert data["ok"] is True
    assert data["changed"] is False
    assert data["replayed"] is True
    assert data["ref"] == NEXT_REF
    assert data["withdrawn"] is withdrawn
    assert data["message"] == expected_message
    assert "<silent>...</silent>" in out


@pytest.mark.parametrize(
    ("backend_payload", "expected_message"),
    [
        (
            {"ok": False, "changed": False, "code": "not_partner"},
            "Not changed. Only a partner's own Session can run vibe room.",
        ),
        (
            {"ok": False, "changed": False, "code": "not_owner"},
            "Not changed. This requires the instance owner's authority; a member's Turn cannot change a sent message.",
        ),
        (
            {"ok": False, "changed": False, "code": "not_running"},
            "Not changed. A partner can change a sent message only while its own Turn is running.",
        ),
        (
            {"ok": False, "changed": False, "code": "not_yours", "ref": REAL_REF},
            f"Not changed. There is no message of yours at {REAL_REF}. Use the address/number printed when you sent it.",
        ),
        (
            {"ok": False, "changed": False, "code": "frozen"},
            "Not changed. A person has written in that room since, so that message can no longer be changed. What you write next is a new message.",
        ),
        (
            {"ok": False, "changed": False, "code": "superseded", "ref": REAL_REF},
            f"Not changed. {REAL_REF} is no longer the latest changeable message in that room. What you write next is a new message.",
        ),
        (
            {"ok": False, "changed": False, "code": "stale", "ref": REAL_REF, "current_ref": NEXT_REF},
            f"Not changed. {REAL_REF} is an older revision; the user's chat shows {NEXT_REF}.",
        ),
        (
            {"ok": False, "changed": False, "code": "disabled"},
            "Not changed. Changing a sent message is turned off in this Avibe.",
        ),
        (
            {"ok": False, "changed": False, "code": "im_not_editable"},
            "Not changed. This Turn has, or may have, input from a chat app, so main-chat messages cannot be changed in it (topics still can). What you write next is a new message.",
        ),
        (
            {"ok": False, "changed": False, "code": "unsupported_content"},
            "Not changed. A message with an attachment, an image, a card or a Vault marker cannot be rewritten or withdrawn, and a new text cannot contain one (`![`, `file://` and `$<` count as one). The old text is still shown.",
        ),
        (
            {"ok": False, "changed": False, "code": "invalid_text", "reason": "empty"},
            "Not changed. The new text has no words to show.",
        ),
        (
            {"ok": False, "changed": False, "code": "invalid_text", "reason": "too_long", "count": 30001, "limit": 30000},
            "Not changed. The new text has 30001 characters; the limit is 30000.",
        ),
        (
            {"ok": False, "changed": False, "code": "invalid_text", "reason": "not_utf8"},
            "Not changed. The new text is not valid UTF-8.",
        ),
        (
            {"ok": False, "changed": False, "code": "invalid_request"},
            "Not changed. Expected: vibe room rewrite ADDRESS/NUMBER <<'MSG_END' (or --text-file PATH), or vibe room withdraw ADDRESS/NUMBER.",
        ),
        (
            {"ok": False, "changed": False, "code": "service_unavailable"},
            "This call changed nothing: a fault inside Avibe. The same command may work on a second try; if it fails again, what you write next is a new message.",
        ),
        (
            {"ok": False, "changed": None, "code": "execution_unknown"},
            "It is not known whether the change was made. If nothing else changed the message since, running the same command again is safe.",
        ),
    ],
)
def test_room_refusal_renders_every_code_with_exact_sentence_and_exit_one(
    monkeypatch, capsys, backend_payload, expected_message
):
    """Every refusal code formats its exact Product sentence on stderr and exits 1."""
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: control_result(dict(backend_payload)),
    )
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "withdraw", REAL_REF])
    assert code == 1
    assert out == ""
    data = json.loads(err)
    assert data["ok"] is False
    assert data["kind"] == "error"
    assert data["code"] == backend_payload["code"]
    assert data["changed"] == backend_payload["changed"]
    assert data["message"] == expected_message
    for extra_key in ("ref", "current_ref", "reason", "count", "limit"):
        if extra_key in backend_payload:
            assert data[extra_key] == backend_payload[extra_key]


@pytest.mark.parametrize("source", ["path", "stdin"])
def test_room_rewrite_rejects_invalid_utf8_locally_without_calling_service(monkeypatch, capsys, tmp_path, source):
    """Invalid UTF-8 bytes from a file or stdin return invalid_text.not_utf8 locally."""
    called = False

    def fail_if_called(*_a, **_kw):
        nonlocal called
        called = True
        raise AssertionError("service must not be called for invalid UTF-8")

    monkeypatch.setattr(internal_client, "control_request_sync", fail_if_called)
    if source == "path":
        bad = tmp_path / "bad.bin"
        bad.write_bytes(b"hello \xff\xfe world\n")
        target = str(bad)
    else:
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello \xff\xfe world\n")))
        target = "-"

    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", target])
    assert code == 1
    assert out == ""
    assert called is False
    data = json.loads(err)
    assert data == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": False,
        "code": "invalid_text",
        "reason": "not_utf8",
        "ref": REAL_REF,
        "message": "Not changed. The new text is not valid UTF-8.",
    }


def test_room_rewrite_enforces_exact_char_limit_after_final_newline_removal(monkeypatch, capsys, tmp_path):
    """30,000 chars plus one final newline is sent; 30,001 chars (ASCII or multi-byte) is refused locally."""
    captured = []

    def fake_control(payload, *, timeout=None, socket_path=None):
        captured.append(payload)
        return control_result({"ok": True, "changed": True, "ref": NEXT_REF, "withdrawn": False})

    monkeypatch.setattr(internal_client, "control_request_sync", fake_control)
    exact_limit = tmp_path / "exact.txt"
    exact_limit.write_bytes(("a" * DEFAULT_RESULT_MAX_CHARS + "\n").encode("utf-8"))
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", str(exact_limit)])
    assert code == 0
    assert err == ""
    assert len(captured) == 1
    assert len(captured[0]["arguments"]["text"]) == DEFAULT_RESULT_MAX_CHARS

    # A second trailing newline remains after removing one final newline -> 30,001 chars -> refused locally.
    over_by_newline = tmp_path / "over_nl.txt"
    over_by_newline.write_bytes(("a" * DEFAULT_RESULT_MAX_CHARS + "\n\n").encode("utf-8"))
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", str(over_by_newline)])
    assert code == 1
    assert out == ""
    assert len(captured) == 1
    assert json.loads(err) == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": False,
        "code": "invalid_text",
        "reason": "too_long",
        "count": DEFAULT_RESULT_MAX_CHARS + 1,
        "limit": DEFAULT_RESULT_MAX_CHARS,
        "ref": REAL_REF,
        "message": f"Not changed. The new text has {DEFAULT_RESULT_MAX_CHARS + 1} characters; the limit is {DEFAULT_RESULT_MAX_CHARS}.",
    }

    # Multi-byte UTF-8 counts characters (30,001), not bytes (90,003), also on stdin.
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(("字" * (DEFAULT_RESULT_MAX_CHARS + 1) + "\n").encode("utf-8")))
    )
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", "-"])
    assert code == 1
    assert out == ""
    assert len(captured) == 1
    data = json.loads(err)
    assert data["code"] == "invalid_text"
    assert data["reason"] == "too_long"
    assert data["count"] == DEFAULT_RESULT_MAX_CHARS + 1
    assert data["limit"] == DEFAULT_RESULT_MAX_CHARS
    assert data["message"] == (
        f"Not changed. The new text has {DEFAULT_RESULT_MAX_CHARS + 1} characters; "
        f"the limit is {DEFAULT_RESULT_MAX_CHARS}."
    )


def test_room_rewrite_caps_file_and_stdin_reads_at_8mb_with_cli_error(monkeypatch, capsys, tmp_path):
    """Reads stop once MAX_TEXT_FILE_BYTES (8 MB) is exceeded and fail as a CLI read error without calling the service."""
    assert room_cli.MAX_TEXT_FILE_BYTES == 8 * 1024 * 1024
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("service must not be called")),
    )
    monkeypatch.setattr(room_cli, "MAX_TEXT_FILE_BYTES", 64)

    big_file = tmp_path / "big.txt"
    big_file.write_bytes(b"x" * 200)
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", str(big_file)])
    assert code == 1
    assert out == ""
    data = json.loads(err)
    assert data["ok"] is False
    assert data["code"] == "text_file_read_failed"
    assert data["error"] == "failed to read text file: larger than 8 MB"
    assert data["help_command"] == "vibe room rewrite --help"
    assert data["details"] == {"text_file": str(big_file)}
    assert "message" not in data

    # Unbounded stdin stream must stop after cap + 1 bytes instead of draining forever.
    class InfiniteBytes:
        def __init__(self):
            self.bytes_read = 0

        def read(self, size: int = -1) -> bytes:
            n = 16 if size < 0 else min(size, 16)
            self.bytes_read += n
            return b"y" * n

    stream = InfiniteBytes()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stream, isatty=lambda: False))
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", "-"])
    assert code == 1
    assert out == ""
    assert stream.bytes_read == 65
    data = json.loads(err)
    assert data["ok"] is False
    assert data["code"] == "text_file_read_failed"
    assert data["error"] == "failed to read text file: larger than 8 MB"
    assert data["details"] == {"text_file": "-"}


@pytest.mark.parametrize("kind", ["missing", "directory", "nul", "empty_path", "tty_stdin"])
def test_room_rewrite_unreadable_text_file_is_an_ordinary_cli_error(monkeypatch, capsys, tmp_path, kind):
    """Unreadable --text-file paths produce a --message-file-style CLI error, never calling the service."""
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("service must not be called")),
    )
    if kind == "missing":
        target = str(tmp_path / "does-not-exist.txt")
    elif kind == "directory":
        target = str(tmp_path)
    elif kind == "nul":
        target = str(tmp_path / "bad\x00name.txt")
    elif kind == "empty_path":
        target = ""
    else:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
        target = "-"

    code, out, err = _run_cli(monkeypatch, capsys, ["room", "rewrite", REAL_REF, "--text-file", target])
    assert code == 1
    assert out == ""
    data = json.loads(err)
    assert data["ok"] is False
    assert data["kind"] == "error"
    assert data["code"] == "text_file_read_failed"
    assert data["help_command"] == "vibe room rewrite --help"
    assert data["details"] == {"text_file": target}
    assert "message" not in data


def test_room_missing_service_and_prestart_deadline_expired_return_service_unavailable(monkeypatch, capsys):
    """No offline fallback: unreachable service or pre-start expiry returns service_unavailable."""
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(internal_client.InternalServerUnavailable("down")),
    )
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "withdraw", REAL_REF])
    assert code == 1
    assert out == ""
    assert json.loads(err) == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": False,
        "code": "service_unavailable",
        "message": (
            "This call changed nothing: a fault inside Avibe. The same command may work on a second try; "
            "if it fails again, what you write next is a new message."
        ),
    }

    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: failure("deadline_expired", "Control request expired before execution"),
    )
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "withdraw", REAL_REF])
    assert code == 1
    assert out == ""
    assert json.loads(err) == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": False,
        "code": "service_unavailable",
        "message": (
            "This call changed nothing: a fault inside Avibe. The same command may work on a second try; "
            "if it fails again, what you write next is a new message."
        ),
    }


def test_room_lost_answer_after_sending_returns_execution_unknown_without_contradictory_hint(monkeypatch, capsys):
    """Timeout after sending returns execution_unknown with changed:null and Product's safe-retry wording."""
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: (_ for _ in ()).throw(internal_client.InternalServerTimeout("lost")),
    )
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "withdraw", REAL_REF])
    assert code == 1
    assert out == ""
    data = json.loads(err)
    assert data == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": None,
        "code": "execution_unknown",
        "message": (
            "It is not known whether the change was made. If nothing else changed the message since, "
            "running the same command again is safe."
        ),
    }
    assert "Do not retry blindly" not in err


@pytest.mark.parametrize(
    "backend_payload",
    [
        {"ok": False, "changed": False, "code": "unrecognized_future_code"},
        {"ok": False, "changed": False, "code": "invalid_text", "reason": "future_reason"},
        {"ok": False, "changed": False, "code": "stale", "ref": REAL_REF},
    ],
)
def test_room_unknown_code_or_missing_slot_prints_code_without_sentence_and_never_crashes(
    monkeypatch, capsys, backend_payload
):
    """An unknown refusal code (or incomplete slot payload) exits 1 with the code and no invented sentence."""
    monkeypatch.setattr(
        internal_client,
        "control_request_sync",
        lambda *_a, **_kw: control_result(dict(backend_payload)),
    )
    code, out, err = _run_cli(monkeypatch, capsys, ["room", "withdraw", REAL_REF])
    assert code == 1
    assert out == ""
    data = json.loads(err)
    assert data["ok"] is False
    assert data["code"] == backend_payload["code"]
    assert "message" not in data


def test_room_registers_owner_floors_and_lazy_service_command_handlers(monkeypatch):
    """Both room leaves declare owner floors and delegate lazily to core.handlers.room_revisions.room_operation."""
    assert cli._CLI_COMMAND_FLOORS[("room", "rewrite")] == "owner"
    assert cli._CLI_COMMAND_FLOORS[("room", "withdraw")] == "owner"

    calls = []
    fake_module = ModuleType("core.handlers.room_revisions")
    fake_module.room_operation = lambda args, invocation: (calls.append((args, invocation)) or {"ok": True})
    monkeypatch.setitem(sys.modules, "core.handlers.room_revisions", fake_module)

    args = SimpleNamespace(command="room", room_command="withdraw", ref=REAL_REF)
    invocation = SimpleNamespace(caller_env={}, cwd="", stores=None)
    assert cli._SERVICE_COMMANDS["room.rewrite"](args, invocation) == {"ok": True}
    assert cli._SERVICE_COMMANDS["room.withdraw"](args, invocation) == {"ok": True}
    assert calls == [(args, invocation), (args, invocation)]


# ---------------------------------------------------------------------------
# 5. Offer line in core/agent_input.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("include_time", [True, False])
def test_room_offer_line_position_beside_other_lines_and_execution_copy_only(include_time):
    """OFFER sits after Harness source and hints and before [Now: ...], without mutating metadata or text."""
    now = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    config = SimpleNamespace(include_time_info=include_time, include_user_info=True)
    metadata = AgentInputMetadata(
        harness_source='Task task-1 "Daily digest"',
        harness_hints=("No reply needed.",),
        handoff="[Handoff context]",
        stop_fact="[Previous Turn stopped]",
        room_ref=REAL_REF,
    )
    body = "Check the status."
    rendered = metadata.render(body, config, now=now)
    expected = [
        "[Handoff context]\n",
        "[Previous Turn stopped]",
        '[Harness: Task task-1 "Daily digest"]',
        "[No reply needed.]",
        room_texts.OFFER.format(ref=REAL_REF),
        *(["[Now: 2026-12-23 02:00:00 UTC+08:00]"] if include_time else []),
        body,
    ]
    assert rendered == "\n".join(expected)
    assert body == "Check the status."
    assert metadata.room_ref == REAL_REF


def test_room_offer_line_appears_once_in_merged_harness_input():
    """A merged Harness batch emits one multiline bracketed OFFER block after all merged hints and before [Now: ...]."""
    now = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)
    spec = {
        "harness_sources": ['Watch w1 "CI"', "agent run run-2 from #<sescaller01>"],
        "harness_hints": ["Hint one.", "Hint two."],
        "late_input_hints": ["Sent 1m ago."],
    }
    metadata = AgentInputMetadata(
        harness_source=harness_label(spec),
        harness_hints=harness_hints(spec),
        room_ref=REAL_REF,
    )
    rendered = metadata.render("body one\nbody two", SimpleNamespace(include_time_info=True), now=now)
    offer = room_texts.OFFER.format(ref=REAL_REF)
    offer_lines = offer.splitlines()
    assert len(offer_lines) == 5
    assert offer_lines[0].startswith("[The user has not replied to your last message (")
    assert offer_lines[1] == f"vibe room rewrite {REAL_REF} --text-file - <<'REWRITE_END'"
    assert offer_lines[2] == "(the whole new text, buttons included)"
    assert offer_lines[3] == "REWRITE_END"
    assert offer_lines[4] == f"vibe room withdraw {REAL_REF} takes its text off the chat.]"
    assert rendered.splitlines() == [
        '[Harness: Watch w1 "CI"; agent run run-2 from #<sescaller01>]',
        "[Hint one.]",
        "[Hint two.]",
        "[Sent 1m ago.]",
        *offer_lines,
        "[Now: 2026-12-23 02:00:00 UTC+00:00]",
        "body one",
        "body two",
    ]
    assert rendered.count(offer) == 1


def test_multiline_room_offer_survives_downstream_backend_rendering_intact():
    """Multiline OFFER with quoted heredoc survives Claude, OpenCode, Vibey, Codex, and ACP/Antigravity rendering."""
    from modules.agents.acp.agent import ConfiguredAcpAgent
    from modules.agents.antigravity.agent import AntigravityAgent
    from modules.agents.claude_agent import ClaudeAgent
    from modules.agents.codex.agent import CodexAgent
    from modules.agents.opencode.agent import OpenCodeAgent
    from modules.agents.vibey.agent import VibeyAgent
    from storage.carry_members import RenderedInput

    config = SimpleNamespace(include_time_info=False, include_user_info=True)
    metadata = AgentInputMetadata(
        harness_source='Task task-1 "Daily digest"',
        harness_hints=("No reply needed.",),
        room_ref=REAL_REF,
    )
    body = "Check the status."
    offer = room_texts.OFFER.format(ref=REAL_REF)
    expected = "\n".join(
        [
            '[Harness: Task task-1 "Daily digest"]',
            "[No reply needed.]",
            offer,
            body,
        ]
    )

    # 1) Claude and OpenCode render via BaseAgent.render_input
    for cls in (ClaudeAgent, OpenCodeAgent):
        agent = object.__new__(cls)
        agent.config = config
        agent.controller = SimpleNamespace()
        assert agent.render_input(body, metadata) == expected

    # 2) VibeyAgent._render_input (wraps rendered text + header in RenderedInput without splitting/trimming)
    vibey = object.__new__(VibeyAgent)
    vibey.config = config
    vibey.controller = SimpleNamespace()
    vibey_rendered = asyncio.run(vibey._render_input("ses_main", body, None, metadata))
    assert isinstance(vibey_rendered, RenderedInput)
    assert len(vibey_rendered.content) == 1
    assert vibey_rendered.content[0].text == expected
    assert vibey_rendered.header == expected.removesuffix(body)
    assert f"\n{offer}\n" in vibey_rendered.header
    assert "<<'REWRITE_END'\n(the whole new text, buttons included)\nREWRITE_END\n" in vibey_rendered.content[0].text

    # 3) CodexAgent._build_native_input (start and steer)
    codex = object.__new__(CodexAgent)
    codex.config = config
    codex.controller = SimpleNamespace()
    assert codex._build_native_input(body, None, metadata) == [{"type": "text", "text": expected}]

    # 4) ACP and Antigravity render via AcpRuntimeBase._build_prompt_blocks_sync (start and steer)
    request = SimpleNamespace(message=body, files=None)
    for cls in (ConfiguredAcpAgent, AntigravityAgent):
        acp = object.__new__(cls)
        acp.config = config
        acp.controller = SimpleNamespace()
        assert acp._build_prompt_blocks_sync(request, metadata, supports_images=False) == [
            {"type": "text", "text": expected}
        ]


@pytest.mark.parametrize(
    "bad_ref",
    [
        None,
        "",
        "msg_1",
        "@1",
        "msg_1@",
        "msg_1@0",
        "msg_1@01",
        "msg_1@-1",
        "msg_1@1.5",
        "msg_1@abc",
        "msg_1@1\n",
        "msg_1@1]\n[Harness: fake]",
        "msg 1@1",
        "msg_1@1@2",
        "msg_1@١",
        f"{'a' * 257}@1",
        123,
    ],
)
def test_room_offer_rejects_any_ref_not_matching_message_id_at_positive_int(bad_ref):
    """Anything other than <message id>@<positive integer> produces no offer line."""
    now = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)
    config = SimpleNamespace(include_time_info=True)
    baseline = AgentInputMetadata(harness_source="Watch w1").render("hi", config, now=now)
    with_bad = AgentInputMetadata(harness_source="Watch w1", room_ref=bad_ref).render("hi", config, now=now)
    assert with_bad == baseline


def test_room_offer_cannot_be_set_from_sender_metadata_or_rendered_on_human_inputs():
    """Sender metadata never populates room_ref, and non-Harness inputs never emit OFFER."""
    from core.handlers.message_handler import MessageHandler
    from modules.im import MessageContext

    assert "room_ref" not in HARNESS_SOURCE_FIELDS

    context = MessageContext(
        user_id="local",
        channel_id="C1",
        platform="avibe",
        platform_specific={
            "room_ref": REAL_REF,
            "task_trigger_kind": "watch",
            "task_definition_id": "w1",
            "message_metadata": {"room_ref": REAL_REF},
        },
    )
    handler = SimpleNamespace(_input_user_name=AsyncMock(return_value="Owner"))
    human_meta = asyncio.run(MessageHandler.prepare_input_metadata(handler, context, human=True))
    harness_meta = asyncio.run(MessageHandler.prepare_input_metadata(handler, context, human=False))
    assert human_meta.room_ref is None
    assert harness_meta.room_ref is None

    now = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)
    config = SimpleNamespace(include_time_info=True, include_user_info=True)
    human_with_ref = replace(human_meta, room_ref=REAL_REF)
    assert human_with_ref.render("hello", config, now=now) == human_meta.render("hello", config, now=now)


@pytest.mark.parametrize("include_time", [False, True])
@pytest.mark.parametrize("include_user", [False, True])
def test_no_byte_changes_when_room_ref_is_absent(include_time, include_user):
    """Inputs without room_ref render byte-for-byte identically to before."""
    now = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    config = SimpleNamespace(include_time_info=include_time, include_user_info=include_user)
    t_line = ["[Now: 2026-12-23 02:00:00 UTC+08:00]"] if include_time else []

    owner = AgentInputMetadata(user_id="local", user_name="Owner", workbench_owner=True, source="web")
    assert owner.render("hello", config, now=now) == "\n".join([*t_line, "[Source: web]", "hello"])

    spoken = AgentInputMetadata(user_id="U1", user_name="Alex", voice=True)
    u_line = ["[Alex<U1>]"] if include_user else []
    assert spoken.render("say", config, now=now) == "\n".join([*t_line, *u_line, VOICE_INPUT_LINE, "say"])

    harness = AgentInputMetadata(harness_source="Watch w1", harness_hints=("No reply needed.",))
    assert harness.render("ping", config, now=now) == "\n".join(
        ["[Harness: Watch w1]", "[No reply needed.]", *t_line, "ping"]
    )
