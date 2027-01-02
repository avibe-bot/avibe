"""Instance-local Bot mail. Synchronous store: call off the controller loop."""

from __future__ import annotations

import math
import re
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from typing import Iterator
from urllib.parse import urlsplit

from sqlalchemy import and_, case, func, literal_column, select, union_all
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from config.v2_config import V2Config
from core import mail_failures, mail_names
from core.bots import BOT_BACKEND, is_valid_handle, list_bots_in
from storage.agent_session_rows import bot_handle_for_session
from storage.agent_session_rows import SYSTEM_BOT_HANDLES, reserve_write_lock, visible_bot_session_agent_id
from storage.db import _is_sqlite_busy
from storage.models import mail_friend_work, mail_letters as letters, mail_numbers, mail_open_limits, mail_outbox, mail_peer_refs, mail_sending, runtime_records, session_turns

MAX_BODY_BYTES = 32 * 1024
MAX_SUBJECT_CHARS = 200
MAX_HOPS = 6
SENDER_HOURLY = 30
SENDER_DAILY = 200
PAIR_HOURLY = 10
PAIR_DAILY = 60  # Between his own Avibes the day of the sender alone holds: two that work together write more than that.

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


#: What avibe.bot says of a letter of ours that it had taken.
RELAY_NOTES = frozenset({"refused", "no_such_bot", "unverified_sender", "unreadable", "expired", "key_replaced", "avibe_gone"})
#: What Amazon said of an ordinary mail, or did not take. A fact, however often it was tried before.
SENDING_NOTES = frozenset({"not_accepted", "no_such_address", "rejected", "not_taken", "virus", "known_dead", "complained"})


def came_back(reason: str | None, why: str | None) -> str | None:
    """Of what was not taken Amazon names two itself, and with these somebody can do something. Looked at where it is told: an older version on the same data knows only `not_taken`."""
    return {"MessageTooLarge": "too_large_there", "AttachmentRejected": "file_refused_there"}.get(why or "", reason) if reason == "not_taken" else reason


UNCERTAIN = frozenset({"not_confirmed", "expired", "avibe_gone", "unknown", "missing_receipt"})


#: What has not left: it waits for its turn, for a friend's new key, for its user, or for its files. Whatever ends one of these ends all of them.
NOT_GONE = ("waiting", "held", "asks", "files")
PAGE = "html"  # Beside an ordinary mail of ours, in the work table under the pairing: what it looks like to his user and to whoever gets it.


def outbox_end(conn: Connection, where, reason: str | None, *, taken: bool = False, ends=None, **values) -> None:
    """End one or many receipts and change the sender's unseen set under the same writer."""
    c = mail_outbox.c
    # Only crossing the failed boundary changes membership. In particular, a
    # late note refining not_confirmed cannot re-arm an already listed failure.
    crossing = c.state == "failed" if reason is None else c.state != "failed"
    affected = select(letters.c.from_bot, letters.c.id, letters.c.date).join(mail_outbox, c.row_id == letters.c.id).where(
        where, crossing, letters.c.route == "outgoing")
    stamp = _now().isoformat() if reason is not None else None
    if reason is not None:
        affected = affected.join(mail_numbers, mail_numbers.c.row_id == letters.c.id)
    else:
        from core.mail_enclosed import unfetched

        affected = affected.where(~unfetched(letters.c))  # That it arrived after all says nothing of its files: that nobody fetched them is still to be told.
    mail_failures.reconcile(conn, affected, failed_at=stamp)
    state = "failed" if reason is not None else "taken" if taken else "accepted"
    # The seven days restart on a change of visible outcome, not on a refinement
    # within it. A late delivery clears the deadline even after the notice was seen.
    changed = crossing
    if reason is not None:
        uncertain = reason in UNCERTAIN
        if reason not in RELAY_NOTES | SENDING_NOTES:
            reason = case((c.attempted_at.is_not(None), "not_confirmed"), else_=reason)
            uncertain = reason.in_(UNCERTAIN)
        changed |= c.reason.in_(UNCERTAIN) != uncertain
    rows = select(c.row_id).where(where, changed)
    end = case(ends, value=mail_numbers.c.row_id, else_=stamp) if ends else stamp
    conn.execute(mail_numbers.update().where(mail_numbers.c.row_id.in_(rows)).values(ended_at=end))
    updated = conn.execute(mail_outbox.update().where(where).values(state=state, reason=reason, sealed=None,
                                                                    sealed_for=None, sealed_at=None, **values))
    if updated.rowcount:
        conn.execution_options(mail_friends_changed=True)


@dataclass(frozen=True)
class Outgoing:
    state: str
    reason: str | None
    queued_at: str
    row_id: str
    waiting_since: str
    attempted_at: str | None = None
    stranger: bool = False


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
        receipts = conn.execute(select(c.state, c.reason, c.queued_at, c.row_id, c.waiting_since, c.attempted_at,
                                       func.coalesce(c.stranger, False))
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


def _telling():
    """Unread letters that wake their reader. A stranger's does not."""
    return and_(_unread(), letters.c.stranger.is_(None))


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


def numbered(bot, incoming, *, live=False):
    """The Bot's list and notice scope. Owner history also includes earlier, unnumbered rows."""
    c = letters.c
    query = select(c.id).join_from(letters, mail_numbers, c.id == mail_numbers.c.row_id)
    if incoming:
        return query.where(c.route == "incoming", c.to_bot == bot)
    # For the plain outbox, seek the candidate IDs, not the sender's entire history.
    sender = literal_column("+mail_letters.from_bot") if live else c.from_bot
    return query.where(c.route == "outgoing", sender == bot).join(mail_outbox, mail_outbox.c.row_id == c.id)


def _unread_count(conn: Connection, bot: str) -> int:
    return conn.scalar(numbered(bot, True).where(_telling()).with_only_columns(func.count()))


def _unread_outside(conn: Connection, bot: str) -> tuple[int, int]:
    """How many of them came by ordinary mail, and how many of those from a domain that offers no proof."""
    unproven = func.json_extract(letters.c.outside, "$.proof") == "no_rule"
    query = numbered(bot, True).where(_telling(), letters.c.outside.is_not(None))
    return tuple(conn.execute(query.with_only_columns(func.count(), func.count().filter(unproven))).one())


def _has_unread(conn: Connection, bot: str) -> bool:
    return bool(conn.scalar(numbered(bot, True).where(_telling()).limit(1)))


def strangers_at_start(engine: Engine, session_id: str, turn: str, attempt: str) -> int:
    """How many letters of strangers wait as this Turn starts. They woke nobody."""
    if not session_id:
        return 0
    with engine.connect() as conn:
        bot = bot_handle_for_session(conn, session_id)
        if not bot:
            return 0
        t = session_turns.c
        if not mail_names.strangers_released(conn) or not conn.scalar(select(t.id).filter_by(
                id=turn, session_id=session_id, start_attempt_id=attempt)):
            return 0
        waiting = numbered(bot, True).where(_unread(), letters.c.stranger.is_not(None))
        return conn.scalar(waiting.with_only_columns(func.count()))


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


def _check_rates(conn: Connection, sender: str, recipient: str, now: datetime, *, peer_match, own: bool = False) -> None:
    # At capacity the Nth newest letter determines when that slot opens. Wait
    # for the last binding window, not merely the first failed check.
    hour, day = timedelta(hours=1), timedelta(days=1)
    sent = select(letters.c.date).where(_sent(sender)).order_by(letters.c.date.desc())
    pair = sent.where(letters.c.route == "outgoing", peer_match, letters.c.to_bot == recipient)
    retry, whole = 0, None
    windows = [(sent, hour, SENDER_HOURLY, None), (sent, day, SENDER_DAILY, None)]
    if recipient:  # Else the directory has still to say who that is, and it is asked again then.
        full = SENDER_DAILY if own else PAIR_DAILY
        windows += [(pair, hour, PAIR_HOURLY, None), (pair, day, full, full)]
    for query, window, cap, told in windows:
        date = conn.scalar(query.where(letters.c.date > (now - window).isoformat(), letters.c.date <= now.isoformat()).limit(1).offset(cap - 1))
        if date and (wait := math.ceil((datetime.fromisoformat(date) + window - now).total_seconds())) >= retry:
            retry, whole = wait, told
    if retry:
        # ``day``: so many to this one alone within a day. The two have been at it, and their people may want to know.
        raise MailError("rate_limited", retry_after=retry, **(dict(day=whole) if whole else {}))


def _sender(conn: Connection, session_id: str) -> str:
    handle = bot_handle_for_session(conn, session_id)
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

    def require_writer(self, session_id: str) -> str:
        with self._connection(history=True) as conn:
            bot = _sender(conn, session_id)
            if not mail_names.writer(conn, bot):
                raise MailError("no_own_mailbox")
            return bot

    def acknowledge_failure(self, bot: str, session_id: str, row_id: str) -> None:
        # A direct submission receipt already told its sender about this failure.
        # Never hide that answer behind a busy writer or acknowledge another row.
        try:
            with self._connection(write=True, history=True) as conn:
                if _sender(conn, session_id) != bot:
                    raise MailError("not_a_bot")
                mail_failures.forget(conn, bot, [row_id])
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
                                                 c.state.in_(NOT_GONE) | recent | uncertain).exists()
                expired &= ~pending
                deletable = peers.where(~pending)
                mail_failures.reconcile(conn, select(letters.c.from_bot, letters.c.id, letters.c.date).where(
                    expired, letters.c.route == "outgoing"))
                from core import mail_quiet
                mail_quiet.forget(conn, deletable.where(letters.c.quiet.is_not(None) | letters.c.stranger.is_not(None)))
                conn.execute(mail_numbers.delete().where(mail_numbers.c.row_id.in_(deletable)))
                conn.execute(mail_peer_refs.delete().where(mail_peer_refs.c.row_id.in_(deletable)))
                conn.execute(mail_sending.delete().where(mail_sending.c.row_id.in_(deletable)))
                left = select(mail_sending.c.row_id).where(mail_sending.c.row_id == mail_friend_work.c.slot).exists()  # Also what an older version has left behind.
                conn.execute(mail_friend_work.delete().where(mail_friend_work.c.kind == PAGE, ~left))
                conn.execute(mail_outbox.delete().where(mail_outbox.c.row_id.in_(deletable)))
            return conn.execute(letters.delete().where(expired)).rowcount
