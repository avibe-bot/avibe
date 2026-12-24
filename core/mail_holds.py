"""Sealed holds and owner decisions. Never register these operations as Agent commands."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from core import mail
from core.mail import MailError, MailStore
from core.mail_pins import Binding, Peer, PinChange, _install, ask, blocked, snapshot, validate_peer
from storage.models import (
    mail_changes as changes, mail_decisions as decisions, mail_held as held, mail_outbox as outbox, mail_pins as pins,
)
from vibe.authorization import AuthorizationContext, current_invocation_authority, require_room_owner

MAX_HELD = 100
MAX_HELD_BYTES = 4 * 1024 * 1024
RETENTION = timedelta(days=14)
BLOCKED = "blocked"


@dataclass(frozen=True)
class Question:
    instance_id: str
    key_id: str
    change: PinChange  # Display evidence; a rename never invalidates an answer.
    blocked: bool
    held_count: int  # Saturates at 101 for more than 100.


@dataclass(frozen=True)
class Hold:
    binding: Binding
    recipient_key_id: str
    letter_id: str
    sender: Peer
    sealed: bytes
    sequence: int


def expire(conn: Connection, binding: Binding, now: datetime, sender_id: str | None = None) -> int:
    query = held.delete().filter_by(**asdict(binding), state="aging")
    if sender_id is not None:
        query = query.filter_by(sender_id=sender_id)
    return conn.execute(query.where(held.c.expires_at <= now.isoformat())).rowcount


def keep(conn: Connection, change: PinChange, recipient_key_id: str, letter_id: str, sealed: bytes, now: datetime) -> bool:
    sender = change.current.instance_id
    expire(conn, change.binding, now, sender)
    scope = dict(**asdict(change.binding), sender_id=sender)
    count, size = conn.execute(select(func.count(), func.sum(func.length(held.c.sealed))).select_from(held)
                               .filter_by(**scope)).one()
    if count >= MAX_HELD or (size or 0) + len(sealed) > MAX_HELD_BYTES:
        conn.execute(changes.update().filter_by(**asdict(change.binding), instance_id=sender, state="pending")
                     .values(overflow=changes.c.overflow + 1))
        return False
    aging = blocked(conn, change.binding, sender)
    conn.execute(held.insert().values(
        **scope, recipient_key_id=recipient_key_id, letter_id=letter_id, sealed=sealed,
        change_json=change.encode(), arrived_at=now.isoformat(),
        state="aging" if aging else "pending", expires_at=(now + RETENTION).isoformat() if aging else None,
    ))
    return True


def mark_ready(conn: Connection, binding: Binding, peer: Peer, now: datetime) -> None:
    """The same keys can regain trust by ordinary delivery after a block was lifted offline."""
    # At most 100. Never revive expired work, or revoke an earlier approval.
    rows = select(held.c.sequence, held.c.change_json).filter_by(**asdict(binding), sender_id=peer.instance_id).where(
        (held.c.state == "pending") | (held.c.expires_at > now.isoformat()))
    matching = [r.sequence for r in conn.execute(rows) if PinChange.decode(r.change_json).current.keys() == peer.keys()]
    if matching:
        conn.execute(held.update().where(held.c.sequence.in_(matching)).values(state="ready", expires_at=None))


def ready(conn: Connection, binding: Binding, sender_id: str | None = None, *, sequence: int | None = None) -> list[Hold]:
    # Ready certifies the *original* signed pair, even after another rotation.
    # Only the displayed label tracks the current pin. SQLite assigns sequence
    # under the writer reservation, independent of clock skew and timestamp ties.
    label = select(pins.c.label).filter_by(**asdict(binding)).where(pins.c.instance_id == held.c.sender_id).scalar_subquery()
    query = select(held, label.label("current_label")).filter_by(**asdict(binding), state="ready")
    if sender_id is not None:
        query = query.filter_by(sender_id=sender_id)
    if sequence is not None:
        query = query.filter_by(sequence=sequence)
    result = []
    for row in conn.execute(query.order_by(held.c.sequence).limit(MAX_HELD)):
        signed = PinChange.decode(row.change_json).current
        sender = replace(signed, label=row.current_label)
        result.append(Hold(binding, row.recipient_key_id, row.letter_id, sender, row.sealed, row.sequence))
    return result


class MailOwner:
    """Owner path only. No Bot or Agent Session can list, answer or undo these questions.

    Pass the authenticated owner explicitly, never a role from request data. The
    service keeps the live binding fenced across lookup and decision. Returned
    holds stay sealed for the exchange worker; never serialize them to a screen.
    """

    def __init__(self, store: MailStore, binding: Binding, local_label: str, *, authority: AuthorizationContext, session_id: str):
        self.local_label = local_label
        self.store = store
        self.binding = binding
        self.authority = authority
        self.session_id = session_id

    def _authorize(self) -> None:
        if self.session_id != "" or current_invocation_authority() is not None:
            raise MailError("owner_only")
        require_room_owner(self.authority)
        if self.authority.is_remote and self.authority.instance_id != self.binding.local_instance_id:
            raise MailError("owner_only")

    def questions(self) -> list[Question]:
        self._authorize()
        with self.store._connection() as conn:
            scope = asdict(self.binding)
            now = mail._now().isoformat()
            count = select(func.count()).select_from(held).filter_by(**scope).where(
                held.c.sender_id == changes.c.instance_id,
                (held.c.state == "pending") | (held.c.expires_at > now),
            ).scalar_subquery()
            rows = conn.execute(select(changes, count.label("n")).filter_by(**scope))
            return [Question(r.instance_id, r.key_id, PinChange.decode(r.change_json), r.state == BLOCKED,
                             min(MAX_HELD + 1, r.n + r.overflow)) for r in rows]

    def dropped(self, sender_id: str) -> int:
        self._authorize()
        with self.store._connection() as conn:
            return conn.scalar(select(func.count()).select_from(decisions).filter_by(
                **asdict(self.binding), sender_id=sender_id, action="dropped"))

    def block(self, instance_id: str) -> None:
        """A no grants no trust. It does not depend on any displayed key or address."""
        self._authorize()
        scope = asdict(self.binding)
        with self.store._connection(write=True) as conn:
            changed = conn.execute(changes.update().filter_by(**scope, instance_id=instance_id, state="pending")
                                   .values(state=BLOCKED, overflow=0))
            if not changed.rowcount:
                raise MailError("stale_change")
            now = mail._now()
            expire(conn, self.binding, now, instance_id)
            conn.execute(held.update().filter_by(**scope, sender_id=instance_id).values(
                state="aging", expires_at=(now + RETENTION).isoformat()))
            c = outbox.c
            mail.outbox_end(conn, (c.backend_origin == self.binding.backend_origin) &
                            (c.local_instance_id == self.binding.local_instance_id) &
                            (c.target_id == instance_id) & c.state.in_(("held", "waiting")), BLOCKED)

    def approve(self, instance_id: str, shown_key_id: str, shown_label: str, directory: Peer) -> list[Hold]:
        return self._accept(instance_id, shown_key_id, shown_label, directory, "pending")

    def unblock(self, instance_id: str, shown_key_id: str, shown_label: str, directory: Peer | None) -> list[Hold]:
        """With no directory record remove only the block, granting no new trust."""
        if directory is not None:
            return self._accept(instance_id, shown_key_id, shown_label, directory, BLOCKED)
        self._authorize()
        with self.store._connection(write=True) as conn:
            conn.execute(changes.delete().filter_by(**asdict(self.binding), instance_id=instance_id, state=BLOCKED))
        return []

    def _accept(self, instance_id: str, shown_key_id: str, shown_label: str, directory: Peer, state: str) -> list[Hold]:
        self._authorize()
        with self.store._connection(write=True) as conn:
            validate_peer(directory, self.binding, self.local_label)
            scope = dict(**asdict(self.binding), instance_id=instance_id, state=state)
            key_id = conn.scalar(select(changes.c.key_id).filter_by(**scope))
            if not key_id or directory.instance_id != instance_id:
                raise MailError("stale_change")
            change = snapshot(conn, self.binding, directory)
            # Only a free or already owned label is a harmless rename. A fresh
            # claim on somebody else's address needs its own visible question.
            unseen_move = change.moved and directory.label != shown_label
            if shown_key_id == key_id == directory.key_id and not unseen_move:
                _install(conn, change)  # Also checks both halves against retired keys.
                conn.execute(changes.delete().filter_by(**scope))
                return self._release(conn, directory)
            # Commit the replacement question before telling the caller to
            # refresh. A stale undo lifts the block but confers no trust.
            ask(conn, change)
        raise MailError("stale_change")

    def _release(self, conn: Connection, directory: Peer) -> list[Hold]:
        scope = asdict(self.binding)
        sender = directory.instance_id
        now = mail._now()
        expire(conn, self.binding, now, sender)
        mark_ready(conn, self.binding, directory, now)
        # Superseded keys get a deadline; already aging letters keep theirs.
        conn.execute(held.update().filter_by(**scope, sender_id=sender, state="pending").values(
            state="aging", expires_at=(now + RETENTION).isoformat()))
        # Approval neither restarts the original day nor grants another send
        # if a previous attempt might have reached the relay.
        c = outbox.c
        pending = ((c.backend_origin == self.binding.backend_origin) & (c.local_instance_id == self.binding.local_instance_id)
                   & (c.target_id == sender) & (c.state == "held"))
        mail.outbox_end(conn, pending & (c.attempted_at.is_not(None) |
                        (c.waiting_since <= (now - timedelta(days=1)).isoformat())), "given_up")
        conn.execute(outbox.update().where(pending).values(state="waiting", peer_json=json.dumps(asdict(directory))))
        return ready(conn, self.binding, sender)
