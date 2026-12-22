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

from core import mail
from core.mail import Address, Envelope, MailError, MailStore
from core.mail_content import Content, build_content, parse_content
from core.mail_pins import Binding, Peer, check_pin
from core.ulid import ulid
from storage.models import (
    mail_decisions as decisions, mail_held as held, mail_letters as letters, mail_open_limits as limits,
    mail_outbox as outbox, mail_peer_refs as refs,
)

PEER_HOURLY = 30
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

    action: Literal["stored", "held", "refused"]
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
    matches = select(refs.c.row_id).filter_by(**scope, wire_id=wire_id).limit(2)
    rows = conn.execute(select(letters.c.message_id, letters.c.thread_id).where(letters.c.id.in_(matches))).all()
    return rows[0] if len(rows) == 1 else None


def _arrival_limit(conn: Connection, binding: Binding, peer_id: str, now: datetime) -> Wait | None:
    # Count decisions, not mailbox rows. Holds and refusals use the same clock
    # and budget, independent of pins, notices, reads, purge and slot rotation.
    window = timedelta(hours=1)
    date = decisions.c.arrived_at
    oldest = conn.scalar(select(date).filter_by(**asdict(binding), sender_id=peer_id)
                         .where(date > (now - window).isoformat()).order_by(date.desc()).limit(1).offset(PEER_HOURLY - 1))
    return Wait(datetime.fromisoformat(oldest) + window) if oldest else None


class PeerMailStore:
    def __init__(self, store: MailStore, binding: Binding, local_label: str):
        self.store = store
        self.binding = binding
        self.local_label = local_label

    def reserve_open(self, relay_row_id: str) -> Wait | None:
        """Before every helper call, even for malformed rows. No refund on failure."""
        scope = asdict(self.binding)
        with self.store._connection(write=True) as conn:
            now = mail._now()
            expiry = limits.c.expires_at
            for kind in ("open", "wait"):
                conn.execute(limits.delete().filter_by(**scope, kind=kind).where(expiry <= now.isoformat()))
            blocked = conn.scalar(select(expiry).filter_by(**scope, kind="wait", entry_id=relay_row_id))
            if not blocked:
                blocked = conn.scalar(select(expiry).filter_by(**scope, kind="open")
                                      .order_by(expiry.desc()).limit(1).offset(OPENS_PER_MINUTE - 1))
            if blocked:
                return Wait(datetime.fromisoformat(blocked))
            conn.execute(limits.insert().values(**scope, kind="open", entry_id=str(uuid4()),
                                                expires_at=(now + timedelta(minutes=1)).isoformat()))
            return None

    def receive(self, opened: Opened, content: bytes, *, relay_row_id: str, sealed: bytes,
                directory: Peer | None) -> Decision | Wait:
        """Commit a repeatable result before any relay disposition. None means no_mailbox."""
        identity = dict(backend_origin=self.binding.backend_origin, recipient_key_id=opened.recipient_key_id,
                        kind=opened.kind, sender_id=opened.sender_id, letter_id=opened.letter_id)
        with self.store._connection(write=True) as conn:
            prior = conn.execute(select(decisions).filter_by(**identity)).first()
            if prior:
                return Decision(prior.action, prior.reason, prior.row_id)
            now = mail._now()
            if wait := _arrival_limit(conn, self.binding, opened.sender_id, now):
                conn.execute(insert(limits).values(**asdict(self.binding), kind="wait", entry_id=relay_row_id,
                             expires_at=wait.retry_at.isoformat()).on_conflict_do_nothing())
                return wait
            keys = (opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id)
            if (opened.kind != 1 or directory is None or directory.instance_id != opened.sender_id
                    or opened.sender_id == self.binding.local_instance_id or directory.keys() != keys):
                result = Decision("refused", "unverified_sender")
            else:
                result = self._admit(conn, opened, directory, content, sealed, now)
            conn.execute(decisions.insert().values(**identity, action=result.action, reason=result.reason,
                         row_id=result.row_id, local_instance_id=self.binding.local_instance_id, arrived_at=now.isoformat()))
            return result

    def _admit(self, conn: Connection, opened: Opened, peer: Peer, content: bytes, sealed: bytes, now: datetime) -> Decision:
        try:
            value = parse_content(content)
        except (ValueError, RecursionError):
            return Decision("refused", "unreadable")
        if not mail._recipient_enabled(conn, value.to_bot):
            return Decision("refused", "no_such_bot")
        if change := check_pin(conn, self.binding, peer):
            conn.execute(held.insert().values(
                **asdict(self.binding), recipient_key_id=opened.recipient_key_id, sender_id=peer.instance_id,
                letter_id=opened.letter_id, sealed=sealed, change_json=json.dumps(asdict(change)), arrived_at=now.isoformat(),
            ))
            return Decision("held")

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

    def queue(self, session_id: str, peer: Peer, to_bot: str, subject: str, body: str,
              *, reply_to: str | None = None) -> Queued:
        """Queue against a fresh, validated directory result. This is not the CLI send path."""
        with self.store._connection(write=True) as conn:
            sender = mail._sender(conn, session_id)
            if peer.instance_id == self.binding.local_instance_id or peer.label == "local":
                raise ValueError("Expected another instance")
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
            envelope = Envelope(
                id=uid, message_id=message_id, in_reply_to=parent_id, thread_id=thread_id, hops=hops,
                route="outgoing", from_addr=str(Address(sender, self.local_label)), to_addr=str(target),
                from_bot=sender, to_bot=to_bot, subject=subject, date=now.isoformat(), created_at=now.isoformat(),
                size_bytes=len(body.encode()),
            )
            # Validate before pinning. Freeze the wire references so a purge of
            # just the parent cannot change the signed content on a retry.
            Content(sender, to_bot, subject, envelope.date, hops, message_id, wire_parent, wire_thread, body)
            change = check_pin(conn, self.binding, peer)
            queued = Queued(str(uuid4()), envelope, "held" if change else "waiting")
            conn.execute(letters.insert().values(asdict(envelope) | dict(
                body=body, to_bot=qualified, peer_instance_id=peer.instance_id,
            )))
            conn.execute(outbox.insert().values(
                **asdict(self.binding), letter_id=queued.letter_id, row_id=uid, state=queued.state,
                peer_json=json.dumps(asdict(peer)), change_json=json.dumps(asdict(change)) if change else None,
                wire_parent=wire_parent, wire_thread=wire_thread,
            ))
            return queued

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
            expected = Peer(**json.loads(row.peer_json))
            if expected.instance_id != directory.instance_id or expected.keys() != directory.keys():
                change = {"previous": asdict(expected), "current": asdict(directory)}
            elif conflict := check_pin(conn, self.binding, directory):
                change = asdict(conflict)
            else:
                letter = conn.execute(select(letters).where(letters.c.id == row.row_id)).one()
                return build_content(Content(
                    letter.from_bot, letter.to_bot.partition("@")[0], letter.subject, letter.date, letter.hops,
                    letter.message_id, row.wire_parent, row.wire_thread, letter.body,
                ))
            conn.execute(outbox.update().where(outbox.c.letter_id == letter_id).values(
                state="held", change_json=json.dumps(change)))
            return None

    def finish(self, letter_id: str, *, reason: str | None = None) -> None:
        """Relay acceptance, or a terminal failure (including a later failure note)."""
        with self.store._connection(write=True) as conn:
            row = conn.execute(select(outbox).filter_by(**asdict(self.binding), letter_id=letter_id)).first()
            if not row or row.state not in (("waiting", "accepted") if reason else ("waiting",)):
                return
            conn.execute(outbox.update().where(outbox.c.letter_id == letter_id).values(
                state="failed" if reason else "accepted", reason=reason))
            # A late note may concern a duplicate that expired after another
            # copy was collected. Do not unthread an accepted exchange.
            if not reason:
                letter = conn.execute(select(letters.c.message_id, letters.c.peer_instance_id)
                                      .where(letters.c.id == row.row_id)).one()
                conn.execute(refs.insert().values(**_ref_scope(self.binding, letter.peer_instance_id),
                                                 row_id=row.row_id, wire_id=letter.message_id))
