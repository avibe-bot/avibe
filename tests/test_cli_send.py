"""Pin the Agent send protocol: client-only materialization, one submission and no blind replay."""

import io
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
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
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
    assert submit.call_args.args[0]["arguments"] == dict(address="product", queue=False, no_reply=False, message="café")


@pytest.mark.parametrize("argv, expected", [
    (["product"], "there is no text. Give it on standard input or with --text-file."),
    (["product", "qa-bot"], "one address at a time for now."),
    (["product", "do this"], "the text goes on standard input or into --text-file, not behind the address."),
    (["slack::channel::C0A1B2"], 'vibe send reaches Bots and Sessions of this Avibe. "slack::channel::C0A1B2" is neither.'),
])
def test_local_refusals_are_never_submitted(invoke, argv, expected):
    run, submit = invoke
    assert run(*argv, stdin="  ") == (1, f"Not sent: {expected}\n")
    submit.assert_not_called()


@pytest.mark.parametrize("address, code, expected", [
    ("prodcut", "bot_not_found", 'there is no Bot or Session "prodcut" here. `vibe who --all` lists them.'),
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
    assert run(address) == (1, "Not certain: the service did not answer in time, so this may have been sent. "
                        f"Look for it in `vibe runs list --session-id {receiver}` before you send it again.\n")
    submit.assert_called_once()
