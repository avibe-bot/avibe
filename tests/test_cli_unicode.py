"""Only the CLI's human text can change. Exercise command dispatch up to the service or custody boundary."""
import base64
import io
import json
import os
import sys
from unittest.mock import Mock

import pytest

from core.control_requests import result
from vibe import _fast_cli, api, cli, internal_client


RAW = b"private-marker\x80\x82"
BAD = RAW.decode("utf-8", "surrogateescape")
NOTE = ("Some characters in %s were not valid text; � stands in their place. "
        "The shell often does this when text follows $NAME directly, and then the value is missing too: "
        "write ${NAME}. What you sent or made stands as it arrived: correct that one.")


@pytest.fixture
def run(monkeypatch, capsys):
    submit = Mock(return_value=result({"ok": True, "run": {"number": 7}}))
    monkeypatch.setattr(internal_client, "control_request_sync", submit)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_caller")

    def invoke(*argv, stdin=b"", code=0):
        monkeypatch.setattr(sys, "argv", ["vibe", *argv])
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin), encoding="utf-8", errors="surrogateescape"))
        with pytest.raises(SystemExit) as exit:
            _fast_cli.main()
        out, err = capsys.readouterr()
        assert exit.value.code == code, err
        return out, err

    return invoke, submit


@pytest.mark.parametrize("start", ["Text", "说明。"])
def test_generation_reports_only_the_flag(run, start):
    invoke, submit = run
    submit.return_value = result({"schema_version": 1, "ok": True, "kind": "vault_secret",
                                  "secret": {"name": "LOGIN", "generated": []}, "generated": {"by": "agent"}})
    out, err = invoke("vault", "generate", "LOGIN", "--description=" + start + BAD)
    assert submit.call_args.args[0]["arguments"]["description"] == start + "private-marker��"
    assert json.loads(out)["notes"] == [NOTE % "--description"]
    assert not err and "private-marker" not in out
    out, err = invoke("vault", "generate", "LOGIN", "--description", start + "�😀")
    assert not err and "notes" not in json.loads(out)


def test_control_text_does_not_change_paths_or_executable_arguments(run):
    invoke, submit = run
    out, err = invoke("watch", "add", "--name", "Name" + BAD, "--message", "消息" + BAD,
                      "--cwd", BAD, "--", "exec", "--message", BAD)
    args = submit.call_args.args[0]["arguments"]
    assert args["message"] == "消息private-marker��" and args["name"] == "Nameprivate-marker��"
    assert args["cwd"] == BAD and args["waiter_command"][-2:] == ["--message", BAD]
    assert not err and set(json.loads(out)["notes"]) == {NOTE % "--message", NOTE % "--name"}
    out, err = invoke("task", "add", "--cron", "0 6 * * *", "--shell", BAD)
    assert submit.call_args.args[0]["arguments"]["shell"] == BAD
    assert not err and "notes" not in json.loads(out)


@pytest.mark.parametrize("source", ["stdin", "--text-file", "--message-file"])
def test_message_bytes_and_odd_path(run, source, tmp_path, monkeypatch):
    invoke, submit = run
    raw = "café 你好".encode() + RAW
    # Even on a filesystem that refuses these names, verify the exact path at open().
    path = tmp_path / BAD
    real_open = type(path).open

    def open_file(self, *args, **kwargs):
        if self == path:
            return real_open(tmp_path / "message", *args, **kwargs)
        return real_open(self, *args, **kwargs)

    (tmp_path / "message").write_bytes(raw)
    monkeypatch.setattr(type(path), "open", open_file)
    if source == "--message-file":
        out, err = invoke("agent", "run", "--agent", "worker", source, str(path))
        assert not err and json.loads(out)["notes"] == [NOTE % source]
    else:
        args = [source, str(path)] if source != "stdin" else []
        out, err = invoke("send", "product", *args, stdin=raw)
        assert not err and out.splitlines() == ["Sent as product/7.", NOTE % source]
    assert submit.call_args.args[0]["arguments"]["message"] == "café 你好private-marker��"


@pytest.mark.parametrize("data", [
    "老板，3.2.15 今晚不装，明早九点再说。".encode("gbk"), "Do not send".encode("utf-16"),
    b"private-marker\x80\x81\x82\x83", b"private-marker\0\x80", b"private-marker\xe4\xb8!",
], ids=["gbk", "utf16", "four-orphans", "binary", "not-at-end"])
def test_send_refuses_unrecognized_file_before_submission(run, tmp_path, data):
    invoke, submit = run
    path = tmp_path / "private-path"
    path.write_bytes(data)
    out, err = invoke("send", "product", "--text-file", str(path), code=1)
    assert not out and err == "Not sent: the text is not UTF-8.\n"
    submit.assert_not_called()


@pytest.mark.parametrize("tail", [b"\x9f\x98\x80", b"\xf0\x9f\x98", b"\xe4\xb8", b"\xc3"])
def test_send_repairs_orphans_or_truncated_tail(run, tail):
    invoke, submit = run
    out, err = invoke("send", "product", stdin="你好😀".encode() + tail)
    assert not err and out.splitlines() == ["Sent as product/7.", NOTE % "stdin"]
    assert submit.call_args.args[0]["arguments"]["message"] == "你好😀" + "�" * len(tail)


def test_title_on_stdin_and_existing_notes(run):
    invoke, submit = run
    submit.return_value = result({"ok": True, "notes": ["existing"]})
    out, err = invoke("session", "update", "--title", "-", stdin=RAW)
    assert submit.call_args.args[0]["arguments"]["title"] == "private-marker��"
    assert not err and json.loads(out)["notes"] == ["existing", NOTE % "stdin"]


def test_opaque_inputs_are_neither_repaired_nor_reported(run, monkeypatch, tmp_path):
    invoke, submit = run
    export = Mock(return_value={"fixture": True})
    monkeypatch.setattr(api, "avault_key_export", export)
    monkeypatch.setattr(cli, "_open_vault_engine", Mock(side_effect=RuntimeError))
    out, err = invoke("vault", "key", "export", stdin=RAW)
    assert export.call_args.args[0].encode("utf-8", "surrogateescape") == RAW
    assert not err and json.loads(out) == {"fixture": True}
    path = tmp_path / "body"
    path.write_bytes(RAW)
    fetch = Mock(return_value=result({"ok": True, "kind": "vault_fetch", "status": 200, "body": "response"}))
    monkeypatch.setattr(cli, "_vault_control_request", fetch)
    out, err = invoke("vault", "fetch", "--auth", "LOGIN", "--url", "https://example.org", "--header", "X-Test: " + BAD,
                      "--data-file", os.fspath(path))
    args = fetch.call_args.args[1]
    assert base64.b64decode(args["body_b64"]) == RAW and args["header"] == ["X-Test: " + BAD]
    assert not err and out == "response"
    submit.assert_not_called()


@pytest.mark.parametrize("flag", ["--system-prompt", "--system-prompt-file"])
def test_authored_name_and_prompt(run, monkeypatch, tmp_path, flag):
    invoke, _ = run
    store = Mock()
    store.create.return_value.to_dict.return_value = {"name": "created"}
    monkeypatch.setattr(cli, "_agent_store", lambda: store)
    path = tmp_path / "prompt"
    path.write_bytes(RAW)
    out, err = invoke("agent", "create", BAD, "--backend", "vibey", flag, str(path) if flag.endswith("file") else BAD)
    assert store.create.call_args.kwargs["name"] == store.create.call_args.kwargs["system_prompt"] == "private-marker��"
    assert not err and json.loads(out)["notes"] == [NOTE % "name", NOTE % flag]


def test_topic_words_are_not_a_child_command(run):
    invoke, submit = run
    submit.return_value = result({"ok": True, "address": "top123", "title": "after"})
    out, err = invoke("topic", "title", "top123", "first", BAD, "\udcff")
    assert submit.call_args.args[0]["arguments"]["title"] == "first private-marker�� �"
    assert not err and out.splitlines()[1:] == [NOTE % "title"]


@pytest.mark.parametrize("source", ["--spec-json", "--spec", "stdin"])
def test_vault_request_description_only(run, tmp_path, source, monkeypatch):
    invoke, _ = run
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **kw: None)
    data = b'{"description":"a\x80","tags":["work"]}'
    path = tmp_path / "spec"
    path.write_bytes(data)
    flags = [source, data.decode("utf-8", "surrogateescape")] if source == "--spec-json" else [
        "--spec", "-" if source == "stdin" else str(path)]
    out, err = invoke("vault", "request", "WANTED", *flags, stdin=data)
    response = json.loads(out)
    assert not err and response["notes"] == [NOTE % source]
    spec = response["request"]["card"]["spec"]
    assert spec["description"] == "a�" and spec["tags"] == ["work"]
    out, err = invoke("vault", "request", "BAD", "--spec-json", json.dumps({"description": BAD, "value": BAD}), code=1)
    assert not out and "notes" not in json.loads(err) and "private-marker" not in err


@pytest.mark.parametrize("indirect", [False, True])
def test_structured_show_input_remains_strict(tmp_path, indirect):
    from vibe.cli_show import _read_event_json_argument

    path = tmp_path / "event"
    path.write_bytes(b'{"type":"custom.\x80"}')
    args = ("@" + str(path), None) if indirect else (None, str(path))
    with pytest.raises(UnicodeDecodeError):
        _read_event_json_argument(*args)


@pytest.mark.parametrize("flag, data", [("--event-json-file", RAW), ("--message-file", b"private-marker\xff")])
def test_refused_stdin_keeps_the_flag_and_error_cause(monkeypatch, flag, data):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    with pytest.raises(OSError) as error:
        cli._read_utf8_input("-", flag=flag)
    assert str(error.value) == f"{flag} - is not valid UTF-8."
    assert isinstance(error.value.__cause__, UnicodeDecodeError)


def test_failed_send_keeps_stdout_empty(run):
    invoke, submit = run
    submit.side_effect = internal_client.InternalServerUnavailable
    out, err = invoke("send", "product", stdin=RAW, code=1)
    assert not out and err.startswith("Not sent: ")


def test_vault_child_argv_is_opaque(run, monkeypatch):
    invoke, _ = run
    child = Mock(return_value=0)
    monkeypatch.setattr(cli, "cmd_vault_run", child)
    assert invoke("vault", "run", "--env", "LOGIN", "--", "exec", "--description", BAD) == ("", "")
    assert child.call_args.args[0].command_argv[-2:] == ["--description", BAD]
