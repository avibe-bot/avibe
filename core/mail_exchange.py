"""The controller's private exchange. All entry points are synchronous worker operations."""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Engine

from config.paths import get_state_dir
from config.v2_config import V2Config, config_file_lock
from core import mail, mail_notice, mail_pins
from core.mail import Address, MailError, MailStore
from core.mail_peer import Opened, PeerMailStore, Wait
from core.mail_pins import Binding, Peer
from core.mail_relay import Failure, Receipt, Relay, RelayError, Row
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
    UNAVAILABLE = "no_exchange"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    letter_id: str | None = None
    row_id: str | None = None


class _Pause(Exception):
    def __init__(self, state: State):
        self.state = state


_SWITCH = "experimental.mailbox"
_SWITCH_ROW = select(state_meta.c.value_json, state_meta.c.updated_at).filter_by(key=_SWITCH)
_MARKER = "mail.exchange"
_TTL = timedelta(hours=24)
_SLOW = {State.ABSENT: 3600, State.REBIND: 900, State.OWNER: 900, State.AUTH: 600,
         State.KEYCHAIN: 300, State.CUSTODY: 120, State.UNPAIRED: 30, State.OFF: 30}


def _now() -> float:
    return mail._now().timestamp()


def _outcome(store: PeerMailStore, session_id: str, letter_id: str) -> Result:
    status = store.status(letter_id, session_id=session_id)
    if not status:
        raise LookupError
    reason = status.reason or status.state
    if reason in ("address_changed", "missing_letter", "pairing_reset"):
        return Result(Outcome.UNAVAILABLE, letter_id, status.row_id)
    return Result(Outcome(reason), letter_id, status.row_id)


@dataclass
class _Marker:
    """Non-secret crash recovery only. No credentials, keys, letters or lease tokens in state_meta."""

    binding: str
    withdraw: bool = False
    absent_until: float = 0
    rejected: str = ""
    deleting: str = ""

    @classmethod
    def read(cls, engine, binding):
        tag = hashlib.sha256(f"{binding.backend_origin}\0{binding.local_instance_id}".encode()).hexdigest()
        with engine.connect() as conn:
            raw = conn.scalar(select(state_meta.c.value_json).filter_by(key=_MARKER))
        if raw:
            saved = cls(**json.loads(raw))
            if saved.binding == tag:
                return saved
        return cls(tag)

    def save(self, engine):
        with engine.begin() as conn:
            if not self.withdraw and not self.rejected and self.absent_until <= _now():
                conn.execute(state_meta.delete().filter_by(key=_MARKER))
                return
            values = dict(value_json=json.dumps(vars(self)), updated_at=mail._now().isoformat())
            conn.execute(insert(state_meta).values(key=_MARKER, **values).on_conflict_do_update(
                index_elements=[state_meta.c.key], set_=values))


@dataclass
class _InHand:
    revision: str
    key_id: str
    sealed: list[Row]
    rows: list[Receipt]


class _Round:
    """One live admission. Never hold a config or database writer lock across network/helper I/O."""

    def __init__(self, exchange: MailExchange):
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
        self.marker = _Marker.read(self.engine, self.binding)
        self.relay = Relay(credentials, self.check)
        self.attested = False
        self.submission: Result | None = None
        self.snapshot: identity.MailKeySnapshot | None = None
        with self.engine.connect() as conn:
            self.switch = conn.execute(_SWITCH_ROW).first()
            self.enabled = bool(self.switch and _enabled(self.switch.value_json))
        self.check()

    def check(self) -> None:
        service = self.exchange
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
            if self.snapshot and identity.read_snapshot(config=self.config, db=conn) != self.snapshot:
                raise _Pause(State.RETRY)

    def commit(self, operation: Callable, *args, **kwargs):
        # Reset and pairing publication take the same lock. Store writers
        # independently recheck the live switch under their SQLite reservation.
        with config_file_lock():
            self.check()
            return operation(*args, **kwargs)

    def _remember(self, *, withdraw: bool) -> None:
        if self.marker.withdraw != withdraw or self.marker.absent_until or self.marker.deleting:
            self.marker.withdraw = withdraw
            self.marker.deleting = ""
            self.marker.absent_until = 0
            self.commit(self.marker.save, self.engine)

    def load_identity(self) -> identity.MailKeySnapshot:
        try:
            return identity.read_snapshot(config=self.config)
        except identity.MailForeignSlotError as exc:
            # Pairing with a different instance was an owner action, not
            # consent to lose unreadable holds at the previous binding.
            old = PeerMailStore(self.store.store, Binding(exc.backend_origin, exc.instance_id), self.label)
            if self.commit(old.has_held, exc.key_id):
                raise _Pause(State.OWNER)
            self.check()
            return identity.retire_foreign_slot(config=self.config)

    def register(self) -> None:
        """GET is the recovery path for every uncertain PUT, even with a saved candidate."""
        service = self.exchange
        if service.active == self.snapshot.revision and self.marker.withdraw and not self.marker.deleting:
            return
        record = self.relay.get()
        self.check()
        if record.on:
            self._remember(withdraw=True)
        current, candidate = self.snapshot.current, self.snapshot.candidate
        # A registration refused as retired must not be tried again until
        # either side changes, including across a service update.
        fingerprint = hashlib.sha256((self.snapshot.revision + record.state).encode()).hexdigest()
        if self.marker.rejected == fingerprint:
            raise _Pause(State.OWNER)
        if self.marker.rejected:
            self.marker.rejected = ""
            self.commit(self.marker.save, self.engine)
        if current and record.key_id in (None, current.key_id):
            target, slot = "current", current
        elif record.key_id is None:
            if candidate is None:
                self.check()
                self.snapshot = identity.create_candidate(config=self.config)
                candidate = self.snapshot.candidate
            target, slot = "candidate", candidate
        elif candidate and candidate.key_id == record.key_id and not current:
            target, slot = "candidate", candidate
        else:
            raise _Pause(State.OWNER)
        self._remember(withdraw=True)  # A crash after dispatch still owes withdrawal on Off.
        self.check()
        proof = identity.attest_snapshot(self.snapshot, target=target, config=self.config)
        try:
            self.relay.put(record.state, slot, proof)
        except RelayError as exc:
            if exc.code == Failure.REPLACE:
                self.marker.rejected = hashlib.sha256((self.snapshot.revision + record.state).encode()).hexdigest()
                self.marker.withdraw = record.on
                self.commit(self.marker.save, self.engine)
            raise
        self.check()
        if target == "candidate":
            self.snapshot = identity.install_candidate(self.snapshot, config=self.config)
            self.check()
        service.active = self.snapshot.revision
        self.attested = True

    def withdraw(self) -> None:
        if not self.marker.withdraw:
            return
        if self.exchange.in_hand:
            self.snapshot = identity.read_snapshot(config=self.config)
            try:
                self.flush()
            except RelayError as exc:
                if exc.code != Failure.STATE:
                    raise
                # A retired key can never settle another lease. Don't let it
                # prevent withdrawal of the directory's current publication.
                self.exchange.in_hand = None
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
            batch = [row for row in pending.rows if (row.reason is not None) == refuse]
            if batch:
                self.relay.settle(pending.key_id, batch)
                # Stale leases must be re-pulled, never answered with a new token here.
                pending.rows = [row for row in pending.rows if row not in batch]
        if not pending.sealed or not self.enabled:
            self.exchange.in_hand = None

    def _receive(self, row: Row, directory: dict[str, Peer | None]):
        if self.commit(self.store.reserve_open, row.id):
            return None
        self.check()
        opened = identity.open_letter(self.snapshot, addressed_key_id=row.key_id, letter=row.letter, config=self.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            raise _Pause(State.KEYCHAIN if opened.authorization_required else State.CUSTODY)
        if isinstance(opened, custody.MailOpenRejected):
            return self.commit(self.store.reject_unreadable, recipient_key_id=row.key_id, relay_row_id=row.id)
        sender = opened.sender_id
        if opened.kind == 1 and sender not in directory:
            try:
                directory[sender] = self.relay.lookup(instance_id=sender)
            except RelayError as exc:
                if exc.code != Failure.NO_MAILBOX:
                    raise
                directory[sender] = None
        facts = Opened(row.key_id, row.letter["letter_id"], opened.kind, sender, opened.sender_seal_key,
                       opened.sender_sign_key, opened.sender_key_id)
        sealed = row.letter["sealed"]
        return self.commit(self.store.receive, facts, opened.content, relay_row_id=row.id,
                           sealed=custody.decode_field(sealed, len(sealed) * 3 // 4), directory=directory.get(sender))

    def pull(self) -> float:
        # An unanswered lease delays another hand-out. First establish that
        # the directory works and this machine can actually open its slot.
        slot = self.snapshot.current
        key = slot.key_id
        own = self.relay.lookup(instance_id=self.scope.instance_id)
        if own.keys() != (slot.seal_key, slot.sign_key, key) or own.label != self.label:
            raise RelayError(Failure.STATE)
        if not self.attested:
            self.check()
            identity.attest_snapshot(self.snapshot, target="current", config=self.config)
        self.attested = True
        answer = self.relay.pull(key)
        self.exchange.in_hand = _InHand(self.snapshot.revision, key, list(answer.letters), [])
        self.decide()
        return answer.poll_after_seconds * random.uniform(0.95, 1.05)

    def decide(self) -> None:
        # Keep at most one bounded pull, never plaintext or directory facts.
        # Pop only AFTER commit or an explicit Wait. On a transient failure
        # resume with that same token before fetching another lease. The
        # relay decides if an ACK still counts or a refusal is too late.
        pending = self.exchange.in_hand
        directory = {}
        try:
            while pending.sealed:
                row = pending.sealed[0]
                result = self._receive(row, directory)
                pending.sealed.pop(0)
                if result is None or isinstance(result, Wait):
                    continue
                pending.rows.append(Receipt(row.id, row.lease_token, result.reason))
                if result.arrival:
                    mail_notice.notify_arrival(self.engine, result.arrival.to_bot)
        finally:
            self.flush()

    def notes(self) -> None:
        kept = []
        seen = set()
        for _ in range(10):  # Bound even a maliciously replenished queue.
            notes = self.relay.notes(kept)
            if not notes:
                return
            kept = []
            for note in notes:
                if note.id in seen:
                    raise RelayError(Failure.PROTOCOL)
                seen.add(note.id)
                self.commit(self.store.finish, note.letter_id, reason=note.reason)
                kept.append(note.id)

    def _recipient(self, peer: Peer) -> custody.MailRecipient:
        return custody.MailRecipient(peer.instance_id, *peer.keys())

    def validate_target(self, peer: Peer) -> None:
        mail_pins.validate_peer(peer, self.binding, self.label)
        with self.engine.connect() as conn:
            if mail_pins.blocked(conn, self.binding, peer):
                return  # The store owns the terminal block decision.
            previous = mail_pins.snapshot(conn, self.binding, peer).previous
        if not previous or previous.keys() != peer.keys():
            # queue can establish a first pin. Only avault validates both
            # points. Use a disposable, never transmitted seal before pinning.
            self.check()
            identity.seal_letter(self.snapshot, recipient=self._recipient(peer), letter_id=str(uuid4()),
                                 content=b"\0", config=self.config)

    def queue(self, session_id: str, address: Address, subject: str, body: str, reply_to: str | None) -> Result:
        self.store.store.caller(session_id)
        if address.label in ("local", self.label):
            raise MailError("not_this_instance")
        peer = self.relay.lookup(label=address.label)
        self.validate_target(peer)
        queued = self.commit(self.store.queue, session_id, peer, address.bot, subject, body, reply_to=reply_to)
        # Once queued, even a lost first answer must return the handle, not
        # invite the caller to submit the same content under a fresh UUID.
        self.submission = Result(Outcome(queued.state), queued.letter_id, queued.envelope.id)
        if queued.state == "waiting" and _now() >= self.exchange.send_at:
            self.attempt(queued.letter_id, peer)
            return self.commit(_outcome, self.store, session_id, queued.letter_id)
        return self.submission

    def attempt(self, letter_id: str, expected: Peer) -> None:
        status = self.store.status(letter_id)
        if not status or status.state != "waiting":
            return
        deadline = datetime.fromisoformat(status.queued_at) + _TTL
        for attempt in range(2):
            if mail._now() >= deadline:
                self.commit(self.store.finish, letter_id, reason="given_up")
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
                if mail._now() >= deadline:
                    self.commit(self.store.finish, letter_id, reason="given_up")
                    return
                self.relay.send(self.snapshot.current.key_id, peer, letter_id, sealed)
                self.commit(self.store.finish, letter_id)
                self.exchange.send_failures = 0
                return
            except RelayError as exc:
                if exc.code in (Failure.LIMIT, Failure.NETWORK, Failure.UNAVAILABLE):
                    # A send budget (including an hour-long Retry-After) must
                    # not prevent incoming mail or collection of failure notes.
                    self.exchange.send_failures = min(self.exchange.send_failures + 1, 6)
                    self.exchange.send_at = _now() + max(exc.retry_after, 15 * 2 ** self.exchange.send_failures)
                    return
                if exc.code in (Failure.NO_MAILBOX, Failure.FULL):
                    self.commit(self.store.finish, letter_id, reason=exc.code.value)
                    return
                if attempt:
                    raise
                if exc.code == Failure.NOTES:
                    self.notes()
                elif exc.code == Failure.STATE:
                    self.exchange.active = None
                    self.register()
                elif exc.code != Failure.KEY:
                    raise
                # Fresh lookup and prepare even for an unchanged key.

    def release_holds(self) -> None:
        """Replay only owner-approved sealed holds, including after a crash. Never settle them twice."""
        for hold in self.store.ready_holds():
            if hold.recipient_key_id != self.snapshot.current.key_id:
                continue
            if self.commit(self.store.reserve_open, "hold:" + hold.letter_id):
                break
            self.check()
            opened = identity.open_letter(self.snapshot, addressed_key_id=hold.recipient_key_id,
                letter={"letter_id": hold.letter_id, "sealed": custody.encode_field(hold.sealed)}, config=self.config)
            if isinstance(opened, custody.MailOpenUnavailable):
                raise _Pause(State.KEYCHAIN if opened.authorization_required else State.CUSTODY)
            if isinstance(opened, custody.MailOpenRejected):
                continue
            facts = Opened(hold.recipient_key_id, hold.letter_id, opened.kind, opened.sender_id,
                           opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id)
            result = self.commit(self.store.release, facts, opened.content, sealed=hold.sealed)
            if result and result.arrival:
                mail_notice.notify_arrival(self.engine, result.arrival.to_bot)

    def expire(self) -> None:
        for letter_id, _ in self.store.pending(limit=20):
            status = self.store.status(letter_id)
            if status and mail._now() >= datetime.fromisoformat(status.queued_at) + _TTL:
                self.commit(self.store.finish, letter_id, reason="given_up")
        if self.exchange.cleanup_at <= _now() and self.exchange.active:
            self.commit(self.store.expire_holds)
            self.exchange.cleanup_at = _now() + 3600

    def run(self, submit=None) -> Result | None:
        service = self.exchange
        if not self.enabled and not self.marker.withdraw:
            raise _Pause(State.OFF)
        if self.marker.absent_until > _now():
            raise _Pause(State.ABSENT)
        if not self.enabled:
            service.active = None
            self.withdraw()
            raise _Pause(State.OFF)
        if self.label == "local":
            raise _Pause(State.UNPAIRED)
        self.snapshot = self.load_identity()
        self.register()
        if self.exchange.label != self.label:
            self.commit(self.store.remember_address)
            self.exchange.label = self.label
        self.flush()
        if submit:
            return self.queue(*submit)
        if service.in_hand:
            self.decide()
        self.release_holds()
        if service.next_pull <= _now():
            self.notes()
            service.next_pull = _now() + self.pull()
        for letter_id, expected in self.store.pending(limit=8):
            if service.send_at > _now():
                break
            self.attempt(letter_id, expected)
        return None


class MailExchange:
    """One controller generation. SQLite owns decisions, the key file owns candidates."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.stop = threading.Event()
        self.requires_lease = runtime.service_instance_lock_attached_to_process()
        self.state = State.OFF
        self.active: str | None = None
        self.label = None
        self.in_hand: _InHand | None = None
        self.next_pull = self.retry_at = self.send_at = 0.0
        self.failures = self.send_failures = 0
        self.cleanup_at = 0.0
        self._scope = None

    def _pause(self, state: State, retry: float = 0) -> None:
        self.state = state
        self.failures = min(6, self.failures + 1)
        self.retry_at = _now() + max(retry, _SLOW.get(state, 15 * 2 ** self.failures))
        if state not in (State.RETRY, State.CUSTODY, State.KEYCHAIN):
            self.active = None

    def _cycle(self, submit=None, *, wake=False) -> Result | None:
        round_ = _Round(self)
        scope = (round_.scope, round_.switch)
        if self._scope != scope:
            self._scope = scope
            self.active = self.label = None
            self.next_pull = self.retry_at = self.send_at = 0
            self.failures = self.send_failures = 0
        if round_.enabled and not submit:
            # The outbox clock runs even when the directory or helper is down.
            round_.expire()
        if _now() < self.retry_at:
            return None
        if wake:
            self.next_pull = 0
        try:
            result = round_.run(submit)
        except RelayError as exc:
            if exc.code == Failure.NO_MAILBOX and submit and not round_.submission:
                return Result(Outcome.NO_MAILBOX)
            state = {Failure.REBIND: State.REBIND, Failure.ABSENT: State.ABSENT,
                     Failure.UNAUTHORIZED: State.AUTH, Failure.FORBIDDEN: State.AUTH,
                     Failure.REPLACE: State.OWNER}.get(exc.code, State.RETRY)
            if exc.code == Failure.ABSENT:
                round_.marker.absent_until = _now() + 3600
                round_.commit(round_.marker.save, self.engine)
            if exc.code in (Failure.STATE, Failure.PROTOCOL, Failure.NO_MAILBOX):
                self.active = None
            self._pause(state, exc.retry_after)
        except _Pause as exc:
            self._pause(exc.state)
            if exc.state == State.ABSENT:
                self.retry_at = round_.marker.absent_until
        except custody.MailCustodyError as exc:
            self._pause(State.KEYCHAIN if exc.authorization_required else State.CUSTODY)
        except identity.MailForeignSlotError:
            self._pause(State.OWNER)
        except identity.MailIdentityUnavailableError:
            self._pause(State.CUSTODY)
        except Exception:
            if not round_.submission:
                raise
            self._pause(State.RETRY)
        else:
            self.state = State.READY
            self.failures = self.retry_at = 0
            return result
        return round_.submission

    def tick(self, *, wake: bool = False) -> float:
        """Run on the supervisor's worker; never let data-bearing exceptions reach its logger."""
        try:
            with MigrationFileLock(get_state_dir() / "mail-exchange.lock", timeout_seconds=0):
                self._cycle(wake=wake)
        except MigrationLockTimeout:
            return 2
        except _Pause as exc:
            self._pause(exc.state)
        except Exception:
            self._pause(State.RETRY)
        return max(1, (self.retry_at or self.next_pull) - _now())

    def send(self, session_id: str, address: Address, subject: str, body: str, *, reply_to: str | None = None) -> Result:
        """Bot submission. No acceptance claim until the relay answers. Local validation uses MailError."""
        try:
            MailStore(self.engine).caller(session_id)
            with MigrationFileLock(get_state_dir() / "mail-exchange.lock", timeout_seconds=5):
                result = self._cycle((session_id, address, subject, body, reply_to))
                return result or Result(Outcome.UNAVAILABLE)
        except MailError as exc:
            if exc.code == "blocked":
                return Result(Outcome.BLOCKED)
            if exc.code not in ("mailbox_disabled", "directory_unusable"):
                raise
        except LookupError:
            raise MailError("not_found") from None
        except Exception:
            pass
        return Result(Outcome.UNAVAILABLE)

    def status(self, session_id: str, letter_id: str) -> Result:
        """Local, sender-scoped read. Never use a relay call to infer collection."""
        try:
            MailStore(self.engine).caller(session_id)
            current = _Round(self)
            return current.commit(_outcome, current.store, session_id, letter_id)
        except LookupError:
            raise MailError("not_found") from None
        except _Pause:
            return Result(Outcome.UNAVAILABLE)
