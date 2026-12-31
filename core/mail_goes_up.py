"""The files of a letter that wait to go up (mail contract, part F, 11 to 15). The letter waits for them in a state of its own, ``files``, which no older
version takes, and becomes one like every other when avibe.bot has said that all of them lie there (``core/mail_goes_up_lane.py``).

They stand beside the letter in the work table, under the pairing it was written in: how it names each, where each lies on this computer, and what it was
when the letter was written. How much of it has gone is there for the page alone.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.dialects.sqlite import insert

from core import mail, mail_enclosed, mail_files, mail_friends, mail_html, mail_own, mail_paths, mail_sources
from core.mail import MailError
from core.mail_sources import Source
from core.private_fs import ensure_private_directory
from core.ulid import ulid
from storage.models import mail_friend_work as work, mail_friends as friends, mail_outbox as outbox, mail_sending as sending, state_meta

KIND, STATE = "goes_up", "files"
OPEN = True  # `letters.files` = false in the settings stops it on one computer.
TRIED_FOR = timedelta(days=7)
COPIED = 25_000_000  # Bytes of all files of a letter together. Above that they stay where they are.


@dataclass(frozen=True)
class Parcel:
    """The files of a letter that is about to be written: how it names them, and where each lies on this computer."""

    uid: str
    names: tuple[str, ...]
    sources: tuple[Source, ...]


@dataclass(frozen=True)
class Row:
    uid: str
    created_at: str
    due_at: str
    said: dict
    state: str | None
    letter_id: str | None
    target_id: str | None
    stranger: bool
    ordinary: bool = False  # A mail: its files are for our mail server, which puts them into it.

    @property
    def left(self) -> int:
        return sum(each["size"] for each in self.said["files"]) - self.said["gone"]

    def source(self, n: int) -> Source:
        each = self.said["files"][n]
        return Source(each["path"], each["size"], each["sha256"], tuple(each["sums"]))


_VAULT = "mail.files.vault"  # Whether the avault here can seal a file, as it was last seen for certain.
_looked: dict[str, tuple[float, bool]] = {}


def switched_off(conn) -> bool:
    """`letters.files` = false on this computer. Asked before each piece too: what is under way rests, and goes on once it is on again."""
    return conn.scalar(select(state_meta.c.value_json).filter_by(key="letters.files")) == "false"


def can(engine, config) -> bool:
    """Whether this Avibe can take files and send them: one answer for each call to avibe.bot, which tells the others by it. That nobody could look is no "no":
    a letter of that minute would lose its files for good. So the last clear answer stands until there is another one, over restarts too."""
    from vibe import mail_pieces

    if not OPEN:
        return False
    with engine.connect() as conn:
        if switched_off(conn):
            return False
        said = conn.scalar(select(state_meta.c.value_json).filter_by(key=_VAULT))
    path = config.agents.avault.cli_path or "avault"
    when, seen = _looked.get(path, (0.0, False))
    if when and time.monotonic() - when < 600:
        return seen
    now = mail_pieces.ready(path)
    if now is None:
        return said == "true"
    _looked[path] = time.monotonic(), now
    if said != json.dumps(now):
        with mail.transaction(engine) as conn:
            values = dict(value_json=json.dumps(now), updated_at=mail._now().isoformat())
            conn.execute(insert(state_meta).values(key=_VAULT, **values).on_conflict_do_update(index_elements=["key"], set_=values))
    return now


def summed(paths) -> list[dict]:
    """In the partner's own process: a large file takes minutes, and no call to the service may. Nothing of it is believed there without being looked at."""
    if len(paths) > mail_enclosed.MOST:
        raise MailError("too_many_files", limit=mail_enclosed.MOST)
    found, room = [], mail_enclosed.BYTES
    for path in paths:
        found.append(asdict(mail_sources.take(path, room)))
        room -= found[-1]["size"]
    return found


def _source(said: dict) -> Source:
    try:
        source = Source(said["path"], said["size"], said["sha256"], tuple(said["sums"]))
        sound = (said.keys() == {"path", "size", "sha256", "sums"} and os.path.isabs(source.path) and type(source.size) is int and 0 <= source.size <= mail_enclosed.BYTES
                 and len(source.sums) == max(1, -(-source.size // mail_sources.PIECE)) and all(type(each) is str and len(each) == 43 for each in (source.sha256, *source.sums)))
    except (KeyError, TypeError):
        sound = False
    if not sound:
        raise MailError("invalid_request")
    return source


def _copied(uid: str, source: Source, name: str) -> Source:
    """What his card shows and what goes up is this copy, and it is what was summed: compared while it is made."""
    path = mail_files.root() / uid / name
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as file:
        for place in range(len(source.sums)):
            file.write(mail_sources.read(source, place))
    return replace(source, path=str(path))


def pack(store: mail.MailStore, config, said: list[dict], body: str, folder: str) -> tuple[Parcel, str, dict]:
    """The files of a letter and its text as it is signed, before the letter is written: off the controller's loop and before any lock. The third is what the
    partner has to hear beside, as for an ordinary mail. Who does not write the letter calls ``unpack``."""
    from core.mail_sending import _apart, _called, _own_name
    from vibe import mail_pieces

    sources = [_source(each) for each in said]
    if len(sources) > mail_enclosed.MOST:
        raise MailError("too_many_files", limit=mail_enclosed.MOST)
    if sum(source.size for source in sources) > mail_enclosed.BYTES:
        raise MailError("files_too_large", limit=mail_enclosed.BYTES)
    if (sealing := mail_pieces.ready(config.agents.avault.cli_path)) is not True:
        raise MailError("vault_silent" if sealing is None else "vault_too_old")
    paths = [source.path for source in sources]
    with store._connection(history=True) as conn:
        called = _called(conn, paths, most=mail_enclosed.MOST)
    used: set[str] = set()
    names = [_apart(_own_name(path, called), used) for path in paths]
    settled = mail_paths.settle(mail_html.clean(body), "", [mail_paths.Enclosed(name, _own_name(path, called), path) for name, path in zip(names, paths)], folder)
    text = mail_enclosed.written(settled.text, [mail_enclosed.Enclosed(name, source.size, source.sha256) for name, source in zip(names, sources)])
    uid = ulid(mail._now())
    try:
        if sum(source.size for source in sources) <= COPIED:
            with mail_files.copying():
                ensure_private_directory(mail_files.root())
                ensure_private_directory(mail_files.root() / uid)
                sources = [_copied(uid, source, name) for source, name in zip(sources, names)]
        else:
            for source in sources:
                mail_sources.look(source)
    except BaseException:
        _clear(uid)
        raise
    return Parcel(uid, tuple(names), tuple(sources)), text, dict(code_lines=list(settled.code)) if settled.code else {}


def _clear(uid: str) -> None:
    shutil.rmtree(mail_files.root() / uid, ignore_errors=True)


def unpack(store: mail.MailStore, uid: str) -> str | None:
    """No letter came of it. Or it did, and only the answer was lost on the way: then its copies stay, and the state in which it stands there is returned."""
    with store._connection(history=True) as conn:
        state = conn.scalar(select(outbox.c.state).where(outbox.c.row_id == uid))
    if state is None:
        _clear(uid)
    return state


def program(names) -> str | None:
    """The first that could run by itself. It goes to his own Avibes and to contacts, never to strangers."""
    from core.mail_sending import KINDS

    return next((name for name in names if "." in name and name.rpartition(".")[2].lower() in KINDS), None)


def programs(conn, uid: str, names) -> list[str]:
    """Those of a letter's files that arrive only at somebody who has us in Contacts. At one of his own Avibes everything does."""
    own = conn.scalar(select(friends.c.instance_id).join(outbox, (outbox.c.target_id == friends.c.instance_id) & (outbox.c.local_instance_id == friends.c.local_instance_id)
                                                & (outbox.c.backend_origin == friends.c.backend_origin)).where(outbox.c.row_id == uid, friends.c.added_by == mail_own.OWN).limit(1))
    return [] if own else [name for name in names if program([name])]


def keep(conn, scope: dict, parcel: Parcel, now: datetime) -> None:
    """In the transaction that writes the letter."""
    files = [dict(asdict(source), name=name) for name, source in zip(parcel.names, parcel.sources)]
    mail_friends._put(conn, scope, KIND, parcel.uid, dict(files=files, until=(now + TRIED_FOR).isoformat(), gone=0, tries=0, why=None, moved=now.isoformat()), now, due=now)
    mail_friends.changed(conn)


def payload(conn, scope: dict, uid: str) -> dict | None:
    raw = conn.scalar(select(work.c.payload_json).filter_by(**scope, kind=KIND, slot=uid).where(work.c.due_at.is_not(None)))
    return json.loads(raw) if raw else None


def save(conn, scope: dict, uid: str, said: dict, due: datetime) -> None:
    conn.execute(work.update().filter_by(**scope, kind=KIND, slot=uid).values(payload_json=json.dumps(said, separators=(",", ":")), due_at=due.isoformat()))
    conn.execution_options(mail_friends_changed=True)


def next_state(conn, scope: dict, uid: str, now: datetime) -> str:
    """After his yes: the days in which its files have to go up begin with it."""
    said = payload(conn, scope, uid)
    if said is None:
        return "waiting"
    save(conn, scope, uid, dict(said, until=(now + TRIED_FOR).isoformat(), moved=now.isoformat()), now)
    return STATE


def _of(scope: dict, uid):
    """The receipt of a letter. That of an ordinary mail names no pairing, but the mail itself does."""
    c, theirs = outbox.c, select(sending.c.row_id).where(sending.c.row_id == uid, *(sending.c[key] == value for key, value in scope.items()))
    return (c.row_id == uid) & (and_(*(c[key] == value for key, value in scope.items())) | c.backend_origin.is_(None) & theirs.exists())


def all_there(conn, scope: dict, uid: str, now: datetime) -> bool:
    """avibe.bot has said that all of it lies there. From here on it is a letter like every other, and its day begins."""
    said, stamp = payload(conn, scope, uid), now.isoformat()
    if said is None or conn.execute(outbox.update().where(_of(scope, uid), outbox.c.state == STATE).values(state="waiting", queued_at=stamp, waiting_since=stamp)).rowcount != 1:
        return False
    from core.mail_sending import TRIED_FOR as a_day

    conn.execute(sending.update().filter_by(**scope, row_id=uid).values(due_at=stamp, tries=0, until=(now + a_day).isoformat()))
    save(conn, scope, uid, dict(said, gone=sum(each["size"] for each in said["files"]), tries=0, why=None), now)
    return True


def rows(conn, scope: dict) -> list[Row]:
    o, w = outbox.c, work.c
    mails = select(sending.c.row_id).where(sending.c.row_id == w.slot).exists()
    found = conn.execute(select(w.slot, w.created_at, w.due_at, w.payload_json, o.state, o.letter_id, o.target_id, o.stranger, mails.label("ordinary")).select_from(
        work.outerjoin(outbox, o.row_id == w.slot)).where(
        w.kind == KIND, w.due_at.is_not(None), *(w[key] == value for key, value in scope.items()))).all()
    return [Row(row.slot, row.created_at, row.due_at, json.loads(row.payload_json), row.state, row.letter_id, row.target_id, bool(row.stranger), row.ordinary) for row in found]


def orphans(scope: dict):
    """Its files are not known here any more: an older version has cleared them away. Or it was unpaired under one that does not know this state, and left it
    standing without a pairing."""
    known = select(work.c.id).where(work.c.kind == KIND, work.c.slot == outbox.c.row_id, work.c.due_at.is_not(None), *(work.c[key] == value for key, value in scope.items()))
    mails = select(sending.c.row_id).where(sending.c.row_id == outbox.c.row_id)
    here = and_(*(outbox.c[key] == value for key, value in scope.items())) | mails.where(*(sending.c[key] == value for key, value in scope.items())).exists()
    return select(outbox.c.row_id).where(outbox.c.state == STATE, outbox.c.backend_origin.is_(None) & ~mails.exists() | here & ~known.exists())


#: Why a letter with files did not go, where it was for the files.
ENDED = frozenset({"file_changed", "file_is_ours", "takes_no_files", "files_full", "files_missing", "not_up"})


def still(moved: str | None) -> bool:
    """Whether nothing has moved for five minutes. Asked where it is shown: without a line, asleep or before a Keychain that asks no lane runs that could say so."""
    return moved is not None and mail._now() - datetime.fromisoformat(moved) > timedelta(minutes=5)


def standing(conn, uid: str, size: int) -> dict:
    """For the page of a letter of ours that names files of so many bytes: how far they are, or why it did not go. Nothing once it has left."""
    row = conn.execute(select(outbox.c.state, outbox.c.reason, work.c.payload_json).select_from(outbox.outerjoin(
        work, (work.c.slot == outbox.c.row_id) & (work.c.kind == KIND))).where(outbox.c.row_id == uid)).first()
    if not row or row.state != STATE and not (row.state == "failed" and row.reason in ENDED):
        return {}
    said = json.loads(row.payload_json or "{}")
    why, ended = said.get("why") or {}, row.state != STATE
    word = row.reason if ended else "files_off" if switched_off(conn) else why.get("word") or ("not_now" if still(said.get("moved")) else None)
    return dict(up=dict(gone=said.get("gone", 0), size=size, why=word, name=why.get("name"),
                        until=None if ended else said.get("until"), **(dict(ended=True) if ended else {})))
