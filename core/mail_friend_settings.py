"""Private friend projections and local entry-ID operations. No network calls."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
import json
import re

from sqlalchemy import case, func, select, tuple_, union_all

from core import mail, mail_friends as grants, mail_key_notices, mail_names, mail_own, mail_people, mail_pins, mail_quiet
from core.mail import MailError
from core.mail_content import _CONTROL
from core.mail_friends import Friends, friends, work
from core.mail_pins import Peer
from core.vibe_agents import BOT_METADATA_KEY
from storage.models import agents, mail_letters, mail_outbox, mail_peer_refs, mail_pins as pins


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


def _line(text, limit, error="invalid_request"):
    if not isinstance(text, str) or len(text) > limit or _CONTROL.search(text):
        raise MailError(error)
    return text


def _check_label(conn, book, label, name=None):
    """``name``: whom he wants there. Another partner of a friend's Avibe is not yet one of his."""
    if grants._owner(conn, book.scope, label) == book.binding.local_instance_id:
        raise MailError("self")
    known = grants.resolve(conn, book.binding, label)
    if known and not (name and grants.beside(conn, book.binding, label, name)):
        if known.state == "asked":
            raise MailError("already_asked", avibe=label)
        raise MailError("already_friend", avibe=label, state="blocked" if known.blocked_at else known.state)


def propose(conn, book: Friends, session: str, address: str, note: str) -> dict:
    bot = mail._sender(conn, session)
    if not mail_names.writer(conn, bot):
        raise MailError("no_own_mailbox")
    name, label = _address(address, book.label)
    _line(note, 100, "too_long")
    now = mail._now()
    grants.expire_local(conn, book.scope, now)
    _check_label(conn, book, label, name)
    if grants._entry(conn, book.scope, "proposal", label):
        raise MailError("already_asked", avibe=label)
    if conn.scalar(select(func.count()).select_from(work).filter_by(**book.scope, kind="proposal")) >= 20:
        raise MailError("limit")
    address = f"{name}@{label}"
    uid = grants._put(conn, book.scope, "proposal", label, dict(address=address, bot=bot, session=session, reason=note),
                      now, due=now + grants.LIFETIME)
    mail_key_notices.ask(conn, book.scope, "propose:", label, uid, address, now, again=grants.LIFETIME, name=mail_names._bots(conn).get(bot) or (None if bot == "main" else bot))
    return {"to": address}


def retract(conn, book: Friends, session: str, address: str) -> dict:
    bot = mail._sender(conn, session)
    name, label = _address(address, book.label)
    address = f"{name}@{label}"
    now = mail._now()
    grants.expire_local(conn, book.scope, now)
    friend = grants.resolve(conn, book.binding, label)
    if friend and friend.state in ("friend", "stopped") and grants.stands(conn, book.scope, friend, name):
        raise MailError("is_friend", avibe=label)
    proposal = grants._entry(conn, book.scope, "proposal", label)
    if proposal:
        info = json.loads(proposal.payload_json)
        if info["bot"] == bot and info["address"] == address:
            conn.execute(work.delete().filter_by(**book.scope, id=proposal.id))
            grants.changed(conn)
            return {"address": address, "was": "proposal"}
    if friend and friend.state == "asked" and friend.added_by == bot and friend.name == name:
        book.remove_in(conn, friend)
        return {"address": address, "was": "request"}
    raise MailError("no_open_request")


def _partners(conn):
    # agent_bot_record deliberately excludes removed roles. Read only the
    # two display fields from the retained Agent record; never grant a role.
    def field(key):
        return func.json_extract(agents.c.metadata_json, f"$.{BOT_METADATA_KEY}.{key}")

    names = dict(conn.execute(select(field("handle"), field("display_name")).where(field("handle").is_not(None))).all())
    return names


def _bot(names, handle):
    return dict(bot=handle, name=names.get(handle) or handle)


def _between(scope, route, *columns):
    """Letters of this pairing in one direction. A reset takes the binding off
    the rows and keeps the history, so no later pairing or owner calls it a
    friend's, even when the same number returns. Quiet ones have their own page, and
    so has what it wrote as a stranger, under a key that is not the friend's, also after it was let through (`_abroad`)."""
    c = mail_letters.c
    seal = mail_peer_refs if route == "incoming" else mail_outbox
    where = (c.stranger.is_(None), ~seal.c.peer_instance_id.contains("#")) if route == "incoming" else (seal.c.stranger.is_(None),)
    return select(*columns).join(seal, seal.c.row_id == c.id).where(
        c.route == route, c.quiet.is_(None), *where, *(seal.c[k] == v for k, v in scope.items()))


def _abroad(scope, route, *columns):
    """What a partner wrote to an Avibe that is no friend, and what came back or was let through by him. It is in no box, for
    whoever was written to is known; and it is under no card, for nobody made a friend of it. Not of one he has blocked, as with friends."""
    c, shut = mail_letters.c, work.alias("shut_out").c
    blocked = (select(shut.id).where(*(shut[k] == v for k, v in scope.items()), shut.kind == "blocked", shut.slot == c.peer_instance_id).exists()
               | select(friends.c.instance_id).filter_by(**scope).where(friends.c.instance_id == c.peer_instance_id, friends.c.blocked_at.is_not(None)).exists())
    seal = mail_peer_refs if route == "incoming" else mail_outbox
    where = (c.stranger.is_(None), c.outside.is_(None), seal.c.peer_instance_id.contains("#")) if route == "incoming" else (seal.c.stranger.is_(True),)
    return select(*columns).join(seal, seal.c.row_id == c.id).where(
        c.route == route, c.quiet.is_(None), ~blocked, *where, *(seal.c[k] == v for k, v in scope.items()))


def _dealings(conn, book, names, instances) -> dict:
    """How many letters went to and fro, for each partner of these Avibes by its name there: (instance, name) -> with whom here."""
    c, result = mail_letters.c, {}
    if not instances:
        return result

    def direction(route, bot, address):
        return _between(book.scope, route, c.peer_instance_id.label("peer"), func.substr(address, 1, func.instr(address, "@") - 1).label("name"),
                        bot.label("bot"), c.date.label("at")).where(c.peer_instance_id.in_(instances), bot != "")

    both = union_all(direction("incoming", c.to_bot, c.from_addr), direction("outgoing", c.from_bot, c.to_addr)).subquery().c
    last = func.max(both.at)
    for peer, name, bot, count, at in conn.execute(select(both.peer, both.name, both.bot, func.count(), last).group_by(both.peer, both.name, both.bot).order_by(last.desc())):
        result.setdefault((peer, name), []).append(dict(**_bot(names, bot), letters=count, last=at))
    return result


def sent_state(row, *, stranger=False) -> dict:
    """What is known about a letter of ours, as its page and its row in the list say it."""
    state, reason = row.state or "unknown", row.reason
    if stranger and state == "accepted":
        return dict(state="left", reason=None, uncertain=False)  # Whether it came is never told, so no day ends the waiting.
    if state == "accepted" and row.accepted_at and row.accepted_at <= (mail._now() - timedelta(days=14)).isoformat():
        state, reason = "failed", "expired"  # Gone from avibe.bot, also before the exchange has swept it.
    return dict(state=state, reason=reason, uncertain=bool(state == "waiting" and row.attempted_at))


def letter(conn, book: Friends, uid: str, bot: str, at: str | None) -> dict:
    """One letter between a friend and a partner, the newest unless ``at`` names it, and what is older.

    For the owner, read only: the partner's own read state never changes, and
    the letters are the ones that ``_dealings`` counts on the friend's card.
    With an Avibe that is no friend there is no card: ``uid`` is the letter's own.
    """
    c, o = mail_letters.c, mail_outbox.c
    one = grants.contact(conn, book.scope, uid)
    friend = one.row if one else conn.execute(select(friends).filter_by(**book.scope, entry_id=uid)).first()
    contact = None if friend else mail_people.find(conn, book.scope, uid)
    abroad = None if friend or contact or not mail_names.strangers_released(conn) else next(filter(None, (
        conn.scalar(_abroad(book.scope, route, c.peer_instance_id).where(c.id == uid, side == bot))
        for route, side in (("incoming", c.to_bot), ("outgoing", c.from_bot)))), None)
    if abroad:
        at = at or uid
    elif not contact and (not friend or friend.blocked_at or friend.state not in ("friend", "stopped")):
        raise MailError("changed")
    data = json.loads(contact.payload_json) if contact else {}

    def sides(*columns):
        if contact:  # Nothing goes out to him yet.
            yield mail_people.between(book.scope, contact.slot, bot).with_only_columns(*columns)
            return
        # One index per direction. A single OR over both would sort the whole box.
        for route, side in (("incoming", c.to_bot), ("outgoing", c.from_bot)):
            query = (_abroad if abroad else _between)(book.scope, route, *columns).where(side == bot, c.peer_instance_id == (abroad or friend.instance_id))
            yield query.where((c.from_bot if route == "incoming" else c.to_bot) == f"{one.name}@{friend.instance_id}") if one and one.name else query

    def newest(*where):
        rows = [conn.execute(query.where(*where).order_by(c.date.desc(), c.id.desc()).limit(1)).first()
                for query in sides(c.id, c.date)]
        return max((r for r in rows if r), key=lambda r: (r.date, r.id), default=None)

    row = newest(c.id == at) if at else newest()
    if not row:
        raise MailError("changed")
    before = tuple_(c.date, c.id) < (row.date, row.id)
    if friend and friend.added_by == mail_own.OWN:  # A card there is one partner's, and so is what is older.
        theirs = case((c.route == "incoming", c.from_addr), else_=c.to_addr)
        theirs = func.substr(theirs, 1, func.instr(theirs, "@") - 1)  # Its Avibe may have had another name then.
        before &= theirs == conn.scalar(select(theirs).where(c.id == row.id))
    older = newest(before)
    more = sum(conn.scalar(query.where(before)) for query in sides(func.count())) if older else 0
    full = conn.execute(select(c.id, c.from_addr, c.to_addr, c.route, c.outside, c.subject, c.body, o.state, o.reason, o.attempted_at,
                               o.accepted_at).outerjoin(mail_outbox, o.row_id == c.id).where(c.id == row.id)).one()
    mine = full.route == "outgoing"
    address = (full.to_addr if mine else full.from_addr).removesuffix(mail._SUFFIX)
    if abroad:
        name = None
    elif contact:
        name = data.get("nickname") or data.get("name")
    elif friend.added_by == mail_own.OWN:
        name = mail_own.called(conn, book.scope)[friend.entry_id].get(address.split("@")[0])
    else:
        name = one.shown
    return dict(id=row.id, mine=mine, partner=_bot(_partners(conn), bot), friend=dict(address=address, name=name),
                address=full.from_addr.removesuffix(mail._SUFFIX), at=row.date, subject=full.subject, text=full.body,
                **(sent_state(full, stranger=bool(abroad)) if mine else dict(state=None, reason=None, uncertain=False)),
                older=older.id if older else None, more=more, **(dict(stranger=True) if abroad else {}),
                **(dict(proof=json.loads(full.outside)["proof"], **mail_quiet._facts(conn, full)) if full.outside else {}))


def _whoever(history, instance):
    """Of a friendship from before 12-24, which names nobody: everybody there."""
    found = {}
    for each in (each for (peer, _), some in history.items() if peer == instance for each in some):
        one = found.setdefault(each["bot"], dict(each, letters=0))
        one.update(letters=one["letters"] + each["letters"], last=max(one["last"], each["last"]))
    return sorted(found.values(), key=lambda each: each["last"], reverse=True)


def _entry(row, names, dates, history):
    kind = "them" if row.asked_us else "bot" if row.added_by else "owner"
    by = dict(kind=kind, **_bot(names, row.added_by))
    base = dict(id=row.entry_id, avibe=row.label, address=f"{row.name}@{row.label}" if row.name else row.label,
                name=row.nickname or row.display_name, named=bool(row.nickname))
    if row.state in ("asked", "no_answer"):
        return dict(**base, note=row.note or "", by=by, at=row.since,
                    state="waiting" if row.state == "asked" else "no_answer")
    changed = dict(on=row.key_changed, ask_at=None) if row.key_changed else None
    people = history.get((row.instance_id, row.name), []) if row.name else _whoever(history, row.instance_id)
    return dict(**base, since=row.since, added_by=by, state=row.state, key_changed=changed, same_owner=row.same_owner,
                key_since=dates.get(row.instance_id), remark=row.remark, last=people[0]["last"] if people else None,
                **{"with": people})


def _one(conn, book, instance, name=None):
    """``name``: which address of it, where there is more than one."""
    row, one = grants._friend(conn, book.scope, instance), grants.contacts(conn, book.scope, instance).get(f"{name}@{instance}") if name else None
    date = conn.scalar(select(pins.c.key_since).filter_by(**book.scope, instance_id=instance))
    # No history aggregation under the writer: the settings read fills it in.
    names = _partners(conn)
    return _beside(one, names, {instance: date}, {}) if one and one.also else _entry(row, names, {instance: date}, {})


def _beside(one, names, dates, history):
    """One more address of a friend's Avibe: what is the Avibe's is that of the friendship."""
    people = history.get((one.row.instance_id, one.name), [])
    return dict(_entry(one.row, names, dates, {}), id=one.id, address=f"{one.name}@{one.row.label}", name=one.shown, named=bool(one.nickname), remark=one.remark, since=one.since,
                added_by=dict(kind="owner", **_bot(names, None)), last=people[0]["last"] if people else None, **{"with": people})


def _put_out(row, was):
    data = json.loads(row.payload_json)
    return dict(id=row.id, at=row.created_at, was=was, avibe=data["label"], name=data["name"] or None, address=f"{data['address']}@{data['label']}")


def _incoming(conn, book, row, data, names):
    peer = Peer(**data["peer"])
    known = grants.resolve(conn, book.binding, peer.label)
    warning = None
    if known and known.instance_id != row.slot:
        warning = dict(kind="other_avibe", friend=f"{known.name}@{known.label}" if known.name else known.label)
    elif not known and grants.another(conn, book.scope, peer.label, row.slot):
        warning = dict(kind="other_avibe", friend=f"{data['from']}@{peer.label}", former=True)
    pin = mail_pins._pin(conn, book.binding, row.slot)
    return dict(id=row.id, avibe=peer.label, address=f"{data['from']}@{peer.label}", name=data["subject"] or None,
                wants=_bot(names, data.get("bot") or mail_names.recipient(conn, data["to"])),
                note=data["note"], at=row.created_at, same_owner_claim=data["same_owner"],
                warning=warning, key_changed_on=row.created_at[:10] if pin and pin.keys() != peer.keys() else None)


def read(conn, book: Friends, *, count: bool) -> dict:
    now = mail._now().isoformat()
    if count:
        waiting = select(func.count()).select_from(work).filter_by(**book.scope).where(
            work.c.kind.in_(("incoming", "proposal", mail_own.ASK)),  # An answered question may have a day of its own, and counts no more.
            (work.c.kind != mail_own.ASK) & (work.c.due_at > now) | mail_own.open_question(book.scope))
        return dict(waiting=conn.scalar(waiting))
    result = dict(cannot_check=False, friends=[], requests=[], proposals=[], sent=[], blocked=[])
    from core.mail_exchange_work import registered

    # From an address that does not work yet nobody asks: the other side would add exactly that one.
    if registered(conn, book.store.config) and (asking := [each for each in grants.senders(conn, book.label) if not mail_names.opening(conn, each["bot"])]):
        result["senders"] = asking
    names = _partners(conn)
    rows = conn.execute(select(friends).filter_by(**book.scope).where(friends.c.state != "ended")).all()
    pending = conn.execute(select(work).filter_by(**book.scope).where(work.c.kind.in_(("incoming", "proposal", "blocked")))).all()
    quiet = mail_quiet.counts(conn, book) if any(r.blocked_at for r in rows) or any(r.kind == "blocked" for r in pending) else {}
    dates = dict(conn.execute(select(pins.c.instance_id, pins.c.key_since).filter_by(**book.scope)).all())
    dealings = _dealings(conn, book, names, [row.instance_id for row in rows if not row.blocked_at and row.state in ("friend", "stopped")])
    result.update((key, found) for key, found in zip(("own", "own_asks"), mail_own.listed(conn, book.scope, dealings)) if found)
    refused = set(conn.scalars(select(work.c.slot).filter_by(**book.scope, kind=mail_own.NO)))
    for row in rows:
        if row.added_by == mail_own.OWN:
            continue
        if row.blocked_at:
            result["blocked"].append(dict(id=row.entry_id, avibe=row.label, address=f"{row.name}@{row.label}",
                                          name=row.nickname or row.display_name, at=row.blocked_at, was="friend",
                                          quiet=quiet.get(row.instance_id, 0)))
            continue
        group = "sent" if row.state in ("asked", "no_answer") else "friends"
        result[group].append(_entry(row, names, dates, dealings))
    result["friends"].extend(_beside(one, names, dates, dealings) for one in grants.contacts(conn, book.scope).values() if one.also and not one.row.blocked_at)
    if mail_names.outside_released(conn):
        result["friends"].extend(mail_people.listed(conn, book.scope, names))
        if mail_names.outside_word(conn) == "open":
            result["ordinary"] = True
    result["friends"].sort(key=lambda r: (r["last"] or "", r["since"] or ""), reverse=True)
    for row in pending:
        if row.due_at and row.due_at <= now:
            continue
        data = json.loads(row.payload_json)
        if row.kind == "incoming":
            result["requests"].append(_incoming(conn, book, row, data, names))
        elif row.kind == "proposal":
            result["proposals"].append(dict(id=row.id, at=row.created_at, name=names.get(data["bot"]) or data["bot"], **data))
        else:
            result["blocked"].append(dict(_put_out(row, "own" if row.slot in refused else "request"), quiet=quiet.get(row.slot, 0)))
    return result


@dataclass(frozen=True)
class Target:
    name: str
    label: str
    note: str
    proposer: str | None = None
    instance: str | None = None
    asks_as: str | None = None


def validate(action, data):
    keys = {"add": {"address", "name", "note", "confirmed", "from"}, "answer": {"id", "answer", "confirmed"},
            "edit": {"id", "name", "remark", "partner"}, "find": {"address"}, "again": {"id", "confirmed"},
            "read": {"id", "bot", "at"}, "hand_over": {"id", "all", "thread"}, "fetch": {"id", "n"}, "own": {"id", "answer"}, "letters": {"box", "card", "bot", "before", "like", "name", "q"},
            "threads": {"box", "card", "bot", "pages", "like", "name", "q"}, "thread": {"id", "before", "alone"}, "decide": {"id", "answer", "digest"}}.get(action, {"id"})
    listing = action in ("letters", "threads")
    if (not isinstance(data, dict) or data.keys() - keys or type(data.get("confirmed", False)) is not bool
            or type(data.get("all", False)) is not bool or type(data.get("thread", False)) is not bool
            or any(not isinstance(data[k], str) or _CONTROL.search(data[k]) for k in data.keys() - {"confirmed", "all", "thread"})
            or (action not in ("add", "find") and not listing and not data.get("id"))
            or (listing and (max(map(len, data.values()), default=0) > 256 or data.get("box", "all") not in ("all", "strangers", "junk") or not all(data.values())
                                         or {"card", "like"} <= data.keys()
                                         or "before" in data and not all(data["before"].partition("|"))
                                         or "pages" in data and not re.fullmatch("[1-9][0-9]{0,2}", data["pages"])))
            or (action in ("add", "find") and "address" not in data)
            or (action == "edit" and (not data.keys() & {"name", "remark"} or not re.fullmatch("[a-z0-9-]{2,32}", data.get("partner", "main"))))
            or (action == "read" and not data.get("bot"))
            or (action == "fetch" and not re.fullmatch("[0-9]", data.get("n", "")))
            or ("name" in data and listing and ("card" not in data or not re.fullmatch("[a-z0-9-]{2,32}", data["name"])))
            or (action == "decide" and (data.get("answer") not in ("send", "decline") or not data.get("digest")))
            or (action == "own" and data.get("answer") not in ("mine", "not_mine"))
            or (action == "answer" and data.get("answer") not in ("agree", "dismiss", "decline", "block"))):
        raise MailError("invalid_request")
    _line(data.get("name", ""), 64)
    _line(data.get("remark", ""), 200)


def _work(conn, book, entry_id):
    row = conn.execute(select(work).filter_by(**book.scope, id=entry_id).where(
        work.c.kind.in_(("proposal", "incoming")), work.c.due_at > mail._now().isoformat())).first()
    if not row:
        raise MailError("changed")
    return row


def _listed(conn, book, entry_id, states):
    row = conn.execute(select(friends).filter_by(**book.scope, entry_id=entry_id)).first()
    if not row or row.blocked_at or row.state not in states:
        raise MailError("changed")
    return row


def find(conn, book, label, name, instance=None):
    known = grants._owner(conn, book.scope, label)
    if book.binding.local_instance_id in (known, instance):
        return dict(result="self")
    row = grants.resolve(conn, book.binding, label)
    if not row and (instance or known):
        row = grants._friend(conn, book.scope, instance or known)
    if row and row.state != "ended":
        kind = "blocked" if row.blocked_at else "sent" if row.state in ("asked", "no_answer") else "friend"
        if kind == "friend" and (one := grants.of(grants.contacts(conn, book.scope, row.instance_id), f"{name}@{row.instance_id}")):
            return dict(result="known", kind=kind, id=one.id, name=one.shown)
        if held := grants._entry(conn, book.scope, "blocked", f"{name}@{row.instance_id}"):
            return dict(result="known", kind="blocked", id=held.id, name=json.loads(held.payload_json).get("name"))
        if grants.beside(conn, book.binding, label, name):
            return dict(result="beside", avibe=row.label, address=f"{name}@{row.label}")
        return dict(result="known", kind=kind, id=row.entry_id, name=row.nickname or row.display_name)
    for kind in ("incoming", "blocked"):
        if instance:
            pending = grants._entry(conn, book.scope, kind, instance)
        else:
            field = "$.peer.label" if kind == "incoming" else "$.label"
            pending = conn.execute(select(work).filter_by(**book.scope, kind=kind).where(
                func.json_extract(work.c.payload_json, field) == label, ~work.c.slot.contains("@"),
                work.c.due_at.is_(None) | (work.c.due_at > mail._now().isoformat())).limit(1)).first()
        if pending and (not pending.due_at or pending.due_at > mail._now().isoformat()):
            data = json.loads(pending.payload_json)
            return dict(result="known", kind="request" if kind == "incoming" else kind, id=pending.id,
                        name=data.get("subject") or data.get("name"))
    return None


def _ordinary(conn, action, data) -> str | None:
    """An ordinary address in the one field for addresses. It needs no directory and nobody's yes."""
    if action not in ("add", "find") or not mail_names.outside_released(conn) or mail_names.outside_word(conn) != "open":
        return None
    return mail_people.ordinary(data["address"])


def find_outside(conn, book, data) -> dict | None:
    address = _ordinary(conn, "find", data)
    if not address:
        return None
    return mail_people.known(conn, book.scope, address) or dict(
        result="outside", address=address, name=mail_people.given_name(conn, book.scope, address))


def target(conn, book, action, data) -> Target | None:
    if _ordinary(conn, action, data):
        return None
    if action in ("add", "find"):
        result = Target(*_address(data["address"], book.label), _line(data.get("note", ""), 100))
        if action == "find":
            return result
        if "from" in data:
            if not mail_names.writer(conn, data["from"]):
                raise MailError("no_own_mailbox")
            result = replace(result, asks_as=data["from"])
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
        _check_label(conn, book, result.label, result.name)
        if grants.beside(conn, book.binding, result.label, result.name):
            return None  # Nobody has to be asked, there or at avibe.bot.
    if not mail_names.open_generation(conn):
        raise MailError("no_own_mailbox")
    return result


def _add_beside(conn, book, name, label, now, **said) -> dict:
    friend = grants.beside(conn, book.binding, label, name)
    if not friend:  # No friend any more since he looked: then somebody has to be asked.
        raise MailError("changed")
    grants.also(conn, book.scope, friend, name, now, **said)
    return _one(conn, book, friend.instance_id, name)


def apply(conn, book: Friends, action, data, expected: Target | None, peer: Peer | None, same_owner) -> dict:
    now, uid = mail._now(), data.get("id")
    if address := _ordinary(conn, action, data):
        return mail_people.add(conn, book.scope, address, now, nickname=data.get("name") or None,
                               name=mail_people.given_name(conn, book.scope, address))
    if expected:
        if not peer or target(conn, book, action, data) != expected:
            raise MailError("changed")
        book._grant(conn, peer, expected.name, now, note=expected.note, proposer=expected.proposer,
                    confirmed=data.get("confirmed", False), claim=action in ("add", "answer"),
                    nickname=data.get("name") or None,
                    same_owner=same_owner, asks_as=expected.asks_as)
        return _one(conn, book, peer.instance_id)
    if action == "add":
        return _add_beside(conn, book, *_address(data["address"], book.label), now, nickname=data.get("name") or None)
    if action == "answer":
        row = _work(conn, book, uid)
        if row.kind == "incoming":
            book.answer_in(conn, uid, data["answer"])
            if data["answer"] == "agree":
                return _one(conn, book, row.slot, json.loads(row.payload_json)["from"])
        elif data["answer"] == "agree":
            return _add_beside(conn, book, *_address(json.loads(row.payload_json)["address"], book.label), now)
        elif data["answer"] == "decline":
            grants.decline(conn, json.loads(row.payload_json))
            conn.execute(work.delete().filter_by(**book.scope, id=uid))
            grants.changed(conn)
        else:
            raise MailError("invalid_request")
    elif action == "own":
        instance = (conn.scalar(select(friends.c.instance_id).filter_by(**book.scope, entry_id=uid))
                    or conn.scalar(select(work.c.slot).filter_by(**book.scope, id=uid)))
        mail_own.OwnAvibes(book).answer(conn, uid, data["answer"] == "mine")
        if data["answer"] == "not_mine":  # What became of it, for the page that asked: out, or his friend as before.
            if held := grants._entry(conn, book.scope, "blocked", instance):
                return _put_out(held, "own")
            if not grants._friend(conn, book.scope, instance).blocked_at:
                return _one(conn, book, instance)
    elif conn.scalar(select(friends.c.instance_id).filter_by(**book.scope, entry_id=uid, added_by=mail_own.OWN)) and action in ("block", "remove"):
        raise MailError("invalid_request")  # It is his. There is one way out, 「不是我的」.
    elif action in ("block", "unblock", "hand_over"):
        let_go = conn.scalar(select(work.c.slot).filter_by(**book.scope, kind="blocked", id=uid)) if action == "unblock" else None
        person = mail_people.find(conn, book.scope, uid) if action == "block" else None
        if person:
            held = json.loads(person.payload_json)
            mail_people.block(conn, book.scope, person.slot, held.get("nickname") or held.get("name"), now)
            mail_quiet._hush(conn, book.scope, mail_people.person(person.slot))
        else:
            mail_quiet.change(conn, book, action, uid, everything=data.get("all") is True, thread=data.get("thread") is True)
            if let_go:
                mail_own.OwnAvibes(book).unblocked(conn, let_go)
    elif action == "remove" and (person := mail_people.find(conn, book.scope, uid)):
        mail_people.remove(conn, person)
    elif action == "remove" and (one := grants.contact(conn, book.scope, uid)) and not one.row.blocked_at and len(grants.contacts(conn, book.scope, one.row.instance_id)) > 1:
        grants.take_out(conn, book.scope, one)  # Somebody else of that Avibe stays, and with him the friendship.
    elif action in ("withdraw", "remove"):
        states = ("asked", "no_answer") if action == "withdraw" else ("friend", "stopped")
        book.remove_in(conn, _listed(conn, book, uid, states))
    elif action == "edit" and (person := mail_people.find(conn, book.scope, uid)):
        mail_people.edit(conn, person, data)
        return mail_people.entry(mail_people.find(conn, book.scope, uid))
    elif action == "edit" and "partner" not in data and (one := grants.contact(conn, book.scope, uid)):
        if one.row.blocked_at:
            raise MailError("changed")
        grants.annotate(conn, book.scope, one, nickname=data.get("name", one.nickname) or None, remark=data.get("remark", one.remark) or None)
        return _one(conn, book, one.row.instance_id, one.name)
    elif action == "edit":
        row = _listed(conn, book, uid, (*grants._ACTIVE, "no_answer"))
        if (row.added_by == mail_own.OWN) != ("partner" in data):  # A friend is one entry. Of his own Avibes each partner is.
            raise MailError("invalid_request")
        if "partner" in data:
            mail_own.call(conn, book.scope, row, data["partner"], data)
            return {}
        conn.execute(friends.update().filter_by(**book.scope, entry_id=uid).values(
            nickname=data.get("name", row.nickname) or None, remark=data.get("remark", row.remark) or None))
        grants.changed(conn)
        return _one(conn, book, row.instance_id)
    else:
        raise MailError("invalid_request")
    return {}
