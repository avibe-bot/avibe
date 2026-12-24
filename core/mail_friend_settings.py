"""Private friend projections and local entry-ID operations. No network calls."""
from __future__ import annotations

from dataclasses import dataclass
import json

from sqlalchemy import func, select

from core import mail, mail_friends as grants, mail_names, mail_pins
from core.mail import MailError
from core.mail_content import _CONTROL
from core.mail_friends import Friends, friends, work
from core.mail_pins import Peer


def _address(text, local):
    if not isinstance(text, str) or not text.isascii() or "@" not in text:
        raise MailError("bare_avibe" if isinstance(text, str) and text.lower().endswith(mail._SUFFIX) else "invalid_address")
    name, _, domain = text.lower().partition("@")
    label = domain.removesuffix(mail._SUFFIX)
    try:
        mail_names.check_name(name)
    except mail_names.Refused:
        raise MailError("invalid_address") from None
    if not mail._LABEL.fullmatch(label):
        raise MailError("invalid_address")
    if label in (local, "local"):
        raise MailError("self")
    return name, label


def _note(note, error="invalid_request"):
    if not isinstance(note, str) or len(note) > 100 or _CONTROL.search(note):
        raise MailError(error)
    return note


def _check_label(conn, book, label):
    if grants._owner(conn, book.scope, label) == book.binding.local_instance_id:
        raise MailError("self")
    known = grants.resolve(conn, book.binding, label)
    if known:
        raise MailError("already_asked" if known.state == "asked" else "already_friend", avibe=label)


def propose(conn, book: Friends, session: str, address: str, note: str) -> dict:
    bot = mail._sender(conn, session)
    if not mail_names.writer(conn, bot):
        raise MailError("no_own_mailbox")
    name, label = _address(address, book.label)
    _note(note, "too_long")
    now = mail._now()
    grants.expire_local(conn, book.scope, now)
    _check_label(conn, book, label)
    if grants._entry(conn, book.scope, "proposal", label):
        raise MailError("already_asked", avibe=label)
    if conn.scalar(select(func.count()).select_from(work).filter_by(**book.scope, kind="proposal")) >= 20:
        raise MailError("limit")
    address = f"{name}@{label}"
    grants._put(conn, book.scope, "proposal", label, dict(address=address, bot=bot, session=session, reason=note),
                now, due=now + grants.LIFETIME)
    return {"to": address}


def _entry(row):
    by = dict(kind="bot" if row.added_by else "owner", bot=row.added_by)
    base = dict(id=row.entry_id, avibe=row.label, address=f"{row.name}@{row.label}")
    if row.state in ("asked", "no_answer"):
        return dict(**base, note=row.note or "", by=by, at=row.since,
                    state="waiting" if row.state == "asked" else "no_answer")
    changed = dict(on=row.key_changed, ask_at=None) if row.key_changed else None
    return dict(**base, name=None, since=row.since, added_by=by, state=row.state,
                key_changed=changed, same_owner_claim=bool(row.same_owner))


def _incoming(conn, book, row, data):
    peer = Peer(**data["peer"])
    known = grants.resolve(conn, book.binding, peer.label)
    warning = None
    if known and known.instance_id != row.slot and known.state in grants._ACTIVE:
        warning = dict(kind="other_avibe", friend=f"{known.name}@{known.label}")
    pin = mail_pins._pin(conn, book.binding, row.slot)
    return dict(id=row.id, avibe=peer.label, address=f"{data['from']}@{peer.label}", name=data["subject"] or None,
                wants=data["to"], note=data["note"], at=row.created_at, same_owner_claim=data["same_owner"],
                warning=warning, key_changed_on=row.created_at[:10] if pin and pin.keys() != peer.keys() else None)


def read(conn, book: Friends, *, count: bool) -> dict:
    now = mail._now().isoformat()
    if count:
        waiting = select(func.count()).select_from(work).filter_by(**book.scope).where(
            work.c.kind.in_(("incoming", "proposal")), work.c.due_at > now)
        return dict(waiting=conn.scalar(waiting))
    result = dict(cannot_check=False, friends=[], requests=[], proposals=[], sent=[], blocked=[])
    for row in conn.execute(select(friends).filter_by(**book.scope).where(friends.c.state != "ended")):
        result["sent" if row.state in ("asked", "no_answer") else "friends"].append(_entry(row))
    for row in conn.execute(select(work).filter_by(**book.scope).where(work.c.kind.in_(("incoming", "proposal", "blocked")))):
        if row.due_at and row.due_at <= now:
            continue
        data = json.loads(row.payload_json)
        if row.kind == "incoming":
            result["requests"].append(_incoming(conn, book, row, data))
        elif row.kind == "proposal":
            result["proposals"].append(dict(id=row.id, at=row.created_at, **data))
        else:
            result["blocked"].append(dict(id=row.id, at=row.created_at, avibe=data["label"], name=data["name"],
                                          address=f"{data['address']}@{data['label']}"))
    return result


@dataclass(frozen=True)
class Target:
    name: str
    label: str
    note: str
    proposer: str | None = None
    instance: str | None = None


def validate(action, data):
    keys = {"add": {"address", "note", "confirmed"}, "answer": {"id", "answer", "confirmed"},
            "again": {"id", "confirmed"}}.get(action, {"id"})
    if (not isinstance(data, dict) or data.keys() - keys or type(data.get("confirmed", False)) is not bool
            or any(not isinstance(data[k], str) or _CONTROL.search(data[k]) for k in data.keys() - {"confirmed"})
            or (action != "add" and not data.get("id")) or (action == "add" and "address" not in data)
            or (action == "answer" and data.get("answer") not in ("agree", "dismiss", "decline", "block"))):
        raise MailError("invalid_request")


def _work(conn, book, entry_id):
    row = conn.execute(select(work).filter_by(**book.scope, id=entry_id).where(
        work.c.kind.in_(("proposal", "incoming")), work.c.due_at > mail._now().isoformat())).first()
    if not row:
        raise MailError("changed")
    return row


def _listed(conn, book, entry_id, states):
    row = conn.execute(select(friends).filter_by(**book.scope, entry_id=entry_id)).first()
    if not row or row.state not in states:
        raise MailError("changed")
    return row


def target(conn, book, action, data) -> Target | None:
    if action == "add":
        result = Target(*_address(data["address"], book.label), _note(data.get("note", "")))
    elif action == "again":
        row = _listed(conn, book, data["id"], ("no_answer",))
        result = Target(row.name, row.label, row.note or "", row.added_by, row.instance_id)
    elif action == "answer" and data["answer"] == "agree":
        row = _work(conn, book, data["id"])
        if row.kind == "incoming":
            return None
        info = json.loads(row.payload_json)
        result = Target(*_address(info["address"], book.label), info["reason"], info["bot"])
    else:
        return None
    if not result.instance:
        _check_label(conn, book, result.label)
    if not mail_names.open_generation(conn):
        raise MailError("no_own_mailbox")
    return result


def apply(conn, book: Friends, action, data, expected: Target | None, peer: Peer | None) -> dict:
    now, uid = mail._now(), data.get("id")
    if expected:
        if not peer or target(conn, book, action, data) != expected:
            raise MailError("changed")
        book._grant(conn, peer, expected.name, now, note=expected.note, proposer=expected.proposer,
                    confirmed=data.get("confirmed", False))
        if action == "answer":
            conn.execute(work.delete().filter_by(**book.scope, kind="proposal", id=uid))
        return _entry(grants._friend(conn, book.scope, peer.instance_id))
    if action == "answer":
        row = _work(conn, book, uid)
        if row.kind == "incoming":
            book.answer_in(conn, uid, data["answer"])
            if data["answer"] == "agree":
                return _entry(grants._friend(conn, book.scope, row.slot))
        elif data["answer"] == "decline":
            grants.decline(conn, json.loads(row.payload_json))
            conn.execute(work.delete().filter_by(**book.scope, id=uid))
            grants.changed(conn)
        else:
            raise MailError("invalid_request")
    elif action == "unblock":
        book.unblock_in(conn, uid)
    elif action in ("withdraw", "remove", "block"):
        states = ("asked", "no_answer") if action == "withdraw" else ("friend", "stopped")
        book.remove_in(conn, _listed(conn, book, uid, states), block=action == "block")
    else:
        raise MailError("invalid_request")
    return {}
