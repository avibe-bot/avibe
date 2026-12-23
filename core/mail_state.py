"""Mail switch and one recovery receipt. Never store slots, proofs or credentials here."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine

from core import mail
from core.inbox_events import bus
from storage.agent_session_rows import reserve_write_lock
from storage.models import state_meta

UPDATED = "mail.state.updated"
SWITCH = "experimental.mailbox"
SWITCH_ROW = select(state_meta.c.value_json, state_meta.c.updated_at).filter_by(key=SWITCH)
JOURNAL = "mail.replacement"


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("ascii")).hexdigest()


def save(conn: Connection, key: str, data: dict) -> None:
    values = dict(value_json=json.dumps(data), updated_at=mail._now().isoformat())
    conn.execute(insert(state_meta).values(key=key, **values).on_conflict_do_update(
        index_elements=[state_meta.c.key], set_=values))


@dataclass(frozen=True)
class Observation:
    """A single immutable reference for the controller to hand to the Web process."""
    pairing: str = ""
    version: str = ""
    line: str | None = None
    revision: str = ""
    remote: str = ""
    cause: str = ""
    seen: str | None = None

    def offer(self, previous: Observation) -> Observation:
        if self == replace(previous, seen=None) and previous.seen:
            return previous
        return replace(self, seen=digest(asdict(self), uuid4().hex))


@dataclass(frozen=True)
class Decision:
    # Only the Web process may create 'asked'. The file is published atomically
    # between two SQLite transactions. Both possible revisions are known before
    # the replace; only the new one is admissible by the time we dispatch a PUT.
    phase: str
    pairing: str
    revision: str
    remote: str
    cause: str
    seen: str | None = None
    started_at: float = 0
    version: str = ""
    after: str = ""
    checked: int = 0  # last failed approved open, only while old custody is still lost
    installed: str = ""  # exact promoted postimage, independent of the pairing epoch
    discarded: bool = False

    @classmethod
    def ask(cls, view: Observation) -> Decision:
        return cls("asked", view.pairing, view.revision, view.remote, view.cause, view.seen,
                   mail._now().timestamp(), view.version)

    @property
    def working(self) -> bool:
        return self.phase not in ("done", "unchanged")

    @property
    def line(self) -> str:
        return "letters_left" if self.cause in ("foreign", "retired") else "key_gone"

    def save(self, conn: Connection) -> None:
        save(conn, JOURNAL, asdict(self))


def read(conn: Connection) -> Decision | None:
    raw = conn.scalar(select(state_meta.c.value_json).filter_by(key=JOURNAL))
    if raw is None:
        return None
    # Additive fields can be ignored and are dropped on the next write.
    # An incompatible schema (absent means 1) or invalid receipt is never
    # authority to replace a key. Reconcile file and directory without it.
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        schema = data.get("schema", 1)
        if type(schema) is not int or schema != 1:
            return None
        decision = Decision(**{k: v for k, v in data.items() if k in Decision.__dataclass_fields__})
    except (TypeError, ValueError, RecursionError):
        return None
    strings = (decision.phase, decision.pairing, decision.revision, decision.remote, decision.cause,
               decision.version, decision.after, decision.installed)
    if (not all(isinstance(value, str) for value in strings)
            or decision.phase not in {"asked", "drain", "foreign", "stage", "dispatch", "install", "reject", "done", "unchanged"}
            or decision.cause not in {"missing", "unreadable", "foreign", "orphan", "retired", "named", "empty"}
            or (decision.seen is not None and not isinstance(decision.seen, str))
            or (decision.phase == "asked" and not decision.seen)
            or type(decision.started_at) not in (int, float) or not 0 <= decision.started_at < 2**63
            or type(decision.checked) is not int or not 0 <= decision.checked < 2**63
            or type(decision.discarded) is not bool):
        return None
    return decision


def expire_request(engine: Engine) -> bool:
    """An unstarted decision expires even while credentials, custody or relay are down."""
    with engine.connect() as conn:
        job = read(conn)
    if not job or job.phase != "asked" or 0 <= mail._now().timestamp() - job.started_at < 600:
        return False
    with engine.begin() as conn:
        reserve_write_lock(conn)
        if read(conn) != job:
            return False
        replace(job, phase="unchanged").save(conn)
    bus.publish(UPDATED, {})
    return True


def approvals_paused(conn: Connection) -> bool:
    decision = read(conn)
    return bool(decision and decision.working)
