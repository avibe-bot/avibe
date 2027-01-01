"""Ordinary mail, as avibe.bot's gateway hands it over: one mail is one sealed letter of kind 2.

Mail contract, part C (C3, C4, C6). Who wrote it, and whether that is proven, is the gateway's
word and never the mail's. Nothing a mail names is fetched here, and no file is opened.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from uuid import uuid4

from sqlalchemy import func, select

from core import mail, mail_fetch, mail_files, mail_friends, mail_names, mail_quiet, mail_threads
from core.mail import Envelope
from core.mail_content import _UTC, _unique
from core.mail_html import clean
from core.ulid import ulid
from storage.agent_messages import reserve_number
from storage.models import (
    mail_decisions as decisions, mail_known, mail_letters as letters, mail_numbers, mail_open_limits as limits, mail_peer_refs as refs,
)

logger = logging.getLogger(__name__)
# The public halves of the gateway's two signing keys: the one in use, and the spare its owner keeps. No other seal is taken.
GATEWAY_KEYS: frozenset[str] = frozenset({
    "4uH6RIoNxz0WWbmfEXVOzNejJTXANA_jQyU-jpVHLCA",
    "h90Wjp9qJBai8TBUMtPAmMePyMmm4TaeZIk6hRsDC48",
})
GATEWAY = "smtp.avibe.email"
NOBODY = "unknown@unknown.invalid"  # A mail that names no usable sender. No such domain can exist.
UNPROVEN_WAKES = 3  # A day, for one partner, by all known people whose domain offers no proof.

_HEAD, _TEXT, _FILES, _ALL = 16_380, 65_536, 10, 1_048_576
LARGE, PIECE = 25_165_824, 983_040  # Of all files of one mail that do not fit into the letter; of such a file in one piece.
_FIELDS = frozenset(("v type name label from from_name proof spam virus auto subject date message_id text cut "
                     "files missing more").split())
_THREADS = frozenset({"refs", "reply_to"})  # What the mail answers, and where he would like the answer. Only from an avibe.bot that knows we know them.
REFERENCE = re.compile(r"(?=.{1,255}\Z)<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,128}@[A-Za-z0-9.-]{1,128}>\Z", re.A)
_LATER = frozenset({"later", "place", "left_at"})  # Large files that wait at avibe.bot (C4b). A letter without them has none of these.
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_DIGEST = re.compile(r"[A-Za-z0-9_-]{43}")
_LOCAL = re.compile(r"(?=.{1,64}\Z)[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*\Z", re.I | re.A)
_DOMAIN = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z", re.A)
_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,48}/[a-z0-9][a-z0-9!#$&^_.+-]{0,48}\Z", re.A)
_NAME = re.compile(r"[\x21-\x7e]{1,64}\Z")
_VERDICTS = frozenset({"pass", "fail", "unknown"})


def domain_address(text: str) -> tuple[str, str] | None:
    """The two halves of an ordinary address, lower case. None for one that is ours, or none at all."""
    name, _, domain = text.lower().rpartition("@")
    if len(text) > 254 or not _LOCAL.match(name) or not _DOMAIN.match(domain) or (f".{domain}").endswith(mail._SUFFIX):
        return None
    return name, domain


def person(address: str) -> str:
    """Whom a block means: the address without case and without what stands behind a plus."""
    name, _, domain = address.lower().rpartition("@")
    return f"{name.partition('+')[0] or name}@{domain}"


def _line(value: object, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError
    kept = "".join(" " if ch.isspace() else ch for ch in clean(value) if unicodedata.category(ch) != "Cs")
    return " ".join(kept.split())[:limit]


def _count(value: object, limit: int) -> int:
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError
    return value


@dataclass(frozen=True)
class File:
    name: str
    type: str
    data: bytes

    @cached_property
    def sum(self) -> bytes:
        """Once for each file, however often it is asked: 25 MB take a moment, and where a mail is written down the one writer is held."""
        return hashlib.sha256(self.data).digest()


@dataclass(frozen=True)
class OutsideLetter:
    name: str
    label: str
    sender: str | None
    sender_name: str | None
    proof: str
    spam: str
    virus: str
    subject: str
    date: str
    message_id: str | None
    text: str
    cut: bool
    files: tuple[File, ...]
    missing: tuple[tuple[str, int | None], ...]
    more: int
    later: tuple[dict, ...] = ()
    place: str | None = None
    left_at: str | None = None
    auto: bool = False
    refs: tuple[str, ...] = ()
    reply_to: str | None = None


def parse_outside(data: bytes) -> OutsideLetter:
    """Raise ValueError for whatever the contract does not allow. Words are cleaned once more, not refused."""
    if not 4 < len(data) <= _ALL:
        raise ValueError
    size = int.from_bytes(data[:4], "big")
    if size > _HEAD or 4 + size > len(data):
        raise ValueError
    head = json.loads(data[4:4 + size].decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(head, dict) or not _FIELDS <= head.keys() or head.keys() - _FIELDS not in (set(), _LATER, _THREADS, _LATER | _THREADS) or type(head["v"]) is not int or head["v"] != 1
            or head["type"] != "outside"):
        raise ValueError
    sender = head["from"]
    if (not isinstance(head["name"], str) or not _NAME.match(head["name"]) or not isinstance(head["label"], str)
            or not mail._LABEL.fullmatch(head["label"]) or head["label"] == "local" or sender is not None and (not isinstance(sender, str) or not domain_address(sender))
            or head["proof"] not in ("domain", "no_rule", "failed", "none") or sender is None and head["proof"] != "none"
            or head["spam"] not in _VERDICTS or head["virus"] not in _VERDICTS
            or type(head["auto"]) is not bool or type(head["cut"]) is not bool
            or not isinstance(head["date"], str) or not _UTC.fullmatch(head["date"])
            or type(head["files"]) is not list or len(head["files"]) > _FILES
            or type(head["missing"]) is not list or len(head["missing"]) > _FILES):
        raise ValueError
    datetime.fromisoformat(head["date"][:19])
    proof = head["proof"]
    if sender is not None:
        name, _, domain = sender.rpartition("@")
        # Our own word for "no usable sender" is nobody's address, whoever writes under it.
        sender, proof = (None, "none") if person(sender) == NOBODY else (f"{name}@{domain.lower()}", proof)
    message_id = head["message_id"]
    if message_id is not None and (not isinstance(message_id, str) or not re.fullmatch(r"[\x21-\x7e]{1,255}", message_id)):
        raise ValueError
    at = 4 + size + _count(head["text"], _TEXT)
    text = clean(data[4 + size:at].decode("utf-8"))  # What its user cannot see is not for the partner alone.
    files = []
    for item in head["files"]:
        if not isinstance(item, dict) or item.keys() != {"name", "type", "size"} or not isinstance(item["type"], str) or not _TYPE.match(item["type"]):
            raise ValueError
        end = at + _count(item["size"], _ALL)
        files.append(File(_line(item["name"], 100), item["type"], data[at:end]))
        at = end
    if at != len(data):
        raise ValueError
    missing = []
    for item in head["missing"]:
        if not isinstance(item, dict) or item.keys() != {"name", "size"}:
            raise ValueError
        missing.append((_line(item["name"], 100) or "file", None if item["size"] is None else _count(item["size"], 2**53)))
    refs, reply_to = head.get("refs", []), head.get("reply_to")
    if type(refs) is not list or len(refs) > 20 or not all(isinstance(ref, str) for ref in refs) or reply_to is not None and not isinstance(reply_to, str):
        raise ValueError
    # Hints, both of them. One that is none costs the hint and never the letter.
    refs, reply_to = [ref for ref in refs if REFERENCE.match(ref)], reply_to if reply_to and domain_address(reply_to) else None
    later = _later(head["later"], head["place"], head["left_at"], files) if "later" in head else ()
    return OutsideLetter(
        head["name"].lower(), head["label"], sender, None if head["from_name"] is None else _line(head["from_name"], 64) or None,
        proof, head["spam"], head["virus"], _line(head["subject"], 200), head["date"], message_id, text, head["cut"],
        tuple(files), tuple(missing), _count(head["more"], 10_000), later, head.get("place"), head.get("left_at"), head["auto"], tuple(refs), reply_to)


def _later(items: object, place: object, left_at: object, files: list[File]) -> tuple[dict, ...]:
    """The large files, each by its pieces. Every number is checked against the others before one of them is asked for."""
    if (type(items) is not list or not items or len(items) + len(files) > _FILES or not isinstance(place, str) or not re.fullmatch(r"[0-9a-f]{16}", place)
            or not isinstance(left_at, str) or not _UTC.fullmatch(left_at)):
        raise ValueError
    datetime.fromisoformat(left_at[:19])
    later: list[dict] = []
    for item in items:
        if (not isinstance(item, dict) or item.keys() != {"name", "type", "size", "sha256", "pieces"} or not isinstance(item["type"], str)
                or not _TYPE.match(item["type"]) or not isinstance(item["sha256"], str) or not _DIGEST.fullmatch(item["sha256"])
                or type(item["pieces"]) is not list or not all(isinstance(i, str) and _ID.fullmatch(i) for i in item["pieces"])):
            raise ValueError
        if len(item["pieces"]) != -(-_count(item["size"], LARGE) // PIECE) or not item["size"]:
            raise ValueError
        later.append(dict(name=_line(item["name"], 100) or "file", type=item["type"], size=item["size"], sha256=item["sha256"], pieces=item["pieces"]))
    pieces = [i for item in later for i in item["pieces"]]
    if len(pieces) != len(set(pieces)) or sum(item["size"] for item in later) > LARGE:
        raise ValueError
    return tuple(later)


def parse_piece(data: bytes, letter: str, file: str, piece: int, length: int) -> bytes:
    """The bytes of just the piece that was asked for, or ValueError."""
    size = int.from_bytes(data[:4], "big")
    if not 4 < len(data) <= _ALL or size > 1024 or len(data) != 4 + size + length:
        raise ValueError
    head = json.loads(data[4:4 + size].decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(head, dict) or head != dict(v=1, type="piece", letter=letter, file=file, piece=piece)
            or any(type(head[k]) is not int for k in ("v", "piece"))):
        raise ValueError
    return data[4 + size:]


def contact(conn, scope: dict, sender: str | None):
    """The entry he has for this very address, whatever the case."""
    return mail_friends._entry(conn, scope, "outside", sender.lower()) if sender else None


def _wakes_too(conn, scope, bot: str, now: datetime) -> bool:
    """Anybody can write under an address whose domain offers no proof, so all of them wake a partner a few times a day."""
    kind = f"unproven:{bot}"
    mine = select(func.count()).select_from(limits).filter_by(**scope, kind=kind).where(limits.c.expires_at > now.isoformat())
    if conn.scalar(mine) >= UNPROVEN_WAKES:
        return False
    conn.execute(limits.delete().filter_by(**scope, kind=kind).where(limits.c.expires_at <= now.isoformat()))
    conn.execute(limits.insert().values(**scope, kind=kind, entry_id=str(uuid4()), expires_at=(now + timedelta(days=1)).isoformat()))
    return True


def _place(conn, scope, letter: OutsideLetter, bot: str, known: bool, listed: bool, blocked: bool, now: datetime) -> tuple[str | None, str | None]:
    """Why it told nobody (`quiet`), and what makes it a stranger's (`stranger`). Neither: it wakes. C6, the first that fits.
    `known`: he stands in Contacts (`listed`), or a partner was let write to him. Only of the first it can be said whose address it uses."""
    stranger = None if known and letter.proof in ("domain", "no_rule") else (
        "outside" if not listed else "outside_posing" if letter.proof == "failed" else "outside_unchecked")
    waits = "outside_waits" if listed else "outside"
    if letter.virus == "fail":
        return "virus", stranger
    if not bot:
        return "no_name", stranger
    if blocked:
        # Unblocked, a pile of what nobody can prove would wake him at once.
        return "blocked", stranger or (waits if letter.proof == "no_rule" else None)
    if stranger and letter.spam == "fail":
        return "spam", stranger
    if not stranger and letter.proof == "no_rule" and not _wakes_too(conn, scope, bot, now):
        return None, waits
    return None, stranger


@dataclass(frozen=True)
class Arrived:
    uid: str
    at: datetime
    letter: OutsideLetter | None
    letter_id: str
    files: list[dict] = field(default_factory=list)
    whole: str | None = None


class OutsideStore:
    """Beside the strangers' store and under its budgets. A letter becomes a row here, or nothing at all."""

    def __init__(self, strangers):
        self.store, self.binding, self.scope = strangers.store, strangers.binding, strangers.scope

    def _settled(self, conn, opened) -> bool:
        return bool(conn.scalar(select(decisions.c.action).filter_by(
            **self.scope, kind=2, sender_id=opened.sender_id, letter_id=opened.letter_id).limit(1)))

    def prepare(self, opened, content: bytes) -> Arrived | None:
        """Before any lock. The files first: a letter never names one that is not there.
        If no letter comes of it, they go with the next sweep."""
        if opened.kind != 2 or opened.sender_id != GATEWAY or opened.sender_sign_key not in GATEWAY_KEYS:
            return None
        with self.store._connection() as conn:
            if self._settled(conn, opened):
                return None
        now = mail._now()
        uid = ulid(now)
        try:
            letter = parse_outside(content)
            if any(opened.letter_id in item["pieces"] for item in letter.later):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            logger.warning("An outside letter broke the format and was dropped")
            return Arrived(uid, now, None, opened.letter_id)
        files, whole = mail_files.save(uid, letter.files, letter.text) if letter.virus != "fail" else ([], None)
        return Arrived(uid, now, letter, opened.letter_id, files, whole)

    def receive(self, opened, arrived: Arrived):
        from core.mail_strangers import Taken

        letter = arrived.letter
        with self.store._connection(write=True, durable=True) as conn:
            if self._settled(conn, opened):
                return Taken()
            wakes = self._store(conn, arrived) if letter else None
            conn.execute(decisions.insert().values(
                **self.scope, kind=2, sender_id=opened.sender_id, letter_id=opened.letter_id, sender_key_id=opened.sender_key_id,
                recipient_key_id=opened.recipient_key_id, action="stored" if letter else "dropped", row_id=arrived.uid if letter else None))
        return Taken(stored=bool(letter), wakes=wakes)

    def _store(self, conn, arrived: Arrived) -> str | None:
        uid, now, letter = arrived.uid, arrived.at, arrived.letter
        address, who = letter.sender or NOBODY, person(letter.sender or NOBODY)
        try:
            mail_names.check_name(letter.name)
            bot = mail_names.recipient(conn, letter.name)
        except mail_names.Refused:
            bot = None
        if bot and not mail._recipient_enabled(conn, bot):
            bot = None
        blocked = bool(mail_friends._entry(conn, self.scope, "blocked", who))
        listed = bool(contact(conn, self.scope, letter.sender))
        known = listed or bool(bot and letter.sender) and conn.scalar(select(mail_known.c.who).filter_by(**self.scope, bot=bot, who=letter.sender.lower())) is not None
        quiet, stranger = _place(conn, self.scope, letter, bot or "", known, listed, blocked, now)
        facts = dict(proof=letter.proof, name=letter.sender_name, cut=letter.cut, files=arrived.files, whole=arrived.whole,
                     missing=[dict(name=name, size=size) for name, size in letter.missing], more=letter.more,
                     disk=sum(item["size"] for item in arrived.files) + (len(letter.text.encode()) if arrived.whole else 0))
        if letter.auto:
            facts["auto"] = True  # Written by a machine. Two of them could answer each other for ever.
        if letter.refs:
            facts["refs"] = list(letter.refs)
        if letter.reply_to:
            facts["reply_to"] = letter.reply_to  # Shown. An answer goes to who wrote.
        if letter.virus == "fail":
            facts.update(missing=[], more=0)  # Not for want of room: they were taken out, and that is said.
        elif letter.later:
            facts["later"] = mail_fetch.noted(letter, arrived.letter_id, now)
        message_id = f"{uid}@{letter.label}{mail._SUFFIX}"
        thread, parent = not quiet and mail_threads.find(conn, self.scope, letter, who, bot or "", listed, now) or (message_id, None)
        envelope = Envelope(
            id=uid, message_id=message_id, in_reply_to=parent, thread_id=thread, route="incoming", verified="gateway",
            from_addr=address, to_addr=f"{letter.name}@{letter.label}{mail._SUFFIX}", from_bot=address, to_bot=bot or "",
            subject=letter.subject, date=now.isoformat(), created_at=now.isoformat(), hops=0,
            size_bytes=len(letter.text.encode()), quiet=quiet)
        wakes = bot if bot and not quiet and not stranger else None
        empty = bool(wakes) and not mail._has_unread(conn, bot)
        conn.execute(letters.insert().values(**asdict(envelope), body=letter.text, peer_instance_id=who, peer_message_id=letter.message_id,
                                             claimed_date=letter.date, stranger=stranger, outside=json.dumps(facts, ensure_ascii=False)))
        conn.execute(mail_numbers.insert().values(number=reserve_number(conn), row_id=uid))
        conn.execute(refs.insert().values(**self.scope, peer_instance_id=who, row_id=uid, wire_id=letter.message_id or uid))
        if quiet or stranger:
            mail_quiet.keep(conn, uid, now)
        if stranger and not quiet:
            mail_threads.keep_ours(conn, self.scope, {uid})
        if stranger == "outside" and not quiet:
            from core import mail_junk

            mail_junk.later(conn, uid, now)
        if wakes:
            mail._arm_notice(conn, bot, envelope.date, empty_before=empty)
            mail_fetch.by_itself(conn, uid, facts, now)
        conn.execution_options(mail_friends_changed=True)
        return wakes
