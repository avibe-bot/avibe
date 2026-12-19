"""Hermetic tests for the persistent ``vibe computer js`` kernel.

Each test runs the real internal server on a private Unix socket, the real
script-connection manager, and the shipped Node kernel. Only the desktop
driver (``ComputerUseServer``) and the Computer Use status are fakes, so no
test can reach the owner's desktop, TCC state, or running service.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import shutil
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import httpx
import pytest

from core import internal_server, session_turns
from core.computer_js_kernels import ComputerJsKernelManager
from core.computer_script_sessions import ComputerScriptSessionManager
from modules.im import MessageContext


NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required")
SESSION = "ses-js"


def _context(turn_id: str) -> MessageContext:
    return MessageContext(
        user_id="owner",
        channel_id="channel",
        platform="avibe",
        platform_specific={"agent_session_id": SESSION, "turn_token": turn_id},
    )


class _Driver:
    """Fake desktop driver: records every tool call the Controller admits."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.image: bytes | None = None
        self.delay = 0.0

    async def call_tool(self, name: str, arguments: dict, *, handle_descriptor=None, desktop_authorized=None) -> dict:
        del handle_descriptor
        del desktop_authorized
        self.calls.append((name, arguments))
        await asyncio.sleep(self.delay)
        payload = {"apps": [{"pid": 41, "bundle_id": "com.apple.mail", "name": "Mail"}]}
        content = []
        if self.image is not None:
            encoded = base64.b64encode(self.image).decode("ascii")
            content.append({"type": "image", "data": encoded, "mimeType": "image/png"})
        return {"isError": False, "structuredContent": payload, "content": content}


class _Harness:
    def __init__(self, controller: SimpleNamespace, client: httpx.AsyncClient) -> None:
        self.controller = controller
        self.client = client
        self.driver: _Driver = controller.computer_use_server
        self.kernels: ComputerJsKernelManager = controller.computer_js_kernels
        self.status = "ready"
        self._turns: list[asyncio.Task[Any]] = []
        self.start_turn("turn-1")

    def start_turn(self, turn_id: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(asyncio.sleep(3600))
        self._turns.append(task)
        self.controller.session_turns.in_flight[SESSION] = session_turns.Turn(
            task=task,
            context=_context(turn_id),
            logical_turn_id=turn_id,
        )
        return task

    async def js(
        self, code: str, timeout_ms: int = 5000, *, desktop_credential: str | None = None,
    ) -> dict[str, Any]:
        from core.computer_desktop import DESKTOP_TOKEN_HEADER

        response = await self.client.post(
            "/internal/computer-js/eval",
            json={"caller_session_id": SESSION, "code": code, "timeout_ms": timeout_ms},
            headers={DESKTOP_TOKEN_HEADER: desktop_credential} if desktop_credential else None,
        )
        return response.json()

    async def reset(self) -> dict[str, Any]:
        response = await self.client.post(
            "/internal/computer-js/reset",
            json={"caller_session_id": SESSION},
        )
        return response.json()

    def kernel_process(self) -> Any:
        return self.kernels._slots[SESSION].kernel.process

    async def close(self) -> None:
        self.kernels.close_all()
        self.controller.computer_script_sessions.close_all()
        for task in self._turns:
            task.cancel()
        await asyncio.gather(*self._turns, return_exceptions=True)
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_desktop_owner_js_uses_fresh_state_and_requires_the_live_turn_credential(monkeypatch):
    async with _harness() as harness:
        previous = await harness.js("globalThis.previous = 'ordinary turn'; 1")
        assert previous["ok"] is True
        monkeypatch.setattr(
            session_turns.SessionTurnManager, "_desktop_turn_owner", lambda *_: True,
        )
        harness.start_turn("turn-2")
        turn = harness.controller.session_turns.in_flight[SESSION]
        turn.desktop_token = "authorized-test-token"
        assert (await harness.js("1"))["error"]["code"] == "desktop_owner_required"
        assert (await harness.reset())["error"]["code"] == "desktop_owner_required"
        admitted = await harness.js("typeof globalThis.previous", desktop_credential=turn.desktop_token)
        assert admitted["ok"] is True and admitted["kernel_fresh"] is True
        assert admitted["result"] == "undefined"


@asynccontextmanager
async def _harness(**manager_options: Any) -> AsyncIterator[_Harness]:
    import uvicorn

    socket_directory = Path(tempfile.mkdtemp(prefix="avibe-js-", dir="/tmp"))
    socket_path = socket_directory / "c.sock"
    controller = SimpleNamespace(
        computer_use_server=_Driver(),
        controller_id="controller-test",
        _session_id_from_context=lambda context: context.platform_specific["agent_session_id"],
    )
    holder: dict[str, _Harness] = {}
    controller.session_turns = session_turns.SessionTurnManager(controller)
    controller.computer_script_sessions = ComputerScriptSessionManager(controller.session_turns)
    controller.computer_js_kernels = ComputerJsKernelManager(
        controller.computer_script_sessions,
        endpoint_resolver=lambda: {"transport": "unix", "socket_path": str(socket_path)},
        node_resolver=lambda: Path(NODE),
        status_reader=lambda: SimpleNamespace(status=holder["h"].status, reason=None),
        **manager_options,
    )
    # create_app reuses these owners and wires the Turn-end listener.
    app = internal_server.create_app(controller)
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket_path), log_level="warning", lifespan="off"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    transport = httpx.AsyncHTTPTransport(uds=str(socket_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://controller", timeout=30) as client:
        harness = _Harness(controller, client)
        holder["h"] = harness
        try:
            yield harness
        finally:
            await harness.close()
            server.should_exit = True
            await serving
            shutil.rmtree(socket_directory, ignore_errors=True)


def _run(scenario) -> Any:
    async def main() -> Any:
        async with _harness(**getattr(scenario, "options", {})) as harness:
            return await scenario(harness)

    return asyncio.run(main())


def test_bindings_persist_across_calls_and_report_console_and_freshness() -> None:
    async def scenario(h: _Harness) -> list[dict]:
        return [
            await h.js("const base = await Promise.resolve(40); function add(n) { return base + n }"),
            await h.js("console.log('adding', 2); add(2)"),
            await h.js("let base2 = add(3); ({ base, base2, sum: base + base2 })"),
            await h.js("(await computer.app({ bundleId: 'com.apple.mail' })) !== undefined"),
        ]

    first, second, third, fourth = _run(scenario)
    assert first["ok"] is True and first["kernel_fresh"] is True, first
    assert second == {
        "ok": True,
        "result": 42,
        "console": "adding 2\n",
        "screenshots": [],
        "kernel_fresh": False,
    }
    assert third["result"] == {"base": 40, "base2": 43, "sum": 83}
    assert fourth["ok"] is True and fourth["result"] is True


def test_cold_start_waits_for_readiness_without_spending_execution_budget(tmp_path) -> None:
    import shlex

    # Model a cold executable blocked on I/O, not CPU load. This crosses the
    # former 10-second startup cutoff; no eval is sent before the real ready.
    node = tmp_path / "cold-node"
    node.write_text(f"#!/bin/sh\nsleep 10.1\nexec {shlex.quote(NODE)} \"$@\"\n")
    node.chmod(0o700)

    async def scenario(h: _Harness) -> tuple[dict, dict]:
        h.kernels._node_resolver = lambda: node
        first = await h.js("let cold = 42; cold", timeout_ms=1000)
        second = await h.js("cold", timeout_ms=1000)
        return first, second

    first, second = _run(scenario)
    assert first == {"ok": True, "result": 42, "console": "", "screenshots": [], "kernel_fresh": True}
    assert second == {**first, "kernel_fresh": False}


@pytest.mark.parametrize(
    "ending", ["timeout", "exit", "turn", "reset", "archive", "off", "shutdown", "request_cancel"]
)
def test_startup_failure_or_cancellation_reaps_the_child(tmp_path, monkeypatch, ending) -> None:
    from core import computer_js_kernels

    # A child that never sends ready, with no CPU work and no desktop access.
    node = tmp_path / "wedged-node"
    node.write_text("#!/bin/sh\nexec sleep 60\n")
    node.chmod(0o700)
    if ending == "timeout":
        monkeypatch.setattr(computer_js_kernels, "SPAWN_TIMEOUT_SECONDS", 0.05)

    async def scenario(h: _Harness) -> None:
        h.kernels._node_resolver = lambda: node
        initialized = asyncio.get_running_loop().create_future()
        send = h.kernels._send

        async def record_init(kernel, message):
            await send(kernel, message)
            if message["type"] == "init":
                initialized.set_result(kernel)

        monkeypatch.setattr(h.kernels, "_send", record_init)
        pending = asyncio.create_task(h.kernels.evaluate(SESSION, "42", 1000))
        kernel = await asyncio.wait_for(initialized, 5)
        if ending == "exit":
            kernel.process.terminate()
        elif ending == "turn":
            h.controller.session_turns.in_flight[SESSION].task.cancel()
        elif ending == "reset":
            await h.kernels.reset(SESSION)
        elif ending == "archive":
            h.kernels.discard_session(SESSION)
        elif ending == "off":
            h.status = "off"
        elif ending == "shutdown":
            h.kernels.close_all()
        elif ending == "request_cancel":
            pending.cancel()

        if ending == "request_cancel":
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            # Much less than the normal startup budget: cancellation/EOF is
            # the wakeup signal, not the startup timer expiring.
            report = await asyncio.wait_for(pending, 5)
            assert report["ok"] is False, report
            if ending in {"timeout", "exit"}:
                assert report["error"]["code"] == "js_kernel_unavailable"
                assert report["error"]["params"] == {
                    "reason": "startup_timeout" if ending == "timeout" else "exited"
                }
                if ending == "timeout":
                    assert "startup deadline" in report["error"]["message"]
            elif ending == "turn":
                assert report["error"]["code"] == "script_turn_ended"
            else:
                assert report["error"]["code"] == "js_kernel_reset"
                assert report["error"]["params"] == {
                    "reason": {"archive": "session_archived", "off": "computer_use_off"}.get(ending, ending)
                }
        await asyncio.wait_for(kernel.process.wait(), 5)
        assert kernel.process.returncode is not None
        assert not kernel.alive
        assert h.driver.calls == []
        assert not h.kernels._in_flight
        assert all(slot.kernel is None for slot in h.kernels._slots.values())

    scenario.options = {"status_poll_seconds": 0.05}
    _run(scenario)


def test_top_level_let_and_const_redeclare_across_calls_in_any_order() -> None:
    async def scenario(h: _Harness) -> list[dict]:
        return [
            await h.js("const win = 1"),
            await h.js("let win = 2; win"),  # const -> let
            await h.js("let win = 3; win"),  # let -> let
            await h.js("const win = 4; win"),  # let -> const
            await h.js("const win = 5; win"),  # const -> const
            await h.js("const { a, b: [c] } = { a: 1, b: [2] }; a + c"),
            await h.js("let a = 10, c = 20; win = 6; a + c + win"),
        ]

    results = _run(scenario)
    assert all(result["ok"] is True for result in results), results
    assert [result["result"] for result in results] == [None, 2, 3, 4, 5, 3, 36]


def test_const_rewrite_leaves_text_property_names_and_loop_heads_unchanged() -> None:
    source = (
        'const text = "const x = 1" + `const ${"y"}` + /const z/.source; // const c\n'
        "const shape = { const: 1 }, methods = { const() { return 2 } };\n"
        "class Box { const = 3; static const() { return 4 } }\n"
        "const values = [];\n"
        "for (const item of [5, 6]) { values.push(item) }\n"
        "({ text, key: shape.const, method: methods.const(), field: new Box().const,"
        " statik: Box.const(), values })"
    )

    async def scenario(h: _Harness) -> list[dict]:
        return [await h.js(source), await h.js("let text = 'again'; text")]

    first, second = _run(scenario)
    assert first["ok"] is True, first
    assert first["result"] == {
        "text": "const x = 1const yconst z",
        "key": 1,
        "method": 2,
        "field": 3,
        "statik": 4,
        "values": [5, 6],
    }
    assert second["result"] == "again"


def test_sdk_requests_carry_the_exact_turn_binding_and_report_screenshots() -> None:
    async def scenario(h: _Harness) -> tuple[dict, list[tuple[str, dict]], bytes]:
        h.driver.image = b"png-fixture"
        report = await h.js("await computer.app({ bundleId: 'com.apple.mail' }); null")
        return report, h.driver.calls, Path(report["screenshots"][0]).read_bytes()

    report, calls, image = _run(scenario)
    assert calls == [("list_apps", {"session": SESSION})]
    assert len(report["screenshots"]) == 1 and image == b"png-fixture"


def test_js_reset_discards_bindings_and_the_next_call_is_fresh() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict, dict]:
        await h.js("const kept = 1")
        reset = await h.reset()
        after = await h.js("typeof kept")
        again = await h.reset()
        return reset, after, again

    reset, after, again = _run(scenario)
    assert reset == {"ok": True, "discarded": True}
    assert after["result"] == "undefined" and after["kernel_fresh"] is True
    assert again == {"ok": True, "discarded": True}


def test_js_reset_probes_missing_desktop_off_loop() -> None:
    from core.computer_use import ComputerUseStatus

    async def scenario(h: _Harness) -> dict:
        controller_thread = threading.get_ident()
        probes = []

        def read_status() -> ComputerUseStatus:
            probes.append(threading.get_ident())
            return ComputerUseStatus("unavailable", "desktop_runtime_unavailable")

        h.kernels._status_reader = read_status
        result = await h.reset()
        assert probes and controller_thread not in probes
        return result

    result = _run(scenario)

    assert result["ok"] is False
    assert result["error"]["code"] == "computer_use_unavailable"
    assert result["error"]["params"] == {
        "status": "unavailable",
        "reason": "desktop_runtime_unavailable",
    }


def test_default_js_status_distinguishes_missing_desktop_from_live_never_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import computer_js_kernels
    from core.computer_use import ComputerUseStatus

    monkeypatch.setattr(
        "core.computer_use.effective_computer_use_status",
        lambda: ComputerUseStatus("off", "never_enabled"),
    )
    monkeypatch.setattr(
        "core.computer_use.desktop_computer_use_shell_is_live",
        lambda: False,
    )
    assert computer_js_kernels._default_status() == ComputerUseStatus(
        "unavailable", "desktop_runtime_unavailable"
    )

    monkeypatch.setattr(
        "core.computer_use.desktop_computer_use_shell_is_live",
        lambda: True,
    )
    assert computer_js_kernels._default_status() == ComputerUseStatus(
        "off", "never_enabled"
    )


def test_timeout_cancels_the_call_and_keeps_the_kernel() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict]:
        await h.js("let survivor = 'kept'")
        stuck = await h.js("await new Promise(() => {})", timeout_ms=200)
        after = await h.js("survivor")
        return stuck, after

    stuck, after = _run(scenario)
    assert stuck["ok"] is False
    assert stuck["error"]["code"] == "js_timeout"
    assert stuck["error"]["ambiguous"] is True
    assert stuck["kernel_fresh"] is False
    assert after == {**after, "ok": True, "result": "kept", "kernel_fresh": False}


def test_sync_loop_kills_the_kernel_and_reports_the_reset() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict, int | None]:
        await h.js("let lost = 1")
        process = h.kernel_process()
        looping = await h.js("while (true) {}", timeout_ms=200)
        await asyncio.wait_for(process.wait(), 5)
        after = await h.js("typeof lost")
        return looping, after, process.returncode

    scenario.options = {"kill_grace_seconds": 0.3}
    looping, after, returncode = _run(scenario)
    assert looping["ok"] is False
    assert looping["error"]["code"] == "js_kernel_reset"
    assert "all bindings were discarded" in looping["error"]["message"]
    assert returncode is not None
    assert after["kernel_fresh"] is True and after["result"] == "undefined"


def test_idle_kernel_is_reaped_and_the_next_call_is_fresh() -> None:
    async def scenario(h: _Harness) -> tuple[int | None, dict]:
        await h.js("let idle = 1")
        process = h.kernel_process()
        await asyncio.wait_for(process.wait(), 5)
        return process.returncode, await h.js("typeof idle")

    scenario.options = {"idle_seconds": 0.2}
    returncode, after = _run(scenario)
    assert returncode is not None
    assert after["kernel_fresh"] is True and after["result"] == "undefined"


def test_computer_use_off_kills_the_kernel_and_refuses_calls() -> None:
    async def scenario(h: _Harness) -> tuple[int | None, dict]:
        await h.js("1")
        process = h.kernel_process()
        h.status = "off"
        await asyncio.wait_for(process.wait(), 5)
        refused = await h.js("1")
        return process.returncode, refused

    scenario.options = {"status_poll_seconds": 0.05}
    returncode, refused = _run(scenario)
    assert returncode is not None
    assert refused["error"]["code"] == "computer_use_unavailable"


def test_leftover_timer_of_an_ended_call_never_fires() -> None:
    async def scenario(h: _Harness) -> tuple[dict, list]:
        await h.js(
            "globalThis.fired = false; setTimeout(() => { fired = true;"
            " computer.app({ bundleId: 'com.apple.mail' }) }, 100); null"
        )
        # The timer is due while this later call is executing.
        later = await h.js("await new Promise((r) => setTimeout(r, 300)); fired")
        return later, h.driver.calls

    later, calls = _run(scenario)
    assert later["result"] is False
    assert calls == []


def test_cancelled_continuation_cannot_overwrite_a_later_binding() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict]:
        cancelled = await h.js(
            "var x = 0; await new Promise((r) => setTimeout(r, 300)); x = 1",
            timeout_ms=100,
        )
        await h.js("x = 2")
        await asyncio.sleep(0.5)
        return cancelled, await h.js("x")

    cancelled, after = _run(scenario)
    assert cancelled["error"]["code"] == "js_timeout"
    assert after["result"] == 2 and after["kernel_fresh"] is False


def test_sdk_request_of_a_cancelled_call_never_settles() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict]:
        h.driver.delay = 0.4
        cancelled = await h.js(
            "globalThis.outcome = 'pending'; await computer.app({ bundleId: 'com.apple.mail' })"
            ".then(() => { outcome = 'resolved' }, (error) => { outcome = error.code })",
            timeout_ms=150,
        )
        await asyncio.sleep(0.8)
        return cancelled, await h.js("outcome")

    cancelled, after = _run(scenario)
    assert cancelled["error"]["code"] == "js_timeout"
    assert after["result"] == "pending"


def test_a_continuation_resumed_by_a_later_call_cannot_reach_the_controller() -> None:
    """Known-by-design residual: the model can wake a cancelled continuation
    itself, which may change bindings but never reaches the Controller."""

    async def scenario(h: _Harness) -> tuple[dict, list]:
        await h.js(
            "globalThis.after = 'waiting'; await new Promise((r) => { globalThis.release = r });"
            " after = 'resumed'; await computer.app({ bundleId: 'com.apple.mail' })",
            timeout_ms=150,
        )
        later = await h.js("release(); await new Promise((r) => setTimeout(r, 200)); after")
        return later, h.driver.calls

    later, calls = _run(scenario)
    assert later["result"] == "resumed"
    assert calls == []


def test_turn_end_cancels_the_call_and_keeps_bindings() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict, dict]:
        turn = h.controller.session_turns.in_flight[SESSION]
        pending = asyncio.create_task(
            h.js("var survivor = 'kept'; await new Promise(() => {})", timeout_ms=10000)
        )
        await asyncio.sleep(0.5)
        turn.task.cancel()
        ended = await asyncio.wait_for(pending, 5)
        refused = await h.js("1")
        h.start_turn("turn-2")
        after = await h.js("survivor")
        return ended, refused, after

    ended, refused, after = _run(scenario)
    assert ended["error"]["code"] == "script_turn_ended"
    assert refused["error"]["code"] == "active_turn_required"
    assert after["result"] == "kept" and after["kernel_fresh"] is False


def test_a_queued_call_stays_bound_to_its_turn() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict, dict, list]:
        await h.js("1")
        turn_a = h.controller.session_turns.in_flight[SESSION]
        running = asyncio.create_task(h.js("await new Promise((r) => setTimeout(r, 500))"))
        await asyncio.sleep(0.2)
        queued = asyncio.create_task(
            h.js("globalThis.executed = true; await computer.app({ bundleId: 'com.apple.mail' })")
        )
        await asyncio.sleep(0.1)
        # Turn B is live before the queued Turn-A call can take the lock.
        turn_a.task.cancel()
        h.start_turn("turn-b")
        first, second = await asyncio.wait_for(asyncio.gather(running, queued), 5)
        after = await h.js("typeof executed")
        return first, second, after, h.driver.calls

    first, second, after, calls = _run(scenario)
    assert first["error"]["code"] == "script_turn_ended"
    assert second["error"]["code"] == "script_turn_ended"
    assert after["result"] == "undefined" and after["kernel_fresh"] is False
    assert calls == []


@pytest.mark.parametrize("cause", ["off", "windows_rollback", "windows_runtime_rollback"])
def test_computer_use_off_cancels_an_executing_call(monkeypatch, cause) -> None:
    from core import computer_js_kernels, computer_use

    if cause.startswith("windows_"):
        monkeypatch.setattr(computer_use.platform_module, "machine", lambda: "AMD64")
        monkeypatch.setattr(computer_js_kernels, "_kernel_platform_supported", computer_use.windows_computer_use_supported)
    if cause == "windows_runtime_rollback":
        monkeypatch.setattr(computer_js_kernels, "os", SimpleNamespace(**{**vars(computer_js_kernels.os), "name": "nt"}))

    async def scenario(h: _Harness) -> tuple[dict, int | None, dict]:
        await h.js("1")
        process = h.kernel_process()
        running = asyncio.create_task(h.js("await new Promise(() => {})", timeout_ms=10000))
        await asyncio.sleep(0.2)
        if cause == "windows_rollback":
            monkeypatch.setattr(computer_use, "COMPUTER_USE_WINDOWS_SCHEMA_VERSION", 0)
        elif cause == "windows_runtime_rollback":
            # This is the real shell's published state when its Runtime
            # capability changes 1 -> 0; the local static guard stays enabled.
            h.status = "needs_runtime"
        else:
            h.status = "off"
        report = await asyncio.wait_for(running, 5)
        await asyncio.wait_for(process.wait(), 5)
        return report, process.returncode, await h.js("1")

    scenario.options = {"status_poll_seconds": 0.05}
    report, returncode, next_call = _run(scenario)
    assert report["error"]["code"] == "js_kernel_reset"
    assert report["error"]["params"] == {"reason": {
        "off": "computer_use_off", "windows_rollback": "platform_unsupported",
        "windows_runtime_rollback": "runtime_unavailable",
    }[cause]}
    assert next_call["error"]["code"] == ("platform_unsupported" if cause == "windows_rollback" else "computer_use_unavailable")
    assert returncode is not None


async def _reset_event(h: _Harness) -> None:
    await h.reset()


async def _archive_event(h: _Harness) -> None:
    h.kernels.discard_session(SESSION)


async def _off_event(h: _Harness) -> None:
    h.status = "off"


async def _shutdown_event(h: _Harness) -> None:
    h.kernels.close_all()


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        (_reset_event, "reset"),
        (_archive_event, "session_archived"),
        (_off_event, "computer_use_off"),
        (_shutdown_event, "shutdown"),
    ],
)
def test_invalidation_cancels_every_admitted_call(event, reason: str) -> None:
    """Invariant: calls admitted before an invalidation never execute."""

    async def scenario(h: _Harness) -> tuple[list[dict], list, Any]:
        await h.js("1")
        slot = h.kernels._slots[SESSION]

        async def wait_for_admission(count: int) -> None:
            async def ready() -> None:
                while len(slot.calls) != count or sum(call.executing for call in slot.calls) != 1:
                    await asyncio.sleep(0.01)

            # Client task creation does not mean its HTTP request has reached
            # evaluate(). Invalidate only once this same slot owns every call,
            # with the non-terminating first call holding the execution lock.
            await asyncio.wait_for(ready(), 5)

        executing = asyncio.create_task(h.js("await new Promise(() => {})", timeout_ms=10000))
        await wait_for_admission(1)
        queued = [
            asyncio.create_task(
                h.js("globalThis.executed = true; await computer.app({ bundleId: 'com.apple.mail' })")
            )
            for _ in range(3)
        ]
        await wait_for_admission(4)
        await event(h)
        reports = await asyncio.wait_for(asyncio.gather(executing, *queued), 5)
        await asyncio.sleep(0.2)
        return reports, h.driver.calls, h.kernels._slots.get(SESSION)

    scenario.options = {"status_poll_seconds": 0.05}
    reports, calls, slot = _run(scenario)
    for report in reports:
        assert report["error"]["code"] == "js_kernel_reset"
        assert report["error"]["params"] == {"reason": reason}
    assert calls == []
    assert slot is None


def test_a_queued_call_keeps_its_full_budget_after_taking_the_lock(monkeypatch) -> None:
    async def scenario(h: _Harness) -> None:
        assert (await h.js("1"))["ok"]
        slot = h.kernels._slots[SESSION]
        loop = asyncio.get_running_loop()
        clock, call_at = loop.time, loop.call_at
        deadlines = []
        budget_ms = 30_000

        # Hold the same lock as a running evaluation. Let evaluate() reach its
        # first suspension (admitted, waiting for the lock), not just the HTTP client.
        async with slot.lock:
            queued = asyncio.create_task(h.kernels.evaluate(SESSION, "'finished'", budget_ms))
            await asyncio.sleep(0)
            assert len(slot.calls) == 1  # Admitted while we still own the lock.
            # Model a minute in the queue without sleeping. Time keeps ticking
            # normally after release, so even a wedged kernel still times out.
            monkeypatch.setattr(loop, "time", lambda: clock() + 60)

        released = loop.time()

        def record_timer(when, callback, *args, **kwargs):
            if asyncio.current_task() is queued:
                deadlines.append(when)
            return call_at(when, callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_at", record_timer)
        report = await queued
        assert report.get("result") == "finished", report
        # Inspect the earliest timer this evaluation actually armed, not the
        # nominal timeout passed to the kernel or how quickly Node replied.
        assert released + budget_ms / 1000 <= min(deadlines) <= loop.time() + budget_ms / 1000

    _run(scenario)


def test_the_session_queue_is_capped() -> None:
    async def scenario(h: _Harness) -> dict:
        await h.js("1")
        executing = asyncio.create_task(h.js("await new Promise((r) => setTimeout(r, 400))"))
        await asyncio.sleep(0.1)
        queued = asyncio.create_task(h.js("1"))
        await asyncio.sleep(0.05)
        refused = await h.js("1")
        await asyncio.gather(executing, queued)
        return refused

    scenario.options = {"queue_limit": 1}
    assert _run(scenario)["error"]["code"] == "js_kernel_busy"


def test_non_posix_platform_is_refused_before_any_process_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import computer_js_kernels

    async def no_process(*_args, **_kwargs):
        raise AssertionError("a kernel process was started")

    monkeypatch.setattr(computer_js_kernels, "_kernel_platform_supported", lambda: False)
    monkeypatch.setattr(computer_js_kernels.asyncio, "create_subprocess_exec", no_process)

    async def scenario(h: _Harness) -> dict:
        return await h.js("1")

    report = _run(scenario)
    assert report["error"]["code"] == "platform_unsupported"
    assert report["kernel_fresh"] is False


def test_the_cli_never_stops_waiting_before_the_controller_lease_ends() -> None:
    from core.computer_cli import COMPUTER_JS_CONNECTION_LEASE_SECONDS
    from core.computer_js_kernels import (
        KILL_GRACE_SECONDS,
        MAX_TIMEOUT_MS,
        QUEUE_LIMIT,
        SPAWN_TIMEOUT_SECONDS,
    )
    from vibe.internal_client import computer_js_client_timeout_seconds

    assert computer_js_client_timeout_seconds() >= COMPUTER_JS_CONNECTION_LEASE_SECONDS
    # Every queued predecessor plus the call itself settles inside the lease.
    per_call = MAX_TIMEOUT_MS / 1000 + KILL_GRACE_SECONDS + SPAWN_TIMEOUT_SECONDS
    assert (QUEUE_LIMIT + 1) * per_call <= COMPUTER_JS_CONNECTION_LEASE_SECONDS


def test_concurrent_calls_in_one_session_are_serialized() -> None:
    async def scenario(h: _Harness) -> Any:
        await h.js("globalThis.order = []")
        first = asyncio.create_task(
            h.js("order.push('a1'); await new Promise((r) => setTimeout(r, 200)); order.push('a2')")
        )
        await asyncio.sleep(0.05)
        second = asyncio.create_task(h.js("order.push('b')"))
        await asyncio.gather(first, second)
        return (await h.js("order"))["result"]

    assert _run(scenario) == ["a1", "a2", "b"]


class _RecordingUpstream:
    """Driver transport behind the real ``ComputerUseServer``: one Mail window."""

    serial = 1

    def __init__(self) -> None:
        self.alive = True
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "tools/call"
        name = params["name"]
        self.calls.append((name, dict(params["arguments"])))
        content: list[dict[str, Any]] = []
        if name == "list_apps":
            structured = {"apps": [{"pid": 41, "bundle_id": "com.apple.mail", "name": "Mail"}]}
        elif name == "list_windows":
            structured = {
                "windows": [
                    {"pid": 41, "window_id": 9, "title": "Inbox", "is_on_screen": True, "z_index": 1}
                ]
            }
        elif name == "get_window_state":
            structured = {"pid": 41, "window_id": 9, "elements": []}
            png = base64.b64encode(b"png-fixture").decode("ascii")
            content = [{"type": "image", "data": png, "mimeType": "image/png"}]
        else:
            structured = {"effect": "confirmed", "route": "system_api"}
        return {"jsonrpc": "2.0", "id": 1, "result": {"content": content, "structuredContent": structured}}

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        return None

    async def close(self) -> None:
        self.alive = False


def _real_computer_server(directory: Path, upstream: _RecordingUpstream) -> Any:
    import hashlib

    from core.computer_server import ComputerUseServer
    from core.computer_use import ComputerUseStatus, read_computer_use_state

    snapshot = directory / "tools.json"
    shutil.copyfile("desktop/cua-driver/tools-v0.31.0.json", snapshot)
    state_path = directory / "computer-use.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "state": "ready",
                "reason": None,
                "shell_pid": 123,
                "instance_id": "shell-test",
                "generation": 1,
                "driver_version": "0.31.0",
                "tool_snapshot": {
                    "path": str(snapshot),
                    "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                },
                "socket_path": str(directory / "driver.sock"),
                "proxy_executable": str(directory / "cua-driver"),
                "host_bundle_id": "bot.avibe.desktop.test",
            }
        ),
        encoding="utf-8",
    )
    state = read_computer_use_state(state_path)

    async def factory(_state: Any) -> _RecordingUpstream:
        return upstream

    return ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=factory,
    )


def test_activation_and_foreground_input_reach_the_driver_without_consent(
    tmp_path: Path,
) -> None:
    """The SDK and CLI routes deliver activation and foreground input as asked.

    Everything between the caller and the driver transport is production code:
    the Node kernel and SDK, the Controller's script and CLI routes, and
    ``ComputerUseServer`` admission. No step asks for or waits on consent.
    """

    upstream = _RecordingUpstream()

    async def scenario(h: _Harness) -> tuple[dict, dict]:
        h.controller.computer_use_server = _real_computer_server(tmp_path, upstream)
        report = await h.js(
            "const mail = await computer.app({ bundleId: 'com.apple.mail' });\n"
            "const win = await mail.window({ title: 'Inbox' });\n"
            "const activated = await win.activate();\n"
            "const clicked = await win.click({ x: 10, y: 20, delivery_mode: 'foreground' });\n"
            "const focused = await win.hotkey(['cmd', 'l']);\n"
            "[activated.status, clicked.status, focused.status]"
        )
        cli_route = await h.client.post(
            "/internal/computer-use",
            json={
                "caller_session_id": SESSION,
                "tool": "bring_to_front",
                "arguments": {"pid": 41, "window_id": 9},
            },
        )
        return report, cli_route.json()

    report, cli_route = _run(scenario)

    assert report["ok"] is True, report
    assert report["result"] == ["confirmed", "confirmed", "confirmed"]
    assert cli_route["ok"] is True, cli_route
    actions = [
        (name, arguments)
        for name, arguments in upstream.calls
        if name in {"bring_to_front", "click", "hotkey"}
    ]
    assert actions == [
        ("bring_to_front", {"pid": 41, "window_id": 9, "session": SESSION}),
        (
            "click",
            {
                "x": 10,
                "y": 20,
                "delivery_mode": "foreground",
                "pid": 41,
                "window_id": 9,
                "session": SESSION,
            },
        ),
        ("hotkey", {"keys": ["cmd", "l"], "pid": 41, "window_id": 9, "session": SESSION}),
        ("bring_to_front", {"pid": 41, "window_id": 9, "session": SESSION}),
    ]


def test_exceptions_and_unserializable_results_are_reported() -> None:
    async def scenario(h: _Harness) -> tuple[dict, dict]:
        thrown = await h.js("null.boom")
        cyclic = await h.js("const loop = {}; loop.self = loop; loop")
        return thrown, cyclic

    thrown, cyclic = _run(scenario)
    assert thrown["error"]["code"] == "js_exception"
    assert thrown["error"]["name"] == "TypeError"
    assert "stack" in thrown["error"]["params"]
    assert cyclic["ok"] is True and cyclic["result"] is None
    assert "Circular" in cyclic["result_text"]


def test_cli_envelope_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    tmp_path: Path,
) -> None:
    from vibe import cli

    expected = "The JavaScript call failed: The JavaScript kernel was reset"
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses-cli")
    seen: list[dict] = []
    code_file = tmp_path / "step.js"
    code_file.write_text("1 + 1", encoding="utf-8")

    def succeed(**kwargs):
        seen.append(kwargs)
        return {
            "status_code": 200,
            "body": {"ok": True, "result": 2, "console": "", "screenshots": [], "kernel_fresh": True},
        }

    monkeypatch.setattr("vibe.internal_client.computer_js_eval_sync", succeed)
    args = cli.build_parser().parse_args(["computer", "js", "--code", f"@{code_file}"])
    assert cli.cmd_computer(args) == 0
    assert seen == [{"caller_session_id": "ses-cli", "code": "1 + 1", "timeout_ms": 30000}]
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "ok": True,
        "kind": "computer_js",
        "result": 2,
        "console": "",
        "screenshots": [],
        "kernel_fresh": True,
    }

    error = {
        "name": "KernelReset",
        "code": "js_kernel_reset",
        "message": "raw",
        "params": {"reason": "unsettled"},
        "step": "script",
        "last_completed_step": None,
        "screenshot_path": None,
        "ambiguous": True,
    }
    monkeypatch.setattr(
        "vibe.internal_client.computer_js_eval_sync",
        lambda **_kwargs: {
            "status_code": 200,
            "body": {"ok": False, "error": error, "console": "", "screenshots": [], "kernel_fresh": False},
        },
    )
    args = cli.build_parser().parse_args(["computer", "js", "--code", "while (true) {}"])
    with pytest.raises(cli.TaskCliError) as exc_info:
        cli.cmd_computer(args)
    assert str(exc_info.value).startswith(expected)
    assert exc_info.value.code == "js_kernel_reset"
    assert exc_info.value.details["error"] == error

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli.cmd_computer(
            cli.build_parser().parse_args(["computer", "js", "--code", "1", "--timeout-ms", "300001"])
        )
    assert exc_info.value.code == "invalid_timeout"
