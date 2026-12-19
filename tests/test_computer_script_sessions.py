from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from core import internal_server, session_turns
from core.computer_script_sessions import (
    ComputerScriptSessionError,
    ComputerScriptSessionManager,
)
from modules.im import MessageContext


def _structured(payload: dict, *, is_error: bool = False) -> dict:
    return {
        "isError": is_error,
        "structuredContent": payload,
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }


def _context(turn_id: str) -> MessageContext:
    return MessageContext(
        user_id="owner",
        channel_id="channel",
        platform="avibe",
        platform_specific={
            "agent_session_id": "ses-script",
            "turn_token": turn_id,
        },
    )


@pytest.mark.asyncio
async def test_desktop_admission_does_not_let_a_member_steer_reuse_an_owner_script():
    from core.computer_desktop import DESKTOP_INPUT_AUTHORITY, DESKTOP_OBSERVE, DESKTOP_TOKEN_HEADER
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from storage import message_deliveries as deliveries, workbench_sessions_service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        session_id = workbench_sessions_service.create_session(conn, scope_id=None, agent_backend="codex")["id"]

        def reserve(author, authority):
            return admit_input(
                conn,
                InputEnvelope(session_id, None, InputSender("user", author), "user",
                              InputProvenance("web_composer"), text="Observe the fixture"),
                delivery_id=deliveries.new_delivery_id(), admission_context=authority,
            ).delivery

        owner = reserve("local", {DESKTOP_INPUT_AUTHORITY: {"author_id": "local"}})
        member = reserve("remote:member", None)
        deliveries.claim_start_batch(conn, turn_id="turn-1", session_id=session_id, backend="codex",
                                     deliveries=[owner], dispatch_text="Observe the fixture")

    calls = []
    dispatch_lock = asyncio.Lock()
    queued = asyncio.Queue()

    async def fake_driver(tool, args, *, desktop_authorized=None, **kwargs):
        if desktop_authorized is not None and dispatch_lock.locked():
            await queued.put(tool)
        async with dispatch_lock:
            if desktop_authorized is None or not desktop_authorized():
                return _structured({"code": "desktop_owner_required", "dispatched": False}, is_error=True)
            calls.append(tool)
            return _structured({"ok": True})

    controller = SimpleNamespace(
        controller_id="controller-test",
        computer_use_server=SimpleNamespace(call_tool=fake_driver),
        _session_id_from_context=lambda context: context.platform_specific["agent_session_id"],
    )
    manager = controller.session_turns = session_turns.SessionTurnManager(controller)
    task = asyncio.create_task(asyncio.sleep(60))
    manager.in_flight[session_id] = session_turns.Turn(
        task=task, context=MessageContext("local", session_id, platform="avibe",
                                          platform_specific={"agent_session_id": session_id}),
        logical_turn_id="turn-1", delivery_id=owner["id"], desktop_token="authorized-test-token",
    )
    app = internal_server.create_app(controller)
    transport = httpx.ASGITransport(app=app)
    headers = {DESKTOP_TOKEN_HEADER: "authorized-test-token"}
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cli_payload = {"caller_session_id": session_id, "tool": DESKTOP_OBSERVE, "arguments": {}}
            opened_payload = {"caller_session_id": session_id, "timeout_seconds": 30}
            assert not (await client.post("/internal/computer-use", json=cli_payload)).json()["ok"]
            for path, payload in (
                ("/internal/computer-script/open", opened_payload),
                ("/internal/computer-js/eval", {"caller_session_id": session_id, "code": "1", "timeout_ms": 100}),
                ("/internal/computer-js/reset", {"caller_session_id": session_id}),
            ):
                response = await client.post(path, json=payload)
                assert not response.json()["ok"], path
            assert (await client.post("/internal/computer-use", json=cli_payload, headers=headers)).json()["ok"]
            opened = (await client.post("/internal/computer-script/open", json=opened_payload, headers=headers)).json()
            token = opened["connection_token"]
            request = {"connection_token": token, "tool": DESKTOP_OBSERVE, "arguments": {}, "descriptor": None}
            assert (await client.post("/internal/computer-script/request", json=request)).json()["ok"]
            async with dispatch_lock:
                pending = [
                    asyncio.create_task(client.post("/internal/computer-use", json=cli_payload, headers=headers)),
                    asyncio.create_task(client.post("/internal/computer-script/request", json=request)),
                ]
                for _ in pending:
                    assert await asyncio.wait_for(queued.get(), 2) == DESKTOP_OBSERVE
                with engine.begin() as conn:
                    assert deliveries.open_steer_attempt(
                        conn, member["id"], expected_version=member["version"], turn_id="turn-1",
                        attempt_id=deliveries.new_attempt_id(), expected_native_turn_id="native-turn-1",
                    )
            for response in await asyncio.gather(*pending):
                assert response.json()["result"]["structuredContent"] == {
                    "code": "desktop_owner_required", "dispatched": False,
                }
            assert not (await client.post("/internal/computer-use", json=cli_payload, headers=headers)).json()["ok"]
            refused = (await client.post("/internal/computer-script/request", json=request)).json()
            assert refused["error"] == "desktop_owner_required" and refused["dispatched"] is False
            assert calls == [DESKTOP_OBSERVE, DESKTOP_OBSERVE]
    finally:
        controller.computer_script_sessions.close_all()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_script_manager_binds_to_the_exact_turn_and_retains_terminal_code() -> None:
    async def exercise() -> tuple[str, str]:
        controller = SimpleNamespace(
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        turn_manager = session_turns.SessionTurnManager(controller)
        first_task = asyncio.create_task(asyncio.sleep(60))
        first_turn = session_turns.Turn(
            task=first_task,
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        turn_manager.in_flight["ses-script"] = first_turn
        manager = ComputerScriptSessionManager(turn_manager)
        opened = manager.open("ses-script", 30)
        token = opened["connection_token"]

        second_task = asyncio.create_task(asyncio.sleep(60))
        turn_manager.in_flight["ses-script"] = session_turns.Turn(
            task=second_task,
            context=_context("turn-2"),
            logical_turn_id="turn-2",
        )
        try:
            try:
                manager.admit(token)
            except ComputerScriptSessionError as exc:
                first_code = exc.code
            try:
                manager.admit(token)
            except ComputerScriptSessionError as exc:
                second_code = exc.code
            return first_code, second_code
        finally:
            manager.close_all()
            first_task.cancel()
            second_task.cancel()
            for task in (first_task, second_task):
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    assert asyncio.run(exercise()) == ("script_turn_ended", "script_turn_ended")


def test_script_manager_invalidates_when_the_bound_turn_finishes() -> None:
    async def exercise() -> str:
        controller = SimpleNamespace(
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        turn_manager = session_turns.SessionTurnManager(controller)
        task = asyncio.create_task(asyncio.sleep(60))
        turn_manager.in_flight["ses-script"] = session_turns.Turn(
            task=task,
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        manager = ComputerScriptSessionManager(turn_manager)
        token = manager.open("ses-script", 30)["connection_token"]
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0)
        try:
            manager.admit(token)
        except ComputerScriptSessionError as exc:
            return exc.code
        finally:
            manager.close_all()
        raise AssertionError("finished Turn was admitted")

    assert asyncio.run(exercise()) == "script_turn_ended"


def test_script_manager_refuses_requests_while_stop_waits_for_the_backend() -> None:
    async def exercise() -> tuple[str, dict]:
        stop_started = asyncio.Event()
        release_stop = asyncio.Event()

        class CommandHandler:
            async def handle_stop(self, _context: MessageContext) -> bool:
                stop_started.set()
                await release_stop.wait()
                return True

        controller = SimpleNamespace(
            command_handler=CommandHandler(),
            computer_script_sessions=None,
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        turn_manager = session_turns.SessionTurnManager(controller)
        task = asyncio.create_task(asyncio.sleep(60))
        turn = session_turns.Turn(
            task=task,
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        turn_manager.in_flight["ses-script"] = turn
        manager = ComputerScriptSessionManager(turn_manager)
        controller.computer_script_sessions = manager
        token = manager.open("ses-script", 30)["connection_token"]
        cancel_task = asyncio.create_task(
            turn_manager._cancel_legacy_turn("ses-script", turn)
        )
        await stop_started.wait()
        try:
            try:
                manager.admit(token)
            except ComputerScriptSessionError as exc:
                refusal = exc.code
            else:
                refusal = "admitted"
        finally:
            release_stop.set()
        result = await cancel_task
        manager.close_all()
        await asyncio.gather(task, return_exceptions=True)
        return refusal, result

    refusal, result = asyncio.run(exercise())
    assert refusal == "script_turn_ended"
    assert result["status"] == "cancel_requested"


def test_script_manager_enforces_one_total_deadline() -> None:
    async def exercise() -> str:
        controller = SimpleNamespace(
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        turn_manager = session_turns.SessionTurnManager(controller)
        task = asyncio.create_task(asyncio.sleep(60))
        turn_manager.in_flight["ses-script"] = session_turns.Turn(
            task=task,
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        manager = ComputerScriptSessionManager(turn_manager)
        token = manager.open("ses-script", 0.01)["connection_token"]
        await asyncio.sleep(0.02)
        try:
            manager.admit(token)
        except ComputerScriptSessionError as exc:
            return exc.code
        finally:
            manager.close_all()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise AssertionError("expired script was admitted")

    assert asyncio.run(exercise()) == "script_timeout"


def test_script_manager_refuses_cli_only_tools_and_retains_legacy_session_binding() -> None:
    from core.computer_cli import COMPUTER_CLI_TOOLS, COMPUTER_SHARED_TOOLS
    from core.computer_desktop import DESKTOP_TOOLS

    cli_only = set(COMPUTER_CLI_TOOLS.values()) - set(COMPUTER_SHARED_TOOLS.values())
    assert {"get_session_state", "set_agent_cursor_theme"} <= cli_only
    assert "set_agent_cursor_enabled" not in cli_only

    async def exercise() -> tuple[str, str, str, bool]:
        controller = SimpleNamespace(
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        turn_manager = session_turns.SessionTurnManager(controller)
        task = asyncio.create_task(asyncio.sleep(60))
        turn_manager.in_flight["ses-script"] = session_turns.Turn(
            task=task,
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        manager = ComputerScriptSessionManager(turn_manager)
        token = manager.open("ses-script", 30)["connection_token"]
        try:
            for tool in sorted({*cli_only, "set_agent_cursor_enabled"}):
                with pytest.raises(ComputerScriptSessionError) as refusal:
                    manager.prepare_tool_request(token, tool, {})
                assert refusal.value.code == "invalid_computer_script_tool", tool
            for tool in sorted(DESKTOP_TOOLS):
                with pytest.raises(ComputerScriptSessionError) as refusal:
                    manager.prepare_tool_request(token, tool, {})
                assert refusal.value.code == "desktop_owner_required", tool
            assert manager.prepare_tool_request(token, "list_apps", {}) == (
                "ses-script", {"session": "ses-script"}, None,
            )
            try:
                manager.prepare_tool_request(token, "start_session", {})
            except ComputerScriptSessionError as exc:
                tool_code = exc.code
            try:
                manager.prepare_tool_request(
                    token,
                    "list_apps",
                    {"session": "other-session"},
                )
            except ComputerScriptSessionError as exc:
                session_code = exc.code
            prepared_session, prepared_arguments, desktop_owner = manager.prepare_tool_request(
                token,
                "double_click",
                {
                    "pid": 41,
                    "window_id": 9,
                    "element_token": "el-1",
                },
            )
            return tool_code, session_code, (
                f"{prepared_session}:{prepared_arguments['element_token']}"
            ), desktop_owner
        finally:
            manager.close_all()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    assert asyncio.run(exercise()) == (
        "invalid_computer_script_tool",
        "session_argument_forbidden",
        "ses-script:el-1",
        None,
    )


def test_desktop_script_tools_are_handle_free_but_still_pass_owner_admission() -> None:
    from core.computer_script_handles import bind_handle_to_request, script_tool_requires_handle
    from core.computer_desktop import DESKTOP_TOOLS

    for tool in DESKTOP_TOOLS:
        assert script_tool_requires_handle(tool) is False
        bind_handle_to_request(None, tool, {})


def test_script_request_body_is_bounded_before_admission(
    monkeypatch,
) -> None:
    async def exercise(chunked: bool) -> tuple[int, dict, list[tuple[str, dict]]]:
        calls: list[tuple[str, dict]] = []

        class ComputerServer:
            async def call_tool(self, name: str, arguments: dict, **_kwargs) -> dict:
                calls.append((name, arguments))
                return _structured({})

        controller = SimpleNamespace(
            computer_use_server=ComputerServer(),
            computer_script_sessions=None,
            controller_id="controller-test",
            _session_id_from_context=lambda _context: None,
        )
        app = internal_server.create_app(controller)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            if chunked:

                async def chunks():
                    yield b"{"
                    yield b"x" * 64

                response = await client.post(
                    "/internal/computer-script/request",
                    content=chunks(),
                    headers={"Content-Type": "application/json"},
                )
            else:
                response = await client.post(
                    "/internal/computer-script/request",
                    content=b"x" * 65,
                    headers={"Content-Type": "application/json"},
                )
        return response.status_code, response.json(), calls

    monkeypatch.setattr(
        internal_server,
        "_COMPUTER_SCRIPT_REQUEST_MAX_BYTES",
        64,
    )
    for chunked in (False, True):
        status, payload, calls = asyncio.run(exercise(chunked))
        assert status == 413
        assert payload == {
            "ok": False,
            "error": "computer_script_request_too_large",
            "params": {"limit_bytes": 64},
            "dispatched": False,
        }
        assert calls == []


def test_script_routes_reject_an_old_turn_before_reaching_computer_server() -> None:
    async def exercise() -> tuple[dict, dict, list[tuple[str, dict, object]]]:
        calls: list[tuple[str, dict, object]] = []

        class ComputerServer:
            async def call_tool(
                self,
                name: str,
                arguments: dict,
                *,
                desktop_authorized=None,
                handle_descriptor=None,
            ) -> dict:
                del desktop_authorized
                calls.append((name, arguments, handle_descriptor))
                return _structured({"windows": []})

        controller = SimpleNamespace(
            computer_use_server=ComputerServer(),
            computer_script_sessions=None,
            controller_id="controller-test",
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        app = internal_server.create_app(controller)
        first_task = asyncio.create_task(asyncio.sleep(60))
        controller.session_turns.in_flight["ses-script"] = session_turns.Turn(
            task=first_task,
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        transport = httpx.ASGITransport(app=app)
        second_task = asyncio.create_task(asyncio.sleep(60))
        try:
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                opened = await client.post(
                    "/internal/computer-script/open",
                    json={
                        "caller_session_id": "ses-script",
                        "timeout_seconds": 30,
                    },
                )
                token = opened.json()["connection_token"]
                success = await client.post(
                    "/internal/computer-script/request",
                    json={
                        "connection_token": token,
                        "tool": "list_windows",
                        "arguments": {"pid": 41},
                        "descriptor": {
                            "kind": "app",
                            "pid": 41,
                            "bundle_id": "com.apple.mail",
                            "name": None,
                        },
                    },
                )
                controller.session_turns.in_flight["ses-script"] = session_turns.Turn(
                    task=second_task,
                    context=_context("turn-2"),
                    logical_turn_id="turn-2",
                )
                stale = await client.post(
                    "/internal/computer-script/request",
                    json={
                        "connection_token": token,
                        "tool": "list_windows",
                        "arguments": {"pid": 41},
                        "descriptor": {
                            "kind": "app",
                            "pid": 41,
                            "bundle_id": "com.apple.mail",
                            "name": None,
                        },
                    },
                )
            return success.json(), stale.json(), calls
        finally:
            controller.computer_script_sessions.close_all()
            first_task.cancel()
            second_task.cancel()
            for task in (first_task, second_task):
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    success, stale, calls = asyncio.run(exercise())
    assert success["ok"] is True
    assert stale["error"] == "script_turn_ended"
    assert stale["dispatched"] is False
    assert calls == [
        (
            "list_windows",
            {"pid": 41, "session": "ses-script"},
            {
                "kind": "app",
                "pid": 41,
                "bundle_id": "com.apple.mail",
                "name": None,
            },
        ),
    ]


def test_driver_retired_session_keeps_cli_working_after_scripts_and_turns(
    tmp_path,
) -> None:
    """A script ending, or a Turn ending, never leaves Computer Use dead.

    Live acceptance: a script waited 300 s and timed out;
    the driver's five-minute idle TTL had retired the named session meanwhile,
    and every later CLI call in that Avibe Session, in this Turn and the next,
    was refused with "session has ended". Here the fake driver retires the name
    at those same points and each following CLI observe must still succeed.
    """

    from core.computer_server import ComputerUseServer
    from core.computer_use import ComputerUseStatus
    from tests.test_computer_server import DriverSessionUpstream, _state

    async def exercise() -> tuple[list[dict], list[str]]:
        state_path, state = _state(tmp_path)
        driver = DriverSessionUpstream()
        controller = SimpleNamespace(
            computer_use_server=ComputerUseServer(
                state_path=state_path,
                status_reader=lambda: ComputerUseStatus("ready", None, state),
                upstream_factory=lambda _state: asyncio.sleep(0, result=driver),
            ),
            computer_script_sessions=None,
            controller_id="controller-test",
            _session_id_from_context=lambda context: context.platform_specific[
                "agent_session_id"
            ],
        )
        app = internal_server.create_app(controller)
        tasks = [asyncio.create_task(asyncio.sleep(60)) for _ in range(2)]
        controller.session_turns.in_flight["ses-script"] = session_turns.Turn(
            task=tasks[0],
            context=_context("turn-1"),
            logical_turn_id="turn-1",
        )
        outcomes: list[dict] = []
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:

                async def open_script(timeout_seconds: float) -> str:
                    opened = await client.post(
                        "/internal/computer-script/open",
                        json={
                            "caller_session_id": "ses-script",
                            "timeout_seconds": timeout_seconds,
                        },
                    )
                    return opened.json()["connection_token"]

                async def script_observe(token: str) -> dict:
                    response = await client.post(
                        "/internal/computer-script/request",
                        json={
                            "connection_token": token,
                            "tool": "list_apps",
                            "arguments": {},
                            "descriptor": None,
                        },
                    )
                    return response.json()

                async def cli_observe() -> dict:
                    response = await client.post(
                        "/internal/computer-use",
                        json={
                            "caller_session_id": "ses-script",
                            "tool": "list_apps",
                            "arguments": {},
                        },
                    )
                    return response.json()

                # 1. A script times out (e.g. waiting on an unanswered confirm).
                timed_out = await open_script(0.05)
                outcomes.append(await script_observe(timed_out))
                await asyncio.sleep(0.1)
                outcomes.append(await script_observe(timed_out))
                driver.expire_idle("ses-script")
                outcomes.append(await cli_observe())

                # 2. A script succeeds and closes its connection.
                succeeded = await open_script(30)
                outcomes.append(await script_observe(succeeded))
                closed = await client.post(
                    "/internal/computer-script/close",
                    json={"connection_token": succeeded},
                )
                assert closed.json() == {"ok": True, "closed": True}
                driver.expire_idle("ses-script")
                outcomes.append(await cli_observe())

                # 3. The next Turn of the same Avibe Session.
                controller.session_turns.in_flight["ses-script"] = session_turns.Turn(
                    task=tasks[1],
                    context=_context("turn-2"),
                    logical_turn_id="turn-2",
                )
                driver.expire_idle("ses-script")
                outcomes.append(await cli_observe())
                outcomes.append(await cli_observe())
        finally:
            controller.computer_script_sessions.close_all()
            for task in tasks:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        names = [params["name"] for _method, params in driver.calls]
        return outcomes, names

    outcomes, names = asyncio.run(exercise())
    (
        script_first,
        script_late,
        cli_after_timeout,
        script_ok,
        cli_after_success,
        cli_next_turn,
        cli_next_turn_again,
    ) = outcomes
    assert script_first["ok"] is True
    assert script_late["error"] == "script_timeout"
    assert script_ok["ok"] is True
    for cli in (cli_after_timeout, cli_after_success, cli_next_turn, cli_next_turn_again):
        assert cli["ok"] is True, cli
        assert cli["session_id"] == "ses-script"
    assert names == [
        "start_session",
        "list_apps",  # script, before its timeout
        "list_apps",  # CLI: refused, the driver retired the name
        "start_session",
        "list_apps",
        "list_apps",  # successful script
        "list_apps",  # CLI after the script closed: refused
        "start_session",
        "list_apps",
        "list_apps",  # next Turn: refused
        "start_session",
        "list_apps",
        "list_apps",  # still the same live driver session
    ]
