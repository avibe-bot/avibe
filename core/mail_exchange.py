"""The controller's private exchange. All entry points are synchronous worker operations."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Callable
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Engine

from config.paths import get_state_dir
from config.v2_config import V2Config
from vibe.system_secrets import RemoteCredentialUnavailable, remote_config_lock as config_file_lock, request_credentials, resolve_remote_access
from core import mail, mail_asks, mail_files, mail_goes_up, mail_handover, mail_html, mail_key_notices, mail_names, mail_notice, mail_own, mail_pins
from core.mail import Address, MailError, MailStore
from core.inbox_events import publish_mailboxes_updated
from core.mail_friend_exchange import FriendExchange
from core.mail_key_exchange import KeyListExchange
from core.mail_faces import FaceExchange
from core.mail_own_exchange import OwnExchange
from core.mail_stranger_exchange import Hand, StrangerExchange
from core.mail_exchange_work import binding_tag, read_marker, registered
from core.mail_peer import Decision, Opened, PeerMailStore, Sealed, Wait, retry_deadline
from core.mail_pins import Binding, Peer
from core.mail_relay import BATCH, PULL_BYTES, Failure, Receipt, Relay, RelayError, RelayStop, Returned, Row, Unfetched
from storage.device_registry import pairing_retired
from storage.lock import MigrationFileLock, MigrationLockTimeout
from storage.agent_session_rows import reserve_write_lock
from storage.db import get_cached_sqlite_engine
from storage.models import state_meta
from core.mail_names import letters_released, open_generation
from vibe import mail_custody as custody, mail_identity as identity, runtime
from vibe.account_session_revoke import credential_scope, pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.connection_settings import suspend_elapsed
from vibe.remote_access import connector_requested, device_binding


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
    TAKEN = "taken"
    REFUSED = "refused"
    NO_SUCH_BOT = "no_such_bot"
    UNREADABLE = "unreadable"
    UNVERIFIED_SENDER = "unverified_sender"
    KEY_REPLACED = "key_replaced"
    EXPIRED = "expired"
    AVIBE_GONE = "avibe_gone"
    MAILBOX_FULL = "mailbox_full"
    RATE_LIMITED = "rate_limited"
    NO_MAILBOX = "no_mailbox"
    HELD = "held"
    BLOCKED = "blocked"
    WAITING = "waiting"
    GIVEN_UP = "given_up"
    WITHDRAWN = "withdrawn"
    TAKEN_BACK = "taken_back"
    KEY_CHANGED = "key_changed"
    PAIRING_RESET = "pairing_reset"
    NOT_CONFIRMED = "not_confirmed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    UNAVAILABLE = "no_exchange"
    ASKS = "asks"
    FILES = "files"  # It goes when they lie at avibe.bot.
    FILES_MISSING = "files_missing"
    FILES_FULL = "files_full"
    FILE_CHANGED = "file_changed"
    FILE_IS_OURS = "file_is_ours"
    TAKES_NO_FILES = "takes_no_files"
    NOT_UP = "not_up"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    letter_id: str | None = None
    row_id: str | None = None
    to_addr: str | None = None
    attempted_at: str | None = None
    answers_quiet: bool = False
    stranger: bool = False


class _NotWaiting(Exception):
    """The writer found no dispatchable letter at the final fence."""


class _Pause(Exception):
    def __init__(self, state: State):
        self.state = state


_SUBMIT_WAIT = 30
_SUBMIT_BUDGET = 95  # Shared by lock wait, registration, lookup and one send.
_RECEIPT_WAIT = 5  # A friend that is there hands its receipt back in two to four seconds.
_MARKER = "mail.exchange"
_SLOW = {State.ABSENT: 3600, State.REBIND: 900, State.OWNER: 900, State.AUTH: 600,
         State.KEYCHAIN: 300, State.CUSTODY: 120, State.UNPAIRED: 30, State.OFF: 30}
_STRANGER_RETRY = 900


def _now() -> float:
    return mail._now().timestamp()


def _unexpected(place: str, exc: Exception) -> None:
    # Never attach the exception, message, request or traceback to the record.
    logging.getLogger(__name__).warning("Mail exchange %s: %s", place, type(exc).__name__)


#: What a user can do about it, or has to know. Everything else is that avibe.bot is not reached, and ends by itself.
_WAITS = {State.KEYCHAIN: "allow", State.REBIND: "pair_again", State.AUTH: "pair_again", State.OWNER: "other_computer", State.CUSTODY: "no_key"}


def _future(stamp: float) -> bool:
    return 0 < stamp - _now() <= 3600  # Ignore impossible deadlines after a clock correction.


def _outcome(store: PeerMailStore, session_id: str, letter_id: str) -> Result:
    status, to_addr = store.receipt(letter_id, session_id=session_id, answering=True)
    if not status:
        raise LookupError
    if status.state in ("accepted", "taken", *mail.NOT_GONE):
        outcome = Outcome(status.state)
    elif status.state == "failed":
        try:
            outcome = Outcome.FAILED if status.reason == "address_changed" else Outcome(status.reason)
        except ValueError:
            outcome = Outcome.UNKNOWN
        if outcome in (Outcome.WAITING, Outcome.HELD, Outcome.ACCEPTED, Outcome.TAKEN):
            outcome = Outcome.UNKNOWN
    else:
        outcome = Outcome.UNKNOWN
    return Result(outcome, letter_id, status.row_id, to_addr, status.attempted_at, status.answers_quiet, status.stranger)


@dataclass
class _Marker:
    """Non-secret crash recovery only. No credentials, keys, letters or lease tokens in state_meta."""

    binding: str
    withdraw: bool = False
    absent_until: float = 0
    rejected: str = ""
    deleting: str = ""
    collecting: bool = False
    registered_label: str = ""

    @classmethod
    def read(cls, engine, binding):
        tag = binding_tag(binding.backend_origin, binding.local_instance_id)
        with engine.connect() as conn:
            raw = conn.scalar(select(state_meta.c.value_json).filter_by(key=_MARKER))
        data = read_marker(raw)
        saved = cls(tag)
        if data.get("binding", tag) == tag:
            saved.withdraw = data.get("withdraw", False)
            saved.collecting = data.get("collecting") is True
            saved.registered_label = data.get("registered_label", "")
            for attr in ("rejected", "deleting"):
                value = data.get(attr)
                if isinstance(value, str) and len(value) == 64:
                    setattr(saved, attr, value)
            stamp = data.get("absent_until")
            if type(stamp) in (int, float) and _now() < stamp <= _now() + 3600:
                saved.absent_until = stamp
        return saved, data.get("binding", tag) != tag

    def save(self, engine):
        with engine.begin() as conn:
            reserve_write_lock(conn)
            if not letters_released(conn):
                raise _Pause(State.OFF)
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


def _check_custody(*errors):
    if 'remote_access_credentials_locked' in errors:
        raise _Pause(State.KEYCHAIN)
    if any(errors):
        raise _Pause(State.CUSTODY)


@dataclass(frozen=True)
class _Delay:
    until: float = 0
    count: int = 0
    network: bool = False


class _HandoverPending(Exception):
    """A local key check in progress, not a relay failure or a user decision."""


class _Round:
    """One live admission. Never hold a config or database writer lock across network/helper I/O."""

    def __init__(self, exchange: MailExchange, deadline: float | None = None):
        self.exchange = exchange
        self.engine = exchange.engine
        with self.engine.connect() as conn:
            if not letters_released(conn):
                raise _Pause(State.OFF)
        self.config = V2Config.load(recover=False)
        cloud, status = resolve_remote_access(self.config)
        _check_custody(status.error)
        credentials = request_credentials(cloud)
        if not credentials and cloud.is_runtime_paired():
            raise _Pause(State.AUTH)
        if not credentials or reset_in_progress():
            raise _Pause(State.UNPAIRED)
        origin, instance, _ = credentials
        if cloud.backend_url not in (origin, origin + "/") or instance != cloud.instance_id:
            raise _Pause(State.UNPAIRED)
        self._credentials = credentials
        self._identity = cloud.runtime_credentials()
        self._session_secret = cloud.session_secret
        self._public_url = cloud.public_url
        try:
            epoch = pairing_epoch(self.config)
            binding = device_binding(self.config)
        except RemoteCredentialUnavailable as exc:
            raise _Pause(State.KEYCHAIN if str(exc) == 'remote_access_credentials_locked' else State.CUSTODY) from None
        if not epoch:
            raise _Pause(State.CUSTODY)
        self.scope = identity.MailScope(origin, instance, epoch, binding)
        self.label = mail.instance_label(self.config)
        self.binding = Binding(origin, instance)
        self.store = PeerMailStore(MailStore(self.engine, self.config), self.binding, self.label)
        self.marker, self.stale_marker = _Marker.read(self.engine, self.binding)
        self.network_failed = False
        self.unreached: str | None = None  # Why nothing could be fetched, of a mailbox that is registered.
        self.relay = Relay(credentials, self.check_dispatch, limits=exchange.limits, stop=exchange.stop,
                           takes_files=mail_goes_up.can(self.engine, self.config))
        self.relay.deadline = deadline
        self.friends = FriendExchange(self)
        self.strangers = StrangerExchange(self)
        self.own = OwnExchange(self)
        self.faces = FaceExchange(self)
        self.key_list = KeyListExchange(self)
        self.state = State.READY
        self.attested = False
        self.submission: Result | None = None
        self.target: Address | None = None
        self.author: str | None = None
        self.stranger = False
        self.sends_as: str | None = None  # Another of its own names than the default, if the partner said so.
        self.parcel = None  # The files of the letter that is about to be written (``core.mail_goes_up``).
        self.topic: Callable[[], str | None] | None = None  # Where the card stands of a letter that his user has to see first.
        self.snapshot: identity.MailKeySnapshot | None = None
        with self.engine.connect() as conn:
            self.generation = open_generation(conn)
            self.enabled = self.generation is not None
        self.check()

    def check_dispatch(self) -> None:
        self.check(dispatch=True)

    def check(self, *, dispatch=False) -> None:
        service = self.exchange
        if self.relay.deadline is not None and time.monotonic() >= self.relay.deadline:
            raise _Pause(State.RETRY)
        if service.stop.is_set() or (service.requires_lease and not runtime.current_process_owns_service_instance()):
            raise _Pause(State.OFF)
        with config_file_lock(), self.engine.connect() as conn:
            if not letters_released(conn):
                raise _Pause(State.OFF)
            if reset_in_progress() or pairing_retired(conn, binding=self.scope.device_binding, epoch=self.scope.pairing_epoch):
                raise _Pause(State.UNPAIRED)
            live, current = resolve_remote_access(V2Config.read_network(recover=False))
            _check_custody(current.error)
            if (live.runtime_credentials() != self._identity
                    or live.session_secret != self._session_secret
                    or live.public_url != self._public_url):
                raise _Pause(State.UNPAIRED)
            # A response still belongs to this mailbox. Only a new send needs a fresh round.
            if dispatch and request_credentials(live) != self._credentials:
                raise _Pause(State.RETRY)
            if self.generation != open_generation(conn):
                raise _Pause(State.RETRY)
            if self.snapshot:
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
        # independently recheck the open mailbox under their SQLite reservation.
        with config_file_lock():
            self.check()
            return operation(*args, **kwargs)

    def work(self, kind: str, operation: Callable, *args, item="") -> bool:
        """Isolate work, not admission. Only live scope/identity failures stop the round."""
        if self.exchange.stop.is_set():
            raise _Pause(State.OFF)
        delays = self.exchange.delays
        key = kind, item
        delay = delays.get(key, _Delay())
        if _future(delay.until):
            return False
        state, retry, network = State.RETRY, 0, False
        try:
            operation(*args)
        except (_Pause, identity.MailIdentityUnavailableError):
            raise
        except RelayError as exc:
            if exc.code in (Failure.ABSENT, Failure.UNAUTHORIZED, Failure.FORBIDDEN, Failure.REBIND, Failure.REPLACE):
                raise
            if exc.code == Failure.NETWORK:
                self.network_failed = True
                network = not exc.retry_after
            if kind == "pull" or exc.code == Failure.NETWORK:
                self.unreached = exc.why
            if exc.code == Failure.STATE:
                self.exchange.active = None
            retry = exc.retry_after
        except custody.MailCustodyError as exc:
            state = State.KEYCHAIN if exc.authorization_required else State.CUSTODY
        except MailError as exc:
            if exc.code in ("mailbox_disabled", "no_own_mailbox"):
                raise _Pause(State.RETRY) from None
        except Exception as exc:
            _unexpected(kind, exc)
        else:
            delays.pop(key, None)
            return True
        if self.state == State.READY or state == State.KEYCHAIN:
            self.state = state
        count = min(delay.count + 1, 6)
        delays[key] = _Delay(_now() + max(retry, _SLOW.get(state, 15 * 2 ** count)), count, network)
        while len(delays) > 2048:
            delays.pop(next(iter(delays)))
        return False

    def _remember(self, *, withdraw: bool) -> None:
        if self.marker.withdraw != withdraw or self.marker.absent_until or self.marker.deleting:
            self.marker.withdraw = withdraw
            if not withdraw:
                self.marker.registered_label = ""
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
                if identity.handover_pending(self.config, exc):
                    raise _HandoverPending
                raise _Pause(State.OWNER)
            self.check()
            return identity.retire_foreign_slot(config=self.config)

    def _refusal(self, record, slot) -> str:
        """Of this very pair, at this state on both sides."""
        return hashlib.sha256((self.snapshot.revision + record.state + slot.key_id).encode()).hexdigest()

    def register(self, *, refused=False) -> None:
        """GET is the recovery path for every uncertain PUT, even with a saved candidate.

        ``refused``: the second and last pass, after avibe.bot has refused the current pair for good, whatever state it names now."""
        service = self.exchange
        if service.active == self.snapshot.revision and self.marker.withdraw and not self.marker.deleting:
            return
        record = self.relay.get()
        self.check()
        if record.on:
            self._remember(withdraw=True)
        wanted = self.snapshot.current is None and mail_handover.his_word(self, record.key_id)
        current, candidate = self.snapshot.current, self.snapshot.candidate
        # A registration refused as retired must not be tried again until
        # either side changes, including across a service update.
        if candidate and self._refusal(record, candidate) == self.marker.rejected:
            raise _Pause(State.OWNER)
        refused = refused or current is not None and self._refusal(record, current) == self.marker.rejected
        # Beside a current pair a candidate stands only where a handover made it, and that is written down with it.
        ours, now = mail_handover.under_way(self, current) if current and candidate else (False, False)
        if ours and record.key_id == candidate.key_id:
            target, slot = "candidate", candidate  # avibe.bot has it. The answer was lost.
        elif now and record.key_id is None:
            if self.commit(self.store.has_held, current.key_id):
                raise _Pause(State.OWNER)
            target, slot = "candidate", candidate  # We stopped before it went out.
        elif refused:
            if record.key_id or candidate and not ours or not mail_handover.owed(self, current):
                raise _Pause(State.OWNER)
            self.commit(mail_handover.begin, self, current)
            if not candidate:
                self.check()
                self.snapshot = identity.create_candidate(config=self.config)
                candidate = self.snapshot.candidate
            target, slot = "candidate", candidate
        elif current and record.key_id in (None, current.key_id):
            target, slot = "current", current
        elif record.key_id is None:
            if candidate is None:
                self.check()
                self.snapshot = identity.create_candidate(config=self.config)
                candidate = self.snapshot.candidate
            target, slot = "candidate", candidate
        elif candidate and candidate.key_id == record.key_id and not current:
            target, slot = "candidate", candidate
        elif wanted:
            if candidate is None:
                self.check()
                self.snapshot = identity.create_candidate(config=self.config)
                candidate = self.snapshot.candidate
            target, slot = "candidate", candidate
        else:
            raise _Pause(State.OWNER)
        if self.marker.rejected and not refused:
            self.marker.rejected = ""
            self.commit(self.marker.save, self.engine)
        self.check()
        proof = identity.attest_snapshot(self.snapshot, target=target, config=self.config)
        self._remember(withdraw=True)  # A crash after dispatch still owes withdrawal on Off.
        try:
            self.relay.put(record.state, slot, proof)
        except RelayError as exc:
            if exc.code == Failure.REPLACE:
                self.marker.rejected = self._refusal(record, slot)
                self.marker.withdraw = record.on
                self.commit(self.marker.save, self.engine)
                if target == "current" and record.key_id is None and mail_handover.owed(self, current):
                    return self.register(refused=True)
            raise
        self.check()
        if target == "candidate":
            if current:
                mail_handover.taken(self, current, candidate)
            else:
                mail_handover.spent(self, candidate)
            self.snapshot = identity.install_candidate(self.snapshot, config=self.config)
            self.check()
        service.active = self.snapshot.revision
        service.address_until = 0
        self.attested = True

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
            self.marker.registered_label = ""  # Opened again meanwhile, it has to be registered anew.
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

    def _receive(self, row: Row):
        if wait := self.commit(self.store.reserve_open, row.id, row.sender and row.sender.instance_id, row.letter and row.letter["letter_id"]):
            return wait
        self.check()
        opened = identity.open_letter(self.snapshot, addressed_key_id=row.key_id, letter=row.letter, config=self.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        if isinstance(opened, custody.MailOpenRejected):
            return Decision("discarded") if row.request else Decision("refused", "unreadable")
        facts = Opened(row.key_id, row.letter["letter_id"], opened.kind, opened.sender_id, opened.sender_seal_key,
                       opened.sender_sign_key, opened.sender_key_id, row.files)
        if row.request:
            self.friends.receive(facts, opened.content, row.same_owner)
            return Decision("discarded")
        if (facts.sender_id, facts.sender_key_id) != (row.sender.instance_id, row.sender.key_id):
            return Decision("refused", "unreadable")
        return self.commit(self.store.receive, facts, opened.content, relay_row_id=row.id)

    def pull(self) -> None:
        service = self.exchange
        service.polled_at = None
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
        answer = self.friends.pull(key)
        if answer.letters:
            logging.getLogger(__name__).info("Mail exchange fetched %d", len(answer.letters))
            # Even a short page can be byte-limited. Drain until an empty
            # answer, observing the same quiet window as a fresh wake.
            service.next_pull = 0
            if service.in_hand is None:
                service.in_hand = _InHand(self.snapshot.revision, key)
            service.in_hand.add(answer.letters)
            self.decide()
        else:
            # Only the relay knows whether the last ring arrived. Local
            # connector intent can shorten that interval, never extend it.
            service.polled_at = _now()
            ceiling = 300 if connector_requested() else 30
            service.next_pull = service.polled_at + max(30, min(ceiling, answer.poll_after_seconds))

    def decide(self) -> None:
        pending = self.exchange.in_hand
        if not pending or pending.revision != self.snapshot.revision:
            self.exchange.in_hand = None
            return

        def decide_one(row: Row) -> None:
            result = self._receive(row)
            if isinstance(result, Wait):
                if self.store.open_budget():
                    return  # Local capacity, keep the original lease for refill.
            else:
                pending.rows[row.id] = Receipt(row.id, row.lease_token, result.reason, result.receipt)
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
        return mail._now() - last < timedelta(days=21)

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
        if isinstance(note, Returned):
            self.commit(self.store.confirm, note.letter_id, note.receipt)
        elif isinstance(note, Unfetched):
            self.commit(self.store.unfetched, note.letter_id, note.files)
        else:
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
            # Only avault validates both points. A malformed directory response
            # is not a key change; use a disposable, never transmitted seal.
            self.check()
            identity.seal_letter(self.snapshot, recipient=self._recipient(peer), letter_id=str(uuid4()),
                                 content=b"\0", config=self.config)

    def preflight(self, session_id, address, subject, body, reply_to) -> None:
        self.target, self.author, self.stranger = self.commit(
            self.store.preflight, session_id, address, subject, body, reply_to=reply_to, sends_as=self.sends_as)

    def unqueued(self, outcome: Outcome, *, stranger: bool = False) -> Result:
        return Result(outcome, to_addr=str(self.target) if self.target else None, stranger=self.stranger or stranger)

    def enqueue(self, session_id, peer, subject, body, reply_to, *, from_pin=False) -> Result:
        if self.author and peer.instance_id != self.author:
            raise MailError("not_found")
        self.target = Address(self.target.bot, peer.label)
        if self.stranger:
            if self.parcel and (name := mail_goes_up.program(self.parcel.names)):
                raise MailError("program_to_stranger", name=name)
            topic = self.topic() if self.topic else None
            queued = self.commit(self.store.queue_stranger, session_id, peer, self.target.bot, subject, body, reply_to=reply_to,
                                 epoch=self.scope.pairing_epoch, topic=topic, sends_as=self.sends_as, parcel=self.parcel)
        else:
            queued = self.commit(self.store.queue, session_id, peer, self.target.bot, subject, body, reply_to=reply_to,
                                 from_pin=from_pin, sends_as=self.sends_as, parcel=self.parcel)
        # Once queued, even a lost first answer must return the handle.
        self.submission = Result(Outcome(queued.state), queued.letter_id, queued.envelope.id, queued.envelope.to_addr)
        return self.submission

    def from_pin(self, session_id, address, subject, body, reply_to) -> Result:
        # A busy pull may own the network lane, not the database. Never guess
        # from a historical alias; both current indexes must agree.
        with config_file_lock():
            self.preflight(session_id, address, subject, body, reply_to)
            if self.stranger or self.parcel:
                return self.unqueued(Outcome.UNAVAILABLE)  # Only the directory knows who that is, and what he can take.
            with self.engine.connect() as conn:
                peer = mail_pins._pin(conn, self.binding, self.author)
                if not peer or conn.scalar(select(mail_pins.addresses.c.instance_id).filter_by(
                        **asdict(self.binding), label=peer.label)) != self.author:
                    return self.unqueued(Outcome.UNAVAILABLE)
            return self.enqueue(session_id, peer, subject, body, reply_to, from_pin=True)

    def queue(self, session_id: str, address: Address | None, subject: str, body: str, reply_to: str | None) -> Result:
        # Failed selectors spend no sender slots. Bound these separately per
        # Bot so a stream of misses cannot drain everyone's lookup budget.
        misses = self.exchange.misses
        recent = [t for t in misses.get(session_id, ()) if _future(t)]
        if len(recent) >= 10:
            raise MailError("rate_limited", retry_after=max(1, int(recent[0] - _now()) + 1))
        try:
            target = dict(instance_id=self.author) if self.author else dict(label=self.target.label)
            if self.parcel:
                look = functools.partial(self.relay.lookup_files, stranger=self.stranger)
                peer, can = self.outside(look, **target) if self.stranger else look(**target)
                if not can:  # Nobody hears it of the others who does not say it of himself.
                    raise MailError("takes_no_files" if self.relay.takes_files else "files_off")
            else:
                peer = self.outside(self.relay.lookup_stranger, **target) if self.stranger else self.relay.lookup(**target)
            self.validate_target(peer)
            result = self.enqueue(session_id, peer, subject, body, reply_to)
        except (RelayError, MailError, LookupError, custody.MailCustodyError) as exc:
            misses[session_id] = [*recent, _now() + 60]
            if len(misses) > 512:
                misses.pop(next(iter(misses)))
            if isinstance(exc, MailError) and exc.code in ("blocked", "key_changed"):
                return self.unqueued(Outcome(exc.code), stranger=exc.details.get("stranger") is True)
            raise
        if result.outcome == Outcome.WAITING and self.relay.available("strangers/send" if self.stranger else "send"):
            self.work("send", self.attempt, result.letter_id, peer, item=result.letter_id)
            return self.submission
        return result

    @staticmethod
    def outside(call: Callable, *args, **kwargs):
        """One of the strangers' doors. An avibe.bot that has none must not rest friends' letters for an hour."""
        try:
            return call(*args, **kwargs)
        except RelayError as exc:
            if exc.code != Failure.ABSENT:
                raise
            raise RelayError(Failure.UNAVAILABLE, retry_after=3600) from None

    def attempt(self, letter_id: str, expected: Peer) -> None:
        status = self.store.status(letter_id)
        if not status or status.state != "waiting":
            return
        if mail._now() >= retry_deadline(status.queued_at, status.waiting_since):
            self.commit(self.store.expire_waiting, letter_id)
            status = self.store.status(letter_id)
            if not status or status.state != "waiting":
                return
        with self.engine.connect() as conn:
            if mail_own.missing(conn, asdict(self.binding), expected.instance_id):
                return  # Kept. It goes when avibe.bot names that Avibe again.
        deadline = retry_deadline(status.queued_at, status.waiting_since)
        dispatch = None

        def before_write(request_deadline: float) -> None:
            nonlocal dispatch
            dispatch = self.commit(self.store.attempting, letter_id, raw, waiting_since=status.waiting_since, peer=peer)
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
                self.commit(self.store.expire_waiting, letter_id)
                return
            try:
                # The address is resolved once, when writing. A later owner of
                # the name must never become the target of a queued retry.
                if status.stranger:
                    peer = self.outside(self.relay.lookup_stranger, instance_id=expected.instance_id)
                else:
                    peer = self.relay.lookup(instance_id=expected.instance_id)
                self.validate_target(peer)
                content = self.commit(self.store.prepare, letter_id, peer)
                if content is None:
                    return
                self.check()
                if isinstance(content, Sealed):
                    raw = content.data
                    sealed = custody.encode_field(raw)
                else:
                    sealed = identity.seal_letter(self.snapshot, recipient=self._recipient(peer), letter_id=letter_id,
                                                  content=content, config=self.config)
                    raw = custody.decode_field(sealed, len(sealed) * 3 // 4)
                    if not self.commit(self.store.save_seal, letter_id, peer, raw):
                        return
                if status.stranger:
                    self.outside(self.relay.send, self.snapshot.current.key_id, peer, letter_id, sealed,
                                 before_write=before_write, stranger=True)
                else:
                    self.relay.send(self.snapshot.current.key_id, peer, letter_id, sealed, before_write=before_write)
                self.commit(self.store.finish, letter_id)
                return
            except _NotWaiting:
                self.commit(self.store.expire_waiting, letter_id)
                return
            except RelayError as exc:
                if dispatch and not exc.code.uncertain_after_write:
                    self.store.declined(letter_id, dispatch)
                    if self.submission:
                        self.submission = replace(self.submission, attempted_at=dispatch.previous)
                if dispatch and status.stranger:
                    # Every try counts against the day's few, also one that avibe.bot failed.
                    # `pending` spreads those that may have arrived, over restarts too.
                    exc.retry_after = max(exc.retry_after, _STRANGER_RETRY)
                if status.stranger and dispatch and exc.code == Failure.LIMIT and not status.attempted_at:
                    # Asking again would only spend the budget of the letters to others.
                    self.commit(self.store.finish, letter_id, reason=Outcome.RATE_LIMITED.value)
                    return
                if exc.code == Failure.NO_MAILBOX and not status.stranger and self.commit(self.store.other_road, letter_id):
                    if self.relay.available("strangers/send"):
                        self.attempt(letter_id, expected)  # At once, as a stranger's. It cannot come back here.
                    return
                if exc.code in (Failure.NO_MAILBOX, Failure.FULL, Failure.FILES_FULL, Failure.FILES_MISSING):
                    # Only the *first* definitive answer describes this letter.
                    # A prior dispatch could have succeeded despite a lost reply.
                    if status.attempted_at and exc.code != Failure.NO_MAILBOX:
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
        for hold in self.store.ready_holds():
            if self.exchange.submitting.is_set() or self.store.open_budget():
                break
            if hold.recipient_key_id == self.snapshot.current.key_id:
                self.work("hold", self.release, hold, item=hold.sequence)

    def release(self, hold) -> None:
        if self.commit(self.store.reserve_open, "hold:" + hold.letter_id):
            return
        self.check()
        opened = identity.open_letter(self.snapshot, addressed_key_id=hold.recipient_key_id,
            letter={"letter_id": hold.letter_id, "sealed": custody.encode_field(hold.sealed)}, config=self.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        if isinstance(opened, custody.MailOpenRejected):
            self.commit(self.store.reject_hold, hold)
            return
        facts = Opened(hold.recipient_key_id, hold.letter_id, opened.kind, opened.sender_id,
                       opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id)
        result = self.commit(self.store.release, facts, opened.content, sealed=hold.sealed)
        if result and result.arrival:
            mail_notice.notify_arrival(self.engine, result.arrival.to_bot)

    def ask_gone(self) -> None:
        """Once an hour: nobody tells us that an Avibe was deleted while a letter of ours waited for it."""
        service = self.exchange
        if _future(service.gone_at):
            return
        ids, service.gone_after = self.store.unconfirmed_at(service.gone_after)
        if ids or service.gone_after:
            service.gone_at = _now() + 3600
        for at in range(0, len(ids), 64):
            try:
                gone = self.relay.gone(ids[at:at + 64])
            except RelayError as exc:
                if exc.code == Failure.ABSENT:
                    return  # An avibe.bot from before this question. That is no word about the mail itself.
                raise
            for instance_id in sorted(gone):
                self.commit(self.store.addressee_gone, instance_id)

    def expire(self) -> None:
        self.commit(self.store.expire_acceptances)
        self.commit(self.store.expire_waiting)
        if not _future(self.exchange.cleanup_at):
            self.commit(self.store.expire_holds)
            mail_files.sweep(self.engine)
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
            self.commit(self.store.remember_address, self.scope.pairing_epoch)
            service.label = self.label
        if self.marker.registered_label != self.label:
            self.marker.registered_label = self.label
            self.commit(self.marker.save, self.engine)
            publish_mailboxes_updated()
        service.address_until = _now() + 3600

    def outbox(self) -> None:
        # Skip paused letters, not just a fixed prefix of the oldest page.
        for letter_id, peer, stranger in self.store.pending(limit=min(1024, 16 + len(self.exchange.delays))):
            if self.network_failed or self.exchange.submitting.is_set():
                break
            if not self.relay.available("strangers/send" if stranger else "send"):
                continue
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
        self.snapshot = self.load_identity()
        self.register()
        self.verify_address()
        if submit:
            return self.queue(*submit)
        self.work("pair", mail_handover.remember, self)
        if not self.work("contacts", self.commit, self.friends.store.expire):
            return None  # Whom an older version has asked is no contact until then, and what he has written would be refused.
        self.work("in hand", self.decide)
        self.work("holds", self.release_holds)
        if service.submitting.is_set():
            return None
        if service.polled_at is not None and not connector_requested():
            service.next_pull = min(service.next_pull, service.polled_at + 30)
        if not _future(service.next_pull):
            if suspend_elapsed() < service.quiet_until:
                return None
            try:
                self.work("notes", self.collect)
                self.work("pull", self.pull)
            finally:
                # Count from completion, including a slow or ambiguous answer.
                # A wake during this window stays due for the trailing edge.
                service.quiet_until = suspend_elapsed() + 5
        if not self.network_failed:
            self.work("friends", self.friends.run)
        if not self.network_failed:
            self.work("own", self.own.run)
        self.work("outbox", self.outbox)
        if not self.network_failed and not service.submitting.is_set():
            self.work("faces", self.faces.run)
        if not self.network_failed and not service.submitting.is_set():
            self.work("strangers", self.strangers.run)
        if not self.network_failed and not service.submitting.is_set():
            self.work("key list", self.key_list.run)
        if not self.network_failed and not service.submitting.is_set():
            self.work("gone", self.ask_gone)
        if not self.network_failed:
            self.work("expiry", self.expire)
        return None


class MailExchange:
    """One controller generation. SQLite owns decisions, the key file owns candidates."""

    def __init__(self, engine: Engine):
        # Decisions must be durable before a disposition crosses the network.
        # Use the instance's existing FULL pool, never change a shared connection.
        database = engine.url.database
        self.engine = (get_cached_sqlite_engine(Path(database), synchronous_full=True)
                       if database and database != ":memory:" else engine)
        self.stop = RelayStop()
        self.submitting = threading.Event()
        self._submit_lock = threading.Lock()
        self._submitters = 0
        self._receipt_waits = threading.BoundedSemaphore(2)  # Leave half of the send pool for the next letters.
        self.resume = False
        self.requires_lease = runtime.service_instance_lock_attached_to_process()
        self.state = State.OFF
        self.active: str | None = None
        self.label = None
        self.in_hand: _InHand | None = None
        self.next_pull = self.retry_at = self.address_until = 0.0
        self.failures = 0
        self.network_pause = False
        self.delays: dict[tuple, _Delay] = {}
        self.limits: dict[str, float] = {}
        self.misses: dict[str, list[float]] = {}
        self.own_rests: dict[str, tuple[float, str]] = {}
        self.cleanup_at = self.quiet_until = self.strangers_at = self.outside_at = self.own_at = self.faces_at = self.owner_at = self.gone_at = 0.0
        self.gone_after = ""  # Where the next page of unconfirmed letters begins.
        self.list_at = 0.0
        self.list_pages = 0
        self.list_lied: str | None = None  # The list whose last page was a lie.
        self.list_key: bytes | None = None
        self.strangers: Hand | None = None
        self.polled_at: float | None = None
        self.paused: tuple[State, str] | None = None  # What the log has been told last.
        self.shown: str | None = None  # And the page, of what lasts.
        self.lane_busy = False
        self._scope = None
        self._refused = None

    def friends_dirty(self) -> bool:
        # Only a changed grant may shorten a network deadline. The owner
        # event also covers purely local edits, including quiet arrivals.
        from core.mail_friends import revision

        if self._scope is None:
            return False
        scope = self._scope[0]
        with self.engine.connect() as conn:
            binding = Binding(scope.backend_origin, scope.instance_id)
            return revision(conn, binding).dirty or mail_asks.answered(conn, asdict(binding)) or any(
                not _future(self.own_rests.get(item, (0, ""))[0]) for item in mail_own.waits(conn, asdict(binding)))

    def key_notice(self):
        """What the person is still to be told. A round never fails over it."""
        if self._scope is None:
            return None
        scope = self._scope[0]
        try:
            return mail_key_notices.owed(self.engine, Binding(scope.backend_origin, scope.instance_id))
        except Exception as exc:
            _unexpected("key notice", exc)
            return None

    def _say(self, state: State, why: str) -> None:
        # Once for each reason. Without it a mailbox could stay unregistered for days, and nobody could find out why.
        if (state, why) != self.paused and state not in (State.OFF, State.UNPAIRED):
            logging.getLogger(__name__).warning("Mail exchange waits: %s%s", state.value, f" ({why})" if why else "")
        self.paused = state, why

    def _pause(self, state: State, retry: float = 0, *, network=False, why: str = "") -> None:
        self._say(state, why)
        self.network_pause = network and not retry
        self.state = state
        self.failures = min(6, self.failures + 1)
        self.retry_at = _now() + max(retry, _SLOW.get(state, 15 * 2 ** self.failures))
        if state not in (State.RETRY, State.CUSTODY, State.KEYCHAIN):
            self.active = None

    def _cycle(self, round_: _Round, submit=None, *, wake=False, links_back=False) -> Result | None:
        scope = (round_.scope, round_.generation, round_.label)
        if self._scope != scope:
            self._scope = scope
            self.active = self.label = None
            self.polled_at = None
            self.next_pull = self.retry_at = self.address_until = self.cleanup_at = self.strangers_at = self.own_at = self.faces_at = self.owner_at = self.list_at = 0
            self.list_key = None
            self.strangers = None
            self.failures = 0
            self.delays.clear()
            self.limits.clear()
            self.misses.clear()
            self.own_rests.clear()
        if self._refused is not None and self._refused != credential_scope(round_.config):
            if self.state == State.AUTH:
                self.retry_at = 0
            self._refused = None
        if links_back:
            # Only a newly usable local link can shorten a network-only
            # retry. Preserve server, custody and admission deadlines.
            if self.network_pause:
                self.retry_at = 0
            self.delays = {key: delay for key, delay in self.delays.items() if not delay.network}
        if wake and self.polled_at is not None:
            self.next_pull = 0  # Only the ordinary poll. Leave every failure and rate deadline intact.
            self.strangers_at = 0  # A ring says that something waits, not in which lane.
        if _future(self.retry_at):
            return None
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
            if exc.code == Failure.UNAUTHORIZED:
                self._refused = credential_scope(round_.config)
                try:
                    current = credential_scope(V2Config.read_network(recover=False))
                except Exception:
                    current = None  # Uncertainty must not lose a committed submission.
                if self._refused != current:
                    # A late refusal is not a reason to ask the owner to pair again.
                    self.retry_at = 0
                    self.state = State.RETRY
                    return round_.submission or (round_.unqueued(Outcome.UNAVAILABLE) if submit else None)
            if exc.code == Failure.ABSENT:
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
            self._pause(state, exc.retry_after, network=exc.code == Failure.NETWORK, why=exc.why or exc.code.value)
        except _HandoverPending:
            # No owner prompt and no failure backoff. Completion wakes this
            # lane; ordinary polling also recovers a missed wake.
            self.state = State.RETRY
            self.active = None
            self.next_pull = _now() + 30
            return None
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
            if round_.unreached is not None:
                self._say(self.state, round_.unreached)
            elif not self._fetch_failed():
                self.paused = None
            self.network_pause = False
            self.failures = self.retry_at = 0
            return result
        # After a prolonged outage, still close expired local work. The first
        # network failure may just be a wake before Wi-Fi has come back.
        if (not submit and round_.enabled and not self.stop.is_set() and self.state not in (State.OFF, State.UNPAIRED)
                and not (self.network_pause and self.failures == 1)):
            try:
                round_.work("expiry", round_.expire)
            except Exception as secondary:
                _unexpected("expiry", secondary)
        return round_.submission or (round_.unqueued(Outcome.UNAVAILABLE) if submit else None)

    def _fetch_failed(self) -> bool:
        """Also in a round that only leaves the next try for later."""
        return ("pull", "") in self.delays

    def _tell_why(self) -> None:
        """For the page: why a mailbox cannot be registered, or why nothing arrives in one that is."""
        why = None if self.state in (State.READY, State.OFF, State.UNPAIRED) else _WAITS.get(self.state, "later")
        try:
            # The service has seen a registration that nobody waits for any more: the one who pressed went away, or the page was started anew.
            opened = self.state == State.READY and mail_names.any_opening(self.engine)
            config = V2Config.load(recover=False, persist_migrations=False) if opened else None
            said, _ = mail_names.waiting(self.engine)
            says = why != said and not (self.state == State.READY and self._fetch_failed())  # Nothing new is known in a round that only waits.
            if opened or says:  # Else nothing is written: so it is in nearly every round of nearly everybody.
                with mail.transaction(self.engine) as conn:
                    reserve_write_lock(conn)
                    changed = says and mail_names.remember_waits(conn, why)
                    if opened and registered(conn, config):
                        changed = mail_names.all_opened(conn) or changed
                if changed:
                    publish_mailboxes_updated()
            # The page has it only after a minute, and an open card asks by itself for nothing: so it is told once more by then.
            _, shown = mail_names.waiting(self.engine)
            if shown and shown != self.shown:
                publish_mailboxes_updated()
            self.shown = shown
        except Exception as exc:
            _unexpected("reason", exc)  # A round never fails over it. The next one tells it.

    def tick(self, *, wake: bool = False, links_back: bool = False) -> float:
        """Run on the supervisor's worker; never let data-bearing exceptions reach its logger."""
        self.lane_busy = False
        try:
            with self.engine.connect() as conn:
                if not letters_released(conn):
                    self.state = State.OFF
                    return 0
            with MigrationFileLock(get_state_dir() / "mail-exchange.lock", timeout_seconds=0):
                self._cycle(_Round(self), wake=wake, links_back=links_back)
        except MigrationLockTimeout:
            self.lane_busy = True
            return 2
        except _Pause as exc:
            self._pause(exc.state)
        except Exception as exc:
            _unexpected("tick", exc)
            self._pause(State.RETRY)
        self._tell_why()
        if _future(self.retry_at):
            return max(1, self.retry_at - _now())
        due = self.delays.get(("pull", ""), _Delay(self.next_pull)).until
        if self.resume:
            self.resume = False
            return 1
        return max(1, min(30, max(due - _now(), self.quiet_until - suspend_elapsed())))

    def _receipt(self, store: PeerMailStore, session_id: str, sent: Result, end: float) -> Result:
        """What a direct command answers. "It waits" is read as "it has not
        arrived", so give a friend that is there the time to say otherwise.
        Outside the network lane: the round that fetches the receipt needs it."""
        slot = self._receipt_waits.acquire(blocking=False)
        try:
            # A close, stop or reset can fence further sends, not the caller's
            # authenticated read of the committed receipt.
            sent = _outcome(store, session_id, sent.letter_id)
            until = min(end, time.monotonic() + _RECEIPT_WAIT) if slot and connector_requested() else 0
            while sent.outcome == Outcome.ACCEPTED and not sent.stranger and (left := until - time.monotonic()) > 0:
                if self.stop.wait(min(.25, left)):
                    break
                sent = _outcome(store, session_id, sent.letter_id)
        except Exception as exc:
            _unexpected("submission receipt", exc)
        finally:
            if slot:
                self._receipt_waits.release()
        return sent  # The letter is stored: nothing above may turn that into a refusal.

    def send(self, session_id: str, address: Address | None, subject: str, body: str, *, reply_to: str | None = None, topic: Callable[[], str | None] | None = None,
             sends_as: str | None = None, parcel=None) -> Result:
        """Bot submission. No acceptance claim until the relay answers. Local validation uses MailError."""
        started = time.monotonic()
        end = started + _SUBMIT_BUDGET
        destination = str(address) if address is not None else None
        try:
            MailStore(self.engine).require_writer(session_id)
            with self._submit_lock:
                self._submitters += 1
                self.submitting.set()
            try:
                deadline = started + _SUBMIT_WAIT
                submit = (session_id, address, subject, mail_html.clean(body), reply_to)  # What cannot be seen on his card does not leave.
                while not self.stop.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        round_ = _Round(self, end)
                        round_.sends_as, round_.parcel = sends_as, parcel
                        result = round_.from_pin(*submit)
                        break
                    try:
                        with MigrationFileLock(get_state_dir() / "mail-exchange.lock", timeout_seconds=min(.1, remaining)):
                            round_ = _Round(self, end)
                            round_.topic, round_.sends_as, round_.parcel = topic, sends_as, parcel
                            result = self._cycle(round_, submit)
                            break
                    except MigrationLockTimeout:
                        continue
                else:
                    return Result(Outcome.UNAVAILABLE, to_addr=destination)
            finally:
                with self._submit_lock:
                    self._submitters -= 1
                    if not self._submitters:
                        self.submitting.clear()
            if result and result.letter_id:
                return self._receipt(round_.store, session_id, result, end)
            return result or Result(Outcome.UNAVAILABLE, to_addr=destination)
        except MailError as exc:
            if exc.code in ("blocked", "key_changed"):
                return Result(Outcome(exc.code), to_addr=destination, stranger=exc.details.get("stranger") is True)
            if exc.code != "directory_unusable":
                raise
        except LookupError:
            raise MailError("not_found") from None
        except _Pause:
            pass
        except Exception as exc:
            _unexpected("send", exc)
        return Result(Outcome.UNAVAILABLE, to_addr=destination)
