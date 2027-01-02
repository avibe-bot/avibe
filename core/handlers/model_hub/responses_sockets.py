"""Single-loop ownership of ephemeral native Responses sockets (no credential or transcript cache).

This layer has no route of its own. Admission belongs to the turn gateway and the engine wire decoder,
not to an association handle, client-supplied Source, provider event, or Source capability test.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
import json
import math
import secrets
from typing import TYPE_CHECKING

from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from core.agent_core.ai._common import PROVIDER_SILENCE_TIMEOUT_S
from .async_owner import run_owned_in_thread
from .native_content import PARENT_KEPT_SECONDS

if TYPE_CHECKING:
    from vibe.model_hub_runtime.native_responses_wire import Ready

NATIVE_PROTOCOL = "responses.native.v2"  # Required for this Hub; never offer a fallback dialect.


class NotSent(Exception):
    """No model frame was handed to this connection by this attempt."""


class AmbiguousWrite(Exception):
    """A model write was attempted. Never automatically replay on this signal."""


@dataclass(frozen=True, repr=False)
class Binding:
    session: str
    branch: str
    source: str
    credential_generation: str
    engine_generation: str
    engine_version: str  # From the same managed launch, never a client selector or capability proof.
    model: str
    routed_model: str
    # Part of the association, not a routing input. A suffix cannot change the prior create's pin contract.
    tool_policy: str = "functions"


@dataclass(frozen=True, repr=False)
class AuthorizedTurn:
    turn: str
    binding: Binding
    predecessor: str | None = None


@dataclass(frozen=True, repr=False)
class Parent:
    association: str
    response: str


@dataclass(frozen=True, repr=False)
class CommittedResponse:
    """Internal evidence from the engine-only decoder; never deserialize this type from a caller."""

    auth_index: str
    model: str
    generation: str
    response: str


@dataclass(eq=False, repr=False)
class _Entry:
    binding: Binding
    association: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    socket: ClientConnection | None = None
    ready: Ready | None = None
    committed: CommittedResponse | None = None
    committed_turn: str | None = None
    holder: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    idle_deadline: float = 0
    disconnect: asyncio.Task | None = None


def _identifier(value: object) -> bool:
    # The association table retains only bounded metadata, not arbitrary error or frame bodies.
    return isinstance(value, str) and 0 < len(value) <= 1024 and value == value.strip()


class ResponsesSocketPool:
    """One exclusive checkout per Session; no wait queue. Count reservations *before* opening sockets."""

    def __init__(self, *, capacity: int = 32, idle_seconds: float = PARENT_KEPT_SECONDS) -> None:
        if capacity < 1 or not math.isfinite(idle_seconds) or idle_seconds <= 0:
            raise ValueError("invalid socket pool limit")
        self._capacity = capacity
        self._idle = idle_seconds
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._closed = False

    def _drop(self, entry: _Entry) -> None:
        if self._entries.get(entry.binding.session) is not entry:
            return
        del self._entries[entry.binding.session]
        if entry.expiry is not None:
            entry.expiry.cancel()
        if entry.disconnect is not None and entry.disconnect is not asyncio.current_task():
            entry.disconnect.cancel()
        if entry.socket is not None:
            # Immediate local retirement. Don't wait for a dead peer's close handshake to return capacity.
            entry.socket.transport.abort()
        entry.committed = None

    async def _watch_disconnect(self, entry: _Entry, socket: ClientConnection) -> None:
        await socket.wait_closed()
        if entry.holder is None:
            self._drop(entry)
        # A busy reader owns teardown and the slot until its context exits. recv() wakes on loss.

    def _retire(self, entry: _Entry) -> None:
        if self._entries.get(entry.binding.session) is entry:
            if entry.holder is not None and entry.holder is not asyncio.current_task():
                entry.holder.cancel()
            self._drop(entry)

    def invalidate(self, session: str) -> None:
        """An independently observed failover, transcript cut, or fallback invalidates this Session's parent."""
        entry = self._entries.get(session)
        if entry is not None:
            self._retire(entry)

    def close(self) -> None:
        self._closed = True
        for entry in tuple(self._entries.values()):
            self._retire(entry)

    @contextmanager
    def turn(
        self, authorize: Callable[[], AuthorizedTurn | None], parent: Parent | None = None
    ) -> Iterator[SocketTurn]:
        grant = authorize()
        if (
            self._closed
            or grant is None
            or not _identifier(grant.turn)
            or not all(_identifier(getattr(grant.binding, f.name)) for f in fields(Binding))
        ):
            raise NotSent
        binding = grant.binding
        entry = self._entries.get(binding.session)
        if entry is not None and entry.holder is not None:
            raise NotSent
        loop = asyncio.get_running_loop()
        if entry is not None and entry.idle_deadline <= loop.time():
            self._drop(entry)
            entry = None
        if parent is not None:
            # Never open a socket for a delta or discard another owner's connection on a handle mismatch.
            if (
                entry is None
                or entry.binding != binding
                or entry.association != parent.association
                or entry.committed is None
                or entry.committed_turn not in (grant.turn, grant.predecessor)
                or entry.committed.response != parent.response
            ):
                raise NotSent
            if entry.socket is None or entry.socket.state is not State.OPEN:
                self._drop(entry)
                raise NotSent
        else:
            # A self-contained replacement always starts a fresh connection, even with unchanged routing.
            if entry is not None:
                self._drop(entry)
            if len(self._entries) >= self._capacity:
                victim = next((v for v in self._entries.values() if v.holder is None), None)
                if victim is None:
                    raise NotSent
                self._drop(victim)
            entry = self._entries[binding.session] = _Entry(binding)
        if entry.expiry is not None:
            entry.expiry.cancel()
            entry.expiry = None
        entry.holder = asyncio.current_task()
        # Active I/O is bounded by silence and caller cancellation, not elapsed turn time.
        work = SocketTurn(self, entry, authorize, grant)
        entry.committed = None  # consume the parent; an exception, partial stream or cancellation retires it
        try:
            yield work
        except BaseException:
            self._drop(entry)
            raise
        else:
            if entry.committed is None or entry.socket is None or entry.socket.state is not State.OPEN:
                self._drop(entry)
            elif self._entries.get(binding.session) is entry:
                self._entries.move_to_end(binding.session)
                entry.idle_deadline = loop.time() + self._idle
                entry.expiry = loop.call_at(entry.idle_deadline, self._drop, entry)
        finally:
            entry.holder = None
            work._active = False


class SocketTurn:
    def __init__(
        self,
        pool: ResponsesSocketPool,
        entry: _Entry,
        authorize: Callable[[], AuthorizedTurn | None],
        grant: AuthorizedTurn,
    ) -> None:
        self._pool = pool
        self._entry = entry
        self._authorize = authorize
        self._grant = grant
        self._parent = entry.committed
        self._attempted = False
        self._finished = False
        self._active = True

    def _owned(self) -> bool:
        return (
            self._active
            and not self._pool._closed
            and self._entry.holder is asyncio.current_task()
            and self._pool._entries.get(self._grant.binding.session) is self._entry
        )

    def attach(self, socket: ClientConnection) -> None:
        """Adopt a supervisor-routed socket only after exact protocol negotiation."""
        if self._attempted:
            socket.transport.abort()
            raise AmbiguousWrite
        if (
            not self._owned()
            or self._parent is not None
            or self._entry.socket is not None
            or socket.subprotocol != NATIVE_PROTOCOL
            or socket.state is not State.OPEN
        ):
            socket.transport.abort()
            raise NotSent
        self._entry.socket = socket
        self._entry.disconnect = asyncio.create_task(self._pool._watch_disconnect(self._entry, socket))

    @property
    def attempted(self) -> bool:
        return self._attempted

    @property
    def ready(self) -> Ready | None:
        return self._entry.ready

    def bind_ready(self, ready: Ready) -> None:
        if (not self._owned() or self._attempted or self.ready is not None or self._entry.socket is None
                or ready.model != self._grant.binding.routed_model):
            raise NotSent
        self._entry.ready = ready

    async def send_create(self, frame: dict, *, recheck=None) -> None:
        if self._attempted:
            raise AmbiguousWrite
        socket = self._entry.socket

        def encode() -> bytes:
            # Validate the outbound operation, not an upstream error envelope.
            match frame:
                case {"type": "response.create", "model": model} if model == self._grant.binding.routed_model:
                    pass
                case _:
                    raise NotSent
            if (
                "previous_response_id" in frame
                if self._parent is None
                else frame.get("previous_response_id") != self._parent.response
            ):
                raise NotSent
            try:
                wire = json.dumps(frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            except (TypeError, ValueError, RecursionError):
                raise NotSent from None
            if len(wire) > 64 << 20:
                raise NotSent
            return wire

        if not self._owned() or socket is None or self.ready is None:
            raise NotSent
        wire = await run_owned_in_thread(encode)
        if recheck is not None:
            await recheck()
        # Authorization may change during dial, preparation or scheduling. No await between this decision and send.
        if not self._owned() or self._authorize() != self._grant or socket.state is not State.OPEN:
            raise NotSent
        # send() can block in transport flow control after writing bytes. Abort this
        # connection to wake its drain waiter; don't schedule send in a new task
        # between the final authority check and the actual start of the write.
        expired = False

        def abort_upload() -> None:
            nonlocal expired
            expired = True
            socket.transport.abort()

        timer = asyncio.get_running_loop().call_later(PROVIDER_SILENCE_TIMEOUT_S, abort_upload)
        self._attempted = True
        try:
            await socket.send(wire, text=True)
            if expired:  # connection_lost(None) can wake drain without an exception
                raise AmbiguousWrite("upload_silent")
        except (ConnectionClosed, OSError):
            raise AmbiguousWrite("upload_silent" if expired else "upload_closed") from None
        finally:
            timer.cancel()

    async def receive(self, seconds: float = PROVIDER_SILENCE_TIMEOUT_S) -> str | bytes:
        if not self._owned() or not self._attempted or self._entry.socket is None:
            raise RuntimeError("not an active model write")
        try:
            return await asyncio.wait_for(self._entry.socket.recv(), timeout=seconds)
        except asyncio.TimeoutError:
            raise AmbiguousWrite("silent") from None
        except (ConnectionClosed, OSError):
            raise AmbiguousWrite("closed") from None

    def commit(self, terminal_response: str, receipt: CommittedResponse) -> Parent | None:
        """Match a decoded engine commit against the independently completed provider stream and launch."""
        if self._finished or not self._owned() or not self._attempted:
            return None
        self._finished = True
        if (
            not _identifier(terminal_response)
            or receipt.response != terminal_response
            or self.ready is None
            or receipt.auth_index != self.ready.auth_index
            or receipt.model != self.ready.model
            or receipt.generation != self.ready.generation
            or not _identifier(receipt.generation)
            or self._authorize() != self._grant
            or (
                self._parent is not None
                and (receipt.generation != self._parent.generation or receipt.response == self._parent.response)
            )
        ):
            return None
        self._entry.committed = receipt
        self._entry.committed_turn = self._grant.turn
        return Parent(self._entry.association, receipt.response)
