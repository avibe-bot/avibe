"""Directory continuity for the exchange service. Call under the mailbox writer reservation."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.models import mail_addresses as addresses, mail_pins as pins, mail_retired_keys as retired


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


def _pin(conn: Connection, binding: Binding, instance_id: str) -> Peer | None:
    row = conn.execute(select(pins).filter_by(**asdict(binding), instance_id=instance_id)).first()
    return Peer(row.instance_id, row.label, row.seal_key, row.sign_key, row.key_id) if row else None


def check_pin(conn: Connection, binding: Binding, peer: Peer, *, approved: PinChange | None = None) -> PinChange | None:
    """Return the exact change to hold, or pin atomically. Never call on unadmitted input.

    Only a trusted owner path can supply approval, after looking up the peer again.
    Match the whole snapshot, not just the proposed key or the current label.
    """
    scope = asdict(binding)
    old = _pin(conn, binding, peer.instance_id)
    owner = conn.scalar(select(addresses.c.instance_id).filter_by(**scope, label=peer.label))
    moved = owner is not None and owner != peer.instance_id
    changed = old is not None and old.keys() != peer.keys()
    if changed or moved:
        change = PinChange(binding, peer, old, _pin(conn, binding, owner) if moved else None)
        if approved != change:
            return change
        if changed:
            # Rotation replaces both halves. Never let a later directory answer
            # splice a retired half into a different pair, even on confirmation.
            for half in ("seal_key", "sign_key"):
                value = getattr(peer, half)
                if value == getattr(old, half) or conn.scalar(select(retired.c.public_key).filter_by(
                    **scope, instance_id=peer.instance_id, half=half, public_key=value,
                )):
                    return change
            for half in ("seal_key", "sign_key"):
                conn.execute(retired.insert().values(
                    **scope, instance_id=peer.instance_id, half=half, public_key=getattr(old, half),
                ))
    elif approved is not None:
        # No outstanding change means the question is stale, including after
        # reset or if another transaction already updated a pin.
        raise ValueError("Stale mail pin approval")
    if old != peer:
        conn.execute(insert(pins).values(**scope, **asdict(peer)).on_conflict_do_update(set_=asdict(peer)))
    if owner != peer.instance_id:
        conn.execute(insert(addresses).values(**scope, label=peer.label, instance_id=peer.instance_id)
                     .on_conflict_do_update(set_={"instance_id": peer.instance_id}))
    return None
