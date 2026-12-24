"""Pin the Agent send protocol: client-only materialization, one submission and no blind replay."""

import errno
import io
import json
import sys
from unittest.mock import Mock

import pytest

from core.control_requests import failure, result
from vibe import cli, internal_client
from vibe.cli_send import add_send_parser, cmd_send


@pytest.fixture
def invoke(monkeypatch, capsys):
    parser = cli.VibeArgumentParser(prog="vibe")
    add_send_parser(parser.add_subparsers(dest="command"))
    submit = Mock()
    monkeypatch.setattr(internal_client, "control_request_sync", submit)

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
    assert run("product/50414", "--when", "next", "--no-reply") == (0, "Sent to product as 50415, answering 50414.\n")
    submit.assert_called_once()
    request = submit.call_args.args[0]
    assert request["operation"] == "message.send"
    assert request["arguments"] == dict(address="product/50414", queue=True, no_reply=True, message="brief\n")


def test_utf8_file_is_not_a_service_path(invoke, tmp_path):
    run, submit = invoke
    path = tmp_path / "brief"
    path.write_text("  café\n", encoding="utf-8")
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    assert run("product", "--text-file", str(path)) == (0, "Sent to product as 50415.\n")
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product", queue=False, no_reply=False, message="  café\n")


def test_dash_reads_stdin_as_utf8_verbatim(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}})
    raw = io.TextIOWrapper(io.BytesIO("  café\n".encode("utf-8")), encoding="ascii")
    assert run("product", "--text-file", "-", stdin=raw) == (0, "Sent to product as 50415.\n")
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product", queue=False, no_reply=False, message="  café\n")


@pytest.mark.parametrize("argv, expected", [
    (["product"], "there is no text. Give it on standard input or with --text-file."),
    (["product", "qa-bot"], "give one address and nothing behind it. The text goes on standard input or into --text-file."),
    (["product", "do this"], "give one address and nothing behind it. The text goes on standard input or into --text-file."),
    (["product", "The", "build", "is", "done."], "give one address and nothing behind it. The text goes on standard input or into --text-file."),
    (["slack::channel::C0A1B2"], 'vibe send reaches Bots and Sessions of this Avibe. "slack::channel::C0A1B2" is neither.'),
])
def test_local_refusals_are_never_submitted(invoke, argv, expected):
    run, submit = invoke
    assert run(*argv, stdin="  ") == (1, f"Not sent: {expected}\n")
    submit.assert_not_called()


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


@pytest.mark.parametrize("address, code, expected", [
    ("prodcut", "bot_not_found", 'there is no Bot or Session "prodcut" here. `vibe who --all` lists them.'),
    ("Product", "unknown_address", 'there is no Bot or Session "Product" here. `vibe who --all` lists them.'),
    ("sesr3l8q5w2n7", "session_not_found", 'there is no Bot or Session "sesr3l8q5w2n7" here. `vibe who --all` lists them.'),
    ("sesr3l8q5w2n7", "archived", "sesr3l8q5w2n7 is archived."),
    ("product/50414", "wrong_answer", "50414 is not a message from product to you. The header of a message shows the address to answer."),
    ("product", "unsupported_operation", "the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`."),
    ("product", "role_required", "Owner only."),
])
def test_service_refusals_preserve_the_decision(invoke, address, code, expected):
    run, submit = invoke
    submit.return_value = failure(code, "Owner only.")
    assert run(address) == (1, f"Not sent: {expected}\n")
    submit.assert_called_once()


def test_unreachable_is_not_a_timeout(invoke):
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerUnavailable
    assert run("product") == (1, "Not sent: the Avibe service is not running.\n")
    submit.assert_called_once()


@pytest.mark.parametrize("address, receiver", [("sesame", "ses_sesame"), ("sesr3l8q5w2n7/14", "sesr3l8q5w2n7")])
def test_unknown_submission_points_to_correct_registry_without_retry(invoke, address, receiver):
    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions

    db = create_sqlite_engine()
    try:
        with db.begin() as conn:
            conn.execute(agent_sessions.insert().values(
                id="sesr3l8q5w2n7", status="active", agent_backend="vibey", agent_variant="vibey", session_anchor="anchor",
                native_session_id="native", metadata_json="{}", created_at="before", updated_at="before",
            ))
    finally:
        db.dispose()
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerTimeout
    assert run(address) == (1, "Not certain: no clear answer came from the service, so this may have been sent. "
                        f"Look for it in `vibe runs list --session-id {receiver}` before you send it again.\n")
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
        "Not certain: no clear answer came from the service, so this may have been sent. "
        "Look for it in `vibe runs list --session-id ses_product` before you send it again.\n",
    )
    submit.assert_called_once()


def test_unclear_answer_omits_list_when_receiver_is_unknown(invoke):
    run, submit = invoke
    submit.return_value = failure("timeout", "lost", execution="execution_unknown")
    assert run("Product") == (1, "Not certain: no clear answer came from the service, so this may have been sent.\n")
    submit.assert_called_once()


def test_send_when_later_kept_and_when_advice(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "number": 50415, "kept": True, "when": "now if something is broken, else later"})
    assert run("product", "--when", "later") == (
        0,
        "Kept for product as 50415. It wakes nobody: product sees with its next input that something is unread.\n"
        "product on when to write to it: now if something is broken, else later\n",
    )
    submit.assert_called_once()
    args = submit.call_args.args[0]["arguments"]
    assert args == dict(address="product", message="brief\n", no_reply=False, later=True)
    assert "queue" not in args


def test_send_when_later_kept_as_answer(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "number": 50415, "kept": True})
    assert run("product/50414", "--when", "later") == (
        0,
        "Kept for product as 50415, answering 50414. It wakes nobody: product sees with its next input that something is unread.\n",
    )
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product/50414", message="brief\n", no_reply=False, later=True)


def test_send_now_and_next_print_when_advice_and_strip_controls(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "run": {"number": 50415}, "when": "now\x1b[31m\tif broken\n"})
    assert run("product", "--when", "next") == (
        0,
        "Sent to product as 50415.\nproduct on when to write to it: now[31m if broken \n",
    )
    submit.assert_called_once()
    assert submit.call_args.args[0]["arguments"] == dict(address="product", message="brief\n", no_reply=False, queue=True)


@pytest.mark.parametrize("address, argv, payload, expected", [
    ("product", ("--when", "later"), {"ok": False, "code": "waiting_for_answer"},
     "product waits for an answer from you, and later would wake nobody."),
    ("product/50414", ("--when", "later"), {"ok": False, "code": "unread_answer", "number": 50414},
     "you have not read 50414 yet. `vibe inbox read product/50414` shows it."),
    ("product", ("--when", "later"), {"ok": False, "code": "needs_session"},
     "--when later needs a Session, run it from inside one."),
    ("product", ("--when", "later"), {"ok": False, "code": "future_limit", "error": "Too many waiting."},
     "Too many waiting."),
])
def test_send_later_refusals_and_unknown_code_fallback(invoke, address, argv, payload, expected):
    run, submit = invoke
    submit.return_value = result(payload)
    assert run(address, *argv) == (1, f"Not sent: {expected}\n")
    submit.assert_called_once()


def test_send_later_uncertain_points_to_outbox(invoke):
    run, submit = invoke
    submit.side_effect = internal_client.InternalServerTimeout
    assert run("product", "--when", "later") == (
        1,
        "Not certain: no clear answer came from the service, so this may have been kept. `vibe outbox --all` shows it if so.\n",
    )
    submit.assert_called_once()


def test_send_later_missing_kept_or_number_is_uncertain(invoke):
    run, submit = invoke
    submit.return_value = result({"ok": True, "number": 50415})
    assert run("product", "--when", "later") == (
        1,
        "Not certain: no clear answer came from the service, so this may have been kept. `vibe outbox --all` shows it if so.\n",
    )
    submit.assert_called_once()


def test_help_and_usage_match_words(capsys):
    parser = cli.VibeArgumentParser(prog="vibe")
    add_send_parser(parser.add_subparsers(dest="command"))
    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(["send", "--help"])
    assert help_exit.value.code == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert out == (
        "usage: vibe send ADDRESS [--text-file FILE] [--no-reply] [--when {now,next,later}]\n"
        "Send a message to a Bot or a Session of this Avibe. The text comes from standard input.\n"
        "  ADDRESS           product (a Bot), sesr3l8q5w2n7 (a Session), or product/50414 to answer that message\n"
        "  --text-file FILE  read the text from a UTF-8 file instead\n"
        "  --no-reply        no answer and no read receipt wanted\n"
        "  --when now        joins the running Turn, or starts one (default)\n"
        "  --when next       waits until the running Turn has ended\n"
        "  --when later      kept until the other one reads its inbox; wakes nobody\n"
        "example:\n"
        "  vibe send product <<'MSG_END'\n"
        "  The build is done.\n"
        "  MSG_END\n"
    )
    with pytest.raises(SystemExit) as err_exit:
        parser.parse_args(["send"])
    assert err_exit.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert json.loads(err)["usage"] == "usage: vibe send ADDRESS [--text-file FILE] [--no-reply] [--when {now,next,later}]"
