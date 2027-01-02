from __future__ import annotations

import asyncio
import base64
import json
import re
import shlex
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from jsonschema import Draft7Validator
import pytest

from core import internal_server, session_turns
from core.computer_cli import (
    _COMPUTER_ERROR_I18N_KEYS,
    _COMPUTER_REASON_I18N_KEYS,
    COMPUTER_CLI_TOOLS,
    build_driver_arguments,
    format_human_result,
    prepare_arguments_for_output,
    redact_desktop_image_data,
    session_cli_arguments_allowed,
    tool_for_command,
    translate_computer_error,
    write_screenshot,
)
from modules.im import MessageContext
from vibe import cli
from vibe.internal_client import InternalServerTimeout, computer_use_sync
from vibe.i18n import t as i18n_t


def _structured(payload: dict) -> dict:
    return {
        "isError": False,
        "structuredContent": payload,
        "content": [
            {
                "type": "text",
                "text": "Structured content:\n" + json.dumps(payload),
            }
        ],
    }


def _translate(key: str, **kwargs) -> str:
    return i18n_t(key, "en", **kwargs)


def _bind_socket(path: Path) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)
    path.chmod(0o600)
    return listener


def test_parser_covers_the_allowlisted_driver_operations_without_session_id() -> None:
    commands = [
        (["computer", "run", "./script.mjs"], ("run",)),
        (["computer", "js", "--code", "1"], ("js",)),
        (["computer", "js-reset"], ("js-reset",)),
        (["computer", "observe", "apps"], ("observe", "apps")),
        (["computer", "observe", "windows"], ("observe", "windows")),
        (["computer", "observe", "window"], ("observe", "window")),
        (["computer", "observe", "session"], ("observe", "session")),
        (["computer", "observe", "desktop"], ("observe", "desktop")),
        (["computer", "cursor", "theme"], ("cursor", "theme")),
        (["computer", "zoom"], ("zoom",)),
        (["computer", "activate"], ("activate",)),
        (["computer", "click"], ("click",)),
        (["computer", "type"], ("type",)),
        (["computer", "key"], ("key",)),
        (["computer", "hotkey"], ("hotkey",)),
        (["computer", "scroll"], ("scroll",)),
        (["computer", "drag"], ("drag",)),
        (["computer", "desktop-input"], ("desktop-input",)),
        (["computer", "set-value"], ("set-value",)),
        (["computer", "clipboard", "read"], ("clipboard", "read")),
        (["computer", "clipboard", "write"], ("clipboard", "write")),
        (["computer", "launch"], ("launch",)),
        (["computer", "force-quit"], ("force-quit",)),
    ]

    parser = cli.build_parser()
    for argv, path in commands:
        args = parser.parse_args(argv)
        if path[0] == "observe":
            command_path = ("observe", args.computer_observe_command)
        elif path[0] == "cursor":
            command_path = ("cursor", args.computer_cursor_command)
        elif path[0] == "clipboard":
            command_path = ("clipboard", args.computer_clipboard_command)
        else:
            command_path = (args.computer_command,)
        assert command_path == path
        if path not in {("run",), ("js",), ("js-reset",)}:
            assert tool_for_command(path)

    with pytest.raises(SystemExit):
        parser.parse_args(["computer", "click", "--session-id", "manual"])
    with pytest.raises(SystemExit):
        parser.parse_args(["computer", "quit"])


@pytest.mark.parametrize("command", [("observe", "desktop"), ("desktop-input",)])
def test_desktop_cli_commands_follow_the_computer_use_member_floor(command) -> None:
    from vibe.authorization import AuthorizationContext, invocation_authority

    parser = cli.build_parser()
    args = parser.parse_args(["computer", *command])
    with invocation_authority(AuthorizationContext(instance_role="member", is_remote=True)):
        cli._require_command_admission(parser, args)
    with invocation_authority(AuthorizationContext(instance_role="viewer", is_remote=True)):
        with pytest.raises(SystemExit) as denied:
            cli._require_command_admission(parser, args)
        assert denied.value.code == 1


def test_packaged_skill_examples_parse_and_match_the_pinned_driver_schema() -> None:
    # The desktop examples live in a reference the Skill ships with SKILL.md.
    skill = "\n".join(
        Path(path).read_text(encoding="utf-8")
        for path in ("skills/computer-use/SKILL.md", "skills/computer-use/references/desktop.md")
    )
    commands = [
        line.strip()
        for line in skill.splitlines()
        if line.strip().startswith("vibe computer ")
    ]
    commands.extend(re.findall(r"`(vibe computer [^`]+)`", skill))
    commands = list(dict.fromkeys(commands))
    snapshot = json.loads(
        Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json").read_text(encoding="utf-8")
    )
    schemas = {
        tool["name"]: tool["inputSchema"]
        for tool in snapshot["tools"]
        if tool["name"] in COMPUTER_CLI_TOOLS.values()
    }
    parser = cli.build_parser()
    covered_tools: set[str] = set()

    for command in commands:
        argv = shlex.split(command)
        assert argv[:2] == ["vibe", "computer"]
        args = parser.parse_args(argv[1:])
        if args.computer_command == "run":
            assert args.file.endswith(".mjs")
            continue
        if args.computer_command == "js":
            assert args.code.strip() and 1 <= args.timeout_ms <= 300000
            continue
        if args.computer_command == "js-reset":
            continue
        if args.computer_command == "observe":
            path = ("observe", args.computer_observe_command)
        elif args.computer_command == "cursor":
            path = ("cursor", args.computer_cursor_command)
        elif args.computer_command == "clipboard":
            path = ("clipboard", args.computer_clipboard_command)
        else:
            path = (args.computer_command,)
        tool = tool_for_command(path)
        arguments = build_driver_arguments(args.args_json, args.arg)
        arguments = prepare_arguments_for_output(tool, arguments, args.output)
        if tool == "select_file":
            # This command is mediated by the Controller. Native proof is
            # deliberately absent from its public example and CLI arguments.
            assert session_cli_arguments_allowed(tool, arguments)
            assert Path(arguments["path"]).is_absolute()
            for private in ("picker", "file_identity", "policy_revision"):
                assert not session_cli_arguments_allowed(tool, {**arguments, private: "forged"})
            covered_tools.add(tool)
            continue
        errors = sorted(
            Draft7Validator(schemas[tool]).iter_errors(
                {**arguments, "session": "example"} if "session" in schemas[tool].get("properties", {}) else arguments
            ),
            key=lambda error: tuple(error.path),
        )
        assert not errors, f"{command}: {[error.message for error in errors]}"
        covered_tools.add(tool)

    assert covered_tools == set(COMPUTER_CLI_TOOLS.values())
    assert re.findall(
        r"vibe computer clipboard read[^\n]*",
        skill,
    ) == ["vibe computer clipboard read --arg include_text=true"]

    documented_flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", skill))
    assert documented_flags == {
        "--arg",
        "--args-json",
        "--code",
        "--json",
        "--output",
        "--timeout-ms",
    }
    documented_js = {
        command.split()[2] for command in commands if command.split()[2].startswith("js")
    }
    assert documented_js == {"js", "js-reset"}
    parser.parse_args(
        [
            "computer",
            "observe",
            "windows",
            "--args-json",
            '{"on_screen_only":true}',
            "--json",
        ]
    )
    with pytest.raises(SystemExit):
        parser.parse_args(["computer", "observe", "apps", "--session-id", "manual"])


def test_argument_contract_rejects_manual_session_and_maps_screenshot_output(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as exc_info:
        build_driver_arguments(None, ["session=manual"])
    assert exc_info.value.key == "computer.cli.error.sessionArgumentForbidden"

    output = tmp_path / "zoom.png"
    arguments = prepare_arguments_for_output("zoom", {}, str(output))
    assert arguments == {}
    assert prepare_arguments_for_output(
        "get_window_state",
        {"pid": 7, "window_id": 9},
        str(output),
    )["screenshot_out_file"] == str(output.resolve())


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize(("kind", "english", "chinese"), [
    ("system_privacy", "A macOS privacy dialog is blocking this window.", "macOS 隐私权限弹窗正挡住这个窗口。"),
    ("credential", "A password prompt from macOS is blocking this window.", "macOS 的密码输入弹窗正挡住这个窗口。"),
    ("app_dialog", "A dialog from Fixture is blocking this window.", "Fixture 的弹窗正挡住这个窗口。"),
    ("unknown", "A dialog is blocking this window.", "有弹窗正挡住这个窗口。"),
])
def test_human_result_localizes_positive_blocker(is_error, kind, english, chinese):
    evidence = {
        "kind": kind,
        "owner": "Fixture" if kind == "app_dialog" else "Internal owner label",
        "next_action": "human_action_required",
    }
    payload = {"code": "app_dialog_unresolved", "params": {"blocked_by_dialog": evidence}} if is_error else {
        "elements": [], "blocked_by_dialog": evidence, "observation_only": True}
    result = _structured(payload)
    result["isError"] = is_error
    for locale, sentence, manual in (
        ("en", english, "Ask the user to handle it on this Mac, then observe the original window again."),
        ("zh", chinese, "请告知用户在这台 Mac 上手动处理，然后重新观察原窗口。"),
    ):
        output = format_human_result(
            "get_window_state", result, translate=lambda key, **kwargs: i18n_t(key, locale, **kwargs)
        )
        assert f"{sentence} {manual}" in output
        assert "Internal owner label" not in output
        assert f"({kind})" not in output
        assert f"（{kind}）" not in output


def test_human_observation_output_surfaces_accessibility_and_tokens() -> None:
    output = format_human_result(
        "get_window_state",
        _structured(
            {
                "elements_complete": False,
                "degraded_reason": "timeout",
                "elements": [
                    {"element_token": "el_1", "role": "button", "label": "Continue"}
                ],
            }
        ),
        translate=_translate,
    )

    assert "Accessibility: degraded (timeout)" in output
    assert "Element tokens:" in output
    assert "el_1 [button] Continue" in output


def test_screenshot_outputs_write_both_file_and_embedded_images(tmp_path: Path) -> None:
    target = tmp_path / "window.png"
    result = _structured({"screenshot_file_path": str(target)})
    assert write_screenshot("get_window_state", result, str(target)) == str(target.resolve())

    zoom_target = tmp_path / "zoom.png"
    zoom_result = {
        "isError": False,
        "content": [
            {
                "type": "image",
                "data": base64.b64encode(b"png-bytes").decode("ascii"),
                "mimeType": "image/png",
            }
        ],
    }
    assert write_screenshot("zoom", zoom_result, str(zoom_target)) == str(zoom_target.resolve())
    assert zoom_target.read_bytes() == b"png-bytes"


def test_desktop_json_output_replaces_png_base64_with_auditable_paths() -> None:
    result = {
        "structuredContent": {
            "displays": [{"id": 1}, {"id": 2}],
        },
        "content": [
            {"type": "image", "data": "first", "mimeType": "image/png"},
            {"type": "image", "data": "second", "mimeType": "image/png"},
            {"type": "text", "text": "desktop snapshot"},
        ],
    }

    redact_desktop_image_data(
        result,
        {"1": "/tmp/capture/display-1.png", "2": "/tmp/capture/display-2.png"},
    )

    assert result["content"] == [
        {
            "type": "image",
            "mimeType": "image/png",
            "display_id": 1,
            "path": "/tmp/capture/display-1.png",
        },
        {
            "type": "image",
            "mimeType": "image/png",
            "display_id": 2,
            "path": "/tmp/capture/display-2.png",
        },
        {"type": "text", "text": "desktop snapshot"},
    ]


def test_cmd_computer_binds_the_caller_session_and_prints_structured_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    captured: dict = {}

    def fake_computer_use_sync(**kwargs):
        captured.update(kwargs)
        return {
            "status_code": 200,
            "body": {
                "ok": True,
                "tool": "list_apps",
                "session_id": "ses-cli",
                "result": _structured({"apps": [{"pid": 7, "name": "Fixture"}]}),
            },
        }

    with patch("vibe.internal_client.computer_use_sync", fake_computer_use_sync):
        args = cli.build_parser().parse_args(["computer", "observe", "apps", "--json"])
        assert cli.cmd_computer(args) == 0

    assert captured == {
        "caller_session_id": "ses-cli",
        "tool": "list_apps",
        "arguments": {},
    }
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == "ses-cli"
    assert payload["result"]["structuredContent"]["apps"][0]["name"] == "Fixture"
    assert payload["result"]["content"][0]["type"] == "text"


def test_cmd_computer_desktop_output_json_does_not_echo_png_base64(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    encoded = base64.b64encode(b"png-bytes").decode("ascii")

    def fake_computer_use_sync(**_kwargs):
        return {
            "status_code": 200,
            "body": {
                "ok": True,
                "tool": "get_avibe_desktop_state",
                "session_id": "ses-cli",
                "result": {
                    "isError": False,
                    "structuredContent": {"displays": [{"id": 1}]},
                    "content": [{"type": "image", "data": encoded, "mimeType": "image/png"}],
                },
            },
        }

    with patch("vibe.internal_client.computer_use_sync", fake_computer_use_sync):
        args = cli.build_parser().parse_args(
            ["computer", "observe", "desktop", "--output", str(tmp_path), "--json"]
        )
        assert cli.cmd_computer(args) == 0

    payload = json.loads(capsys.readouterr().out)
    image = payload["result"]["content"][0]
    assert "data" not in image
    assert image["path"] == str((tmp_path / "display-1.png").resolve())
    assert payload["screenshot_paths"] == {"1": str((tmp_path / "display-1.png").resolve())}
    assert (tmp_path / "display-1.png").read_bytes() == b"png-bytes"


def test_cmd_computer_run_passes_string_arguments_and_prints_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    captured: dict = {}

    def fake_run_computer_script(**kwargs):
        captured.update(kwargs)
        return {"mailbox": "Inbox", "count": "01"}

    monkeypatch.setattr(
        "vibe.computer_script_runner.run_computer_script",
        fake_run_computer_script,
    )
    args = cli.build_parser().parse_args(
        [
            "computer",
            "run",
            "./inspect.mjs",
            "--arg",
            "mailbox=Inbox",
            "--arg",
            "count=01",
        ]
    )
    assert cli.cmd_computer(args) == 0
    assert captured == {
        "caller_session_id": "ses-cli",
        "script_file": "./inspect.mjs",
        "arg_values": ["mailbox=Inbox", "count=01"],
    }
    assert json.loads(capsys.readouterr().out) == {
        "count": "01",
        "mailbox": "Inbox",
    }


def test_cmd_computer_run_reports_missing_private_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.computer_script_runner import ComputerScriptRunnerError

    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")

    def unavailable(**_kwargs):
        raise ComputerScriptRunnerError(
            "computer.cli.error.scriptNodeUnavailable",
            code="computer_script_unavailable",
        )

    monkeypatch.setattr(
        "vibe.computer_script_runner.run_computer_script",
        unavailable,
    )
    args = cli.build_parser().parse_args(["computer", "run", "./inspect.mjs"])
    with pytest.raises(
        cli.TaskCliError,
        match="Node runtime shipped with the Avibe desktop app",
    ) as exc_info:
        cli.cmd_computer(args)
    assert exc_info.value.code == "computer_script_unavailable"


def test_cmd_computer_run_reports_sdk_error_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.computer_script_runner import ComputerScriptRunnerError

    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")

    def invalid_selector(**_kwargs):
        raise ComputerScriptRunnerError(
            "computer.cli.error.scriptFailed",
            code="invalid_selector",
            params={
                "step": "computer.app",
                "error": "Application selector contains unknown field 'text'.",
            },
            structured_error={
                "code": "invalid_selector",
                "params": {"field": "text"},
            },
        )

    monkeypatch.setattr(
        "vibe.computer_script_runner.run_computer_script",
        invalid_selector,
    )
    args = cli.build_parser().parse_args(["computer", "run", "./inspect.mjs"])

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli.cmd_computer(args)

    assert str(exc_info.value).startswith("Computer Use script failed at computer.app")
    assert "Application selector" not in str(exc_info.value)


def test_computer_cli_error_translations_exist_in_all_supported_languages() -> None:
    keys = {
        *_COMPUTER_ERROR_I18N_KEYS.values(),
        "computer.cli.error.screenshotMissing",
        "computer.cli.error.scriptArgNameValue",
        "computer.cli.error.scriptArgDuplicate",
        "computer.cli.error.scriptArgFile",
        "computer.cli.error.scriptFile",
        "computer.cli.error.scriptFileType",
        "computer.cli.error.scriptNodeUnavailable",
        "computer.cli.error.scriptSdkUnavailable",
        "computer.cli.error.scriptOpenRejected",
        "computer.cli.error.scriptRuntime",
        "computer.cli.error.scriptRuntimeExit",
        "computer.cli.error.scriptRuntimeInvalid",
        "computer.cli.error.scriptTimedOut",
        "computer.cli.error.scriptFailed",
        "computer.cli.error.jsFailed",
        "computer.cli.error.jsCodeFile",
        "computer.cli.error.jsTimeoutRange",
    }
    for catalog_path in sorted(Path("vibe/i18n").glob("*.json")):
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        for key in keys:
            value: object = catalog
            for part in key.split("."):
                assert isinstance(value, dict) and part in value, (
                    f"{catalog_path.stem} is missing {key}"
                )
                value = value[part]
            assert isinstance(value, str) and value.strip(), (
                f"{catalog_path.stem} has an empty translation for {key}"
            )


def test_desktop_refusal_codes_match_driver_surfaces_and_platform_meanings() -> None:
    repo_root = Path(__file__).parents[1]
    skill = "\n".join(
        (repo_root / path).read_text()
        for path in ("skills/computer-use/SKILL.md", "skills/computer-use/references/desktop.md")
    )
    windows_security_driver = (
        repo_root / "desktop/cua-driver/patches/0002-windows-security-boundary.patch"
    ).read_text()
    windows_desktop_driver = (
        repo_root / "desktop/cua-driver/patches/0007-windows-desktop-control.patch"
    ).read_text()
    macos_driver = "\n".join(
        (repo_root / path).read_text()
        for path in (
            "desktop/cua-driver/patches/0003-macos-desktop-control.patch",
            "desktop/cua-driver/patches/0012-macos-desktop-observe-stability.patch",
        )
    )
    service_sources = "\n".join(
        (repo_root / path).read_text()
        for path in (
            "core/computer_server.py",
            "core/computer_script_sessions.py",
        )
    )
    desktop_codes = {
        "desktop_mode_disabled",
        "desktop_scene_unavailable",
        "desktop_unavailable",
        "desktop_target_changed",
        "desktop_target_unverified",
        "desktop_audit_unavailable",
        "desktop_input_failed",
    }
    windows_codes = {
        "protected_window",
        "unverified_window",
        "administrator_runtime_refused",
    }

    for code in desktop_codes:
        assert code in macos_driver or code in service_sources
        assert code in windows_desktop_driver or code in service_sources
        assert code in _COMPUTER_ERROR_I18N_KEYS
    # Keep the backward-compatibility CLI mapping for older packaged macOS drivers.
    assert "desktop_drag_unsupported" in _COMPUTER_ERROR_I18N_KEYS
    for code in windows_codes:
        assert f"`{code}`" in skill
        assert code in windows_security_driver
        assert code in _COMPUTER_ERROR_I18N_KEYS

    for code in ("desktop_mode_disabled", "desktop_scene_unavailable", "desktop_unavailable"):
        assert f"`{code}`" in skill
    assert "desktop_drag_unsupported" not in skill
    assert desktop_codes.isdisjoint(windows_codes)
    assert "desktop_scene_unavailable" not in windows_security_driver
    for locale in ("en", "zh"):
        catalog = json.loads((repo_root / f"vibe/i18n/{locale}.json").read_text())
        scene_msg = catalog["computer"]["cli"]["error"]["desktopSceneUnavailable"]
        assert "Mac" not in scene_msg
        assert "permission" not in scene_msg.lower()
        assert "权限" not in scene_msg
    patches = (repo_root / "desktop/cua-driver/PATCHES.md").read_text()
    assert "desktop_scene_unavailable" in patches
    assert "desktop_unavailable" in patches
    assert "desktop_drag_unsupported" not in patches
    assert "desktop_unavailable" not in _COMPUTER_REASON_I18N_KEYS
    assert "`desktop_state_unavailable`" not in skill


def test_cmd_computer_desktop_type_json_keeps_interrupted_prefix(monkeypatch, capsys) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    text = "中🦀\r\nleft"
    args = cli.build_parser().parse_args([
        "computer", "desktop-input", "--json", "--args-json",
        json.dumps({"frame_id": "old", "action": {"kind": "type", "text": text}}),
    ])
    refusal = {"code": "desktop_target_changed", "dispatched": None, "characters_sent": 4}
    body = {
        "ok": True,
        "tool": "avibe_desktop_input",
        "result": _structured({"frame_id": "fresh", "refusal": refusal}),
    }
    with patch("vibe.internal_client.computer_use_sync", return_value={"status_code": 200, "body": body}):
        assert cli.cmd_computer(args) == 1
    emitted = json.loads(capsys.readouterr().out)["result"]["structuredContent"]
    assert emitted == {"frame_id": "fresh", "refusal": refusal}
    assert text[emitted["refusal"]["characters_sent"]:] == "left"


def test_cmd_computer_desktop_input_forwards_drag_action(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    drag_payload = {
        "frame_id": "frame-drag",
        "action": {
            "kind": "drag",
            "from": {"display_id": 1, "x": 100, "y": 200},
            "to": {"display_id": 2, "x": 300, "y": 400},
        },
    }
    with patch(
        "vibe.internal_client.computer_use_sync",
        return_value={
            "status_code": 200,
            "body": {
                "ok": True,
                "tool": "avibe_desktop_input",
                "result": _structured({"effect": "unverifiable"}),
            },
        },
    ) as call:
        args = cli.build_parser().parse_args(
            [
                "computer",
                "desktop-input",
                "--args-json",
                json.dumps(drag_payload),
                "--json",
            ]
        )
        cli.cmd_computer(args)

    call.assert_called_once()
    assert call.call_args.kwargs["tool"] == "avibe_desktop_input"
    assert call.call_args.kwargs["arguments"] == drag_payload
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["ok"] is True
    assert emitted["result"]["structuredContent"]["effect"] == "unverifiable"


def test_cmd_computer_reports_missing_screenshot_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected = (
        "No screenshot is available for this result. The window may be hidden or "
        "minimized, or capture may be unavailable."
    )
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")

    with patch(
        "vibe.internal_client.computer_use_sync",
        return_value={
            "status_code": 200,
            "body": {
                "ok": True,
                "tool": "get_window_state",
                "result": _structured({"pid": 7, "window_id": 9}),
            },
        },
    ):
        args = cli.build_parser().parse_args(
            [
                "computer",
                "observe",
                "window",
                "--output",
                str(tmp_path / "window.png"),
            ]
        )
        with pytest.raises(cli.TaskCliError) as exc_info:
            cli.cmd_computer(args)

    assert str(exc_info.value) == expected
    assert "computer.cli.error.screenshotMissing" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("argv", "expected_tool", "expected_arguments"),
    [
        (
            ["observe", "window", "--arg", "pid=7", "--arg", "window_id=9"],
            "get_window_state",
            {"pid": 7, "window_id": 9},
        ),
        (
            [
                "zoom",
                "--arg",
                "pid=7",
                "--arg",
                "window_id=9",
                "--arg",
                "x1=0",
                "--arg",
                "y1=0",
                "--arg",
                "x2=100",
                "--arg",
                "y2=100",
            ],
            "zoom",
            {
                "pid": 7,
                "window_id": 9,
                "x1": 0,
                "y1": 0,
                "x2": 100,
                "y2": 100,
            },
        ),
    ],
)
def test_cmd_computer_reports_driver_error_before_writing_screenshot(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    tmp_path: Path,
    argv: list[str],
    expected_tool: str,
    expected_arguments: dict,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    output_path = tmp_path / f"{expected_tool}.png"

    def fake_computer_use_sync(**kwargs):
        assert kwargs["tool"] == expected_tool
        if expected_tool == "get_window_state":
            expected_arguments["screenshot_out_file"] = str(output_path.resolve())
        assert kwargs["arguments"] == expected_arguments
        return {
            "status_code": 200,
            "body": {
                "ok": False,
                "tool": expected_tool,
                "result": {
                    "isError": True,
                    "structuredContent": {
                        "code": "target_busy",
                        "params": {},
                    },
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Structured content:\n"
                                + json.dumps(
                                    {
                                        "code": "target_busy",
                                        "params": {},
                                    }
                                )
                            ),
                        }
                    ],
                },
            },
        }

    with patch("vibe.internal_client.computer_use_sync", fake_computer_use_sync):
        args = cli.build_parser().parse_args(
            ["computer", *argv, "--output", str(output_path)]
        )
        assert cli.cmd_computer(args) == 1

    output = capsys.readouterr().out
    assert "The requested Computer Use target is busy" in output
    assert "desktop is held" not in output
    assert not output_path.exists()


@pytest.mark.parametrize(
    ("status", "reason", "zh_status", "zh_reason"),
    [
        ("off", "toggle_off", "未开启", "原生电脑操作开关已关闭"),
        (
            "needs_permission",
            "screen_recording",
            "需要系统权限",
            "缺少屏幕与系统音频录制权限",
        ),
        ("starting", None, "桌面驱动正在启动", "未提供原因"),
    ],
)
def test_human_unavailable_error_localizes_structured_status_and_reason(
    status: str,
    reason: str | None,
    zh_status: str,
    zh_reason: str,
) -> None:
    result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "code": "computer_use_unavailable",
                        "params": {"status": status, "reason": reason},
                    }
                ),
            }
        ],
    }

    output = format_human_result(
        "list_apps",
        result,
        translate=lambda key, **kwargs: i18n_t(key, "zh", **kwargs),
    )

    assert f"状态={status}：{zh_status}" in output
    assert zh_reason in output
    assert "Computer use is not ready" not in output
    assert "permission is required" not in output


def test_cmd_computer_missing_runtime_prints_one_line_actionable_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    monkeypatch.setattr(
        "vibe.internal_client.computer_use_sync",
        lambda **_kwargs: {
            "status_code": 503,
            "body": {
                "ok": False,
                "error": "computer_use_unavailable",
                "params": {"status": "unavailable", "reason": "desktop_runtime_unavailable"},
            },
        },
    )

    args = cli.build_parser().parse_args(["computer", "observe", "apps"])
    assert cli.cmd_computer(args) == 1

    output = capsys.readouterr().out
    assert output.count("\n") == 1
    assert output.strip() == (
        "Computer Use error [computer_use_unavailable]: "
        "Computer Use needs Avibe Desktop, which is not running on this host. "
        "Install or start Avibe Desktop, then retry."
    )


def test_runtime_unavailable_keeps_status_and_reason_context() -> None:
    result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "code": "computer_use_unavailable",
                        "params": {
                            "status": "needs_runtime",
                            "reason": "runtime_unavailable",
                        },
                    }
                ),
            }
        ],
    }

    output = format_human_result("list_apps", result, translate=_translate)

    assert "status=needs_runtime" in output
    assert "reason=runtime_unavailable" in output
    assert "the Avibe service is restarting or unavailable" in output
    assert "Install or start Avibe Desktop" not in output


def test_json_unavailable_error_keeps_code_and_params(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    body = {
        "ok": False,
        "tool": "list_apps",
        "result": {
            "isError": True,
            "structuredContent": {
                "code": "computer_use_unavailable",
                "params": {
                    "status": "needs_permission",
                    "reason": "screen_recording",
                },
            },
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "code": "computer_use_unavailable",
                            "params": {
                                "status": "needs_permission",
                                "reason": "screen_recording",
                            },
                        }
                    ),
                }
            ],
        },
    }

    with patch(
        "vibe.internal_client.computer_use_sync",
        lambda **_kwargs: {"status_code": 200, "body": body},
    ):
        args = cli.build_parser().parse_args(
            ["computer", "observe", "apps", "--json"]
        )
        assert cli.cmd_computer(args) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["result"]["structuredContent"]["params"]["reason"] == (
        "screen_recording"
    )
    assert payload == body


def test_cmd_computer_reports_controller_error_in_english(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")

    def fake_computer_use_sync(**kwargs):
        del kwargs
        return {
            "status_code": 409,
            "body": {
                "ok": False,
                "error": "session_archived",
                "params": {},
            },
        }

    with patch("vibe.internal_client.computer_use_sync", fake_computer_use_sync):
        args = cli.build_parser().parse_args(["computer", "observe", "apps"])
        assert cli.cmd_computer(args) == 1

    output = capsys.readouterr().out
    assert "Computer Use is unavailable because this Avibe Session is archived or being archived." in output


def test_cmd_computer_requires_an_injected_caller_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    args = cli.build_parser().parse_args(["computer", "observe", "apps"])

    with pytest.raises(cli.TaskCliError, match="requires an Avibe Agent caller Session"):
        cli.cmd_computer(args)


def test_internal_client_forwards_the_caller_identity_and_never_adds_a_session_argument(
    tmp_path: Path,
) -> None:
    del tmp_path
    with tempfile.TemporaryDirectory(prefix="avibe-uds-", dir="/tmp") as directory:
        socket_path = Path(directory) / "dispatch.sock"
        listener = _bind_socket(socket_path)
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {}})

        try:
            with patch(
                "vibe.internal_client.httpx.HTTPTransport",
                return_value=httpx.MockTransport(handler),
            ):
                result = computer_use_sync(
                    caller_session_id="ses-cli",
                    tool="click",
                    arguments={"pid": 7, "window_id": 9},
                    socket_path=socket_path,
                )
        finally:
            listener.close()

    assert result["body"]["ok"] is True
    assert captured == {
        "caller_session_id": "ses-cli",
        "tool": "click",
        "arguments": {"pid": 7, "window_id": 9},
    }


def test_internal_client_treats_post_connect_transport_failure_as_ambiguous() -> None:
    with tempfile.TemporaryDirectory(prefix="avibe-uds-", dir="/tmp") as directory:
        socket_path = Path(directory) / "dispatch.sock"
        listener = _bind_socket(socket_path)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError(
                "connection closed after the request",
                request=request,
            )

        try:
            with patch(
                "vibe.internal_client.httpx.HTTPTransport",
                return_value=httpx.MockTransport(handler),
            ):
                with pytest.raises(
                    InternalServerTimeout,
                    match="may have completed; observe again before retrying",
                ):
                    computer_use_sync(
                        caller_session_id="ses-cli",
                        tool="click",
                        arguments={"pid": 7, "window_id": 9},
                        socket_path=socket_path,
                    )
        finally:
            listener.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="real Unix control socket")
async def test_session_commands_bind_only_public_settings_to_the_admitted_session(
    tmp_path, monkeypatch, capsys,
):
    import uvicorn

    from core.computer_server import ComputerUseServer
    from core.computer_use import ComputerUseStatus
    from tests.test_computer_server import FakeUpstream, _state

    sessions = ("ses-one", "ses-two")
    monkeypatch.setattr("core.computer_server._windows_host", lambda: False)
    monkeypatch.setattr("core.computer_server.desktop_control_enabled", lambda: True)
    monkeypatch.setattr("core.computer_server.macos_console_state", lambda: "unlocked")

    driver = FakeUpstream()
    state_path, state = _state(
        tmp_path,
        snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json"),
    )
    computer = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _: asyncio.sleep(0, result=driver),
    )
    controller = SimpleNamespace(
        controller_id="test", computer_use_server=computer,
        _session_id_from_context=lambda context: context.platform_specific["agent_session_id"],
    )
    app = internal_server.create_app(controller)
    tasks = [asyncio.create_task(asyncio.sleep(60)) for _ in sessions]
    for sid, task in zip(sessions, tasks):
        controller.session_turns.in_flight[sid] = session_turns.Turn(task=task, context=MessageContext(
            user_id="user", channel_id="channel", platform="avibe",
            platform_specific={"agent_session_id": sid, "turn_token": sid},
        ))
    parser = cli.build_parser()
    with tempfile.TemporaryDirectory(prefix="cu-", dir="/tmp") as directory:
        path = Path(directory) / "test.sock"
        monkeypatch.setattr("vibe.internal_client.default_socket_path", lambda: path)
        listener = _bind_socket(path)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async def invoke(*args):
                parsed = parser.parse_args(["computer", *args, "--json"])
                status = await asyncio.to_thread(cli.cmd_computer, parsed)
                return status, json.loads(capsys.readouterr().out)

            expected = []
            for sid, theme_id in zip(sessions, ("cua.default", "ses-two-theme")):
                monkeypatch.setenv("AVIBE_SESSION_ID", sid)
                status, body = await invoke("observe", "session")
                assert status == 0
                observed = body["result"]["structuredContent"]
                assert observed == {
                    "session": sid,
                    "platform": "macos",
                    "computer_use": "ready",
                    "window_control_available": True,
                    "whole_desktop_available": True,
                    "whole_desktop_observe_available": True,
                    "whole_desktop_input_available": True,
                    "whole_desktop_switch": "on",
                    "screen_unlocked": True,
                    "permissions": {
                        "accessibility": True,
                        "screen_recording": True,
                    },
                    "missing": [],
                }
                for legacy_field in (
                    "desktop_capture_authorized",
                    "desktop_unlocked",
                    "capture_scope",
                    "effective_scope",
                    "escalation_reason",
                    "escalation_detail",
                ):
                    assert legacy_field not in observed
                assert (await invoke("cursor", "theme", "--arg", f"theme_id={sid}-theme"))[0] == 0
                expected.extend([
                    ("health_report", {"include": ["tcc_accessibility", "tcc_screen_recording"]}),
                    ("start_session", {"session": sid}),
                    ("set_agent_cursor_theme", {"session": sid, "theme_id": f"{sid}-theme"}),
                ])

            with pytest.raises(SystemExit):
                parser.parse_args(["computer", "cursor", "enabled"])
            denied = await asyncio.to_thread(
                computer_use_sync,
                caller_session_id=sessions[0],
                tool="set_agent_cursor_enabled",
                arguments={"enabled": True},
            )
            assert denied["status_code"] == 400
            assert denied["body"]["error"] == "invalid_computer_use_request"

            with pytest.raises(cli.TaskCliError) as refused:
                await invoke("observe", "session", "--args-json", '{"session":"ses-one"}')
            assert refused.value.code == "invalid_computer_use_arguments"
            for key in ("_session_id", "_transport_session_id", "cursor_id", "capture_scope"):
                status, body = await invoke("observe", "session", "--arg", f"{key}=ses-one")
                assert (status, body["error"]) == (1, "invalid_arguments")
            for tool in ("get_session_state", "set_agent_cursor_theme"):
                for key, error in (("session", "session_argument_forbidden"), ("_session_id", "invalid_arguments")):
                    reply = await asyncio.to_thread(computer_use_sync, caller_session_id=sessions[1],
                                                    tool=tool, arguments={key: sessions[0]})
                    assert (reply["status_code"], reply["body"]["error"]) == (400, error)
            monkeypatch.setenv("AVIBE_SESSION_ID", "ses-inactive")
            status, body = await invoke("observe", "session")
            assert (status, body["error"]) == (1, "active_turn_required")
            monkeypatch.delenv("AVIBE_SESSION_ID")
            with pytest.raises(cli.TaskCliError) as missing:
                await invoke("observe", "session")
            assert missing.value.code == "missing_caller_session"
            assert [(p["name"], p["arguments"]) for _, p in driver.calls] == expected
        finally:
            server.should_exit = True
            await serving
            listener.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await computer.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="real Unix control socket")
@pytest.mark.parametrize(
    ("snapshot_dir", "has_session_state"), [("legacy", False), (".", True)],
    ids=("legacy29", "current32"),
)
@pytest.mark.parametrize("filename", ["tools-v0.31.0.json", "tools-windows-v0.31.0.json"], ids=("mac", "windows"))
async def test_shipped_snapshots_keep_an_existing_command_and_gate_the_new_one(
    snapshot_dir: str,
    has_session_state: bool,
    filename: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Member reaches the real CLI against each platform's shipped snapshots.

    This exercises the parser, role floor, local socket, route, active-Turn
    admission, and snapshot-backed server. The driver is a Python fake, so the
    result says nothing about native driver negotiation or Controller caching.
    """

    import uvicorn

    from core.computer_server import ComputerUseServer
    from core.computer_use import ComputerUseStatus
    from tests.scenarios.permissions.test_cli_invocation_authority import _caller_env, _pair_instance
    from tests.test_computer_server import FakeUpstream, _state

    _pair_instance()  # Test-owned config and SQLite pairing; use real CLI authority resolution.
    monkeypatch.setattr(
        "core.computer_server._windows_host",
        lambda: filename.startswith("tools-windows"),
    )
    snapshot_source = Path("desktop/cua-driver") / snapshot_dir / filename
    driver = FakeUpstream()
    driver.blocked_tools = set()
    state_path, state = _state(tmp_path, snapshot_source=snapshot_source)
    computer = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _value: asyncio.sleep(0, result=driver),
    )
    controller = SimpleNamespace(
        controller_id="test",
        computer_use_server=computer,
        _session_id_from_context=lambda context: context.platform_specific[
            "agent_session_id"
        ],
    )
    app = internal_server.create_app(controller)
    task = asyncio.create_task(asyncio.sleep(60))
    controller.session_turns.in_flight["ses_cli_caller"] = session_turns.Turn(
        task=task,
        context=MessageContext(
            user_id="user",
            channel_id="channel",
            platform="avibe",
            platform_specific={
                "agent_session_id": "ses_cli_caller",
                "turn_token": "turn-1",
            },
        ),
    )
    for name, value in _caller_env("member").items():
        monkeypatch.setenv(name, value)
    with tempfile.TemporaryDirectory(prefix="cu-", dir="/tmp") as directory:
        path = Path(directory) / "test.sock"
        monkeypatch.setattr("vibe.internal_client.default_socket_path", lambda: path)
        listener = _bind_socket(path)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:

            def run(argv: list[str]) -> tuple[int, dict]:
                monkeypatch.setattr(sys, "argv", ["vibe", *argv, "--json"])
                with pytest.raises(SystemExit) as exited:
                    cli.main()
                return int(exited.value.code or 0), json.loads(capsys.readouterr().out)

            status, body = await asyncio.to_thread(run, ["computer", "observe", "apps"])
            assert status == 0
            assert body["tool"] == "list_apps"
            assert body["result"]["structuredContent"]["tool"] == "list_apps"

            expected_calls = [
                {"name": "start_session", "arguments": {"session": "ses_cli_caller"}},
                {"name": "list_apps", "arguments": {"session": "ses_cli_caller"}},
            ]
            status, body = await asyncio.to_thread(
                run,
                ["computer", "cursor", "theme", "--arg", "theme_id=cua.default"],
            )
            if has_session_state:
                assert status == 0
                assert body["tool"] == "set_agent_cursor_theme"
                expected_calls.append(
                    {
                        "name": "set_agent_cursor_theme",
                        "arguments": {"session": "ses_cli_caller", "theme_id": "cua.default"},
                    }
                )
            else:
                assert status == 1
                assert body["result"]["structuredContent"]["code"] == "desktop_older_than_service"

            status, body = await asyncio.to_thread(
                run,
                ["computer", "observe", "session"],
            )
            assert status == 0
            assert body["tool"] == "get_session_state"
            observed = body["result"]["structuredContent"]
            assert observed["session"] == "ses_cli_caller"
            assert "desktop_app_update_required" in observed["missing"]
            assert observed["whole_desktop_available"] is False
            if not filename.startswith("tools-windows"):
                expected_calls.append(
                    {
                        "name": "health_report",
                        "arguments": {"include": ["tcc_accessibility", "tcc_screen_recording"]},
                    }
                )
            assert [params for _method, params in driver.calls] == expected_calls
        finally:
            server.should_exit = True
            await serving
            listener.close()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await computer.close()


def test_internal_route_binds_computer_use_to_the_active_session() -> None:
    async def exercise() -> tuple[dict, dict, dict, dict, list[tuple[str, dict]]]:
        calls: list[tuple[str, dict]] = []

        class ComputerServer:
            async def call_tool(self, name: str, arguments: dict, **_kwargs) -> dict:
                calls.append((name, arguments))
                return _structured({"windows": []})

        controller = SimpleNamespace(
            computer_use_server=ComputerServer(),
            controller_id="controller-test",
            _session_id_from_context=lambda context: (
                (getattr(context, "platform_specific", None) or {}).get("agent_session_id")
            ),
        )
        app = internal_server.create_app(controller)
        task = asyncio.create_task(asyncio.sleep(60))
        context = MessageContext(
            user_id="user",
            channel_id="channel",
            platform="avibe",
            platform_specific={"agent_session_id": "ses-cli", "turn_token": "turn-1"},
        )
        controller.session_turns.in_flight["ses-cli"] = session_turns.Turn(task=task, context=context)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                success = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "tool": "list_windows",
                        "arguments": {"on_screen_only": True},
                    },
                )
                forbidden = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "tool": "list_windows",
                        "arguments": {"session": "manual"},
                    },
                )
                turn_capability = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "caller_turn_id": "stale-turn",
                        "tool": "list_windows",
                        "arguments": {},
                    },
                )
                mismatch = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "other-session",
                        "tool": "list_windows",
                        "arguments": {},
                    },
                )
            return (
                success.json(),
                forbidden.json(),
                turn_capability.json(),
                mismatch.json(),
                calls,
            )
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    success, forbidden, turn_capability, mismatch, calls = asyncio.run(exercise())

    assert success["ok"] is True
    assert success["session_id"] == "ses-cli"
    assert success.get("turn_id") is None
    assert calls == [
        ("list_windows", {"on_screen_only": True, "session": "ses-cli"}),
    ]
    assert forbidden["error"] == "session_argument_forbidden"
    assert forbidden["params"] == {}
    assert "message" not in forbidden
    assert turn_capability["error"] == "invalid_computer_use_request"
    assert turn_capability["params"] == {}
    assert "message" not in turn_capability
    assert mismatch["error"] == "active_turn_required"
    assert mismatch["params"] == {}
    assert "message" not in mismatch


def test_internal_route_requires_a_server_side_active_turn() -> None:
    async def exercise() -> tuple[dict, list[tuple[str, dict]]]:
        calls: list[tuple[str, dict]] = []

        class ComputerServer:
            async def call_tool(self, name: str, arguments: dict, **_kwargs) -> dict:
                calls.append((name, arguments))
                return _structured({"windows": []})

        controller = SimpleNamespace(
            computer_use_server=ComputerServer(),
            controller_id="controller-test",
            _session_id_from_context=lambda context: (
                (getattr(context, "platform_specific", None) or {}).get("agent_session_id")
            ),
        )
        app = internal_server.create_app(controller)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/internal/computer-use",
                json={
                    "caller_session_id": "ses-cli",
                    "tool": "list_windows",
                    "arguments": {},
                },
            )
        return response.json(), calls

    response, calls = asyncio.run(exercise())
    assert response["error"] == "active_turn_required"
    assert response["params"] == {}
    assert "message" not in response
    assert calls == []


@pytest.mark.parametrize(
    ("shell_live", "expected_params"),
    [
        (False, {"status": "unavailable", "reason": "desktop_runtime_unavailable"}),
        (True, {"status": "off", "reason": "never_enabled"}),
    ],
)
def test_internal_route_refuses_missing_computer_use_runtime_structured(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    shell_live: bool,
    expected_params: dict[str, str],
) -> None:
    from core.computer_server import ComputerUseRuntimeUnavailable

    async def exercise() -> tuple[int, dict]:
        controller = SimpleNamespace(
            computer_use_server=None,
            controller_id="controller-test",
            _session_id_from_context=lambda context: (
                (getattr(context, "platform_specific", None) or {}).get("agent_session_id")
            ),
        )
        app = internal_server.create_app(controller)
        task = asyncio.create_task(asyncio.sleep(60))
        context = MessageContext(
            user_id="user",
            channel_id="channel",
            platform="avibe",
            platform_specific={"agent_session_id": "ses-cli", "turn_token": "turn-1"},
        )
        controller.session_turns.in_flight["ses-cli"] = session_turns.Turn(task=task, context=context)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "tool": "list_windows",
                        "arguments": {},
                    },
                )
            return response.status_code, response.json()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    monkeypatch.setattr(
        "core.computer_use.desktop_computer_use_shell_is_live",
        lambda: shell_live,
    )
    monkeypatch.setattr(
        "core.computer_server.ComputerUseServer",
        lambda: (_ for _ in ()).throw(ComputerUseRuntimeUnavailable("missing")),
    )
    monkeypatch.setattr(internal_server, "_last_computer_use_runtime_log", float("-inf"))
    with caplog.at_level("INFO", logger="core.internal_server"):
        status, body = asyncio.run(exercise())

    assert status == 503
    assert body == {
        "ok": False,
        "error": "computer_use_unavailable",
        "params": expected_params,
    }
    assert "Traceback" not in caplog.text
    assert caplog.text.count("Computer Use unavailable:") == 1


@pytest.mark.skipif(sys.platform == "win32", reason="real Unix flock")
def test_missing_state_with_live_desktop_lock_keeps_never_enabled_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    from core.computer_use import COMPUTER_USE_LOCK_FILE, COMPUTER_USE_STATE_DIR_ENV

    monkeypatch.setenv(COMPUTER_USE_STATE_DIR_ENV, str(tmp_path))
    lock_path = tmp_path / COMPUTER_USE_LOCK_FILE
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        response = asyncio.run(internal_server._computer_use_runtime_unavailable_response())

    assert json.loads(response.body) == {
        "ok": False,
        "error": "computer_use_unavailable",
        "params": {"status": "off", "reason": "never_enabled"},
    }


def test_archive_lifecycle_fences_computer_use_admission() -> None:
    async def exercise() -> tuple[dict, dict, list[tuple[str, dict]]]:
        calls: list[tuple[str, dict]] = []
        archive_started = asyncio.Event()
        release_archive = asyncio.Event()

        class ComputerServer:
            async def call_tool(self, name: str, arguments: dict, **_kwargs) -> dict:
                calls.append((name, arguments))
                return _structured({"windows": []})

        controller = SimpleNamespace(
            computer_use_server=ComputerServer(),
            controller_id="controller-test",
            _session_id_from_context=lambda context: (
                (getattr(context, "platform_specific", None) or {}).get("agent_session_id")
            ),
        )
        app = internal_server.create_app(controller)
        turn_task = asyncio.create_task(asyncio.sleep(60))
        context = MessageContext(
            user_id="user",
            channel_id="channel",
            platform="avibe",
            platform_specific={"agent_session_id": "ses-cli", "turn_token": "turn-1"},
        )
        controller.session_turns.in_flight["ses-cli"] = session_turns.Turn(
            task=turn_task,
            context=context,
            logical_turn_id="turn-1",
        )

        async def archive_operation() -> None:
            archive_started.set()
            await release_archive.wait()

        archive_task = asyncio.create_task(
            controller.session_turns.run_session_lifecycle(
                "ses-cli",
                archive_operation,
            )
        )
        try:
            await archive_started.wait()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                during_archive = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "tool": "list_windows",
                        "arguments": {},
                    },
                )
                release_archive.set()
                await archive_task
                after_archive = await client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "tool": "list_windows",
                        "arguments": {},
                    },
                )
            return during_archive.json(), after_archive.json(), calls
        finally:
            release_archive.set()
            if not archive_task.done():
                await archive_task
            turn_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn_task

    during_archive, after_archive, calls = asyncio.run(exercise())

    assert during_archive["error"] == "session_archived"
    assert after_archive["error"] == "session_archived"
    assert calls == []


def test_turn_end_does_not_cancel_session_keyed_computer_use_request() -> None:
    async def exercise() -> tuple[dict, list[tuple[str, dict]]]:
        calls: list[tuple[str, dict]] = []
        started = asyncio.Event()
        release = asyncio.Event()

        class ComputerServer:
            async def call_tool(self, name: str, arguments: dict, **_kwargs) -> dict:
                calls.append((name, arguments))
                started.set()
                await release.wait()
                return _structured({"windows": []})

        controller = SimpleNamespace(
            computer_use_server=ComputerServer(),
            controller_id="controller-test",
            _session_id_from_context=lambda context: (
                (getattr(context, "platform_specific", None) or {}).get("agent_session_id")
            ),
        )
        app = internal_server.create_app(controller)
        turn_task = asyncio.create_task(asyncio.sleep(60))
        context = MessageContext(
            user_id="user",
            channel_id="channel",
            platform="avibe",
            platform_specific={"agent_session_id": "ses-cli", "turn_token": "turn-1"},
        )
        controller.session_turns.in_flight["ses-cli"] = session_turns.Turn(
            task=turn_task,
            context=context,
            logical_turn_id="turn-1",
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            request_task = asyncio.create_task(
                client.post(
                    "/internal/computer-use",
                    json={
                        "caller_session_id": "ses-cli",
                        "tool": "list_windows",
                        "arguments": {},
                    },
                )
            )
            await started.wait()
            controller.session_turns.in_flight.pop("ses-cli")
            release.set()
            response = await request_task
        turn_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn_task
        return response.json(), calls

    response, calls = asyncio.run(exercise())
    assert response["ok"] is True
    assert calls == [("list_windows", {"session": "ses-cli"})]


@pytest.mark.parametrize("code, english, chinese", [
    (
        "app_dialog_unresolved",
        "Computer Use cannot confirm why this window is unavailable or whether input would reach it. Check the window manually, then observe it again.",
        "电脑操作暂时无法确认窗口不可用的原因，也无法确认输入会作用于该窗口。请手动检查窗口，再重新观察。",
    ),
    (
        "dock_unsupported",
        "Computer Use cannot control the Dock. To remove an icon, drag it out of the Dock manually.",
        "电脑操作无法控制程序坞。若要移除图标，请手动将它拖出程序坞。",
    ),
    (
        "system_menu_unsupported",
        "Computer Use can't use this system menu through an app window. Select it manually.",
        "电脑操作无法通过 App 窗口使用这个系统菜单。请手动选择。",
    ),
    (
        "menu_source_unproven",
        "Could not confirm this menu's source and target. Select the menu item manually.",
        "无法确认这个菜单的来源和操作范围。请手动选择。",
    ),
    (
        "menu_context_changed",
        "The menu or focused window has changed. Observe the target window again, then reopen the menu.",
        "菜单或当前窗口已改变。请重新查看目标窗口，再打开菜单。",
    ),
])
def test_ownership_refusal_has_actionable_localized_guidance(code, english, chinese):
    """CU-TRANSPORT-01: stable codes select approved guidance, never driver prose."""
    for language, expected in [("en", english), ("zh", chinese)]:
        assert translate_computer_error(
            {"code": code, "detail": "untrusted driver prose"},
            translate=lambda key, **params: i18n_t(key, language, **params),
        ) == expected


@pytest.mark.parametrize("language", ["en", "zh"])
def test_released_desktop_busy_alias_uses_localized_target_busy_guidance(language):
    def translate(key, **params):
        return i18n_t(key, language, **params)

    message = translate_computer_error({"code": "desktop_busy"}, translate=translate)
    assert message == translate("computer.cli.error.targetBusy")


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            "en",
            "Avibe Desktop on this computer is older than the Avibe service and does not provide this tool. It becomes available once Avibe Desktop is updated.",
        ),
        (
            "zh",
            "这台电脑上的 Avibe Desktop 比 Avibe 服务旧，不提供这个工具。更新 Avibe Desktop 后可用。",
        ),
    ],
)
def test_computer_cli_renders_older_desktop_service_error(language, expected):
    result = {
        "isError": True,
        "structuredContent": {
            "code": "desktop_older_than_service",
            "dispatched": False,
            "params": {},
        },
        "content": [],
    }

    rendered = format_human_result(
        "get_session_state",
        result,
        translate=lambda key, **params: i18n_t(key, language, **params),
    )

    assert rendered == i18n_t(
        "computer.cli.result.error",
        language,
        code="desktop_older_than_service",
        message=expected,
    )


def test_args_json_error_hints_windows_shell_quoting_only_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import core.computer_cli as computer_cli

    monkeypatch.setattr(computer_cli.sys, "platform", "win32")
    with pytest.raises(computer_cli.ComputerCliError) as win_exc:
        build_driver_arguments("{on_screen_only:true}", None)
    assert win_exc.value.key == "computer.cli.error.argsJsonObjectWindows"
    en_msg = i18n_t(win_exc.value.key, "en")
    zh_msg = i18n_t(win_exc.value.key, "zh")
    assert "--arg name=value" in en_msg and "Windows" in en_msg
    assert "--arg name=value" in zh_msg and "Windows" in zh_msg

    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{bad}", encoding="utf-8")
    with pytest.raises(computer_cli.ComputerCliError) as file_exc:
        build_driver_arguments(f"@{bad_file}", None)
    assert file_exc.value.key == "computer.cli.error.argsJsonObject"

    with pytest.raises(computer_cli.ComputerCliError) as list_exc:
        build_driver_arguments("[]", None)
    assert list_exc.value.key == "computer.cli.error.argsJsonObject"

    for platform in ("darwin", "linux"):
        monkeypatch.setattr(computer_cli.sys, "platform", platform)
        with pytest.raises(computer_cli.ComputerCliError) as other_exc:
            build_driver_arguments("{on_screen_only:true}", None)
        assert other_exc.value.key == "computer.cli.error.argsJsonObject"
        assert "Windows" not in i18n_t(other_exc.value.key, "en")
        assert "Windows" not in i18n_t(other_exc.value.key, "zh")


def test_format_human_result_renders_observe_session_summary_and_json() -> None:
    from core import computer_cli

    rendered = computer_cli.format_human_result(
        "get_session_state",
        {
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Window control is available; whole desktop observation and input are not available. "
                        "Blocked by: Allow full desktop control is off in Avibe Settings -> Computer Use."
                    ),
                }
            ],
            "structuredContent": {
                "session": "ses-1",
                "platform": "macos",
                "computer_use": "ready",
                "window_control_available": True,
                "whole_desktop_available": False,
                "whole_desktop_switch": "off",
                "screen_unlocked": True,
                "permissions": {"accessibility": True, "screen_recording": True},
                "missing": ["full_desktop_switch"],
            },
        },
        translate=lambda key, **kw: i18n_t(key, "en", **kw),
    )
    assert "Allow full desktop control is off" in rendered
    assert '"whole_desktop_available": false' in rendered
    assert "desktop_capture_authorized" not in rendered
    assert "desktop_unlocked" not in rendered
