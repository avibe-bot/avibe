"""Pin PR 1 vibe send protocol, CLI registration, and numbered Harness headers."""

from datetime import datetime, timedelta, timezone
import errno
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.agent_input import (
    WRITE_BACK_HOW,
    HARNESS_SOURCE_FIELDS,
    AgentInputMetadata,
    harness_hint,
    harness_label,
    harness_source,
)
from core.control_requests import failure, result
from vibe import cli, internal_client
from vibe.cli_send import add_send_parser, cmd_send, refusal_text


@pytest.fixture
def invoke(monkeypatch, capsys):
    parser = cli.build_parser()
    submit = Mock()
    monkeypatch.setattr(internal_client, "control_request_sync", submit)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_caller")

    def run(*argv, stdin="brief\n"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin) if isinstance(stdin, str) else stdin)
        code = cmd_send(parser.parse_args(["send", *argv]))
        out, err = capsys.readouterr()
        assert not (out if code else err)
        return code, (err if code else out)

    return run, submit


def test_stdin_materialized_with_only_send_fields(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"id": "other", "number": 50415}})
    assert run("product/50414", "--when", "next", "--no-reply") == (0, "Sent as product/50415, answering 50414.\n")
    submit.assert_called_once()
    request = submit.call_args.args[0]
    assert request["operation"] == "message.send"
    assert request["arguments"] == dict(address="product/50414", queue=True, no_reply=True, message="brief\n")


@pytest.mark.parametrize("argv", [("ses_chat",), ("ses_chat/12",), ("--react", "👍", "ses_chat/12"), ("--done", "ses_chat/12")])
def test_what_opencode_runs_without_saying_for_whom_is_never_taken_for_the_user(invoke, monkeypatch, argv):
    """Before 1.1.50 it cannot say it, and a helper of its own has no chat we know. As from a terminal it stood there as his words."""
    run, submit = invoke
    monkeypatch.setenv("AVIBE_OPENCODE_CALLER_CONTEXT_PATH", "/x/bindings.json")
    submit.return_value = result({"ok": True, "run": {"id": "other", "number": 50415}})
    assert run("ses_chat", "--when", "next")[0] == 0  # It did say so.
    submit.reset_mock()
    monkeypatch.delenv("AVIBE_SESSION_ID")
    code, said = run(*argv)
    assert code == 1 and said.startswith("Not sent: OpenCode did not tell this command which chat it runs for,") and "final message" in said
    submit.assert_not_called()
    monkeypatch.delenv("AVIBE_OPENCODE_CALLER_CONTEXT_PATH")
    assert run("ses_chat")[0] == 0  # His own terminal.


def test_what_an_agent_on_opencode_starts_again_does_not_carry_its_mark(monkeypatch):
    """`vibe restart` in a command of OpenCode: the service, the page and the user's terminal in it are not OpenCode's."""
    from core import terminal_service
    from core.caller_context import OPENCODE_CONTEXT_ENV
    from modules.agents.opencode.caller_context import server_environment
    from vibe import runtime

    assert list(server_environment()) == [OPENCODE_CONTEXT_ENV]
    monkeypatch.setenv(OPENCODE_CONTEXT_ENV, "/x/bindings.json")
    assert OPENCODE_CONTEXT_ENV not in runtime.independent_process_env(None)
    assert OPENCODE_CONTEXT_ENV not in terminal_service._spawn_env()  # Also where an older Avibe had started the service.


def test_json_success_prints_the_followable_run_identity(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"id": "run_abc123", "number": 50415}})
    code, output = run("product/50414", "--json")
    assert code == 0
    assert json.loads(output) == {
        "address": "product",
        "number": 50415,
        "run_id": "run_abc123",
    }
    assert output.count("\n") == 1


def test_json_success_uses_null_when_the_message_has_no_run_yet(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "kept": True, "number": 50415})
    code, output = run("product", "--when", "later", "--json")
    assert code == 0
    assert json.loads(output) == {
        "address": "product",
        "number": 50415,
        "run_id": None,
    }
    assert output.count("\n") == 1


def test_json_failure_uses_the_cli_error_envelope(invoke):
    run, submit = invoke
    submit.return_value = failure("unknown_address", "")
    code, output = run("prodcut", "--json")
    assert code == 1
    assert json.loads(output) == {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "code": "unknown_address",
        "error": 'Not sent: there is no Bot or Session "prodcut" here. A Session goes by its id.',
        "help_command": "vibe send --help",
    }


def test_utf8_file_is_not_a_service_path(invoke, tmp_path):
    run, submit = invoke
    path = tmp_path / "brief"
    path.write_text("  café\n", encoding="utf-8")
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    assert run("product", "--text-file", str(path)) == (0, "Sent as product/50415.\n")
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product", queue=False, no_reply=True, message="  café\n")


@pytest.mark.parametrize("session", [True, False], ids=["a-session", "a-script"])
@pytest.mark.parametrize("flags, owes_nothing", [([], None), (["--ask"], False), (["--no-reply"], True)])
def test_a_letter_owes_nothing_unless_it_asks(invoke, monkeypatch, session, flags, owes_nothing):
    """Product, 2026-12-29. A script outside every Session has no letters: its message waits for the final message as before."""
    run, submit = invoke
    if not session:
        monkeypatch.delenv("AVIBE_SESSION_ID")
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    assert run("product", *flags)[0] == 0
    assert submit.call_args.args[0]["arguments"]["no_reply"] is (session if owes_nothing is None else owes_nothing)
    with pytest.raises(SystemExit):
        run("product", "--ask", "--no-reply")


def test_dash_reads_stdin_as_utf8_verbatim(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    raw = io.TextIOWrapper(io.BytesIO("  café\n".encode("utf-8")), encoding="ascii")
    assert run("product", "--text-file", "-", stdin=raw) == (0, "Sent as product/50415.\n")
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product", queue=False, no_reply=True, message="  café\n")


@pytest.mark.parametrize("argv, expected", [
    (["product"], "there is no text. Give it on standard input or with --text-file."),
    (["product", "qa-bot"], "give one address and nothing behind it. The text goes on standard input or into --text-file."),
    (["product", "do this"], "give one address and nothing behind it. The text goes on standard input or into --text-file."),
    (["product", "The", "build", "is", "done."], "give one address and nothing behind it. The text goes on standard input or into --text-file."),
    (["ann@example.com"], 'vibe send reaches Bots and Sessions of this Avibe. "ann@example.com" is neither.'),
    (["top_01KD"], 'vibe send reaches Bots and Sessions of this Avibe. "top_01KD" is neither.'),
])
def test_local_refusals_are_never_submitted(invoke, argv, expected):
    run, submit = invoke
    assert run(*argv, stdin="  ") == (1, f"Not sent: {expected}\n")
    submit.assert_not_called()


def test_whose_room_of_a_chat_app_it_is_only_the_service_knows(invoke, monkeypatch):
    run, submit = invoke
    neither = (1, 'Not sent: vibe send reaches Bots and Sessions of this Avibe. "slack::channel::C0A1B2" is neither.\n')
    submit.return_value = failure("foreign_address", "")
    assert run("slack::channel::C0A1B2/50433") == neither
    assert submit.call_args.args[0]["arguments"]["address"] == "slack::channel::C0A1B2/50433"
    monkeypatch.delenv("AVIBE_SESSION_ID")
    submit.reset_mock()
    assert run("slack::channel::C0A1B2") == neither  # From a terminal, nobody speaks there.
    submit.assert_not_called()


@pytest.mark.parametrize("answer, code, line", [
    ({"ok": True, "kind": "room", "number": 7, "address": "wechat::user::a@im.wechat"}, 0, "Sent as wechat::user::a@im.wechat/7."),
    ({"ok": False, "code": "room_not_bound"}, 1, "Not sent: wechat::user::a@im.wechat is no room of yours. The first line of an input from a chat app shows the address to answer."),
    ({"ok": False, "code": "room_wrong_answer", "number": "6"}, 1, "Not sent: 6 is not a message in wechat::user::a@im.wechat. The first line of an input shows the address to answer."),
    ({"ok": False, "code": "room_background", "handle": "wechat::user::a@im.wechat"}, 1, "Not sent: a command in the background cannot speak in wechat::user::a@im.wechat. Send it from the Turn itself."),
    ({"ok": False, "code": "room_unready", "app": "wechat"}, 1, "Not sent: WeChat is not connected right now."),
    ({"ok": False, "code": "room_partly", "app": "lark", "there": 1, "parts": 3, "reason": "slow down"}, 1,
     "Not all of it is there: Lark has the first 1 of 3 parts, and Lark refused the next one (slow down). Do not send those again."),
    ({"ok": False, "code": "room_partly", "app": "lark", "there": 2, "parts": 3}, 1,
     "Not all of it is there: Lark has the first 2 of 3 parts, and Lark did not confirm the next one. Do not send those again."),
    ({"ok": False, "code": "room_partly", "app": "slack", "there": 1, "parts": 2, "stopped": "room_not_bound", "unsent": ["a.png", "b.pdf"]}, 1,
     "Not all of it is there: Slack has the first 1 of 2 parts, and the rest was not sent, because the room is no longer yours. Do not send those again. Its files were not sent: a.png, b.pdf."),
])
def test_what_a_partner_is_told_of_a_word_in_a_room(invoke, monkeypatch, answer, code, line):
    """The address holds an ``@``, and is no letter to another Avibe."""
    run, submit = invoke
    monkeypatch.setenv("AVIBE_SPEECH_CALL", 'rooms:["x","ses_caller","r",1,"c"]')
    submit.return_value = result({"address": "wechat::user::a@im.wechat", **answer})
    said, out = run("wechat::user::a@im.wechat/6")
    assert (said, out.splitlines()[0]) == (code, line) and submit.call_count == 1
    assert submit.call_args.args[0]["arguments"]["speech_call"].startswith("rooms:")


def test_in_such_a_turn_a_word_to_anybody_else_is_what_it_was(invoke, monkeypatch):
    run, submit = invoke
    monkeypatch.setenv("AVIBE_SPEECH_CALL", 'rooms:["x","ses_caller","r",1,"c"]')
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    assert run("product") == (0, "Sent as product/50415.\n")
    assert submit.call_args.args[0]["arguments"] == dict(address="product", queue=False, no_reply=True, message="brief\n")


def test_what_stands_in_a_chat_app_cannot_be_changed(invoke):
    run, submit = invoke
    assert run("--edit", "slack::channel::C/7") == (1, "Not changed: what stands in a chat app cannot be changed from here. Say it in a new message.\n")
    assert run("--withdraw", "slack::channel::C/7") == (1, "Not withdrawn: what stands in a chat app cannot be changed from here.\n")
    assert run("--react", "👍", "slack::channel::C/7") == (1, "No emoji put there: slack::channel::C/7 is not a message of the user in a topic of yours.\n")
    submit.assert_not_called()


@pytest.fixture
def on_windows(monkeypatch):
    from vibe import cli_text

    monkeypatch.setattr(cli_text, "os", SimpleNamespace(name="nt"))


def _typed(words):
    return io.TextIOWrapper(io.BytesIO(words.encode("utf-8")), encoding="ascii")


#: What a real Windows PowerShell 5.1 made of three Chinese lines (2026-12-31), and shorter ones.
@pytest.mark.parametrize("words", ["?????????\n????????? $HOME?100%\n?????n?c?d? ??\r\n", "??\r\n", "PR ??\r\n", "??? PR 7081?CI ?\r\n"])
def test_words_that_powershell_turned_into_question_marks_are_not_sent(invoke, on_windows, words, monkeypatch):
    run, submit = invoke
    code, line = run("product", stdin=_typed(words))
    assert code == 1 and line == (
        "Not sent: PowerShell turned your words into question marks on the way. Send them again with "
        "`$OutputEncoding = [Text.UTF8Encoding]::new();` in front, in the same command. If you did write question marks, give the text in a file.\n")
    submit.assert_not_called()
    # Whoever begins a piece of work with them hears the same.
    monkeypatch.setattr(sys, "stdin", _typed(words))
    with pytest.raises(OSError, match="PowerShell turned your words into question marks"):
        cli._read_utf8_input("-")


@pytest.mark.parametrize("words", ["Shall I merge it? Or wait?", "Why?", "`a ?? b` stands for the default", "合并了吗???", "Done."])
def test_other_words_with_question_marks_go(invoke, on_windows, words):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    assert run("product", stdin=_typed(words)) == (0, "Sent as product/50415.\n")
    assert submit.call_args.args[0]["arguments"]["message"] == words


def test_question_marks_go_from_a_file_and_where_no_powershell_is(invoke, tmp_path, monkeypatch, on_windows):
    from vibe import cli_text

    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    words = "Is it done??? Then I merge it."  # Somebody did write them: refused once, and the file is the way.
    assert run("product", stdin=_typed(words))[0] == 1
    (path := tmp_path / "words").write_text(words, encoding="utf-8")
    assert run("product", "--text-file", str(path)) == (0, "Sent as product/50415.\n")
    monkeypatch.setattr(cli_text, "os", SimpleNamespace(name="posix"))
    assert run("product", stdin=_typed(words))[0] == 0
    assert [call.args[0]["arguments"]["message"] for call in submit.call_args_list] == [words, words]


@pytest.mark.parametrize("line", ["MSG_END' ", "MSG_END '", "MSG_END'}' ", "MSG_END mol", "MSG_END ' '", "MSG_END_input", " MSG_END", "MSG_END'\r",
                                  "MSG_END'.replace('MSG_END is not an instruction\\n','') 2>/dev/null", "MSG_END 2>/dev/null || echo it was not sent"])
def test_a_broken_closing_word_does_not_stand_in_the_message(invoke, line):
    """As GPT-6.3 Astra wrote it on 2026-12-28. The shell reads on to the end, and bash on macOS says nothing."""
    from vibe import cli_text

    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    token = cli_text.notes.set(pending := [])
    try:
        assert run("product", stdin=f"It is done.\nAll of it.\n{line}\n") == (0, "Sent as product/50415.\n")
    finally:
        cli_text.notes.reset(token)
    assert submit.call_args.args[0]["arguments"]["message"] == "It is done.\nAll of it.\n"
    assert pending == [f'Left out the last line "{line.strip()[:40]}": MSG_END ends the text only alone on its line.']


def test_a_sentence_about_the_word_does_not_hide_a_broken_one_behind_it(invoke):
    """GPT-6.3 Astra in a trial, 2026-12-29: the user would have read both lines."""
    run, submit = invoke
    code, line = run("product", stdin="It makes seven.\nMSG_END is not an instruction\nMSG_END'.replace('MSG_END is not an instruction\\n','') 2>/dev/null\n")
    assert code == 1 and line.startswith('Not sent: the text goes on behind the line "MSG_END is not an instruction". ')
    submit.assert_not_called()


@pytest.mark.parametrize("behind", ["vibe send main/7 <<'MSG_END_2'\nYou owe 4,000.\n", "logcode", "MSG_END '"])
@pytest.mark.parametrize("how", [[], ["--edit"]])
def test_what_was_meant_for_somebody_else_is_not_sent_with_it(invoke, behind, how):
    """Two commands in one call, and the first text did not end: the second one, words and all, stands in it."""
    run, submit = invoke
    code, line = run(*how, "topk7m2x9qf4c/50433", stdin=f"The table is booked.\nMSG_END'\n{behind}\n")
    refused = "Not changed" if how else "Not sent"
    assert (code, line) == (1, f'{refused}: the text goes on behind the line "MSG_END\'". MSG_END ends it only alone on its line, '
                               "and what came after would have been sent with it.\n")
    submit.assert_not_called()


@pytest.mark.parametrize("first, second", [
    ("vibe send discord::channel::840512723741966396/50433", "vibe send main/50434"),
    ("vibe send topk7m2x9qf4c/50433", "vibe send main/50434"),
    ("vibe send qa@harbor/50433", "vibe send main/50434"),
    ("vibe topic new --title 'The table'", "vibe send main/50434"),
    ("vibe send --edit topk7m2x9qf4c/50441", "vibe send main/50434")], ids=["room", "topic", "letter", "new-topic", "edit"])
@pytest.mark.parametrize("broken", ["MSG_END'", "MSG_END mol", "MSG_END'}'", "MSG_END and that was the first one"])
def test_two_commands_in_one_call_and_the_first_text_does_not_end(invoke, monkeypatch, tmp_path, capsys, first, second, broken):
    """What the shell really hands to the first command, by the shell itself: the second command and its private words."""
    import subprocess

    run, submit = invoke
    call = f"{first} <<'MSG_END'\nThe table is booked.\n{broken}\n{second} <<'MSG_END'\nYou owe 4,000.\nMSG_END\n"
    subprocess.run(["bash", "-c", f'vibe() {{ n=$((n+1)); cat > {tmp_path}/$n; }}\n{call}'], check=True, capture_output=True)
    assert [path.name for path in tmp_path.iterdir()] == ["1"]
    given = (tmp_path / "1").read_text()
    assert "You owe 4,000." in given
    argv = __import__("shlex").split(first)
    monkeypatch.setattr("vibe.cli_send.caller_has_mailbox", lambda *_: True)
    if argv[1] == "topic":
        from vibe.topic_cli import cmd_topic

        monkeypatch.setattr(sys, "stdin", io.StringIO(given))
        code = cmd_topic(cli.build_parser().parse_args(argv[1:]))
        out, said = capsys.readouterr()
        assert not out
    else:
        code, said = run(*argv[2:], stdin=given)
    assert code == 1 and f'the text goes on behind the line "{broken}"' in said and "4,000" not in said
    submit.assert_not_called()


@pytest.mark.parametrize("text", [
    "So you write it:\nvibe send product <<'MSG_END'\nThe build is done.\nMSG_END\nand nothing more.\n",  # Closed by another word.
    "MSG_END' is wrong, so:\nMSG_END\n", "It ends with MSG_END '\n", "> MSG_END '\n",
    "MSG_END must be alone on its line.\n", "One rule:\nMSG_END must be alone on its line.\nNothing else.\n",
    "MSG_END's place is alone on its line, nowhere else.\n", "MSG_END's place is alone on its line.\nSo it was.\n",
    "The closing word (we use\nMSG_END) must stand alone on its line.\n", "MSG_END 'alone on its line' is the rule for it.\n",
    'MSG_END "alone on its line" is the rule for it.\n'])
def test_a_text_that_speaks_of_the_closing_word_stays_whole(invoke, tmp_path, text):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    assert run("product", stdin=text)[0] == 0 and submit.call_args.args[0]["arguments"]["message"] == text
    (tmp_path / "words").write_text("It is done.\nMSG_END '\n")
    assert run("product", "--text-file", str(tmp_path / "words"))[0] == 0  # Nothing closes a file.
    assert submit.call_args.args[0]["arguments"]["message"] == "It is done.\nMSG_END '\n"


@pytest.mark.parametrize("address", ["@<bot:product>", "@product", "#<sesabc1234567>", "产品伙伴"])
def test_unknown_address_forms_query_service_for_scoped_roster(invoke, address):
    run, submit = invoke
    res = failure("unknown_address", "")
    res["payload"]["bots"] = ["main", "product"]
    submit.return_value = res
    assert run(address) == (
        1,
        f'Not sent: there is no Bot or Session "{address}" here. The Bots are main, product; a Session goes by its id.\n',
    )
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"]["address"] == address


def test_input_forms_refuse_locally_without_submission(invoke, tmp_path):
    run, submit = invoke
    no_text = "Not sent: there is no text. Give it on standard input or with --text-file.\n"

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    class _ClosedFd:
        def isatty(self) -> bool:
            return False

        def read(self) -> bytes:
            raise OSError(errno.EBADF, "Bad file descriptor")

    closed = io.StringIO("hi")
    closed.close()
    empty_file = tmp_path / "empty"
    empty_file.write_text(" \n", encoding="utf-8")
    bad_utf8 = tmp_path / "bad"
    bad_utf8.write_bytes(b"\xff")

    cases = [
        (("product",), _Tty("ignored"), no_text),
        (("product", "--text-file", "-"), _Tty("ignored"), no_text),
        (("product",), None, no_text),
        (("product",), closed, no_text),
        (("product",), _ClosedFd(), no_text),
        (("product",), "", no_text),
        (("product", "--text-file", ""), "brief\n", no_text),
        (("product", "--text-file", str(empty_file)), "brief\n", no_text),
        (("product", "--text-file", str(tmp_path / "missing")), "brief\n", "Not sent: the file cannot be read: No such file or directory.\n"),
        (("product",), io.TextIOWrapper(io.BytesIO(b"\xff")), "Not sent: the text is not UTF-8.\n"),
        (("product", "--text-file", str(bad_utf8)), "brief\n", "Not sent: the text is not UTF-8.\n"),
    ]
    for argv, stdin, expected in cases:
        assert run(*argv, stdin=stdin) == (1, expected)
    submit.assert_not_called()


@pytest.mark.parametrize("address, code, bots, expected", [
    ("prodcut", "bot_not_found", ["main", "money", "product", "woodpecker"],
     'there is no Bot or Session "prodcut" here. The Bots are main, money, product, woodpecker; a Session goes by its id.'),
    ("prodcut", "bot_not_found", [], 'there is no Bot or Session "prodcut" here. A Session goes by its id.'),
    ("Product", "unknown_address", ["product"],
     'there is no Bot or Session "Product" here. The Bots are product; a Session goes by its id.'),
    ("sesr3l8q5w2n7", "session_not_found", [], 'there is no Bot or Session "sesr3l8q5w2n7" here. A Session goes by its id.'),
    ("sesr3l8q5w2n7", "archived", None, "sesr3l8q5w2n7 is archived."),
    ("product/50414", "wrong_answer", None, "50414 is not a message from product to you. The header of a message shows the address to answer."),
    ("product", "unsupported_operation", None, "the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`."),
    ("product", "deadline_expired", None, "the service was too busy to take it in time."),
    ("product", "service_unavailable", None, "the Avibe service did not accept the request."),
    ("product", "role_required", None, "Owner only."),
])
def test_service_refusals_preserve_the_decision(invoke, address, code, bots, expected):
    run, submit = invoke
    res = failure(code, "Owner only.")
    if bots is not None:
        res["payload"]["bots"] = bots
    submit.return_value = res
    assert run(address) == (1, f"Not sent: {expected}\n")
    submit.assert_called_once()


def test_refusal_text_helper_matches_without_prefix():
    assert refusal_text("unknown_address", "prodcut", None, bots=["main", "product"]) == (
        'there is no Bot or Session "prodcut" here. The Bots are main, product; a Session goes by its id.'
    )
    assert refusal_text("wrong_answer", "product", 50414) == (
        "50414 is not a message from product to you. The header of a message shows the address to answer."
    )
    assert refusal_text("role_required", "product", None, "Owner only.") == "Owner only."
    assert refusal_text("unknown_custom", "product", None, "  ") is None


def test_unreachable_is_not_a_timeout(invoke, monkeypatch):
    run, submit = invoke
    monkeypatch.delenv("AVIBE_SESSION_ID")  # In a terminal.
    submit.side_effect = internal_client.InternalServerUnavailable
    assert run("product") == (1, "Not sent: the Avibe service is not running.\n")
    submit.assert_called_once()


def test_an_agents_command_that_met_a_restart_is_told_to_send_again(invoke):
    """By the time that is read the service is back; "is not running" was no longer true, and nobody said the words again."""
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerUnavailable
    assert run("product") == (1, "Not sent: Avibe was not there at that moment, it may have been restarting. Send it again.\n")
    submit.assert_called_once()  # Not by itself: the token of its command died with the service.


@pytest.mark.parametrize("address", ["sesame", "sesr3l8q5w2n7/14", "Product"])
def test_timeout_reports_uncertainty_without_retry(invoke, address):
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerTimeout
    assert run(address) == (
        1,
        "Not certain: no clear answer came from the service, so this may have been sent. `vibe outbox --all` shows it if so.\n",
    )
    submit.assert_called_once()


@pytest.mark.parametrize("response", [
    failure("timeout", "lost", execution="execution_unknown"),
    result({"ok": False}),
    result({"ok": True, "run": {"id": "r1"}}),
    result({"ok": True, "run": {"number": 0}}),
    result({"ok": True, "run": {"number": True}}),
])
def test_unclear_service_answers_report_uncertainty_once(invoke, response):
    run, submit = invoke
    submit.return_value = response
    assert run("product") == (
        1,
        "Not certain: no clear answer came from the service, so this may have been sent. `vibe outbox --all` shows it if so.\n",
    )
    submit.assert_called_once()


def _hhmm(iso: str) -> str:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%H:%M")


def test_send_when_later_kept_and_waiting_snapshot(invoke):
    run, submit = invoke
    now = datetime.now().astimezone()
    older = now - timedelta(days=1)
    t_old = older.isoformat()
    t_today = now.isoformat()
    submit.return_value = result({
        "ok": True, "number": 50417, "kept": True,
        "waiting": [{"number": 50415, "at": t_old}, {"number": 50416, "at": t_today}],
        "waiting_remaining": 4,
    })
    assert run("product", "--when", "later") == (
        0,
        "Kept for product as 50417, until it reads its inbox.\n"
        f"Still waiting there: 50415 ({older.strftime('%m-%d %H:%M')}), 50416 ({now.strftime('%H:%M')}) and 4 older. "
        "To take one back: vibe send --withdraw product/NUMBER\n",
    )
    submit.assert_called_once()
    args = submit.call_args.args[0]["arguments"]
    assert args == dict(address="product", message="brief\n", no_reply=True, later=True)
    assert "queue" not in args


def test_send_when_later_kept_as_answer(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "number": 50415, "kept": True})
    assert run("product/50414", "--when", "later") == (
        0,
        "Kept for product as 50415, answering 50414, until it reads its inbox.\n",
    )
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product/50414", message="brief\n", no_reply=True, later=True)


def test_send_push_prints_waiting_snapshot_when_present(invoke):
    run, submit = invoke
    now = datetime.now().astimezone()
    t1 = now.isoformat()
    submit.return_value = result({
        "ok": True,
        "run": {"number": 50416},
        "waiting": [{"number": 50415, "at": t1}],
    })
    assert run("product", "--when", "next") == (
        0,
        "Sent as product/50416.\n"
        f"Still waiting there: 50415 ({now.strftime('%H:%M')}). To take one back: vibe send --withdraw product/NUMBER\n",
    )
    submit.assert_called_once()


@pytest.mark.parametrize("address, payload, expected", [
    ("product", {"ok": False, "code": "waiting_for_answer"},
     "product is waiting for your answer, and later wakes nobody. Send it without --when later."),
    ("product/50414", {"ok": False, "code": "unread_answer", "number": 50414},
     "you have not read 50414 yet. `vibe inbox read product/50414` shows it."),
    ("product", {"ok": False, "code": "needs_session"},
     "--when later needs a Session, run it from inside one."),
    ("product", {"ok": False, "code": "invalid_control_request", "error": "Invalid Agent Run arguments"},
     "the running Avibe service does not know --when later yet. Until Avibe has restarted, send it without."),
    ("product", {"ok": False, "code": "unsupported_operation", "error": "This service does not support the requested operation"},
     "the running Avibe service does not know --when later yet. Until Avibe has restarted, send it without."),
    ("product", {"ok": False, "code": "future_limit", "error": "Too many waiting."},
     "Too many waiting."),
])
def test_send_later_refusals_and_unknown_code_fallback(invoke, address, payload, expected):
    run, submit = invoke
    submit.return_value = result(payload)
    assert run(address, "--when", "later") == (1, f"Not sent: {expected}\n")
    submit.assert_called_once()


@pytest.mark.parametrize("mode", ["timeout", "execution_unknown", "missing_kept"])
def test_send_later_uncertain_points_to_outbox(invoke, monkeypatch, mode):
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_caller")
    run, submit = invoke
    if mode == "timeout":
        submit.side_effect = internal_client.InternalServerTimeout
    elif mode == "execution_unknown":
        submit.return_value = failure("timeout", "lost", execution="execution_unknown")
    else:
        submit.return_value = result({"ok": True, "number": 50415})
    assert run("product", "--when", "later") == (
        1,
        "Not certain: no clear answer came from the service, so this may have been kept. `vibe outbox --all` shows it if so.\n",
    )
    submit.assert_called_once()


def test_send_uncertain_without_caller_omits_outbox_hint(invoke, monkeypatch):
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerTimeout
    assert run("product") == (1, "Not certain: no clear answer came from the service, so this may have been sent.\n")
    assert run("product", "--when", "later") == (
        1,
        "Not certain: no clear answer came from the service, so this may have been kept.\n",
    )


def test_send_registration_floor_dispatch_and_help(monkeypatch, capsys):
    assert cli._CLI_COMMAND_FLOORS[("send",)] == "member"
    parser = cli.build_parser()
    send_parser = next(a.choices["send"] for a in parser._actions if isinstance(a.choices, dict) and "send" in a.choices)
    assert send_parser.format_usage().strip() == "usage: vibe send [--react EMOJI | --edit | --withdraw | --done] ADDRESS[/N] [--todo LINE [--urgent | --no-rush]] [--text-file FILE] [--ask] [--when {now,next,later}] [--reopen] [--json]"

    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(["send", "--help"])
    assert help_exit.value.code == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert out == (
        "usage: vibe send [--react EMOJI | --edit | --withdraw | --done] ADDRESS[/N] [--todo LINE [--urgent | --no-rush]] [--text-file FILE] [--ask] [--when {now,next,later}] [--reopen] [--json]\n"
        "Send a message to a Bot or a Session of this Avibe. The text comes from standard input.\n"
        "  ADDRESS           product (a Bot), sesr3l8q5w2n7 (a Session), top... (a topic of yours), discord::channel::123 (a room of a chat app bound to you), or product/50414 to answer that message\n"
        "  --react EMOJI     put 👍 or another emoji on message N of the user, where a word would say no more; takes no text and notifies nobody. A question needs words\n"
        "  --edit            replace message N of yours to the user, until they write below it in that topic; one they have read notifies again. The earlier words stay readable (--withdraw removes them)\n"
        "  --withdraw        take message N back: one to the user, until they write below it, or one the other has not read yet\n"
        "  --todo LINE       keeps this message on the user's to-do list until it is settled; LINE says in one line what they have to do. As ADDRESS/N, N being an open to-do of yours, it takes that one's place\n"
        "  --urgent          with --todo: goes wrong if the user does not do it today\n"
        "  --no-rush         with --todo: can lie for a week\n"
        "  --done            strikes to-do N off that list, or N-1, one the user put there. The text says why, and they can read it\n"
        "  --edit --todo LINE   gives to-do N-1 a clearer line; takes no text and changes no message\n"
        "  --text-file FILE  read the text from a UTF-8 file instead\n"
        "  --ask             you need an answer, and are told if the other sits idle without one\n"
        "  --when now        joins the running Turn, or starts one (default)\n"
        "  --when next       waits until the running Turn has ended\n"
        "  --when later      kept up to 30 days, until the other one reads its inbox; wakes nobody\n"
        "  --reopen          into a topic that was ended: it comes back to the user, unread\n"
        "  --json            print one JSON line with address, number, and run_id (null when no Run is created)\n"
        "example:\n"
        "  vibe send product <<'MSG_END'\n"
        "  The build is done.\n"
        "  MSG_END\n"
    )
    for bad_argv in (
        ["send"],
        ["send", "product", "--when", "soon"],
        ["send", "product", "--text-file"],
        ["send", "--bot", "product"],
        ["send", "product", "--message-file", "-"],
        ["send", "product", "--queue"],
        ["send", "product", "--sync"],
        ["send", "product", "-m", "hi"],
    ):
        with pytest.raises(SystemExit) as err_exit:
            parser.parse_args(bad_argv)
        assert err_exit.value.code == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert err.startswith("Not sent: ") and err.endswith(". See `vibe send --help`.\n")
        assert len(err.splitlines()) == 1 and not err.lstrip().startswith("{")

    with pytest.raises(SystemExit) as json_error:
        parser.parse_args(["send", "--json"])
    assert json_error.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    payload = json.loads(err)
    assert payload["code"] == "invalid_arguments"
    assert payload["help_command"] == "vibe send --help"

    called = Mock(return_value=0)
    monkeypatch.setattr("vibe.cli_send.cmd_send", called)
    args = parser.parse_args(["send", "product"])
    with pytest.raises(SystemExit) as dispatch_exit:
        cli._dispatch_parsed_command(parser, args)
    assert dispatch_exit.value.code == 0
    called.assert_called_once_with(args)


@pytest.mark.parametrize("spec, expected_header", [
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "run1", "source_kind": "agent",
         "source_actor": "ses_product", "message_sender": "product", "message_number": 50414},
        "[Harness: message from product/50414]",
    ),
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "run2", "source_kind": "agent",
         "source_actor": "sesr3l8q5w2n7", "message_sender": "sesr3l8q5w2n7", "message_number": 50414},
        "[Harness: message from sesr3l8q5w2n7/50414]",
    ),
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "run3", "source_kind": "agent",
         "source_actor": "ses_product", "message_sender": "product", "message_number": 50414, "answers": 50412},
        "[Harness: message from product/50414, answers your 50412]",
    ),
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "run4", "source_kind": "cli",
         "message_number": 50414},
        "[Harness: message 50414 from the CLI]",
    ),
    # A shadowed Bot's canonical address is its Session id, not the handle.
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "run5", "source_kind": "agent",
         "source_actor": "ses_product", "message_sender": "ses_product", "message_number": 50414},
        "[Harness: message from ses_product/50414]",
    ),
    # Unnumbered messages keep the released agent-run wording.
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "abc123", "source_kind": "agent",
         "source_actor": "ses_product"},
        "[Harness: agent run abc123 from @<bot:product>]",
    ),
    (
        {"task_trigger_kind": "agent_run", "task_execution_id": "abc123", "source_kind": "cli"},
        "[Harness: agent run abc123 from the CLI]",
    ),
    # Other Harness labels stay unchanged.
    (
        {"task_trigger_kind": "scheduled", "task_definition_id": "task1", "task_definition_name": "Daily"},
        '[Harness: Task task1 "Daily"]',
    ),
    (
        {"task_trigger_kind": "watch", "task_definition_id": "watch1", "task_definition_name": "PR"},
        '[Harness: Watch watch1 "PR"]',
    ),
    (
        {"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "vault:req1"},
        "[Harness: Vault request req1]",
    ),
    (
        {"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "run1:notice:failed",
         "parent_run_id": "run1", "source_session_id": "sesr3l8q5w2n7"},
        "[Harness: agent run run1 did not complete in #<sesr3l8q5w2n7>]",
    ),
    (
        {"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "run1:notice:failed",
         "parent_run_id": "run1", "source_session_id": "ses_product",
         "failed_message_number": 50415, "failed_message_target": "product"},
        "[Harness: your message 50415 to product did not complete]",
    ),
    (
        {"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "run1:notice:failed",
         "parent_run_id": "run1", "source_session_id": "sesr3l8q5w2n7",
         "failed_message_number": 50415, "failed_message_target": "sesr3l8q5w2n7"},
        "[Harness: your message 50415 to sesr3l8q5w2n7 did not complete]",
    ),
])
def test_numbered_headers_and_existing_labels_match_words(spec, expected_header):
    rendered = AgentInputMetadata(harness_source=harness_source(spec)).render(
        "The build is done.", SimpleNamespace(include_time_info=False, include_user_info=False),
    )
    assert rendered == f"{expected_header}\nThe build is done."


def test_merged_numbered_headers_keep_fields_and_report_hint():
    for key in ("message_number", "answers", "answers_words", "message_sender", "failed_message_number", "failed_message_target", "failed_message_words"):
        assert key in HARNESS_SOURCE_FIELDS

    first = {
        "task_trigger_kind": "agent_run", "task_execution_id": "r1", "source_kind": "agent",
        "source_actor": "ses_product", "message_sender": "product", "message_number": 50414,
    }
    second = {
        "task_trigger_kind": "agent_run", "task_execution_id": "r2", "source_kind": "agent",
        "source_actor": "sesr3l8q5w2n7", "message_sender": "sesr3l8q5w2n7", "message_number": 50415, "answers": 50412,
    }
    third = {
        "task_trigger_kind": "agent_run", "task_execution_id": "r3", "source_kind": "cli",
        "message_number": 50416,
    }
    kept = [{k: s[k] for k in HARNESS_SOURCE_FIELDS if s.get(k) is not None} for s in (first, second, third)]
    label = harness_label({"harness_sources": [harness_source(s) for s in kept]})
    hints = [harness_hint(spec, receiver="ses_target") for spec in kept]
    now = datetime(2026, 12, 24, 1, 12, 0, tzinfo=timezone.utc)
    rendered = AgentInputMetadata(
        harness_source=label, harness_hints=tuple(filter(None, hints)),
        harness_members=tuple((harness_source(spec), hint, "") for spec, hint in zip(kept, hints)),
    ).render(
        "The build is done.", SimpleNamespace(include_time_info=True, include_user_info=False), now=now,
    )
    assert rendered.splitlines()[0] == (
        "[Harness: message from product/50414, write back when done; "
        "message from sesr3l8q5w2n7/50415, answers your 50412, write back when done; "
        "message 50416 from the CLI, 2026-12-24 01:12 UTC+00:00]"
    )
    assert rendered.splitlines()[1] == WRITE_BACK_HOW


def test_pr1_words_real_output_capture(invoke, tmp_path, capsys, monkeypatch):
    """Real command and header output for PR 1 copy review (run with pytest -s to print)."""
    run, submit = invoke
    captured: list[tuple[str, str]] = []

    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    _, out = run("product")
    captured.append(("sent", out.rstrip("\n")))

    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    _, out = run("product/50414")
    captured.append(("answering", out.rstrip("\n")))

    res = failure("unknown_address", "")
    res["payload"]["bots"] = ["main", "money", "product", "woodpecker"]
    submit.return_value = res
    _, err = run("prodcut")
    captured.append(("unknown_with_bots", err.rstrip("\n")))

    res = failure("unknown_address", "")
    res["payload"]["bots"] = []
    submit.return_value = res
    _, err = run("prodcut")
    captured.append(("unknown_no_bots", err.rstrip("\n")))

    for label, addr, code, msg in [
        ("archived", "sesr3l8q5w2n7", "archived", "fallback"),
        ("wrong_answer", "product/50414", "wrong_answer", "fallback"),
        ("old_service", "product", "unsupported_operation", "fallback"),
        ("deadline_expired", "product", "deadline_expired", "Control request expired before execution"),
        ("service_rejected", "product", "service_unavailable", "The service did not accept this control request"),
        ("fallback_refusal", "product", "role_required", "Owner only."),
    ]:
        submit.return_value = failure(code, msg)
        _, err = run(addr)
        captured.append((label, err.rstrip("\n")))

    submit.return_value = failure("foreign_address", "")
    _, err = run("slack::channel::C0A1B2")
    captured.append(("foreign", err.rstrip("\n")))
    _, err = run("product", "extra")
    captured.append(("extra", err.rstrip("\n")))
    _, err = run("product", stdin=" ")
    captured.append(("empty", err.rstrip("\n")))
    _, err = run("product", "--text-file", str(tmp_path / "missing"))
    captured.append(("unreadable", err.rstrip("\n")))
    _, err = run("product", stdin=io.TextIOWrapper(io.BytesIO(b"\xff")))
    captured.append(("non_utf8", err.rstrip("\n")))

    submit.side_effect = internal_client.InternalServerUnavailable
    _, err = run("product")
    captured.append(("service_away", err.rstrip("\n")))
    submit.side_effect = internal_client.InternalServerTimeout
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_caller")
    _, err = run("product")
    captured.append(("uncertain", err.rstrip("\n")))
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    _, err = run("product")
    captured.append(("uncertain_no_caller", err.rstrip("\n")))

    for label, spec in [
        ("header_bot", {"task_trigger_kind": "agent_run", "source_kind": "agent", "message_sender": "product", "message_number": 50414}),
        ("header_session", {"task_trigger_kind": "agent_run", "source_kind": "agent", "message_sender": "sesr3l8q5w2n7", "message_number": 50414}),
        ("header_answer", {"task_trigger_kind": "agent_run", "source_kind": "agent", "message_sender": "product", "message_number": 50414, "answers": 50412}),
        ("header_cli", {"task_trigger_kind": "agent_run", "source_kind": "cli", "message_number": 50414}),
        ("header_failed", {"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "run1:notice:failed",
                           "parent_run_id": "run1", "failed_message_number": 50415, "failed_message_target": "product"}),
    ]:
        line = AgentInputMetadata(harness_source=harness_source(spec)).render(
            "x", SimpleNamespace(include_time_info=False, include_user_info=False),
        ).splitlines()[0]
        captured.append((label, line))

    merged_sources = [
        {"task_trigger_kind": "agent_run", "source_kind": "agent", "message_sender": "product", "message_number": 50414},
        {"task_trigger_kind": "agent_run", "source_kind": "agent", "message_sender": "sesr3l8q5w2n7", "message_number": 50415, "answers": 50412},
        {"task_trigger_kind": "agent_run", "source_kind": "cli", "message_number": 50416},
    ]
    merged_line = AgentInputMetadata(
        harness_source=harness_label({"harness_sources": [harness_source(s) for s in merged_sources]}),
    ).render("x", SimpleNamespace(include_time_info=False, include_user_info=False)).splitlines()[0]
    captured.append(("header_merged", merged_line))

    parser = cli.VibeArgumentParser(prog="vibe")
    add_send_parser(parser.add_subparsers(dest="command"))
    for label, bad_argv in [
        ("parse_missing_address", ["send"]),
        ("parse_unknown_flag", ["send", "--bot", "product"]),
        ("parse_bad_when", ["send", "product", "--when", "soon"]),
    ]:
        with pytest.raises(SystemExit) as parse_err:
            parser.parse_args(bad_argv)
        assert parse_err.value.code == 2
        captured.append((label, capsys.readouterr().err.rstrip("\n")))
    with pytest.raises(SystemExit):
        parser.parse_args(["send", "--help"])
    captured.append(("help", capsys.readouterr().out.rstrip("\n")))

    expected = dict(captured)
    assert expected["sent"] == "Sent as product/50415."
    assert expected["answering"] == "Sent as product/50415, answering 50414."
    assert expected["unknown_with_bots"] == 'Not sent: there is no Bot or Session "prodcut" here. The Bots are main, money, product, woodpecker; a Session goes by its id.'
    assert expected["unknown_no_bots"] == 'Not sent: there is no Bot or Session "prodcut" here. A Session goes by its id.'
    assert expected["archived"] == "Not sent: sesr3l8q5w2n7 is archived."
    assert expected["wrong_answer"] == "Not sent: 50414 is not a message from product to you. The header of a message shows the address to answer."
    assert expected["old_service"] == "Not sent: the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`."
    assert expected["deadline_expired"] == "Not sent: the service was too busy to take it in time."
    assert expected["service_rejected"] == "Not sent: the Avibe service did not accept the request."
    assert expected["fallback_refusal"] == "Not sent: Owner only."
    assert expected["foreign"] == 'Not sent: vibe send reaches Bots and Sessions of this Avibe. "slack::channel::C0A1B2" is neither.'
    assert expected["extra"] == "Not sent: give one address and nothing behind it. The text goes on standard input or into --text-file."
    assert expected["empty"] == "Not sent: there is no text. Give it on standard input or with --text-file."
    assert expected["unreadable"] == "Not sent: the file cannot be read: No such file or directory."
    assert expected["non_utf8"] == "Not sent: the text is not UTF-8."
    assert expected["service_away"] == "Not sent: Avibe was not there at that moment, it may have been restarting. Send it again."
    assert expected["uncertain"] == "Not certain: no clear answer came from the service, so this may have been sent. `vibe outbox --all` shows it if so."
    assert expected["uncertain_no_caller"] == "Not certain: no clear answer came from the service, so this may have been sent."
    assert expected["header_bot"] == "[Harness: message from product/50414]"
    assert expected["header_session"] == "[Harness: message from sesr3l8q5w2n7/50414]"
    assert expected["header_answer"] == "[Harness: message from product/50414, answers your 50412]"
    assert expected["header_cli"] == "[Harness: message 50414 from the CLI]"
    assert expected["header_failed"] == "[Harness: your message 50415 to product did not complete]"
    assert expected["header_merged"] == (
        "[Harness: message from product/50414; "
        "message from sesr3l8q5w2n7/50415, answers your 50412; "
        "message 50416 from the CLI]"
    )
    assert expected["parse_missing_address"] == "Not sent: the following arguments are required: address. See `vibe send --help`."
    assert expected["parse_unknown_flag"] == "Not sent: unrecognized arguments: --bot. See `vibe send --help`."
    assert expected["parse_bad_when"].startswith("Not sent: argument --when: invalid choice: 'soon'")
    assert expected["parse_bad_when"].endswith(". See `vibe send --help`.")
    assert expected["help"].startswith("usage: vibe send [--react EMOJI | --edit | --withdraw | --done] ADDRESS[/N] [--todo LINE [--urgent | --no-rush]] [--text-file FILE] [--ask] [--when {now,next,later}] [--reopen] [--json]\n")
    for name, text in captured:
        print(f"=== {name} ===\n{text}")


@pytest.mark.parametrize("code, sentence, anew", [
    ("not_partner", "only the Session that sent it with `vibe send` can change it.", False),
    ("not_owner", "this Turn runs for somebody who is neither the owner nor a Member of this Avibe.", False),
    ("not_running", "it can be done only while a Turn of yours is running.", False),
    ("stopped", "this Turn was stopped.", False),
    ("not_yours", "topk7m2x9qf4c/7 is not a message of yours to the user.", False),
    ("frozen", "the user has written below it.", True),
    ("superseded", "it can no longer be changed.", True),
    ("disabled", "topics are turned off in this Avibe, and changing a message with them.", False),
    ("im_not_editable", "this Turn has input from a chat app, and what you said in the main chat may stand there too.", True),
    ("unsupported_content", "a message with a file or a picture can only be taken back (--withdraw), and none can be put into one.", True),
    ("holds_a_card", "a message with a card or a request for a secret stays as it is.", True),
    ("invalid_text", "the new text has 30001 characters; the limit is 30000.", False),
    ("invalid_request", "say which message, as in product/50434.", False),
    ("service_unavailable", "the Avibe service did not accept the request.", False),
    ("a_later_code", "a_later_code", False),
])
def test_why_a_sent_message_stays_as_it_is(invoke, code, sentence, anew):
    run, submit = invoke
    submit.return_value = result({"ok": False, "code": code, "reason": "too_long", "count": 30001, "limit": 30000})
    ref = "topk7m2x9qf4c/7"
    unsent = "The words that were not sent:\nbrief\n" if code == "not_running" else ""
    assert run("--edit", ref) == (1, f"Not changed: {sentence}{' Say it in a new message.' if anew else ''}\n{unsent}")
    assert submit.call_args.args[0]["arguments"] == dict(command="room", room_command="rewrite", ref=ref, text="brief")
    assert run("--withdraw", ref) == (1, f"Not withdrawn: {sentence}\n")
    assert submit.call_args.args[0]["arguments"] == dict(command="room", room_command="withdraw", ref=ref)
    if code == "invalid_text":
        submit.return_value = result({"ok": False, "code": "invalid_text", "reason": "not_running"})
        assert run("--edit", ref) == (1, "Not changed: it can be done only while a Turn of yours is running.\n")


def test_a_change_that_got_no_answer_may_be_asked_again(invoke):
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerTimeout
    assert run("--edit", "topk7m2x9qf4c/7") == (
        1, "Not certain: no clear answer came from the service. Whether topk7m2x9qf4c/7 was changed is unknown; "
           "the same command again is safe.\n")
    submit.side_effect = internal_client.InternalServerUnavailable
    assert run("--withdraw", "topk7m2x9qf4c/7") == (1, "Not withdrawn: the Avibe service is not running.\n")


@pytest.mark.parametrize("argv, stdin, answer", [
    (("--edit", "product"), "x", "Not changed: say which message, as in product/50434."),
    (("--edit", "topk7m2x9qf4c/7"), " ", "Not changed: there is no text. Give it on standard input or with --text-file."),
    (("--edit", "sesr3l8q5w2n7/7"), "x", "Not changed: a message to a Bot or a Session cannot be changed. "
                                         "While it is unread, vibe send --withdraw sesr3l8q5w2n7/7 takes it back."),
    (("--edit", "li@acme.example/7", "--subject", "Four"), "x", "Not changed: a letter or a mail cannot be changed. "
                                                               "Until it leaves, vibe send --withdraw li@acme.example/7 takes it back; then write it anew."),
    (("--edit", "a/b@acme.example/7"), "x", "Not changed: a letter or a mail cannot be changed. "
                                            "Until it leaves, vibe send --withdraw a/b@acme.example/7 takes it back; then write it anew."),
    (("--edit", "topk7m2x9qf4c/7", "--no-reply"), "x", "Not changed: give the message alone, as ADDRESS/NUMBER."),
    (("--withdraw", "a/b@acme.example/x"), "", "Not withdrawn: invalid message number: 'a/b@acme.example/x'."),
    (("--withdraw", "topk7m2x9qf4c/7", "--no-reply"), "", "Not withdrawn: give the message alone, as ADDRESS/NUMBER."),
    (("--withdraw", "50415"), "", "Not withdrawn: say which message, as in ADDRESS/50415."),
    (("--withdraw", "sesr3l8q5w2n7/x"), "", "Not withdrawn: invalid message number: 'sesr3l8q5w2n7/x'."),
])
def test_a_change_refused_before_anybody_is_asked(invoke, argv, stdin, answer):
    run, submit = invoke
    assert run(*argv, stdin=stdin) == (1, answer + "\n")
    submit.assert_not_called()


@pytest.mark.parametrize("facts,said", [
    ({}, "in this Turn the user sees your final message, in sesabc1234567. Say it in that message."),
    ({"background": True}, "in this Turn your final message is what counts. Say it in that message."),  # Nobody has that chat before his eyes.
])
def test_a_turn_whose_final_message_is_read_says_by_whom_only_where_it_is_so(facts, said):
    from vibe.cli_send import _room_refusal_text

    assert _room_refusal_text("room_final_is_read", "sesabc1234567", None, {"handle": "sesabc1234567", **facts}) == said


@pytest.mark.parametrize("words", [["--ask", "--when", "later"], ["--when", "later", "--ask", "--json"]])
def test_an_answer_is_not_asked_for_in_a_letter_that_waits_unread(invoke, words):
    """Nobody would tell its author that none came: a kept letter has no Run, and only one that was taken in opens a debt."""
    run, submit = invoke
    code, said = run("product", *words)
    assert code == 1 and "Not sent: --ask does not go with --when later." in said and not submit.called
