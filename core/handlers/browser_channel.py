"""Controller-owned browser connections and handover settlement."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
import hmac
import logging
import secrets
from sqlite3 import Error as SQLiteError
import time

from anyio import CancelScope
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from config.v2_config import V2Config
from core import device_channel_release
from core.browser_channel_contract import TICKET_TTL, Click, HoldProof, SnapshotResult, consent_digest
from core.browser_tab_holds import BROWSER_DEVICE_KIND, BrowserHold, BrowserHoldEnd, BrowserHoldError, BrowserLink, BrowserTabHoldService
from core.caller_context import CallerContext
from core.handlers import devices
from core.handlers.model_hub.async_owner import await_owned_task
from core.mobile_health_contract import MobileError
from storage import browser_handover as store, device_channel_registry as registry, workbench_sessions_service as sessions
from storage import browser_handover_grants as grants, browser_handover_receipts as receipts, message_deliveries as deliveries
from storage.models import browser_account_links, message_deliveries, session_turns
from storage.remote_access_authorization_service import instance_binding_generation, load_scoped_in_transaction
from storage.resource_access_service import resolve_resource_access_context
from storage.rooms import card_stands_in, card_topic, card_topic_unnamed
from vibe.authorization import AuthorizationContext, instance_owner_context
from vibe.remote_access import accepted_link_account_context

REQUEST_TTL = 5 * 60
ACCOUNT_RECHECK_LEAD = 6
ACCOUNT_REFRESH_TIMEOUT = 5.0
ACCOUNT_RETRY_DELAY = 2.0
SNAPSHOT_TIMEOUT = 18.0
SNAPSHOT_RECONNECT_WAIT = 5.0
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReplyWait:
    hold_id: str
    started_at: datetime


ACCOUNT_IDLE_MAX_AGE = 60.0
ACCOUNT_IDLE_RECHECK_LEAD = 10.0
ACCOUNT_ACTIVE_MAX_AGE = 20.0
ACCOUNT_OPERATION_MAX_AGE = 10.0


@dataclass(frozen=True)
class AccountGrant:
    binding_id: str
    key_version: int
    receipt_id: str
    session_id: str
    authority: AuthorizationContext
    checked_at: float  # Monotonic start of the last successful service check.
    key_fingerprint: str = ""


@dataclass(frozen=True)
class Admission:
    owner: registry.Owner
    link: BrowserLink
    credential_hash: str = field(repr=False)
    account: AccountGrant | None = field(default=None, compare=False, repr=False)

    @property
    def scope(self):
        return self.owner.instance, self.owner.binding, self.owner.pairing_epoch


@dataclass(eq=False)
class PendingSnapshot:
    hold_id: str
    operation_id: str
    session_id: str
    chain: str
    deadline: float
    result: asyncio.Future[SnapshotResult | str] = field(repr=False)
    parked: bool = False  # The stream has not released readable custody yet.

    def frame(self):
        return {"type": "browser.read", "hold_id": self.hold_id, "operation_id": self.operation_id, "kind": "snapshot"}


@dataclass(frozen=True)
class ReleasedCustody:
    hold_id: str
    # The connection fixes the account/link boundary; each writer checks it
    # independently. Successor references do not change the peer's custody.
    session_id: str
    owner_turn_id: str
    wait_started_at: str | None

    @property
    def waiting(self) -> bool:
        return self.wait_started_at is not None

    @classmethod
    def from_row(cls, row):
        return cls(row["id"], row["session_id"], row["owner_turn_id"], row["wait_started_at"])


class PendingRecovery(dict):
    """A withdrawal fences only the operation present when it was created."""

    def __init__(self, frame, snapshot: PendingSnapshot | None):
        super().__init__(frame)
        self.operation_id = snapshot.operation_id if snapshot is not None else None


class CustodyProjection(dict):
    """A stream marker whose revision stays local."""

    def __init__(self, frame, revision):
        super().__init__(frame)
        self.revision = revision


@dataclass
class Connection:
    id: str
    admission: Admission
    frames: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    hold: BrowserHold | None = None
    request_id: str | None = None
    member: str | None = None
    wait: ReplyWait | None = None
    snapshot: PendingSnapshot | None = field(default=None, repr=False)
    dropped: int = 0
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    terminal_code: str | None = None
    pending_offers: dict[str, int] = field(default_factory=dict, repr=False)
    deferred_offers: set[str] = field(default_factory=set, repr=False)
    account_changed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    account_refresh: asyncio.Task[None] | None = field(default=None, repr=False)
    predecessor_hold_id: str | None = None
    recovered_hold_id: str | None = None
    verified_hold_id: str | None = None
    authority_paused: bool = False
    retained_hold_id: str | None = None
    custody_projection: ReleasedCustody | None = None
    deferred_hold_id: str | None = None
    pending_proof_reply: str | None = None


_ACCOUNT_HOLD_FIELDS = ("predecessor_hold_id", "retained_hold_id", "verified_hold_id", "recovered_hold_id")
class BrowserChannel:
    def __init__(self, receiving_turn_live: Callable[[str, str], bool], *, generation=None):
        self._receiving_turn_live = receiving_turn_live
        self.generation = device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL if generation is None else generation
        self._lock = asyncio.Lock()
        self._tickets: dict[str, tuple[float, Admission]] = {}
        self._connections: dict[str, Connection] = {}
        self._by_device: dict[str, Connection] = {}
        self.holds = BrowserTabHoldService(on_end=self._hold_ended)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: dict[tuple[str, str], set[str]] = {}
        self._grants_changed = asyncio.Event()

    async def capture_decision(self):
        # An embedded restart can replace the process's loaded choice while an
        # older request is still awaiting a worker. Use this service's choice.
        return await asyncio.to_thread(device_channel_release.capture_browser_decision, generation=self.generation)

    async def _write_operation(self, operation, *args, admission=None, **kwargs):
        account = bool(self.generation) if admission is None else admission.account is not None
        decision = await self.capture_decision() if account else None
        scope = admission.scope if admission is not None else (decision.scope if decision else None)
        return await _write(operation, *args, decision=decision, scope=scope, **kwargs)

    async def issue_ticket(self, credential: str) -> str:
        admission = await asyncio.to_thread(_admit_bearer, credential)
        return await self.issue_admission_ticket(admission)

    async def issue_admission_ticket(self, admission: Admission) -> str:
        async with self._lock:
            if admission.account is not None:
                await asyncio.to_thread(_require_connection, admission, generation=self.generation)
            now = time.monotonic()
            # Each link has at most one live offer. Remove expired offers as new ones arrive.
            self._tickets = {
                ticket: (deadline, prior) for ticket, (deadline, prior) in self._tickets.items()
                if deadline > now and prior.link.device_id != admission.link.device_id
            }
            ticket = secrets.token_urlsafe(32)
            self._tickets[registry.digest(ticket)] = (now + TICKET_TTL, admission)
            return ticket

    async def supervise_account(self, connection: Connection) -> None:
        while self._account_connection_live(connection):
            connection.account_changed.clear()
            async with self._lock:
                await self._project_ended(connection)
                if not self._account_connection_live(connection) or (grant := connection.admission.account) is None:
                    return
            due = grant.checked_at + _account_recheck_interval(connection)
            retry = time.monotonic() + ACCOUNT_RETRY_DELAY
            if connection.authority_paused:
                due = retry
            elif connection.deferred_hold_id or connection.deferred_offers:
                due = min(due, retry)
            delay = due - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(connection.account_changed.wait(), delay)
                    continue
                except asyncio.TimeoutError:
                    pass
            try:
                await self._refresh_account(connection, grant)
            except MobileError:
                if not self._account_connection_live(connection):
                    return

    def _account_connection_live(self, connection: Connection) -> bool:
        return (self._connections.get(connection.id) is connection
                and not connection.closed.is_set() and connection.terminal_code is None)

    async def _fresh_account_for_operation(self, connection: Connection) -> bool:
        if (grant := connection.admission.account) is None:
            return False
        if not self._account_connection_live(connection):
            raise MobileError(connection.terminal_code or "browser_offline", 409)
        if connection.authority_paused:
            raise MobileError("authorization_unavailable", 503)
        if not _account_expired(connection.admission):
            return False
        await self._refresh_account(connection, grant)
        return True

    async def _refresh_account(self, connection: Connection, grant: AccountGrant) -> None:
        if not self._account_connection_live(connection):
            raise MobileError(connection.terminal_code or "browser_offline", 409)
        if connection.admission.account is not grant:
            return
        task = connection.account_refresh
        if task is None or task.done():
            task = connection.account_refresh = asyncio.create_task(self._run_account_refresh(connection, grant))
        # A cancelled CLI or stream consumer cannot cancel a shared check.
        await asyncio.shield(task)
        if not self._account_connection_live(connection):
            code = connection.terminal_code or "browser_offline"
            raise MobileError(code, {"invalid_link": 403, "authorization_unavailable": 503}.get(code, 409))
        if connection.authority_paused:
            raise MobileError("authorization_unavailable", 503)

    async def _run_account_refresh(self, connection: Connection, grant: AccountGrant) -> None:
        from core.handlers.browser_account_channel import BrowserLinkRevoked, BrowserRegistrationChanged, refresh_browser_account

        admission = connection.admission
        checked_at = account_checked_at()
        try:
            authority = await asyncio.wait_for(
                asyncio.to_thread(
                    refresh_browser_account, admission, grant.binding_id, grant.key_version, grant.receipt_id,
                    grant.session_id, generation=self.generation,
                ),
                timeout=ACCOUNT_REFRESH_TIMEOUT,
            )
        except (asyncio.TimeoutError, MobileError, OSError, SQLAlchemyError, SQLiteError, ValueError):
            # An unavailable read cannot revoke. The final check may still
            # prove a local revocation or a replacement registration.
            result_received, authority = False, None
        else:
            result_received = True

        async with self._lock:
            if not self._account_connection_live(connection) or connection.admission is not admission:
                return
            recovering = connection.authority_paused
            hold_id = connection.verified_hold_id
            deferred = hold_id is not None and connection.deferred_hold_id == hold_id
            try:
                row = await _write(
                    _apply_account_refresh, admission, generation=self.generation, checked_at=checked_at,
                    denied=result_received and authority is None, confirmed=authority is not None,
                    recovery_hold_id=hold_id if (recovering or deferred) and authority is not None else None,
                )
            except BrowserRegistrationChanged:
                await self._detach_locked(connection)
                return
            except BrowserLinkRevoked:
                result_received, authority = True, None
                row = None
            except (MobileError, OSError, SQLAlchemyError, SQLiteError):
                result_received, authority = False, None
                row = None

            if not result_received:
                if not connection.authority_paused:
                    connection.authority_paused = True
                    connection.recovered_hold_id = None
                    _cancel_snapshot(connection, "connection_interrupted")
                    self._send_recovery(connection, "pending", connection.verified_hold_id)
                    self._notify_grants_changed()
                return
            if authority is None:
                connection.terminal_code = "invalid_link"
                try:
                    await self._detach_locked(connection)
                except (OSError, SQLAlchemyError, SQLiteError):
                    logger.warning("Browser request cleanup failed after authorization check")
                return
            connection.admission = replace(admission, account=replace(grant, authority=authority, checked_at=checked_at))
            connection.authority_paused = False
            # The stream can park a read while this writer waits. Consume only
            # the custody check requested before the write, not a later one.
            if deferred:
                connection.deferred_hold_id = None
            if row is not None:
                if row["ended_reason"]:
                    self._clear_ended_grant(connection, row)
                elif _match_grant(row, connection.admission):
                    receivable = row["wait_started_at"] is not None or self._receiving_turn_live(
                        row["session_id"], row["owner_turn_id"],
                    )
                    if receivable:
                        self._queue_custody(connection, row, recovering=recovering)
                    elif deferred and not recovering and connection.custody_projection != ReleasedCustody.from_row(row):
                        self._send_recovery(connection, "pending", hold_id)
                        connection.recovered_hold_id = None
            self._retry_offers(connection)
            if recovering or deferred:
                self._notify_grants_changed()
            connection.account_changed.set()

    async def revoke_account(self, connection_id: str) -> None:
        from core.handlers.browser_account_channel import revoke_browser_link

        async with self._lock:
            connection = self._connections.get(connection_id)
            if connection is None or connection.admission.account is None:
                raise MobileError("invalid_link", 403)
            await asyncio.to_thread(_require_connection, connection.admission, generation=self.generation, allow_expired_account=True)
            await _write(revoke_browser_link, connection.admission, generation=self.generation)
            connection.terminal_code = "invalid_link"
            connection.account_changed.set()
            _cancel_snapshot(connection, "hold_inactive")
            connection.recovered_hold_id = connection.verified_hold_id = None
            self._notify_grants_changed()
            # The stream sends its encrypted acknowledgement and then detaches.
            # The revoked registry row already stops new handovers and clicks.
            self._end_revoked_hold(connection)

    def _end_revoked_hold(self, connection: Connection) -> None:
        if connection.hold is not None:
            link = connection.admission.link
            self.holds.end_device(
                connection.hold.id, device_id=link.device_id, link_epoch=link.link_epoch, reason="device_removed",
            )

    async def take_back(self, connection_id: str, hold_id: str, reason: str) -> None:
        async with self._lock:
            connection = self._connections.get(connection_id)
            if connection is None or connection.hold is None or connection.hold.id != hold_id:
                return
            link = connection.admission.link
            self.holds.end_device(hold_id, device_id=link.device_id, link_epoch=link.link_epoch, reason=reason)

    async def attach(self, ticket: str) -> Connection:
        async with self._lock:
            entry = self._tickets.pop(registry.digest(ticket), None)
            if entry is None or entry[0] <= time.monotonic():
                raise MobileError("invalid_ticket", 401)
            admission = entry[1]
            await asyncio.to_thread(_require_connection, admission, generation=self.generation)
            previous = self._by_device.get(admission.link.device_id)
            connection = Connection(secrets.token_hex(24), admission)
            if admission.account is not None:
                connection.predecessor_hold_id = await _write(
                    _capture_predecessor, admission, previous.id if previous is not None else None,
                    generation=self.generation,
                )
                connection.retained_hold_id = connection.predecessor_hold_id
                if previous is not None:
                    self._forget_connection_locked(previous)
            elif previous is not None:
                if not previous.closed.is_set() and previous.admission == admission:
                    raise MobileError("browser_already_online", 409)
                await self._detach_locked(previous)
            self._connections[connection.id] = connection
            self._by_device[admission.link.device_id] = connection
            self._loop = asyncio.get_running_loop()
            return connection

    async def detach(self, connection: Connection) -> None:
        async with self._lock:
            await self._detach_locked(connection)

    async def _detach_locked(self, connection: Connection) -> None:
        if self._forget_connection_locked(connection):
            await _write(_remove_connection_requests, connection.id)

    def _forget_connection_locked(self, connection: Connection) -> bool:
        if self._connections.pop(connection.id, None) is None:
            return False
        link = connection.admission.link
        if self._by_device.get(link.device_id) is connection:
            del self._by_device[link.device_id]
        connection.closed.set()
        connection.account_changed.set()
        connection.pending_offers.clear()
        connection.deferred_offers.clear()
        connection.deferred_hold_id = None
        connection.custody_projection = None
        connection.pending_proof_reply = None
        if connection.admission.account is not None:
            _cancel_snapshot(connection, "connection_interrupted")
            self._notify_grants_changed()
        else:
            _cancel_snapshot(connection, "hold_inactive")
        if connection.admission.account is None and connection.hold is not None:
            self.holds.end_device(connection.hold.id, device_id=link.device_id, link_epoch=link.link_epoch,
                                  reason="device_disconnected")
        connection.wait = None
        return True

    def _notify_grants_changed(self):
        self._grants_changed.set()
        self._grants_changed = asyncio.Event()

    def _send_recovery(self, connection, code, hold_id, row=None):
        payload = {"type": "hold.recovery", "code": code}
        if hold_id is not None:
            payload["hold_id"] = hold_id
        if code == "attached":
            payload["waiting_for_user"] = row["wait_started_at"] is not None
            payload = CustodyProjection(payload, row["revision"])
        elif code == "pending":
            payload = PendingRecovery(payload, connection.snapshot)
        elif code == "ended" and row is not None and row["ended_reason"]:
            payload["reason"] = row["ended_reason"]
        self._send(connection, payload)

    async def recover_hold(self, connection_id: str, proof: HoldProof | None) -> dict:
        async with self._lock:
            connection = self._connections.get(connection_id)
            if connection is None or connection.admission.account is None or connection.closed.is_set():
                return {"type": "hold.recovery", "code": "ended"}
            row, code = await self._write_operation(
                _recover_grant, connection, proof, self._receiving_turn_live, admission=connection.admission,
            )
            # Publish the receipt through the same queue as operations.
            self._send_recovery(connection, code, row["id"] if row is not None else None, row)
            if row is not None and not connection.closed.is_set():
                if code in {"attached", "pending"}:
                    connection.verified_hold_id = row["id"]
                if code == "pending" and connection.recovered_hold_id == row["id"]:
                    connection.recovered_hold_id = None
                if code == "attached":
                    connection.recovered_hold_id = row["id"]
                    connection.pending_proof_reply = row["id"]
            if proof is None:
                if connection.retained_hold_id == connection.predecessor_hold_id and connection.verified_hold_id is None:
                    connection.retained_hold_id = None
                    connection.account_changed.set()
                connection.predecessor_hold_id = None
            self._notify_grants_changed()
            return {"ok": True}

    async def take_back_account_hold(self, connection_id: str, proof: HoldProof, reason: str) -> dict:
        async with self._lock:
            connection = self._connections.get(connection_id)
            if connection is None or connection.admission.account is None or connection.closed.is_set():
                return {}
            row = await self._write_operation(_end_proven_grant, connection, proof, reason, admission=connection.admission)
            if row is None:
                return {"type": "hold.ended"}
            return self._clear_ended_grant(connection, row, as_reply=True)

    async def chat_handovers(self, caller: CallerContext, room: str | None = None) -> list[dict]:
        async with self._lock:
            rows = await asyncio.to_thread(_chat_grants, caller, room, generation=self.generation)
            return [
                {"hold_id": row["id"], "online": self._chat_browser_online(row),
                 "waiting_for_user": row["wait_started_at"] is not None}
                for row in rows
            ]

    def _chat_browser_online(self, row) -> bool:
        connection = self._by_device.get(row["device_id"])
        return bool(connection and not connection.closed.is_set() and _match_grant(row, connection.admission))

    async def take_back_from_chat(self, caller: CallerContext, hold_id: str) -> None:
        async with self._lock:
            row = await self._write_operation(_end_chat_grant, caller, hold_id)
            connection = self._by_device.get(row["device_id"])
            if connection is not None:
                self._clear_ended_grant(connection, row)
            self._notify_grants_changed()

    @staticmethod
    def dropped_count(connection: Connection) -> int:
        return connection.dropped

    def _send(self, connection: Connection, frame: dict) -> None:
        if connection.closed.is_set():
            return
        try:
            connection.frames.put_nowait(frame)
        except asyncio.QueueFull:
            connection.dropped += 1
            connection.closed.set()
            connection.account_changed.set()
            _cancel_snapshot(connection, "hold_inactive")

    def _hold_ended(self, event: BrowserHoldEnd) -> None:
        if self._loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._publish_end(event)
        else:
            self._loop.call_soon_threadsafe(self._publish_end, event)

    def _publish_end(self, event: BrowserHoldEnd) -> None:
        connection = self._by_device.get(event.device_id)
        if connection is None or connection.hold is None or connection.hold.id != event.hold_id:
            return
        _cancel_snapshot(connection, "hold_inactive")
        connection.hold = connection.member = connection.request_id = None
        connection.wait = None
        self._send(connection, {"type": "hold.ended", "hold_id": event.hold_id, "reason": event.reason})
        connection.account_changed.set()

    async def create(self, caller: CallerContext, device_id: str, topic: str | None = None) -> dict:
        chain = _chain(caller)
        connection = self._by_device.get(device_id)
        if connection is None or connection.closed.is_set():
            raise MobileError("browser_offline", 409)
        refreshed = await self._fresh_account_for_operation(connection)
        async with self._lock:
            if self._by_device.get(device_id) is not connection or connection.closed.is_set():
                raise MobileError("browser_offline", 409)
            if connection.authority_paused:
                raise MobileError("authorization_unavailable", 503)
            if refreshed and not self._receiving_turn_live(caller.session_id, chain):
                raise MobileError("active_turn_required", 409)
            request_id = "bhreq_" + secrets.token_hex(16)
            values = dict(id=request_id, connection_id=connection.id, device_id=device_id,
                          account_id=connection.admission.link.account_id, session_id=caller.session_id,
                          run_chain_id=chain, target=secrets.token_hex(16), expires_at=int(time.time()) + REQUEST_TTL,
                          topic_id=topic)
            stands_in = await self._write_operation(
                _store_offer, connection.admission, caller, values, admission=connection.admission)
            self.holds.register_handover(request_id, connection.admission.link, session_id=caller.session_id, run_chain_id=chain)
            self._pending.setdefault((caller.session_id, chain), set()).add(request_id)
            if connection.admission.account is not None:
                connection.pending_offers[request_id] = values["expires_at"]
                connection.account_changed.set()
            if connection.admission.account is not None:
                await self._project_ended(connection)
            # Keep the queue free of titles. Check access again at frame delivery.
            self._send(connection, {"type": "handover.offer", "request_id": request_id})
            return {"request_id": request_id, "expires_at": values["expires_at"], **({"stands_in": stands_in} if stands_in else {})}

    async def offer_frame(self, connection: Connection, request_id: str) -> dict | None:
        from core.handlers.browser_account_channel import BrowserRegistrationChanged

        async with self._lock:
            if connection.closed.is_set():
                return None
            if not connection.authority_paused:
                try:
                    frame = await asyncio.to_thread(_offer_frame, connection, request_id, generation=self.generation)
                except BrowserRegistrationChanged:
                    await self._detach_locked(connection)
                    return None
                except MobileError as error:
                    if error.status != 503:
                        self._forget_offer(connection, request_id)
                        return None
                except (OSError, SQLAlchemyError, SQLiteError):
                    if connection.admission.account is None:
                        raise
                else:
                    if frame is None:
                        self._forget_offer(connection, request_id)
                    return frame
            if connection.pending_offers.get(request_id, 0) > time.time():
                connection.deferred_offers.add(request_id)
                connection.account_changed.set()
            return None

    def _retry_offers(self, connection):
        if not connection.deferred_offers:
            return
        now = time.time()
        for request_id, expires_at in connection.pending_offers.items():
            if request_id in connection.deferred_offers and expires_at > now:
                # The stream revalidates the pending ID before reading its target/title.
                self._send(connection, {"type": "handover.offer", "request_id": request_id})
        connection.deferred_offers.clear()

    async def snapshot(self, caller: CallerContext, hold_id: str) -> dict:
        chain = _chain(caller)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SNAPSHOT_RECONNECT_WAIT
        while True:
            async with self._lock:
                changed = self._grants_changed
                row = await asyncio.to_thread(_authorized_grant, caller, hold_id, generation=self.generation)
                if not self._receiving_turn_live(caller.session_id, chain):
                    raise MobileError("active_turn_required", 409)
                if row["wait_started_at"] is not None:
                    raise MobileError("user_turn", 409)
                connection = self._by_device.get(row["device_id"])
                eligible = (connection is not None and self._account_connection_live(connection)
                            and not connection.authority_paused and _match_grant(row, connection.admission)
                            and connection.verified_hold_id == hold_id)
                if eligible and not _account_expired(connection.admission):
                    row = await asyncio.to_thread(
                        _snapshot_admission, caller, hold_id, connection.admission, generation=self.generation,
                    )
                    if not self._receiving_turn_live(caller.session_id, chain):
                        raise MobileError("active_turn_required", 409)
                    if row["wait_started_at"] is not None:
                        raise MobileError("user_turn", 409)
                    if not self._account_connection_live(connection):
                        raise MobileError("browser_offline", 409)
                    if connection.snapshot is not None:
                        raise MobileError("busy", 409)
                    pending = PendingSnapshot(
                        hold_id, secrets.token_hex(16), caller.session_id, chain,
                        loop.time() + SNAPSHOT_TIMEOUT, loop.create_future(),
                    )
                    connection.snapshot = pending
                    if _released(connection, hold_id) and not _released_readable(connection, hold_id, row):
                        # The peer is still waiting or has a different owner.
                        # Keep the same operation until the stream releases its update.
                        self._park_snapshot(connection, pending)
                    else:
                        if not _released(connection, hold_id):
                            self._queue_custody(connection, row)
                        self._send(connection, pending.frame())
                    break
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise MobileError("browser_offline", 409)
            try:
                if eligible:
                    await asyncio.wait_for(self._fresh_account_for_operation(connection), remaining)
                else:
                    await asyncio.wait_for(changed.wait(), remaining)
            except MobileError:
                # Check the grant again for a revocation or a new attachment.
                continue
            except asyncio.TimeoutError:
                # An end or a wait change can win as the budget expires.
                continue
        try:
            done, _ = await asyncio.wait((pending.result,), timeout=max(0, pending.deadline - loop.time()))
            if not done:
                raise asyncio.TimeoutError
            result = pending.result.result()
            if isinstance(result, str):
                raise MobileError(result, 409)
            if result.code != "ok":
                raise MobileError(result.code, 409)
            # A slow upload can outlive the operation's authorization freshness.
            # Recheck the link and refresh any stale grant within the original deadline.
            await asyncio.wait_for(
                asyncio.to_thread(_require_connection, connection.admission, generation=self.generation, allow_expired_account=True),
                timeout=max(0, pending.deadline - loop.time()),
            )
            row = await asyncio.wait_for(
                asyncio.to_thread(_authorized_grant, caller, hold_id, generation=self.generation),
                timeout=max(0, pending.deadline - loop.time()),
            )
            self._authorize_snapshot(connection, pending, row, require_fresh=False)
            await asyncio.wait_for(
                self._fresh_account_for_operation(connection), timeout=max(0, pending.deadline - loop.time()),
            )
            row = await asyncio.wait_for(
                asyncio.to_thread(_snapshot_admission, caller, hold_id, connection.admission, generation=self.generation),
                timeout=max(0, pending.deadline - loop.time()),
            )
            self._authorize_snapshot(connection, pending, row)
            if connection.snapshot is not pending:
                raise MobileError("connection_interrupted", 409)
            if loop.time() >= pending.deadline:
                raise asyncio.TimeoutError
            return {"hold_id": hold_id, "code": "ok", "snapshot": result.snapshot}
        except asyncio.TimeoutError:
            raise MobileError("operation_timeout", 504) from None
        finally:
            if connection.snapshot is pending:
                connection.snapshot = None
            pending.result.cancel()

    def _authorize_snapshot(self, connection: Connection, pending: PendingSnapshot, row, *, require_fresh=True) -> None:
        if connection.closed.is_set() or connection.authority_paused:
            raise MobileError("connection_interrupted", 409)
        _require_snapshot_grant(row, connection.admission, pending)
        if not self._receiving_turn_live(pending.session_id, pending.chain):
            raise MobileError("active_turn_required", 409)
        if row["wait_started_at"] is not None:
            raise MobileError("user_turn", 409)
        if not _released_readable(connection, pending.hold_id, row):
            raise MobileError("connection_interrupted", 409)
        if connection.terminal_code is not None:
            raise MobileError(connection.terminal_code, 409)
        if require_fresh and _account_expired(connection.admission):
            raise MobileError("authorization_unavailable", 503)

    def _park_snapshot(self, connection: Connection, pending: PendingSnapshot) -> None:
        # A withdrawal can overtake a newer read without another proof behind it.
        # Every parked read needs a fresh projection within its original deadline.
        pending.parked = True
        self._defer_custody(connection, pending.hold_id)

    async def snapshot_frame(self, connection: Connection, frame: dict) -> dict | None:
        pending = connection.snapshot
        if (pending is None or pending.operation_id != frame["operation_id"]
                or pending.result.done() or asyncio.get_running_loop().time() >= pending.deadline):
            return None
        if not _released_readable(connection, pending.hold_id):
            # A queued attachment or resume is not evidence that the browser saw it.
            self._park_snapshot(connection, pending)
            return None
        try:
            row = await asyncio.to_thread(_snapshot_grant, connection.admission, pending,
                                          generation=self.generation)
        except MobileError as error:
            if connection.snapshot is pending:
                _cancel_snapshot(connection, error.code)
            return None
        if connection.snapshot is not pending or pending.result.done():
            return None
        if row["wait_started_at"] is None and not _released_readable(connection, pending.hold_id, row):
            # Custody changed between admission and stream delivery.
            self._park_snapshot(connection, pending)
            return None
        try:
            self._authorize_snapshot(connection, pending, row)
        except MobileError as error:
            _cancel_snapshot(connection, error.code)
            return None
        return frame

    async def snapshot_result(self, connection_id: str, result: SnapshotResult) -> None:
        async with self._lock:
            connection = self._connections.get(connection_id)
            pending = connection.snapshot if connection is not None else None
            if (pending is None or pending.result.done() or asyncio.get_running_loop().time() >= pending.deadline
                    or (pending.hold_id, pending.operation_id) != (result.hold_id, result.operation_id)):
                return
            try:
                row = await asyncio.to_thread(_snapshot_grant, connection.admission, pending,
                                              generation=self.generation, allow_expired_account=True)
                self._authorize_snapshot(connection, pending, row, require_fresh=False)
            except MobileError:
                _cancel_snapshot(connection, "hold_inactive")
                return
            if connection.snapshot is pending and not pending.result.done():
                pending.result.set_result(result)

    async def cancel(self, caller: CallerContext, request_id: str) -> dict:
        chain = _chain(caller)
        async with self._lock:
            live = frozenset(key for key, connection in self._connections.items() if not connection.closed.is_set())
            connection_id, outcome = await self._write_operation(
                _cancel_request, request_id, caller.session_id, chain, live, account=bool(self.generation),
            )
            if connection_id is not None:
                self._forget_pending(caller.session_id, chain, request_id)
                self._send_cancelled(connection_id, request_id)
            return outcome

    def _forget_pending(self, session_id, chain, request_id):
        key = (session_id, chain)
        if pending := self._pending.get(key):
            pending.discard(request_id)
            if not pending:
                del self._pending[key]

    def _send_cancelled(self, connection_id, request_id):
        self.holds.cancel_handover(request_id)
        connection = self._connections.get(connection_id)
        if connection is not None:
            self._forget_offer(connection, request_id)
            self._send(connection, {"type": "handover.cancelled", "request_id": request_id})

    async def status(self, caller: CallerContext, request_id: str) -> dict:
        async with self._lock:
            grant = await asyncio.to_thread(_read_grant, request_id=request_id)
            if grant is not None and (grant["session_id"], grant["root_turn_id"]) == (caller.session_id, _chain(caller)):
                return {"request_id": request_id, "code": "accepted", "hold_id": grant["id"]}
            request = await asyncio.to_thread(_read_request, request_id)
            if request is None or (request["session_id"], request["run_chain_id"]) != (caller.session_id, _chain(caller)):
                raise MobileError("request_unknown", 404)
            code = request["state"]
            connection = self._connections.get(request["connection_id"])
            if code == "pending" and (
                connection is None or connection.closed.is_set() or time.time() >= request["expires_at"]
            ):
                code = "request_expired"
            result = {"request_id": request_id, "code": code, "expires_at": request["expires_at"]}
            if code == "accepted" and connection and connection.request_id == request_id and connection.hold:
                result["hold_id"] = connection.hold.id
            return result

    async def click(self, connection_id: str, click: Click) -> dict:
        connection = self._connections.get(connection_id)
        result = {"type": "handover.result", "request_id": click.request_id}
        if connection is None or connection.closed.is_set():
            return {**result, "code": "browser_offline"}
        try:
            await self._fresh_account_for_operation(connection)
        except MobileError as error:
            return {**result, "code": error.code}
        async with self._lock:
            if self._connections.get(connection_id) is not connection or connection.closed.is_set():
                return {**result, "code": "browser_offline"}
            if connection.authority_paused:
                return {**result, "code": "authorization_unavailable"}
            try:
                code, hold, request_chain = await self._write_operation(self._settle, connection, click, admission=connection.admission)
            except BrowserHoldError as error:
                code, hold, request_chain = error.code, None, None
            if request_chain:
                self._forget_pending(*request_chain, click.request_id)
                self._forget_offer(connection, click.request_id)
            if hold is None:
                return {**result, "code": code}
            if connection.admission.account is None:
                connection.hold = hold
                connection.request_id = click.request_id
                connection.member = hold.root_run_chain_id
            else:
                self.holds.cancel_handover(click.request_id)
                connection.retained_hold_id = hold.id
                self._notify_grants_changed()
            connection.account_changed.set()
            return {**result, "code": code, "hold_id": hold.id}

    @staticmethod
    def _forget_offer(connection: Connection, request_id: str) -> None:
        connection.deferred_offers.discard(request_id)
        if connection.pending_offers.pop(request_id, None) is not None:
            connection.account_changed.set()

    def _settle(self, connection: Connection, click: Click, *, decision, scope):
        hold = None
        try:
            with _connection_writer(connection.admission, decision, scope) as (db, config):
                request = store.read(db, click.request_id)
                if request is None:
                    return "request_unknown", None, None
                if request["account_id"] != connection.admission.link.account_id:
                    return "account_changed", None, None
                if (request["connection_id"], request["target"]) != (connection.id, click.target):
                    return "target_changed", None, None
                if request["state"] != "pending":
                    return request["state"] if request["state"] == "request_cancelled" else "request_settled", None, None
                now = int(time.time())
                if now >= request["expires_at"]:
                    return "request_expired", None, None
                if connection.admission.account is None:
                    changed = _link_change(db, connection.admission, config, now)
                    if changed is not None:
                        return changed, None, None
                if not _active_session(db, request["session_id"]):
                    return "target_changed", None, None
                if click.decision == "accept":
                    if connection.admission.account is None:
                        hold = self.holds.accept_handover(click.request_id, connection.admission.link)
                    else:
                        hold = _accept_grant(db, request, connection.admission, click, now)
                code = "accepted" if hold is not None else "declined"
                store.settle(db, click.request_id, code)
                _touch_link(db, connection.admission, now)
            return code, hold, (request["session_id"], request["run_chain_id"])
        except BaseException:
            # A failed commit never leaves a B0 hold usable or an accepted frame visible.
            if hold is not None and connection.admission.account is None:
                self.holds.cancel_handover(click.request_id)
            raise

    async def wait_for_user(self, caller: CallerContext, hold_id: str) -> None:
        async with self._lock:
            chain = _chain(caller)
            if self.generation:
                connection, parked, reconnect = await self._write_operation(
                    _park_grant, caller, hold_id, connections=self._by_device.copy(),
                )
                if connection is not None and connection.verified_hold_id == hold_id:
                    _cancel_snapshot(connection, "user_turn")
                    if reconnect:
                        await self._detach_locked(connection)
                    elif self._account_connection_live(connection):
                        if parked is not None and not connection.authority_paused:
                            self._queue_custody(connection, parked)
                        else:
                            self._defer_custody(connection, hold_id)
                self._notify_grants_changed()
                return
            connection = next((c for c in self._by_device.values() if c.hold and c.hold.id == hold_id), None)
            if connection is None:
                raise MobileError("hold_inactive", 409)
            self.holds.authorize(hold_id, connection.admission.link, session_id=caller.session_id, run_chain_id=chain)
            if connection.wait is None:
                _cancel_snapshot(connection, "user_turn")
                connection.wait = ReplyWait(hold_id, datetime.now(timezone.utc))
                self._send(connection, {"type": "hold.waiting_for_user", "hold_id": hold_id})

    async def register_continuation(self, caller: CallerContext, hold_id: str, occurrence_id: str) -> None:
        async with self._lock:
            if not self._receiving_turn_live(caller.session_id, _chain(caller)):
                raise MobileError("active_turn_required", 409)
            await self._write_operation(_register_continuation, caller, hold_id, occurrence_id)

    async def resume_reply(
        self, session_id: str, turn_id: str, *, role: str, delivery_ids: tuple[str, ...],
    ) -> None:
        if not delivery_ids:
            return
        if self.generation:
            async with self._lock:
                if self._receiving_turn_live(session_id, turn_id):
                    try:
                        resumed = await self._write_operation(_resume_grants, session_id, turn_id, role, delivery_ids)
                    except (MobileError, OSError, SQLAlchemyError, SQLiteError) as error:
                        if isinstance(error, MobileError) and error.status != 503:
                            raise
                        # Delivery acceptance can have already transferred
                        # custody. Re-read verified holds after refresh; never
                        # infer that a failed projection undid the receipt.
                        for connection in self._connections.values():
                            if connection.verified_hold_id and self._account_connection_live(connection):
                                self._defer_custody(connection, connection.verified_hold_id)
                        resumed = []
                    for connection in tuple(self._connections.values()):
                        await self._project_ended(connection)
                    for row in resumed:
                        connection = self._by_device.get(row["device_id"])
                        if connection is None or not _match_grant(row, connection.admission):
                            continue
                        # Check rollover even if end projection already
                        # cleared the verified hold on this connection.
                        if (await self._can_notify_grant(connection, row)
                                and connection.verified_hold_id == row["id"] and row["wait_started_at"] is None):
                            self._queue_custody(connection, row)
                    if resumed:
                        self._notify_grants_changed()
        async with self._lock:
            waiting = [
                (connection, wait) for connection in self._by_device.values()
                if (wait := connection.wait) is not None
                and connection.hold is not None and connection.hold.session_id == session_id
            ]
        for connection, wait in waiting:
            if not await asyncio.to_thread(
                _has_accepted_reply, connection.admission, session_id, wait,
                turn_id=turn_id, role=role, delivery_ids=delivery_ids,
            ):
                continue
            async with self._lock:
                if not _owns_wait(connection, wait) or not self._receiving_turn_live(session_id, turn_id):
                    continue
                previous = connection.member
                if turn_id != previous:
                    try:
                        self.holds.register_continuation(
                            wait.hold_id, connection.admission.link, session_id=session_id,
                            parent_run_chain_id=previous, continuation_run_chain_id=turn_id,
                        )
                        self.holds.finish_run_chain_member(wait.hold_id, session_id=session_id, run_chain_id=previous)
                    except Exception:
                        self.holds.release(wait.hold_id, session_id=session_id, reason="round_finished")
                        logger.warning("Browser continuation failed; hold released")
                        continue
                connection.member = turn_id
                connection.wait = None
                self._send(connection, {"type": "hold.resumed", "hold_id": wait.hold_id})

    async def finish_turn(self, caller: CallerContext) -> None:
        async with self._lock:
            chain = _chain(caller)
            key = (caller.session_id, chain)
            if self.generation:
                try:
                    ended = await self._write_operation(_finish_grants, caller.session_id, chain)
                except MobileError as error:
                    if error.code != "authorization_unavailable":
                        raise
                    ended = []
                for row in ended:
                    connection = self._by_device.get(row["device_id"])
                    if connection is not None:
                        self._clear_ended_grant(connection, row)
                    self._notify_grants_changed()
            for connection in self._by_device.values():
                hold = connection.hold
                if (hold and hold.session_id == caller.session_id and connection.member == chain
                        and connection.wait is None):
                    try:
                        self.holds.finish_run_chain_member(hold.id, session_id=caller.session_id, run_chain_id=chain)
                    except Exception:
                        self.holds.release(hold.id, session_id=caller.session_id, reason="round_finished")
                        logger.warning("Browser member cleanup failed; hold released")
            if pending := self._pending.get(key):
                try:
                    cancelled = await _write(_cancel_pending, pending)
                except Exception:
                    # A failed write must still invalidate B0's pending grants.
                    for request_id in pending:
                        self.holds.cancel_handover(request_id)
                    raise
                finally:
                    del self._pending[key]
                for request_id, connection_id in cancelled:
                    self._send_cancelled(connection_id, request_id)

    async def _can_notify_grant(self, connection, row):
        from core.handlers.browser_account_channel import BrowserRegistrationChanged

        if not self._account_connection_live(connection):
            return False
        try:
            current = await asyncio.to_thread(_grant_notification_current, connection.admission, row,
                                              generation=self.generation)
        except BrowserRegistrationChanged:
            await self._detach_locked(connection)
            return False
        except (MobileError, OSError, SQLAlchemyError, SQLiteError):
            if self._account_connection_live(connection) and connection.verified_hold_id == row["id"]:
                self._defer_custody(connection, row["id"])
            return False
        if not self._account_connection_live(connection):
            return False
        if not current or connection.authority_paused:
            if connection.verified_hold_id == row["id"]:
                self._defer_custody(connection, row["id"])
            return False
        return True

    @staticmethod
    def _defer_custody(connection, hold_id):
        # Remember the hold, not the frame or row. Custody can change again
        # before fresh authority is installed by the final writer.
        connection.deferred_hold_id = hold_id
        connection.account_changed.set()

    def _queue_custody(self, connection, row, *, recovering=False):
        hold_id = row["id"]
        if recovering or connection.recovered_hold_id != hold_id:
            self._send_recovery(connection, "attached", hold_id, row)
            connection.recovered_hold_id = hold_id
        else:
            kind = "hold.waiting_for_user" if row["wait_started_at"] is not None else "hold.resumed"
            self._send(connection, CustodyProjection({"type": kind, "hold_id": hold_id}, row["revision"]))

    async def custody_frame(self, connection, marker, *, stream_available):
        """Re-read the exact hold and release its revision at the stream boundary."""
        from core.handlers.browser_account_channel import BrowserRegistrationChanged

        hold_id = marker["hold_id"]
        async with self._lock:
            if not self._account_connection_live(connection) or connection.verified_hold_id != hold_id:
                return None
            if not stream_available or connection.authority_paused:
                self._defer_custody(connection, hold_id)
                return None
            try:
                row = await asyncio.to_thread(_read_custody_projection, connection.admission, hold_id,
                                              generation=self.generation)
            except BrowserRegistrationChanged:
                await self._detach_locked(connection)
                return None
            except (MobileError, OSError, SQLAlchemyError, SQLiteError):
                self._defer_custody(connection, hold_id)
                return None
            if row is None or not _match_grant(row, connection.admission):
                return None
            if row["ended_reason"]:
                self._clear_ended_grant(connection, row)
                return None
            projection = ReleasedCustody.from_row(row)
            emitted = connection.custody_projection
            # An explicit consent proof still needs a receipt even if this
            # stream already announced the same state unsolicited.
            proof_reply = connection.pending_proof_reply == hold_id
            if not proof_reply and emitted == projection:
                connection.deferred_hold_id = None
                return None
            if not proof_reply and marker.revision != row["revision"]:
                self._defer_custody(connection, hold_id)
                return None
            waiting = projection.waiting
            connection.pending_proof_reply = None
            connection.deferred_hold_id = None
            if not waiting and not self._receiving_turn_live(row["session_id"], row["owner_turn_id"]):
                connection.recovered_hold_id = None
                return PendingRecovery({"type": "hold.recovery", "code": "pending", "hold_id": hold_id},
                                       connection.snapshot)
            connection.custody_projection = projection
            connection.recovered_hold_id = hold_id
            pending = connection.snapshot
            if (pending is not None and pending.parked and pending.hold_id == hold_id
                    and not pending.result.done() and _released_readable(connection, hold_id, row)):
                pending.parked = False
                self._send(connection, pending.frame())
            if proof_reply or emitted is None or emitted.hold_id != hold_id:
                return {"type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": waiting}
            return {"type": "hold.waiting_for_user" if waiting else "hold.resumed", "hold_id": hold_id}

    @staticmethod
    def released_frame(connection, frame):
        """Record what the stream is about to write. The only place a withdrawal is released."""
        hold_id = frame.get("hold_id")
        if isinstance(frame, PendingRecovery):
            if _released(connection, hold_id):
                connection.custody_projection = None
            pending = connection.snapshot
            if pending is not None and pending.hold_id == hold_id and pending.operation_id == frame.operation_id:
                _cancel_snapshot(connection, "connection_interrupted")

    async def _read_attached_grants(self, connection, ids):
        if not ids or not self._account_connection_live(connection):
            return {}
        try:
            rows = await asyncio.to_thread(_read_grants, ids)
        except (OSError, SQLAlchemyError, SQLiteError):
            logger.warning("Browser grant convergence read failed")
            return {}
        return rows if self._account_connection_live(connection) else {}

    async def _project_ended(self, connection):
        """Project committed ends for this connection while holding the channel lock."""
        ids = {getattr(connection, field) for field in _ACCOUNT_HOLD_FIELDS} - {None}
        rows = await self._read_attached_grants(connection, ids)
        for row in rows.values():
            if row["ended_reason"]:
                self._clear_ended_grant(connection, row)

    def _clear_ended_grant(self, connection, row, *, as_reply=False):
        hold_id = row["id"]
        if connection.deferred_hold_id == hold_id:
            connection.deferred_hold_id = None
        if connection.pending_proof_reply == hold_id:
            connection.pending_proof_reply = None
        if _released(connection, hold_id):
            connection.custody_projection = None
        matched = False
        for field in _ACCOUNT_HOLD_FIELDS:
            if getattr(connection, field) == hold_id:
                setattr(connection, field, None)
                matched = True
        frame = {"type": "hold.ended", "hold_id": hold_id, "request_id": row["request_id"], "reason": row["ended_reason"]}
        if matched:
            if connection.snapshot is not None and connection.snapshot.hold_id == hold_id:
                _cancel_snapshot(connection, "hold_inactive")
            # A take-back returns its reply through the request's own stream path.
            if not as_reply:
                self._send(connection, frame)
            connection.account_changed.set()
            self._notify_grants_changed()
        return frame if as_reply else None


def _read_grants(ids):
    with devices._preflight_read() as db:
        rows = (grants.find(db, hold_id=hold_id) for hold_id in ids)
        return {row["id"]: row for row in rows if row is not None}


def _read_grant(**identifier):
    with devices._preflight_read() as db:
        return grants.find(db, **identifier)


def _grant_authority(db, row, generation):
    device_channel_release.require_browser_account_channel(db=db, generation=generation)
    config = V2Config.load()
    scope = devices._scope(config)
    links = registry.links.c
    candidates = registry.read_links(
        db, (links.epoch == row["link_epoch"]) & (links.device_id == row["device_id"])
        & (links.subject == row["account_id"]) & (links.pairing_epoch == row["pairing_epoch"]),
        int(time.time()), expected_epoch=row["link_epoch"],
    )
    link = candidates[0] if candidates else None
    current = db.execute(select(registry.observations.c.subject).where(
        registry.observations.c.binding == scope[1], registry.observations.c.instance_id == scope[0],
        registry.observations.c.pairing_epoch == scope[2], registry.observations.c.applied > 0,
    )).scalar_one_or_none()
    binding = db.execute(select(browser_account_links).where(
        browser_account_links.c.link_epoch == row["link_epoch"],
    )).mappings().one_or_none()
    if (link is None or link["link_state"] != "usable" or not current or binding is None
            or (link["instance_id"], link["binding"], link["pairing_epoch"]) != scope
            or binding["account_session_id"] != row["account_session_id"] or binding["binding_id"] != row["binding_id"]
            or registry.device_registry.binding_retired(db, scope[1])):
        raise MobileError("hold_inactive", 409)
    return current, config.remote_access.vibe_cloud.instance_kind


def _authorize_grant_row(db, caller, row, generation):
    if (row is None or row["ended_reason"]
            or (row["session_id"], row["owner_turn_id"]) != (caller.session_id, _chain(caller))
            or not _active_session(db, row["session_id"])):
        raise MobileError("hold_inactive", 409)
    _require_grant_subject(db, caller, row, generation)
    return row


def _require_grant_subject(db, caller, row, generation):
    owner, kind = _grant_authority(db, row, generation)
    context = caller.resource_user_context or {}
    subject = context.get("sub") if caller.is_remote else owner
    if (subject != row["account_id"]
            or (caller.is_remote and context.get("vibe_instance_id") != row["instance_id"])
            or (not caller.is_remote and kind != "personal")):
        raise MobileError("account_changed", 403)


def _chat_grants(caller, room, *, generation):
    with devices._preflight_read() as db:
        visible = []
        for row in grants.active_for_session(db, caller.session_id, room):
            try:
                _require_grant_subject(db, caller, row, generation)
            except MobileError:
                continue
            visible.append(row)
        return visible


def _decision_generation(decision):
    if decision is None:
        return True  # Forced-on fixture.
    return decision if device_channel_release.controller_number(decision) is not None else decision.id


def _end_chat_grant(caller, hold_id, *, decision, scope):
    with device_channel_release.browser_operation_writer(decision=decision, scope=scope) as db:
        row = grants.find(db, hold_id=hold_id)
        if row is None or row["session_id"] != caller.session_id:
            raise MobileError("hold_inactive", 409)
        _require_grant_subject(db, caller, row, _decision_generation(decision))
        grants.end(db, row, "taken_back", int(time.time()))
        return grants.find(db, hold_id=hold_id)


def _authorized_grant(caller, hold_id, *, generation):
    with devices._preflight_read() as db:
        return _read_snapshot_grant(db, caller, hold_id, generation)


def _read_snapshot_grant(db, caller, hold_id, generation):
    row = _authorize_grant_row(db, caller, grants.find(db, hold_id=hold_id), generation)
    _require_snapshot_turn(db, row["owner_turn_id"])
    return row


def _require_snapshot_turn(db, turn_id):
    from core.restart_resume import stop_requested

    turn = deliveries.get_turn(db, turn_id)
    if turn is not None and (turn["state"] != "active" or stop_requested(db, turn)):
        raise MobileError("active_turn_required", 409)


def _require_snapshot_grant(row, admission, pending):
    if (row is None or row["ended_reason"] or not _match_grant(row, admission)
            or (row["session_id"], row["owner_turn_id"]) != (pending.session_id, pending.chain)):
        raise MobileError("hold_inactive", 409)


def _snapshot_admission(caller, hold_id, admission, *, generation):
    from core.handlers.browser_account_channel import admission_writer

    with admission_writer(scope=admission.scope, admission=admission, generation=generation) as (db, _):
        row = _read_snapshot_grant(db, caller, hold_id, generation)
        if not _match_grant(row, admission):
            raise MobileError("hold_inactive", 409)
        return row


def _snapshot_grant(admission, pending, *, generation, allow_expired_account=False):
    from core.handlers.browser_account_channel import admission_writer

    with admission_writer(scope=admission.scope, admission=admission, generation=generation,
                          max_age=None if allow_expired_account else ACCOUNT_OPERATION_MAX_AGE) as (db, _):
        row = grants.find(db, hold_id=pending.hold_id)
        _require_snapshot_grant(row, admission, pending)
        _require_snapshot_turn(db, pending.chain)
        return row


def _read_custody_projection(admission, hold_id, *, generation):
    from core.handlers.browser_account_channel import admission_writer

    with admission_writer(scope=admission.scope, admission=admission, generation=generation,
                          max_age=ACCOUNT_ACTIVE_MAX_AGE) as (db, _):
        return grants.find(db, hold_id=hold_id)


def _grant_notification_current(admission, row, *, generation):
    current = _read_custody_projection(admission, row["id"], generation=generation)
    return (current is not None and not current["ended_reason"] and _match_grant(current, admission)
            and current["revision"] == row["revision"])


def _park_grant(caller, hold_id, *, decision, scope, connections=None):
    from core.handlers.browser_account_channel import BrowserRegistrationChanged, require_admission_current

    guard = partial(device_channel_release.check_browser_writer, decision=decision, scope=scope)
    with device_channel_release.browser_operation_writer(decision=decision, scope=scope, guard=guard) as db:
        row = _authorize_grant_row(db, caller, grants.find(db, hold_id=hold_id), _decision_generation(decision))
        if row["wait_started_at"] is None:
            grants.change(db, row, wait_started_at=datetime.now(timezone.utc).isoformat())
            row = grants.find(db, hold_id=hold_id)
        connection = connections.get(row["device_id"]) if connections is not None else None
        if connection is None or connection.verified_hold_id != hold_id or not _match_grant(row, connection.admission):
            return None, None, False
        # The caller can park the grant while offline. Only its notification
        # depends on the connection's account authority.
        try:
            require_admission_current(db, scope=connection.admission.scope, decision=decision,
                                      admission=connection.admission, max_age=ACCOUNT_ACTIVE_MAX_AGE)
        except BrowserRegistrationChanged:
            return connection, None, True
        except MobileError:
            return connection, None, False
        return connection, row, False


def _register_continuation(caller, hold_id, occurrence_id, *, decision, scope):
    with device_channel_release.browser_operation_writer(decision=decision, scope=scope) as db:
        row = _authorize_grant_row(db, caller, grants.find(db, hold_id=hold_id), _decision_generation(decision))
        turn = deliveries.get_turn(db, row["owner_turn_id"])
        if (turn is None or turn["state"] != "active" or turn["start_receipt_outcome"] != "accepted"
                or turn["control_mode"]):
            raise MobileError("active_turn_required", 409)
        if not grants.register_successor(db, row, occurrence_id):
            raise MobileError("continuation_unavailable", 409)


def _finish_grants(session_id, chain, *, decision, scope):
    with device_channel_release.browser_operation_writer(decision=decision, scope=scope) as db:
        ended = []
        for row in grants.for_owner(db, session_id, chain):
            if row["ended_reason"]:
                ended.append(row)
            elif (row["wait_started_at"] is None and not grants.has_pending_successor(db, row)
                  and grants.end(db, row, "round_finished", int(time.time()))):
                ended.append(grants.find(db, hold_id=row["id"]))
        return ended


def _resume_grants(session_id, turn_id, role, delivery_ids, *, decision, scope):
    with device_channel_release.browser_operation_writer(decision=decision, scope=scope) as db:
        turn = deliveries.get_turn(db, turn_id)
        if turn is None or turn["session_id"] != session_id:
            return []
        receipts.materialize(db, turn, _accepted_reply_rows(db, session_id, turn_id, role, delivery_ids))
        return grants.for_owner(db, session_id, turn_id)


def _match_grant(row, admission):
    account = admission.account
    link = admission.link
    return account is not None and (
        row["device_id"], row["link_epoch"], row["account_id"], row["account_session_id"],
        row["binding_id"], row["instance_id"], row["pairing_epoch"], row["key_fingerprint"],
    ) == (
        link.device_id, link.link_epoch, link.account_id, account.session_id,
        account.binding_id, admission.owner.instance, admission.owner.pairing_epoch, account.key_fingerprint,
    )


def _capture_predecessor(admission, previous_id, *, generation):
    from core.handlers.browser_account_channel import admission_writer

    with admission_writer(scope=admission.scope, admission=admission, generation=generation) as (db, _):
        current = grants.active_for_device(db, admission.link.device_id)
        if previous_id is not None:
            store.disconnect(db, previous_id)
        if current is None:
            return None
        if not _match_grant(current, admission):
            grants.end(db, current, "device_removed", int(time.time()))
            return None
        return current["id"]


def _apply_account_refresh(admission, *, generation, checked_at, denied, confirmed, recovery_hold_id):
    from core.handlers.browser_account_channel import admission_writer, revoke_current_link

    with admission_writer(scope=admission.scope, admission=admission, generation=generation, checked_at=checked_at,
                          max_age=ACCOUNT_ACTIVE_MAX_AGE) as (db, _):
        if denied:
            revoke_current_link(db, admission)
        if confirmed:
            # `vibe device list` runs in a process of its own and knows a connected browser by this alone.
            _touch_link(db, admission, int(time.time()))
        if recovery_hold_id is not None:
            return grants.find(db, hold_id=recovery_hold_id)
        return None


def _accept_grant(db, request, admission, click, now):
    nonce_digest = consent_digest(click.consent_nonce)
    account = admission.account
    link = admission.link
    if not account.key_fingerprint:
        raise MobileError("authorization_unavailable", 503)
    # The settings writer has reserved SQLite's write lock before this check.
    # No other accept can insert between checking the device and creating its grant.
    grants.reconcile_successors(db, now, device_id=link.device_id)
    if grants.active_for_device(db, link.device_id) is not None:
        raise BrowserHoldError("busy")
    hold = BrowserHold(
        "bhold_" + secrets.token_hex(16), link.account_id, link.device_id, link.link_epoch,
        request["session_id"], request["run_chain_id"], link.capability_version, now,
    )
    grants.create(db, {
        "id": hold.id, "request_id": request["id"], "device_id": link.device_id, "link_epoch": link.link_epoch,
        "account_id": link.account_id, "account_session_id": account.session_id,
        "binding_id": account.binding_id, "instance_id": admission.owner.instance,
        "pairing_epoch": admission.owner.pairing_epoch, "key_fingerprint": account.key_fingerprint,
        "nonce_digest": nonce_digest, "session_id": hold.session_id,
        "root_turn_id": hold.root_run_chain_id, "owner_turn_id": hold.root_run_chain_id,
        "topic_id": request["topic_id"],
    })
    return hold


def _recover_grant(connection, proof, receiving_turn_live, *, decision, scope):
    from core.handlers.browser_account_channel import admission_writer

    with admission_writer(scope=scope, decision=decision, admission=connection.admission) as (db, _):
        if proof is None:
            hold_id = connection.predecessor_hold_id
            if hold_id is not None and connection.verified_hold_id is None:
                row = grants.find(db, hold_id=hold_id)
                if row is not None and _match_grant(row, connection.admission):
                    grants.end(db, row, "browser_cancelled", int(time.time()))
            return None, "ended"
        row = grants.find(db, hold_id=proof.hold_id, request_id=proof.request_id)
        if (row is None or not _match_grant(row, connection.admission)
                or not hmac.compare_digest(row["nonce_digest"], proof.digest)):
            return None, "ended"
        if row["ended_reason"]:
            return row, "ended"
        if connection.authority_paused:
            return row, "pending"
        if not _active_session(db, row["session_id"]):
            grants.end(db, row, "round_finished", int(time.time()))
            return grants.find(db, hold_id=row["id"]), "ended"
        grants.reconcile_successors(db, int(time.time()), device_id=row["device_id"])
        row = grants.find(db, hold_id=row["id"])
        if row["ended_reason"]:
            return row, "ended"
        if row["wait_started_at"] is None and not receiving_turn_live(row["session_id"], row["owner_turn_id"]):
            return row, "pending"
        return row, "attached"


def _end_proven_grant(connection, proof, reason, *, decision, scope):
    from core.handlers.browser_account_channel import admission_writer

    with admission_writer(scope=scope, decision=decision, admission=connection.admission, max_age=None) as (db, _):
        row = grants.find(db, hold_id=proof.hold_id, request_id=proof.request_id)
        if row is None or not _match_grant(row, connection.admission):
            return None
        if proof.digest is not None:
            if not hmac.compare_digest(row["nonce_digest"], proof.digest):
                return None
        elif proof.hold_id not in (connection.predecessor_hold_id, connection.verified_hold_id):
            return None
        grants.end(db, row, reason, int(time.time()))
        return grants.find(db, hold_id=row["id"])


async def _write(operation, *args, **kwargs):
    # Finish the mutation and its in-memory publication within the owner lock.
    with CancelScope(shield=True):
        return await await_owned_task(asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs)))


def _chain(caller: CallerContext) -> str:
    chain = caller.turn_id or caller.run_id
    if not chain:
        raise MobileError("active_turn_required", 409)
    return chain


def _released(connection: Connection, hold_id) -> bool:
    return connection.custody_projection is not None and connection.custody_projection.hold_id == hold_id


def _released_readable(connection: Connection, hold_id: str, row=None) -> bool:
    released = connection.custody_projection
    return (released is not None and released.hold_id == hold_id and not released.waiting
            and (row is None or released == ReleasedCustody.from_row(row)))


def _owns_wait(connection: Connection, wait: ReplyWait) -> bool:
    return connection.wait is wait and connection.hold is not None and connection.hold.id == wait.hold_id


def _cancel_snapshot(connection: Connection, code: str) -> None:
    pending, connection.snapshot = connection.snapshot, None
    if pending is not None and not pending.result.done():
        pending.result.set_result(code)


def _has_accepted_reply(
    admission: Admission, session_id: str, wait: ReplyWait, *,
    turn_id: str, role: str, delivery_ids: tuple[str, ...],
) -> bool:
    with devices._preflight_read() as db:
        return _check_accepted_reply(db, admission, session_id, wait, turn_id, role, delivery_ids)


def _accepted_reply_rows(db, session_id, turn_id, role, delivery_ids):
    row = message_deliveries.c
    turn = session_turns.c
    # Start from this receipt's exact IDs and verify that the receiving Turn
    # and its acceptance still exist. Submission time decides which wait owns it.
    query = (select(message_deliveries)
             .join(session_turns, turn.id == row.turn_id)
             .where(row.id.in_(delivery_ids), row.session_id == session_id,
                    row.turn_id == turn_id, row.turn_role == role, row.state == "accepted",
                    turn.session_id == session_id, turn.state == "active"))
    with db.execute(query) as result:
        return [dict(candidate) for candidate in result.mappings()]


def _check_accepted_reply(db, admission, session_id, wait, turn_id, role, delivery_ids):
    return any(
        _qualifying_reply(db, candidate, admission, wait)
        for candidate in _accepted_reply_rows(db, session_id, turn_id, role, delivery_ids)
    )


def _qualifying_reply(db, row, admission, wait):
    return receipts.qualifying_reply(
        db, row, started_at=wait.started_at, account_subject=admission.link.account_id,
        owner_subject=admission.owner.subject, instance_id=admission.owner.instance,
    )


def _admit_bearer(credential: str) -> Admission:
    with devices._preflight_read() as db:
        registry.known_device(db, credential, int(time.time()), expected_kind=BROWSER_DEVICE_KIND)
    with devices._live_transaction() as (db, owner, now, _):
        row = registry.known_device(db, credential, now, expected_kind=BROWSER_DEVICE_KIND)
        registry.require_pairing(row, owner)
        # The B1 channel speaks only version 1. Per-capability negotiation belongs to the manifest.
        link = BrowserLink(row["subject"], row["device_id"], row["epoch"], 1)
        admission = Admission(owner, link, row["credential_hash"])
        _touch_link(db, admission, now)
        return admission


def _touch_link(db, admission, now):
    link = admission.link
    db.execute(registry.links.update().where(
        registry.scoped(registry.links, admission.owner, link.device_id, link_subject=link.account_id),
        registry.links.c.epoch == link.link_epoch,
        registry.links.c.credential_hash == admission.credential_hash,
        registry.links.c.last_seen < now,
    ).values(last_seen=now))


def _account_recheck_interval(connection: Connection) -> float:
    now = time.time()
    for request_id, expires_at in list(connection.pending_offers.items()):
        if expires_at <= now:
            del connection.pending_offers[request_id]
            connection.deferred_offers.discard(request_id)
    if connection.hold is not None or connection.pending_offers or any(getattr(connection, field) for field in _ACCOUNT_HOLD_FIELDS):
        return ACCOUNT_ACTIVE_MAX_AGE - ACCOUNT_RECHECK_LEAD
    return ACCOUNT_IDLE_MAX_AGE - ACCOUNT_IDLE_RECHECK_LEAD


def account_checked_at() -> float:
    return time.monotonic()


def _account_expired(admission: Admission, max_age: float = ACCOUNT_OPERATION_MAX_AGE) -> bool:
    return admission.account is not None and not 0 <= account_checked_at() - admission.account.checked_at < max_age


def _link_change(db, admission, config, now):
    try:
        scope = devices._scope(config)
    except MobileError:
        return "account_changed"
    owner = admission.owner
    current = db.execute(select(registry.observations.c.subject, registry.observations.c.pairing_epoch).where(
        registry.observations.c.binding == owner.binding, registry.observations.c.instance_id == owner.instance,
        registry.observations.c.applied > 0,
    )).first()
    if (scope != admission.scope or current != (owner.subject, owner.pairing_epoch)
            or registry.device_registry.binding_retired(db, owner.binding)):
        return "account_changed"
    link = admission.link
    rows = registry.read_links(db, registry.scoped(registry.links, owner, link.device_id, link_subject=link.account_id),
                               now, expected_epoch=link.link_epoch)
    if not rows or rows[0]["link_state"] != "usable" or rows[0]["credential_hash"] != admission.credential_hash:
        return "target_changed"
    return None


def _require_connection(admission, *, generation, allow_expired_account=False):
    from core.handlers.browser_account_channel import admission_writer

    if admission.account is not None:
        with admission_writer(scope=admission.scope, admission=admission, generation=generation,
                              max_age=None if allow_expired_account else ACCOUNT_OPERATION_MAX_AGE):
            return
    with devices._preflight_read() as db:
        if code := _link_change(db, admission, V2Config.load(), int(time.time())):
            raise MobileError(code, 403)


def _active_session(db, session_id):
    # Lifecycle only. Title reads always carry the linked account's authority.
    from storage.models import agent_sessions

    return db.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == session_id,
                                                      agent_sessions.c.status != "archived")) is not None


def _chat_title(db, admission, config, session_id):
    instance = admission.owner.instance
    kind = config.remote_access.vibe_cloud.instance_kind
    ready = instance_binding_generation(instance_id=instance, instance_kind=kind, conn=db) is not None
    account = load_scoped_in_transaction(db, instance_id=instance, subject=admission.link.account_id,
                                         scope_kind="instance", scope_ref=instance)
    authority = (admission.account.authority if admission.account is not None and ready
                 else accepted_link_account_context(config, account, binding_gate=ready))
    if authority is None or not authority.can_read_instance:
        return None
    try:
        return sessions.get_active_session(db, session_id, authorization_context=authority)["title"]
    except (LookupError, PermissionError):
        return None


@contextmanager
def _connection_writer(admission, decision, scope):
    from core.handlers.browser_account_channel import admission_writer

    if admission.account is not None:
        with admission_writer(scope=scope, decision=decision, admission=admission) as result:
            yield result
    else:
        with device_channel_release.browser_operation_writer(decision=decision, scope=scope, account=False) as db:
            yield db, V2Config.load()


def _store_offer(admission, caller, values, *, decision, scope):
    with _connection_writer(admission, decision, scope) as (db, config):
        if admission.account is None:
            if code := _link_change(db, admission, config, int(time.time())):
                raise MobileError(code, 409)
        _require_offer_account(admission, caller, config.remote_access.vibe_cloud.instance_kind)
        if not _active_session(db, caller.session_id):
            raise MobileError("target_changed", 409)
        topic = values["topic_id"]
        # On whose behalf the partner asks: a topic he may not see is answered like one that is not there.
        reader = resolve_resource_access_context(caller.resource_user_context or {}) if caller.is_remote else instance_owner_context()
        if topic is None:
            topic = card_topic_unnamed(db, reader, caller.session_id, caller.message_id)
        elif card_topic(db, reader, caller.session_id, topic) is None:
            raise MobileError("room_not_found", 404)
        name = admission.owner.instance_name or admission.owner.instance
        store.create(db, {**values, "topic_id": topic, "instance_name": name,
                          "chat_title": _chat_title(db, admission, config, topic or caller.session_id)})
        return card_stands_in(db, reader, caller.session_id, topic)


def _require_offer_account(admission, caller, instance_kind):
    context = caller.resource_user_context or {}
    subject = context.get("sub") if caller.is_remote else admission.owner.subject
    if (caller.is_remote or admission.account is not None) and subject != admission.link.account_id:
        raise MobileError("account_changed", 403)
    if admission.account is not None and instance_kind == "organization":
        if (context.get("sub"), context.get("vibe_instance_id")) != (admission.link.account_id, admission.owner.instance):
            raise MobileError("account_changed", 403)


def _offer_frame(connection, request_id, *, generation):
    from core.handlers.browser_account_channel import admission_writer

    admission = connection.admission
    if admission.account is not None:
        with admission_writer(scope=admission.scope, admission=admission, generation=generation,
                              max_age=ACCOUNT_ACTIVE_MAX_AGE) as (db, config):
            return _read_offer_frame(db, connection, request_id, config, int(time.time()))
    with devices._preflight_read() as db:
        config, now = V2Config.load(), int(time.time())
        if _link_change(db, admission, config, now):
            return None
        return _read_offer_frame(db, connection, request_id, config, now)


def _read_offer_frame(db, connection, request_id, config, now):
    request = store.read(db, request_id)
    if (request is None or request["connection_id"] != connection.id or request["state"] != "pending"
            or request["expires_at"] <= now):
        return None
    frame = {"type": "handover.offer", "request_id": request_id, "target": request["target"],
             "expires_at": request["expires_at"], "instance_name": request["instance_name"]}
    if request["chat_title"] is not None and _chat_title(
        db, connection.admission, config, request["topic_id"] or request["session_id"],
    ) is not None:
        frame["chat_title"] = request["chat_title"]
    return frame


def _read_request(request_id):
    with devices._preflight_read() as db:
        return store.read(db, request_id)


def _cancel_request(request_id, session_id, chain, live, *, decision, scope, account):
    with device_channel_release.browser_operation_writer(decision=decision, scope=scope, account=account) as db:
        grant = grants.find(db, request_id=request_id)
        if grant is not None and (grant["session_id"], grant["root_turn_id"]) == (session_id, chain):
            return None, {"request_id": request_id, "code": "accepted", "hold_id": grant["id"]}
        request = store.read(db, request_id)
        if request is None or (request["session_id"], request["run_chain_id"]) != (session_id, chain):
            raise MobileError("request_unknown", 404)
        connection_id = request["connection_id"]
        if request["state"] == "pending" and (connection_id not in live or time.time() >= request["expires_at"]):
            raise MobileError("request_expired", 409)
        if request["state"] != "pending":
            return None, {"request_id": request_id, "code": request["state"]}
        store.settle(db, request_id, "request_cancelled")
        return connection_id, {"request_id": request_id, "code": "request_cancelled"}


def _cancel_pending(ids):
    with registry.settings_writer() as db:
        cancelled = []
        for request_id in ids:
            request = store.read(db, request_id)
            if request is not None and request["state"] == "pending":
                store.settle(db, request_id, "request_cancelled")
                cancelled.append((request_id, request["connection_id"]))
        return cancelled


def _remove_connection_requests(connection_id):
    with registry.settings_writer() as db:
        store.disconnect(db, connection_id)
