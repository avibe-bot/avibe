"""Directory continuity. All mutations require the mailbox writer reservation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from core import mail
from core.mail import MailError
from storage.models import (
    mail_addresses as addresses, mail_changes as changes, mail_letters as letters, mail_outbox as outbox,
    mail_peer_refs as refs, mail_pins as pins, mail_retired_keys as retired,
)


@dataclass(frozen=True)
class Binding:
    backend_origin: str
    local_instance_id: str


@dataclass(frozen=True)
class Peer:
    """A validated directory answer, including its current address label."""

    instance_id: str
    label: str
    seal_key: str
    sign_key: str
    key_id: str

    def keys(self) -> tuple[str, str, str]:
        return self.seal_key, self.sign_key, self.key_id


@dataclass(frozen=True)
class PinChange:
    binding: Binding
    current: Peer
    previous: Peer | None
    previous_address_owner: Peer | None
    former_local: bool = False
    retired_key: bool = False

    @property
    def moved(self) -> bool:
        return self.former_local or self.previous_address_owner is not None

    def encode(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def decode(cls, raw: str) -> PinChange:
        value = json.loads(raw)
        old, owner = value["previous"], value["previous_address_owner"]
        return cls(Binding(**value["binding"]), Peer(**value["current"]), old and Peer(**old), owner and Peer(**owner),
                   value["former_local"], value["retired_key"])


def validate_peer(peer: Peer, binding: Binding, local_label: str) -> None:
    """Bad directory data is retryable, not an adverse decision about a letter."""
    from core.mail import _LABEL
    if (not isinstance(peer.label, str) or not _LABEL.fullmatch(peer.label) or peer.label in ("local", local_label)
            or peer.instance_id == binding.local_instance_id):
        raise MailError("directory_unusable")


def blocked(conn: Connection, binding: Binding, instance_id: str) -> bool:
    return conn.scalar(select(changes.c.state).filter_by(**asdict(binding), instance_id=instance_id)) == "blocked"


def _pin(conn: Connection, binding: Binding, instance_id: str) -> Peer | None:
    row = conn.execute(select(pins).filter_by(**asdict(binding), instance_id=instance_id)).first()
    return Peer(row.instance_id, row.label, row.seal_key, row.sign_key, row.key_id) if row else None


def remember_local(conn: Connection, binding: Binding, label: str) -> None:
    if label != "local":
        conn.execute(insert(addresses).values(**asdict(binding), label=label, instance_id=binding.local_instance_id)
                     .on_conflict_do_update(set_={"instance_id": binding.local_instance_id},
                                            where=addresses.c.instance_id != binding.local_instance_id))


def snapshot(conn: Connection, binding: Binding, peer: Peer) -> PinChange:
    owner = conn.scalar(select(addresses.c.instance_id).filter_by(**asdict(binding), label=peer.label))
    moved = owner is not None and owner != peer.instance_id
    old = _pin(conn, binding, peer.instance_id)
    reused = False
    if old and old.keys() != peer.keys():
        # The owner must be able to distinguish a new pair from one that can
        # never be approved. An old half is retired in either role.
        pair = {peer.seal_key, peer.sign_key}
        reused = bool(pair.intersection((old.seal_key, old.sign_key)) or conn.scalar(
            select(retired.c.public_key).filter_by(**asdict(binding), instance_id=peer.instance_id)
            .where(retired.c.public_key.in_(pair)).limit(1)))
    return PinChange(binding, peer, old, _pin(conn, binding, owner) if moved else None,
                     former_local=owner == binding.local_instance_id, retired_key=reused)


def _install(conn: Connection, change: PinChange) -> None:
    """Caller is either first/unchanged contact or the authenticated owner's decision transaction."""
    scope = asdict(change.binding)
    peer, old = change.current, change.previous
    if old and old.keys() != peer.keys():
        if change.retired_key:
            raise MailError("retired_key")
        for half in ("seal_key", "sign_key"):
            conn.execute(retired.insert().values(
                **scope, instance_id=peer.instance_id, half=half, public_key=getattr(old, half),
            ))
    if old != peer:
        conn.execute(insert(pins).values(**scope, **asdict(peer)).on_conflict_do_update(set_=asdict(peer)))
    if old != peer or change.moved:
        conn.execute(insert(addresses).values(**scope, label=peer.label, instance_id=peer.instance_id)
                     .on_conflict_do_update(set_={"instance_id": peer.instance_id}))


def check_pin(conn: Connection, binding: Binding, local_label: str, peer: Peer, *, sender: str | None = None) -> PinChange | None:
    """After validation only. A block never pins or raises another question."""
    remember_local(conn, binding, local_label)
    change = snapshot(conn, binding, peer)
    state = conn.scalar(select(changes.c.state).filter_by(**asdict(binding), instance_id=peer.instance_id))
    if state == "blocked":
        return change
    # A first contact under a reassigned address must not bypass the open
    # question by renaming itself to a previously unseen address.
    changed = change.previous.keys() != peer.keys() if change.previous else state == "pending"
    if change.moved or changed:
        ask(conn, change, sender=sender)
        return change
    _install(conn, change)
    return None


def _chat(conn: Connection, change: PinChange) -> str:
    """Only on first placement. Seek one index entry per state or correspondent, then one envelope."""
    scope = asdict(change.binding)
    peer = change.current.instance_id
    waiting = select(outbox.c.queued_at, outbox.c.row_id).filter_by(**scope, target_id=peer).order_by(
        outbox.c.queued_at.desc(), outbox.c.row_id.desc()).limit(1)
    candidates = [conn.execute(waiting.filter_by(state=state)).first() for state in ("held", "waiting")]
    latest = max(filter(None, candidates), default=None)
    if latest:
        uid = latest.row_id
    else:
        # Wire references are binding-scoped and use our local time-sortable IDs.
        peers = [peer]
        if change.previous_address_owner:
            peers.append(change.previous_address_owner.instance_id)
        exchanged = select(refs.c.row_id).filter_by(**scope).order_by(refs.c.row_id.desc()).limit(1)
        uid = max((conn.scalar(exchanged.filter_by(peer_instance_id=p)) or "" for p in peers))
    if uid:
        row = conn.execute(select(letters.c.route, letters.c.from_bot, letters.c.to_bot).filter_by(id=uid)).first()
        if row:
            return row.to_bot if row.route == "incoming" else row.from_bot
    return mail.MAIN_BOT_HANDLE


def ask(conn: Connection, change: PinChange, *, sender: str | None = None) -> None:
    """New evidence may replace an open question, but never its place or chat."""
    peer = change.current
    scope = dict(**asdict(change.binding), instance_id=peer.instance_id)
    row = conn.execute(select(changes).filter_by(**scope, state="pending")).first()
    facts = dict(key_id=peer.key_id, state="pending", change_json=change.encode())
    if row and row.placed_at and not row.answered_at:
        previous = PinChange.decode(row.change_json)
        if (previous.current.keys() == peer.keys() and previous.current.label != peer.label and not change.moved):
            # Keep what the owner saw. A live confirmation follows a free rename.
            return
    else:
        # A new outgoing letter is about to be inserted and is the newest by construction.
        facts.update(bot_handle=sender or _chat(conn, change), placed_at=mail._now().isoformat(),
                     reminded_at=None, answered_at=None, answer_json=None, letters=None, overflow=0)
    conn.execute(insert(changes).values(**scope, **{"overflow": 0, **facts}).on_conflict_do_update(set_=facts))
