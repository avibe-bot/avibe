"""Instance-local Bot mail. Synchronous store: call off the controller loop."""

from __future__ import annotations

import json
import math
import re
import secrets
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from typing import Iterator, Sequence
from urllib.parse import urlsplit

from sqlalchemy import func, select, union_all
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine

from config.v2_config import V2Config
from core.bots import BOT_BACKEND, bot_handle_for_session_id, is_valid_handle, list_bots_in
from core.vibe_agents import MAIN_BOT_HANDLE
from storage.agent_session_rows import SYSTEM_BOT_HANDLES, reserve_write_lock, visible_bot_session_agent_id
from storage.models import mail_letters as letters, runtime_records, state_meta

MAX_BODY_BYTES = 32 * 1024
MAX_SUBJECT_CHARS = 200
MAX_HOPS = 6
READ_WINDOW = timedelta(minutes=30)
SENDER_HOURLY = 30
SENDER_DAILY = 200
PAIR_HOURLY = 10
MAX_UNREAD = 200
READ_BATCH = 5

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SUFFIX = ".avibe.email"


class MailError(ValueError):
    def __init__(self, code: str, *, retry_after: int | None = None, hops: int | None = None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.hops = hops


def _unique(pairs: list) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate setting")
    return value


def mailbox_enabled(conn: Connection) -> bool:
    try:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == "experimental.mailbox"))
        value = json.loads(raw, object_pairs_hook=_unique, parse_constant=int)
        return isinstance(value, dict) and value.get("enabled") is True
    except Exception:
        return False


def instance_label(config: V2Config) -> str:
    cloud = config.remote_access.vibe_cloud
    if cloud.is_runtime_paired():
        try:
            host = urlsplit(cloud.public_url).hostname or ""
        except ValueError:
            return "local"
        try:
            ip_address(host.rstrip("."))
        except ValueError:
            pass
        else:
            return "local"
        slug, _, domain = host.partition(".")
        label = slug.removesuffix("-app")
        if domain and _LABEL.fullmatch(label):
            return label
    return "local"


@dataclass(frozen=True)
class Address:
    bot: str
    label: str

    def __post_init__(self) -> None:
        if not _LABEL.fullmatch(self.label):
            raise MailError("not_this_instance")
        if not is_valid_handle(self.bot):
            raise MailError("unknown_bot")

    def __str__(self) -> str:
        return f"{self.bot}@{self.label}{_SUFFIX}"

    @classmethod
    def parse(cls, text: str, current_label: str = "local") -> Address:
        """Expand a handle or bare instance domain, preserving explicit local aliases."""
        bot, at, domain = text.partition("@")
        if not at:
            if not text.endswith(_SUFFIX):
                return cls(text, current_label)
            bot, domain = MAIN_BOT_HANDLE, text
        label = domain.removesuffix(_SUFFIX)
        if not domain.endswith(_SUFFIX) or label not in (current_label, "local"):
            raise MailError("not_this_instance")
        return cls(bot, label)


@dataclass(frozen=True)
class Envelope:
    id: str
    message_id: str
    in_reply_to: str | None
    thread_id: str
    from_addr: str
    to_addr: str
    from_bot: str
    to_bot: str
    subject: str
    date: str
    hops: int
    size_bytes: int
    created_at: str
    content_type: str = "text/plain; charset=utf-8"
    headers_json: str = "{}"
    route: str = "local"
    verified: str = "instance"
    read_at: str | None = None
    read_by_session: str | None = None


@dataclass(frozen=True, kw_only=True)
class Letter(Envelope):
    body: str


def _envelopes():
    return select(*(letters.c[field.name] for field in fields(Envelope)))


def _ulid(now: datetime) -> str:
    # 48 bits of UTC milliseconds followed by 80 random bits, Crockford base32.
    value = (int(now.timestamp() * 1000) << 80) | secrets.randbits(80)
    return "".join("0123456789ABCDEFGHJKMNPQRSTVWXYZ"[(value >> shift) & 31] for shift in range(125, -1, -5))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _inherited_hops(conn: Connection, session_id: str, now: datetime) -> int:
    highest = conn.scalar(select(func.max(letters.c.hops)).where(
        letters.c.read_by_session == session_id, letters.c.read_at > (now - READ_WINDOW).isoformat(),
    ))
    return 0 if highest is None else highest + 1


def _unread_count(conn: Connection, bot: str) -> int:
    return conn.scalar(select(func.count()).select_from(letters).where(
        letters.c.to_bot == bot, letters.c.read_at.is_(None),
    ))


NOTICE_WAITING = "mail_notice_waiting"
NOTICE_DELIVERED = "mail_notice_delivered"


def _notice_id(bot: str) -> str:
    return f"mail_notice:{bot}"


def _arm_notice(conn: Connection, bot: str, date: str, *, empty_before: bool) -> None:
    # An arrival cannot re-arm a delivered notice until a read clears the
    # marker, or a purge has emptied the mailbox. Never store letter data here.
    stmt = insert(runtime_records).values(
        id=_notice_id(bot), record_type=NOTICE_WAITING, record_key=bot,
        payload_json="{}", created_at=date, updated_at=date,
    )
    if empty_before:
        stmt = stmt.on_conflict_do_update(index_elements=["id"], set_={
            "record_type": NOTICE_WAITING, "payload_json": "{}", "updated_at": date,
        })
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=["id"])
    conn.execute(stmt)


def _check_rates(conn: Connection, sender: str, recipient: str, now: datetime) -> None:
    # At capacity the Nth newest letter determines when that slot opens. Wait
    # for the last binding window, not merely the first failed check.
    hour, day = timedelta(hours=1), timedelta(days=1)
    sent = select(letters.c.date).where(letters.c.from_bot == sender).order_by(letters.c.date.desc())
    pair = sent.where(letters.c.to_bot == recipient)
    retry = 0
    for query, window, cap in ((sent, hour, SENDER_HOURLY), (sent, day, SENDER_DAILY), (pair, hour, PAIR_HOURLY)):
        date = conn.scalar(query.where(letters.c.date > (now - window).isoformat()).limit(1).offset(cap - 1))
        if date:
            retry = max(retry, math.ceil((datetime.fromisoformat(date) + window - now).total_seconds()))
    if retry:
        raise MailError("rate_limited", retry_after=retry)


def _sender(conn: Connection, session_id: str) -> str:
    handle = bot_handle_for_session_id(session_id)
    if not handle or not visible_bot_session_agent_id(conn, session_id):
        raise MailError("not_a_bot")
    return handle


class MailStore:
    """Use the shared engine and current configuration, never a supplied sender address."""

    def __init__(self, engine: Engine, config: V2Config | None = None):
        self.engine = engine
        self.config = config

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[Connection]:
        with self.engine.begin() as conn:
            if not mailbox_enabled(conn):
                raise MailError("mailbox_disabled")
            if write:
                # Off takes no writer slot. Recheck under the reservation before
                # any decision about Bots, parentage, limits or read state.
                reserve_write_lock(conn)
                if not mailbox_enabled(conn):
                    raise MailError("mailbox_disabled")
            yield conn

    def caller(self, session_id: str, *, owner: bool = False) -> str:
        """Gate before resolving a caller, including for envelope-only queries."""
        with self._connection() as conn:
            if owner:
                if session_id:
                    raise MailError("owner_only")
                return ""
            return _sender(conn, session_id)

    def create(self, session_id: str, to: str, subject: str, body: str, *, reply_to: str | None = None) -> Envelope:
        config = self.config or V2Config.load(recover=False)
        with self._connection(write=True) as conn:
            sender = _sender(conn, session_id)
            label = instance_label(config)
            target = Address.parse(to, label)
            if target.bot == sender:
                raise MailError("self_address")
            if target.bot in SYSTEM_BOT_HANDLES or not any(
                b.handle == target.bot and b.agent.enabled and b.agent.backend == BOT_BACKEND for b in list_bots_in(conn)
            ):
                raise MailError("unknown_bot")
            if len(body) > MAX_BODY_BYTES or len(subject) > MAX_SUBJECT_CHARS:
                raise MailError("too_large")
            size = len(body.encode("utf-8"))
            if size > MAX_BODY_BYTES or re.search(r"[\x00-\x1f\x7f\x85\u2028\u2029]", subject):
                raise MailError("too_large")

            now = _now()
            parent = None
            if reply_to is not None:
                parent = conn.execute(select(letters.c.message_id, letters.c.thread_id, letters.c.hops).where(
                    letters.c.id == reply_to, letters.c.to_bot == sender,
                )).first()
                if parent is None:
                    raise LookupError(reply_to)
            # Replying to an older thread must not reset a recent read's hop floor.
            hops = max(parent.hops + 1 if parent else 0, _inherited_hops(conn, session_id, now))
            if hops > MAX_HOPS:
                raise MailError("hop_limit", hops=hops)
            _check_rates(conn, sender, target.bot, now)
            unread = _unread_count(conn, target.bot)
            if unread >= MAX_UNREAD:
                raise MailError("mailbox_full")

            uid = _ulid(now)
            message_id = f"{uid}@{label}{_SUFFIX}"
            envelope = Envelope(
                id=uid, message_id=message_id, in_reply_to=parent.message_id if parent else None,
                thread_id=parent.thread_id if parent else message_id, hops=hops,
                from_addr=str(Address(sender, label)), to_addr=str(target), from_bot=sender, to_bot=target.bot,
                subject=subject, date=now.isoformat(), created_at=now.isoformat(), size_bytes=size,
            )
            conn.execute(letters.insert().values(**asdict(envelope), body=body))
            _arm_notice(conn, target.bot, envelope.date, empty_before=not unread)
            return envelope

    def unread_count(self, bot: str) -> int:
        with self._connection() as conn:
            return _unread_count(conn, bot)

    def inherited_hops(self, session_id: str) -> int:
        with self._connection() as conn:
            return _inherited_hops(conn, session_id, _now())

    def read_unread(self, bot: str, limit: int, session_id: str) -> list[Letter]:
        return self.read_batch(bot, limit, session_id)[0]

    def read_batch(self, bot: str, limit: int, session_id: str) -> tuple[list[Letter], int]:
        """Report the remaining count as of the same transaction that marked the batch."""
        query = select(letters).where(letters.c.read_at.is_(None)).order_by(letters.c.date, letters.c.id)
        return self._read(bot, session_id, query.limit(max(0, min(limit, READ_BATCH))))

    def read(self, bot: str, ids: Sequence[str], session_id: str) -> list[Letter]:
        """Explicit rereads also count toward the Session's recent reads."""
        return self._read(bot, session_id, select(letters).where(letters.c.id.in_(ids)), ids)[0]

    def _read(self, bot, session_id, query, ids=None) -> tuple[list[Letter], int]:
        with self._connection(write=True) as conn:
            if _sender(conn, session_id) != bot:
                raise MailError("not_a_bot")
            rows = {r.id: dict(r) for r in conn.execute(query.where(letters.c.to_bot == bot)).mappings()}
            if ids is not None and set(ids) != rows.keys():
                raise LookupError("Letter not found")
            if not rows:
                return [], 0
            mark = dict(read_at=_now().isoformat(), read_by_session=session_id)
            changed = conn.execute(letters.update().where(
                letters.c.id.in_(rows.keys()), letters.c.read_at.is_(None),
            ).values(**mark))
            if changed.rowcount:
                conn.execute(runtime_records.delete().where(runtime_records.c.id == _notice_id(bot)))
            # Rereads refresh the hop floor but cannot cancel unrelated new mail.
            rereads = [key for key, row in rows.items() if row["read_at"] is not None]
            if rereads:
                conn.execute(letters.update().where(letters.c.id.in_(rereads)).values(**mark))
            more = _unread_count(conn, bot) if ids is None else 0
            return [Letter(**(rows[key] | mark)) for key in (ids if ids is not None else rows)], more

    def list_for(
        self, bot: str, *, unread: bool = False, sent: bool = False, limit: int = 50, letter_id: str | None = None,
    ) -> list[Envelope]:
        with self._connection() as conn:
            query = _envelopes().where((letters.c.from_bot if sent else letters.c.to_bot) == bot)
            if letter_id is not None:
                query = query.where(letters.c.id == letter_id)
            if unread:
                query = query.where(letters.c.read_at.is_(None))
            query = query.order_by(letters.c.date.desc(), letters.c.id.desc()).limit(max(0, limit))
            return [Envelope(**row) for row in conn.execute(query).mappings()]

    def log(self, *, bot: str | None = None, limit: int = 50, full: bool = False) -> list[Envelope]:
        with self._connection() as conn:
            query = select(letters) if full else _envelopes()
            if bot is not None:
                # Disjoint because self-mail is forbidden. Merge two ordered index walks.
                query = union_all(query.where(letters.c.to_bot == bot), query.where(letters.c.from_bot == bot))
            query = query.order_by(letters.c.date.desc(), letters.c.id.desc()).limit(max(0, limit))
            record = Letter if full else Envelope
            return [record(**row) for row in conn.execute(query).mappings()]

    def purge(self, older_than_days: int) -> int:
        with self._connection(write=True) as conn:
            if type(older_than_days) is not int or older_than_days <= 0:
                raise ValueError("Expected positive days")
            cutoff = (_now() - timedelta(days=older_than_days)).isoformat()
            return conn.execute(letters.delete().where(letters.c.date < cutoff)).rowcount
