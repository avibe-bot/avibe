from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator, NoReturn
from unittest.mock import patch

import httpx
import pytest

from vibe import cli, computer_script_runner
from vibe.computer_script_runner import (
    ComputerScriptRunnerError,
    parse_script_arguments,
)
from vibe.internal_client import (
    computer_script_close_sync,
    computer_script_endpoint_payload,
    computer_script_open_sync,
    resolve_computer_script_endpoint,
)


NODE = shutil.which("node")
SDK_DIRECTORY = Path("vibe/computer_sdk").resolve()


def test_invoke_menu_published_declaration_accepts_only_title_paths(tmp_path: Path) -> None:
    """The published types must admit the documented call, beyond Node runtime tests."""
    # Prefer the repository's existing compiler when installed; never download
    # a compiler or add a dependency from this hermetic declaration consumer.
    local_tsc = Path("ui/node_modules/typescript/bin/tsc").resolve()
    if local_tsc.is_file() and NODE:
        compiler = [NODE, str(local_tsc)]
    elif installed_tsc := shutil.which("tsc"):
        compiler = [installed_tsc]
    else:
        pytest.skip("TypeScript compiler is not installed")

    package = json.loads((SDK_DIRECTORY / "package.json").read_text(encoding="utf-8"))
    types_entry = package["types"]
    declared = tmp_path / "sdk" / types_entry
    declared.parent.mkdir(parents=True)
    shutil.copyfile(SDK_DIRECTORY / types_entry, declared)
    consumer = tmp_path / "consumer.ts"
    consumer.write_text(
        f'import type {{ WindowHandle, Effect }} from "./sdk/{types_entry}";\n'
        "declare const window: WindowHandle;\n"
        'const result: Promise<Effect> = window.invokeMenu(["File", "Save…"]);\n'
        "void result;\n"
        '// @ts-expect-error The path is an array, not one joined string.\n'
        'window.invokeMenu("File > Save…");\n'
        "// @ts-expect-error Every path segment must be a title string.\n"
        'window.invokeMenu(["File", 42]);\n',
        encoding="utf-8",
    )
    config = tmp_path / "tsconfig.json"
    config.write_text(
        json.dumps({
            "compilerOptions": {
                "strict": True, "noEmit": True, "types": [],
                "target": "ES2022", "module": "ESNext", "moduleResolution": "Bundler",
            },
            "files": [consumer.name],
        }),
        encoding="utf-8",
    )
    checked = subprocess.run(
        [*compiler, "--project", str(config)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


def _result(payload: dict, *, is_error: bool = False, image: bool = False) -> dict:
    content: list[dict] = [
        {"type": "text", "text": "Structured content:\n" + json.dumps(payload)}
    ]
    if image:
        content.append(
            {
                "type": "image",
                "data": base64.b64encode(b"png-fixture").decode("ascii"),
                "mimeType": "image/png",
            }
        )
    return {
        "ok": not is_error,
        "result": {
            "isError": is_error,
            "structuredContent": payload,
            "content": content,
        },
    }


# An interaction answer that arrives after the request was sent but cannot be
# decoded, so the client cannot know whether the Controller acted on it.
_GARBLED_RESPONSE = "<garbled-response>"


@contextmanager
def _fake_controller(
    *,
    click_error: str | None = None,
    driver_refusal: dict | None = None,
    desktop_responses: dict[str, dict] | None = None,
    initial_click_error: str = "observe_first",
    duplicate_within: bool = False,
    dynamic_elements_after_action: bool = False,
    response_delay_by_tool: dict[str, float] | None = None,
    apps: list[dict] | None = None,
    app_responses: list[list[dict]] | None = None,
    app_lookup_error: str | None = None,
    windows: list[dict] | None = None,
    launch_pid: int | None = 41,
    launch_metadata: dict | None = None,
    interaction_errors: dict[str, str] | None = None,
    observation_screenshot_modes: list[str] | None = None,
    observation_blocker: dict | None = None,
    observation_blocker_once: bool = False,
    window_lookup_blocker: dict | None = None,
) -> Iterator[tuple[ThreadingHTTPServer, list[dict]]]:
    requests: list[dict] = []
    observations = 0
    clicks = 0
    app_lookups = 0
    connection_ids: set[int] = set()
    driver_has_screenshot = False

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            nonlocal observations, clicks, app_lookups, driver_has_screenshot
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            connection_ids.add(id(self.connection))
            requests.append(
                {
                    "path": self.path,
                    "payload": payload,
                    "authorization": self.headers.get("Authorization"),
                }
            )
            if self.path == "/internal/computer-script/close":
                body = {"ok": True, "closed": True}
            elif self.path == "/internal/computer-script/notify":
                error = (interaction_errors or {}).get("notify")
                if error == _GARBLED_RESPONSE:
                    body = None
                elif error is not None:
                    body = {
                        "ok": False,
                        "error": error,
                        "params": {},
                        "ambiguous": False,
                        "dispatched": False,
                    }
                else:
                    body = {
                        "ok": True,
                        "result": {
                            "status": "confirmed",
                            "effect": "confirmed",
                            "route": "message_dispatcher",
                            "delivery": {
                                "mode": "foreground",
                                "delivered_count": 1,
                            },
                        },
                    }
            else:
                tool = payload["tool"]
                delay = (response_delay_by_tool or {}).get(tool, 0)
                if delay:
                    time.sleep(delay)
                if tool == "list_apps":
                    if app_responses is not None:
                        app_records = app_responses[
                            min(app_lookups, len(app_responses) - 1)
                        ]
                        app_lookups += 1
                    else:
                        app_records = apps
                    body = _result(
                        {
                            "apps": app_records
                            if app_records is not None
                            else [
                                {
                                    "pid": 41,
                                    "name": "Mail",
                                    "bundle_id": "com.apple.mail",
                                    "running": True,
                                    "active": False,
                                }
                            ]
                        }
                    )
                    if app_lookup_error is not None:
                        body = _result(
                            {"code": app_lookup_error, "dispatched": False},
                            is_error=True,
                        )
                elif tool == "list_windows":
                    body = _result(
                        {
                            "windows": windows
                            or [
                                {
                                    "pid": 41,
                                    "window_id": 9,
                                    "app_name": "Mail",
                                    "title": "New Message",
                                    "bounds": {
                                        "x": 0,
                                        "y": 0,
                                        "width": 800,
                                        "height": 600,
                                    },
                                    "is_on_screen": True,
                                    "z_index": 1,
                                }
                            ],
                        }
                    )
                    if window_lookup_blocker is not None and payload["arguments"].get("on_screen_only"):
                        body = _result({"windows": [], "blocked_by_dialog": window_lookup_blocker})
                elif tool == "get_window_state":
                    observations += 1
                    elements = [
                        {
                            "element_index": 1,
                            "element_token": f"group-{observations}",
                            "role": "AXGroup",
                            "label": "Composer",
                            "value": None,
                            "parent_index": None,
                            "depth": 0,
                        },
                        {
                            "element_index": 2,
                            "element_token": f"send-{observations}",
                            "role": "AXButton",
                            "label": "Send",
                            "value": None,
                            "parent_index": 1,
                            "depth": 1,
                        },
                        {
                            "element_index": 3,
                            "element_token": f"subject-{observations}",
                            "role": "AXTextField",
                            "label": "Subject",
                            "value": "Quarterly report",
                            "parent_index": 1,
                            "depth": 1,
                        },
                        {
                            "element_index": 4,
                            "element_token": f"send-alt-{observations}",
                            "role": "AXButton",
                            "label": "Send",
                            "value": None,
                            "parent_index": 1,
                            "depth": 1,
                        },
                    ]
                    if dynamic_elements_after_action:
                        elements = [
                            {
                                "element_index": 1,
                                "element_token": f"group-{observations}",
                                "role": "AXGroup",
                                "label": "Items",
                                "value": None,
                                "parent_index": None,
                                "depth": 0,
                            },
                            {
                                "element_index": 2,
                                "element_token": f"add-{observations}",
                                "role": "AXButton",
                                "label": "Add",
                                "value": None,
                                "parent_index": 1,
                                "depth": 1,
                            },
                            {
                                "element_index": 3,
                                "element_token": f"delete-a-{observations}",
                                "role": "AXButton",
                                "label": "Delete",
                                "value": None,
                                "parent_index": 1,
                                "depth": 1,
                            },
                        ]
                        if clicks >= 2:
                            elements.append(
                                {
                                    "element_index": 4,
                                    "element_token": f"delete-b-{observations}",
                                    "role": "AXButton",
                                    "label": "Delete",
                                    "value": None,
                                    "parent_index": 1,
                                    "depth": 1,
                                }
                            )
                    if duplicate_within:
                        elements = [
                            {
                                "element_index": 1,
                                "element_token": f"group-a-{observations}",
                                "role": "AXGroup",
                                "label": "Composer",
                                "value": None,
                                "parent_index": None,
                                "depth": 0,
                            },
                            {
                                "element_index": 2,
                                "element_token": f"group-b-{observations}",
                                "role": "AXGroup",
                                "label": "Composer",
                                "value": None,
                                "parent_index": None,
                                "depth": 0,
                            },
                            {
                                "element_index": 3,
                                "element_token": f"send-{observations}",
                                "role": "AXButton",
                                "label": "Send",
                                "value": None,
                                "parent_index": 1,
                                "depth": 1,
                            },
                        ]
                    if (
                        payload["arguments"].get("include_accessibility_tree")
                        is False
                    ):
                        elements = None
                    observation = {
                        "pid": 41,
                        "window_id": 9,
                        **({"elements": elements} if elements is not None else {}),
                    }
                    if observation_screenshot_modes is not None:
                        mode = observation_screenshot_modes[
                            min(observations - 1, len(observation_screenshot_modes) - 1)
                        ]
                    elif payload["arguments"].get("screenshot_out_file"):
                        mode = "file"
                    elif payload["arguments"].get("include_screenshot") is False:
                        mode = "tree"
                    else:
                        mode = "image"
                    if mode == "file":
                        observation["screenshot_file_path"] = payload["arguments"].get(
                            "screenshot_out_file", "/tmp/fixture-window.png"
                        )
                    elif mode == "invalid":
                        observation.update(
                            {
                                "screenshot_frame_valid": False,
                                "screenshot_width": 800,
                                "screenshot_height": 600,
                            }
                        )
                    if observation_blocker is not None and (not observation_blocker_once or observations == 1):
                        observation = {"pid": 41, "window_id": 9, "elements": [], "observation_only": True,
                                       "blocked_by_dialog": observation_blocker}
                        mode = "tree"
                    driver_has_screenshot = mode in {"image", "file"}
                    body = _result(
                        observation,
                        image=mode in {"image", "invalid"},
                    )
                elif tool in {
                    "click",
                    "double_click",
                    "right_click",
                    "drag",
                    "scroll",
                    "type_text",
                    "press_key",
                    "hotkey",
                } and any(
                    field in payload["arguments"]
                    for field in ("x", "y", "from_x", "from_y", "to_x", "to_y")
                ) and not driver_has_screenshot:
                    body = _result(
                        {
                            "code": "screenshot_context_missing",
                            "params": {},
                            "dispatched": False,
                        },
                        is_error=True,
                    )
                elif desktop_responses and tool in desktop_responses:
                    body = desktop_responses[tool]
                elif tool == "click":
                    clicks += 1
                    if driver_refusal is not None:
                        from core.computer_server import _fold_tool_result

                        body = {"ok": False, "result": _fold_tool_result({"result": {
                            "isError": True,
                            "structuredContent": driver_refusal,
                            "content": [],
                        }}, tool_name="click")}
                    elif click_error is not None:
                        body = _result(
                            {"code": click_error, "params": {}},
                            is_error=True,
                        )
                    elif clicks == 1:
                        body = _result(
                            {
                                "code": initial_click_error,
                                "params": {},
                                "dispatched": False,
                            },
                            is_error=True,
                        )
                    else:
                        body = _result(
                            {
                                "effect": "confirmed",
                                "route": "accessibility",
                            }
                        )
                elif tool == "invoke_menu":
                    if driver_refusal is not None:
                        from core.computer_server import _fold_tool_result

                        body = {"ok": False, "result": _fold_tool_result({"result": {
                            "isError": True,
                            "structuredContent": driver_refusal,
                            "content": [],
                        }}, tool_name=tool)}
                    else:
                        body = _result({"effect": "unverifiable", "route": "accessibility"})
                elif tool in {"double_click", "press_key", "drag"}:
                    body = _result(
                        {
                            "effect": "confirmed",
                            "route": "accessibility",
                        }
                    )
                elif tool == "kill_app":
                    body = _result(
                        {
                            "effect": "confirmed",
                            "route": "system_api",
                        }
                    )
                elif tool == "launch_app":
                    launch_payload = {
                        "effect": "confirmed",
                        "route": "system_api",
                        **(launch_metadata or {}),
                    }
                    if launch_pid is not None:
                        launch_payload["pid"] = launch_pid
                    body = _result(launch_payload)
                else:
                    body = _result(
                        {"code": "unknown_tool", "params": {"tool": tool}},
                        is_error=True,
                    )
            encoded = b"{" if body is None else json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("X-Avibe-Control-Instance", "fixture-instance")
            self.end_headers()
            try:
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.connection_ids = connection_ids  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_node_script(
    tmp_path: Path,
    source: str,
    *,
    click_error: str | None = None,
    driver_refusal: dict | None = None,
    desktop_responses: dict[str, dict] | None = None,
    initial_click_error: str = "observe_first",
    duplicate_within: bool = False,
    dynamic_elements_after_action: bool = False,
    response_delay_by_tool: dict[str, float] | None = None,
    apps: list[dict] | None = None,
    app_responses: list[list[dict]] | None = None,
    app_lookup_error: str | None = None,
    windows: list[dict] | None = None,
    launch_pid: int | None = 41,
    launch_metadata: dict | None = None,
    interaction_errors: dict[str, str] | None = None,
    observation_screenshot_modes: list[str] | None = None,
    observation_blocker: dict | None = None,
    observation_blocker_once: bool = False,
    window_lookup_blocker: dict | None = None,
) -> tuple[dict, ThreadingHTTPServer, list[dict]]:
    if NODE is None:
        pytest.skip("Node.js is unavailable")
    script = tmp_path / "script.mjs"
    script.write_text(source, encoding="utf-8")
    shadow = tmp_path / "node_modules" / "@avibe" / "computer"
    shadow.mkdir(parents=True)
    (shadow / "package.json").write_text(
        '{"name":"@avibe/computer","type":"module","exports":"./index.mjs"}',
        encoding="utf-8",
    )
    (shadow / "index.mjs").write_text(
        'throw new Error("project-local shadow loaded");',
        encoding="utf-8",
    )
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    result_path = artifacts / "result.json"

    with _fake_controller(
        click_error=click_error,
        driver_refusal=driver_refusal,
        desktop_responses=desktop_responses,
        initial_click_error=initial_click_error,
        duplicate_within=duplicate_within,
        dynamic_elements_after_action=dynamic_elements_after_action,
        response_delay_by_tool=response_delay_by_tool,
        apps=apps,
        app_responses=app_responses,
        app_lookup_error=app_lookup_error,
        windows=windows,
        launch_pid=launch_pid,
        launch_metadata=launch_metadata,
        interaction_errors=interaction_errors,
        observation_screenshot_modes=observation_screenshot_modes,
        observation_blocker=observation_blocker,
        observation_blocker_once=observation_blocker_once,
        window_lookup_blocker=window_lookup_blocker,
    ) as (server, requests):
        request = {
            "script_url": script.resolve().as_uri(),
            "sdk_url": (SDK_DIRECTORY / "index.mjs").as_uri(),
            "arguments": {"subject": "Quarterly report"},
            "endpoint": {
                "transport": "tcp",
                "host": "127.0.0.1",
                "port": server.server_address[1],
                "headers": {"Authorization": "Bearer fixture-token"},
                "instance_id": "fixture-instance",
                "instance_header": "X-Avibe-Control-Instance",
            },
            "connection_token": "script-token",
            "artifact_directory": str(artifacts),
            "runtime_state_path": str(artifacts / "runtime-state.json"),
            "result_path": str(result_path),
        }
        started = time.monotonic()
        completed = computer_script_runner._run_node_process(
            Path(NODE),
            SDK_DIRECTORY / "runner.mjs",
            request,
            10,
        )
        server.subprocess_elapsed = time.monotonic() - started  # type: ignore[attr-defined]
        server.completed = completed  # type: ignore[attr-defined]
        assert completed.returncode == 0, completed.stderr
        result_read = computer_script_runner._read_capped_json(
            result_path,
            computer_script_runner._SCRIPT_RESULT_MAX_BYTES,
        )
        assert result_read.error is None
        assert isinstance(result_read.value, dict)
        return result_read.value, server, requests


def _run_python_deadline_script(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
    *,
    response_delay_by_tool: dict[str, float] | None = None,
    timeout_seconds: float = 0.25,
    ready_when: Callable[[dict, list[dict]], bool] | None = None,
    readiness_timeout: float = 5.0,
) -> tuple[ComputerScriptRunnerError, list[dict], float]:
    if NODE is None:
        pytest.skip("Node.js is unavailable")
    script = tmp_path / "deadline-script.mjs"
    script.write_text(source, encoding="utf-8")
    endpoint = object()

    with _fake_controller(
        response_delay_by_tool=response_delay_by_tool,
    ) as (server, requests):
        monkeypatch.setattr(
            computer_script_runner,
            "private_desktop_node_bin",
            lambda: Path(NODE),
        )
        monkeypatch.setattr(
            computer_script_runner,
            "resolve_computer_script_endpoint",
            lambda: endpoint,
        )
        monkeypatch.setattr(
            computer_script_runner,
            "computer_script_open_sync",
            lambda **_kwargs: {
                "body": {
                    "ok": True,
                    "connection_token": "script-token",
                }
            },
        )
        monkeypatch.setattr(
            computer_script_runner,
            "computer_script_endpoint_payload",
            lambda value: {
                "transport": "tcp",
                "host": "127.0.0.1",
                "port": server.server_address[1],
                "headers": {"Authorization": "Bearer fixture-token"},
                "instance_id": "fixture-instance",
                "instance_header": "X-Avibe-Control-Instance",
            }
            if value is endpoint
            else {},
        )
        monkeypatch.setattr(
            computer_script_runner,
            "computer_script_close_sync",
            lambda **_kwargs: None,
        )
        ready_at: float | None = None
        if ready_when is not None:
            # These cases need a running script, not a fast Node startup. Wait
            # for evidence the child really produced, then exercise the real
            # wait/timeout/kill path with the SAME budget the parent supplied.
            # Startup's total deadline is tested separately below; this elapsed
            # value measures the running-state termination/cleanup bound.
            real_popen = subprocess.Popen

            def popen_with_readiness(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                real_wait = process.wait
                state_path = Path(kwargs["env"]["AVIBE_COMPUTER_RESULT_PATH"]).with_name("runtime-state.json")
                first_wait = True

                def wait_after_readiness(timeout=None):
                    nonlocal first_wait, ready_at
                    if first_wait:
                        first_wait = False
                        if timeout is None or not 0 < timeout <= timeout_seconds:
                            pytest.fail("parent did not pass the original deadline budget to the real wait")
                        watchdog = time.monotonic() + readiness_timeout
                        while True:
                            try:
                                state = json.loads(state_path.read_text(encoding="utf-8"))
                            except (FileNotFoundError, json.JSONDecodeError):
                                state = {}
                            if ready_when(state, requests):
                                ready_at = time.monotonic()
                                break
                            remaining = watchdog - time.monotonic()
                            if remaining <= 0:
                                pytest.fail("script did not reach its required running state before the readiness watchdog")
                            try:
                                real_wait(timeout=min(0.01, remaining))
                            except subprocess.TimeoutExpired:
                                continue
                            pytest.fail("script exited before reaching its required running state")
                    return real_wait(timeout=timeout)

                monkeypatch.setattr(process, "wait", wait_after_readiness)
                return process

            monkeypatch.setattr(computer_script_runner.subprocess, "Popen", popen_with_readiness)

        started = time.monotonic()
        with pytest.raises(ComputerScriptRunnerError) as exc_info:
            computer_script_runner.run_computer_script(
                caller_session_id="ses-script",
                script_file=str(script),
                arg_values=[f"ready={tmp_path / 'script-ready'}"],
                timeout_seconds=timeout_seconds,
            )
        if ready_when is not None and ready_at is None:
            pytest.fail("running-state case bypassed the readiness-controlled wait")
        elapsed = time.monotonic() - (ready_at if ready_at is not None else started)
    return exc_info.value, requests, elapsed


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for_pid_exit(
    pid: int,
    *,
    timeout: float = 3.0,
    failure_details: str = "",
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_exists(pid):
            return
        time.sleep(0.02)
    message = f"process {pid} survived the script supervisor"
    if failure_details:
        message += f"\n{failure_details}"
    pytest.fail(message)


def _wait_for_process_group_exit(pgid: int, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    pytest.fail(f"process group {pgid} survived the script supervisor")


def _blocking_node_runner(tmp_path: Path) -> tuple[Path, Path]:
    pid_path = tmp_path / "node.pid"
    runner = tmp_path / "blocking-runner.mjs"
    runner.write_text(
        (
            'import fs from "node:fs";\n'
            f"fs.writeFileSync({json.dumps(str(pid_path))}, String(process.pid));\n"
            "while (true) {}\n"
        ),
        encoding="utf-8",
    )
    return runner, pid_path


def _assert_supervisor_wait_failure_kills_node(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: BaseException,
) -> None:
    if NODE is None:
        pytest.skip("Node.js is unavailable")
    if os.name != "posix":
        pytest.skip("process-group supervision is POSIX-only")

    # The supervisor owns cleanup from the moment Popen returns: the child has
    # already exec'd Node in its own session, and an interrupt may arrive at
    # any point of Node's startup. So the failure is injected on the first
    # wait without waiting for Node to reach the runner, and the child must
    # end by the supervisor's kill, not on its own.
    runner, _pid_path = _blocking_node_runner(tmp_path)
    real_popen = subprocess.Popen
    captured: dict[str, subprocess.Popen] = {}

    class FailingWaitProcess:
        def __init__(self, *args, **kwargs) -> None:
            self._process = real_popen(*args, **kwargs)
            self.pid = self._process.pid
            self._failed = False
            captured["process"] = self._process

        def wait(self, timeout=None):
            if not self._failed:
                self._failed = True
                raise failure
            return self._process.wait(timeout=timeout)

        def poll(self):
            return self._process.poll()

        def kill(self) -> None:
            self._process.kill()

    monkeypatch.setattr(
        computer_script_runner.subprocess,
        "Popen",
        FailingWaitProcess,
    )
    request = {"result_path": str(tmp_path / "result.json")}

    try:
        with pytest.raises(type(failure)):
            computer_script_runner._run_node_process(
                Path(NODE),
                runner,
                request,
                30,
            )

        child = captured["process"]
        assert child.poll() == -signal.SIGKILL
        _wait_for_process_group_exit(child.pid)
    finally:
        child = captured.get("process")
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=3)


def test_keyboard_interrupt_during_wait_kills_the_node_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _assert_supervisor_wait_failure_kills_node(
        monkeypatch,
        tmp_path,
        KeyboardInterrupt(),
    )


def test_supervisor_exception_during_wait_kills_the_node_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _assert_supervisor_wait_failure_kills_node(
        monkeypatch,
        tmp_path,
        RuntimeError("supervisor failed"),
    )


def test_sigterm_to_the_supervisor_kills_the_node_process(tmp_path: Path) -> None:
    if NODE is None:
        pytest.skip("Node.js is unavailable")
    if os.name != "posix":
        pytest.skip("SIGTERM supervision is POSIX-only")

    runner, _pid_path = _blocking_node_runner(tmp_path)
    supervisor = tmp_path / "supervisor.py"
    wait_started = tmp_path / "node-wait-started"
    supervisor.write_text(
        "\n".join(
            [
                "import os",
                "from pathlib import Path",
                "import subprocess",
                "from vibe.computer_script_runner import _run_node_process",
                f"wait_started = Path({str(wait_started)!r})",
                "real_popen = subprocess.Popen",
                "",
                "class ProcessProxy:",
                "    def __init__(self, process):",
                "        self._process = process",
                "        self.pid = process.pid",
                "",
                "    def wait(self, timeout=None):",
                "        status = self._process.poll()",
                "        pending = wait_started.with_suffix('.tmp')",
                "        pending.write_text(",
                "            f'{self.pid} running' if status is None else f'{self.pid} exited:{status}',",
                "            encoding='utf-8',",
                "        )",
                "        os.replace(pending, wait_started)",
                "        return self._process.wait(timeout=timeout)",
                "",
                "    def poll(self):",
                "        return self._process.poll()",
                "",
                "    def kill(self):",
                "        return self._process.kill()",
                "",
                "def launch(*args, **kwargs):",
                "    return ProcessProxy(real_popen(*args, **kwargs))",
                "",
                "subprocess.Popen = launch",
                (
                    f"_run_node_process(Path({str(NODE)!r}), "
                    f"Path({str(runner)!r}), "
                    f"{{'result_path': {str(tmp_path / 'result.json')!r}}}, 30)"
                ),
            ]
        ),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(Path.cwd()), environment.get("PYTHONPATH", "")])
    )
    process = subprocess.Popen(
        [sys.executable, str(supervisor)],
        cwd=Path.cwd(),
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    node_pid: int | None = None

    def supervisor_stderr() -> str:
        if process.stderr is None:
            return ""
        return process.stderr.read()

    def fail_with_supervisor_stderr(message: str) -> NoReturn:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        stderr = supervisor_stderr()
        if stderr:
            message += f"\nSupervisor stderr:\n{stderr}"
        pytest.fail(message)

    try:
        deadline = time.monotonic() + 5
        while not wait_started.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                fail_with_supervisor_stderr(
                    "supervisor exited before waiting for the Node process"
                )
            time.sleep(0.02)
        if not wait_started.exists():
            fail_with_supervisor_stderr(
                "supervisor did not enter the Node wait"
            )
        node_pid_text, wait_status = wait_started.read_text(encoding="utf-8").split(
            " ", 1
        )
        node_pid = int(node_pid_text)
        if wait_status != "running":
            fail_with_supervisor_stderr(
                f"Node exited before SIGTERM reached the supervisor ({wait_status})"
            )

        os.kill(process.pid, signal.SIGTERM)
        try:
            returncode = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            fail_with_supervisor_stderr(
                "supervisor did not exit after SIGTERM"
            )
        stderr = supervisor_stderr()
        assert returncode != 0, (
            "supervisor unexpectedly succeeded after SIGTERM"
            + (f"\nSupervisor stderr:\n{stderr}" if stderr else "")
        )
        _wait_for_pid_exit(
            node_pid,
            failure_details=(
                f"Supervisor stderr:\n{stderr}" if stderr else ""
            ),
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        if process.stderr is not None:
            process.stderr.close()
        if node_pid is not None and _pid_exists(node_pid):
            os.kill(node_pid, signal.SIGKILL)


def test_sdk_injects_module_resolution_and_reobserves_one_stale_token(
    tmp_path: Path,
) -> None:
    payload, server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async ({ subject }) => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.waitFor(
    { role: "AXWindow", labelContains: "New Message" },
    { timeout: 500 },
  );
  const observation = await window.observe();
  const send = window.element({
    role: "button",
    label: "Send",
    within: { role: "group", label: "Composer" },
    index: 0,
  });
  const effect = await send.click();
  await window.expect({ role: "textbox", label: "Subject" }).toHaveValue(
    subject,
    { timeout: 500 },
  );
  return {
    effect: effect.status,
    title: window.title,
    tokenHidden: !Object.hasOwn(observation.elements[0], "element_token"),
  };
};
""",
        initial_click_error="stale_element_token",
    )

    assert payload == {
        "ok": True,
        "result": {
            "effect": "confirmed",
            "title": "New Message",
            "tokenHidden": True,
        },
    }
    tools = [
        request["payload"].get("tool")
        for request in requests
        if request["path"].endswith("/request")
    ]
    assert tools.count("click") == 2
    assert tools.count("get_window_state") >= 3
    click_tokens = [
        request["payload"]["arguments"]["element_token"]
        for request in requests
        if request["payload"].get("tool") == "click"
    ]
    assert click_tokens == ["send-2", "send-3"]
    assert requests[-1]["path"] == "/internal/computer-script/close"
    assert all(
        request["authorization"] == "Bearer fixture-token" for request in requests
    )
    assert len(server.connection_ids) == 1  # type: ignore[attr-defined]


def test_avibe_notify_returns_effect_and_exposes_notify_only(tmp_path: Path) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { avibe } from "@avibe/computer";

export default async () => {
  const notify = await avibe.notify("Progress");
  return {
    notify,
    keys: Object.keys(avibe),
  };
};
""",
    )

    assert payload["ok"] is True
    assert payload["result"]["notify"] == {
        "status": "confirmed",
        "effect": "confirmed",
        "route": "message_dispatcher",
        "delivery": {
            "mode": "foreground",
            "delivered_count": 1,
        },
    }
    assert payload["result"]["keys"] == ["notify"]
    assert [
        request["path"]
        for request in requests
        if request["path"].startswith("/internal/computer-script/")
    ] == [
        "/internal/computer-script/notify",
        "/internal/computer-script/close",
    ]


def test_avibe_notify_lost_response_is_ambiguous(tmp_path: Path) -> None:
    """A lost notify response is ambiguous because the message may already be delivered."""

    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { avibe } from "@avibe/computer";

export default async () => {
  try {
    await avibe.notify("Progress");
  } catch (error) {
    return { code: error.code, ambiguous: error.ambiguous };
  }
  throw new Error("lost response was not raised");
};
""",
        interaction_errors={"notify": _GARBLED_RESPONSE},
    )

    assert payload == {
        "ok": True,
        "result": {"code": "invalid_computer_use_response", "ambiguous": True},
    }


def test_sdk_failure_reports_step_and_last_screenshot(tmp_path: Path) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window.observe();
  await window.element({ role: "button", label: "Missing" }).click();
  return {};
};
""",
    )

    assert payload["ok"] is False
    assert payload["error"]["name"] == "NotFound"
    assert payload["error"]["code"] == "not_found"
    assert payload["error"]["step"] == "element.click"
    screenshot = Path(payload["error"]["screenshot_path"])
    assert screenshot.read_bytes() == b"png-fixture"


def test_plain_script_error_keeps_last_completed_step_separate(
    tmp_path: Path,
) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  await computer.app({ bundleId: "com.apple.mail" });
  throw new Error("plain script failure");
};
""",
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "computer_script_failed"
    assert payload["error"]["step"] == "script"
    assert payload["error"]["last_completed_step"] == "computer.app"
    assert payload["error"]["ambiguous"] is False


def test_failure_envelope_survives_runner_python_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys,
) -> None:
    screenshot_path = tmp_path / "failure.png"
    screenshot_path.write_bytes(b"fixture")
    expected = {
        "name": "FixtureFailure",
        "code": "invalid_selector",
        "message": "Application selector contains unknown field 'text'.",
        "params": {"field": "text"},
        "step": "computer.app",
        "last_completed_step": "computer.app",
        "screenshot_path": str(screenshot_path),
        "ambiguous": True,
    }
    assert tuple(expected) == computer_script_runner._failure_envelope_fields()

    payload, _server, _requests = _run_node_script(
        tmp_path,
        f"""
import {{ computer }} from "@avibe/computer";

export default async () => {{
  await computer.app({{ bundleId: "com.apple.mail" }});
  const error = new Error({json.dumps(expected["message"])});
  error.name = {json.dumps(expected["name"])};
  error.code = {json.dumps(expected["code"])};
  error.params = {json.dumps(expected["params"])};
  error.step = {json.dumps(expected["step"])};
  error.screenshotPath = {json.dumps(expected["screenshot_path"])};
  error.ambiguous = true;
  throw error;
}};
""",
    )
    assert payload == {"ok": False, "error": expected}

    script = tmp_path / "python-hop.mjs"
    script.write_text("export default async () => null;", encoding="utf-8")
    endpoint = object()
    monkeypatch.setattr(
        computer_script_runner,
        "private_desktop_node_bin",
        lambda: Path("/private/node"),
    )
    monkeypatch.setattr(
        computer_script_runner,
        "resolve_computer_script_endpoint",
        lambda: endpoint,
    )
    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_open_sync",
        lambda **_kwargs: {
            "body": {"ok": True, "connection_token": "script-token"}
        },
    )
    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_endpoint_payload",
        lambda value: {"endpoint": value is endpoint},
    )
    def return_failure(_node, _runner, request, _timeout_seconds):
        Path(request["result_path"]).write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
        Path(request["runtime_state_path"]).write_text(
            json.dumps(
                {
                    "step": expected["step"],
                    "last_completed_step": expected["last_completed_step"],
                    "screenshot_path": expected["screenshot_path"],
                    "diagnostics": "",
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(
            args=["node", "runner.mjs"],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(
        computer_script_runner,
        "_run_node_process",
        return_failure,
    )
    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_close_sync",
        lambda **_kwargs: None,
    )

    with pytest.raises(ComputerScriptRunnerError) as runner_exc_info:
        computer_script_runner.run_computer_script(
            caller_session_id="ses-script",
            script_file=str(script),
            arg_values=[],
        )
    runner_error = runner_exc_info.value
    assert runner_error.details == expected
    assert runner_error.structured_error == expected

    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-script")

    def fail_script(**_kwargs):
        raise runner_error

    monkeypatch.setattr(
        computer_script_runner,
        "run_computer_script",
        fail_script,
    )
    args = cli.build_parser().parse_args(["computer", "run", str(script)])
    with pytest.raises(cli.TaskCliError) as cli_exc_info:
        cli.cmd_computer(args)
    cli_error = cli_exc_info.value
    assert cli_error.details == expected
    assert expected["message"] not in str(cli_error)

    cli._print_task_error(cli_error)
    rendered = json.loads(capsys.readouterr().err)
    assert rendered["details"] == expected


def test_sdk_controller_error_ambiguity_table(tmp_path: Path) -> None:
    if NODE is None:
        pytest.skip("Node.js is unavailable")

    not_dispatched_codes = [
        "computer_script_request_too_large",
        "invalid_computer_script_request",
        "active_turn_required",
        "session_archived",
        "script_connection_invalid",
        "script_timeout",
        "script_turn_ended",
        "invalid_computer_script_tool",
        "session_argument_forbidden",
        "computer_use_unavailable",
        "session_required",
        "unknown_tool",
        "invalid_arguments",
        "invalid_computer_script_descriptor",
        "computer_script_descriptor_required",
        "stale_app_handle",
        "stale_window_handle",
        "target_busy",
        "platform_unsupported",
        "window_target_required",
        "observe_first",
        "session_unavailable",
    ]
    post_send_codes = [
        "upstream_unavailable",
        "upstream_error",
        "upstream_protocol_error",
        "upstream_tool_error",
        "computer_use_error",
        "application_not_found",
        "element_not_found",
        "snapshot_not_found",
        "window_id_not_found",
        "window_not_found",
        "stale_element_token",
        "capture_failed",
        "tool_invocation_failed",
        "controller_unavailable",
        "timeout",
        "invalid_computer_use_response",
    ]
    cases = [
        *[
            {
                "code": code,
                "requestWasSent": True,
                "controllerPayload": {"dispatched": False},
                "expected": False,
            }
            for code in not_dispatched_codes
        ],
        *[
            {
                "code": code,
                "requestWasSent": True,
                "controllerPayload": {},
                "expected": True,
            }
            for code in post_send_codes
        ],
        {
            "code": "timeout",
            "requestWasSent": False,
            "controllerPayload": {},
            "expected": False,
        },
        {
            "code": "controller_unavailable",
            "requestWasSent": False,
            "controllerPayload": {},
            "expected": False,
        },
    ]
    script = tmp_path / "ambiguity-table.mjs"
    script.write_text(
        (
            "import { controllerFailureAmbiguous } from "
            f"{json.dumps((SDK_DIRECTORY / 'runtime.mjs').as_uri())};\n"
            f"const cases = {json.dumps(cases)};\n"
            "const actual = cases.map((item) => ({\n"
            "  code: item.code,\n"
            "  expected: item.expected,\n"
            "  actual: controllerFailureAmbiguous(\n"
            "    item.requestWasSent,\n"
            "    item.controllerPayload,\n"
            "  ),\n"
            "}));\n"
            "process.stdout.write(JSON.stringify(actual));\n"
        ),
        encoding="utf-8",
    )

    completed = subprocess.run(
        [NODE, str(script)],
        check=True,
        capture_output=True,
        text=True,
    )
    actual = json.loads(completed.stdout)
    assert all(row["actual"] == row["expected"] for row in actual), actual

    runtime_source = (SDK_DIRECTORY / "runtime.mjs").read_text(encoding="utf-8")
    assert runtime_source.count("new ControllerFault(") == 1
    assert runtime_source.count("controllerPayload.dispatched === false") == 1
    assert "hasAmbiguousInFlightRequest" not in runtime_source


@pytest.mark.parametrize(
    "controller_code",
    ["stale_element_token", "upstream_unavailable"],
)
def test_sdk_never_retries_a_mutation_without_explicit_not_dispatched(
    tmp_path: Path,
    controller_code: str,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        f"""
import {{ computer }} from "@avibe/computer";

export default async () => {{
  const mail = await computer.app({{ bundleId: "com.apple.mail" }});
  const window = await mail.window({{ labelContains: "New Message" }});
  try {{
    await window
      .element({{ role: "button", label: "Send", index: 0 }})
      .click();
  }} catch (error) {{
    return {{ code: error.code, ambiguous: error.ambiguous }};
  }}
  throw new Error("Controller failure was not raised");
}};
""",
        click_error=controller_code,
    )

    assert payload == {
        "ok": True,
        "result": {"code": controller_code, "ambiguous": True},
    }
    assert [
        request["payload"]["tool"]
        for request in requests
        if request["path"].endswith("/request")
        and request["payload"].get("tool") == "click"
    ] == ["click"]


def test_sdk_has_one_mutating_action_retry_gate() -> None:
    source = (SDK_DIRECTORY / "index.mjs").read_text(encoding="utf-8")

    assert source.count("function shouldRetryElementAction(error)") == 1
    assert source.count("shouldRetryElementAction(error)") == 2
    assert source.count("STALE_ELEMENT_CODES.has(error.code)") == 1
    assert source.count("return effectResult(await invoke());") == 2


def test_sdk_marks_post_forward_upstream_failure_as_ambiguous(
    tmp_path: Path,
) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  try {
    await window
      .element({ role: "button", label: "Send", index: 0 })
      .click();
  } catch (error) {
    return { code: error.code, ambiguous: error.ambiguous };
  }
  throw new Error("upstream_unavailable was not raised");
};
""",
        click_error="upstream_unavailable",
    )

    assert payload == {
        "ok": True,
        "result": {
            "code": "upstream_unavailable",
            "ambiguous": True,
        },
    }


def test_sdk_marks_post_send_response_decode_failure_as_ambiguous(
    tmp_path: Path,
) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  await computer.app({ index: 0 });
};
""",
        apps=[
            {
                "pid": 41,
                "name": "",
                "bundle_id": "",
                "running": True,
                "active": False,
            }
        ],
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_computer_use_response"
    assert payload["error"]["ambiguous"] is True


def test_sdk_maps_stable_controller_codes_to_typed_errors(tmp_path: Path) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer, TargetBusy } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  try {
    await window
      .element({ role: "button", label: "Send", index: 0 })
      .click();
  } catch (error) {
    return { typed: error instanceof TargetBusy, code: error.code };
  }
  throw new Error("target_busy was not raised");
};
""",
        click_error="target_busy",
    )

    assert payload == {
        "ok": True,
        "result": {"typed": True, "code": "target_busy"},
    }


@pytest.mark.parametrize(("dispatched", "effect", "progress"), [
    (False, "refused", {}),
    (None, "unverifiable", {}),
    (None, "unverifiable", {"characters_sent": 4}),
])
def test_desktop_sdk_refresh_has_two_images_and_never_replays(tmp_path: Path, dispatched, effect, progress) -> None:
    from core.computer_server import _fold_tool_result

    def frame(frame_id, **fields):
        response = _result({
            "frame_id": frame_id,
            "displays": [{"id": 7}, {"id": 42}],
            **fields,
        }, image=True)
        response["result"]["content"].append({
            "type": "image", "data": base64.b64encode(b"second-display").decode(),
            "mimeType": "image/png",
        })
        return response

    refusal = {"code": "desktop_target_changed", "dispatched": dispatched, **progress}
    replacement = frame("new-frame", refusal=refusal)
    replacement["result"] = _fold_tool_result(replacement, tool_name="avibe_desktop_input")
    action = (
        {"kind": "type", "text": "中🦀\r\nleft"}
        if progress else {"kind": "click", "point": {"display_id": 42, "x": 20, "y": 30}}
    )
    result, _, requests = _run_node_script(
        tmp_path,
        f'''
import {{ computer }} from "@avibe/computer";
export default async () => {{
  const frame = await computer.desktop.observe();
  return computer.desktop.input(frame.frame_id, {json.dumps(action)});
}};
''',
        desktop_responses={
            "get_avibe_desktop_state": frame("old-frame"),
            "avibe_desktop_input": replacement,
        },
    )
    assert result["ok"] is True, result
    assert result["result"]["effect"] == effect
    assert result["result"]["error"] == {"code": "desktop_target_changed", **progress}
    observation = result["result"]["observation"]
    assert observation["refusal"] == refusal
    assert observation["frame_id"] == "new-frame"
    first, second = observation["displays"]
    assert Path(first["screenshot_path"]).read_bytes() == b"png-fixture"
    assert Path(second["screenshot_path"]).read_bytes() == b"second-display"
    calls = [entry["payload"] for entry in requests if entry["path"].endswith("/request")]
    assert [call["tool"] for call in calls] == ["get_avibe_desktop_state", "avibe_desktop_input"]
    assert calls[-1]["descriptor"] is None
    assert calls[-1]["arguments"] == {"frame_id": "old-frame", "action": action}


def test_desktop_sdk_forwards_cross_display_drag_action(tmp_path: Path) -> None:
    frame_response = _result(
        {"frame_id": "drag-frame", "displays": [{"id": 1}, {"id": 2}]},
        image=True,
    )
    result, _, requests = _run_node_script(
        tmp_path,
        '''
import { computer } from "@avibe/computer";
export default async () => {
  const frame = await computer.desktop.observe();
  return computer.desktop.input(frame.frame_id, {
    kind: "drag",
    from: { display_id: 1, x: 120, y: 80 },
    to: { display_id: 2, x: 400, y: 240 },
    steps: 10,
    duration_ms: 250,
  });
};
''',
        desktop_responses={
            "get_avibe_desktop_state": frame_response,
            "avibe_desktop_input": _result({"effect": "unverifiable"}),
        },
    )
    assert result["ok"] is True, result
    assert result["result"]["effect"] == "unverifiable"
    calls = [entry["payload"] for entry in requests if entry["path"].endswith("/request")]
    assert [call["tool"] for call in calls] == ["get_avibe_desktop_state", "avibe_desktop_input"]
    assert calls[-1]["descriptor"] is None
    assert calls[-1]["arguments"] == {
        "frame_id": "drag-frame",
        "action": {
            "kind": "drag",
            "from": {"display_id": 1, "x": 120, "y": 80},
            "to": {"display_id": 2, "x": 400, "y": 240},
            "steps": 10,
            "duration_ms": 250,
        },
    }


def test_sdk_keeps_the_released_desktop_busy_alias(tmp_path: Path) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer, DesktopBusy, TargetBusy } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  try {
    await window
      .element({ role: "button", label: "Send", index: 0 })
      .click();
  } catch (error) {
    return {
      desktopAlias: error instanceof DesktopBusy,
      targetType: error instanceof TargetBusy,
      code: error.code,
    };
  }
  throw new Error("desktop_busy was not raised");
};
""",
        click_error="desktop_busy",
    )

    assert payload == {
        "ok": True,
        "result": {
            "desktopAlias": True,
            "targetType": True,
            "code": "target_busy",
        },
    }


@pytest.mark.parametrize(
    ("controller_code", "error_class"),
    [
        ("element_not_found", "NotFound"),
        ("computer_use_unavailable", "Unavailable"),
    ],
)
def test_sdk_maps_controller_error_families(
    tmp_path: Path,
    controller_code: str,
    error_class: str,
) -> None:
    # Released scripts may still import ForegroundConsentRequired; the import
    # must keep linking even though nothing throws it any more.
    payload, _server, _requests = _run_node_script(
        tmp_path,
        f"""
import {{
  computer,
  NotFound,
  ForegroundConsentRequired,
  Unavailable,
}} from "@avibe/computer";

export default async () => {{
  const types = {{ NotFound, ForegroundConsentRequired, Unavailable }};
  const mail = await computer.app({{ bundleId: "com.apple.mail" }});
  const window = await mail.window({{ labelContains: "New Message" }});
  try {{
    await window
      .element({{ role: "button", label: "Send", index: 0 }})
      .click();
  }} catch (error) {{
    return {{ typed: error instanceof types.{error_class}, code: error.code }};
  }}
  throw new Error("typed Controller error was not raised");
}};
""",
        click_error=controller_code,
    )

    assert payload == {
        "ok": True,
        "result": {"typed": True, "code": controller_code},
    }


def test_sdk_rejects_an_ambiguous_within_boundary(tmp_path: Path) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window
    .element({
      role: "button",
      label: "Send",
      within: { role: "group", label: "Composer" },
    })
    .click();
  return {};
};
""",
        duplicate_within=True,
    )

    assert payload["ok"] is False
    assert payload["error"]["name"] == "Ambiguous"
    assert payload["error"]["step"] == "element.click"
    assert all(
        request["payload"].get("tool") != "click"
        for request in requests
        if request["path"].endswith("/request")
    )


def test_sdk_reobserves_before_each_action_and_rejects_new_ambiguity(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window.element({ role: "button", label: "Add" }).click();
  await window.element({ role: "button", label: "Delete" }).click();
  return {};
};
""",
        dynamic_elements_after_action=True,
    )

    assert payload["ok"] is False
    assert payload["error"]["name"] == "Ambiguous"
    assert payload["error"]["step"] == "element.click"
    click_requests = [
        request
        for request in requests
        if request["payload"].get("tool") == "click"
    ]
    assert len(click_requests) == 2
    assert {
        request["payload"]["arguments"]["element_token"]
        for request in click_requests
    } == {"add-1", "add-2"}


def test_sdk_action_ignores_a_cached_screenshot_only_observation(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window.observe({ include_accessibility_tree: false });
  const effect = await window
    .element({ role: "button", label: "Send", index: 0 })
    .click();
  return { effect: effect.status };
};
""",
    )

    assert payload == {
        "ok": True,
        "result": {"effect": "confirmed"},
    }
    observations = [
        request
        for request in requests
        if request["payload"].get("tool") == "get_window_state"
    ]
    assert observations[0]["payload"]["arguments"][
        "include_accessibility_tree"
    ] is False
    assert len(observations) == 3


@pytest.mark.parametrize(
    ("source", "expected_step"),
    [
        (
            """
import { computer } from "@avibe/computer";
export default async () => {
  await computer.app({ bundleId: "com.apple.mail", text: "Mail" });
};
""",
            "computer.app",
        ),
        (
            """
import { computer } from "@avibe/computer";
export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  await mail.window({ labelContains: "New Message", name: "New Message" });
};
""",
            "app.window",
        ),
        (
            """
import { computer } from "@avibe/computer";
export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window.element({ role: "button", name: "Send" }).click();
};
""",
            "element.click",
        ),
    ],
)
def test_sdk_rejects_unknown_selector_fields_without_acting(
    tmp_path: Path,
    source: str,
    expected_step: str,
) -> None:
    payload, _server, requests = _run_node_script(tmp_path, source)

    assert payload["ok"] is False
    assert payload["error"]["name"] == "ControllerError"
    assert payload["error"]["code"] == "invalid_selector"
    assert payload["error"]["step"] == expected_step
    assert all(
        request["payload"].get("tool") != "click"
        for request in requests
        if request["path"].endswith("/request")
    )


def test_sdk_wait_does_not_turn_an_invalid_selector_into_a_timeout(
    tmp_path: Path,
) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  await computer.waitFor(
    { bundleId: "com.apple.mail", text: "Mail" },
    { timeout: 1000 },
  );
};
""",
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_selector"
    assert payload["error"]["step"] == "computer.waitFor"


def test_sdk_expect_does_not_turn_an_invalid_index_into_a_timeout(
    tmp_path: Path,
) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window
    .expect({ role: "button", index: -1 })
    .toExist({ timeout: 1000 });
};
""",
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_selector"
    assert payload["error"]["step"] == "expect.toExist"


def test_sdk_zero_timeout_checks_each_current_state_once(tmp_path: Path) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.waitFor(
    { bundleId: "com.apple.mail" },
    { timeout: 0 },
  );
  const window = await mail.waitFor(
    { labelContains: "New Message" },
    { timeout: 0 },
  );
  await window
    .expect({ role: "textbox", label: "Subject" })
    .toHaveValue("Quarterly report", { timeout: 0 });
  return { pid: mail.pid, windowId: window.windowId };
};
""",
    )

    assert payload == {
        "ok": True,
        "result": {"pid": 41, "windowId": 9},
    }
    tools = [
        request["payload"].get("tool")
        for request in requests
        if request["path"].endswith("/request")
    ]
    assert tools.count("list_apps") == 1
    assert tools.count("list_windows") == 1
    assert tools.count("get_window_state") == 1


def test_sdk_selected_app_descriptor_keeps_the_selected_positive_pid(
    tmp_path: Path,
) -> None:
    apps = [
        {
            "pid": pid,
            "name": "Mail",
            "bundle_id": "com.apple.mail",
            "running": True,
            "active": pid == 42,
        }
        for pid in (41, 42)
    ]
    windows = [
        {
            "pid": 42,
            "window_id": 10,
            "app_name": "Mail",
            "title": "Selected Process",
            "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
            "is_on_screen": True,
            "z_index": 1,
        }
    ]
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({
    bundleId: "com.apple.mail",
    index: 1,
  });
  const window = await mail.window({ label: "Selected Process" });
  return { appPid: mail.pid, windowPid: window.pid };
};
""",
        apps=apps,
        windows=windows,
    )

    assert payload == {
        "ok": True,
        "result": {"appPid": 42, "windowPid": 42},
    }
    list_window_requests = [
        request
        for request in requests
        if request["payload"].get("tool") == "list_windows"
    ]
    assert [request["payload"]["arguments"] for request in list_window_requests] == [
        {"pid": 42}
    ]
    assert list_window_requests[0]["payload"]["descriptor"] == {
        "kind": "app",
        "pid": 42,
        "bundle_id": "com.apple.mail",
        "name": None,
    }


def test_sdk_app_handle_never_refreshes_or_rebinds_before_an_action(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  await mail.forceQuit();
};
""",
    )

    assert payload == {"ok": True, "result": None}
    tool_requests = [
        request
        for request in requests
        if request["path"].endswith("/request")
    ]
    assert [request["payload"]["tool"] for request in tool_requests] == [
        "list_apps",
        "kill_app",
    ]
    assert tool_requests[-1]["payload"]["descriptor"] == {
        "kind": "app",
        "pid": 41,
        "bundle_id": "com.apple.mail",
        "name": None,
    }


def test_sdk_window_handle_never_refreshes_or_rebinds_its_application(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.observe({ include_screenshot: false });
};
""",
    )

    assert payload == {"ok": True, "result": None}
    tool_requests = [
        request
        for request in requests
        if request["path"].endswith("/request")
    ]
    assert [request["payload"]["tool"] for request in tool_requests] == [
        "list_apps",
        "list_windows",
        "get_window_state",
    ]
    assert tool_requests[-1]["payload"]["descriptor"] == {
        "kind": "window",
        "pid": 41,
        "window_id": 9,
        "app": {
            "kind": "app",
            "pid": 41,
            "bundle_id": "com.apple.mail",
            "name": None,
        },
    }


def test_sdk_launch_with_pid_zero_resolves_one_fresh_app_descriptor(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const target = await computer.app({ bundleId: "com.apple.mail" });
  const launched = await target.launch();
  return {
    oldPid: target.pid,
    newPid: launched.app.pid,
    effect: launched.status,
  };
};
""",
        app_responses=[
            [
                {
                    "pid": 0,
                    "name": "Mail",
                    "bundle_id": "com.apple.mail",
                    "running": False,
                    "active": False,
                }
            ],
            [
                {
                    "pid": 57,
                    "name": "Mail",
                    "bundle_id": "com.apple.mail",
                    "running": True,
                    "active": True,
                }
            ],
        ],
        launch_pid=0,
    )

    assert payload == {
        "ok": True,
        "result": {
            "oldPid": None,
            "newPid": 57,
            "effect": "confirmed",
        },
    }
    tool_requests = [
        request
        for request in requests
        if request["path"].endswith("/request")
    ]
    assert [request["payload"]["tool"] for request in tool_requests] == [
        "list_apps",
        "launch_app",
        "list_apps",
    ]
    assert tool_requests[1]["payload"]["descriptor"] == {
        "kind": "app",
        "pid": None,
        "bundle_id": "com.apple.mail",
        "name": None,
    }


@pytest.mark.parametrize("bundle_id", [None, "example.app"])
def test_sdk_path_launch_binds_only_the_original_created_pid(
    tmp_path: Path, bundle_id: str | None,
) -> None:
    # One existing metadata lookup binds only the original created PID. Launch
    # display metadata need not match list_apps and must not supply identity.
    requested = r"C:\Apps\Example.exe"
    argv = ["", "two words", 'a"b', "$HOME", "&", "--flag"]
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";
Object.defineProperty(process, "platform", { value: "win32" });
export default async () => {
  const target = await computer.app({ path: "C:\\\\Apps\\\\Example.exe" });
  const result = await target.launch({
    additional_arguments: ["", "two words", 'a"b', "$HOME", "&", "--flag"],
    start_minimized: true,
  });
  const window = await result.app.window({ windowId: 9 });
  await window.observe();
  await result.app.forceQuit();
  return {
    initialPath: target.path,
    pid: result.app.pid, name: result.app.name,
    launchOnly: target.pid === undefined && target.window === undefined &&
      target.forceQuit === undefined && target.waitFor === undefined,
    frozen: Object.isFrozen(target) && Object.isFrozen(result.app),
  };
};
""",
        apps=[
            {"pid": 7, "name": "Example", "running": True},
            {"pid": 41, "name": "Example", "bundle_id": bundle_id, "running": True},
        ],
        launch_metadata={"name": requested, "bundle_id": None, "running": True},
    )
    assert payload == {
        "ok": True,
        "result": {
            "initialPath": requested,
            "pid": 41, "name": "Example", "launchOnly": True, "frozen": True,
        },
    }
    tools = [r["payload"] for r in requests if r["path"].endswith("/request")]
    assert [r["tool"] for r in tools] == [
        "launch_app", "list_apps", "list_windows", "get_window_state", "kill_app",
    ]
    assert tools[0]["descriptor"] == {
        "kind": "app_path", "path": requested,
    }
    assert tools[0]["arguments"] == {
        "path": requested, "additional_arguments": argv, "start_minimized": True,
    }
    live = {
        "kind": "app", "bundle_id": bundle_id,
        "name": "Example" if bundle_id is None else None, "pid": 41,
    }
    assert tools[2]["descriptor"] == live
    assert tools[3]["descriptor"] == {
        "kind": "window", "pid": 41, "window_id": 9, "app": live,
    }
    assert tools[4]["descriptor"] == live


@pytest.mark.parametrize(
    ("selector", "platform", "code"),
    [
        ({"path": r"C:\Apps\Example.exe"}, "darwin", "platform_unsupported"),
        ({"path": r"C:\Apps\Example.exe"}, "linux", "platform_unsupported"),
        ({"path": r"C:\Apps\Example.exe", "name": "Example"}, "win32", "invalid_selector"),
        ({"path": r"C:\Apps\Example.exe", "bundleId": "example"}, "win32", "invalid_selector"),
        ({"path": r"C:\Apps\Example.exe", "index": 0}, "win32", "invalid_selector"),
        ({"path": "example.exe"}, "win32", "invalid_selector"),
        ({"path": r"C:Example.exe"}, "win32", "invalid_selector"),
        ({"path": "/tmp/example.exe"}, "win32", "invalid_selector"),
        ({"path": r"\\server\share\example.exe"}, "win32", "invalid_selector"),
        ({"path": None}, "win32", "invalid_selector"),
    ],
)
def test_sdk_path_selector_refuses_invalid_targets_before_io(
    tmp_path: Path, selector: dict, platform: str, code: str,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        'import { computer } from "@avibe/computer";\n'
        f'Object.defineProperty(process, "platform", {{ value: {json.dumps(platform)} }});\n'
        f'export default async () => computer.app({json.dumps(selector)});',
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    assert not [r for r in requests if r["path"].endswith("/request")]


@pytest.mark.parametrize(
    "options",
    [
        {"path": r"C:\Other.exe"}, {"name": "Example"}, {"bundle_id": "example"},
        {"launch_path": r"C:\Example.exe"}, {"aumid": "example"},
        {"urls": []}, {"reuse": True}, {"creates_new_application_instance": True},
        {"unknown": True}, {"additional_arguments": "--flag"},
        {"additional_arguments": [1]}, {"start_minimized": 1},
    ],
)
def test_sdk_path_launch_refuses_extra_selectors_and_invalid_options(
    tmp_path: Path, options: dict,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        'import { computer } from "@avibe/computer";\n'
        'Object.defineProperty(process, "platform", { value: "win32" });\n'
        'export default async () => {\n'
        '  const target = await computer.app({ path: "C:\\\\Apps\\\\Example.exe" });\n'
        f'  return target.launch({json.dumps(options)});\n'
        '};',
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_selector"
    assert not [r for r in requests if r["path"].endswith("/request")]


@pytest.mark.parametrize(
    "apps",
    [
        [],
        [{"pid": 7, "name": "Example", "running": True}],
        [{"pid": 41, "name": "Example", "running": False}],
        [{"pid": 41, "name": "Example", "running": 1}],
        [{"pid": 41, "name": "Example"}],
        [{"pid": 41, "running": True}],
        [{"pid": 41, "name": "", "bundle_id": "", "running": True}],
        [{"pid": 41, "name": 123, "bundle_id": None, "running": True}],
        [{"pid": 41, "name": "Example", "running": True}] * 2,
        [
            {"pid": 41, "name": "Example", "running": True},
            {"pid": 41, "name": "Example", "running": False},
        ],
    ],
)
def test_sdk_path_launch_refuses_missing_or_ambiguous_created_pid_metadata(
    tmp_path: Path, apps: list[dict],
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        'import { computer } from "@avibe/computer";\n'
        'Object.defineProperty(process, "platform", { value: "win32" });\n'
        'export default async () => {\n'
        '  const target = await computer.app({ path: "C:\\\\Apps\\\\Example.exe" });\n'
        '  return target.launch();\n'
        '};',
        apps=apps,
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_computer_use_response"
    assert payload["error"]["ambiguous"] is True
    assert [r["payload"]["tool"] for r in requests if r["path"].endswith("/request")] == [
        "launch_app", "list_apps",
    ]


def test_sdk_path_metadata_failure_does_not_erase_the_completed_launch(
    tmp_path: Path,
) -> None:
    # A refusal of the subsequent read is not proof the preceding launch did
    # nothing. Keep the combined step ambiguous and report its original PID.
    payload, _server, requests = _run_node_script(
        tmp_path,
        'import { computer } from "@avibe/computer";\n'
        'Object.defineProperty(process, "platform", { value: "win32" });\n'
        'export default async () => {\n'
        '  const target = await computer.app({ path: "C:\\\\Apps\\\\Example.exe" });\n'
        '  return target.launch();\n'
        '};',
        app_lookup_error="computer_use_unavailable",
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_computer_use_response"
    assert payload["error"]["ambiguous"] is True
    assert "Launch returned PID 41" in payload["error"]["message"]
    assert [r["payload"]["tool"] for r in requests if r["path"].endswith("/request")] == [
        "launch_app", "list_apps",
    ]


@pytest.mark.parametrize(
    ("pid", "running"), [(None, True), (0, True), (-1, True), (True, True), (41, False)],
)
def test_sdk_path_launch_refuses_missing_invalid_or_exited_created_pid(
    tmp_path: Path, pid: int | None, running: bool,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";
Object.defineProperty(process, "platform", { value: "win32" });
export default async () => {
  const target = await computer.app({ path: "C:\\\\Apps\\\\Example.exe" });
  return target.launch();
};
""",
        launch_pid=pid,
        launch_metadata={"name": "Example", "running": running},
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_computer_use_response"
    assert payload["error"]["ambiguous"] is True
    assert [r["payload"]["tool"] for r in requests if r["path"].endswith("/request")] == [
        "launch_app",
    ]


@pytest.mark.parametrize("selector", [{"name": "Mail"}, {"bundleId": "com.apple.mail"}])
def test_sdk_name_handle_cannot_be_retargeted_by_launch_path(
    tmp_path: Path, selector: dict,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        'import { computer } from "@avibe/computer";\n'
        'export default async () => {\n'
        f'  const target = await computer.app({json.dumps(selector)});\n'
        '  return target.launch({ path: "C:\\\\Apps\\\\Example.exe" });\n'
        '};',
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_selector"
    assert [r["payload"]["tool"] for r in requests if r["path"].endswith("/request")] == [
        "list_apps",
    ]


def test_sdk_element_double_click_uses_the_dedicated_tool(tmp_path: Path) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  const effect = await window
    .element({ role: "button", label: "Send", index: 0 })
    .doubleClick();
  return effect.status;
};
""",
    )

    assert payload == {"ok": True, "result": "confirmed"}
    action_requests = [
        request
        for request in requests
        if request["payload"].get("tool") in {"click", "double_click"}
    ]
    assert [request["payload"]["tool"] for request in action_requests] == [
        "double_click",
    ]
    assert "count" not in action_requests[0]["payload"]["arguments"]


def test_sdk_window_index_uses_descending_z_order(tmp_path: Path) -> None:
    windows = [
        {
            "pid": 41,
            "window_id": 9,
            "app_name": "Mail",
            "title": "Back",
            "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
            "is_on_screen": True,
            "z_index": 1,
        },
        {
            "pid": 41,
            "window_id": 10,
            "app_name": "Mail",
            "title": "Front",
            "bounds": {"x": 10, "y": 10, "width": 800, "height": 600},
            "is_on_screen": True,
            "z_index": 5,
        },
    ]
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ role: "window", index: 0 });
  return { id: window.windowId, title: window.title };
};
""",
        windows=windows,
    )

    assert payload == {
        "ok": True,
        "result": {"id": 10, "title": "Front"},
    }


def test_sdk_window_index_refuses_unobservable_order(tmp_path: Path) -> None:
    windows = [
        {
            "pid": 41,
            "window_id": window_id,
            "app_name": "Mail",
            "title": title,
            "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
            "is_on_screen": True,
            "z_index": z_index,
        }
        for window_id, title, z_index in [(9, "One", None), (10, "Two", 5)]
    ]
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  await mail.window({ role: "window", index: 0 });
};
""",
        windows=windows,
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "window_order_unavailable"
    assert payload["error"]["step"] == "app.window"


def _qq_windows() -> list[dict]:
    """The live QQ shape: four windows titled "QQ", only one on screen."""
    return [
        {
            "pid": 41,
            "window_id": window_id,
            "app_name": "QQ",
            "title": "QQ",
            "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
            "is_on_screen": window_id == 12,
            "z_index": z_index,
        }
        for window_id, z_index in [(10, None), (11, None), (12, 3), (13, None)]
    ]


def test_sdk_window_on_screen_resolves_off_screen_title_siblings(
    tmp_path: Path,
) -> None:
    payload, _server, _requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const qq = await computer.app({ bundleId: "com.apple.mail" });
  let ambiguous;
  try {
    await qq.window({ title: "QQ" });
  } catch (error) {
    ambiguous = { name: error.name, count: error.params.count };
  }
  const visible = await qq.window({ title: "QQ", onScreen: true });
  const waited = await qq.waitFor({ title: "QQ", onScreen: true }, 0);
  const hidden = await qq.window({ title: "QQ", onScreen: false, index: 0 })
    .catch((error) => error.code);
  return { ambiguous, visible: visible.windowId, waited: waited.windowId, hidden };
};
""",
        windows=_qq_windows(),
    )

    assert payload == {
        "ok": True,
        "result": {
            "ambiguous": {"name": "Ambiguous", "count": 4},
            "visible": 12,
            "waited": 12,
            # Three off-screen siblings without a stacking order stay unordered.
            "hidden": "window_order_unavailable",
        },
    }


def test_sdk_window_id_selects_one_exact_window(tmp_path: Path) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const qq = await computer.app({ bundleId: "com.apple.mail" });
  const exact = await qq.window({ windowId: 11 });
  const missing = await qq.window({ windowId: 99 }).catch((error) => error.name);
  const mismatch = await qq
    .window({ windowId: 11, onScreen: true })
    .catch((error) => error.name);
  return { exact: [exact.windowId, exact.title], missing, mismatch };
};
""",
        windows=_qq_windows(),
    )

    assert payload == {
        "ok": True,
        "result": {
            "exact": [11, "QQ"],
            "missing": "NotFound",
            "mismatch": "NotFound",
        },
    }
    assert {
        json.dumps(request["payload"]["arguments"], sort_keys=True)
        for request in requests
        if request["payload"].get("tool") == "list_windows"
    } == {json.dumps({"pid": 41}), json.dumps({"on_screen_only": True, "pid": 41}, sort_keys=True)}


@pytest.mark.parametrize(
    ("selector", "field"),
    [
        ('{ windowId: "11" }', "windowId"),
        ("{ windowId: -1 }", "windowId"),
        ("{ windowId: 1.5 }", "windowId"),
        ('{ onScreen: "yes" }', "onScreen"),
        ("{ onScreen: 1 }", "onScreen"),
    ],
)
def test_sdk_rejects_malformed_window_identity_selectors(
    tmp_path: Path,
    selector: str,
    field: str,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        f"""
import {{ computer }} from "@avibe/computer";

export default async () => {{
  const qq = await computer.app({{ bundleId: "com.apple.mail" }});
  await qq.window({selector});
}};
""",
        windows=_qq_windows(),
    )

    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_selector"
    assert payload["error"]["params"] == {"field": field}
    assert payload["error"]["step"] == "app.window"
    assert all(request["payload"].get("tool") != "list_windows" for request in requests)


def test_runner_returns_null_and_exits_with_user_timers_still_open(
    tmp_path: Path,
) -> None:
    payload, server, _requests = _run_node_script(
        tmp_path,
        """
export default async () => {
  setInterval(() => {}, 1000);
};
""",
    )

    assert payload == {"ok": True, "result": None}
    assert server.subprocess_elapsed < 1.0  # type: ignore[attr-defined]


def test_runtime_state_retains_only_a_bounded_console_diagnostic_tail(
    tmp_path: Path,
) -> None:
    payload, server, _requests = _run_node_script(
        tmp_path,
        """
export default async () => {
  console.log("discarded-marker");
  console.log("x".repeat(128 * 1024));
  console.log("retained-tail");
};
""",
    )

    completed = server.completed  # type: ignore[attr-defined]
    state_read = computer_script_runner._read_capped_json(
        tmp_path / "artifacts" / "runtime-state.json",
        computer_script_runner._SCRIPT_RUNTIME_STATE_MAX_BYTES,
    )

    assert payload == {"ok": True, "result": None}
    assert completed.returncode == 0
    assert completed.stdout == ""
    assert completed.stderr == ""
    assert state_read.error is None
    assert isinstance(state_read.value, dict)
    diagnostics = state_read.value["diagnostics"]
    assert len(diagnostics.encode("utf-8")) <= (
        computer_script_runner._SCRIPT_DIAGNOSTIC_TAIL_BYTES
    )
    assert "discarded-marker" not in diagnostics
    assert diagnostics.endswith("retained-tail\n")
    assert {path.name for path in (tmp_path / "artifacts").iterdir()} == {
        "result.json",
        "runtime-state.json",
    }
    assert (
        tmp_path / "artifacts" / "runtime-state.json"
    ).stat().st_size <= computer_script_runner._SCRIPT_RUNTIME_STATE_MAX_BYTES


def test_continuous_console_logs_leave_no_capture_files_after_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    temp_root = tmp_path / "runner-temp"
    temp_root.mkdir()
    real_mkdtemp = tempfile.mkdtemp
    created_directories: list[Path] = []

    def tracked_mkdtemp(*args, **kwargs):
        kwargs["dir"] = temp_root
        created = Path(real_mkdtemp(*args, **kwargs))
        created_directories.append(created)
        return str(created)

    monkeypatch.setattr(computer_script_runner.tempfile, "mkdtemp", tracked_mkdtemp)

    error, _requests, elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        """
export default function () {
  while (true) {
    console.log("x".repeat(4096));
  }
};
""",
        ready_when=lambda state, _requests: (
            len(state.get("diagnostics", "").encode("utf-8"))
            >= computer_script_runner._SCRIPT_DIAGNOSTIC_TAIL_BYTES
        ),
    )

    diagnostics = error.details["params"]["diagnostics"]
    assert len(diagnostics.encode("utf-8")) <= (
        computer_script_runner._SCRIPT_DIAGNOSTIC_TAIL_BYTES
    )
    assert elapsed < 1.0
    assert created_directories
    assert all(not path.exists() for path in created_directories)
    assert list(temp_root.iterdir()) == []


def test_python_runner_rejects_an_oversized_result_with_canonical_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    error, requests, elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        f"""
export default async () => "x".repeat(
  {computer_script_runner._SCRIPT_RESULT_MAX_BYTES}
);
""",
        timeout_seconds=5,
    )

    assert error.details == {
        "name": "ControllerError",
        "code": "computer_script_protocol_error",
        "message": "The script result exceeded the protocol size limit.",
        "params": {
            "limit_bytes": computer_script_runner._SCRIPT_RESULT_MAX_BYTES,
        },
        "step": "script",
        "last_completed_step": None,
        "screenshot_path": None,
        "ambiguous": True,
    }
    assert [
        request
        for request in requests
        if request["path"].endswith("/request")
    ] == []
    assert elapsed < 2


def test_python_deadline_is_not_held_by_a_detached_descendant_stdout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    temp_root = tmp_path / "runner-temp"
    temp_root.mkdir()
    real_mkdtemp = tempfile.mkdtemp
    created_directories: list[Path] = []

    def tracked_mkdtemp(*args, **kwargs):
        kwargs["dir"] = temp_root
        created = Path(real_mkdtemp(*args, **kwargs))
        created_directories.append(created)
        return str(created)

    monkeypatch.setattr(computer_script_runner.tempfile, "mkdtemp", tracked_mkdtemp)

    error, requests, elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        """
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";

export default async ({ ready }) => {
  const child = spawn(
    process.execPath,
    [
      "-e",
      "const end=Date.now()+750; const chunk='x'.repeat(8192); " +
        "while(Date.now()<end){process.stdout.write(chunk)}",
    ],
    { detached: true, stdio: ["ignore", "inherit", "inherit"] },
  );
  child.unref();
  writeFileSync(ready, "descendant spawned");
  await new Promise(() => {});
};
""",
        ready_when=lambda _state, _requests: (tmp_path / "script-ready").is_file(),
    )

    assert error.details == {
        "name": "Timeout",
        "code": "script_timeout",
        "message": "The script deadline expired.",
        "params": {},
        "step": "script",
        "last_completed_step": None,
        "screenshot_path": None,
        "ambiguous": True,
    }
    assert requests == []
    assert elapsed < 1.0
    assert created_directories
    assert all(not path.exists() for path in created_directories)
    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize("await_readiness", [False, True], ids=["total-startup-deadline", "readiness-fails-closed"])
def test_python_deadline_bounds_a_child_that_never_initializes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, await_readiness: bool,
) -> None:
    """Startup is inside the real 250ms budget; a running-state fixture cannot silently skip readiness.

    The other deadline cases require state the child has already produced. A
    launcher that never imports the SDK separates this startup contract from
    their running-state/cleanup contracts, without depending on machine speed.
    """
    launcher = tmp_path / "blocked-launcher.mjs"
    launcher.write_text("while (true) {}\n", encoding="utf-8")
    real_popen = subprocess.Popen
    children = []

    def blocked_popen(command, *args, **kwargs):
        process = real_popen([command[0], str(launcher)], *args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(computer_script_runner.subprocess, "Popen", blocked_popen)

    def run():
        return _run_python_deadline_script(
            monkeypatch, tmp_path, "export default () => null;\n",
            timeout_seconds=0.25,
            ready_when=(lambda state, _requests: bool(state.get("diagnostics"))) if await_readiness else None,
            readiness_timeout=0.25,
        )

    if await_readiness:
        with pytest.raises(pytest.fail.Exception, match="readiness watchdog"):
            run()
    else:
        error, requests, elapsed = run()
        assert error.details == {
            "name": "Timeout",
            "code": "script_timeout",
            "message": "The script deadline expired.",
            "params": {"runtime_state_error": "missing"},
            "step": "script",
            "last_completed_step": None,
            "screenshot_path": None,
            "ambiguous": True,
        }
        assert requests == []
        assert elapsed < 1.0
    assert len(children) == 1
    assert children[0].poll() is not None


@pytest.mark.parametrize(
    ("source", "response_delay_by_tool", "expected_step", "expected_tool"),
    [
        (
            """
import { writeFileSync } from "node:fs";
export default function ({ ready }) {
  writeFileSync(ready, "busy loop entered");
  while (true) {}
};
""",
            None,
            "script",
            None,
        ),
        (
            """
import { writeFileSync } from "node:fs";
export default async ({ ready }) => {
  writeFileSync(ready, "unresolved Promise entered");
  await new Promise(() => {});
};
""",
            None,
            "script",
            None,
        ),
        (
            """
import { computer } from "@avibe/computer";

export default async () => {
  await computer.clipboard.write("deadline fixture");
};
""",
            {"clipboard_write": 1.5},
            "computer.clipboard.write",
            "clipboard_write",
        ),
    ],
)
def test_python_deadline_preserves_running_script_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
    response_delay_by_tool: dict[str, float] | None,
    expected_step: str,
    expected_tool: str | None,
) -> None:
    error, requests, elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        source,
        response_delay_by_tool=response_delay_by_tool,
        ready_when=lambda _state, requests: (
            any(request["payload"].get("tool") == expected_tool for request in requests)
            if expected_tool is not None else (tmp_path / "script-ready").is_file()
        ),
    )

    assert error.details == {
        "name": "Timeout",
        "code": "script_timeout",
        "message": "The script deadline expired.",
        "params": {},
        "step": expected_step,
        "last_completed_step": None,
        "screenshot_path": None,
        "ambiguous": True,
    }
    tools = [
        request["payload"].get("tool")
        for request in requests
        if request["path"].endswith("/request")
    ]
    if expected_tool is None:
        assert tools == []
    else:
        assert expected_tool in tools
    assert elapsed < 1.0


def test_python_total_deadline_preserves_the_last_screenshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    error, requests, _elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window.observe();
  await window.element({ role: "button", label: "Send", index: 0 }).click();
};
""",
        response_delay_by_tool={"click": 2.0},
        timeout_seconds=0.75,
        ready_when=lambda state, requests: (
            bool(state.get("screenshot_path"))
            and any(request["payload"].get("tool") == "click" for request in requests)
        ),
    )

    screenshot_path = error.details["screenshot_path"]
    assert isinstance(screenshot_path, str)
    screenshot = Path(screenshot_path)
    try:
        assert screenshot.read_bytes() == b"png-fixture"
        assert error.details["step"] == "element.click"
        assert error.details["last_completed_step"] == "window.observe"
        assert error.details["ambiguous"] is True
        assert any(
            request["payload"].get("tool") == "click"
            for request in requests
            if request["path"].endswith("/request")
        )
    finally:
        shutil.rmtree(screenshot.parent, ignore_errors=True)


@pytest.mark.parametrize(
    ("termination", "expected_reason"),
    [
        ('process.kill(process.pid, "SIGKILL");', "missing"),
        (
            'fs.writeFileSync(process.env.AVIBE_COMPUTER_RESULT_PATH, "{bad"); '
            "process.exit(7);",
            "invalid_json",
        ),
        (
            "fs.rmSync(process.env.AVIBE_COMPUTER_RESULT_PATH, { force: true }); "
            "process.exit(8);",
            "missing",
        ),
    ],
)
def test_finalize_recovers_step_and_screenshot_from_runtime_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    termination: str,
    expected_reason: str,
) -> None:
    error, _requests, _elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        f"""
import fs from "node:fs";
import {{ computer }} from "@avibe/computer";

export default async () => {{
  const mail = await computer.app({{ bundleId: "com.apple.mail" }});
  const window = await mail.window({{ labelContains: "New Message" }});
  await window.observe();
  {termination}
}};
""",
        timeout_seconds=5,
    )

    assert error.details["code"] == "computer_script_protocol_error"
    assert error.details["step"] == "script"
    assert error.details["last_completed_step"] == "window.observe"
    assert error.details["params"]["reason"] == expected_reason
    screenshot_path = error.details["screenshot_path"]
    assert isinstance(screenshot_path, str)
    screenshot = Path(screenshot_path)
    try:
        assert screenshot.read_bytes() == b"png-fixture"
        assert list(screenshot.parent.iterdir()) == [screenshot]
    finally:
        shutil.rmtree(screenshot.parent, ignore_errors=True)


def test_python_failure_retains_only_the_referenced_screenshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    error, _requests, _elapsed = _run_python_deadline_script(
        monkeypatch,
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window.observe();
  await window.observe();
  await window.element({ role: "button", label: "Missing" }).click();
};
""",
        timeout_seconds=5,
    )

    screenshot_path = error.details["screenshot_path"]
    assert isinstance(screenshot_path, str)
    screenshot = Path(screenshot_path)
    try:
        assert screenshot.read_bytes() == b"png-fixture"
        assert list(screenshot.parent.iterdir()) == [screenshot]
    finally:
        shutil.rmtree(screenshot.parent, ignore_errors=True)


def test_failure_artifact_retention_is_bounded(tmp_path: Path) -> None:
    retained: list[Path] = []
    for index in range(computer_script_runner._MAX_RETAINED_ARTIFACT_RUNS + 3):
        directory = (
            tmp_path
            / f"{computer_script_runner._ARTIFACT_DIRECTORY_PREFIX}{index:02d}"
        )
        directory.mkdir()
        (directory / "failure.png").write_bytes(b"png")
        os.utime(directory, (index + 1, index + 1))
        retained.append(directory)

    computer_script_runner._prune_retained_artifact_runs(tmp_path)

    survivors = [directory for directory in retained if directory.exists()]
    assert len(survivors) == computer_script_runner._MAX_RETAINED_ARTIFACT_RUNS
    assert survivors == retained[-computer_script_runner._MAX_RETAINED_ARTIFACT_RUNS :]


@pytest.mark.parametrize(
    ("source", "delayed_tool", "expected_step"),
    [
        (
            """
import { computer } from "@avibe/computer";

export default async () => {
  await computer.waitFor(
    { bundleId: "com.apple.mail" },
    { timeout: 100 },
  );
  return {};
};
""",
            "list_apps",
            "computer.waitFor",
        ),
        (
            """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ labelContains: "New Message" });
  await window
    .expect({ role: "textfield", label: "Subject" })
    .toHaveValue("Quarterly report", { timeout: 100 });
  return {};
};
""",
            "get_window_state",
            "expect.toHaveValue",
        ),
    ],
)
def test_sdk_local_timeout_aborts_an_in_flight_controller_request(
    tmp_path: Path,
    source: str,
    delayed_tool: str,
    expected_step: str,
) -> None:
    payload, server, requests = _run_node_script(
        tmp_path,
        source,
        response_delay_by_tool={delayed_tool: 1.5},
    )

    assert payload["ok"] is False
    assert payload["error"]["name"] == "Timeout"
    assert payload["error"]["code"] == "timeout"
    assert payload["error"]["step"] == expected_step
    assert payload["error"]["ambiguous"] is True
    assert server.subprocess_elapsed < 1.0  # type: ignore[attr-defined]
    assert all(
        request["payload"].get("tool") != "click"
        for request in requests
        if request["path"].endswith("/request")
    )


def test_script_arguments_keep_strings_and_load_utf8_files(tmp_path: Path) -> None:
    source = tmp_path / "body.txt"
    source.write_text("hello\n世界\n", encoding="utf-8")
    assert parse_script_arguments(
        [" count =01", f"body=@{source}", "json={\"x\":1}"]
    ) == {
        "count": "01",
        "body": "hello\n世界\n",
        "json": '{"x":1}',
    }


def test_script_arguments_reject_duplicate_names() -> None:
    with pytest.raises(ComputerScriptRunnerError) as exc_info:
        parse_script_arguments(["name=first", "name=second"])
    assert exc_info.value.code == "duplicate_computer_script_argument"


def test_python_runner_uses_one_deadline_for_open_node_and_close(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    script = tmp_path / "script.mjs"
    script.write_text("export default async () => ({ ok: true });", encoding="utf-8")
    endpoint = object()
    captured: dict[str, object] = {}
    ticks = iter([100.0, 102.0, 105.0, 106.0])

    monkeypatch.setattr(
        computer_script_runner,
        "private_desktop_node_bin",
        lambda: Path("/private/node"),
    )
    monkeypatch.setattr(
        computer_script_runner,
        "resolve_computer_script_endpoint",
        lambda: endpoint,
    )

    def open_connection(**kwargs):
        captured["open"] = kwargs
        return {
            "body": {
                "ok": True,
                "connection_token": "token",
            }
        }

    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_open_sync",
        open_connection,
    )
    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_endpoint_payload",
        lambda value: {"endpoint": value is endpoint},
    )

    def run_node(node, runner, request, timeout_seconds):
        captured["node"] = node
        captured["runner"] = runner
        captured["request"] = request
        captured["timeout_seconds"] = timeout_seconds
        Path(request["result_path"]).write_text(
            '{"ok":true,"result":{"done":true}}',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(
            args=[str(node), str(runner)],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(computer_script_runner, "_run_node_process", run_node)
    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_close_sync",
        lambda **kwargs: captured.update(close=kwargs),
    )
    monkeypatch.setattr(computer_script_runner.time, "monotonic", lambda: next(ticks))

    assert computer_script_runner.run_computer_script(
        caller_session_id="ses-script",
        script_file=str(script),
        arg_values=[],
        timeout_seconds=20,
    ) == {"done": True}

    assert captured["open"] == {
        "endpoint": endpoint,
        "caller_session_id": "ses-script",
        "timeout_seconds": 20,
        "request_timeout": 10.0,
    }
    assert captured["timeout_seconds"] == 15.0
    request = captured["request"]
    assert isinstance(request, dict)
    assert "timeout_ms" not in request
    assert "deadline_unix_ms" not in request
    assert request["runtime_state_path"].endswith("/runtime-state.json")
    assert request["result_path"].endswith("/result.json")
    assert captured["close"] == {
        "endpoint": endpoint,
        "connection_token": "token",
        "timeout": 1.0,
    }


@pytest.mark.parametrize(
    ("code", "key"),
    [
        ("active_turn_required", "computer.cli.error.missingCallerTurn"),
        ("session_archived", "computer.cli.error.sessionArchived"),
        ("other_rejection", "computer.cli.error.scriptOpenRejected"),
    ],
)
def test_python_runner_localizes_known_open_rejections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    code: str,
    key: str,
) -> None:
    script = tmp_path / "script.mjs"
    script.write_text("export default async () => null;", encoding="utf-8")
    monkeypatch.setattr(
        computer_script_runner,
        "private_desktop_node_bin",
        lambda: Path("/private/node"),
    )
    monkeypatch.setattr(
        computer_script_runner,
        "resolve_computer_script_endpoint",
        lambda: object(),
    )
    monkeypatch.setattr(
        computer_script_runner,
        "computer_script_open_sync",
        lambda **_kwargs: {"body": {"ok": False, "error": code}},
    )

    with pytest.raises(ComputerScriptRunnerError) as exc_info:
        computer_script_runner.run_computer_script(
            caller_session_id="ses-script",
            script_file=str(script),
            arg_values=[],
        )

    assert exc_info.value.code == code
    assert exc_info.value.key == key
    assert exc_info.value.params == (
        {"code": code} if code == "other_rejection" else {}
    )


def test_python_runner_formats_integral_timeout_without_decimal() -> None:
    assert computer_script_runner._display_seconds(300.0) == 300
    assert computer_script_runner._display_seconds(0.25) == 0.25


def test_python_runner_uses_the_verified_controller_endpoint_for_open_and_close() -> None:
    with tempfile.TemporaryDirectory(prefix="avibe-script-uds-", dir="/tmp") as directory:
        socket_path = Path(directory) / "dispatch.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(socket_path))
        listener.listen(1)
        socket_path.chmod(0o600)
        captured: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            captured.append((request.url.path, payload))
            if request.url.path.endswith("/open"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "connection_token": "token",
                        "session_id": "ses-script",
                        "timeout_ms": 30000,
                    },
                )
            return httpx.Response(200, json={"ok": True, "closed": True})

        try:
            with patch(
                "vibe.internal_client.httpx.HTTPTransport",
                return_value=httpx.MockTransport(handler),
            ):
                endpoint = resolve_computer_script_endpoint(socket_path)
                opened = computer_script_open_sync(
                    endpoint=endpoint,
                    caller_session_id="ses-script",
                    timeout_seconds=30,
                )
                closed = computer_script_close_sync(
                    endpoint=endpoint,
                    connection_token="token",
                )
        finally:
            listener.close()

    assert computer_script_endpoint_payload(endpoint) == {
        "transport": "unix",
        "socket_path": str(socket_path),
    }
    assert opened["body"]["connection_token"] == "token"
    assert closed["body"]["closed"] is True
    assert captured == [
        (
            "/internal/computer-script/open",
            {"caller_session_id": "ses-script", "timeout_seconds": 30},
        ),
        (
            "/internal/computer-script/close",
            {"connection_token": "token"},
        ),
    ]


def _tool_requests(requests: list[dict]) -> list[tuple[str, dict]]:
    return [
        (request["payload"]["tool"], request["payload"]["arguments"])
        for request in requests
        if request["path"].endswith("/request")
    ]


@pytest.mark.parametrize("already_observed", [False, True])
def test_sdk_invoke_menu_uses_one_fixed_window_command(tmp_path, already_observed):
    """Menu dispatch uses the real handle transport, never element retries."""
    payload, _server, requests = _run_node_script(tmp_path, """
import { computer } from "@avibe/computer";
export default async () => {
  const app = await computer.app({ bundleId: "com.apple.mail" });
  const window = await app.window({ title: "New Message" });
""" + ("  await window.observe();\n" if already_observed else "") + """
  const result = await window.invokeMenu(["File", "Save…"]);
  return result.status;
};
""")
    assert payload == {"ok": True, "result": "unverifiable"}
    assert _tool_requests(requests) == [
        ("list_apps", {}),
        ("list_windows", {"pid": 41}),
        ("get_window_state", {"pid": 41, "window_id": 9}),
        ("invoke_menu", {"pid": 41, "window_id": 9, "path": ["File", "Save…"]}),
    ]
    invocation = next(r["payload"] for r in requests if r["payload"].get("tool") == "invoke_menu")
    assert invocation["descriptor"] == {
        "kind": "window", "pid": 41, "window_id": 9,
        "app": {"kind": "app", "pid": 41, "bundle_id": "com.apple.mail", "name": None},
    }


@pytest.mark.parametrize("code", [
    "menu_path_unavailable", "system_menu_unsupported", "menu_source_unproven",
    "menu_context_changed", "observe_first", "stale_element_token", "unknown_tool",
])
@pytest.mark.parametrize("dispatched", [None, False])
def test_sdk_invoke_menu_error_preserves_evidence_without_replay(tmp_path, code, dispatched):
    """Folded driver errors retain uncertainty even after navigation began."""
    attempts = 0 if dispatched is False else 1
    diagnostics = {
        "reason": "native_action_failed",
        "failing_depth": 1,
        "available_titles": ["Open…", "Save…"],
        "list_complete": False,
        "native_error": "AX error -25200",
    }
    envelope = {
        "refusal": {"code": code, "message": "native menu path failed"},
        "diagnostics": diagnostics,
        "execution": {
            "preparation_attempts": attempts, "navigation_attempts": attempts, "navigation_accepted": attempts,
            "final_command_attempts": attempts, "final_command_accepted": 0,
        },
        "restoration": {
            "prior_pid": 50, "prior_window_id": 12,
            "exact_window_attempted": dispatched is None, "exact_window_ready": False,
            "exact_window_error": "AX restore failed" if attempts else None,
            "app_activation_attempted": dispatched is None, "app_activation_accepted": False,
            "app_activation_error": None,
        },
        "status": "refused" if dispatched is False else "unconfirmed",
    }
    if dispatched is False:
        envelope["dispatched"] = False
    payload, _server, requests = _run_node_script(tmp_path, """
import { computer } from "@avibe/computer";
export default async () => {
  const app = await computer.app({ bundleId: "com.apple.mail" });
  const window = await app.window({ title: "New Message" });
  try {
    await window.invokeMenu(["File", "Missing"]);
  } catch (error) {
    return { code: error.code, params: error.params, ambiguous: error.ambiguous };
  }
  throw new Error("Expected refusal");
};
""", driver_refusal=envelope)
    result = payload["result"]
    assert result["code"] == code
    assert result["params"]["diagnostics"] == diagnostics
    assert result["params"]["execution"] == envelope["execution"]
    assert result["params"]["restoration"] == envelope["restoration"]
    assert result["params"]["status"] == envelope["status"]
    assert "effect" not in result["params"]
    assert result["ambiguous"] is (dispatched is None)
    assert [tool for tool, _ in _tool_requests(requests)] == [
        "list_apps", "list_windows", "get_window_state", "invoke_menu",
    ]


def test_sdk_element_resolution_reads_the_tree_without_a_screenshot(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.element({ role: "button", label: "Send", index: 0 }).doubleClick();
  await window.expect({ role: "textbox", label: "Subject" }).toExist();
  await window.observe();
};
""",
    )

    assert payload == {"ok": True, "result": None}
    observations = [
        arguments
        for tool, arguments in _tool_requests(requests)
        if tool == "get_window_state"
    ]
    assert len(observations) == 3
    # Element resolution (the action and the expectation) skips the capture.
    assert [arguments.get("include_screenshot") for arguments in observations[:2]] == [
        False,
        False,
    ]
    # An explicit observation keeps the driver default, which includes it.
    assert "include_screenshot" not in observations[2]


def test_sdk_pixel_window_input_after_element_resolution_recaptures(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.element({ role: "button", label: "Send", index: 0 }).doubleClick();
  await window.press("Return");
  await window.drag({ from_x: 10, from_y: 20, to_x: 30, to_y: 40 });
  await window.drag({ from_x: 11, from_y: 21, to_x: 31, to_y: 41 });
};
""",
    )

    assert payload == {"ok": True, "result": None}
    sequence = [
        (tool, arguments.get("include_screenshot"))
        for tool, arguments in _tool_requests(requests)
        if tool in {"get_window_state", "double_click", "press_key", "drag"}
    ]
    assert sequence == [
        # Resolution leaves a tree-only snapshot ...
        ("get_window_state", False),
        ("double_click", None),
        # ... which keyboard input can use as it is ...
        ("press_key", None),
        # ... while pixel input first recaptures once, then reuses it.
        ("get_window_state", None),
        ("drag", None),
        ("drag", None),
    ]


def test_sdk_tree_only_requested_capture_recaptures_before_pixel_input(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.observe({ include_screenshot: true });
  await window.drag({ from_x: 10, from_y: 20, to_x: 30, to_y: 40 });
};
""",
        observation_screenshot_modes=["tree", "image"],
    )

    assert payload == {"ok": True, "result": None}
    assert [tool for tool, _arguments in _tool_requests(requests) if tool in {"get_window_state", "drag"}] == [
        "get_window_state",
        "get_window_state",
        "drag",
    ]


def test_sdk_invalid_screenshot_frame_is_not_reused_for_pixel_input(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.observe({ include_screenshot: true });
  await window.drag({ from_x: 10, from_y: 20, to_x: 30, to_y: 40 });
};
""",
        observation_screenshot_modes=["invalid", "image"],
    )

    assert payload == {"ok": True, "result": None}
    sequence = [
        (tool, arguments.get("include_screenshot"))
        for tool, arguments in _tool_requests(requests)
        if tool in {"get_window_state", "drag"}
    ]
    assert sequence == [
        ("get_window_state", True),
        ("get_window_state", None),
        ("drag", None),
    ]


@pytest.mark.parametrize("observation_mode", ["tree", "invalid"])
def test_sdk_missing_screenshots_retry_once_per_pixel_action_and_stay_bounded(
    tmp_path: Path,
    observation_mode: str,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.observe({ include_screenshot: true });
  const errors = [];
  for (const x of [10, 11]) {
    try {
      await window.drag({ from_x: x, from_y: 20, to_x: 30, to_y: 40 });
    } catch (error) {
      errors.push(error.code);
    }
  }
  return { errors };
};
""",
        observation_screenshot_modes=[observation_mode] * 3,
    )

    assert payload == {
        "ok": True,
        "result": {"errors": ["screenshot_context_missing", "screenshot_context_missing"]},
    }
    sequence = [tool for tool, _arguments in _tool_requests(requests) if tool in {"get_window_state", "drag"}]
    assert sequence == [
        "get_window_state",
        "get_window_state",
        "drag",
        "get_window_state",
        "drag",
    ]


def test_sdk_file_screenshot_output_is_reused_for_pixel_input(
    tmp_path: Path,
) -> None:
    payload, _server, requests = _run_node_script(
        tmp_path,
        """
import { computer } from "@avibe/computer";

export default async () => {
  const mail = await computer.app({ bundleId: "com.apple.mail" });
  const window = await mail.window({ label: "New Message" });
  await window.observe({ screenshot_out_file: "/tmp/fixture-window.png" });
  await window.drag({ from_x: 10, from_y: 20, to_x: 30, to_y: 40 });
  await window.drag({ from_x: 11, from_y: 21, to_x: 31, to_y: 41 });
};
""",
        observation_screenshot_modes=["file"],
    )

    assert payload == {"ok": True, "result": None}
    sequence = [tool for tool, _arguments in _tool_requests(requests) if tool in {"get_window_state", "drag"}]
    assert sequence == ["get_window_state", "drag", "drag"]


@pytest.mark.parametrize("method", ["window", "waitFor"])
def test_sdk_missing_window_asks_only_once_for_passive_evidence(tmp_path, method):
    blocker = {"kind": "app_dialog", "owner": "Fixture", "next_action": "human_action_required"}
    payload, _server, requests = _run_node_script(tmp_path, f'''
import {{ computer }} from "@avibe/computer";
export default async () => {{
  const app = await computer.app({{ bundleId: "com.apple.mail" }});
  try {{ await app.{method}({{title: "Nonexistent"}}, {{timeout: 0}}); }}
  catch (error) {{ return {{code: error.code, evidence: error.params.blocked_by_dialog}}; }}
  throw new Error("Expected lookup failure");
}};
''', window_lookup_blocker=blocker)
    assert payload["result"]["evidence"] == blocker
    assert payload["result"]["code"] in {"not_found", "timeout"}
    lookups = [args for tool, args in _tool_requests(requests) if tool == "list_windows"]
    assert len(lookups) == 2
    assert lookups[0].get("on_screen_only") is None
    assert lookups[1]["on_screen_only"] is True


@pytest.mark.parametrize("kind", ["credential", "system_privacy", "unknown", "app_dialog"])
def test_sdk_positive_dialog_observation_stops_input(tmp_path, kind):
    blocker = {"kind": kind, "owner": "Fixture", "next_action": "human_action_required"}
    payload, _server, requests = _run_node_script(tmp_path, '''
import { computer } from "@avibe/computer";
export default async () => {
  const app = await computer.app({ bundleId: "com.apple.mail" });
  const win = await app.window({title: "New Message"});
  const observation = await win.observe({include_screenshot: false});
  const codes = [];
  for (const action of [() => win.press("Return"), () => win.click({x: 4, y: 9}),
                        () => win.element({role: "button"}).click(), () => win.activate()]) {
    try { await action(); }
    catch (error) { codes.push(error.code); }
  }
  return {observation: observation.blocked_by_dialog, codes};
};
''', observation_blocker=blocker)
    assert payload["result"] == {"observation": blocker, "codes": ["blocked_by_dialog"] * 4}
    tools = [tool for tool, _args in _tool_requests(requests)]
    assert set(tools).isdisjoint({"press_key", "click", "bring_to_front"})
    assert tools.count("get_window_state") == 1


@pytest.mark.parametrize("lookup", ["waitFor", "expect"])
def test_sdk_explicit_read_only_element_lookup_refreshes_blocked_snapshot(tmp_path, lookup):
    blocker = {"kind": "app_dialog", "owner": "Fixture", "next_action": "human_action_required"}
    expression = "await win.waitFor(selector, 0);" if lookup == "waitFor" else "await win.expect(selector).toExist(0);"
    payload, _server, requests = _run_node_script(tmp_path, f'''
import {{ computer }} from "@avibe/computer";
export default async () => {{
  const app = await computer.app({{ bundleId: "com.apple.mail" }});
  const win = await app.window({{title: "New Message"}});
  const selector = {{role: "button", label: "Send", index: 0}};
  const observation = await win.observe({{include_screenshot: false}});
  {expression}
  return observation.blocked_by_dialog;
}};
''', observation_blocker=blocker, observation_blocker_once=True)
    assert payload["result"] == blocker
    tools = [tool for tool, _args in _tool_requests(requests)]
    assert tools == ["list_apps", "list_windows", "get_window_state", "get_window_state"]


@pytest.mark.parametrize("nested", [False, True])
def test_ownership_refusal_reaches_sdk_without_replay(tmp_path, nested):
    """CU-TRANSPORT-01: real folding -> HTTP -> SDK retains evidence and guidance."""
    code = "app_dialog_unresolved"
    refusal = {
        "code": code, "reason": "ownership proof unavailable",
        "diagnostics": {"ax_windows": {"status": "empty", "count": 0}},
    }
    envelope = {"effect": "refused", "pid": 41, "window_id": 9, "dispatched": False}
    envelope.update({"refusal": refusal} if nested else refusal)
    payload, _server, requests = _run_node_script(tmp_path, '''
import { computer } from "@avibe/computer";
export default async () => {
  const app = await computer.app({ bundleId: "com.apple.mail" });
  const window = await app.window({ labelContains: "New Message" });
  try {
    await window.element({ role: "button", label: "Send", index: 0 }).click();
  } catch (error) {
    return { code: error.code, message: error.message, params: error.params,
             ambiguous: error.ambiguous };
  }
  throw new Error("Expected refusal");
};
''', driver_refusal=envelope)
    result = payload["result"]
    assert result["code"] == code
    assert result["message"] == (
        "Computer Use cannot confirm why this window is unavailable or whether input would reach it. Check the window manually, then observe it again."
    )
    evidence = result["params"]["refusal"] if nested else result["params"]
    for key in ("reason", "diagnostics"):
        assert evidence[key] == refusal[key]
    assert result["params"]["driver_detail"] == refusal["reason"]
    assert result["params"]["effect"] == envelope["effect"]
    assert result["ambiguous"] is False
    assert [r["payload"]["tool"] for r in requests
            if r["payload"].get("tool") == "click"] == ["click"]


@pytest.mark.parametrize("selector", [
    {"bundleId": "com.apple.dock"}, {"value": "com.apple.dock"},
])
@pytest.mark.parametrize("method", ["app", "waitFor"])
@pytest.mark.parametrize("listed", [False, True])
def test_dock_selector_is_actionable_without_driver_calls(tmp_path, selector, method, listed):
    apps = [{"pid": 99, "bundle_id": "com.apple.dock", "name": "Dock", "running": True}]
    payload, _server, requests = _run_node_script(tmp_path, f'''
import {{ computer }} from "@avibe/computer";
export default async () => {{
  try {{
    await computer.{method}({json.dumps(selector)}, {{ timeoutMs: 1 }});
  }} catch (error) {{
    return {{ code: error.code, message: error.message, ambiguous: error.ambiguous }};
  }}
  throw new Error("Expected Dock refusal");
}};
''', apps=apps if listed else [])
    assert payload["result"] == {
        "code": "dock_unsupported",
        "message": "Computer Use cannot control the Dock. To remove an icon, drag it out of the Dock manually.",
        "ambiguous": False,
    }
    assert not [r for r in requests if r["path"].endswith("/request")]


@pytest.mark.parametrize("selector", [
    {"bundleId": "com.apple.dock.other"}, {"name": "Dock"},
])
def test_non_dock_bundle_selectors_keep_not_found(tmp_path, selector):
    payload, _server, _requests = _run_node_script(tmp_path, f'''
import {{ computer }} from "@avibe/computer";
export default async () => {{
  try {{ await computer.app({json.dumps(selector)}); }}
  catch (error) {{ return error.code; }}
}};
''', apps=[])
    assert payload["result"] == "not_found"
