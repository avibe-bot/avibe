"""Real Node SDK, script admission, and Controller with a synthetic Mac driver."""

from __future__ import annotations

import asyncio
from collections import deque
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from core import computer_script_interactions as interactions, computer_server
from core.computer_use import ComputerUseStatus
from tests.test_computer_js_kernel import NODE, SESSION, _harness
from tests.test_computer_server import _state, _WindowHandleUpstream


pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required")
_TARGET = {"pid": 41, "window_id": 9}
_BLOCKER = {"pid": 71, "window_id": 14, "space_id": 3}
_JS = """
const app = await computer.app({ bundleId: "com.apple.mail" });
const win = await app.window({ windowId: 9 });
await win.element({ label: "Open folder" }).click();
const blocked = await win.observe();
await win.observe();
if (!blocked.blocked_by_dialog) throw new Error("missing evidence");
const readback = await win.waitForDialog(async ({ elements }) => {
  await Promise.resolve();
  if (elements.some((row) => Object.hasOwn(row, "element_token"))) throw new Error("premature token");
  if (elements.some((row) => row.label === "Access denied")) return "denied";
  return elements.some((row) => row.label === "文件夹" ) ? "ready" : "unknown";
});
await win.element({ label: "文件夹" }).click();
readback.elements
"""


class _DialogDriver(_WindowHandleUpstream):
    def __init__(self, kind, readback, polls, *, legacy=False, crop=None):
        super().__init__()
        self.kind = kind
        self.readback = readback
        self.polls = deque(polls)
        self.dialog_open = False
        self.finished = False
        self.probe_started = asyncio.Event()
        self.legacy = legacy
        self.crop = crop

    def blocker(self):
        evidence = {
            "owner": "Mail" if self.kind == "app_dialog" else self.kind,
            "kind": self.kind,
            "title": None,
            "buttons": None,
            "screenshot": self.crop,
            "next_action": "human_action_required",
        }
        if not self.legacy:
            evidence["identity"] = _BLOCKER
        return evidence

    async def request(self, method, payload):
        args = payload["arguments"]
        name = payload["name"]
        own = name in ("get_window_state", "click")
        if not own:
            return await super().request(method, payload)
        self.calls.append((method, payload))
        assert all(args[key] == value for key, value in _TARGET.items())
        if name == "click":
            if self.dialog_open:
                return {"result": {"isError": True, "structuredContent": {
                    "code": "app_dialog_unresolved", "dispatched": False,
                    "blocked_by_dialog": self.blocker(),
                }}}
            element = args["element_token"]
            assert element == ("fresh-2" if self.finished else "before-1")
            if not self.finished:
                self.dialog_open = True
            structured = {"effect": "confirmed" if self.finished else "unverifiable"}
        elif args.get("query", "").startswith("avibe:dialog-probe:v1:"):
            assert not self.legacy
            assert json.loads(args["query"].removeprefix("avibe:dialog-probe:v1:")) == _BLOCKER
            assert args["include_screenshot"] is False
            assert args["include_accessibility_tree"] is False
            self.probe_started.set()
            event = self.polls.popleft() if self.polls else "inconclusive"
            if event == "user_closed":
                self.dialog_open = False
                event = "clear"
            if event == "exit":
                self.alive = False
                return {"result": {"isError": True, "structuredContent": {
                    "code": "upstream_unavailable", "dispatched": False,
                }}}
            if event == "revoked":
                return {"result": {"isError": True, "structuredContent": {
                    "code": "computer_use_unavailable", "dispatched": False,
                }}}
            structured = {"dialog_check": event}
        elif self.dialog_open:
            structured = {
                **_TARGET,
                "elements": [],
                "observation_only": True,
                "blocked_by_dialog": self.blocker(),
            }
        else:
            if self.probe_started.is_set():
                self.finished = True
                assert args["include_screenshot"] is False
            structured = {
                **_TARGET,
                "elements": [{
                    "role": "AXButton",
                    "label": self.readback if self.finished else "Open folder",
                    "element_token": "fresh-2" if self.finished else "before-1",
                }],
            }
        return {"result": {"structuredContent": structured, "content": []}}


def _server(tmp_path, driver):
    state_path, state = _state(tmp_path)
    return computer_server.ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=driver),
    )


@pytest.mark.parametrize(
    ("kind", "readback", "mode", "error"),
    [
        ("system_privacy", "文件夹", "dismissed", None),
        ("credential", "文件夹", "dismissed", None),
        ("app_dialog", "文件夹", "dismissed", None),
        ("unknown", "文件夹", "dismissed", None),
        ("system_privacy", "Access denied", "dismissed", "dialog_readback_denied"),
        ("system_privacy", "Empty", "dismissed", "dialog_readback_unavailable"),
        ("unknown", "文件夹", "old", "dialog_probe_unavailable"),
        ("system_privacy", "文件夹", "timeout", "dialog_wait_timeout"),
        ("credential", "文件夹", "exit", "upstream_unavailable"),
        ("system_privacy", "文件夹", "revoked", "computer_use_unavailable"),
        ("app_dialog", "文件夹", "stop", "script_turn_ended"),
    ],
)
def test_waits_for_manual_dialog_dismissal_and_never_replays_input(
    tmp_path, monkeypatch, kind, readback, mode, error
):
    async def scenario():
        # Transient clear readings are interrupted by a replacement blocker and
        # inconclusive desktop evidence. Only two uninterrupted final clears
        # may produce an ordinary observation.
        polls = ["clear", "blocked", "clear", "inconclusive", "user_closed", "clear"]
        driver = _DialogDriver(kind, readback, polls if mode == "dismissed" else [], legacy=mode == "old")
        if mode in ("exit", "revoked"):
            driver.polls.append(mode)
        server = _server(tmp_path, driver)
        deliver = AsyncMock(side_effect=["notice", "continued"])
        interval = []
        offset = 0.0
        loop = asyncio.get_running_loop()
        real_clock = loop.time

        async def tick(seconds):
            nonlocal offset
            interval.append(seconds)
            offset += seconds
            if mode == "stop":
                await asyncio.Event().wait()
            await asyncio.sleep(0)

        monkeypatch.setattr(interactions, "_sleep_before_probe", tick)
        monkeypatch.setattr(loop, "time", lambda: real_clock() + offset)
        try:
            async with _harness(driver=server, emit_agent_message=deliver) as harness:
                harness.client.timeout = httpx.Timeout(120)
                pending = asyncio.create_task(harness.js(_JS, 105000))
                if mode == "stop":
                    while not interval:
                        await asyncio.sleep(0.001)
                    harness.controller.session_turns.in_flight[SESSION].task.cancel()
                result = await pending
                if mode == "dismissed" and error is not None:
                    assert (41, 9) not in server._sessions[SESSION].observed_windows
                    assert "fresh-2" not in server._sessions[SESSION].element_token_windows
        finally:
            await server.close()

        requests = [request for _, request in driver.calls]
        input_calls = [request["arguments"] for request in requests if request["name"] == "click"]
        assert [args["element_token"] for args in input_calls] == (
            ["before-1", "fresh-2"] if error is None else ["before-1"]
        )
        for args in input_calls:
            assert {key: args[key] for key in _TARGET} == _TARGET
        assert deliver.await_count == (2 if error is None else 1)
        first_context = deliver.await_args_list[0].args[0]
        assert first_context.platform_specific["agent_session_id"] == SESSION
        assert first_context.channel_id == "channel"
        assert deliver.await_args_list[0].args[1] == "notify"
        if mode == "dismissed":
            if error is None:
                assert deliver.await_args_list[1].args[0] is first_context
            assert interval == [1] * 6
        elif mode == "timeout":
            assert interval == [1] * 90
        elif mode == "old":
            assert not any("query" in request["arguments"] for request in requests)

        assert result["ok"] is (error is None), result
        if error is None:
            assert "element_token" not in result["result"][0]
            assert result["screenshots"] == []
        else:
            codes = {"script_turn_ended", "js_kernel_reset"} if mode == "stop" else {error}
            assert result["error"]["code"] in codes, result
        assert list(tmp_path.glob("**/*.png")) == []

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["app_dialog", "system_privacy", "credential", "unknown"])
@pytest.mark.parametrize("cli_tool", ["get_window_state", "click"])
def test_cli_and_sdk_share_one_text_notice_without_exposing_dialog_content(tmp_path, kind, cli_tool):
    async def scenario():
        crop = "data:image/png;base64,ZmFrZSBkaWFsb2cgY3JvcA=="
        driver = _DialogDriver(kind, "", [], crop=crop)
        server = _server(tmp_path, driver)
        deliver = AsyncMock(return_value="notice")
        try:
            async with _harness(driver=server, emit_agent_message=deliver) as harness:
                async def cli(tool, arguments):
                    response = await harness.client.post("/internal/computer-use", json={
                        "caller_session_id": SESSION, "tool": tool, "arguments": arguments,
                    })
                    return response.json()

                if cli_tool == "click":
                    assert (await cli("get_window_state", _TARGET))["ok"]
                driver.dialog_open = True
                cli_args = {**_TARGET, "element_token": "before-1"} if cli_tool == "click" else _TARGET
                blocked = await cli(cli_tool, cli_args)
                assert blocked["ok"] is (cli_tool != "click")
                cli_payload = blocked["result"]["structuredContent"]
                if cli_tool == "click":
                    assert cli_payload["code"] == "app_dialog_unresolved"
                    assert cli_payload["dispatched"] is False
                    cli_payload = cli_payload["params"]
                assert cli_payload["blocked_by_dialog"]["screenshot"] is None
                deliver.assert_awaited_once()
                result = await harness.js("""
const app = await computer.app({ bundleId: "com.apple.mail" });
const win = await app.window({ windowId: 9 });
await win.observe()
""")
        finally:
            await server.close()
        assert result["ok"] and result["screenshots"] == [], result
        deliver.assert_awaited_once()
        context, kind_of_message, text = deliver.await_args.args
        assert context.channel_id == "channel"
        assert kind_of_message == "notify"
        assert "file://" not in text
        assert result["result"]["blocked_by_dialog"]["screenshot"] is None
        assert result["result"]["elements"] == []
        assert list(tmp_path.glob("**/*.png")) == []

    asyncio.run(scenario())
