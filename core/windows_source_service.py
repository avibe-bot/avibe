"""Controller-only ownership of Windows source lifetimes and one-use receivers.

This endpoint cannot relay a delivery, start a caller-supplied executable or
open a caller-supplied source envelope. A tool cannot supply a lifetime handle.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
import time
from typing import BinaryIO, Iterator

from sqlalchemy import select
from sqlalchemy.engine import Engine

from core.windows_source_process import HelperProcess
from storage import vault_sources as store
from storage.models import state_meta, vault_sources as accounts
from storage.vault_service import SourceError
from vibe import windows_source as wire


def _id(value: object) -> str:
    if not isinstance(value, str) or not store.SOURCE_ID.fullmatch(value):
        raise SourceError("failed")
    return value


@dataclass(eq=False, repr=False)
class _Admission:
    source: str


@dataclass(eq=False, repr=False)
class _Child:
    source: str
    writer: BinaryIO
    launched: threading.Event = field(default_factory=threading.Event)
    process: HelperProcess | None = None
    once: str | None = None
    waiting: threading.Lock = field(default_factory=threading.Lock)


class SourceSessions:
    """One per controller; never constructed by the UI or command process."""

    def __init__(self):
        self._guard = threading.RLock()
        self._starts = [threading.Lock() for _ in range(64)]
        self._receivers: dict[str, tuple[dict, str]] = {}
        self._children: set[_Child] = set()
        self._pending: set[_Admission] = set()
        self._retiring: set[str] = set()
        self._stopped = False
        self._resets = 0
        self._digest: str | None = None

    def reap(self) -> None:
        """Release handles for helpers that ended on their own idle/age limit."""
        with self._guard:
            for child in list(self._children):
                if not child.launched.is_set() or not child.waiting.acquire(blocking=False):
                    continue
                try:
                    if child.process is None or child.process.exited():
                        self._close(child)
                finally:
                    child.waiting.release()

    def _close(self, child: _Child) -> None:
        child.writer.close()
        if child.process is not None:
            child.process.close()
        self._children.remove(child)

    def retire(self, source: str | None = None, *, once: str | None = None, stop: bool = False) -> None:
        """Signal even a launch in progress or an occupied pipe; verify actual exit."""
        with self._guard:
            if source is None:
                self._resets += 1
                self._pending.clear()
                self._stopped |= stop
                self._receivers.clear()
            elif once is None:
                self._pending = {ticket for ticket in self._pending if ticket.source != source}
                self._receivers.pop(source, None)
            children = [child for child in self._children if (source is None or child.source == source)
                        and (once is None or child.once == once)]
        try:
            self._wait_for_exit(children)
            if source is None:
                with self._guard:
                    self._digest = None
        finally:
            if source is None:
                with self._guard:
                    self._resets -= 1

    def _wait_for_exit(self, children: list[_Child]) -> None:
        for child in children:
            child.writer.close()
        end = time.monotonic() + 10
        for child in children:
            if not child.launched.wait(max(0.0, end - time.monotonic())):
                raise SourceError("failed")
            # Wait on the pinned handle, not the PID, outside the global lock.
            with child.waiting:
                with self._guard:
                    if child not in self._children:
                        continue
                remaining = max(0, int((end - time.monotonic()) * 1000))
                if child.process is not None and not child.process.exited(remaining):
                    raise SourceError("failed")
                with self._guard:
                    self._close(child)

    def _check(self, ticket: _Admission) -> None:
        if self._stopped or ticket not in self._pending:
            raise SourceError("agent_required")

    @contextmanager
    def _admit(self, sid: str) -> Iterator[_Admission]:
        # Register BEFORE waiting or reading SQL. A disconnect invalidates the
        # old waiters even if the same source id is subsequently enrolled again.
        ticket = _Admission(sid)
        gate = self._starts[int(sid[:2], 16) % len(self._starts)]
        with self._guard:
            if self._stopped or self._resets or sid in self._retiring:
                raise SourceError("agent_required")
            self._pending.add(ticket)
        try:
            if not gate.acquire(timeout=5):
                raise SourceError("busy")
            try:
                with self._guard:
                    self._check(ticket)
                yield ticket
            finally:
                gate.release()
        finally:
            with self._guard:
                self._pending.discard(ticket)

    def _launch(self, engine: Engine, pair: wire.Pair, ticket: _Admission, packet: dict) -> dict:
        from vibe.vault_sources import _record_costs

        sid = ticket.source
        with self._guard:
            self._check(ticket)
            self.reap()
            reader, writer = wire.pipe()
            child = _Child(sid, writer)
            self._children.add(child)
        try:
            with reader:
                frame = wire.exchange(pair, packet, lifetime=reader)
            _record_costs(engine, {sid}, frame)
            if frame.get("ok") is True:
                result = frame["result"]
                if packet["type"] == "source.connect" or result["started"] is True:
                    child.process = HelperProcess(result.pop("pid"), pair.image)
                    if result.get("once") is not None:
                        child.once = _id(result["once"])
            with self._guard:
                self._check(ticket)
                if child.writer.closed:
                    raise SourceError("not_found")
            return frame
        except BaseException:
            child.writer.close()
            raise
        finally:
            child.launched.set()
            self.reap()

    def handle(self, engine: Engine | None, request: dict) -> dict:
        """Called off the controller loop on authenticated local IPC only."""
        try:
            return self._handle(engine, request)
        except SourceError as exc:
            return {"ok": False, "code": exc.code}
        except Exception:
            # Validation, process and database errors may contain request data.
            return {"ok": False, "code": "failed"}

    def _handle(self, engine: Engine | None, request: dict) -> dict:
        op = request["type"]
        if op == "source.reset" and set(request) == {"type"}:
            self.retire()
            return {"ok": True, "result": {}}
        sid = _id(request["source_id"])
        if op == "source.release" and set(request) == {"type", "source_id", "once"}:
            self.retire(sid, once=_id(request["once"]))
            return {"ok": True, "result": {}}
        if engine is None:
            raise SourceError("failed")
        if op == "source.forget" and set(request) == {"type", "source_id"}:
            with self._guard:
                if sid in self._retiring:
                    raise SourceError("busy")
                self._retiring.add(sid)
            try:
                with engine.connect() as conn:
                    if conn.scalar(select(accounts.c.source_id).where(accounts.c.source_id == sid)):
                        raise SourceError("failed")
                self.retire(sid)
                return wire.exchange(wire.verified_pair(), request)
            finally:
                with self._guard:
                    self._retiring.discard(sid)
        if op not in {"source.challenge", "source.connect", "source.ensure"}:
            raise SourceError("wrong_kind")
        from vibe.binding_admission import reset_in_progress

        with self._admit(sid) as ticket:
            # Reset spans several journaled phases. Closing the current set of
            # writers must not enable a new one before the home is detached.
            if reset_in_progress():
                raise SourceError("agent_required")
            pair = wire.verified_pair()
            if request["generation"] != pair.launch.sha256:
                raise SourceError("helper_unavailable")
            with self._guard:
                self._check(ticket)
                changed = self._digest is not None and self._digest != pair.launch.sha256
                if not changed:
                    self._digest = pair.launch.sha256
            if changed:
                # A manual path switch can skip install activation. Do not use
                # the old pipe, even when the two binaries pin the same helper.
                self.retire()
                raise SourceError("helper_unavailable")
            with engine.connect() as conn:
                enrolled = conn.scalar(select(accounts.c.source_id).where(accounts.c.source_id == sid))
                retiring = conn.scalar(select(state_meta.c.key).where(state_meta.c.key == store.FORGET_KEY + sid))
                if retiring or bool(enrolled) != (op == "source.ensure"):
                    raise SourceError("not_found")
                if op == "source.ensure":
                    if set(request) != {"type", "source_id", "generation"}:
                        raise SourceError("failed")
                    sealed = store.envelope(conn, sid)
            if op == "source.ensure":
                if sealed.get("scheme") != "machine-dpapi-aesgcm-v1":
                    raise SourceError("cannot_open")
                return self._launch(engine, pair, ticket, {"type": op, "envelope": sealed})
            keys = {"type", "source_id", "generation", "binding", "replaces", "approval"}
            if set(request) != (keys if op == "source.challenge" else keys | {"blind_box"}):
                raise SourceError("failed")
            approval = request["approval"]
            if (not isinstance(approval, dict) or set(approval) != {"nonce", "expires_at_unix"}
                    or not isinstance(request["binding"], str) or not request["binding"]
                    or type(approval["expires_at_unix"]) is not int
                    or not int(time.time()) < approval["expires_at_unix"] <= int(time.time()) + 300):
                raise SourceError("failed")
            if request["replaces"] is not None and _id(request["replaces"]) == sid:
                raise SourceError("failed")
            binding = {k: request[k] for k in ("approval", "generation", "binding", "replaces")}
            packet = {"type": op, "source_id": sid, "approval": approval}
            if op == "source.challenge":
                frame = wire.exchange(pair, packet)
                if frame["ok"]:
                    result = frame["result"]
                    protected = result.pop("protected_receiver")
                    with self._guard:
                        self._check(ticket)
                        now = int(time.time())
                        self._receivers = {s: v for s, v in self._receivers.items()
                                           if v[0]["approval"]["expires_at_unix"] > now}
                        if sid not in self._receivers and len(self._receivers) >= 256:
                            raise SourceError("busy")
                        self._receivers[sid] = binding, protected
                    return {"ok": True, "result": {k: result[k] for k in ("public_key", "fingerprint")}}
                return frame
            with self._guard:
                self._check(ticket)
                pending = self._receivers.pop(sid, None)
            if not pending or pending[0] != binding:
                raise SourceError("failed")
            packet.update(blind_box=request["blind_box"], protected_receiver=pending[1])
            return self._launch(engine, pair, ticket, packet)
