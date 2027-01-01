"""A Session keeps its computer when the proxy between Avibe and the driver is a new one.

``Driver`` answers as cua-driver 0.31.0 does: a name belongs to the proxy that
began it and ends with that proxy. Nobody else may begin it again, and
``start_session`` refuses alike whether its owner still lives or is gone. Every
other call says of an ended name that it has ended, whoever asks. The shapes
below are what the signed 3.3.1rc4 driver answered on macOS 26.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core import computer_server
from core.computer_server import ComputerUseServer
from core.computer_use import ComputerUseStatus
from tests.test_computer_server import FakeUpstream, _state, driver_session_ended_refusal

def not_yours(tool: str) -> dict[str, Any]:
    """The refusal of a name that belongs to another proxy.

    An ordinary call carries the code ``session_ended`` here although the owner
    lives; only the words tell it from a name that is over.
    """

    message = "session is not available to this transport"
    structured: dict[str, Any] = {"status": "refused", "refusal": {"code": "session_ended", "message": message}}
    if tool == "start_session":
        structured = {"code": "session_unavailable"}
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": message}], "isError": True, "structuredContent": structured},
    }


class Driver:
    def __init__(self) -> None:
        self.owners: dict[str, Proxy] = {}
        self.ended: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.proxies: list[Proxy] = []
        self.learns_after = 0.0
        self.refuses_every_start = False

    async def connect(self, _state: Any) -> "Proxy":
        self.proxies.append(Proxy(self))
        return self.proxies[-1]

    def starts(self) -> list[str]:
        return [name for tool, name in self.calls if tool == "start_session"]


class Proxy(FakeUpstream):
    def __init__(self, driver: Driver) -> None:
        super().__init__()
        self.driver = driver
        self.blocked_tools = set()

    async def request(self, method: str, params: Any) -> dict[str, Any]:
        tool, name = params["name"], params["arguments"].get("session")
        driver = self.driver
        driver.calls.append((tool, name))
        if tool == "start_session":
            if driver.refuses_every_start or driver.owners.get(name, self) is not self:
                return not_yours(tool)
            driver.ended.discard(name)
        elif name in driver.ended:
            return driver_session_ended_refusal(tool, name)
        elif driver.owners.get(name, self) is not self:
            return not_yours(tool)
        driver.owners[name] = self
        return await super().request(method, params)

    def die(self) -> None:
        self.alive = False
        names = [name for name, owner in self.driver.owners.items() if owner is self]
        if self.driver.learns_after:
            asyncio.get_running_loop().call_later(self.driver.learns_after, self.driver.ended.update, names)
        else:
            self.driver.ended.update(names)

    async def close(self) -> None:
        await super().close()
        self.die()


@pytest.fixture
def driver() -> Driver:
    return Driver()


@pytest.fixture
def serve(tmp_path: Path, driver: Driver):
    state_path, state = _state(tmp_path)
    return lambda: ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=driver.connect,
    )


async def _look(server: ComputerUseServer, session: str) -> dict[str, Any]:
    return await server.call_tool("list_windows", {"session": session})


def _code(result: dict[str, Any]) -> str | None:
    return result["structuredContent"]["code"] if result.get("isError") else None


@pytest.mark.asyncio
@pytest.mark.parametrize("learns_after", [0.0, 0.12])
async def test_every_session_goes_on_after_the_proxy_has_died(serve, driver: Driver, learns_after: float) -> None:
    driver.learns_after = learns_after
    server = serve()
    for session in ("ses-a", "ses-b"):
        assert _code(await _look(server, session)) is None
    driver.proxies[0].die()

    for session in ("ses-a", "ses-b", "ses-a", "ses-c"):
        assert _code(await _look(server, session)) is None

    assert len(driver.proxies) == 2
    used = [name for tool, name in driver.calls if tool == "list_windows"]
    renamed_a, renamed_b, again, fresh = used[2:]
    assert renamed_a.startswith("ses-a-") and renamed_b.startswith("ses-b-")
    assert again == renamed_a
    assert fresh == "ses-c"


@pytest.mark.asyncio
async def test_a_session_goes_on_after_the_service_was_restarted_under_the_open_app(serve, driver: Driver) -> None:
    first = serve()
    assert _code(await _look(first, "ses-a")) is None
    await first.close()

    second = serve()
    assert _code(await _look(second, "ses-a")) is None
    assert _code(await _look(second, "ses-new")) is None


@pytest.mark.asyncio
async def test_a_name_that_a_living_proxy_holds_is_never_given_a_second_one(serve, driver: Driver, monkeypatch) -> None:
    monkeypatch.setattr(computer_server, "_NAME_RELEASE_SECONDS", 0.1)
    first, second = serve(), serve()
    assert _code(await _look(first, "ses-a")) is None

    assert _code(await _look(second, "ses-a")) == "session_unavailable"

    assert set(driver.starts()) == {"ses-a"}
    assert _code(await _look(first, "ses-a")) is None


@pytest.mark.asyncio
async def test_no_second_name_while_an_earlier_proxy_is_still_closing(serve, driver: Driver, monkeypatch) -> None:
    monkeypatch.setattr(computer_server, "_NAME_RELEASE_SECONDS", 5.0)
    server = serve()
    assert _code(await _look(server, "ses-a")) is None
    old, leaves = driver.proxies[0], asyncio.Event()
    close = old.close

    async def slow_close() -> None:
        old.die()  # The driver knows already; the process has not gone yet.
        await leaves.wait()
        await close()

    old.close = slow_close  # type: ignore[method-assign]
    closing = asyncio.create_task(server._discard_upstream(old))
    await asyncio.sleep(0)
    looking = asyncio.create_task(_look(server, "ses-a"))
    await asyncio.sleep(0.3)
    assert not looking.done()
    assert set(driver.starts()) == {"ses-a"}

    leaves.set()
    await closing
    assert _code(await looking) is None


@pytest.mark.asyncio
async def test_a_driver_that_refuses_every_name_is_asked_twice_and_no_more(serve, driver: Driver) -> None:
    server = serve()
    assert _code(await _look(server, "ses-a")) is None
    driver.proxies[0].die()
    driver.refuses_every_start = True
    driver.calls.clear()

    assert _code(await _look(server, "ses-a")) == "session_unavailable"

    assert len(driver.starts()) == 2
    assert driver.calls[-1][0] == "start_session"


@pytest.mark.asyncio
async def test_what_was_seen_under_the_old_name_must_be_seen_again(serve, driver: Driver) -> None:
    server = serve()
    window = {"session": "ses-a", "pid": 7, "window_id": 9}
    assert _code(await server.call_tool("get_window_state", window)) is None
    token = next(iter(server._sessions["ses-a"].element_token_windows))
    driver.proxies[0].die()

    assert _code(await server.call_tool("click", {**window, "x": 1, "y": 2})) == "observe_first"
    assert _code(await server.call_tool("click", {"session": "ses-a", "element_token": token})) == "observe_first"
    assert _code(await server.call_tool("get_window_state", window)) is None
    assert _code(await server.call_tool("click", {**window, "x": 1, "y": 2})) is None


@pytest.mark.asyncio
async def test_stop_and_the_end_of_a_session_keep_to_the_avibe_id(serve, driver: Driver) -> None:
    server = serve()
    assert _code(await _look(server, "ses-a")) is None
    driver.proxies[0].die()
    assert _code(await _look(server, "ses-a")) is None
    renamed = server._sessions["ses-a"].driver_name

    assert set(server._sessions) == {"ses-a"}
    assert _code(await server.retire_session("ses-a")) is None
    assert ("end_session", renamed) in driver.calls
    assert server._sessions == {}
