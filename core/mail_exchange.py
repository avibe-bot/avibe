"""The controller's private exchange. All entry points are synchronous worker operations."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Engine

from config.paths import get_state_dir
from config.v2_config import V2Config, config_file_lock
from core import mail, mail_notice, mail_pins, mail_state
from core.inbox_events import bus
from core.mail import Address, MailError, MailStore
from core.mail_exchange_work import read_marker
from core.mail_peer import Opened, PeerMailStore, Wait
from core.mail_pins import Binding, Peer
from core.mail_relay import BATCH, PULL_BYTES, Failure, Receipt, Relay, RelayError, RelayStop, Row
from storage.device_registry import pairing_retired
from storage.lock import MigrationFileLock, MigrationLockTimeout
from storage.models import state_meta
from storage.state_switches import _enabled
from vibe import mail_custody as custody, mail_identity as identity, runtime
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.remote_access import device_binding


class State(str, Enum):
    OFF = "off"
    UNPAIRED = "unpaired"
    ABSENT = "relay_absent"
    REBIND = "rebind_required"
    AUTH = "authorization_missing"
    KEYCHAIN = "keychain_authorization_required"
    CUSTODY = "slot_unavailable"
    OWNER = "key_decision_required"
    RETRY = "retrying"
    READY = "ready"


class Outcome(str, Enum):
    ACCEPTED = "accepted"
    NO_SUCH_BOT = "no_such_bot"
    UNREADABLE = "unreadable"
    UNVERIFIED_SENDER = "unverified_sender"
    KEY_REPLACED = "key_replaced"
    EXPIRED = "expired"
    MAILBOX_FULL = "mailbox_full"
    NO_MAILBOX = "no_mailbox"
    HELD = "held"
    BLOCKED = "blocked"
    WAITING = "waiting"
    GIVEN_UP = "given_up"
    PAIRING_RESET = "pairing_reset"
    NOT_CONFIRMED = "not_confirmed"
    FAILED = "failed"
    UNAVAILABLE = "no_exchange"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    letter_id: str | None = None
    row_id: str | None = None
    to_addr: str | None = None
    attempted_at: str | None = None


class _NotWaiting(Exception):
    """The writer found no dispatchable letter at the final fence."""


class _Pause(Exception):
    def __init__(self, state: State):
        self.state = state


_SUBMIT_WAIT = 30
_SUBMIT_BUDGET = 95  # Shared by lock wait, registration, lookup and one send.
_SWITCH_ROW = mail_state.SWITCH_ROW
_MARKER = "mail.exchange"
_TTL = timedelta(hours=24)
_SLOW = {State.ABSENT: 3600, State.REBIND: 900, State.OWNER: 900, State.AUTH: 600,
         State.KEYCHAIN: 300, State.CUSTODY: 120, State.UNPAIRED: 30, State.OFF: 30}


def _now() -> float:
    return mail._now().timestamp()


def _unexpected(place: str, exc: Exception) -> None:
    # Never attach the exception, message, request or traceback to the record.
    logging.getLogger(__name__).warning("Mail exchange %s: %s", place, type(exc).__name__)


def _future(stamp: float) -> bool:
    return 0 < stamp - _now() <= 3600  # Ignore impossible deadlines after a clock correction.


def _outcome(store: PeerMailStore, session_id: str, letter_id: str) -> Result:
    status, to_addr = store.receipt(letter_id, session_id=session_id, answering=True)
    if not status:
        raise LookupError
    try:
        outcome = Outcome(status.reason if status.state == "failed" else status.state)
    except ValueError:
        outcome = Outcome.FAILED
    if status.state == "failed" and outcome in (Outcome.WAITING, Outcome.HELD, Outcome.ACCEPTED):
        outcome = Outcome.FAILED
    return Result(outcome, letter_id, status.row_id, to_addr, status.attempted_at)


@dataclass
class _Marker:
    """Non-secret crash recovery only. No credentials, keys, letters or lease tokens in state_meta."""

    binding: str
    withdraw: bool = False
    absent_until: float = 0
    rejected: str = ""
    deleting: str = ""
    collecting: bool = False
    paused_pairing: str = ""
    unavailable_since: float = 0
    unavailable_slot: str = ""

    @classmethod
    def read(cls, engine, binding):
        tag = hashlib.sha256(f"{binding.backend_origin}\0{binding.local_instance_id}".encode()).hexdigest()
        with engine.connect() as conn:
            raw = conn.scalar(select(state_meta.c.value_json).filter_by(key=_MARKER))
        data = read_marker(raw)
        saved = cls(tag)
        if data.get("binding", tag) == tag:
            saved.withdraw = data.get("withdraw", False)
            saved.collecting = data.get("collecting") is True
            for attr in ("rejected", "deleting", "paused_pairing", "unavailable_slot"):
                value = data.get(attr)
                if isinstance(value, str) and len(value) == 64:
                    setattr(saved, attr, value)
            since = data.get("unavailable_since")
            if type(since) in (int, float) and 0 < since <= _now():
                saved.unavailable_since = since
            stamp = data.get("absent_until")
            if type(stamp) in (int, float) and _now() < stamp <= _now() + 3600:
                saved.absent_until = stamp
        return saved, data.get("binding", tag) != tag

    def save(self, engine):
        with engine.begin() as conn:
            if not self.withdraw and not self.rejected and not self.unavailable_since and self.absent_until <= _now():
                conn.execute(state_meta.delete().filter_by(key=_MARKER))
                return
            values = dict(value_json=json.dumps(vars(self)), updated_at=mail._now().isoformat())
            conn.execute(insert(state_meta).values(key=_MARKER, **values).on_conflict_do_update(
                index_elements=[state_meta.c.key], set_=values))


@dataclass
class _InHand:
    revision: str
    key_id: str
    sealed: dict[str, Row] = field(default_factory=dict)
    rows: dict[str, Receipt] = field(default_factory=dict)

    def add(self, rows: tuple[Row, ...]) -> None:
        # A new lease supersedes the old one; replay from durable decisions.
        # Bound retained ciphertext by both count and bytes. Eviction never
        # answers a lease: the relay will offer it again.
        for row in rows:
            self.rows.pop(row.id, None)
            self.sealed.pop(row.id, None)
            self.sealed[row.id] = row
        size = 0
        for row in reversed(list(self.sealed.values())):
            size += len(row.letter["sealed"]) if row.letter else 0
            if size > 2 * PULL_BYTES:
                del self.sealed[row.id]
        while len(self.sealed) > 2 * BATCH:
            del self.sealed[next(iter(self.sealed))]


class _Round:
    """One live admission. Never hold a config or database writer lock across network/helper I/O."""

    def __init__(self, exchange: MailExchange, deadline: float | None = None, *, independent: bool = False):
        self.exchange = exchange
        self.engine = exchange.engine
        self.config = V2Config.load(recover=False)
        cloud = self.config.remote_access.vibe_cloud
        credentials = cloud.runtime_credentials()
        if not credentials and cloud.is_runtime_paired():
            raise _Pause(State.AUTH)
        if not credentials or reset_in_progress():
            raise _Pause(State.UNPAIRED)
        origin, instance, _ = credentials
        if cloud.backend_url not in (origin, origin + "/") or instance != cloud.instance_id:
            raise _Pause(State.UNPAIRED)
        self.scope = identity.MailScope(origin, instance, pairing_epoch(self.config), device_binding(self.config))
        self.label = mail.instance_label(self.config)
        self.binding = Binding(origin, instance)
        self.store = PeerMailStore(MailStore(self.engine, self.config), self.binding, self.label)
        self.marker, self.stale_marker = _Marker.read(self.engine, self.binding)
        self.network_failed = False
        # A lookup may overlap the long pull. Share its rate limits, never its abort callback.
        stop = exchange.lookup_stop if independent else exchange.stop
        self.relay = Relay(credentials, self.check, limits=exchange.limits, stop=stop)
        self.relay.deadline = deadline
        self.state = State.READY
        self.attested = False
        self.submission: Result | None = None
        self.target: Address | None = None
        self.author: str | None = None
        self.snapshot: identity.MailKeySnapshot | None = None
        self.file_revision = None
        self.pairing = mail_state.digest(asdict(self.scope))
        with self.engine.connect() as conn:
            self.switch = conn.execute(_SWITCH_ROW).first()
            self.enabled = bool(self.switch and _enabled(self.switch.value_json))
            self.decision = mail_state.read(conn) if self.enabled else None
        self.view = mail_state.Observation(self.pairing, mail_state.digest(tuple(self.switch or ())))
        self.check()

    def check(self) -> None:
        service = self.exchange
        if self.relay.deadline is not None and time.monotonic() >= self.relay.deadline:
            raise _Pause(State.RETRY)
        if service.stop.is_set() or (service.requires_lease and not runtime.current_process_owns_service_instance()):
            raise _Pause(State.OFF)
        with config_file_lock(), self.engine.connect() as conn:
            if reset_in_progress() or pairing_retired(conn, binding=self.scope.device_binding, epoch=self.scope.pairing_epoch):
                raise _Pause(State.UNPAIRED)
            live = V2Config.read_network(recover=False).remote_access.vibe_cloud
            cloud = self.config.remote_access.vibe_cloud
            if (live.runtime_credentials() != cloud.runtime_credentials() or live.session_secret != cloud.session_secret
                    or live.public_url != cloud.public_url):
                raise _Pause(State.UNPAIRED)
            if self.switch != conn.execute(_SWITCH_ROW).first():
                raise _Pause(State.RETRY)
            if self.file_revision:
                try:
                    actual = identity.revision(self.scope, identity._read_file(damaged_ok=True))
                except OSError:
                    raise identity.MailIdentityUnavailableError() from None
                if actual != self.file_revision:
                    raise _Pause(State.RETRY)
            elif self.snapshot:
                # We already checked the live pairing and epoch under the same
                # lock. Reuse custody's file checks without a second config load.
                try:
                    current = identity._snapshot(self.scope, identity._read_file())
                except (OSError, ValueError):
                    raise identity.MailIdentityUnavailableError() from None
                if current != self.snapshot:
                    raise _Pause(State.RETRY)

    def commit(self, operation: Callable, *args, **kwargs):
        # Reset and pairing publication take the same lock. Store writers
        # independently recheck the live switch under their SQLite reservation.
        with config_file_lock():
            self.check()
            return operation(*args, **kwargs)

    def work(self, kind: str, operation: Callable, *args, item="") -> bool:
        """Isolate work, not admission. Only live scope/identity failures stop the round."""
        if self.exchange.stop.is_set():
            raise _Pause(State.OFF)
        delays = self.exchange.delays
        key = kind, item
        until, count = delays.get(key, (0, 0))
        if _future(until):
            return False
        state, retry = State.RETRY, 0
        try:
            operation(*args)
        except (_Pause, identity.MailIdentityUnavailableError):
            raise
        except RelayError as exc:
            if exc.code in (Failure.ABSENT, Failure.UNAUTHORIZED, Failure.FORBIDDEN, Failure.REBIND, Failure.REPLACE):
                raise
            if exc.code == Failure.NETWORK:
                self.network_failed = True
            if exc.code == Failure.STATE:
                self.exchange.active = None
            retry = exc.retry_after
        except custody.MailCustodyError as exc:
            self.exchange.active = None
            state = State.KEYCHAIN if exc.authorization_required else State.CUSTODY
        except MailError as exc:
            if exc.code == "mailbox_disabled":
                raise _Pause(State.RETRY) from None
        except Exception as exc:
            _unexpected(kind, exc)
        else:
            delays.pop(key, None)
            return True
        if self.state == State.READY or state == State.KEYCHAIN:
            self.state = state
        count = min(count + 1, 6)
        delays[key] = _now() + max(retry, _SLOW.get(state, 15 * 2 ** count)), count
        while len(delays) > 2048:
            delays.pop(next(iter(delays)))
        return False

    def _remember(self, *, withdraw: bool) -> None:
        if self.marker.withdraw != withdraw or self.marker.absent_until or self.marker.deleting:
            self.marker.withdraw = withdraw
            self.marker.deleting = ""
            self.marker.absent_until = 0
            self.commit(self.marker.save, self.engine)

    def register(self) -> None:
        from core.mail_registration import Registration

        Registration(self).register()

    def withdraw(self) -> None:
        if not self.marker.withdraw:
            if self.stale_marker:
                # A different pairing cannot withdraw the old publication.
                self.commit(self.marker.save, self.engine)
            return
        if self.exchange.in_hand:
            try:
                self.snapshot = identity.read_snapshot(config=self.config)
                self.flush()
            except (_Pause, RelayError, identity.MailIdentityUnavailableError):
                pass  # No usable answer. GET and DELETE still check live admission.
            except Exception as exc:
                _unexpected("settle before withdrawal", exc)
            finally:
                self.snapshot = self.exchange.in_hand = None
        record = self.relay.get()
        # Consume the state even if an uncertain PUT has not arrived yet.
        # A changed, off record already settles a lost DELETE response.
        token = hashlib.sha256(record.state.encode()).hexdigest()
        if record.on or not self.marker.deleting or self.marker.deleting == token:
            self.marker.deleting = token
            self.commit(self.marker.save, self.engine)
            self.relay.delete(record.state)
        self._remember(withdraw=False)

    def flush(self) -> None:
        pending = self.exchange.in_hand
        if not pending:
            return
        if pending.revision != self.snapshot.revision:
            self.exchange.in_hand = None  # Re-pull under the new admission.
            return
        for refuse in (False, True):
            action = "refuse" if refuse else "ack"
            ready = [row for row in pending.rows.values() if (row.reason is not None) == refuse]
            # Batch fresh decisions. If a batch fails, retry its members
            # separately so one malformed answer cannot pin the entire batch.
            delays = self.exchange.delays
            fresh = [r for r in ready if (action, r.id) not in delays]
            batches = [fresh[i:i + BATCH] for i in range(0, len(fresh), BATCH)]
            batches.extend([r] for r in ready if (action, r.id) in delays)
            for batch in batches:
                if not self.relay.available(action):
                    break
                key = batch[0].id
                if self.work(action, self.relay.settle, pending.key_id, batch, item=key):
                    for row in batch:
                        del pending.rows[row.id]  # Never transplant a stale decision onto another lease.
                elif (action, key) in delays:
                    for row in batch[1:]:
                        delays[action, row.id] = delays[action, key]
        while len(pending.rows) > 2 * BATCH:
            del pending.rows[next(iter(pending.rows))]
        if not pending.sealed and not pending.rows:
            self.exchange.in_hand = None

    def _receive(self, row: Row, directory: dict):
        if wait := self.commit(self.store.reserve_open, row.id):
            return wait
        self.check()
        opened = identity.open_letter(self.snapshot, addressed_key_id=row.key_id, letter=row.letter, config=self.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        if isinstance(opened, custody.MailOpenRejected):
            return self.commit(self.store.reject_unreadable, recipient_key_id=row.key_id, relay_row_id=row.id)
        sender = opened.sender_id
        if opened.kind == 1 and sender not in directory:
            try:
                directory[sender] = self.relay.lookup(instance_id=sender)
            except RelayError as exc:
                if exc.code != Failure.NO_MAILBOX:
                    directory[sender] = exc.code
                    raise
                directory[sender] = None
        if isinstance(directory.get(sender), Failure):
            raise RelayError(directory[sender])
        facts = Opened(row.key_id, row.letter["letter_id"], opened.kind, sender, opened.sender_seal_key,
                       opened.sender_sign_key, opened.sender_key_id)
        sealed = row.letter["sealed"]
        return self.commit(self.store.receive, facts, opened.content, relay_row_id=row.id,
                           sealed=custody.decode_field(sealed, len(sealed) * 3 // 4), directory=directory.get(sender))

    def pull(self) -> None:
        service = self.exchange
        if wait := self.store.open_budget():
            service.next_pull = wait.retry_at.timestamp()
            return
        if not self.relay.available("pull"):
            service.next_pull = self.relay.limits["pull"]
            return
        # Avoid taking leases when this machine cannot open its slot.
        key = self.snapshot.current.key_id
        if not self.attested:
            self.check()
            identity.attest_snapshot(self.snapshot, target="current", config=self.config)
        self.attested = True
        answer = self.relay.pull(key)
        service.next_pull = _now() + min(3600, answer.poll_after_seconds * random.uniform(0.95, 1.05))
        if answer.letters:
            if service.in_hand is None:
                service.in_hand = _InHand(self.snapshot.revision, key)
            service.in_hand.add(answer.letters)
            self.decide()

    def decide(self) -> None:
        pending = self.exchange.in_hand
        if not pending or pending.revision != self.snapshot.revision:
            self.exchange.in_hand = None
            return
        directory = {}

        def decide_one(row: Row) -> None:
            result = self._receive(row, directory)
            if isinstance(result, Wait):
                if self.store.open_budget():
                    return  # Local capacity, keep the original lease for refill.
            else:
                pending.rows[row.id] = Receipt(row.id, row.lease_token, result.reason)
                if result.arrival:
                    mail_notice.notify_arrival(self.engine, result.arrival.to_bot)
            del pending.sealed[row.id]

        for row in list(pending.sealed.values()):
            if self.exchange.submitting.is_set() or self.store.open_budget():
                break
            self.work("receive", decide_one, row, item=row.id)
        if self.exchange.submitting.is_set():
            self.exchange.resume = True
        self.flush()

    def notes_due(self) -> bool:
        if self.marker.collecting:
            return True  # The last kept batch may still need confirmation.
        last = self.store.last_note_source()
        if last is None:
            return False
        age = mail._now() - last
        return age < timedelta(days=21) and (age < timedelta(minutes=10) or not _future(self.exchange.notes_at))

    def notes(self) -> None:
        kept = []
        seen = set()
        for _ in range(10):  # Bound even a maliciously replenished queue.
            notes = self.relay.notes(kept)
            # Persist only the obligation, never a receipt. A crash after
            # recording the last reason must not strand its note forever.
            if self.marker.collecting != bool(notes):
                self.marker.collecting = bool(notes)
                self.commit(self.marker.save, self.engine)
            if not notes:
                self.exchange.notes_at = _now() + 900
                return
            kept = []
            for note in notes:
                if note.id in seen:
                    continue
                seen.add(note.id)
                if self.work("note", self._record_note, note, item=note.id):
                    kept.append(note.id)
            if not kept:
                break

    def _record_note(self, note) -> None:
        self.commit(self.store.finish, note.letter_id, reason=note.reason)

    def _recipient(self, peer: Peer) -> custody.MailRecipient:
        return custody.MailRecipient(peer.instance_id, *peer.keys())

    def validate_target(self, peer: Peer) -> None:
        mail_pins.validate_peer(peer, self.binding, self.label)
        with self.engine.connect() as conn:
            if mail_pins.blocked(conn, self.binding, peer.instance_id):
                return  # The store owns the terminal block decision.
            previous = mail_pins.snapshot(conn, self.binding, peer).previous
        if not previous or previous.keys() != peer.keys():
            self.validate_keys(peer)

    def validate_keys(self, peer: Peer) -> None:
        # Only avault validates both points. Never send this disposable seal.
        self.check()
        identity.seal_letter(self.snapshot, recipient=self._recipient(peer), letter_id=str(uuid4()),
                             content=b"\0", config=self.config)

    def preflight(self, session_id, address, subject, body, reply_to) -> None:
        self.target, self.author = self.commit(
            self.store.preflight, session_id, address, subject, body, reply_to=reply_to)

    def unqueued(self, outcome: Outcome) -> Result:
        return Result(outcome, to_addr=str(self.target) if self.target else None)

    def enqueue(self, session_id, peer, subject, body, reply_to) -> Result:
        if self.author and peer.instance_id != self.author:
            raise MailError("not_found")
        self.target = Address(self.target.bot, peer.label)
        queued = self.commit(self.store.queue, session_id, peer, self.target.bot, subject, body, reply_to=reply_to)
        # Once queued, even a lost first answer must return the handle.
        self.submission = Result(Outcome(queued.state), queued.letter_id, queued.envelope.id, queued.envelope.to_addr)
        return self.submission

    def from_pin(self, session_id, address, subject, body, reply_to) -> Result:
        # A busy pull may own the network lane, not the database. Never guess
        # from a historical alias; both current indexes must agree.
        with config_file_lock():
            self.preflight(session_id, address, subject, body, reply_to)
            with self.engine.connect() as conn:
                owner = self.author if address is None else conn.scalar(select(mail_pins.addresses.c.instance_id).filter_by(
                    **asdict(self.binding), label=address.label))
                peer = mail_pins._pin(conn, self.binding, owner) if owner else None
                if peer and address is None and conn.scalar(select(mail_pins.addresses.c.instance_id).filter_by(
                        **asdict(self.binding), label=peer.label)) != peer.instance_id:
                    return self.unqueued(Outcome.UNAVAILABLE)
            if not peer or (address is not None and peer.label != address.label):
                return self.unqueued(Outcome.UNAVAILABLE)
            return self.enqueue(session_id, peer, subject, body, reply_to)

    def queue(self, session_id: str, address: Address | None, subject: str, body: str, reply_to: str | None) -> Result:
        # Failed selectors spend no sender slots. Bound these separately per
        # Bot so a stream of misses cannot drain everyone's lookup budget.
        misses = self.exchange.misses
        recent = [t for t in misses.get(session_id, ()) if _future(t)]
        if len(recent) >= 10:
            raise MailError("rate_limited", retry_after=max(1, int(recent[0] - _now()) + 1))
        try:
            peer = (self.relay.lookup(instance_id=self.author) if address is None
                    else self.relay.lookup(label=address.label))
            if self.author and peer.instance_id != self.author:
                raise MailError("not_found")
            self.validate_target(peer)
            result = self.enqueue(session_id, peer, subject, body, reply_to)
        except (RelayError, MailError, LookupError, custody.MailCustodyError) as exc:
            misses[session_id] = [*recent, _now() + 60]
            if len(misses) > 512:
                misses.pop(next(iter(misses)))
            if isinstance(exc, MailError) and exc.code == "blocked":
                return self.unqueued(Outcome.BLOCKED)
            raise
        if result.outcome == Outcome.WAITING and self.relay.available("send"):
            self.work("send", self.attempt, result.letter_id, peer, item=result.letter_id)
            return self.commit(_outcome, self.store, session_id, result.letter_id)
        return result

    def attempt(self, letter_id: str, expected: Peer) -> None:
        status = self.store.status(letter_id)
        if not status or status.state != "waiting":
            return
        deadline = datetime.fromisoformat(status.waiting_since) + _TTL
        dispatch = None

        def before_write(request_deadline: float) -> None:
            nonlocal dispatch
            dispatch = self.commit(self.store.attempting, letter_id, waiting_since=status.waiting_since)
            if dispatch is None:
                raise _NotWaiting
            if time.monotonic() >= request_deadline or self.exchange.stop.is_set():
                self.store.declined(letter_id, dispatch)
                raise RelayError(Failure.NETWORK)
            if self.submission:
                # Keep the fallback accurate if shutdown prevents the receipt read.
                self.submission = replace(self.submission, attempted_at=dispatch.previous or dispatch.stamp)

        for attempt in range(2):
            dispatch = None
            if mail._now() >= deadline:
                self.expire_one(letter_id)
                return
            try:
                # The address is resolved once, when writing. A later owner of
                # the name must never become the target of a queued retry.
                peer = self.relay.lookup(instance_id=expected.instance_id)
                self.validate_target(peer)
                content = self.commit(self.store.prepare, letter_id, peer)
                if content is None:
                    return
                self.check()
                sealed = identity.seal_letter(self.snapshot, recipient=self._recipient(peer), letter_id=letter_id,
                                              content=content, config=self.config)
                self.relay.send(self.snapshot.current.key_id, peer, letter_id, sealed, before_write=before_write)
                self.commit(self.store.finish, letter_id)
                return
            except _NotWaiting:
                self.expire_one(letter_id)
                return
            except RelayError as exc:
                if dispatch and not exc.code.uncertain_after_write:
                    self.store.declined(letter_id, dispatch)
                    if self.submission:
                        self.submission = replace(self.submission, attempted_at=dispatch.previous)
                if exc.code in (Failure.NO_MAILBOX, Failure.FULL):
                    # Only the *first* definitive answer describes this letter.
                    # A prior dispatch could have succeeded despite a lost reply.
                    if status.attempted_at and exc.code == Failure.FULL:
                        raise
                    self.commit(self.store.finish, letter_id, reason=exc.code.value)
                    return
                if self.submission and exc.code in (Failure.KEY, Failure.STATE, Failure.NOTES):
                    if exc.code == Failure.STATE:
                        self.exchange.active = None
                    if exc.code == Failure.NOTES:
                        self.marker.collecting = True
                        self.commit(self.marker.save, self.engine)
                    return  # Reconciliation and retries belong to the service lane.
                if attempt:
                    raise
                if exc.code == Failure.NOTES:
                    self.notes()
                elif exc.code == Failure.STATE:
                    self.exchange.active = None
                    self.register()
                    self.verify_address()
                elif exc.code != Failure.KEY:
                    raise
                # Fresh lookup and prepare even for an unchanged key.

    def release_holds(self) -> None:
        """Replay only owner-approved sealed holds, including after a crash. Never settle them twice."""
        # Limit after selecting this key. An entire older page may still be
        # sealed under a different key after restoring a backup.
        for hold in self.store.ready_holds(recipient=self.snapshot.current.key_id):
            if self.exchange.submitting.is_set() or self.store.open_budget():
                break
            self.work("hold", self.release, hold, item=hold.sequence)

    def release(self, hold) -> None:
        if self.commit(self.store.reserve_open, "hold:" + hold.letter_id):
            return
        self.check()
        opened = identity.open_letter(self.snapshot, addressed_key_id=hold.recipient_key_id,
            letter={"letter_id": hold.letter_id, "sealed": custody.encode_field(hold.sealed)}, config=self.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            if opened.failed_slot:
                raise custody.SlotUnavailable()
            raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        if isinstance(opened, custody.MailOpenRejected):
            self.commit(self.store.reject_hold, hold)
            return
        facts = Opened(hold.recipient_key_id, hold.letter_id, opened.kind, opened.sender_id,
                       opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id)
        result = self.commit(self.store.release, facts, opened.content, sealed=hold.sealed)
        if result and result.arrival:
            mail_notice.notify_arrival(self.engine, result.arrival.to_bot)

    def expire_one(self, letter_id: str) -> None:
        status = self.store.status(letter_id)
        if status and status.state == "waiting" and mail._now() >= datetime.fromisoformat(status.waiting_since) + _TTL:
            self.commit(self.store.finish, letter_id, reason=Outcome.GIVEN_UP.value)

    def expire(self) -> None:
        for letter_id, _ in self.store.pending(limit=20):
            self.work("expire", self.expire_one, letter_id, item=letter_id)
        if not _future(self.exchange.cleanup_at):
            self.commit(self.store.expire_holds)
            self.exchange.cleanup_at = _now() + 3600

    def verify_address(self) -> None:
        service = self.exchange
        if service.label == self.label and _future(service.address_until):
            return
        try:
            own = self.relay.lookup(instance_id=self.scope.instance_id)
        except RelayError as exc:
            if exc.code == Failure.NO_MAILBOX:
                raise RelayError(Failure.STATE) from None
            raise
        slot = self.snapshot.current
        if own.keys() != (slot.seal_key, slot.sign_key, slot.key_id) or own.label != self.label:
            raise RelayError(Failure.STATE)
        if service.label != self.label:
            self.commit(self.store.remember_address)
            service.label = self.label
        service.address_until = _now() + 3600

    def outbox(self) -> None:
        # Skip paused letters, not just a fixed prefix of the oldest page.
        for letter_id, peer in self.store.pending(limit=min(1024, 16 + len(self.exchange.delays))):
            if self.network_failed or self.exchange.submitting.is_set() or not self.relay.available("send"):
                break
            self.work("send", self.attempt, letter_id, peer, item=letter_id)

    def collect(self) -> None:
        if self.notes_due():
            self.notes()

    def run(self, submit=None) -> Result | None:
        service = self.exchange
        if not self.enabled:
            service.active = None
            self.withdraw()
            raise _Pause(State.OFF)
        if self.marker.absent_until > _now():
            raise _Pause(State.ABSENT)
        if self.label == "local":
            raise _Pause(State.UNPAIRED)
        if submit:
            self.preflight(*submit)
        self.register()
        self.verify_address()
        if submit:
            return self.queue(*submit)
        self.work("in hand", self.decide)
        self.work("holds", self.release_holds)
        if service.submitting.is_set():
            return None
        if not _future(service.next_pull):
            self.work("notes", self.collect)
            self.work("pull", self.pull)
        self.work("outbox", self.outbox)
        return None


class MailExchange:
    """One controller generation. SQLite owns decisions, the key file owns candidates."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.stop = RelayStop()
        self.lookup_stop = RelayStop()
        self.submitting = threading.Event()
        self._submit_lock = threading.Lock()
        self._submitters = 0
        self.resume = False
        self.requires_lease = runtime.service_instance_lock_attached_to_process()
        self.state = State.OFF
        self.active: str | None = None
        self.candidate_recheck = 0.0
        self.label = None
        self.in_hand: _InHand | None = None
        self.next_pull = self.retry_at = self.address_until = 0.0
        self.failures = 0
        self.delays: dict[tuple, tuple[float, int]] = {}
        self.limits: dict[str, float] = {}
        self.misses: dict[str, list[float]] = {}
        self.cleanup_at = self.notes_at = 0.0
        self._scope = None
        self.observation = mail_state.Observation()
        self._last_request = None
        self.lane_busy = False

    def _observe(self, view: mail_state.Observation) -> None:
        if self.observation != view:
            self.observation = view
            bus.publish(mail_state.UPDATED, {})

    def lookup(self, instance_id: str, deadline: float) -> Peer | None:
        """Directory validation only. No exchange lane lock, registration or change to a pin."""
        try:
            custody.validate_instance_id(instance_id)
            if self.stop.is_set() or self.state not in (State.READY, State.RETRY) or not self.active:
                return None
            with self.engine.connect() as conn:
                if not mail.mailbox_enabled(conn):
                    return None
            current = _Round(self, deadline, independent=True)
            if not current.enabled or self._scope != (current.scope, current.switch, current.label):
                return None
            current.snapshot = identity.read_snapshot(config=current.config)
            if not current.snapshot.current or self.active != current.snapshot.revision:
                return None
            peer = current.relay.lookup(instance_id=instance_id)
            mail_pins.validate_peer(peer, current.binding, current.label)
            current.validate_keys(peer)
            current.check()
            if self.state in (State.READY, State.RETRY) and self.active == current.snapshot.revision:
                return peer
        except (_Pause, MailError, RelayError, identity.MailIdentityUnavailableError, custody.MailCustodyError):
            pass
        except Exception as exc:
            _unexpected("lookup", exc)
        return None

    def _pause(self, state: State, retry: float = 0) -> None:
        self.state = state
        self.failures = min(6, self.failures + 1)
        self.retry_at = _now() + max(retry, _SLOW.get(state, 15 * 2 ** self.failures))
        if state not in (State.RETRY, State.CUSTODY, State.KEYCHAIN):
            self.active = None

    def _cycle(self, submit=None, *, wake=False, deadline=None, recheck=False) -> Result | None:
        if (not submit and not self.stop.is_set()
                and (not self.requires_lease or runtime.current_process_owns_service_instance())
                and mail_state.expire_request(self.engine)):
            self.retry_at = 0
        round_ = _Round(self, deadline)
        job = round_.decision
        requested = job and job.phase == "asked" and job.seen != self._last_request
        switched_pair = round_.marker.paused_pairing and round_.pairing != round_.marker.paused_pairing
        if recheck or requested or switched_pair:
            if round_.marker.absent_until:
                round_.marker.absent_until = 0
                round_.marker.paused_pairing = ""
                round_.commit(round_.marker.save, self.engine)
            if requested:
                self._last_request = job.seen
            self.next_pull = self.retry_at = 0
            self.delays.clear()
        scope = (round_.scope, round_.switch, round_.label)
        if self._scope != scope:
            self._scope = scope
            self.active = self.label = None
            self.next_pull = self.retry_at = self.address_until = self.notes_at = self.cleanup_at = 0
            self.failures = 0
            self.delays.clear()
            self.limits.clear()
            self.misses.clear()
        if round_.enabled and not submit:
            # The outbox clock runs even when the directory or helper is down.
            round_.work("expiry", round_.expire)
        if _future(self.retry_at):
            return None
        if wake:
            self.next_pull = 0
        try:
            result = round_.run(submit)
        except RelayError as exc:
            if submit and self.active and not round_.submission and round_.label == self.label:
                if exc.code == Failure.NO_MAILBOX:
                    return round_.unqueued(Outcome.NO_MAILBOX)
                if exc.code in (Failure.LIMIT, Failure.NETWORK, Failure.UNAVAILABLE, Failure.PROTOCOL):
                    return round_.unqueued(Outcome.UNAVAILABLE)
            state = {Failure.REBIND: State.REBIND, Failure.ABSENT: State.ABSENT,
                     Failure.UNAUTHORIZED: State.AUTH, Failure.FORBIDDEN: State.AUTH,
                     Failure.REPLACE: State.OWNER}.get(exc.code, State.RETRY)
            if exc.code in (Failure.REBIND, Failure.UNAUTHORIZED):
                round_.view = replace(round_.view, line="pair_again")
            if exc.code == Failure.ABSENT:
                round_.marker.paused_pairing = round_.pairing
                round_.marker.absent_until = _now() + 3600
                try:
                    round_.commit(round_.marker.save, self.engine)
                except Exception as failure:
                    # The cooldown is secondary. If admission just closed,
                    # never tell a Bot its durable submission did not happen.
                    if not round_.submission:
                        raise
                    if not isinstance(failure, (_Pause, identity.MailIdentityUnavailableError)):
                        _unexpected("cooldown", failure)
                    return round_.submission
            if exc.code in (Failure.STATE, Failure.PROTOCOL, Failure.NO_MAILBOX):
                self.active = None
            self._pause(state, exc.retry_after)
        except _Pause as exc:
            self._pause(exc.state)
            if exc.state == State.ABSENT:
                self.retry_at = round_.marker.absent_until
        except custody.MailCustodyError as exc:
            if submit and self.active and not exc.authorization_required:
                return round_.submission or round_.unqueued(Outcome.UNAVAILABLE)
            self._pause(State.KEYCHAIN if exc.authorization_required else State.CUSTODY)
        except identity.MailForeignSlotError:
            self._pause(State.OWNER)
        except identity.MailIdentityUnavailableError:
            self._pause(State.CUSTODY)
        except Exception as exc:
            if not round_.submission:
                raise
            _unexpected("submission", exc)
            self._pause(State.RETRY)
        else:
            self.state = round_.state
            self.failures = self.retry_at = 0
            return result
        finally:
            view = round_.view
            if self.state == State.ABSENT:
                view = replace(view, line="not_offered")
            elif self.state == State.KEYCHAIN:
                view = replace(view, line="allow")
            # A send may discover a fault and start a long pause before the
            # next tick. A failed preflight without evidence must not erase it.
            if not submit or view.line:
                self._observe(view)
        return round_.submission or (round_.unqueued(Outcome.UNAVAILABLE) if submit else None)

    def tick(self, *, wake: bool = False, recheck: bool = False) -> float:
        """Run on the supervisor's worker; never let data-bearing exceptions reach its logger."""
        self.lane_busy = False
        try:
            with MigrationFileLock(get_state_dir() / "mail-exchange.lock", timeout_seconds=0):
                self._cycle(wake=wake, recheck=recheck)
        except MigrationLockTimeout:
            self.lane_busy = True
            return 2
        except _Pause as exc:
            self._pause(exc.state)
            self._observe(mail_state.Observation())
        except Exception as exc:
            _unexpected("tick", exc)
            self._pause(State.RETRY)
            self._observe(mail_state.Observation())
        if _future(self.retry_at):
            return max(1, min(30, self.retry_at - _now()))
        due = self.delays.get(("pull", ""), (self.next_pull, 0))[0]
        if self.resume:
            self.resume = False
            return 1
        return max(1, min(30, due - _now()))

    def send(self, session_id: str, address: Address | None, subject: str, body: str, *, reply_to: str | None = None) -> Result:
        """Bot submission. No acceptance claim until the relay answers. Local validation uses MailError."""
        started = time.monotonic()
        end = started + _SUBMIT_BUDGET
        destination = str(address) if address is not None else None
        try:
            MailStore(self.engine).caller(session_id)
            with self._submit_lock:
                self._submitters += 1
                self.submitting.set()
            try:
                deadline = started + _SUBMIT_WAIT
                while not self.stop.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _Round(self, end).from_pin(session_id, address, subject, body, reply_to)
                    try:
                        with MigrationFileLock(get_state_dir() / "mail-exchange.lock", timeout_seconds=min(.1, remaining)):
                            result = self._cycle((session_id, address, subject, body, reply_to), deadline=end)
                            return result or Result(Outcome.UNAVAILABLE, to_addr=destination)
                    except MigrationLockTimeout:
                        continue
                return Result(Outcome.UNAVAILABLE, to_addr=destination)
            finally:
                with self._submit_lock:
                    self._submitters -= 1
                    if not self._submitters:
                        self.submitting.clear()
        except MailError as exc:
            if exc.code == "blocked":
                return Result(Outcome.BLOCKED, to_addr=destination)
            if exc.code not in ("mailbox_disabled", "directory_unusable"):
                raise
        except LookupError:
            raise MailError("not_found") from None
        except _Pause:
            pass
        except Exception as exc:
            _unexpected("send", exc)
        return Result(Outcome.UNAVAILABLE, to_addr=destination)
