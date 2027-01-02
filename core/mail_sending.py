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
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from sqlalchemy import and_, false, func, select
from sqlalchemy.dialects.sqlite import insert

from core import mail, mail_asks, mail_box, mail_files, mail_friends, mail_goes_up, mail_html, mail_names, mail_paths, mail_sources, mail_threads
from core.mail import Address, Envelope, MailError
from core.mail_content import _CONTROL
from core.mail_enclosed import sum43
from core.mail_outside import _TYPE, REFERENCE, File, contact, person
from core.mail_people import SOUND
from core.mail_people import ordinary
from core.mail_pins import Binding
from core.mail_threads import ANSWER
from core.ulid import ulid
from storage.agent_messages import reserve_number
from storage.agent_session_rows import reserve_write_lock
from storage.models import mail_friend_work as work, media_objects, mail_known as known, mail_letters as letters, mail_numbers, mail_outbox as outbox, mail_peer_refs as came, mail_sending as sending, state_meta
from vibe.account_session_revoke import pairing_epoch
from vibe.i18n import t

logger = logging.getLogger(__name__)
FILES, FILES_BYTES = 10, 3_000_000  # In the one call that hands the mail over.
#: Above so many bytes the files go up first, sealed for our mail server, by the way of the files between Avibes (`mail_goes_up`); once avibe.bot says that it takes them so.
MOST, MOST_BYTES = 100, 25_000_000
ANEW = 3  # So often the files of one mail go up once more.
CALL_BYTES = 4_340_000  # Of one call. avibe.bot takes ten thousand more (`requestBytes`).
TRIED_FOR = timedelta(hours=24)  # As a letter to a friend: whatever has not gone by then does not go by itself.
SETTLED_IN = timedelta(days=14)
IN_HAND = timedelta(seconds=180)
ASKED_FOR = timedelta(days=7)  # Whom his user has never let it write to: so long the mail waits for his [send].
ASKING = 5  # Of one partner at a time. A letter must not be able to talk it into filling his chat with them.
#: Why his user is asked first, and what the partner reads.
ASKS = {"stranger": "asks_stranger", "automatic": "asks_automatic", "complained": "asks_complained"}
# Amazon takes none of these, by the end of the name. The same list as avibe.bot's.
KINDS = frozenset(("ade adp app asp bas bat cer chm cmd com cpl crt csh der exe fxp gadget hlp hta inf ins isp its js jse ksh lib lnk mad maf mag mam maq mar mas mat "
                   "mau mav maw mda mdb mde mdt mdw mdz msc msh msh1 msh2 mshxml msh1xml msh2xml msi msp mst ops pcd pif plg prf prg reg scf scr sct shb shs sys ps1 ps1xml ps2 ps2xml "
                   "psc1 psc2 tmp url vb vbe vbs vps vsmacros vss vst vsw vxd ws wsc wsf wsh xnk").split())
#: How far a mail has come, as avibe.bot counts it. It only goes forward, whichever word comes first. What was not taken for now can still be
#: refused for good.
_RANK = {"asks": 0, "ready": 0, "sending": 1, "uncertain": 2, "sent": 3, "not_taken": 4, "complained": 6}
FINAL = frozenset({"refused", "no_such_address", "rejected", "not_taken", "virus", "known_dead", "complained"})
#: Amazon took it, whatever became of it then.
OUT = ("sent", "no_such_address", "rejected", "not_taken", "complained")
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
    #: Why his user is asked before it goes. None: it goes by itself.
    asks: str | None = None


def bound(config) -> tuple[Binding, str]:
    origin, instance = config.remote_access.vibe_cloud.runtime_credentials()[:2]
    return Binding(origin, instance), mail.instance_label(config)


def word(conn) -> dict:
    """What avibe.bot said last: `open`, whether it sends for this Avibe at all, said to the pairing `of`; `ask_until`, since somebody has complained his user decides
    about each mail until then; `after`, the number up to which its outcomes are read; `lays`, whether larger files may go up to the store first."""
    raw = conn.scalar(select(state_meta.c.value_json).filter_by(key=mail_names.SENDING_WORD))
    return json.loads(raw) if raw else {}


def open_by_word(conn) -> bool:
    """Only to tell what would become of a mail, in a read and under any lock: neither the settings nor the pairing's secret is opened for it.
    Whoever writes one is asked by `offered`."""
    return word(conn).get("open") is True


def told(conn, epoch: str | None = None) -> bool | None:
    """What avibe.bot said last to this pairing: whether it sends from here. None: nothing yet, as before the first mailbox, when nobody asks."""
    said, epoch = word(conn), epoch or _epoch()
    return said.get("open") is True if epoch and said.get("of") == epoch else None


def offered(conn, epoch: str | None = None) -> bool:
    """Asked before one is written, so that nobody writes, or presses Send, for nothing. It opens nothing by itself: avibe.bot looks at its
    list once more for each mail. No word yet, or one that was said to another pairing, is a no. After that its last clear word counts, for a
    question that was lost says neither. A mail that his user has let go does not ask this: each try hears it from avibe.bot, and waits."""
    return told(conn, epoch) is True


def _epoch() -> str:
    from config.v2_config import V2Config

    return pairing_epoch(V2Config.load())


def remember(conn, until: str | None, after: int, *, open_: bool = True, of: str | None = None, lays: bool = False) -> None:
    values = dict(value_json=json.dumps(dict(open=open_, of=of or _epoch(), ask_until=until, after=after, **(dict(lays=True) if lays else {}))), updated_at=mail._now().isoformat())
    conn.execute(insert(state_meta).values(key=mail_names.SENDING_WORD, **values).on_conflict_do_update(index_elements=["key"], set_=values))


def room(conn) -> tuple[int, int]:
    """How many files go with a mail that is written now, and how many bytes of them together."""
    from vibe.mail_pieces import GATEWAY

    return (MOST, MOST_BYTES) if word(conn).get("lays") is True and GATEWAY and mail_goes_up.OPEN and not mail_goes_up.switched_off(conn) else (FILES, FILES_BYTES)


def _large(files) -> bool:
    """Whether the files of this mail go up first. Asked of the mail as it was written, so every version that knows it answers alike."""
    return sum(len(file.data) for file in files) > FILES_BYTES


def forbidden(conn, scope: dict, bot: str, name: str, to: str) -> str | None:
    """Why this mail may not go now, whoever has said yes to it, or None. Nothing here depends on when it was written."""
    if not mail_names.sending_released(conn, to):
        return "not_offered"
    if mail_names.recipient(conn, name) != bot or not mail._recipient_enabled(conn, bot):
        return "withdrawn"
    if mail_friends._entry(conn, scope, "blocked", person(to)):
        return "contact_blocked"
    return None


def asking(conn, scope: dict, bot: str) -> int:
    """How many mails of this partner wait for its user."""
    return conn.scalar(select(func.count()).select_from(_open(scope, "asks").add_columns(letters.c.id).join(
        letters, letters.c.id == sending.c.row_id).where(letters.c.from_bot == bot).subquery()))


def asks(conn, scope: dict, to: str, thread: str | None = None) -> str | None:
    """Why his user is to see this very mail before it goes, or None: he stands in Contacts, and that is his yes to all of them.
    ``thread``: of the automatic mail that it answers. Two machines are stopped there, and nobody before they are two."""
    if not contact(conn, scope, to):
        return "stranger"
    if thread and by_themselves(conn, thread, to) >= mail.MAX_HOPS:
        return "automatic"
    return "complained" if asked_lately(conn) else None


def by_themselves(conn, thread: str, to: str) -> int:
    """How many answers to automatic mails have gone to this person in this matter since his user last pressed Send in it. One that waits for him, or did not
    go, is none."""
    ours, theirs = letters.alias(), letters.alias()
    seen = conn.scalar(select(func.max(sending.c.approved_at)).join_from(sending, ours, ours.c.id == sending.c.row_id).where(ours.c.thread_id == thread))
    return conn.scalar(select(func.count()).select_from(ours.join(
        theirs, and_(theirs.c.thread_id == ours.c.thread_id, theirs.c.message_id == ours.c.in_reply_to)).join(outbox, outbox.c.row_id == ours.c.id).join(sending, sending.c.row_id == ours.c.id)).where(
        ours.c.thread_id == thread, ours.c.peer_instance_id == person(to), ours.c.date > (seen or ""), outbox.c.state != "failed", sending.c.state != "asks",
        func.json_extract(theirs.c.outside, "$.auto") == 1))


def asked_lately(conn) -> bool:
    """Somebody has complained, and his user sees each mail first until that is over."""
    return (word(conn).get("ask_until") or "") > mail._now().isoformat()


def _unproven(conn, scope: dict, address: str, facts: dict) -> bool:
    """It only uses the address of somebody in Contacts. An answer would reach him, about a matter that a forger has chosen, and unseen by
    his user. To a stranger's address the user is asked in any case, and sees what is proven."""
    return facts.get("proof") not in SOUND and bool(contact(conn, scope, address))


def answer(conn, scope: dict, bot: str, address: str, name: str, facts: dict, thread: str) -> str | None:
    """What becomes of an answer to this mail, written now: it `goes`, his user `asks` to see it first, or it does not go, for the mail is
    `unproven`, or for whatever else. `draft` asks the same again when one is written."""
    if not ordinary(address) or mail_names.reserved(name) or not open_by_word(conn) or forbidden(conn, scope, bot, name, address):
        return None
    if _unproven(conn, scope, address, facts):
        return "unproven"
    return "asks" if asks(conn, scope, address, thread if facts.get("auto") else None) else "goes"


def _clean(text: str, limit: int, without: str = "") -> str:
    kept = "".join(" " if ch.isspace() else ch for ch in mail_html.clean(text) if ch not in without)
    # "=?" begins an encoded word, and then the reader would see other words than stand here.
    return " ".join(_CONTROL.sub(" ", kept).split()).replace("=?", "= ?")[:limit].strip()


def draft(conn, binding: Binding, label: str, session_id: str, address: str, body: str, subject: str | None, answers: int | None, language: str = "en", epoch: str | None = None, sends_as: str | None = None) -> Draft:
    scope = asdict(binding)
    if not mail_names.sending_released(conn, address) or not offered(conn, epoch):
        raise MailError("outside_address")
    bot = mail._sender(conn, session_id)
    name = mail_names.writer(conn, bot)
    if not name:
        raise MailError("no_own_mailbox")
    parent, facts = None, {}
    if answers:
        parent = conn.execute(select(letters).where(letters.c.id == mail_box.parent(conn, bot, address, answers))).one()
        if not conn.scalar(select(came.c.row_id).filter_by(**scope, row_id=parent.id)):
            raise MailError("wrong_answer", number=answers)  # From before this pairing: its matter is not this owner's any more.
        name = parent.to_addr.partition("@")[0]
        if sends_as is None and mail_names.recipient(conn, name) != bot:
            raise MailError("reply_name_closed", name=name)
        facts = json.loads(parent.outside or "{}")
    if sends_as is not None:
        name = mail_names.sends_as(conn, bot, sends_as, label)
    if mail_names.reserved(name):  # From a time when it could still be opened.
        raise MailError("office_name", name=name)
    if refused := forbidden(conn, scope, bot, name, address):
        raise MailError(refused)
    if parent is not None and _unproven(conn, scope, address, facts):
        raise MailError("unproven_answer")
    why = asks(conn, scope, address, parent.thread_id if facts.get("auto") else None)
    if why:
        mail_asks.crowded(conn, scope, bot)
    if not body.strip() or "\0" in body:
        raise MailError("no_text")
    # As its user sees it, or the receiver would get a mail from nobody but an address. A name of which nothing may go out is none.
    usual = t("error.bots.mainBotDefaultName", language) if bot == "main" else bot
    called = mail_names.called(conn, bot, usual)
    display = ("" if "=?" in called else _clean(called, 100, "<>\"\\,;:@")) or usual
    if len(body.encode(errors="replace")) > mail.MAX_BODY_BYTES:
        raise MailError("too_large")
    subject = _clean(subject or "", mail.MAX_SUBJECT_CHARS)
    if not subject and parent is not None:
        subject = _clean(parent.subject if ANSWER.match(parent.subject) else f"Re: {parent.subject}", mail.MAX_SUBJECT_CHARS)
    if not subject:
        raise MailError("no_subject")
    mail._check_rates(conn, bot, "", mail._now(), peer_match=false())
    if not ordinary(address):
        raise MailError("invalid_address")  # Also one that stands in Contacts from before that was refused there.
    # As it stands in his Contacts, never as it was typed this time; else as it will stand before his eyes.
    entry = contact(conn, scope, address)
    local, _, domain = (json.loads(entry.payload_json)["address"] if entry else address).rpartition("@")
    refs = []
    if parent is not None and parent.peer_message_id and REFERENCE.match(parent.peer_message_id):
        above = conn.scalars(select(letters.c.peer_message_id).where(
            letters.c.thread_id == parent.thread_id, letters.c.date < parent.date, letters.c.peer_message_id.is_not(None)).order_by(letters.c.date)).all()
        # Also what the mail itself named: the other side may have begun it long before us.
        named = [*json.loads(parent.outside or "{}").get("refs", ()), *above]
        refs = [ref for ref in dict.fromkeys(named) if REFERENCE.match(ref) and ref != parent.peer_message_id][-19:] + [parent.peer_message_id]
    return Draft(bot, name, label, display, f"{local}@{domain.lower()}", subject, body.encode(errors="replace").decode(), parent, tuple(refs), why)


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


def _called(conn, paths, most: int = MOST) -> dict[str, str]:
    """What his files were called when he put them into the chat. There they lie under names of our own, which nobody outside should read."""
    c = media_objects.c
    there = [at for at in map(os.path.abspath, paths[:most]) if at.encode(errors="replace").decode() == at]  # A name that is no UTF-8 is none of his.
    return {at: name for at, name in conn.execute(select(c.local_path, c.file_name).where(
        c.local_path.in_(there), c.source == "user_upload", c.revoked_at.is_(None), c.file_name.is_not(None)).order_by(c.created_at)) if name.strip()} if there else {}


def _own_name(path: str, called) -> str:
    return mail_files.outgoing_name((called or {}).get(os.path.abspath(path)) or Path(path).name)


def _apart(name: str, used: set[str]) -> str:
    """Two files of one mail never have one name: in its text the name is the file."""
    stem, dot, end = name.rpartition(".")
    (stem, end), n = (stem, dot + end) if stem else (name, ""), 1
    while name.casefold() in used:
        n += 1
        more = f" ({n}){end}"
        name = stem.encode()[:100 - len(more.encode())].decode(errors="ignore").rstrip() + more
    used.add(name.casefold())
    return name


def read_files(paths, called=None, most: tuple[int, int] = (FILES, FILES_BYTES)) -> list[File]:
    """Copied now: whatever becomes of the file later, this is what goes out."""
    if len(paths) > most[0]:
        raise MailError("too_many_files", limit=most[0])
    found, room, used = [], most[1], set()
    for path in map(Path, paths):
        name = _apart(_own_name(str(path), called), used)
        if name.rpartition(".")[2].lower() in KINDS and "." in name:
            raise MailError("kind_refused", name=name)
        try:
            # A folder that does not answer (a Mac asks its user first, a disk is gone) must not hold up the letters of everybody.
            data = mail_sources.small(str(path), room + 1)
        except MailError as exc:
            raise MailError(exc.code, name=path.name) from None
        except (OSError, ValueError):
            raise MailError("no_such_file", name=path.name) from None
        room -= len(data)
        if room < 0:
            raise MailError("files_too_large", limit=most[1])
        kind = mail_html.picture(data[:12]) or (mimetypes.guess_type(name)[0] or "").lower()
        found.append(File(name, kind if _TYPE.match(kind) else "application/octet-stream", data))
    return found


def digest(letter_id: str, one: Draft, files: list[File]) -> str:
    """Of everything that goes out, each part with its length before it: a yes is for exactly this."""
    parts = [letter_id, one.name, one.label, one.display, one.to, one.subject, one.body, str(len(one.refs)), *one.refs, str(len(files))]
    for file in files:
        parts += [file.name, file.type, file.sum.hex()]
    whole = hashlib.sha256(b"avibe-mail:outgoing-letter:v1\0")
    for part in parts:
        data = part.encode()
        whole.update(len(data).to_bytes(8, "big") + data)
    return whole.hexdigest()


def _beside(uid: str):
    """The whole key of its place in the work table. The mail itself knows under which pairing it was written."""
    return and_(work.c.kind == mail.PAGE, work.c.slot == uid, *(
        work.c[key] == select(sending.c[key]).where(sending.c.row_id == uid).scalar_subquery() for key in ("backend_origin", "local_instance_id")))


def _page(conn, uid: str) -> dict:
    """The HTML that was made of this mail when it was written: `html`, and `seen` once his yes was for it too. It lies beside the mail, for an older version on
    the same data knows only the text, shows that and sends that. Nothing here: one such version wrote it, and it goes as bare text."""
    return json.loads(conn.scalar(select(work.c.payload_json).where(_beside(uid))) or "{}")


def formatted(conn, uid: str, approved: bool) -> str | None:
    """How it goes, and so how it is shown. A yes under an older version was for the text alone."""
    page = _page(conn, uid)
    return page.get("html") if page.get("seen") or not approved else None


def on_card(conn, uid: str, whole: str) -> str:
    """What he says yes to, as the page hands it back: the mail itself, and beside it the HTML in which he sees it."""
    return f"{whole}:{mail_html.digest(_page(conn, uid).get('html'))}"


def forget_page(conn, uid: str) -> None:
    """What he takes back leaves no words behind."""
    conn.execute(work.delete().where(_beside(uid)))


def _shown(file: File) -> bool:
    """It can stand in the text. One answer for the mail and for his card, which wants to know its size: avibe.bot asks for less."""
    return mail_files.picture(BytesIO(file.data)) is not None


def _format(text: str, files: list[File]) -> str:
    """How it looks there. What cannot be shown whole does not go at all: with its marks as they stand it would be out before the partner hears of it.
    One call to avibe.bot holds it all, and what would not fit there is not shown first."""
    page, line = mail_html.render(text, [mail_html.Shown(file.name, _shown(file)) for file in files])
    if page is None:
        raise MailError("mentions", places=[dict(why="bare", what=str(line or ""))])
    if sum(len(json.dumps(said)) for said in (page, text)) + sum(1000 if _large(files) else 4 * len(file.data) // 3 + 1000 for file in files) + 30_000 > CALL_BYTES:
        raise MailError("mentions", places=[dict(why="room", what="")])
    return page


def write(store: mail.MailStore, config, session_id: str, address: str, body: str, *, subject=None, files=(), answers=None, topic: str | None = None, sends_as: str | None = None, folder: str = "", told: dict | None = None) -> str:
    """Off the controller's loop. The files are copied before any lock; if no mail comes of it, they go again. ``folder``: where the command was given.
    ``told`` gets what the partner has to hear beside: `code`, lines that go with a path in them; `no_pictures`, files that a mail cannot show; `files` and
    `size` of those that go up first."""
    binding, label = bound(config)
    body = mail_html.clean(body)  # Before anything of it is kept or looked at: what cannot be seen on his card does not go out.
    rest = subject, answers, getattr(config, "language", None) or "en", pairing_epoch(config), sends_as
    with store._connection(history=True) as conn:
        first = draft(conn, binding, label, session_id, address, body, *rest)  # Whatever is refused anyway is refused before a file is read.
        called, most = _called(conn, files), room(conn)
    found, now = read_files(files, called, most), mail._now()
    enclosed = [mail_paths.Enclosed(file.name, _own_name(path, called), os.path.abspath(path)) for file, path in zip(found, files)]
    settled = mail_paths.settle(body, first.subject if subject else "", enclosed, folder)  # As it goes out. One that he took over from their mail is their own words.
    args = binding, label, session_id, address, settled.text, *rest
    page, shown = _format(settled.text, found), {file.name for file in found if _shown(file)}
    if told is not None:
        told.update({key: value for key, value in dict(code_lines=list(settled.code), no_pictures=sorted(settled.drawn - shown), **(dict(files=len(found), size=sum(len(file.data) for file in found)) if _large(found) else {})).items() if value})
    uid, letter_id = ulid(now), str(uuid4())
    try:
        with mail_files.copying():
            kept, _ = mail_files.save(uid, found, "")
        parcel = _parcel(uid, kept, found) if _large(found) else None  # Here, with every sum of theirs: below, the one writer is held.
        with store._connection(write=True, history=True, durable=True) as conn:
            one = draft(conn, *args)
            _keep(conn, binding, pairing_epoch(config), uid, letter_id, one, kept, digest(letter_id, one, found), now, topic, page)
            if parcel:
                mail_goes_up.keep(conn, asdict(binding), parcel, now)
                if not one.asks:  # Else with his yes, and before it nothing leaves.
                    conn.execute(outbox.update().filter_by(row_id=uid).values(state=mail_goes_up.STATE))
    except BaseException:
        shutil.rmtree(mail_files.root() / uid, ignore_errors=True)
        raise
    return uid


def _parcel(uid: str, kept: list[dict], files: list[File]) -> mail_goes_up.Parcel:
    """The copies beside the mail, as the lane that brings them up wants to have them."""
    from vibe.mail_pieces import PIECE

    def of(data: bytes) -> str:
        return sum43(hashlib.sha256(data).digest())

    return mail_goes_up.Parcel(uid, tuple(file.name for file in files), tuple(
        mail_sources.Source(str(mail_files.place(uid, place)), len(file.data), sum43(file.sum), tuple(of(file.data[at:at + PIECE]) for at in range(0, len(file.data), PIECE) or [0]))
        for place, file in zip(kept, files)))


def _keep(conn, binding: Binding, epoch: str, uid: str, letter_id: str, one: Draft, files: list[dict], whole: str, now: datetime, topic: str | None, page: str) -> None:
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
        files_json=json.dumps(files, ensure_ascii=False), digest=whole, topic=topic, state="ready", tries=0, due_at=stamp,
        until=(now + TRIED_FOR).isoformat()))
    mail_friends._put(conn, asdict(binding), mail.PAGE, uid, dict(html=page), now)
    if one.asks:
        ask(conn, uid, one.asks, now)
    mail_threads.keep_ours(conn, asdict(binding), thread=envelope.thread_id)
    conn.execution_options(mail_friends_changed=True)


def ask(conn, uid: str, why: str, now: datetime) -> None:
    """It waits for his user. The lane puts the card into the partner's chat, and ends it when nobody has decided."""
    conn.execute(sending.update().filter_by(row_id=uid).values(state="asks", reason=why, due_at=now.isoformat(), until=(now + ASKED_FOR).isoformat()))
    conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.state == "waiting").values(reason=ASKS[why]))
    conn.execution_options(mail_friends_changed=True)


def _written(row, uid: str) -> tuple[Draft, list[File] | None]:
    """The whole mail as it lies here. None instead of the files: one of them is not there any more."""
    one = Draft(row.from_bot, row.name, row.label, row.display, row.to_addr, row.subject, row.body, None, tuple(json.loads(row.refs_json)))
    try:
        return one, [File(file["name"], file["type"], _plain(mail_files.place(uid, file), MOST_BYTES + 1)) for file in json.loads(row.files_json)]
    except OSError:
        return one, None


def as_from(conn, uid: str, wanted: str, label: str) -> tuple[str, str] | None:
    """He sends it from another address of that partner than the one that stands on the card: the name, and what the mail is by its digest then.
    Read before the answer is written, for it takes the files. None: it is no ordinary mail."""
    row = conn.execute(select(sending, letters.c.to_addr, letters.c.from_bot, letters.c.subject, letters.c.body).join(
        letters, letters.c.id == sending.c.row_id).where(sending.c.row_id == uid)).first()
    if not row:
        return None
    one, files = _written(row, uid)
    if files is None or digest(row.letter_id, one, files) != row.digest:
        raise MailError("changed")
    name = mail_names.sends_as(conn, row.from_bot, wanted, label)
    if mail_names.reserved(name):  # As where it is written.
        raise MailError("office_name", name=name)
    return name, digest(row.letter_id, replace(one, name=name), files)


def decide(conn, scope: dict, epoch: str, uid: str, whole: str, send: bool, *, sends_as: tuple[str, str] | None = None) -> str:
    """His answer to the very mail he saw, and to no other. Where it stands now. It is spent with this: whatever comes next asks anew."""
    now = mail._now()
    row = conn.execute(select(sending, letters.c.to_addr, letters.c.from_bot).join(letters, letters.c.id == sending.c.row_id).where(
        sending.c.row_id.in_(_open(scope, "asks").where(sending.c.row_id == uid)))).first()
    if not row or on_card(conn, uid, row.digest) != whole or row.until <= now.isoformat():
        raise MailError("changed")
    if row.pairing_epoch != epoch:
        end(conn, uid, "pairing_reset")
        return "not_sent"
    if not send:
        end(conn, uid, "declined")
        return "declined"
    name, whole = sends_as or (row.name, row.digest)
    if refused := forbidden(conn, scope, row.from_bot, name, row.to_addr):
        end(conn, uid, refused)
        return "not_sent"
    stamp = now.isoformat()
    if page := _page(conn, uid):
        conn.execute(work.update().where(_beside(uid)).values(payload_json=json.dumps(dict(page, seen=mail_html.digest(page["html"])))))
    if sends_as:
        conn.execute(letters.update().filter_by(id=uid).values(from_addr=str(Address(name, row.label))))
    conn.execute(sending.update().filter_by(row_id=uid).values(name=name, digest=whole, state="ready", reason=None, approved_at=stamp, tries=0, due_at=stamp, until=(now + TRIED_FOR).isoformat()))
    conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.state == "waiting").values(reason=None, state=mail_goes_up.next_state(conn, scope, uid, now)))
    conn.execution_options(mail_friends_changed=True)
    return "sending"


def carding(conn, scope: dict, now: datetime) -> list:
    """The mails whose card is still owed, and those nobody has decided in time. Each stands due once for either."""
    return conn.execute(_open(scope, "asks").add_columns(sending.c.until, sending.c.topic, letters.c.from_bot, letters.c.to_addr, letters.c.subject).join(
        letters, letters.c.id == sending.c.row_id).where(sending.c.due_at <= now.isoformat()).order_by(sending.c.due_at).limit(20)).all()


def carded(store: mail.MailStore, uid: str) -> None:
    with store._connection(write=True, history=True) as conn:
        conn.execute(sending.update().filter_by(row_id=uid, state="asks").values(due_at=sending.c.until))


def undecided(store: mail.MailStore, uid: str) -> None:
    with store._connection(write=True, history=True) as conn:
        if conn.scalar(select(sending.c.row_id).where(sending.c.row_id == uid, sending.c.state == "asks", sending.c.until <= mail._now().isoformat())):
            end(conn, uid, "undecided")


def end(conn, uid: str, reason: str) -> None:
    """It does not go. Where an earlier try may have arrived, the receipt says that and not this."""
    mail.outbox_end(conn, (outbox.c.row_id == uid) & outbox.c.state.in_(("waiting", mail_goes_up.STATE)), reason)
    conn.execution_options(mail_friends_changed=True)  # The page and the card in the chat say so at once.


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
        conn.execution_options(mail_friends_changed=True)
        here = outbox.c.row_id == uid
        if state == "sent":
            mail.outbox_end(conn, here, None, accepted_at=mail._now().isoformat(), attempted_at=None)
            _known(conn, uid)
        elif state in FINAL:
            mail.outbox_end(conn, here, "not_accepted" if state == "refused" else state, attempted_at=None)
    if values:
        conn.execute(sending.update().filter_by(row_id=uid).values(**values))


def _known(conn, uid: str) -> None:
    """Whoever his user let it write to is known to this partner from now on, by this very address: an answer wakes it. It never spares a card."""
    row = conn.execute(select(sending, letters.c.to_addr, letters.c.from_bot).join(letters, letters.c.id == sending.c.row_id).where(
        sending.c.row_id == uid, sending.c.approved_at.is_not(None))).first()
    if row:
        conn.execute(insert(known).values(backend_origin=row.backend_origin, local_instance_id=row.local_instance_id, bot=row.from_bot, who=row.to_addr.lower(),
                                          key_id="", since=mail._now().isoformat()).on_conflict_do_nothing())


def standing(uid: str):
    """What the command waits for. `uncertain` is an answer too: it is not tried again."""
    row = outbox.c.row_id
    return select(mail_numbers.c.number, outbox.c.state, outbox.c.reason, outbox.c.attempted_at, letters.c.from_bot, sending.c.state.label("known")).join(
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


def next_at(conn, scope: dict, *states: str) -> str | None:
    return conn.scalar(_open(scope, *states).with_only_columns(func.min(sending.c.due_at)))


def due(conn, scope: dict, now: datetime) -> str | None:
    """The one that waits longest. A time far ahead comes from a clock that was set back."""
    c, stamp = sending.c, now.isoformat()
    return conn.scalar(_waiting(scope).where((c.due_at <= stamp) | (c.due_at > (now + timedelta(hours=2)).isoformat())).order_by(c.due_at, c.row_id).limit(1))


def told_until(conn, scope: dict, now: datetime) -> float | None:
    """How many days ago the last mail left of which avibe.bot may still have something to tell."""
    c = sending.c
    until = conn.scalar(select(c.until).where(*(c[key] == value for key, value in scope.items()), c.state.not_in(("asks", "ready")), c.until > _long_ago(now)).order_by(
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
    return row, ("pairing_reset" if row.pairing_epoch != epoch else forbidden(conn, scope, row.from_bot, row.name, row.to_addr)
                 or ("label_changed" if row.label != label else None))


def _asks_after_all(conn, scope: dict, row, now: datetime) -> bool:
    """He has taken him out of Contacts since it was written, or somebody has complained. His yes to this very mail stands."""
    why = None if row.approved_at else asks(conn, scope, row.to_addr)
    if why and row.attempted_at:  # It may be there already, so there is nothing to ask, and it is not tried again.
        end(conn, row.row_id, "not_confirmed")
    elif why:
        ask(conn, row.row_id, why, now)
    return bool(why)


def leaving(store: mail.MailStore, binding: Binding, epoch: str, label: str, uid: str, *, unheard: float | None = None) -> tuple[dict, int, bool] | None:
    """The call for one mail, which try it is, and whether an earlier one may have arrived. None: it has ended, or waits. In this transaction
    everything that allowed it is asked again. `unheard`: avibe.bot has not said whether somebody has complained, and is asked again after so long."""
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
        if _asks_after_all(conn, scope, row, now):
            return None
        tries = min(row.tries + 1, 20)
        if unheard is not None and not row.approved_at:
            conn.execute(sending.update().filter_by(row_id=uid).values(tries=tries, due_at=(now + timedelta(seconds=max(unheard, min(3600, 15 * 2 ** (tries - 1))))).isoformat()))
            return None
        page = _page(conn, uid)
        # In hand: longer than the call can take. No other service takes it up meanwhile, and if this one dies it is soon tried again.
        conn.execute(sending.update().filter_by(row_id=uid).values(tries=tries, due_at=(now + IN_HAND).isoformat()))
    one, files = _written(row, uid)
    html = page.get("html") if page.get("seen") or not row.approved_at else None
    if files is None or digest(row.letter_id, one, files) != row.digest or page.get("seen", mail_html.digest(html)) != mail_html.digest(html):
        with store._connection(write=True, history=True) as conn:
            end(conn, uid, "failed")  # Something here is not what was written any more.
        return None
    return dict(letter_id=row.letter_id, name=one.name, label=one.label, display=one.display, to=one.to, subject=one.subject, text=one.body,
                files=[dict(name=f.name, type=f.type, size=len(f.data), sha256=sum43(f.sum)) if _large(files)
                       else dict(name=f.name, type=f.type, data=base64.b64encode(f.data).decode()) for f in files],
                in_reply_to=one.refs[-1] if one.refs else None, references=list(one.refs), **(dict(html=html) if html else {})), tries, bool(row.attempted_at)


def parted(store: mail.MailStore, binding: Binding, epoch: str, label: str, uid: str) -> None:
    """From here on it may be at Amazon, whatever comes back. Written before the first byte goes, and asked once more: opening the way takes
    seconds, and what he took back or forbade meanwhile stays here."""
    with store._connection(write=True, history=True, durable=True) as conn:
        row, refused = _asked(conn, asdict(binding), epoch, label, uid)
        if row and not refused and not _asks_after_all(conn, asdict(binding), row, mail._now()):
            conn.execute(sending.update().filter_by(row_id=uid, state="ready").values(state="sending"))
            conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.attempted_at.is_(None)).values(attempted_at=mail._now().isoformat()))
            return
        if refused:
            end(conn, uid, refused)
    raise NoLonger


def up_again(store: mail.MailStore, binding: Binding, uid: str) -> None:
    """avibe.bot has not all of its files any more: it rested too long. They go up once more, from the copies here. Not for ever: a store that keeps nothing would
    have all of it brought again and again."""
    with store._connection(write=True, history=True) as conn:
        scope, now = asdict(binding), mail._now()
        conn.execute(sending.update().filter_by(row_id=uid, state="sending").values(state="ready"))
        said = mail_goes_up.payload(conn, scope, uid)
        times = (said or {}).get("times", 0) + 1
        if said is None or times > ANEW:
            conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.state == "waiting").values(attempted_at=None))
            end(conn, uid, "files_missing")
            return
        mail_goes_up.save(conn, scope, uid, dict(said, times=times), now)
        conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.state == "waiting").values(attempted_at=None, state=mail_goes_up.next_state(conn, scope, uid, now)))


def after_no(store: mail.MailStore, uid: str, *, never: bool, reason: str | None = None, why: str | None = None, wait: float = 0) -> None:
    """This try has not brought it to Amazon. `never`: and no earlier one has either, so nobody may say that it could have gone."""
    with store._connection(write=True, history=True) as conn:
        if never:
            conn.execute(outbox.update().where(outbox.c.row_id == uid, outbox.c.state == "waiting").values(attempted_at=None))
            conn.execute(sending.update().filter_by(row_id=uid, state="sending").values(state="ready"))
        if reason:
            conn.execute(sending.update().filter_by(row_id=uid).values(reason=why))
            end(conn, uid, "stopped_still" if reason == "stopped" and _heard_of_the_stop(conn, uid) else reason)
        else:
            _rest(conn, uid, wait)


def _heard_of_the_stop(conn, uid: str) -> bool:
    """This partner has been asked to tell its user since the last mail of its own that went out. Once is enough. One that went out and came
    back, or was reported, went out all the same: it is what the next stop comes from."""
    mine, ours, c, s, told = letters.alias("mine"), sending.alias("ours"), letters.c, sending.c, outbox.c.reason.in_(("stopped", "stopped_still"))
    last = select(told).join(sending, s.row_id == outbox.c.row_id).join(letters, c.id == s.row_id).join(mine, mine.c.id == uid).join(ours, ours.c.row_id == uid).where(
        c.id != uid, c.from_bot == mine.c.from_bot, s.backend_origin == ours.c.backend_origin, s.local_instance_id == ours.c.local_instance_id,
        told | s.state.in_(OUT))
    return bool(conn.scalar(last.order_by(c.date.desc(), c.id.desc()).limit(1)))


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
