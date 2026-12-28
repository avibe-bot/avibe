"""Ordinary mail that goes out (mail contract, part E): one mail to one person who stands in his Contacts.

A mail is a letter with a number and a receipt in the outbox. That receipt names no pairing, so the lane of letters between
Avibes never touches it. What only ordinary mail has is in `mail_sending`. Whether it may go is asked when it is written,
and once more, in the same transaction, each time it leaves.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import shutil
import stat
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

from sqlalchemy import false, func, select
from sqlalchemy.dialects.sqlite import insert

from core import mail, mail_box, mail_files, mail_friends, mail_names, mail_threads
from core.folder_health import read_folder_sync
from core.mail import Address, Envelope, MailError
from core.mail_content import _CONTROL
from core.mail_outside import _DIRECTION, _TYPE, REFERENCE, File, contact, person
from core.mail_pins import Binding
from core.mail_threads import ANSWER
from core.ulid import ulid
from storage.agent_messages import reserve_number
from storage.agent_session_rows import reserve_write_lock
from storage.models import mail_letters as letters, mail_numbers, mail_outbox as outbox, mail_sending as sending, state_meta
from vibe.account_session_revoke import pairing_epoch

logger = logging.getLogger(__name__)
FILES, FILES_BYTES = 10, 3_000_000
TRIED_FOR = timedelta(hours=24)  # As a letter to a friend: whatever has not gone by then does not go by itself.
SETTLED_IN = timedelta(days=14)
IN_HAND = timedelta(seconds=180)
# Amazon takes none of these, by the end of the name. The same list as avibe.bot's.
KINDS = frozenset(("ade adp app asp bas bat cer chm cmd com cpl crt csh der exe fxp gadget hlp hta inf ins isp its js jse ksh lib lnk mad maf mag mam maq mar mas mat "
                   "mau mav maw mda mdb mde mdt mdw mdz msc msh msh1 msh2 mshxml msh1xml msh2xml msi msp mst ops pcd pif plg prf prg reg scf scr sct shb shs sys ps1 ps1xml ps2 ps2xml "
                   "psc1 psc2 tmp url vb vbe vbs vps vsmacros vss vst vsw vxd ws wsc wsf wsh xnk").split())
#: How far a mail has come, as avibe.bot counts it. It only goes forward, whichever word comes first. What was not taken for now can still be
#: refused for good.
_RANK = {"ready": 0, "sending": 1, "uncertain": 2, "sent": 3, "not_taken": 4, "complained": 6}
FINAL = frozenset({"refused", "no_such_address", "rejected", "not_taken", "virus", "known_dead", "complained"})
STATES = FINAL | {"sending", "uncertain", "sent"}


def rank(state: str) -> int:
    return _RANK.get(state, 5)


@dataclass(frozen=True)
class Draft:
    """What is to go out, checked, and nothing of it written yet."""

    bot: str
    name: str
    label: str
    display: str
    to: str
    subject: str
    body: str
    parent: object | None
    refs: tuple[str, ...]


def bound(config) -> tuple[Binding, str]:
    origin, instance = config.remote_access.vibe_cloud.runtime_credentials()[:2]
    return Binding(origin, instance), mail.instance_label(config)


def word(conn) -> dict:
    """What avibe.bot said last: `ask_until`, since somebody has complained his user decides about each mail until then; `after`, the number
    up to which its outcomes are read."""
    raw = conn.scalar(select(state_meta.c.value_json).filter_by(key=mail_names.SENDING_WORD))
    return json.loads(raw) if raw else {}


def remember(conn, until: str | None, after: int) -> None:
    values = dict(value_json=json.dumps(dict(ask_until=until, after=after)), updated_at=mail._now().isoformat())
    conn.execute(insert(state_meta).values(key=mail_names.SENDING_WORD, **values).on_conflict_do_update(index_elements=["key"], set_=values))


def allowed(conn, scope: dict, bot: str, name: str, to: str) -> str | None:
    """Why this mail may not go now, or None. Nothing here depends on when it was written."""
    if not mail_names.sending_released(conn, to):
        return "not_offered"
    if mail_names.recipient(conn, name) != bot or not mail._recipient_enabled(conn, bot):
        return "withdrawn"
    if mail_friends._entry(conn, scope, "blocked", person(to)):
        return "contact_blocked"
    if not contact(conn, scope, to):
        return "not_in_contacts"
    # Until somebody has decided this one, his user is to see each mail. There is no card for that yet.
    return "complained_lately" if (word(conn).get("ask_until") or "") > mail._now().isoformat() else None


def _clean(text: str, limit: int, without: str = "") -> str:
    kept = "".join(" " if ch.isspace() else ch for ch in text if ch not in _DIRECTION and ch not in without)
    # "=?" begins an encoded word, and then the reader would see other words than stand here.
    return " ".join(_CONTROL.sub(" ", kept).split()).replace("=?", "= ?")[:limit].strip()


def draft(conn, binding: Binding, label: str, session_id: str, address: str, body: str, subject: str | None, answers: int | None) -> Draft:
    scope = asdict(binding)
    if not mail_names.sending_released(conn, address):
        raise MailError("outside_address")
    bot = mail._sender(conn, session_id)
    name = mail_names.writer(conn, bot)
    if not name:
        raise MailError("no_own_mailbox")
    parent = None
    if answers:
        parent = conn.execute(select(letters).where(letters.c.id == mail_box.parent(conn, bot, address, answers))).one()
        name = parent.to_addr.partition("@")[0]
        if mail_names.recipient(conn, name) != bot:
            raise MailError("reply_name_closed", name=name)
        if json.loads(parent.outside or "{}").get("auto"):
            raise MailError("answers_automatic")
    if refused := allowed(conn, scope, bot, name, address):
        raise MailError(refused)
    if not body.strip() or "\0" in body:
        raise MailError("no_text")
    if len(body.encode(errors="replace")) > mail.MAX_BODY_BYTES:
        raise MailError("too_large")
    subject = _clean(subject or "", mail.MAX_SUBJECT_CHARS)
    if not subject and parent is not None:
        subject = _clean(parent.subject if ANSWER.match(parent.subject) else f"Re: {parent.subject}", mail.MAX_SUBJECT_CHARS)
    if not subject:
        raise MailError("no_subject")
    mail._check_rates(conn, bot, "", mail._now(), peer_match=false())
    if "=?" in address:
        raise MailError("invalid_address")  # From before that was refused in Contacts.
    # As it stands in his Contacts, never as it was typed this time.
    local, _, domain = json.loads(contact(conn, scope, address).payload_json)["address"].rpartition("@")
    refs = []
    if parent is not None and parent.peer_message_id and REFERENCE.match(parent.peer_message_id):
        above = conn.scalars(select(letters.c.peer_message_id).where(
            letters.c.thread_id == parent.thread_id, letters.c.date < parent.date, letters.c.peer_message_id.is_not(None)).order_by(letters.c.date)).all()
        # Also what the mail itself named: the other side may have begun it long before us.
        named = [*json.loads(parent.outside or "{}").get("refs", ()), *above]
        refs = [ref for ref in dict.fromkeys(named) if REFERENCE.match(ref) and ref != parent.peer_message_id][-19:] + [parent.peer_message_id]
    display = _clean(mail_names._bots(conn).get(bot) or "", 100, "<>\"\\,;:@")
    return Draft(bot, name, label, "" if "=?" in display else display, f"{local}@{domain.lower()}", subject, body.encode(errors="replace").decode(), parent, tuple(refs))


def _plain(path, limit: int) -> bytes:
    """At most so much of an ordinary file. Of a pipe or a device nobody knows when it ends, so it is asked what was opened, not what stood there."""
    opened = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(opened).st_mode):
            raise OSError
        with open(opened, "rb", closefd=False) as file:
            return file.read(limit)
    finally:
        os.close(opened)


def read_files(paths) -> list[File]:
    """Copied now: whatever becomes of the file later, this is what goes out."""
    if len(paths) > FILES:
        raise MailError("too_many_files", limit=FILES)
    found, room = [], FILES_BYTES
    for path in map(Path, paths):
        name = mail_files.outgoing_name(path.name)
        if name.rpartition(".")[2].lower() in KINDS and "." in name:
            raise MailError("kind_refused", name=name)
        try:
            # A folder that does not answer (a Mac asks its user first, a disk is gone) must not hold up the letters of everybody.
            data = read_folder_sync(path.parent, partial(_plain, path, room + 1))
        except (OSError, ValueError):
            raise MailError("no_such_file", name=path.name) from None
        room -= len(data)
        if room < 0:
            raise MailError("files_too_large", limit=FILES_BYTES)
        kind = (mimetypes.guess_type(name)[0] or "").lower()
        found.append(File(name, kind if _TYPE.match(kind) else "application/octet-stream", data))
    return found


def digest(letter_id: str, one: Draft, files: list[File]) -> str:
    """Of everything that goes out, each part with its length before it: a yes is for exactly this."""
    parts = [letter_id, one.name, one.label, one.display, one.to, one.subject, one.body, str(len(one.refs)), *one.refs, str(len(files))]
    for file in files:
        parts += [file.name, file.type, hashlib.sha256(file.data).hexdigest()]
    whole = hashlib.sha256(b"avibe-mail:outgoing-letter:v1\0")
    for part in parts:
        data = part.encode()
        whole.update(len(data).to_bytes(8, "big") + data)
    return whole.hexdigest()


def write(store: mail.MailStore, config, session_id: str, address: str, body: str, *, subject=None, files=(), answers=None) -> str:
    """Off the controller's loop. The files are copied before any lock; if no mail comes of it, they go again."""
    binding, label = bound(config)
    args = binding, label, session_id, address, body, subject, answers
    with store._connection(history=True) as conn:
        draft(conn, *args)  # Whatever is refused anyway is refused before a file is read.
    found, now = read_files(files), mail._now()
    uid, letter_id = ulid(now), str(uuid4())
    try:
        kept, _ = mail_files.save(uid, found, "")
        with store._connection(write=True, history=True, durable=True) as conn:
            one = draft(conn, *args)
            _keep(conn, binding, pairing_epoch(config), uid, letter_id, one, kept, digest(letter_id, one, found), now)
    except BaseException:
        shutil.rmtree(mail_files.root() / uid, ignore_errors=True)
        raise
    return uid


def _keep(conn, binding: Binding, epoch: str, uid: str, letter_id: str, one: Draft, files: list[dict], whole: str, now: datetime) -> None:
    message_id, stamp = f"{uid}@{one.label}{mail._SUFFIX}", now.isoformat()
    envelope = Envelope(
        id=uid, message_id=message_id, in_reply_to=one.parent.message_id if one.parent else None, thread_id=one.parent.thread_id if one.parent else message_id,
        route="outgoing", from_addr=str(Address(one.name, one.label)), to_addr=one.to, from_bot=one.bot, to_bot=one.to.lower(), subject=one.subject,
        date=stamp, created_at=stamp, hops=0, size_bytes=len(one.body.encode()))
    conn.execute(letters.insert().values(**asdict(envelope), body=one.body, peer_instance_id=person(one.to)))
    conn.execute(mail_numbers.insert().values(number=reserve_number(conn), row_id=uid))
    # `stranger`: once it is out, nothing is told of its arrival. No pairing: see above.
    conn.execute(outbox.insert().values(letter_id=letter_id, row_id=uid, state="waiting", queued_at=stamp, waiting_since=stamp, stranger=True))
    conn.execute(sending.insert().values(
        row_id=uid, letter_id=letter_id, **asdict(binding), pairing_epoch=epoch, name=one.name, label=one.label, display=one.display, refs_json=json.dumps(one.refs),
        files_json=json.dumps(files, ensure_ascii=False), digest=whole, state="ready", tries=0, due_at=stamp, until=(now + TRIED_FOR).isoformat()))
    mail_threads.keep_ours(conn, asdict(binding), thread=envelope.thread_id)
    conn.execution_options(mail_friends_changed=True)


def end(conn, uid: str, reason: str) -> None:
    """It does not go. Where an earlier try may have arrived, the receipt says that and not this."""
    mail.outbox_end(conn, (outbox.c.row_id == uid) & (outbox.c.state == "waiting"), reason)


def settle(conn, uid: str, state: str, reason: str | None = None, message_id: str | None = None, change: int | None = None) -> None:
    """What avibe.bot says of a mail, in whatever order it comes."""
    row = conn.execute(select(sending.c.state, sending.c.change).filter_by(row_id=uid)).first()
    if not row:
        return
    values = {} if change is None else dict(change=max(change, row.change or 0))
    if message_id:
        conn.execute(letters.update().where(letters.c.id == uid, letters.c.peer_message_id.is_(None)).values(peer_message_id=message_id))
    if rank(state) > rank(row.state):
        values.update(state=state, reason=reason)
        here = outbox.c.row_id == uid
        if state == "sent":
            mail.outbox_end(conn, here, None, accepted_at=mail._now().isoformat(), attempted_at=None)
        elif state in FINAL:
            mail.outbox_end(conn, here, "not_accepted" if state == "refused" else state, attempted_at=None)
    if values:
        conn.execute(sending.update().filter_by(row_id=uid).values(**values))


def standing(uid: str):
    """What the command waits for. `uncertain` is an answer too: it is not tried again."""
    row = outbox.c.row_id
    return select(mail_numbers.c.number, outbox.c.state, outbox.c.reason, outbox.c.attempted_at, letters.c.from_bot, sending.c.state).join(
        outbox, row == mail_numbers.c.row_id).join(letters, letters.c.id == row).join(sending, sending.c.row_id == row).where(row == uid)


def of_another(binding: Binding):
    """Written while this Avibe was paired under another number. Nobody sends those."""
    c = sending.c
    return select(c.row_id).where((c.backend_origin != binding.backend_origin) | (c.local_instance_id != binding.local_instance_id))


class NoLonger(Exception):
    """While the way to avibe.bot was being opened it was taken back, or somebody forbade it."""


def _open(scope: dict, *states: str):
    """What has not ended. Sought from the few receipts that still wait, never through all that ever went out."""
    return select(sending.c.row_id).select_from(outbox.join(sending, sending.c.row_id == outbox.c.row_id)).where(
        outbox.c.state == "waiting", outbox.c.backend_origin.is_(None), sending.c.state.in_(states), *(sending.c[key] == value for key, value in scope.items()))


def _waiting(scope: dict):
    return _open(scope, "ready", "sending")


def next_at(conn, scope: dict) -> str | None:
    return conn.scalar(_waiting(scope).with_only_columns(func.min(sending.c.due_at)))


def due(conn, scope: dict, now: datetime) -> str | None:
    """The one that waits longest. A time far ahead comes from a clock that was set back."""
    c, stamp = sending.c, now.isoformat()
    return conn.scalar(_waiting(scope).where((c.due_at <= stamp) | (c.due_at > (now + timedelta(hours=2)).isoformat())).order_by(c.due_at, c.row_id).limit(1))


def told_until(conn, scope: dict, now: datetime) -> float | None:
    """How many days ago the last mail left of which avibe.bot may still have something to tell."""
    c = sending.c
    until = conn.scalar(select(c.until).where(*(c[key] == value for key, value in scope.items()), c.state != "ready", c.until > _long_ago(now)).order_by(
        c.until.desc()).limit(1))
    return (now + TRIED_FOR - datetime.fromisoformat(until)) / timedelta(days=1) if until else None


def _long_ago(now: datetime) -> str:
    return (now + TRIED_FOR - SETTLED_IN).isoformat()


def _asked(conn, scope: dict, epoch: str, label: str, uid: str):
    """The mail, if it still waits, and what forbids it now."""
    row = conn.execute(select(sending, letters.c.to_addr, letters.c.subject, letters.c.body, letters.c.from_bot, outbox.c.attempted_at).join(
        letters, letters.c.id == sending.c.row_id).join(outbox, outbox.c.row_id == sending.c.row_id).where(
        sending.c.row_id.in_(_waiting(scope).where(sending.c.row_id == uid)))).first()
    if not row:
        return None, None
    return row, ("pairing_reset" if row.pairing_epoch != epoch else allowed(conn, scope, row.from_bot, row.name, row.to_addr)
                 or ("label_changed" if row.label != label else None))


def leaving(store: mail.MailStore, binding: Binding, epoch: str, label: str, uid: str) -> tuple[dict, int, bool] | None:
    """The call for one mail, which try it is, and whether an earlier one may have arrived. None: it has ended. In this transaction everything
    that allowed it is asked again."""
    scope, now = asdict(binding), mail._now()
    with store._connection(write=True, history=True) as conn:
        row, refused = _asked(conn, scope, epoch, label, uid)
        if not row:
            return None
        if not refused and row.until <= now.isoformat():
            if row.attempted_at:  # It may lie at Amazon. avibe.bot will say.
                conn.execute(sending.update().filter_by(row_id=uid).values(state="uncertain"))
                return None
            refused = "not_out"
        if refused:
            end(conn, uid, refused)
            return None
        tries = min(row.tries + 1, 20)
        # In hand: longer than the call can take. No other service takes it up meanwhile, and if this one dies it is soon tried again.
        conn.execute(sending.update().filter_by(row_id=uid).values(tries=tries, due_at=(now + IN_HAND).isoformat()))
    files = []
    try:
        for file in json.loads(row.files_json):
            files.append(File(file["name"], file["type"], _plain(mail_files.place(uid, file), FILES_BYTES + 1)))
    except OSError:
        files = None
    one = Draft(row.from_bot, row.name, row.label, row.display, row.to_addr, row.subject, row.body, None, tuple(json.loads(row.refs_json)))
    if files is None or digest(row.letter_id, one, files) != row.digest:
        with store._connection(write=True, history=True) as conn:
            end(conn, uid, "failed")  # Something here is not what was written any more.
        return None
    return dict(letter_id=row.letter_id, name=one.name, label=one.label, display=one.display, to=one.to, subject=one.subject, text=one.body,
                files=[dict(name=f.name, type=f.type, data=base64.b64encode(f.data).decode()) for f in files],
                in_reply_to=one.refs[-1] if one.refs else None, references=list(one.refs)), tries, bool(row.attempted_at)


def parted(store: mail.MailStore, binding: Binding, epoch: str, label: str, uid: str) -> None:
    """From here on it may be at Amazon, whatever comes back. Written before the first byte goes, and asked once more: opening the way takes
    seconds, and what he took back or forbade meanwhile stays here."""
    with store._connection(write=True, history=True, durable=True) as conn:
        row, refused = _asked(conn, asdict(binding), epoch, label, uid)
        if row and not refused:
            conn.execute(sending.update().filter_by(row_id=uid, state="ready").values(state="sending"))
            conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.attempted_at.is_(None)).values(attempted_at=mail._now().isoformat()))
            return
        if refused:
            end(conn, uid, refused)
    raise NoLonger


def after_no(store: mail.MailStore, uid: str, *, never: bool, reason: str | None = None, why: str | None = None, wait: float = 0) -> None:
    """This try has not brought it to Amazon. `never`: and no earlier one has either, so nobody may say that it could have gone."""
    with store._connection(write=True, history=True) as conn:
        if never:
            conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.state == "waiting").values(attempted_at=None))
            conn.execute(sending.update().filter_by(row_id=uid, state="sending").values(state="ready"))
        if reason:
            conn.execute(sending.update().filter_by(row_id=uid).values(reason=why))
            end(conn, uid, reason)
        else:
            _rest(conn, uid, wait)


def later(store: mail.MailStore, uid: str, wait: float) -> None:
    with store._connection(write=True, history=True) as conn:
        _rest(conn, uid, wait)


def _rest(conn, uid: str, wait: float) -> None:
    """Counted from now, after the call, however long that took."""
    conn.execute(sending.update().filter_by(row_id=uid).values(due_at=(mail._now() + timedelta(seconds=wait)).isoformat()))


def unsettled(conn, scope: dict, now: datetime) -> list[str]:
    """After a fortnight nobody says anything more."""
    return conn.scalars(_open(scope, "uncertain").where(sending.c.until <= _long_ago(now)).limit(100)).all()


def give_up(store: mail.MailStore, scope: dict) -> None:
    with store._connection(write=True, history=True) as conn:
        mail.outbox_end(conn, outbox.c.row_id.in_(unsettled(conn, scope, mail._now())), "not_confirmed")
