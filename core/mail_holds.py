"""Sealed holds and owner decisions. Never register these operations as Agent commands."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from core import mail
from core.mail import MailError, MailStore
from core.mail_pins import Binding, Peer, PinChange, _install, blocked, snapshot, validate_peer
from storage.models import mail_changes as changes, mail_decisions as decisions, mail_held as held, mail_outbox as outbox
from vibe.authorization import AuthorizationContext, current_invocation_authority, require_room_owner

MAX_HELD = 100
MAX_HELD_BYTES = 4 * 1024 * 1024
BLOCKED = "blocked"


@dataclass(frozen=True)
class Question:
    id: str
    change: PinChange
    blocked: bool


@dataclass(frozen=True)
class Hold:
    recipient_key_id: str
    letter_id: str
    sender: Peer
    sealed: bytes


def expire(conn: Connection, binding: Binding, now: datetime) -> int:
    # Pending questions have no deadline. Blocking starts a deadline measured
    # from arrival, not from the answer or the next maintenance pass.
    return conn.execute(held.delete().filter_by(**asdict(binding), state="aging").where(
        held.c.arrived_at <= (now - timedelta(days=14)).isoformat())).rowcount


def keep(conn: Connection, change: PinChange, recipient_key_id: str, letter_id: str, sealed: bytes, now: datetime) -> bool:
    peer = change.current
    expire(conn, change.binding, now)
    scope = dict(**asdict(change.binding), sender_id=peer.instance_id)
    count, size = conn.execute(select(func.count(), func.sum(func.length(held.c.sealed))).select_from(held)
                               .filter_by(**scope)).one()
    if count >= MAX_HELD or (size or 0) + len(sealed) > MAX_HELD_BYTES:
        return False
    conn.execute(held.insert().values(
        **scope, recipient_key_id=recipient_key_id, letter_id=letter_id, sealed=sealed, label=peer.label,
        change_json=change.encode(), arrived_at=now.isoformat(),
        state="aging" if blocked(conn, change.binding, peer) else "pending",
    ))
    return True


def ready(conn: Connection, binding: Binding, sender_id: str) -> list[Hold]:
    rows = conn.execute(select(held).filter_by(**asdict(binding), sender_id=sender_id, state="ready")
                        .order_by(held.c.arrived_at))
    return [Hold(r.recipient_key_id, r.letter_id, PinChange.decode(r.change_json).current, r.sealed) for r in rows]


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
            rows = conn.execute(select(changes).filter_by(**asdict(self.binding)))
            return [Question(r.id, PinChange.decode(r.change_json), r.state == "blocked") for r in rows]

    def dropped(self, sender_id: str) -> int:
        self._authorize()
        with self.store._connection() as conn:
            return conn.scalar(select(func.count()).select_from(decisions).filter_by(
                **asdict(self.binding), sender_id=sender_id, action="dropped"))

    def _load(self, conn: Connection, question_id: str, state: str) -> PinChange:
        raw = conn.scalar(select(changes.c.change_json).filter_by(**asdict(self.binding), id=question_id, state=state))
        if not raw:
            raise MailError("stale_change")
        return PinChange.decode(raw)

    def block(self, question_id: str) -> None:
        self._authorize()
        with self.store._connection(write=True) as conn:
            change = self._load(conn, question_id, "pending")
            peer = change.current
            scope = asdict(self.binding)
            if change != snapshot(conn, self.binding, peer) or blocked(conn, self.binding, peer):
                raise MailError("stale_change")
            conn.execute(changes.update().where(changes.c.id == question_id).values(state="blocked"))
            conn.execute(changes.delete().filter_by(**scope, instance_id=peer.instance_id, state="pending"))
            # Match existing work by identity, never another peer's historical label.
            conn.execute(held.update().filter_by(**scope, sender_id=peer.instance_id).values(state="aging"))
            expire(conn, self.binding, mail._now())
            conn.execute(outbox.update().filter_by(**scope, target_id=peer.instance_id).where(
                outbox.c.state.in_(("held", "waiting"))).values(state="failed", reason=BLOCKED))

    def approve(self, question_id: str, directory: Peer) -> list[Hold]:
        """Only the authenticated owner, with an exact fresh directory result."""
        return self._accept(question_id, directory, undo=False)

    def unblock(self, question_id: str, directory: Peer) -> list[Hold]:
        """Only the authenticated owner, with a fresh lookup of the blocked instance."""
        return self._accept(question_id, directory, undo=True)

    def _accept(self, question_id: str, directory: Peer, *, undo: bool) -> list[Hold]:
        self._authorize()
        with self.store._connection(write=True) as conn:
            validate_peer(directory, self.binding, self.local_label)
            old = self._load(conn, question_id, "blocked" if undo else "pending")
            change = snapshot(conn, self.binding, directory)
            if directory.instance_id != old.current.instance_id or (not undo and change != old):
                raise MailError("stale_change")
            scope = asdict(self.binding)
            sender = directory.instance_id
            conn.execute(changes.delete().filter_by(**scope, instance_id=sender))
            if blocked(conn, self.binding, directory):
                raise MailError(BLOCKED)
            _install(conn, change)
            now = mail._now()
            expire(conn, self.binding, now)
            # A different key is never authority to open older ciphertext. Mark
            # matching rows durably, so a crash before open does not strand them.
            rows = conn.execute(select(held.c.letter_id, held.c.recipient_key_id, held.c.change_json)
                                .filter_by(**scope, sender_id=sender)).all()
            for row in rows:
                signed = PinChange.decode(row.change_json).current
                state = "ready" if signed.keys() == directory.keys() else "aging"
                conn.execute(held.update().filter_by(**scope, sender_id=sender, letter_id=row.letter_id,
                             recipient_key_id=row.recipient_key_id).values(state=state))
            expire(conn, self.binding, now)
            # Already failed work stays terminal. Retry only for this identity;
            # prepare will recheck the directory before the next seal.
            conn.execute(outbox.update().filter_by(**scope, target_id=sender, state="held").values(
                state="waiting", change_json=None, target_label=directory.label, peer_json=json.dumps(asdict(directory))))
            return ready(conn, self.binding, sender)
