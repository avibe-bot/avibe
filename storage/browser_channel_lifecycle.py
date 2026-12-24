"""The durable fence for account-browser access across process restarts."""

from dataclasses import dataclass
import json
import re
import secrets
import time

from sqlalchemy import inspect, select
from sqlalchemy.dialects.sqlite import insert

from storage import browser_handover, browser_handover_grants, device_channel_registry
from storage.db import get_cached_sqlite_engine
from storage.models import browser_account_links, state_meta

_KEY = "browser_account_channel.transition.v1"
_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Transition:
    id: str
    phase: str
    scope: tuple[str, str, str]


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def read(db=None) -> Transition | None:
    if db is None:
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
            return read(conn)
    row = db.execute(select(state_meta.c.value_json).where(state_meta.c.key == _KEY)).first()
    if row is None:
        return None
    value = json.loads(row[0])
    if (not isinstance(value, dict) or value.keys() != {"id", "phase", "scope"}
            or not valid_id(value["id"]) or value["phase"] not in ("on", "off")):
        raise ValueError("Invalid browser channel decision")
    scope = value["scope"]
    if not isinstance(scope, list) or len(scope) != 3 or not all(isinstance(part, str) and part for part in scope):
        raise ValueError("Invalid browser channel decision scope")
    return Transition(value["id"], value["phase"], tuple(scope))


def _write(db, transition):
    document = {"id": transition.id, "phase": transition.phase, "scope": transition.scope}
    values = {
        "value_json": json.dumps(document),
        "updated_at": str(int(time.time())),
    }
    db.execute(insert(state_meta).values(key=_KEY, **values).on_conflict_do_update(
        index_elements=[state_meta.c.key], set_=values,
    ))


def sweep_links(db, predicate, now, *, reason):
    """End only account-channel consent; keep link credentials and phone work."""
    links = device_channel_registry.links
    account_links = select(browser_account_links.c.link_epoch)
    selected = predicate & links.c.epoch.in_(account_links)
    browser_handover_grants.end_links(db, links, selected, now, reason=reason)
    browser_handover.cancel_pending_devices(db, select(links.c.device_id).where(selected))


def is_retired(db, scope):
    from storage.device_registry import pairing_retired

    return pairing_retired(db, binding=scope[1], epoch=scope[2])


def retire_binding_grants(db, binding: str, epoch: str | None, now: int):
    """Take the preference down only when this retirement owns its scope."""
    if not inspect(db).has_table(browser_account_links.name):
        return
    links = device_channel_registry.links.c
    sweep_links(db, links.binding == binding, now, reason="device_removed")
    previous = read(db)
    # The registry binding is itself retired by this transaction. An exact
    # epoch tombstone is additional evidence, not a substitute for the binding.
    if (previous and previous.scope[1] == binding and previous.phase == "on"
            and (epoch is None or previous.scope[2] == epoch)):
        _write(db, Transition(secrets.token_hex(16), "off", previous.scope))


def end_instance_grants(db, scope, now, *, reason):
    # A stored decision can authorize a sweep only of its own account scope.
    links = device_channel_registry.links.c
    instance, binding, epoch = scope
    sweep_links(db, (links.instance_id == instance) & (links.binding == binding)
                & (links.pairing_epoch == epoch), now, reason=reason)


def save(db, previous, scope, *, enabled):
    phase = "on" if enabled else "off"
    transition = Transition(secrets.token_hex(16), phase, scope)
    if not enabled:
        if previous is None or previous.phase != "on" or previous.scope != scope:
            raise ValueError("No live browser access decision to close")
        end_instance_grants(db, scope, int(time.time()), reason="access_disabled")
    _write(db, transition)
    return transition
