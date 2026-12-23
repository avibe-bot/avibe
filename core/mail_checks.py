"""The owner's view of mail_changes. No wire keys, previous owners or held contents."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from sqlalchemy import case, func, select
from sqlalchemy.engine import Connection

from core import mail
from core.bots import bot_session_id, list_visible_bots_in
from core.mail_pins import Binding, PinChange
from storage.models import mail_changes as changes, mail_held as held, mail_outbox as outbox
from vibe import mail_identity

UPDATED = "mail.checks.updated"


@dataclass(frozen=True)
class Shown:
    instance_id: str
    key_id: str
    address: str
    cause: Literal["key", "moved"]

    @classmethod
    def of(cls, change: PinChange) -> Shown:
        peer = change.current
        return Shown(peer.instance_id, peer.key_id, peer.label + mail._SUFFIX, "moved" if change.moved else "key")


@dataclass(frozen=True)
class Answer:
    shown: Shown
    answer: Literal["yes", "no", "allow_again"]


@dataclass(frozen=True)
class Chat:
    handle: str
    session_id: str
    name: str


@dataclass(frozen=True)
class Card(Shown):
    can_confirm: bool
    state: Literal["open", "kept", "blocked"]
    letters: int
    placed_at: str
    answered_at: str | None
    bot: Chat


@dataclass(frozen=True)
class Result:
    status: Literal[200, 409, 503]
    card: Card | None = None
    changed: bool = False


def cards(conn: Connection, binding: Binding, instance_id: str | None = None) -> list[Card]:
    scope = asdict(binding)
    now = mail._now().isoformat()
    query = select(changes).filter_by(**scope).where(changes.c.placed_at.is_not(None))
    if instance_id is not None:
        query = query.filter_by(instance_id=instance_id)
    # No private file read for an empty list or for historical answers.
    pending = query.with_only_columns(changes.c.instance_id).where(changes.c.state == "pending").limit(1)
    incoming = select(func.count()).select_from(held).filter_by(**scope).where(
        held.c.sender_id == changes.c.instance_id, (held.c.state == "pending") | (held.c.expires_at > now),
    )
    if conn.scalar(pending) is not None:
        recipients = mail_identity.held_recipient_ids(binding.backend_origin, binding.local_instance_id)
        if recipients:
            incoming = incoming.where(held.c.recipient_key_id.in_(recipients))
    outgoing = select(func.count()).select_from(outbox).filter_by(**scope, state="held").where(
        outbox.c.target_id == changes.c.instance_id,
    ).scalar_subquery()
    # Historical records need neither count. Dropped and already-ready rows never enter a count.
    total = case((changes.c.state == "pending", incoming.scalar_subquery() + outgoing), else_=changes.c.letters)
    rows = conn.execute(query.add_columns(total.label("total")).order_by(changes.c.placed_at.desc())).all()
    if not rows:
        return []
    bots = {b.handle: Chat(b.handle, b.session_id, b.display_name) for b in list_visible_bots_in(conn)
            if b.agent.enabled and b.agent.backend == mail.BOT_BACKEND}
    main = bots.get(mail.MAIN_BOT_HANDLE, Chat(mail.MAIN_BOT_HANDLE, bot_session_id(mail.MAIN_BOT_HANDLE), ""))
    result = []
    for row in rows:
        change = PinChange.decode(row.change_json)
        result.append(Card(**asdict(Shown.of(change)), can_confirm=not change.retired_key,
                           state="open" if row.state == "pending" else row.state,
                           letters=min(101, row.total or 0) if row.state == "pending" else (row.total or 0),
                           placed_at=row.placed_at, answered_at=None if row.state == "pending" else row.answered_at,
                           bot=bots.get(row.bot_handle, main)))
    return result
