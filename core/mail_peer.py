"""Synchronous, service-only peer mail. No network or key custody here.

The caller fences these operations with live pairing admission. For every pull,
validate the addressed slot and lease before calling receive. The local friend
list, never a directory response, authorizes the signer.
"""

from __future__ import annotations

import json
import logging
import secrets
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import mail, mail_asks, mail_enclosed, mail_faces, mail_failures, mail_friends, mail_goes_up, mail_holds, mail_key_notices, mail_names, mail_own, mail_quiet, mail_threads
from core.mail import Address, Envelope, MailError, MailStore, Outgoing
from core.mail_content import _CONTROL, Content, build_content, parse_content
from core.mail_pins import Binding, Peer, _pin, blocked, remember_local, validate_peer
from core.ulid import ulid
from storage.agent_messages import reserve_number
from storage.agent_session_rows import reserve_write_lock
from storage.models import (
    mail_decisions as decisions, mail_held as held, mail_letters as letters, mail_open_limits as limits,
    mail_friend_work as work, mail_friends as friends, mail_known as known, mail_numbers, mail_outbox as outbox, mail_peer_refs as refs, mail_sending as sending,
)

logger = logging.getLogger(__name__)
PEER_HOURLY = 30
PEER_DAILY = 200
WHOLE_DAILY, THEN_DAILY = 2000, 20  # Of all friends together, and from then on of each.
LAST_DAILY = 10_000  # And then nobody. However many friends there are, a day has an end.
OPENS_PER_MINUTE = 60
_RETRY_WINDOW = timedelta(days=1)
_SEND_WINDOW = timedelta(days=14)


def retry_deadline(queued_at: str, waiting_since: str) -> datetime:
    return min(datetime.fromisoformat(queued_at) + _SEND_WINDOW,
               datetime.fromisoformat(waiting_since) + _RETRY_WINDOW)


@dataclass(frozen=True)
class Opened:
    recipient_key_id: str
    letter_id: str
    kind: Literal[1, 2]
    sender_id: str
    sender_seal_key: str | None
    sender_sign_key: str
    sender_key_id: str
    files: object = None  # `mail_relay.Lying`: what avibe.bot has for this letter.


@dataclass(frozen=True)
class Decision:
    """Only the refusal or receipt crosses the relay boundary. Held means ACK with null."""

    action: Literal["stored", "held", "dropped", "discarded", "refused"]
    reason: Literal["unreadable", "refused"] | None = None
    row_id: str | None = None
    # A post-commit notice hint for new mail only. Never replay content or read state.
    arrival: Envelope | None = field(default=None, compare=False, repr=False)
    receipt: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Wait:
    """No disposition. Defer the relay row until this deadline, without another open."""

    retry_at: datetime


@dataclass(frozen=True)
class Sealed:
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class Dispatch:
    stamp: str
    previous: str | None
    previous_expiry: str | None


@dataclass(frozen=True)
class Queued:
    letter_id: str
    envelope: Envelope
    state: Literal["waiting", "held", "asks"]


def _ref_scope(binding: Binding, peer_id: str) -> dict[str, str]:
    return {**asdict(binding), "peer_instance_id": peer_id}


def stranger_scope(peer: Peer) -> str:
    """Threads with a stranger hold for one instance AND one key. No instance ID has a `#`."""
    return f"{peer.instance_id}#{peer.key_id}"


def _reference(conn: Connection, scope: dict[str, str], wire_id: str | None):
    if wire_id is None:
        return None
    # A peer can repeat its Message-ID or even copy ours. Ambiguous IDs never join.
    rows = conn.execute(select(letters.c.message_id, letters.c.thread_id, letters.c.id, letters.c.route, letters.c.from_bot).join_from(
        refs, letters, letters.c.id == refs.c.row_id,
    ).where(refs.c.wire_id == wire_id, *(refs.c[key] == val for key, val in scope.items())).limit(2)).all()
    return rows[0] if len(rows) == 1 else None


def _rests(row) -> bool:
    """A letter to a stranger that may have arrived: each try costs one of the day's few, so wait
    a quarter of an hour, then as long again as all tries so far took. That makes eight in a day."""
    first = datetime.fromisoformat(row.attempted_at)
    latest = datetime.fromisoformat(row.last) - timedelta(days=21) if row.last else first
    return timedelta(0) <= mail._now() - latest < max(timedelta(minutes=15), latest - first)


def _arrival_limit(conn: Connection, binding: Binding, sender: str, now: datetime) -> Wait | None:
    # Count only verified arrivals. The index range excludes unverified
    # senders (NULL), regardless of how often a peer's identity was claimed.
    date = decisions.c.charged_at
    sent = select(date).filter_by(**asdict(binding), sender_id=sender)
    hour, day, until = timedelta(hours=1), timedelta(days=1), limits.c.expires_at
    retry, caps = now, [(hour, PEER_HOURLY), (day, PEER_DAILY)]
    # Every decision leaves a row for good, a refusal too. The loud ones pay for a full day, not whoever writes once.
    today = select(until).filter_by(**asdict(binding), kind="day").where(until > now.isoformat(), until <= (now + day).isoformat()).order_by(until.desc()).limit(1)
    if conn.scalar(today.offset(WHOLE_DAILY - 1)):
        if conn.scalar(today.offset(LAST_DAILY - 1)):
            return Wait(now + hour)
        caps.append((day, THEN_DAILY))
    for window, cap in caps:
        oldest = conn.scalar(sent.where(date > (now - window).isoformat(), date <= now.isoformat())
                             .order_by(date.desc()).limit(1).offset(cap - 1))
        if oldest:
            retry = max(retry, datetime.fromisoformat(oldest) + window)
    # The day may stop being a full one sooner than this friend's own count says.
    return Wait(min(retry, now + hour) if len(caps) > 2 else retry) if retry > now else None


@dataclass(frozen=True)
class _Submission(Outgoing):
    answers_quiet: bool = False


class PeerMailStore:
    def __init__(self, store: MailStore, binding: Binding, local_label: str):
        self.store = store
        self.binding = binding
        self.local_label = local_label

    def remember_address(self, epoch: str) -> None:
        """On fenced activation and rename, including after reset by a pre-exchange binary."""
        with self.store._connection(write=True) as conn:
            c = outbox.c
            other = (c.backend_origin != self.binding.backend_origin) | (c.local_instance_id != self.binding.local_instance_id)
            mail.outbox_end(conn, c.state.in_(mail.NOT_GONE) & other, "pairing_reset",
                            backend_origin=None, local_instance_id=None, peer_json=None, target_id=None,
                            wire_parent=None, wire_thread=None, request=None, receipt=None)
            # Ordinary mail has neither of the two, and its pairing beside it.
            from core.mail_sending import of_another

            mail.outbox_end(conn, c.state.in_(("waiting", "files")) & c.row_id.in_(of_another(self.binding)), "pairing_reset")
            legacy = (c.receipt.is_(None) | c.request.is_(None)) & c.row_id.not_in(select(sending.c.row_id))
            mail.outbox_end(conn, c.state.in_(mail.NOT_GONE) & legacy, "failed")
            mail_asks.orphans(conn, asdict(self.binding), epoch)
            remember_local(conn, self.binding, self.local_label)

    def _open_budget(self, conn: Connection, now: datetime) -> Wait | None:
        expiry = limits.c.expires_at
        blocked = conn.scalar(select(expiry).filter_by(**asdict(self.binding), kind="open").where(
            expiry > now.isoformat(), expiry <= (now + timedelta(minutes=1)).isoformat(),
        ).order_by(expiry.desc()).limit(1).offset(OPENS_PER_MINUTE - 1))
        return Wait(datetime.fromisoformat(blocked)) if blocked else None

    def open_budget(self) -> Wait | None:
        """Before taking another relay lease. Only reserve_open spends the budget."""
        with self.store._connection() as conn:
            return self._open_budget(conn, mail._now())

    def reserve_open(self, relay_row_id: str, sender: str | None = None, letter_id: str | None = None) -> Wait | None:
        """Before every helper call, even for malformed rows. No refund on failure.

        ``sender`` and ``letter_id`` are avibe.bot's word. They decide nothing but whether an opening is spent: many letters of
        somebody who has to wait would use up the minutes of everybody else. One that is decided on already only lacks its answer."""
        scope = asdict(self.binding)
        with self.store._connection(write=True) as conn:
            now = mail._now()
            expiry = limits.c.expires_at
            for kind, window in (("open", timedelta(minutes=1)), ("wait", timedelta(days=1))):
                rows = limits.delete().filter_by(**scope, kind=kind)
                conn.execute(rows.where(expiry <= now.isoformat()))
                conn.execute(rows.where(expiry > (now + window).isoformat()))
            blocked = conn.scalar(select(expiry).filter_by(**scope, kind="wait", entry_id=relay_row_id))
            if blocked:
                return Wait(datetime.fromisoformat(blocked))
            answered = select(decisions.c.action).filter_by(**scope, kind=1, sender_id=sender, letter_id=letter_id).limit(1)
            if sender and not conn.scalar(answered) and (wait := _arrival_limit(conn, self.binding, sender, now)):
                return wait
            if wait := self._open_budget(conn, now):
                return wait
            conn.execute(limits.insert().values(**scope, kind="open", entry_id=str(uuid4()),
                                                expires_at=(now + timedelta(minutes=1)).isoformat()))
            return None

    def _friend(self, conn: Connection, instance_id: str):
        return conn.execute(select(friends).filter_by(**asdict(self.binding), instance_id=instance_id)).first()

    def receive(self, opened: Opened, content: bytes, *, relay_row_id: str) -> Decision | Wait:
        """The decision, receipt, any friendship transition and delivery commit together."""
        identity = dict(**asdict(self.binding), kind=opened.kind, sender_id=opened.sender_id, letter_id=opened.letter_id)
        with self.store._connection(write=True, durable=True) as conn:
            if opened.kind != 1 or opened.sender_id == self.binding.local_instance_id:
                return Decision("refused", "unreadable")
            # Older versions could record one result per receiving slot. Retain
            # a stored result ahead of any refusal from a different slot.
            prior = min(conn.execute(select(decisions).filter_by(**identity)), default=None,
                        key=lambda r: (r.action != "stored", r.row_id is None, r.recipient_key_id))
            if prior:
                if prior.sender_key_id != opened.sender_key_id:
                    return Decision("refused", "unreadable")
                reason = prior.reason
                if reason and reason != "unreadable":
                    reason = "refused"
                return Decision(prior.action, reason, prior.row_id, receipt=prior.receipt)
            # Only the open budget is spent until the locally pinned pair matches.
            friend = self._friend(conn, opened.sender_id)
            if not friend or friend.state != "friend":
                return Decision("refused", "refused")
            peer = Peer(friend.instance_id, friend.label, friend.seal_key, friend.sign_key, friend.key_id)
            if peer.keys() != (opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id):
                return Decision("refused", "unreadable")
            now = mail._now()
            if friend.added_by == mail_own.OWN and mail_own.missing(conn, asdict(self.binding), friend.instance_id):
                return Wait(now + timedelta(minutes=5))  # Is it still his? It waits at avibe.bot until that is known.
            if wait := _arrival_limit(conn, self.binding, peer.instance_id, now):
                until = wait.retry_at.isoformat()
                conn.execute(insert(limits).values(**asdict(self.binding), kind="wait", entry_id=relay_row_id,
                             expires_at=until).on_conflict_do_update(set_={"expires_at": until}, where=limits.c.expires_at < until))
                return wait
            result = self._admit(conn, opened, peer, friend, content, now)
            conn.execute(decisions.insert().values(**identity, recipient_key_id=opened.recipient_key_id,
                         sender_key_id=opened.sender_key_id, action=result.action, reason=result.reason,
                         row_id=result.row_id, receipt=result.receipt, charged_at=now.isoformat(),
                         rejected_at=now.isoformat() if result.action == "refused" else None))
            tomorrow = (now + timedelta(days=1)).isoformat()  # A clock that was set back leaves rows beyond that: of a day that has not been.
            conn.execute(limits.delete().filter_by(**asdict(self.binding), kind="day").where(
                (limits.c.expires_at <= now.isoformat()) | (limits.c.expires_at > tomorrow)))
            conn.execute(limits.insert().values(**asdict(self.binding), kind="day", entry_id=str(uuid4()), expires_at=tomorrow))
            return result

    def _follow(self, conn: Connection, peer: Peer) -> bool:
        try:
            mail_friends.follow(conn, self.binding, self.local_label, peer, mail._now())
        except MailError as exc:
            if exc.code != "retired_key":
                raise
            return False
        return True

    def _admit(self, conn, opened, peer, friend, content, now) -> Decision:
        try:
            value = parse_content(content, letter_id=opened.letter_id)
        except (ValueError, RecursionError):
            return Decision("refused", "unreadable")
        if value.type in ("roster", "not_mine"):
            if value.type == "roster" and mail_faces.heard(conn, asdict(self.binding), friend, value, now):
                return Decision("discarded")
            if friend.added_by == mail_own.OWN and friend.state == "friend":
                mail_own.heard(conn, mail_friends.Friends(self), friend, value, now)
            return Decision("discarded")
        if value.type != "letter":
            return Decision("refused", "refused")
        confirmation = not value.body
        if confirmation and len(value.subject) > 64:
            return Decision("refused", "unreadable")
        bot = mail_names.recipient(conn, value.to_name)
        if not bot or not mail._recipient_enabled(conn, bot):
            return Decision("refused", "refused")
        if mail_names.reserved(value.from_name) and not mail_friends.stands(conn, asdict(self.binding), friend, value.from_name):
            return Decision("refused", "refused")  # A changed client: no Avibe lets a partner claim such a name.
        if not self._follow(conn, peer):
            return Decision("refused", "unreadable")
        if confirmation and value.subject and friend.request == value.request and friend.display_name is None and friend.name in (None, value.from_name):
            conn.execute(friends.update().filter_by(**asdict(self.binding), instance_id=peer.instance_id)
                         .values(display_name=value.subject))
            mail_friends.changed(conn)
        if confirmation:
            return Decision("discarded", receipt=value.receipt)
        return self._store(conn, peer, value, bot, now, opened)

    def known(self, conn: Connection, peer: Peer, name: str, bot: str | None) -> str | None:
        """Of an address that does not stand in Contacts: None if his partner has written to it, with his yes. Else why its letter lies with the
        strangers. A yes to one partner of an Avibe is none to the others there."""
        k, who, scope = known.c, f"{name}@{peer.instance_id}", asdict(self.binding)
        # Until 12-29 the yes was written down by the Avibe. To whom it was is in the letter that left with it.
        o = outbox.c
        before = select(letters.c.id).filter_by(route="outgoing", from_bot=bot, to_bot=who, peer_instance_id=peer.instance_id).join(outbox, o.row_id == letters.c.id).where(
            o.accepted_at.is_not(None) | o.attempted_at.is_not(None) | (o.state == "taken")).exists()
        wrote = conn.scalars(select(k.key_id).filter_by(**scope, bot=bot or "").where((k.who == who) | (k.who == peer.instance_id) & before)).all()
        return None if peer.key_id in wrote else "new_key" if wrote else "avibe"

    def _store(self, conn: Connection, peer: Peer, value: Content, bot: str, now: datetime, opened: Opened) -> Decision:
        friend, stranger = self._friend(conn, peer.instance_id), None
        quiet = "blocked" if friend and friend.blocked_at or mail_friends._entry(
            conn, asdict(self.binding), "blocked", f"{value.from_name}@{peer.instance_id}") else None
        among_friends = friend is None or mail_friends.stands(conn, asdict(self.binding), friend, value.from_name)
        if not among_friends:
            stranger = self.known(conn, peer, value.from_name, bot)
        scope = _ref_scope(self.binding, peer.instance_id if among_friends else stranger_scope(peer))
        parent = _reference(conn, scope, value.in_reply_to)
        thread = parent or _reference(conn, scope, value.thread_id)
        uid = ulid(now)
        message_id = f"{uid}@{self.local_label}.avibe.email"
        envelope = Envelope(
            id=uid, message_id=message_id, in_reply_to=parent.message_id if parent else None,
            thread_id=thread.thread_id if thread else message_id, route="incoming", verified="peer",
            from_addr=str(Address(value.from_name, peer.label)), to_addr=str(Address(value.to_name, self.local_label)),
            from_bot=f"{value.from_name}@{peer.instance_id}", to_bot=bot, subject=value.subject,
            date=now.isoformat(), created_at=now.isoformat(), hops=value.hops, size_bytes=len(value.body.encode()),
        )
        if quiet:
            envelope = replace(envelope, quiet=quiet)
        empty = not mail._has_unread(conn, bot)
        conn.execute(letters.insert().values(**asdict(envelope), body=value.body, peer_instance_id=peer.instance_id,
                                            peer_message_id=value.message_id, claimed_date=value.date, stranger=stranger,
                                            enclosed=mail_enclosed.facts(value.body, opened)))
        conn.execute(mail_numbers.insert().values(number=reserve_number(conn), row_id=uid))
        conn.execute(refs.insert().values(**scope, row_id=uid, wire_id=value.message_id))
        self.answered(conn, parent, bot)
        if quiet or stranger:
            mail_quiet.keep(conn, uid, now)
            conn.execution_options(mail_friends_changed=True)  # The owner's pages show it.
            return Decision("stored", row_id=uid, receipt=value.receipt)
        self._files(conn, uid, now)
        mail._arm_notice(conn, bot, envelope.date, empty_before=empty)
        return Decision("stored", row_id=uid, arrival=replace(envelope, from_bot=value.from_name), receipt=value.receipt)

    @staticmethod
    def _files(conn: Connection, uid: str, now: datetime) -> None:
        """Of somebody he knows they come by themselves, as many as fit into the day."""
        from core import mail_comes_down

        mail_comes_down.arrived(conn, uid, now)

    def answered(self, conn: Connection, parent, bot: str) -> None:
        """An answer proves that the letter arrived, whatever became of the sending."""
        if parent and parent.route == "outgoing" and parent.from_bot == bot:
            # A reference can survive a restored pre-send snapshot. Only a
            # letter that might have left can be settled by an answer.
            c = outbox.c
            target = (c.row_id == parent.id) & (c.attempted_at.is_not(None) | c.accepted_at.is_not(None))
            conn.execute(limits.delete().filter_by(**asdict(self.binding), kind="note").where(
                limits.c.entry_id.in_(select(outbox.c.letter_id).where(target))))
            self._files_lie(conn, target)
            mail.outbox_end(conn, target, None, taken=True, attempted_at=None)

    def expire_holds(self) -> int:
        """The local wall clock never expires a delivery decision."""
        with self.store._connection(write=True) as conn:
            now = mail._now()
            conn.execute(limits.delete().filter_by(**asdict(self.binding), kind="note").where(
                limits.c.expires_at <= now.isoformat()))
            # Hourly local cleanup also runs on failed/paused exchange rounds.
            mail_threads.let_go(conn, asdict(self.binding), now)
            mail_faces.sweep(conn, asdict(self.binding), now)
            mail_quiet.expire(conn, now)
            mail_quiet.trim(conn)
            return mail_holds.expire(conn, self.binding, now)

    def has_held(self, recipient_key_id: str) -> bool:
        """Call under the slot replacement fence before replacing a receive key."""
        with self.store._connection(write=True) as conn:
            mail_holds.expire(conn, self.binding, mail._now())
            return bool(conn.scalar(select(held.c.letter_id).filter_by(**asdict(self.binding),
                                     recipient_key_id=recipient_key_id).limit(1)))

    def ready_holds(self, sender_id: str | None = None) -> list[mail_holds.Hold]:
        with self.store._connection() as conn:
            return mail_holds.ready(conn, self.binding, sender_id)

    def _end_hold(self, conn: Connection, hold: mail_holds.Hold, result: Decision) -> None:
        conn.execute(held.delete().filter_by(sequence=hold.sequence))
        conn.execute(decisions.update().filter_by(**asdict(self.binding), recipient_key_id=hold.recipient_key_id,
                     sender_id=hold.sender.instance_id, letter_id=hold.letter_id, kind=1).values(
            action=result.action, row_id=result.row_id, receipt=result.receipt))

    def reject_hold(self, hold: mail_holds.Hold) -> None:
        """Terminal helper rejection only, never custody unavailability. No relay response."""
        with self.store._connection(write=True) as conn:
            if mail_holds.ready(conn, self.binding, sequence=hold.sequence) == [hold]:
                self._end_hold(conn, hold, Decision("discarded"))

    def release(self, opened: Opened, content: bytes, *, sealed: bytes) -> Decision | None:
        """Service only: bind the reopen to the approved snapshot, not a newer directory answer.

        Never send a second relay disposition, including when the local Bot is gone.
        """
        if opened.kind != 1:
            return None
        key = dict(**asdict(self.binding), recipient_key_id=opened.recipient_key_id, sender_id=opened.sender_id,
                   letter_id=opened.letter_id)
        with self.store._connection(write=True) as conn:
            sequence = conn.scalar(select(held.c.sequence).filter_by(**key, state="ready"))
            if sequence is None:
                return None
            hold, = mail_holds.ready(conn, self.binding, sequence=sequence)
            keys = (opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id)
            if hold.sealed != sealed or keys != hold.sender.keys():
                return None
            try:
                value = parse_content(content, letter_id=opened.letter_id)
            except (ValueError, RecursionError):
                value = None
            result = Decision("discarded")
            friend = self._friend(conn, opened.sender_id)
            bot = mail_names.recipient(conn, value.to_name) if value else None
            if (value and value.type == "letter" and bot and mail._recipient_enabled(conn, bot)
                    and friend and friend.state == "friend" and keys == (friend.seal_key, friend.sign_key, friend.key_id)):
                result = self._store(conn, hold.sender, value, bot, mail._now(), opened)
            self._end_hold(conn, hold, result)
            return result

    def preflight(self, session_id: str, address: Address | None, subject: str, body: str,
                  *, reply_to: str | None = None, sends_as: str | None = None) -> tuple[Address, str | None, bool]:
        """Fix the friend's instance before any directory call. An answer follows its author.

        The last value says that it goes as a stranger's letter. Then the instance of a
        first letter is still open: the directory names it once, before it is queued."""
        with self._telling(), self.store._connection(history=True) as conn:
            author = None
            if reply_to is not None:
                sender = mail._sender(conn, session_id)
                parent = conn.execute(select(letters.c.peer_instance_id, letters.c.from_addr, letters.c.route).filter_by(
                    id=reply_to, to_bot=sender)).first()
                if parent and parent.route == "local" and address is not None:
                    raise MailError("reply_address", to=str(address))
                if not parent or parent.route != "incoming" or not parent.peer_instance_id:
                    raise LookupError(reply_to)
                author = parent.peer_instance_id
                bot, _, domain = parent.from_addr.partition("@")
                original = Address(bot, domain.removesuffix(mail._SUFFIX))
                if address is not None and address != original:
                    raise MailError("reply_address", to=str(address))
                address = original
            if address is None:
                raise MailError("not_found")
            envelope, *_ = self._draft(conn, session_id, address, subject, body, reply_to, author, limited=False, sends_as=sends_as)
            if author:
                if blocked(conn, self.binding, author):
                    raise MailError(mail_holds.BLOCKED)
                friend = self._friend(conn, author)
            else:
                friend = mail_friends.resolve(conn, self.binding, address.label)
            stranger = self._stranger(conn, friend, address.bot)
            if not stranger:
                self._require_friend(conn, friend, address)
            if stranger:
                mail_asks.crowded(conn, asdict(self.binding), envelope.from_bot)
            # Last, for only here it is known that he may write there at all, and mostly who that is, before anybody is asked.
            self._limits(conn, envelope.from_bot, address, author if stranger else friend.instance_id)
            return address, author if stranger else friend.instance_id, stranger

    def _stranger(self, conn: Connection, friend, name: str) -> bool:
        """Whoever does not stand in Contacts, also another partner of an Avibe where somebody does. One whose key changed is none: that way has its
        own words."""
        if friend and (friend.state == "stopped" or friend.state == "friend" and mail_friends.stands(conn, asdict(self.binding), friend, name)):
            return False
        return mail_names.strangers_released(conn)

    def _require_friend(self, conn: Connection, friend, address: Address) -> None:
        if not friend or friend.state not in ("friend", "stopped") or friend.state == "friend" and not mail_friends.stands(conn, asdict(self.binding), friend, address.bot):
            raise MailError("not_a_friend", avibe=address.label)

    @contextmanager
    def _telling(self):
        """When one of his partners has written to somebody all day, he hears it: once a day for the two, after the refusal."""
        try:
            yield
        except MailError as exc:
            if exc.details.get("day"):
                try:
                    self._tell_full_day(*exc.pair, exc.details["day"], exc.retry_after)
                except Exception as failed:  # The refusal is what the partner has to hear. The next one tells his user.
                    logger.warning("Mail day notice: %s", type(failed).__name__)
            raise

    def _tell_full_day(self, bot: str, address: Address, instance_id: str, count: int, wait: int) -> None:
        now, scope, until = mail._now(), asdict(self.binding), limits.c.expires_at
        tomorrow, pair = (now + timedelta(days=1)).isoformat(), f"{bot} {address.bot}@{instance_id}"
        with self.store._connection(write=True, history=True) as conn:
            conn.execute(limits.delete().filter_by(**scope, kind="told").where((until <= now.isoformat()) | (until > tomorrow)))
            if conn.execute(insert(limits).values(**scope, kind="told", entry_id=pair, expires_at=tomorrow).on_conflict_do_nothing()).rowcount:
                mail_key_notices.tell(conn, scope, "day:" + pair, "mail.notice.dayFull", str(address).removesuffix(mail._SUFFIX), now,
                                      name=mail_names._bots(conn).get(bot) or (None if bot == "main" else bot), count=count, until=(now + timedelta(seconds=wait)).isoformat())
                mail_friends.changed(conn)

    def _own(self, conn: Connection, instance_id: str | None) -> bool:
        """One of his other Avibes, as long as that is known: not while it rests, and not under another key."""
        friend = self._friend(conn, instance_id) if instance_id else None
        return bool(friend and friend.added_by == mail_own.OWN and friend.state == "friend" and not mail_own.missing(conn, asdict(self.binding), instance_id))

    def _limits(self, conn: Connection, sender: str, target: Address, instance_id: str | None) -> None:
        here = select(outbox.c.row_id).filter_by(**asdict(self.binding)).where(outbox.c.row_id == letters.c.id)
        try:
            mail._check_rates(conn, sender, f"{target.bot}@{instance_id}" if instance_id else "", mail._now(), peer_match=here.exists(),
                              own=self._own(conn, instance_id))
        except MailError as exc:
            exc.pair = sender, target, instance_id
            raise

    def _draft(self, conn: Connection, session_id: str, target: Address, subject: str, body: str,
               reply_to: str | None, instance_id: str | None, *, limited: bool = True, sends_as: str | None = None, uid: str | None = None) -> tuple[Envelope, str, str | None, str | None]:
        sender = mail._sender(conn, session_id)
        if not body.strip():
            raise MailError("no_text")
        to_bot = target.bot
        try:
            mail_names.check_name(to_bot)
        except mail_names.Refused:
            raise MailError("invalid_address") from None
        name = mail_names.writer(conn, sender)
        if not name:
            raise MailError("no_own_mailbox")
        if instance_id is None and target.label in ("local", self.local_label):
            raise MailError("not_this_instance")
        now = mail._now()
        hops = 0
        uid = uid or ulid(now)  # Its files may lie under its number already.
        message_id = f"{uid}@{self.local_label}.avibe.email"
        parent_id = wire_parent = None
        thread_id = wire_thread = message_id
        if reply_to is not None:
            scope = _ref_scope(self.binding, instance_id) if instance_id else asdict(self.binding)
            held_by = conn.scalar(select(refs.c.peer_instance_id).filter_by(**asdict(self.binding), row_id=reply_to))
            if instance_id and held_by and held_by.partition("#")[0] == instance_id:
                scope["peer_instance_id"] = held_by  # It may have come as a stranger's letter.
            exchanged = select(refs.c.row_id).filter_by(**scope).where(refs.c.row_id == letters.c.id).exists()
            parent = conn.execute(select(
                letters.c.hops, letters.c.message_id, letters.c.peer_message_id, letters.c.thread_id, letters.c.to_addr, letters.c.from_addr, letters.c.read_at,
            ).where(
                exchanged, letters.c.id == reply_to, letters.c.route == "incoming", letters.c.to_bot == sender,
            )).first()
            if parent is None:
                raise LookupError(reply_to)
            if parent.from_addr.partition("@")[0] != to_bot:
                raise MailError("reply_address", to=str(target))
            if parent.read_at is None:
                raise MailError("unread_answer")
            name = parent.to_addr.partition("@")[0]
            if sends_as is None and mail_names.recipient(conn, name) != sender:
                raise MailError("reply_name_closed", name=name)
            hops = parent.hops + 1
            if self._own(conn, instance_id):  # Two of his own Avibes at work. For them the day has an end, not the thread.
                hops = min(hops, mail.MAX_HOPS)
            parent_id, wire_parent = parent.message_id, parent.peer_message_id
            thread_id = parent.thread_id
            root = select(letters.c.id).where(letters.c.message_id == thread_id).scalar_subquery()
            wire_thread = conn.scalar(select(refs.c.wire_id).filter_by(**scope).where(refs.c.row_id == root))
        if sends_as is not None:
            name = mail_names.sends_as(conn, sender, sends_as, self.local_label)
        if hops > mail.MAX_HOPS:
            raise MailError("hop_limit", hops=hops)
        qualified = f"{to_bot}@{instance_id}" if instance_id else ""
        if limited:
            self._limits(conn, sender, target, instance_id)
        try:
            if len(body.encode()) > mail.MAX_BODY_BYTES or len(subject) > mail.MAX_SUBJECT_CHARS or _CONTROL.search(subject):
                raise ValueError
        except ValueError:
            raise MailError("too_large") from None
        envelope = Envelope(
            id=uid, message_id=message_id, in_reply_to=parent_id, thread_id=thread_id, hops=hops,
            route="outgoing", from_addr=str(Address(name, self.local_label)), to_addr=str(target),
            from_bot=sender, to_bot=to_bot, subject=subject, date=now.isoformat(), created_at=now.isoformat(),
            size_bytes=len(body.encode()),
        )
        return envelope, qualified, wire_parent, wire_thread

    def queue(self, session_id: str, peer: Peer, to_bot: str, subject: str, body: str,
              *, reply_to: str | None = None, from_pin: bool = False, sends_as: str | None = None, parcel=None) -> Queued:
        """A changed pair commits the stop but never a new letter."""
        with self._telling(), self.store._connection(write=True, history=True) as conn:
            validate_peer(peer, self.binding, self.local_label)
            if blocked(conn, self.binding, peer.instance_id):
                raise MailError(mail_holds.BLOCKED)
            friend = self._friend(conn, peer.instance_id)
            self._require_friend(conn, friend, Address(to_bot, peer.label))
            peer = mail_friends.display_peer(conn, self.binding, self.local_label, peer, friend)
            if reply_to and self._under_another_key(conn, reply_to, peer):
                raise MailError("key_changed", stranger=True)
            envelope, qualified, wire_parent, wire_thread = self._draft(
                conn, session_id, Address(to_bot, peer.label), subject, body, reply_to, peer.instance_id, sends_as=sends_as, uid=parcel and parcel.uid,
            )
            if from_pin and (friend.state != "friend" or peer.keys() != (friend.seal_key, friend.sign_key, friend.key_id)):
                raise MailError("directory_unusable")
            if mail_friends.observed(conn, self.binding, peer, friend, mail._now()):
                if not self._follow(conn, peer):
                    raise MailError("key_changed")
                return self._queue(conn, peer, friend, envelope, qualified, wire_parent, wire_thread, body, parcel)
        raise MailError("key_changed")

    def queue_stranger(self, session_id: str, peer: Peer, to_bot: str, subject: str, body: str,
                       *, reply_to: str | None = None, epoch: str, topic: str | None = None, sends_as: str | None = None, parcel=None) -> Queued:
        """To an Avibe that is no friend, first letter or answer: it waits for his user. The pair of this moment is the one it is for."""
        with self._telling(), self.store._connection(write=True, history=True) as conn:
            validate_peer(peer, self.binding, self.local_label)
            if blocked(conn, self.binding, peer.instance_id):
                raise MailError(mail_holds.BLOCKED)
            if self._shut(conn, peer.instance_id, f"{to_bot}@{peer.instance_id}"):
                raise MailError("contact_blocked")
            friend = self._friend(conn, peer.instance_id)
            if not self._stranger(conn, friend, to_bot):
                self._require_friend(conn, friend, Address(to_bot, peer.label))
                raise MailError("changed")
            if reply_to and (self._under_another_key(conn, reply_to, peer) or self._was_friend_under_another(conn, reply_to, peer)):
                raise MailError("key_changed", stranger=True)
            envelope, qualified, wire_parent, wire_thread = self._draft(
                conn, session_id, Address(to_bot, peer.label), subject, body, reply_to, peer.instance_id, sends_as=sends_as, uid=parcel and parcel.uid)
            mail_asks.crowded(conn, asdict(self.binding), envelope.from_bot)
            queued = self._queue(conn, peer, None, envelope, qualified, wire_parent, wire_thread, body, parcel)
            mail_asks.hold(conn, asdict(self.binding), queued.envelope.id, epoch=epoch, topic=topic, now=mail._now())
            mail_threads.keep_ours(conn, asdict(self.binding), thread=envelope.thread_id)
            return replace(queued, state="asks")

    def _shut(self, conn: Connection, instance: str, address: str) -> bool:
        """He has blocked that Avibe, or this one address of it."""
        return any(mail_friends._entry(conn, asdict(self.binding), "blocked", each) for each in (instance, address))

    # An answer is for whoever wrote, not for whoever has that Avibe and another key by now.
    def _under_another_key(self, conn: Connection, row_id: str, peer: Peer) -> bool:
        """The letter came from a stranger, also if the Avibe has become a friend since."""
        who = conn.scalar(select(refs.c.peer_instance_id).filter_by(**asdict(self.binding), row_id=row_id))
        return bool(who and "#" in who and who != stranger_scope(peer))

    def _was_friend_under_another(self, conn: Connection, row_id: str, peer: Peer) -> bool:
        who = conn.scalar(select(refs.c.peer_instance_id).filter_by(**asdict(self.binding), row_id=row_id))
        pin = _pin(conn, self.binding, peer.instance_id)
        return bool(who and "#" not in who and pin and pin.keys() != peer.keys())

    def _queue(self, conn, peer, friend, envelope, qualified, wire_parent, wire_thread, body, parcel=None) -> Queued:
        # Freeze wire references so purging the parent cannot change a retry.
        uid = envelope.id
        status = Outgoing("files" if parcel else "waiting", None, envelope.date, uid, waiting_since=envelope.date)
        view = mail.OutgoingEnvelope(**asdict(envelope), outgoing=status)
        queued = Queued(str(uuid4()), view, status.state)
        conn.execute(letters.insert().values(asdict(envelope) | dict(
            body=body, to_bot=qualified, peer_instance_id=peer.instance_id,
            enclosed=mail_enclosed.ours([(name, source.size) for name, source in zip(parcel.names, parcel.sources)]) if parcel else None,
        )))
        conn.execute(mail_numbers.insert().values(number=reserve_number(conn), row_id=uid))
        conn.execute(outbox.insert().values(
            **asdict(self.binding), letter_id=queued.letter_id, row_id=uid, state=queued.state,
            target_id=peer.instance_id, queued_at=envelope.date, waiting_since=envelope.date,
            peer_json=json.dumps(asdict(peer)), request=friend.request if friend else queued.letter_id,
            receipt=secrets.token_urlsafe(32), stranger=None if friend else True,
            wire_parent=wire_parent, wire_thread=wire_thread,
        ))
        if parcel:
            mail_goes_up.keep(conn, asdict(self.binding), parcel, mail._now())
        return queued

    def status(self, letter_id: str, *, session_id: str | None = None) -> Outgoing | None:
        """No Session means the trusted exchange service, not an anonymous Bot."""
        status, _ = self.receipt(letter_id, session_id=session_id)
        return status

    def receipt(self, letter_id: str, *, session_id: str | None, answering: bool = False) -> tuple[Outgoing | None, str | None]:
        """Only a direct command result acknowledges a failure, never a service read."""
        with self.store._connection(history=session_id is not None) as conn:
            c = outbox.c
            query = select(c.state, c.reason, c.queued_at, c.row_id, c.waiting_since, c.attempted_at,
                           func.coalesce(c.stranger, False).label("stranger")).where(
                c.letter_id == letter_id)
            if session_id is None:
                query = query.where(c.backend_origin.is_(None) | ((c.backend_origin == self.binding.backend_origin) &
                                    (c.local_instance_id == self.binding.local_instance_id)))
            else:
                sender = mail._sender(conn, session_id)
                if answering:
                    f = mail_friends.friends.c
                    quiet = select(f.instance_id).where(f.backend_origin == c.backend_origin,
                        f.local_instance_id == c.local_instance_id, f.instance_id == c.target_id, f.blocked_at.is_not(None))
                    query = query.add_columns(quiet.exists())
                query = query.add_columns(letters.c.to_addr).join(letters, letters.c.id == c.row_id).where(
                    letters.c.route == "outgoing", letters.c.from_bot == sender)
            row = conn.execute(query).first()
            if not row:
                return None, None
        if answering and session_id is not None and row.state == "failed":
            self.store.acknowledge_failure(sender, session_id, row.row_id)
        if session_id is None:
            return Outgoing(*row), None
        return (_Submission if answering else Outgoing)(*row[:-1]), row.to_addr

    def last_accepted(self) -> datetime | None:
        """Newest acceptance awaiting a possible failure note for this binding."""
        with self.store._connection() as conn:
            # Nothing ever comes back for a stranger's letter.
            stamp = conn.scalar(select(outbox.c.accepted_at).filter_by(**asdict(self.binding), state="accepted", stranger=None)
                                .order_by(outbox.c.accepted_at.desc()).limit(1))
            return datetime.fromisoformat(stamp) if stamp else None

    def last_note_source(self) -> datetime | None:
        """Latest acceptance or possibly accepted attempt; neither lookup scans history."""
        accepted = self.last_accepted()
        with self.store._connection() as conn:
            expiry = conn.scalar(select(limits.c.expires_at).filter_by(**asdict(self.binding), kind="note")
                                 .order_by(limits.c.expires_at.desc()).limit(1))
        if not expiry:
            return accepted
        attempted = datetime.fromisoformat(expiry) - timedelta(days=21)
        return max(accepted, attempted) if accepted else attempted

    def pending(self, limit: int = 20) -> list[tuple[str, Peer, bool]]:
        """The exchange resolves the peer by instance ID only, never by the cached label. Letters to one of his Avibes that
        is missing just now are left out here, not later: they would stand before those to all others."""
        c, scope = outbox.c, asdict(self.binding)
        last = select(limits.c.expires_at).filter_by(**scope, kind="note").where(limits.c.entry_id == c.letter_id).scalar_subquery()
        away = select(work.c.id).filter_by(**scope, kind=mail_own.AWAY).where(work.c.slot == c.target_id).exists()
        with self.store._connection() as conn:
            rows = conn.execute(select(c.letter_id, c.peer_json, c.stranger, c.attempted_at, last.label("last")).filter_by(
                **scope, state="waiting").where(~away).order_by(c.row_id).limit(1024)).all()
        ready = [row for row in rows if not (row.stranger and row.attempted_at and _rests(row))]
        return [(row.letter_id, Peer(**json.loads(row.peer_json)), bool(row.stranger)) for row in ready[:max(0, limit)]]

    def _sending_pair(self, conn: Connection, row, letter, directory: Peer | None = None) -> tuple[str, ...] | None:
        """A retry cannot cross a friendship or substitute a different writing name."""
        if mail_names.recipient(conn, letter.from_addr.partition("@")[0]) != letter.from_bot:
            return None
        if row.stranger:
            return Peer(**json.loads(row.peer_json)).keys() if mail_names.strangers_released(conn) else None
        friend = self._friend(conn, row.target_id)
        if (not friend or friend.state not in ("stopped", "friend") or row.request != friend.request
                or not mail_friends.stands(conn, asdict(self.binding), friend, letter.to_bot.partition("@")[0])):  # He has taken that one out since.
            return None
        if directory:
            mail_friends.observed(conn, self.binding, directory, friend, mail._now())
        elif friend.state == "stopped":
            return ()  # Changed since prepare; distinct from a revoked grant or writing name.
        return friend.seal_key, friend.sign_key, friend.key_id

    def _stops(self, conn: Connection, row, letter, directory: Peer) -> str | None:
        """Why a letter that has not left may not go to that entry of the directory now. Before anything is sealed for it; `attempting` asks once more."""
        if not row.receipt or not row.request:
            return "failed"  # Rows queued by an earlier build are local history, never v2 submissions.
        if row.target_id != directory.instance_id:
            return "address_changed"  # Retry lookup is by immutable instance ID, never by label.
        if not letter:
            return "missing_letter"
        if directory.instance_id != letter.peer_instance_id:
            return "address_changed"
        if blocked(conn, self.binding, directory.instance_id):
            return mail_holds.BLOCKED
        if self._shut(conn, directory.instance_id, letter.to_bot):
            return "contact_blocked"
        pair = self._sending_pair(conn, row, letter, directory)
        if pair is None:
            return "withdrawn"
        return "key_changed" if directory.keys() != pair or not (row.stranger or self._follow(conn, directory)) else None

    def _leaving(self, conn: Connection, letter_id: str, directory: Peer, state: str):
        """The receipt and the letter, if it is in that state and may go. Else it has ended, or it never was in it."""
        row = conn.execute(select(outbox).filter_by(**asdict(self.binding), letter_id=letter_id, state=state)).first()
        if not row:
            return None, None
        validate_peer(directory, self.binding, self.local_label)
        letter = conn.execute(select(letters).where(letters.c.id == row.row_id)).first()
        if reason := self._stops(conn, row, letter, directory):
            mail.outbox_end(conn, outbox.c.letter_id == letter_id, reason)
            return None, None
        return row, letter

    def may_go_up(self, letter_id: str, directory: Peer) -> bool:
        """What is asked of a letter before it goes is asked before its files go."""
        with self.store._connection(write=True) as conn:
            return self._leaving(conn, letter_id, directory, mail_goes_up.STATE)[0] is not None

    def prepare(self, letter_id: str, directory: Peer) -> bytes | Sealed | None:
        """Recheck continuity on every attempt, including retries. None means do not send."""
        with self.store._connection(write=True) as conn:
            row, letter = self._leaving(conn, letter_id, directory, "waiting")
            if not row:
                return None
            target = outbox.c.letter_id == letter_id
            reusable = row.sealed and row.sealed_at and row.sealed_for == directory.key_id
            # Not yet sealed for the other road: whatever became of the first try, it is the same letter under the same number, and arrives once.
            if row.attempted_at and not reusable and not (row.stranger and row.sealed is None):
                # Older queues may have recorded departure without retaining the
                # envelope. Never reconstruct one that could have been sent.
                mail.outbox_end(conn, target, "not_confirmed")
                return None
            if reusable:
                return Sealed(row.sealed)
            name = letter.from_addr.partition("@")[0]
            # A relay may accept a send whose response is lost. A reply can
            # arrive before finish(), so install the mapping before the attempt.
            scope = stranger_scope(directory) if row.stranger and not self._contact(conn, row.target_id, letter.to_bot) else directory.instance_id
            conn.execute(insert(refs).values(**_ref_scope(self.binding, scope),
                         row_id=row.row_id, wire_id=letter.message_id).on_conflict_do_nothing())
            return build_content(Content(
                name, letter.to_bot.partition("@")[0], letter.subject, letter.date, letter.hops,
                letter.message_id, row.wire_parent, row.wire_thread, letter.body, self.local_label, row.request,
                None if row.stranger else row.receipt, type="stranger" if row.stranger else "letter",
            ))

    def save_seal(self, letter_id: str, peer: Peer, sealed: bytes) -> bool:
        """Remember even a pre-connect failure. Sealing itself never holds a writer."""
        with self.store._connection(write=True) as conn:
            c = outbox.c
            save = outbox.update().filter_by(**asdict(self.binding), letter_id=letter_id, target_id=peer.instance_id, state="waiting")
            save = save.where(c.attempted_at.is_(None) | c.stranger.is_(True) & c.sealed.is_(None), c.sealed_for.is_(None) | (c.sealed_for != peer.key_id))
            return bool(conn.execute(save.values(sealed=sealed, sealed_for=peer.key_id,
                                                 sealed_at=mail._now().isoformat())).rowcount)

    def _contact(self, conn: Connection, instance: str, address: str) -> bool:
        friend = self._friend(conn, instance)
        return bool(friend and friend.state in ("friend", "stopped") and mail_friends.stands(conn, asdict(self.binding), friend, address.partition("@")[0]))

    def other_road(self, letter_id: str) -> bool:
        """He stands in Contacts here, and we do not in his: avibe.bot has no door for us there. The very same letter goes on as a stranger's. When he
        takes us in as well, the next one goes the first way again, for each begins there."""
        with self.store._connection(write=True) as conn:
            row = conn.execute(select(outbox.c.target_id, letters.c.to_bot).join(letters, letters.c.id == outbox.c.row_id).where(
                outbox.c.letter_id == letter_id, outbox.c.state == "waiting", outbox.c.stranger.is_(None), *(outbox.c[k] == v for k, v in asdict(self.binding).items()))).first()
            if not row or not mail_names.strangers_released(conn) or not self._contact(conn, row.target_id, row.to_bot):
                return False
            conn.execute(outbox.update().filter_by(letter_id=letter_id).values(stranger=True, request=letter_id, sealed=None, sealed_for=None, sealed_at=None))
            return True

    def attempting(self, letter_id: str, sealed: bytes, *, waiting_since: str | None = None,
                   peer: Peer | None = None) -> Dispatch | None:
        """Reserve uncertainty under the writer at the last boundary before sending."""
        with self.store._connection(write=True, durable=True) as conn:
            scope = asdict(self.binding)
            row = conn.execute(select(outbox).filter_by(
                **scope, letter_id=letter_id, state="waiting")).first()
            now = mail._now()
            if (not row or (waiting_since is not None and waiting_since != row.waiting_since)
                    or now >= retry_deadline(row.queued_at, row.waiting_since)):
                return None
            target = outbox.c.letter_id == letter_id
            if not row.receipt or not row.request:
                mail.outbox_end(conn, target, "failed")
                return None
            letter = conn.execute(select(letters.c.from_addr, letters.c.from_bot, letters.c.to_bot).filter_by(id=row.row_id)).first()
            if self._shut(conn, row.target_id, letter.to_bot if letter else ""):  # His no is newer than his yes.
                mail.outbox_end(conn, target, "contact_blocked")
                return None
            peer = peer or Peer(**json.loads(row.peer_json))
            if not letter or row.target_id != peer.instance_id:
                mail.outbox_end(conn, target, "missing_letter" if not letter else "address_changed")
                return None
            pair = self._sending_pair(conn, row, letter)
            if peer.keys() != pair:
                mail.outbox_end(conn, target, "withdrawn" if pair is None else "key_changed")
                return None
            if not sealed or row.sealed != sealed or row.sealed_for != peer.key_id or not row.sealed_at:
                return None
            note = dict(**scope, kind="note", entry_id=letter_id)
            prior = conn.scalar(select(limits.c.expires_at).filter_by(**note))
            stamp = now.isoformat()
            if row.attempted_at is None:
                conn.execute(outbox.update().filter_by(letter_id=letter_id).values(attempted_at=stamp))
            # Keep the first uncertain attempt, but renew the note deadline on
            # each dispatch. A crash after this point cannot exclude acceptance.
            expiry = (now + timedelta(days=21)).isoformat()
            conn.execute(insert(limits).values(**note, expires_at=expiry).on_conflict_do_update(set_={"expires_at": expiry}))
            return Dispatch(stamp, row.attempted_at, prior)

    def declined(self, letter_id: str, dispatch: Dispatch) -> None:
        """Undo this dispatch alone after a definitive refusal. Never resurrect a blocked send."""
        # Rollback is not a new admission. A stop or switch change cannot make
        # the refusal uncertain. The first write matches this binding and try;
        # a reset which already retired the reservation leaves nothing to undo.
        with self.store.engine.begin() as conn:
            reserve_write_lock(conn)
            if not mail_names.letters_released(conn):
                return
            scope = asdict(self.binding)
            note = dict(**scope, kind="note", entry_id=letter_id)
            expiry = (datetime.fromisoformat(dispatch.stamp) + timedelta(days=21)).isoformat()
            if not conn.execute(limits.delete().filter_by(**note, expires_at=expiry)).rowcount:
                return
            if dispatch.previous_expiry:
                conn.execute(limits.insert().values(**note, expires_at=dispatch.previous_expiry))
            if dispatch.previous is None:
                attempt = dict(**scope, letter_id=letter_id, attempted_at=dispatch.stamp)
                target = conn.scalar(select(outbox.c.target_id).filter_by(**attempt, reason="not_confirmed"))
                conn.execute(outbox.update().filter_by(**attempt).values(attempted_at=None))
                if target:
                    ended = mail_holds.BLOCKED if blocked(conn, self.binding, target) else "withdrawn"
                    mail.outbox_end(conn, outbox.c.letter_id == letter_id, ended)

    def expire_waiting(self, letter_id: str | None = None) -> None:
        """Renew only certainly local mail, once per elapsed day. Never extend its original lifetime."""
        c = outbox.c
        now = mail._now()
        final = (now - _SEND_WINDOW).isoformat()
        # Filter before limiting: younger retries must not hide older work during an outage.
        due = select(c.letter_id).filter_by(**asdict(self.binding), state="waiting").where(
            (c.waiting_since <= (now - _RETRY_WINDOW).isoformat()) | (c.queued_at <= final))
        if letter_id is not None:
            due = due.where(c.letter_id == letter_id)
        with self.store._connection() as conn:
            if not conn.scalar(due.limit(1)):
                return
        with self.store._connection(write=True) as conn:
            ids = conn.scalars(due.limit(20)).all()
            if not ids:
                return
            page = c.letter_id.in_(ids)
            mail.outbox_end(conn, page & ((c.queued_at <= final) | c.attempted_at.is_not(None)), "given_up")
            conn.execute(outbox.update().where(page, c.state == "waiting").values(
                waiting_since=now.isoformat(), sealed=None, sealed_for=None, sealed_at=None))

    def _keep_collecting(self, conn: Connection, letter_id: str, until: datetime) -> None:
        # Once the row leaves the accepted index, this protects it from purge
        # and keeps polling for receipts from other copies of the same letter.
        conn.execute(insert(limits).values(**asdict(self.binding), kind="note", entry_id=letter_id,
                     expires_at=until.isoformat()).on_conflict_do_nothing())

    def _files_lie(self, conn: Connection, target) -> None:
        """The letter is settled, but whether its files are fetched shows only after their seven days. Until then somebody has to go on asking."""
        c = outbox.c
        for letter_id, left in conn.execute(select(c.letter_id, func.coalesce(c.accepted_at, c.attempted_at)).filter_by(
                **asdict(self.binding)).join(letters, letters.c.id == c.row_id).where(target, letters.c.enclosed.is_not(None), c.stranger.is_not(True))).all():
            if left:
                self._keep_collecting(conn, letter_id, datetime.fromisoformat(left) + timedelta(days=8))

    def unfetched(self, letter_id: str, ns: tuple[int, ...]) -> None:
        """Its partner hears once which files nobody has said to have. Nothing ever says that somebody did. Of a letter that was not delivered it has
        heard already: avibe.bot keeps those files their seven days all the same."""
        with self.store._connection(write=True, durable=True) as conn:
            row = conn.execute(select(letters.c.id, letters.c.enclosed, outbox.c.state, outbox.c.reason).join(outbox, outbox.c.row_id == letters.c.id).where(
                outbox.c.letter_id == letter_id, *(outbox.c[key] == value for key, value in asdict(self.binding).items()))).first()
            facts = json.loads(row.enclosed or "{}") if row else {}
            ns = [n for n in ns if n < len(facts.get("files", ()))]
            if not ns or "unfetched" in facts or row.state == "failed" and row.reason not in mail.UNCERTAIN:
                return
            conn.execute(letters.update().where(letters.c.id == row.id).values(enclosed=json.dumps(facts | dict(unfetched=ns), ensure_ascii=False)))
            mail_failures.reconcile(conn, select(letters.c.from_bot, letters.c.id, letters.c.date).where(letters.c.id == row.id), failed_at=mail._now().isoformat())

    def _news_deadline(self, conn: Connection, letter_id: str, row) -> datetime | None:
        if not (row.accepted_at or row.attempted_at):
            return None
        if row.state != "accepted":
            # An unanswered retry moves the deadline, not the first attempt stamp.
            expiry = conn.scalar(select(limits.c.expires_at).filter_by(
                **asdict(self.binding), kind="note", entry_id=letter_id))
            if expiry:
                return datetime.fromisoformat(expiry)
        return datetime.fromisoformat(row.accepted_at) + timedelta(days=21) if row.accepted_at else None

    def unconfirmed_at(self, after: str, page: int = 256) -> tuple[list[str], str]:
        """The Avibes that have not said yet that they have a letter of ours, for one page of such letters, and where the next page begins. One of a minute ago
        is no reason to ask, and after fourteen days it is closed anyway. A page begins with the moment in which the last one ended, or two of one moment could
        part there and one never be read. Of a stranger's nothing more is ever told: looked at here, for no index knows it."""
        c, now = outbox.c, mail._now()
        rows = select(c.target_id, c.stranger, c.accepted_at).filter_by(**asdict(self.binding), state="accepted").where(
            c.accepted_at >= max(after, (now - timedelta(days=14)).isoformat()), c.accepted_at <= (now - timedelta(minutes=10)).isoformat()).order_by(c.accepted_at).limit(page)
        with self.store._connection() as conn:
            found = conn.execute(rows).all()
        return sorted({row.target_id for row in found if row.target_id and not row.stranger}), found[-1].accepted_at if len(found) == page else ""

    def addressee_gone(self, instance_id: str) -> None:
        """Its Avibe is deleted at avibe.bot, and with it what waited there, and the word that something had been taken: no confirmation can come any more."""
        c = outbox.c
        with self.store._connection() as conn:
            ids = conn.scalars(select(c.letter_id).filter_by(**asdict(self.binding), state="accepted", stranger=None, target_id=instance_id)).all()
        for letter_id in ids:
            self.finish(letter_id, reason="avibe_gone")

    def expire_acceptances(self) -> None:
        """An empty relay queue does not establish delivery. Leave a week for late news."""
        c = outbox.c
        scope = asdict(self.binding)
        now = mail._now()
        due = select(c.letter_id, c.row_id, c.accepted_at).filter_by(**scope, state="accepted", stranger=None).where(
            c.accepted_at <= (now - timedelta(days=14)).isoformat()).order_by(c.accepted_at).limit(64)
        with self.store._connection() as conn:
            if not conn.execute(due.limit(1)).first():
                return
        with self.store._connection(write=True) as conn:
            rows = conn.execute(due).all()
            if not rows:
                return
            ends = {}
            for row in rows:
                until = datetime.fromisoformat(row.accepted_at) + timedelta(days=21)
                ends[row.row_id] = (until - timedelta(days=7)).isoformat()
                if until > now:
                    self._keep_collecting(conn, row.letter_id, until)
            mail.outbox_end(conn, c.letter_id.in_([r.letter_id for r in rows]), "expired", ends=ends)

    def confirm(self, letter_id: str, receipt: str) -> None:
        """Only the exact return value of a departed letter can settle it positively."""
        if len(receipt) != 43 or not receipt.isascii():
            return
        with self.store._connection(write=True, durable=True) as conn:
            scope = asdict(self.binding)
            c = outbox.c
            row = conn.execute(select(c.receipt, c.state, c.accepted_at, c.attempted_at).filter_by(
                **scope, letter_id=letter_id)).first()
            if not row or row.state == "taken" or not row.receipt or not secrets.compare_digest(row.receipt, receipt):
                return
            until = self._news_deadline(conn, letter_id, row)
            if not until or mail._now() >= until:
                return
            conn.execute(limits.delete().filter_by(**scope, kind="note", entry_id=letter_id))
            self._files_lie(conn, c.letter_id == letter_id)
            mail.outbox_end(conn, c.letter_id == letter_id, None, taken=True, attempted_at=None)

    def finish(self, letter_id: str, *, reason: str | None = None) -> None:
        """Relay acceptance, or a terminal failure (including a later failure note)."""
        c = outbox.c
        with self.store._connection(write=True, durable=reason in mail.RELAY_NOTES) as conn:
            row = conn.execute(select(c.state, c.reason, c.row_id, c.accepted_at, c.attempted_at).filter_by(
                **asdict(self.binding), letter_id=letter_id)).first()
            if not row:
                return
            allowed = ("waiting", "held", "accepted") if reason else ("waiting",)
            if row.state not in allowed:
                # A definitive note can still arrive after local abandonment.
                # A block cannot recall a send already in flight.
                note = row.reason in ("not_confirmed", "expired") and reason in mail.RELAY_NOTES and reason != row.reason
                acceptance = (not reason and row.reason in (mail_holds.BLOCKED, "not_confirmed") and conn.scalar(
                    select(refs.c.row_id).filter_by(row_id=row.row_id)))
                if not (note or acceptance):
                    return
            if not conn.scalar(select(letters.c.id).where(letters.c.id == row.row_id)):
                reason = "missing_letter"
            outcome = {}
            if not reason:
                conn.execute(limits.delete().filter_by(**asdict(self.binding), kind="note", entry_id=letter_id))
                outcome.update(accepted_at=mail._now().isoformat(), attempted_at=None)
            elif reason in mail.RELAY_NOTES and (row.accepted_at or row.attempted_at):
                until = self._news_deadline(conn, letter_id, row)
                if not until or mail._now() >= until:
                    return
                if row.state == "accepted":
                    self._keep_collecting(conn, letter_id, until)
                outcome.update(accepted_at=row.accepted_at or row.attempted_at, attempted_at=None)
            mail.outbox_end(conn, c.letter_id == letter_id, reason, **outcome)
