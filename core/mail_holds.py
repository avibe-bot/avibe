"""Sealed holds and owner decisions. Never register these operations as Agent commands."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from core import mail, mail_checks
from core.mail import MailError, MailStore
from core.mail_pins import Binding, Peer, PinChange, _install, ask, blocked, snapshot, validate_peer
from storage.models import (
    mail_changes as changes, mail_decisions as decisions, mail_held as held, mail_outbox as outbox, mail_pins as pins,
)
from vibe import mail_identity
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


def mark_ready(conn: Connection, binding: Binding, peer: Peer, now: datetime) -> int:
    """The same keys can regain trust by ordinary delivery after a block was lifted offline."""
    # At most 100. Never revive expired work, or revoke an earlier approval.
    query = select(held.c.sequence, held.c.change_json, held.c.recipient_key_id).filter_by(
        **asdict(binding), sender_id=peer.instance_id).where(
        (held.c.state == "pending") | (held.c.expires_at > now.isoformat()))
    rows = conn.execute(query).all()
    if not rows:
        return 0
    # Apply the same check to a later ordinary delivery. It must not remove
    # the deadline of a letter still sealed to an absent local key.
    recipients = mail_identity.held_recipient_ids(binding.backend_origin, binding.local_instance_id)
    matching = [r.sequence for r in rows if (not recipients or r.recipient_key_id in recipients)
                and PinChange.decode(r.change_json).current.keys() == peer.keys()]
    if matching:
        conn.execute(held.update().where(held.c.sequence.in_(matching)).values(state="ready", expires_at=None))
    return len(matching)


def ready(conn: Connection, binding: Binding, sender_id: str | None = None, *, sequence: int | None = None,
          recipient: str | None = None, after: int = 0) -> list[Hold]:
    # Ready certifies the *original* signed pair, even after another rotation.
    # Only the displayed label tracks the current pin. SQLite assigns sequence
    # under the writer reservation, independent of clock skew and timestamp ties.
    label = select(pins.c.label).filter_by(**asdict(binding)).where(pins.c.instance_id == held.c.sender_id).scalar_subquery()
    query = select(held, label.label("current_label")).filter_by(**asdict(binding), state="ready")
    if sender_id is not None:
        query = query.filter_by(sender_id=sender_id)
    if recipient is not None:
        query = query.filter_by(recipient_key_id=recipient).where(held.c.sequence > after)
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
    caller keeps the live binding fenced across lookup and decision. Returned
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
            rows = conn.execute(select(changes, count.label("n")).filter_by(**scope).where(changes.c.state != "kept"))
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
        with self.store._connection(write=True) as conn:
            self._block(conn, instance_id)

    def _block(self, conn: Connection, instance_id: str, answer_json: str | None = None) -> None:
        scope = asdict(self.binding)
        now = mail._now()
        expire(conn, self.binding, now, instance_id)
        # Superseded keys and earlier refusals already have their own deadline.
        kept = conn.execute(held.update().filter_by(**scope, sender_id=instance_id).where(held.c.state != "aging").values(
            state="aging", expires_at=(now + RETENTION).isoformat())).rowcount
        changed = conn.execute(changes.update().filter_by(**scope, instance_id=instance_id, state="pending").values(
            state=BLOCKED, overflow=0, letters=kept, answered_at=now.isoformat(), answer_json=answer_json))
        if not changed.rowcount:
            raise MailError("stale_change")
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
            row = conn.execute(select(changes).filter_by(**scope)).first()
            if not row or directory.instance_id != instance_id:
                raise MailError("stale_change")
            shown = mail_checks.Shown.of(PinChange.decode(row.change_json))
            if shown.key_id == shown_key_id and shown.address == shown_label + mail._SUFFIX:
                answer = mail_checks.Answer(shown, "yes" if state == "pending" else "allow_again")
                if self._confirm(conn, answer, directory):
                    return ready(conn, self.binding, instance_id)
        raise MailError("stale_change")

    def checks(self, conn: Connection, instance_id: str | None = None) -> list[mail_checks.Card]:
        self._authorize()
        return mail_checks.cards(conn, self.binding, instance_id)

    def answer(self, conn: Connection, request: mail_checks.Answer, directory: Peer | None = None,
               *, preview: bool = False) -> mail_checks.Result | None:
        """Preview may ask for a lookup. Always repeat the checks under the writer, even on lookup failure."""
        self._authorize()
        shown, answer = request.shown, request.answer
        peer = shown.instance_id
        scope = dict(**asdict(self.binding), instance_id=peer)
        row = conn.execute(select(changes).filter_by(**scope)).first()
        if not row or not row.placed_at:
            return mail_checks.Result(200 if answer == "allow_again" and not row else 409)
        current = PinChange.decode(row.change_json)
        evidence = mail_checks.Shown.of(current)
        encoded = json.dumps(asdict(request), sort_keys=True)

        def result(status, *, changed=False):
            return mail_checks.Result(status, self.checks(conn, peer)[0], changed)

        if row.state != (BLOCKED if answer == "allow_again" else "pending"):
            # A rename or a no to a changed key may have different evidence on the record.
            repeat = row.answer_json == encoded or (answer == "no" and row.state == BLOCKED and shown == evidence)
            return result(200 if repeat else 409)
        if answer != "no" and (shown != evidence or row.key_id != shown.key_id):
            return result(409)
        if answer == "yes" and current.retired_key:
            return result(409)
        if answer != "no":
            from core.mail_state import approvals_paused

            if approvals_paused(conn):
                return mail_checks.Result(503)
        if preview:
            return None
        if answer == "no":
            self._block(conn, peer, encoded)
        elif directory is None:
            if answer != "allow_again":
                return mail_checks.Result(503)
            conn.execute(changes.delete().filter_by(**scope, state=BLOCKED))
            return mail_checks.Result(200, changed=True)
        elif directory.instance_id != peer:
            return result(409)
        elif not self._confirm(conn, request, directory):
            return result(409, changed=True)
        return result(200, changed=True)

    def _confirm(self, conn: Connection, request: mail_checks.Answer, directory: Peer) -> bool:
        from core.mail_state import approvals_paused

        if approvals_paused(conn):
            raise MailError("later")
        validate_peer(directory, self.binding, self.local_label)
        shown = request.shown
        change = snapshot(conn, self.binding, directory)
        fresh = mail_checks.Shown.of(change)
        renamed = fresh.address != shown.address and not change.moved
        if (fresh != shown and not (renamed and fresh.key_id == shown.key_id)) or (
                change.retired_key and request.answer == "allow_again"):
            # A stale undo lifts the block, but grants no trust.
            ask(conn, change)
            return False
        _install(conn, change)  # Also checks both halves against retired keys.
        count = self._release(conn, directory)
        scope = dict(**asdict(self.binding), instance_id=directory.instance_id)
        if renamed:
            original = PinChange.decode(conn.scalar(select(changes.c.change_json).filter_by(**scope)))
            change = replace(original, current=directory)
        conn.execute(changes.update().filter_by(**scope).values(
            state="kept", change_json=change.encode(), letters=count, overflow=0,
            answer_json=json.dumps(asdict(request), sort_keys=True), answered_at=mail._now().isoformat()))
        return True

    def _release(self, conn: Connection, directory: Peer) -> int:
        scope = asdict(self.binding)
        sender = directory.instance_id
        now = mail._now()
        expire(conn, self.binding, now, sender)
        incoming = mark_ready(conn, self.binding, directory, now)
        # Superseded keys get a deadline; already aging letters keep theirs.
        conn.execute(held.update().filter_by(**scope, sender_id=sender, state="pending").values(
            state="aging", expires_at=(now + RETENTION).isoformat()))
        outgoing = conn.execute(outbox.update().filter_by(**scope, target_id=sender, state="held").values(
            state="waiting", waiting_since=now.isoformat(), peer_json=json.dumps(asdict(directory))))
        return incoming + outgoing.rowcount
