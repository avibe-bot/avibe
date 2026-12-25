"""Instance-local Bot mail. Synchronous store: call off the controller loop."""

from __future__ import annotations

import math
import re
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from typing import Iterator, Sequence
from urllib.parse import urlsplit

from sqlalchemy import and_, case, func, select, union_all
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from config.v2_config import V2Config
from core import mail_failures, mail_names
from core.bots import BOT_BACKEND, bot_handle_for_session_id, is_valid_handle, list_bots_in
from core.ulid import ulid
from storage.agent_session_rows import SYSTEM_BOT_HANDLES, reserve_write_lock, visible_bot_session_agent_id
from storage.db import _is_sqlite_busy
from storage.models import mail_letters as letters, mail_numbers, mail_open_limits, mail_outbox, mail_peer_refs, runtime_records

MAX_BODY_BYTES = 32 * 1024
MAX_SUBJECT_CHARS = 200
MAX_HOPS = 6
SENDER_HOURLY = 30
SENDER_DAILY = 200
PAIR_HOURLY = 10
MAX_UNREAD = 200
READ_BATCH = 5

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SUFFIX = ".avibe.email"


class MailError(ValueError):
    def __init__(self, code: str, *, retry_after: int | None = None, hops: int | None = None, **details):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.hops = hops
        self.details = details


def mailbox_enabled(conn: Connection) -> bool:
    try:
        return mail_names.letters_released(conn) and mail_names.open_generation(conn) is not None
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
            try:
                mail_names.check_name(self.bot)
            except mail_names.Refused:
                raise MailError("unknown_bot") from None

    def __str__(self) -> str:
        return f"{self.bot}@{self.label}{_SUFFIX}"

    @classmethod
    def parse(cls, text: str, current_label: str = "local") -> Address:
        """Expand a local handle, never a bare domain."""
        bot, at, domain = text.partition("@")
        if not at:
            if not text.endswith(_SUFFIX):
                return cls(text, current_label)
            raise MailError("bare_avibe", to=text)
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
    quiet: str | None = None


@dataclass(frozen=True, kw_only=True)
class Letter(Envelope):
    body: str


RELAY_NOTES = frozenset({"refused", "no_such_bot", "unverified_sender", "unreadable", "expired", "key_replaced"})


UNCERTAIN = frozenset({"not_confirmed", "expired", "unknown", "missing_receipt"})


def outbox_end(conn: Connection, where, reason: str | None, *, taken: bool = False, ends=None, **values) -> None:
    """End one or many receipts and change the sender's unseen set under the same writer."""
    c = mail_outbox.c
    # Only crossing the failed boundary changes membership. In particular, a
    # late note refining not_confirmed cannot re-arm an already listed failure.
    crossing = c.state == "failed" if reason is None else c.state != "failed"
    affected = select(letters.c.from_bot, letters.c.id, letters.c.date).join(mail_outbox, c.row_id == letters.c.id).where(
        where, crossing, letters.c.route == "outgoing")
    stamp = _now().isoformat() if reason is not None else None
    mail_failures.reconcile(conn, affected, failed_at=stamp)
    state = "failed" if reason is not None else "taken" if taken else "accepted"
    # The seven days restart on a change of visible outcome, not on a refinement
    # within it. A late delivery clears the deadline even after the notice was seen.
    changed = crossing
    if reason is not None:
        uncertain = reason in UNCERTAIN
        if reason not in RELAY_NOTES:
            reason = case((c.attempted_at.is_not(None), "not_confirmed"), else_=reason)
            uncertain = reason.in_(UNCERTAIN)
        changed |= c.reason.in_(UNCERTAIN) != uncertain
    rows = select(c.row_id).where(where, changed)
    end = case(ends, value=mail_numbers.c.row_id, else_=stamp) if ends else stamp
    conn.execute(mail_numbers.update().where(mail_numbers.c.row_id.in_(rows)).values(ended_at=end))
    conn.execute(mail_outbox.update().where(where).values(state=state, reason=reason, sealed=None,
                                                         sealed_for=None, sealed_at=None, **values))


@dataclass(frozen=True)
class Outgoing:
    state: str
    reason: str | None
    queued_at: str
    row_id: str
    waiting_since: str
    attempted_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class OutgoingEnvelope(Envelope):
    outgoing: Outgoing


@dataclass(frozen=True, kw_only=True)
class OutgoingLetter(Letter):
    outgoing: Outgoing


def _history(conn: Connection, query, *, full: bool = False) -> list[Envelope]:
    rows = conn.execute(query).mappings().all()
    ids = [r.id for r in rows if r.route == "outgoing"]
    status = {}
    c = mail_outbox.c
    for start in range(0, len(ids), 500):
        receipts = conn.execute(select(c.state, c.reason, c.queued_at, c.row_id, c.waiting_since, c.attempted_at)
                                .where(c.row_id.in_(ids[start:start + 500])))
        status.update((r.row_id, Outgoing(*r)) for r in receipts)
    result = []
    for row in rows:
        if row.route == "outgoing":
            cls = OutgoingLetter if full else OutgoingEnvelope
            receipt = status.get(row.id, Outgoing("failed", "missing_receipt", row.date, row.id, row.date))
            result.append(cls(**_project(row), outgoing=receipt))
        else:
            result.append((Letter if full else Envelope)(**_project(row)))
    return result


def _envelopes(*, full: bool = False):
    # Peer evidence is private to the exchange; preserve the local API shape.
    return select(*(letters.c[field.name] for field in fields(Letter if full else Envelope)))


def _project(row) -> dict:
    # Remote handles on disk are qualified with the stable instance ID. Even a
    # handle-only reader must never give a local namesake the other end's mail.
    data = dict(row)
    for side in ("from_bot", "to_bot"):
        data[side] = data[side].partition("@")[0]
    return data


def _unread():
    return and_(letters.c.read_at.is_(None), letters.c.quiet.is_(None))


def _inbox(bot: str):
    return and_(letters.c.to_bot == bot, letters.c.route.in_(("local", "incoming")))


def _sent(bot: str):
    return and_(letters.c.from_bot == bot, letters.c.route.in_(("local", "outgoing")))


def _recipient_enabled(conn: Connection, bot: str) -> bool:
    return bot not in SYSTEM_BOT_HANDLES and any(
        b.handle == bot and b.agent.enabled and b.agent.backend == BOT_BACKEND for b in list_bots_in(conn)
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _unread_count(conn: Connection, bot: str, *, local_only: bool = False) -> int:
    query = select(func.count()).select_from(letters).where(_inbox(bot), _unread())
    if local_only:
        query = query.where(letters.c.route == "local")
    return conn.scalar(query)


def _has_unread(conn: Connection, bot: str) -> bool:
    return bool(conn.scalar(select(letters.c.id).where(_inbox(bot), _unread()).limit(1)))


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


def _check_rates(conn: Connection, sender: str, recipient: str, now: datetime, *, peer_match=None) -> None:
    # At capacity the Nth newest letter determines when that slot opens. Wait
    # for the last binding window, not merely the first failed check.
    hour, day = timedelta(hours=1), timedelta(days=1)
    sent = select(letters.c.date).where(_sent(sender)).order_by(letters.c.date.desc())
    target = letters.c.route == "local" if peer_match is None else (letters.c.route == "outgoing") & peer_match
    pair = sent.where(target, letters.c.to_bot == recipient)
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


@contextmanager
def transaction(engine: Engine, *, durable: bool = False, outer=None) -> Iterator[Connection]:
    """Coalesce change hints per transaction and never publish one on rollback."""
    with outer or nullcontext(), engine.connect() as conn:
        # The exchange already uses synchronous=FULL. On macOS ask SQLite for
        # the stronger device flush only across this commit, never for the pool.
        restore = False
        try:
            with conn.begin():
                if durable and sys.platform == "darwin" and not conn.exec_driver_sql("PRAGMA fullfsync").scalar_one():
                    restore = True
                    conn.exec_driver_sql("PRAGMA fullfsync=ON")
                yield conn
                options = conn.get_execution_options()
                wake = options.get("mail_notice_wake") and mailbox_enabled(conn)
        finally:
            if restore and not conn.invalidated:
                try:
                    conn.exec_driver_sql("PRAGMA fullfsync=OFF")
                except BaseException:
                    conn.invalidate()
                    raise
    if options.get("mail_friends_changed"):
        from core.inbox_events import publish_mail_friends_updated
        publish_mail_friends_updated()
    if options.get("mailboxes_changed"):
        from core.inbox_events import publish_mailboxes_updated
        publish_mailboxes_updated()
    if wake:
        from core.mail_notice import wake_lane
        wake_lane()


class MailStore:
    """Use the shared engine and current configuration, never a supplied sender address."""

    def __init__(self, engine: Engine, config: V2Config | None = None):
        self.engine = engine
        self.config = config

    @contextmanager
    def _connection(self, *, write: bool = False, history: bool = False, durable: bool = False) -> Iterator[Connection]:
        def check(conn: Connection) -> None:
            if not mail_names.letters_released(conn):
                raise MailError("mailbox_disabled")
            if not history and mail_names.open_generation(conn) is None:
                raise MailError("no_own_mailbox")

        with transaction(self.engine, durable=durable) as conn:
            check(conn)
            if write:
                # Off takes no writer slot. Recheck under the reservation before
                # any decision about Bots, parentage, limits or read state.
                reserve_write_lock(conn)
                check(conn)
            yield conn

    def caller(self, session_id: str, *, owner: bool = False, history: bool = False) -> str:
        """Gate before resolving a caller, including for envelope-only queries."""
        with self._connection(history=history) as conn:
            if owner:
                if session_id:
                    raise MailError("owner_only")
                return ""
            return _sender(conn, session_id)

    def addresses(self, session_id: str) -> list[dict]:
        with self._connection(history=True) as conn:
            bot = _sender(conn, session_id)
            own = [r for r in mail_names.mailbox(conn, bot)["names"] if r["closed_at"] is None]
        if not own:
            return []
        label = instance_label(self.config or V2Config.load(recover=False))
        return [{"name": row["name"], "address": f"{row['name']}@{label}", "note": row["note"],
                 "writes_from": row["writes_from"]} for row in own]

    def require_writer(self, session_id: str) -> str:
        with self._connection(history=True) as conn:
            bot = _sender(conn, session_id)
            if not mail_names.writer(conn, bot):
                raise MailError("no_own_mailbox")
            return bot

    def create(self, session_id: str, to: str, subject: str, body: str, *, reply_to: str | None = None) -> Envelope:
        config = self.config or V2Config.load(recover=False)
        with self._connection(write=True, history=True) as conn:
            sender = _sender(conn, session_id)
            if not mail_names.writer(conn, sender):
                raise MailError("no_own_mailbox")
            label = instance_label(config)
            target = Address.parse(to, label)
            # A local reply supplies the parent's bare handle, not a name to resolve again.
            if "@" in to:
                recipient = mail_names.local_recipient(conn, target.bot)
                if recipient is None:
                    raise MailError("unknown_bot")
                target = Address(recipient, target.label)
            if target.bot == sender:
                raise MailError("self_address")
            if not _recipient_enabled(conn, target.bot):
                raise MailError("unknown_bot")
            if len(body) > MAX_BODY_BYTES or len(subject) > MAX_SUBJECT_CHARS:
                raise MailError("too_large")
            size = len(body.encode("utf-8"))
            if size > MAX_BODY_BYTES or re.search(r"[\x00-\x1f\x7f\x85\u2028\u2029]", subject):
                raise MailError("too_large")

            now = _now()
            parent = None
            if reply_to is not None:
                parent = conn.execute(select(letters.c.message_id, letters.c.thread_id, letters.c.hops, letters.c.route).where(
                    letters.c.id == reply_to, letters.c.to_bot == sender,
                )).first()
                if parent and parent.route == "incoming":
                    raise MailError("reply_address", to=to)
                if parent is None or parent.route != "local":
                    raise LookupError(reply_to)
            hops = parent.hops + 1 if parent else 0
            if hops > MAX_HOPS:
                raise MailError("hop_limit", hops=hops)
            _check_rates(conn, sender, target.bot, now)
            unread = _unread_count(conn, target.bot, local_only=True)
            if unread >= MAX_UNREAD:
                raise MailError("mailbox_full")
            empty_before = not unread and not _has_unread(conn, target.bot)

            uid = ulid(now)
            message_id = f"{uid}@{label}{_SUFFIX}"
            envelope = Envelope(
                id=uid, message_id=message_id, in_reply_to=parent.message_id if parent else None,
                thread_id=parent.thread_id if parent else message_id, hops=hops,
                from_addr=str(Address(sender, label)), to_addr=str(target), from_bot=sender, to_bot=target.bot,
                subject=subject, date=now.isoformat(), created_at=now.isoformat(), size_bytes=size,
            )
            conn.execute(letters.insert().values(**asdict(envelope), body=body))
            _arm_notice(conn, target.bot, envelope.date, empty_before=empty_before)
            return envelope

    def unread_count(self, bot: str) -> int:
        with self._connection() as conn:
            return _unread_count(conn, bot)

    def read_unread(self, bot: str, limit: int, session_id: str) -> list[Letter]:
        return self.read_batch(bot, limit, session_id)[0]

    def read_batch(self, bot: str, limit: int, session_id: str) -> tuple[list[Letter], int]:
        """Report the remaining count as of the same transaction that marked the batch."""
        query = _envelopes(full=True).where(_unread()).order_by(letters.c.date, letters.c.id)
        return self._read(bot, session_id, query.limit(max(0, min(limit, READ_BATCH))))

    def read(self, bot: str, ids: Sequence[str], session_id: str) -> list[Letter]:
        """An explicit read records who read the letter, never a reply relationship."""
        query = _envelopes(full=True).where(letters.c.id.in_(ids))
        return self._read(bot, session_id, query, ids)[0]

    def _read(self, bot, session_id, query, ids=None) -> tuple[list[Letter], int]:
        with self._connection(write=True, history=True) as conn:
            if _sender(conn, session_id) != bot:
                raise MailError("not_a_bot")
            rows = {r.id: _project(r) for r in conn.execute(query.where(_inbox(bot))).mappings()}
            if ids is not None and set(ids) != rows.keys():
                raise LookupError("Letter not found")
            if not rows:
                return [], 0
            mark = dict(read_at=_now().isoformat(), read_by_session=session_id)
            changed = conn.execute(letters.update().where(
                letters.c.id.in_(rows.keys()), letters.c.read_at.is_(None),
            ).values(**mark))
            if changed.rowcount and any(r["quiet"] is None and r["read_at"] is None for r in rows.values()):
                conn.execute(runtime_records.delete().where(runtime_records.c.id == _notice_id(bot)))
            # Rereads refresh the hop floor but cannot cancel unrelated new mail.
            rereads = [key for key, row in rows.items() if row["read_at"] is not None]
            if rereads:
                conn.execute(letters.update().where(letters.c.id.in_(rereads)).values(**mark))
            more = _unread_count(conn, bot) if ids is None else 0
            return [Letter(**(rows[key] | mark)) for key in (ids if ids is not None else rows)], more

    def list_for(
        self, bot: str, *, unread: bool = False, sent: bool = False, limit: int = 50, letter_id: str | None = None,
        session_id: str | None = None,
    ) -> list[Envelope]:
        acknowledge = sent and session_id is not None
        with self._connection(history=True) as conn:
            if acknowledge and _sender(conn, session_id) != bot:
                raise MailError("not_a_bot")
            query = _envelopes().where(_sent(bot) if sent else _inbox(bot))
            if letter_id is not None:
                query = query.where(letters.c.id == letter_id)
            if unread:
                query = query.where(_unread())
            # The notice points to these results, including failures that took
            # longer to arrive than the newest page took to fill.
            priority, stale = mail_failures.pending(conn, bot, limit) if acknowledge else ([], [])
            first = {}
            for start in range(0, len(priority), 500):
                page = _history(conn, query.where(letters.c.id.in_(priority[start:start + 500])))
                first.update((row.id, row) for row in page if isinstance(row, OutgoingEnvelope)
                             and row.outgoing.state == "failed")
            rows = [first[uid] for uid in priority if uid in first]
            if len(rows) < limit:
                recent = query.order_by(letters.c.date.desc(), letters.c.id.desc()).limit(limit)
                rows.extend(row for row in _history(conn, recent) if row.id not in first)
                rows = rows[:limit]
        if first or stale:
            self.acknowledge_failures(bot, session_id, list(first), listed=True, stale=stale)
        return rows

    def acknowledge_failures(self, bot: str, session_id: str, ids: list[str], *, listed: bool, stale=()) -> None:
        # A writer is needed only for these specific results. Never hide the
        # answer behind a busy writer or clear a different, later failure.
        try:
            with self._connection(write=True, history=True) as conn:
                if _sender(conn, session_id) != bot:
                    raise MailError("not_a_bot")
                mail_failures.forget(conn, bot, ids, listed=listed, stale=stale)
        except OperationalError as exc:
            if not _is_sqlite_busy(exc) and str(exc.orig) != "attempt to write a readonly database":
                raise

    def log(self, *, bot: str | None = None, limit: int = 50, full: bool = False) -> list[Envelope]:
        with self._connection(history=True) as conn:
            query = _envelopes(full=full)
            if bot is not None:
                # Only local ends participate. This also keeps the two index walks disjoint.
                query = union_all(query.where(_inbox(bot)), query.where(_sent(bot)))
            query = query.order_by(letters.c.date.desc(), letters.c.id.desc()).limit(max(0, limit))
            return _history(conn, query, full=full)

    def purge(self, older_than_days: int) -> int:
        with self._connection(write=True, history=True) as conn:
            if type(older_than_days) is not int or older_than_days <= 0:
                raise ValueError("Expected positive days")
            cutoff = (_now() - timedelta(days=older_than_days)).isoformat()
            # Drop retry material and wire references with their letters. The
            # replay ledger and sealed holds are not mailbox history.
            expired = letters.c.date < cutoff
            peers = select(letters.c.id).where(expired, letters.c.route != "local")
            if conn.scalar(peers.limit(1)):
                c = mail_outbox.c
                # Keep the receipt for 14 relay days plus seven for a failure note.
                now = _now()
                recent = (c.state == "accepted") & (c.accepted_at > (now - timedelta(days=21)).isoformat())
                # A lost response or a local expiry may still have news due.
                deadlines = mail_open_limits.c
                uncertain = select(deadlines.entry_id).where(
                    deadlines.backend_origin == c.backend_origin, deadlines.local_instance_id == c.local_instance_id,
                    deadlines.kind == "note", deadlines.entry_id == c.letter_id, deadlines.expires_at > now.isoformat(),
                ).exists()
                pending = select(c.row_id).where(c.row_id == letters.c.id,
                                                 c.state.in_(("waiting", "held")) | recent | uncertain).exists()
                expired &= ~pending
                deletable = peers.where(~pending)
                mail_failures.reconcile(conn, select(letters.c.from_bot, letters.c.id, letters.c.date).where(
                    expired, letters.c.route == "outgoing"))
                from core import mail_quiet
                mail_quiet.forget(conn, deletable.where(letters.c.quiet.is_not(None)))
                conn.execute(mail_numbers.delete().where(mail_numbers.c.row_id.in_(deletable)))
                conn.execute(mail_peer_refs.delete().where(mail_peer_refs.c.row_id.in_(deletable)))
                conn.execute(mail_outbox.delete().where(mail_outbox.c.row_id.in_(deletable)))
            return conn.execute(letters.delete().where(expired)).rowcount
