"""Synchronous, service-only peer mail. No network or key custody here.

The caller fences these operations with live pairing admission. For every pull,
validate the addressed slot, lease, opened sender facts and a fresh directory
answer before calling receive. Directory unavailable is NOT a negative answer.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy import case, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import mail, mail_checks, mail_failures, mail_holds
from core.inbox_events import bus
from core.mail import Address, Envelope, MailError, MailStore, Outgoing
from core.mail_content import Content, build_content, parse_content
from core.mail_pins import Binding, Peer, blocked, check_pin, remember_local, validate_peer
from core.ulid import ulid
from storage.models import (
    mail_changes as changes, mail_decisions as decisions, mail_held as held, mail_letters as letters, mail_open_limits as limits,
    mail_outbox as outbox, mail_peer_refs as refs,
)

PEER_HOURLY = 30
PEER_DAILY = 200
OPENS_PER_MINUTE = 60


@dataclass(frozen=True)
class Opened:
    recipient_key_id: str
    letter_id: str
    kind: Literal[1, 2]
    sender_id: str
    sender_seal_key: str | None
    sender_sign_key: str
    sender_key_id: str


@dataclass(frozen=True)
class Decision:
    """Only reason crosses the service boundary. Both stored and held mean ACK."""

    action: Literal["stored", "held", "dropped", "discarded", "refused"]
    reason: Literal["unreadable", "unverified_sender", "no_such_bot"] | None = None
    row_id: str | None = None
    # A post-commit notice hint for new mail only. Never replay content or read state.
    arrival: Envelope | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Wait:
    """No disposition. Defer the relay row until this deadline, without another open."""

    retry_at: datetime


@dataclass(frozen=True)
class Dispatch:
    stamp: str
    previous: str | None
    previous_expiry: str | None


@dataclass(frozen=True)
class Queued:
    letter_id: str
    envelope: Envelope
    state: Literal["waiting", "held"]


def _ref_scope(binding: Binding, peer_id: str) -> dict[str, str]:
    return {**asdict(binding), "peer_instance_id": peer_id}


def _reference(conn: Connection, scope: dict[str, str], wire_id: str | None):
    if wire_id is None:
        return None
    # A peer can repeat its Message-ID or even copy ours. Ambiguous IDs never join.
    rows = conn.execute(select(letters.c.message_id, letters.c.thread_id).join_from(
        refs, letters, letters.c.id == refs.c.row_id,
    ).where(refs.c.wire_id == wire_id, *(refs.c[key] == val for key, val in scope.items())).limit(2)).all()
    return rows[0] if len(rows) == 1 else None


def _arrival_limit(conn: Connection, binding: Binding, peer: Peer, now: datetime) -> Wait | None:
    # Count only verified arrivals. The index range excludes unverified
    # senders (NULL), regardless of how often a peer's identity was claimed.
    date = decisions.c.charged_at
    sent = select(date).filter_by(**asdict(binding), sender_id=peer.instance_id, sender_key_id=peer.key_id)
    retry = now
    for window, cap in ((timedelta(hours=1), PEER_HOURLY), (timedelta(days=1), PEER_DAILY)):
        oldest = conn.scalar(sent.where(date > (now - window).isoformat(), date <= now.isoformat())
                             .order_by(date.desc()).limit(1).offset(cap - 1))
        if oldest:
            retry = max(retry, datetime.fromisoformat(oldest) + window)
    return Wait(retry) if retry > now else None


class PeerMailStore:
    def __init__(self, store: MailStore, binding: Binding, local_label: str):
        self.store = store
        self.binding = binding
        self.local_label = local_label

    def remember_address(self) -> None:
        """On fenced activation and rename, including after reset by a pre-exchange binary."""
        with self.store._connection(write=True) as conn:
            c = outbox.c
            other = (c.backend_origin != self.binding.backend_origin) | (c.local_instance_id != self.binding.local_instance_id)
            mail.outbox_end(conn, c.state.in_(("held", "waiting")) & other, "pairing_reset",
                            backend_origin=None, local_instance_id=None, peer_json=None, target_id=None,
                            wire_parent=None, wire_thread=None)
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

    def reserve_open(self, relay_row_id: str) -> Wait | None:
        """Before every helper call, even for malformed rows. No refund on failure."""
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
            if wait := self._open_budget(conn, now):
                return wait
            conn.execute(limits.insert().values(**scope, kind="open", entry_id=str(uuid4()),
                                                expires_at=(now + timedelta(minutes=1)).isoformat()))
            return None

    def reject_unreadable(self, *, recipient_key_id: str, relay_row_id: str) -> Decision:
        """No proven sender: kind zero is a separate, relay-row-only namespace."""
        with self.store._connection(write=True) as conn:
            now = mail._now()
            conn.execute(insert(decisions).values(**asdict(self.binding), recipient_key_id=recipient_key_id,
                sender_id="", sender_key_id="", kind=0, letter_id=relay_row_id, action="refused", reason="unreadable",
                rejected_at=now.isoformat(),
            ).on_conflict_do_nothing())
            return Decision("refused", "unreadable")

    def receive(self, opened: Opened, content: bytes, *, relay_row_id: str, sealed: bytes,
                directory: Peer | None) -> Decision | Wait:
        """Commit a repeatable result before any relay disposition. None means no_mailbox."""
        if directory is not None:
            validate_peer(directory, self.binding, self.local_label)
        identity = dict(backend_origin=self.binding.backend_origin, recipient_key_id=opened.recipient_key_id,
                        kind=opened.kind, sender_id=opened.sender_id, letter_id=opened.letter_id)
        with self.store._connection(write=True) as conn:
            prior = conn.execute(select(decisions).filter_by(**identity)).first()
            if prior:
                return Decision(prior.action, prior.reason, prior.row_id)
            now = mail._now()
            keys = (opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id)
            if (opened.kind != 1 or directory is None or directory.instance_id != opened.sender_id
                    or opened.sender_id == self.binding.local_instance_id or directory.keys() != keys):
                result = Decision("refused", "unverified_sender")
                charged_at = None
            elif wait := _arrival_limit(conn, self.binding, directory, now):
                until = wait.retry_at.isoformat()
                conn.execute(insert(limits).values(**asdict(self.binding), kind="wait", entry_id=relay_row_id,
                             expires_at=until).on_conflict_do_update(set_={"expires_at": until}, where=limits.c.expires_at < until))
                return wait
            else:
                result = self._admit(conn, opened, directory, content, sealed, now)
                charged_at = now.isoformat()
            conn.execute(decisions.insert().values(**identity, sender_key_id=opened.sender_key_id,
                         action=result.action, reason=result.reason,
                         row_id=result.row_id, local_instance_id=self.binding.local_instance_id, charged_at=charged_at,
                         rejected_at=now.isoformat() if result.action == "refused" else None))
        if result.action in ("held", "dropped"):
            bus.publish(mail_checks.UPDATED, {})
        return result

    def _admit(self, conn: Connection, opened: Opened, peer: Peer, content: bytes, sealed: bytes, now: datetime) -> Decision:
        try:
            value = parse_content(content)
        except (ValueError, RecursionError):
            return Decision("refused", "unreadable")
        if not mail._recipient_enabled(conn, value.to_bot):
            return Decision("refused", "no_such_bot")
        if change := check_pin(conn, self.binding, self.local_label, peer):
            kept = mail_holds.keep(conn, change, opened.recipient_key_id, opened.letter_id, sealed, now)
            return Decision("held" if kept else "dropped")
        mail_holds.mark_ready(conn, self.binding, peer, now)
        return self._store(conn, peer, value, now)

    def _store(self, conn: Connection, peer: Peer, value: Content, now: datetime) -> Decision:
        scope = _ref_scope(self.binding, peer.instance_id)
        parent = _reference(conn, scope, value.in_reply_to)
        thread = parent or _reference(conn, scope, value.thread_id)
        uid = ulid(now)
        message_id = f"{uid}@{self.local_label}.avibe.email"
        envelope = Envelope(
            id=uid, message_id=message_id, in_reply_to=parent.message_id if parent else None,
            thread_id=thread.thread_id if thread else message_id, route="incoming", verified="peer",
            from_addr=str(Address(value.from_bot, peer.label)), to_addr=str(Address(value.to_bot, self.local_label)),
            from_bot=f"{value.from_bot}@{peer.instance_id}", to_bot=value.to_bot, subject=value.subject,
            date=now.isoformat(), created_at=now.isoformat(), hops=value.hops, size_bytes=len(value.body.encode()),
        )
        empty = not mail._has_unread(conn, value.to_bot)
        conn.execute(letters.insert().values(**asdict(envelope), body=value.body, peer_instance_id=peer.instance_id,
                                            peer_message_id=value.message_id, claimed_date=value.date))
        conn.execute(refs.insert().values(**scope, row_id=uid, wire_id=value.message_id))
        mail._arm_notice(conn, value.to_bot, envelope.date, empty_before=empty)
        return Decision("stored", row_id=uid, arrival=replace(envelope, from_bot=value.from_bot))

    def expire_holds(self) -> int:
        """Periodic upkeep. Only refusals expire; all admissions protect against replay for the key's life."""
        with self.store._connection(write=True) as conn:
            now = mail._now()
            conn.execute(limits.delete().filter_by(**asdict(self.binding), kind="note").where(
                limits.c.expires_at <= now.isoformat()))
            # The relay stops offering after 14 days. Only refused rows have a
            # rejection timestamp, including unauthenticated relay rows (kind 0).
            conn.execute(decisions.delete().filter_by(**asdict(self.binding)).where(
                decisions.c.kind.in_((0, 1, 2)), decisions.c.rejected_at <= (now - timedelta(days=21)).isoformat()))
            return mail_holds.expire(conn, self.binding, now)

    def has_held(self, recipient_key_id: str) -> bool:
        """Call under the slot replacement fence before replacing a receive key."""
        with self.store._connection(write=True) as conn:
            mail_holds.expire(conn, self.binding, mail._now())
            return bool(conn.scalar(select(held.c.letter_id).filter_by(**asdict(self.binding),
                                     recipient_key_id=recipient_key_id).limit(1)))

    def ready_holds(self, sender_id: str | None = None, *, recipient: str | None = None) -> list[mail_holds.Hold]:
        with self.store._connection() as conn:
            return mail_holds.ready(conn, self.binding, sender_id, recipient=recipient)

    def _end_hold(self, conn: Connection, hold: mail_holds.Hold, result: Decision) -> None:
        conn.execute(held.delete().filter_by(sequence=hold.sequence))
        conn.execute(decisions.update().filter_by(**asdict(self.binding), recipient_key_id=hold.recipient_key_id,
                     sender_id=hold.sender.instance_id, letter_id=hold.letter_id, kind=1).values(
            action=result.action, row_id=result.row_id))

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
                value = parse_content(content)
            except (ValueError, RecursionError):
                value = None
            result = Decision("discarded")
            if value and mail._recipient_enabled(conn, value.to_bot):
                result = self._store(conn, hold.sender, value, mail._now())
            self._end_hold(conn, hold, result)
            return result

    def preflight(self, session_id: str, address: Address | None, subject: str, body: str,
                  *, reply_to: str | None = None) -> tuple[Address, str | None]:
        """Return the requested address and, for a reply, the immutable author instance.

        The old address is a display fallback only. The writer transaction
        independently rechecks the parent, its binding and its recipient.
        """
        with self.store._connection() as conn:
            author = None
            if reply_to is not None:
                sender = mail._sender(conn, session_id)
                parent = conn.execute(select(letters.c.peer_instance_id, letters.c.from_addr).filter_by(
                    id=reply_to, route="incoming", to_bot=sender)).first()
                if not parent or not parent.peer_instance_id:
                    raise LookupError(reply_to)
                author = parent.peer_instance_id
                if address is None:
                    bot, _, domain = parent.from_addr.partition("@")
                    address = Address(bot, domain.removesuffix(mail._SUFFIX))
            if address is None:
                raise MailError("not_found")
            self._draft(conn, session_id, address, subject, body, reply_to, author)
            if not author or not self._needs_reminder(conn, author):
                return address, author
        self._refused(session_id, author)

    def _needs_reminder(self, conn: Connection, target_id: str) -> bool:
        row = conn.execute(select(changes.c.reminded_at).filter_by(
            **asdict(self.binding), instance_id=target_id, state=mail_holds.BLOCKED)).first()
        if not row:
            return False
        if row.reminded_at and row.reminded_at > (mail._now() - timedelta(hours=1)).isoformat():
            raise MailError(mail_holds.BLOCKED)
        return True

    def _refused(self, session_id: str, target_id: str) -> None:
        # Never roll back the reminder by raising inside the transaction. A racing
        # undo may already have removed this block, in which case there is no move.
        with self.store._connection(write=True) as conn:
            now = mail._now()
            last = changes.c.reminded_at
            moved = conn.execute(changes.update().filter_by(
                **asdict(self.binding), instance_id=target_id, state=mail_holds.BLOCKED,
            ).where(last.is_(None) | (last <= (now - timedelta(hours=1)).isoformat())).values(
                bot_handle=mail._sender(conn, session_id), placed_at=now.isoformat(), reminded_at=now.isoformat()))
        if moved.rowcount:
            bus.publish(mail_checks.UPDATED, {})
        raise MailError(mail_holds.BLOCKED)

    def _draft(self, conn: Connection, session_id: str, target: Address, subject: str, body: str,
               reply_to: str | None, instance_id: str | None) -> tuple[Envelope, str, str | None, str | None]:
        sender = mail._sender(conn, session_id)
        to_bot = target.bot
        if instance_id is None and target.label in ("local", self.local_label):
            raise MailError("not_this_instance")
        # An authenticated reply already knows its peer. A label alone never
        # supplies an immutable identity before lookup.
        scope = _ref_scope(self.binding, instance_id) if instance_id else asdict(self.binding)
        exchanged = select(refs.c.row_id).filter_by(**scope).where(refs.c.row_id == letters.c.id).exists()
        now = mail._now()
        hops = mail._inherited_hops(conn, session_id, now, peer_match=exchanged if instance_id else None)
        uid = ulid(now)
        message_id = f"{uid}@{self.local_label}.avibe.email"
        parent_id = wire_parent = None
        thread_id = wire_thread = message_id
        if reply_to is not None:
            parent = conn.execute(select(
                letters.c.hops, letters.c.message_id, letters.c.peer_message_id, letters.c.thread_id,
            ).where(
                exchanged, letters.c.id == reply_to, letters.c.route == "incoming", letters.c.to_bot == sender,
            )).first()
            if parent is None:
                raise LookupError(reply_to)
            hops = max(hops, parent.hops + 1)
            parent_id, wire_parent = parent.message_id, parent.peer_message_id
            thread_id = parent.thread_id
            root = select(letters.c.id).where(letters.c.message_id == thread_id).scalar_subquery()
            wire_thread = conn.scalar(select(refs.c.wire_id).filter_by(**scope).where(refs.c.row_id == root))
        if hops > mail.MAX_HOPS:
            raise MailError("hop_limit", hops=hops)
        qualified = f"{to_bot}@{instance_id}" if instance_id else ""
        queued_here = select(outbox.c.row_id).filter_by(**asdict(self.binding)).where(outbox.c.row_id == letters.c.id)
        mail._check_rates(conn, sender, qualified, now, peer_match=queued_here.exists())
        try:
            Content(sender, to_bot, subject, now.isoformat(), hops, message_id, wire_parent, wire_thread, body)
        except ValueError:
            raise MailError("too_large") from None
        envelope = Envelope(
            id=uid, message_id=message_id, in_reply_to=parent_id, thread_id=thread_id, hops=hops,
            route="outgoing", from_addr=str(Address(sender, self.local_label)), to_addr=str(target),
            from_bot=sender, to_bot=to_bot, subject=subject, date=now.isoformat(), created_at=now.isoformat(),
            size_bytes=len(body.encode()),
        )
        return envelope, qualified, wire_parent, wire_thread

    def queue(self, session_id: str, peer: Peer, to_bot: str, subject: str, body: str,
              *, reply_to: str | None = None) -> Queued:
        """Queue against a fresh, validated directory result. This is not the CLI send path."""
        with self.store._connection() as conn:
            validate_peer(peer, self.binding, self.local_label)
            remind = self._needs_reminder(conn, peer.instance_id)
        if remind:
            self._refused(session_id, peer.instance_id)
        try:
            queued = self._queue(session_id, peer, to_bot, subject, body, reply_to=reply_to)
        except MailError as exc:
            if exc.code == mail_holds.BLOCKED:
                self._refused(session_id, peer.instance_id)
            raise
        if queued.state == "held":
            bus.publish(mail_checks.UPDATED, {})
        return queued

    def _queue(self, session_id: str, peer: Peer, to_bot: str, subject: str, body: str,
               *, reply_to: str | None) -> Queued:
        with self.store._connection(write=True) as conn:
            validate_peer(peer, self.binding, self.local_label)
            if blocked(conn, self.binding, peer.instance_id):
                raise MailError(mail_holds.BLOCKED)
            envelope, qualified, wire_parent, wire_thread = self._draft(
                conn, session_id, Address(to_bot, peer.label), subject, body, reply_to, peer.instance_id,
            )
            uid = envelope.id
            # Freeze wire references so purging the parent cannot change a retry.
            change = check_pin(conn, self.binding, self.local_label, peer, sender=envelope.from_bot)
            state = "held" if change else "waiting"
            status = Outgoing(state, None, envelope.date, uid, waiting_since=envelope.date)
            view = mail.OutgoingEnvelope(**asdict(envelope), outgoing=status)
            queued = Queued(str(uuid4()), view, state)
            conn.execute(letters.insert().values(asdict(envelope) | dict(
                body=body, to_bot=qualified, peer_instance_id=peer.instance_id,
            )))
            conn.execute(outbox.insert().values(
                **asdict(self.binding), letter_id=queued.letter_id, row_id=uid, state=queued.state,
                target_id=peer.instance_id, queued_at=envelope.date, waiting_since=envelope.date,
                peer_json=json.dumps(asdict(peer)),
                wire_parent=wire_parent, wire_thread=wire_thread,
            ))
            return queued

    def status(self, letter_id: str, *, session_id: str | None = None) -> Outgoing | None:
        """No Session means the trusted exchange service, not an anonymous Bot."""
        status, _ = self.receipt(letter_id, session_id=session_id)
        return status

    def receipt(self, letter_id: str, *, session_id: str | None, answering: bool = False) -> tuple[Outgoing | None, str | None]:
        """Only a direct command result acknowledges a failure, never a service read."""
        observed = []
        with self.store._connection() as conn:
            if answering and session_id is not None and not conn.connection.driver_connection.in_transaction:
                # SQLite's legacy mode doesn't start a transaction on SELECT.
                # Read the outcome and its notice in one snapshot.
                conn.exec_driver_sql("BEGIN")
            c = outbox.c
            query = select(c.state, c.reason, c.queued_at, c.row_id, c.waiting_since, c.attempted_at).where(
                c.letter_id == letter_id)
            if session_id is None:
                query = query.where(c.backend_origin.is_(None) | ((c.backend_origin == self.binding.backend_origin) &
                                    (c.local_instance_id == self.binding.local_instance_id)))
            else:
                sender = mail._sender(conn, session_id)
                query = query.add_columns(letters.c.to_addr).join(letters, letters.c.id == c.row_id).where(
                    letters.c.route == "outgoing", letters.c.from_bot == sender)
            row = conn.execute(query).first()
            if not row:
                return None, None
            if answering and session_id is not None and row.state == "failed":
                observed = mail_failures.seen(conn, sender, row.row_id)
        if observed:
            self.store.acknowledge_failures(sender, session_id, observed, listed=False)
        return (Outgoing(*row[:-1]), row.to_addr) if session_id is not None else (Outgoing(*row), None)

    def last_accepted(self) -> datetime | None:
        """Newest acceptance awaiting a possible failure note for this binding."""
        with self.store._connection() as conn:
            stamp = conn.scalar(select(outbox.c.accepted_at).filter_by(**asdict(self.binding), state="accepted")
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

    def pending(self, limit: int = 20) -> list[tuple[str, Peer]]:
        """The exchange resolves the peer by instance ID only, never by the cached label."""
        with self.store._connection() as conn:
            rows = conn.execute(select(outbox.c.letter_id, outbox.c.peer_json).filter_by(
                **asdict(self.binding), state="waiting").order_by(outbox.c.row_id).limit(max(0, limit)))
            return [(row.letter_id, Peer(**json.loads(row.peer_json))) for row in rows]

    def prepare(self, letter_id: str, directory: Peer) -> bytes | None:
        """Recheck continuity on every attempt, including retries. None means do not send."""
        with self.store._connection(write=True) as conn:
            row = conn.execute(select(outbox).filter_by(**asdict(self.binding), letter_id=letter_id, state="waiting")).first()
            if not row:
                return None
            validate_peer(directory, self.binding, self.local_label)
            target = outbox.c.letter_id == letter_id
            if row.target_id != directory.instance_id:
                # Retry lookup is by immutable instance ID, never by label.
                mail.outbox_end(conn, target, "address_changed")
                return None
            letter = conn.execute(select(letters).where(letters.c.id == row.row_id)).first()
            if not letter:
                mail.outbox_end(conn, target, "missing_letter")
                return None
            if directory.instance_id != letter.peer_instance_id:
                mail.outbox_end(conn, target, "address_changed")
                return None
            if blocked(conn, self.binding, directory.instance_id):
                mail.outbox_end(conn, target, mail_holds.BLOCKED)
                return None
            if check_pin(conn, self.binding, self.local_label, directory):
                conn.execute(outbox.update().where(target).values(state="held"))
            else:
                # A reply can arrive before finish(), so map before the attempt.
                conn.execute(insert(refs).values(**_ref_scope(self.binding, directory.instance_id),
                             row_id=row.row_id, wire_id=letter.message_id).on_conflict_do_nothing())
                return build_content(Content(
                    letter.from_bot, letter.to_bot.partition("@")[0], letter.subject, letter.date, letter.hops,
                    letter.message_id, row.wire_parent, row.wire_thread, letter.body,
                ))
        bus.publish(mail_checks.UPDATED, {})
        return None

    def attempting(self, letter_id: str, *, waiting_since: str | None = None) -> Dispatch | None:
        """Reserve uncertainty under the writer at the last boundary before sending."""
        with self.store._connection(write=True) as conn:
            scope = asdict(self.binding)
            row = conn.execute(select(outbox.c.waiting_since, outbox.c.attempted_at).filter_by(
                **scope, letter_id=letter_id, state="waiting")).first()
            now = mail._now()
            if (not row or (waiting_since is not None and waiting_since != row.waiting_since)
                    or now >= datetime.fromisoformat(row.waiting_since) + timedelta(hours=24)):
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
            scope = asdict(self.binding)
            note = dict(**scope, kind="note", entry_id=letter_id)
            expiry = (datetime.fromisoformat(dispatch.stamp) + timedelta(days=21)).isoformat()
            if not conn.execute(limits.delete().filter_by(**note, expires_at=expiry)).rowcount:
                return
            if dispatch.previous_expiry:
                conn.execute(limits.insert().values(**note, expires_at=dispatch.previous_expiry))
            if dispatch.previous is None:
                conn.execute(outbox.update().filter_by(**scope, letter_id=letter_id, attempted_at=dispatch.stamp).values(
                    attempted_at=None, reason=case((outbox.c.reason == "not_confirmed", mail_holds.BLOCKED),
                                                   else_=outbox.c.reason)))

    def finish(self, letter_id: str, *, reason: str | None = None) -> None:
        """Relay acceptance, or a terminal failure (including a later failure note)."""
        with self.store._connection(write=True) as conn:
            row = conn.execute(select(outbox).filter_by(**asdict(self.binding), letter_id=letter_id)).first()
            if not row:
                return
            allowed = ("waiting", "held", "accepted") if reason else ("waiting",)
            if row.state not in allowed:
                # A definitive note can still arrive after local abandonment.
                # A block cannot recall a send already in flight.
                note = row.reason == "not_confirmed" and reason in mail.RELAY_NOTES
                acceptance = (not reason and row.reason in (mail_holds.BLOCKED, "not_confirmed") and conn.scalar(
                    select(refs.c.row_id).filter_by(row_id=row.row_id)))
                if not (note or acceptance):
                    return
            if not conn.scalar(select(letters.c.id).where(letters.c.id == row.row_id)):
                reason = "missing_letter"
            outcome = {}
            if not reason or reason in mail.RELAY_NOTES:
                conn.execute(limits.delete().filter_by(**asdict(self.binding), kind="note", entry_id=letter_id))
                outcome["attempted_at"] = None  # The answer is now known.
            mail.outbox_end(conn, outbox.c.letter_id == letter_id, reason, **outcome,
                            accepted_at=row.accepted_at if reason else mail._now().isoformat())
