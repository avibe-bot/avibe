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

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import mail, mail_holds
from core.mail import Address, Envelope, MailError, MailStore, Outgoing
from core.mail_content import Content, build_content, parse_content
from core.mail_pins import Binding, Peer, blocked, check_pin, remember_local, snapshot, validate_peer
from core.ulid import ulid
from storage.models import (
    mail_decisions as decisions, mail_held as held, mail_letters as letters, mail_open_limits as limits,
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

    action: Literal["stored", "held", "dropped", "refused"]
    reason: Literal["unreadable", "unverified_sender", "no_such_bot"] | None = None
    row_id: str | None = None
    # A post-commit notice hint for new mail only. Never replay content or read state.
    arrival: Envelope | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Wait:
    """No disposition. Defer the relay row until this deadline, without another open."""

    retry_at: datetime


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
        """Record on activation and rename, even if no letter changes hands."""
        with self.store._connection(write=True) as conn:
            remember_local(conn, self.binding, self.local_label)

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
            if not blocked:
                blocked = conn.scalar(select(expiry).filter_by(**scope, kind="open")
                                      .order_by(expiry.desc()).limit(1).offset(OPENS_PER_MINUTE - 1))
            if blocked:
                return Wait(datetime.fromisoformat(blocked))
            conn.execute(limits.insert().values(**scope, kind="open", entry_id=str(uuid4()),
                                                expires_at=(now + timedelta(minutes=1)).isoformat()))
            return None

    def reject_unreadable(self, *, recipient_key_id: str, relay_row_id: str) -> Decision:
        """No proven sender: kind zero is a separate, relay-row-only namespace."""
        with self.store._connection(write=True) as conn:
            conn.execute(insert(decisions).values(**asdict(self.binding), recipient_key_id=recipient_key_id,
                sender_id="", sender_key_id="", kind=0, letter_id=relay_row_id, action="refused", reason="unreadable",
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
                         row_id=result.row_id, local_instance_id=self.binding.local_instance_id, charged_at=charged_at))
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
        with self.store._connection(write=True) as conn:
            return mail_holds.expire(conn, self.binding, mail._now())

    def has_held(self, recipient_key_id: str) -> bool:
        """Call under the slot replacement fence before replacing a receive key."""
        with self.store._connection(write=True) as conn:
            mail_holds.expire(conn, self.binding, mail._now())
            return bool(conn.scalar(select(held.c.letter_id).filter_by(**asdict(self.binding),
                                     recipient_key_id=recipient_key_id).limit(1)))

    def ready_holds(self, sender_id: str) -> list[mail_holds.Hold]:
        with self.store._connection() as conn:
            return mail_holds.ready(conn, self.binding, sender_id)

    def release(self, opened: Opened, content: bytes, *, sealed: bytes, directory: Peer) -> Decision | None:
        """After reopening an approved hold. No second relay disposition or budget charge."""
        validate_peer(directory, self.binding, self.local_label)
        if (opened.kind != 1 or opened.sender_id != directory.instance_id or
                (opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id) != directory.keys()):
            return None
        key = dict(**asdict(self.binding), recipient_key_id=opened.recipient_key_id, sender_id=opened.sender_id,
                   letter_id=opened.letter_id)
        with self.store._connection(write=True) as conn:
            row = conn.execute(select(held).filter_by(**key, state="ready")).first()
            if not row or row.sealed != sealed:
                return None
            value = parse_content(content)
            if not mail._recipient_enabled(conn, value.to_bot):
                return None
            change = snapshot(conn, self.binding, directory)
            if (blocked(conn, self.binding, directory) or change.moved or not change.previous or
                    change.previous.keys() != directory.keys()):
                return None
            result = self._store(conn, directory, value, mail._now())
            conn.execute(held.delete().filter_by(**key))
            conn.execute(decisions.update().filter_by(**key, kind=1).values(action="stored", row_id=result.row_id))
            return result

    def queue(self, session_id: str, peer: Peer, to_bot: str, subject: str, body: str,
              *, reply_to: str | None = None) -> Queued:
        """Queue against a fresh, validated directory result. This is not the CLI send path."""
        with self.store._connection(write=True) as conn:
            sender = mail._sender(conn, session_id)
            validate_peer(peer, self.binding, self.local_label)
            if blocked(conn, self.binding, peer):
                raise MailError(mail_holds.BLOCKED)
            target = Address(to_bot, peer.label)
            scope = _ref_scope(self.binding, peer.instance_id)
            exchanged = select(refs.c.row_id).filter_by(**scope).where(refs.c.row_id == letters.c.id).exists()
            now = mail._now()
            hops = mail._inherited_hops(conn, session_id, now, peer_match=exchanged)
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
            qualified = f"{to_bot}@{peer.instance_id}"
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
            # Freeze wire references so purging the parent cannot change a retry.
            change = check_pin(conn, self.binding, self.local_label, peer)
            state = "held" if change else "waiting"
            view = mail.OutgoingEnvelope(**asdict(envelope), outgoing=Outgoing(state, None, envelope.date, uid))
            queued = Queued(str(uuid4()), view, state)
            conn.execute(letters.insert().values(asdict(envelope) | dict(
                body=body, to_bot=qualified, peer_instance_id=peer.instance_id,
            )))
            conn.execute(outbox.insert().values(
                **asdict(self.binding), letter_id=queued.letter_id, row_id=uid, state=queued.state,
                target_id=peer.instance_id, target_label=peer.label, queued_at=envelope.date,
                peer_json=json.dumps(asdict(peer)), change_json=change.encode() if change else None,
                wire_parent=wire_parent, wire_thread=wire_thread,
            ))
            return queued

    def status(self, letter_id: str, *, session_id: str | None = None) -> Outgoing | None:
        """No Session means the trusted exchange service, not an anonymous Bot."""
        with self.store._connection() as conn:
            c = outbox.c
            query = select(c.state, c.reason, c.queued_at, c.row_id).where(
                c.letter_id == letter_id,
                (c.backend_origin.is_(None) | ((c.backend_origin == self.binding.backend_origin) &
                 (c.local_instance_id == self.binding.local_instance_id))),
            )
            if session_id is not None:
                sender = mail._sender(conn, session_id)
                query = query.join(letters, letters.c.id == c.row_id).where(letters.c.route == "outgoing",
                                                                          letters.c.from_bot == sender)
            row = conn.execute(query).first()
            return Outgoing(*row) if row else None

    def pending(self, limit: int = 20) -> list[tuple[str, Peer]]:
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
            expected = Peer(**json.loads(row.peer_json))
            if expected.instance_id != directory.instance_id and expected.label != directory.label:
                raise MailError("directory_unusable")
            update = outbox.update().where(outbox.c.letter_id == letter_id)
            letter = conn.execute(select(letters).where(letters.c.id == row.row_id)).first()
            if not letter:
                conn.execute(update.values(state="failed", reason="missing_letter"))
                return None
            if blocked(conn, self.binding, directory):
                conn.execute(update.values(state="failed", reason=mail_holds.BLOCKED))
                return None
            if change := check_pin(conn, self.binding, self.local_label, directory):
                conn.execute(update.values(state="held", target_id=directory.instance_id,
                                           target_label=directory.label, change_json=change.encode()))
                return None
            if directory.instance_id != letter.peer_instance_id:
                # Never silently retarget an earlier identity's thread or retry.
                conn.execute(update.values(state="failed", reason="address_changed"))
                return None
            # A relay may accept a send whose response is lost. A reply can
            # arrive before finish(), so install the mapping before the attempt.
            conn.execute(insert(refs).values(**_ref_scope(self.binding, directory.instance_id),
                         row_id=row.row_id, wire_id=letter.message_id).on_conflict_do_nothing())
            return build_content(Content(
                letter.from_bot, letter.to_bot.partition("@")[0], letter.subject, letter.date, letter.hops,
                letter.message_id, row.wire_parent, row.wire_thread, letter.body,
            ))

    def finish(self, letter_id: str, *, reason: str | None = None) -> None:
        """Relay acceptance, or a terminal failure (including a later failure note)."""
        with self.store._connection(write=True) as conn:
            row = conn.execute(select(outbox).filter_by(**asdict(self.binding), letter_id=letter_id)).first()
            if not row or row.state not in (("waiting", "held", "accepted") if reason else ("waiting",)):
                return
            if not conn.scalar(select(letters.c.id).where(letters.c.id == row.row_id)):
                reason = "missing_letter"
            conn.execute(outbox.update().where(outbox.c.letter_id == letter_id).values(
                state="failed" if reason else "accepted", reason=reason,
                accepted_at=row.accepted_at if reason else mail._now().isoformat()))
