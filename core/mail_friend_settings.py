"""Private friend projections and local entry-ID operations. No network calls."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
import json
import re

from sqlalchemy import case, func, select, tuple_, union_all

from core import contact_labels, mail, mail_comes_down, mail_faces, mail_friends as grants, mail_key_notices, mail_names, mail_own, mail_people, mail_pins, mail_quiet
from core.mail import MailError
from core.mail_content import _CONTROL
from core.mail_friends import Friends, friends, work
from core.mail_pins import Peer
from core.vibe_agents import BOT_METADATA_KEY
from storage.models import agents, mail_known, mail_letters, mail_outbox, mail_peer_refs, mail_pins as pins

#: An outgoing letter is called late on the contact's card once it has waited this long without arriving.
LATE_AFTER = timedelta(minutes=10)
#: Accepted letters without a receipt expire at avibe.bot after this long.
_ACCEPTED_EXPIRE = timedelta(days=14)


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


def _check_label(conn, book, label, name=None, *, his=False):
    """``name``: whom he wants there. Another partner of a friend's Avibe is not yet one of his. ``his``: he adds it himself, and may take the new
    key of one that stands there. A partner does not propose that."""
    if grants._owner(conn, book.scope, label) == book.binding.local_instance_id:
        raise MailError("self")
    known = grants.resolve(conn, book.binding, label)
    if known and not (name and (grants.beside(conn, book.binding, label, name) or grants.anew(conn, book.binding, label, name, standing=his))):
        raise MailError("already_friend", avibe=label, state="blocked" if known.blocked_at else known.state)


def propose(conn, book: Friends, session: str, address: str, note: str, *, topic: str | None = None) -> dict:
    """``topic``: where its user spoke last in the Turn that proposes. The card stands there."""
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
    mail_key_notices.proposed(conn, book.scope, label, uid, bot, address, topic, now)
    return {"to": address}


def retract(conn, book: Friends, session: str, address: str) -> dict:
    bot = mail._sender(conn, session)
    name, label = _address(address, book.label)
    address = f"{name}@{label}"
    now = mail._now()
    grants.expire_local(conn, book.scope, now)
    friend = grants.resolve(conn, book.binding, label)
    if friend and grants.stands(conn, book.scope, friend, name):
        raise MailError("is_friend", avibe=label)
    proposal = grants._entry(conn, book.scope, "proposal", label)
    if proposal:
        info = json.loads(proposal.payload_json)
        if info["bot"] == bot and info["address"] == address:
            conn.execute(work.delete().filter_by(**book.scope, id=proposal.id))
            grants.changed(conn)
            return {"address": address, "was": "proposal"}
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


def in_his_threads(uid):
    """A letter of ours that went a stranger's way (`PeerMailStore.other_road`) to somebody who stands in Contacts: it lies in his threads all the same.
    So does one from before he was taken in."""
    refs = mail_peer_refs.alias("his").c
    return select(refs.row_id).where(refs.row_id == uid, ~refs.peer_instance_id.contains("#")).exists()


def _between(scope, route, *columns):
    """Letters of this pairing in one direction. A reset takes the binding off
    the rows and keeps the history, so no later pairing or owner calls it a
    friend's, even when the same number returns. Quiet ones have their own page, and
    so has what it wrote as a stranger, under a key that is not the friend's, also after it was let through (`_abroad`)."""
    c = mail_letters.c
    seal = mail_peer_refs if route == "incoming" else mail_outbox
    where = (c.stranger.is_(None), ~seal.c.peer_instance_id.contains("#")) if route == "incoming" else (seal.c.stranger.is_(None) | in_his_threads(c.id),)
    return select(*columns).join(seal, seal.c.row_id == c.id).where(
        c.route == route, c.quiet.is_(None), *where, *(seal.c[k] == v for k, v in scope.items()))


def _abroad(scope, route, *columns):
    """What a partner wrote to an Avibe that is no friend, and what came back or was let through by him. It is in no box, for
    whoever was written to is known; and it is under no card, for nobody made a friend of it. Not of one he has blocked, as with friends."""
    c, shut = mail_letters.c, work.alias("shut_out").c
    blocked = (select(shut.id).where(*(shut[k] == v for k, v in scope.items()), shut.kind == "blocked", shut.slot == c.peer_instance_id).exists()
               | select(friends.c.instance_id).filter_by(**scope).where(friends.c.instance_id == c.peer_instance_id, friends.c.blocked_at.is_not(None)).exists())
    seal = mail_peer_refs if route == "incoming" else mail_outbox
    where = (c.stranger.is_(None), c.outside.is_(None), seal.c.peer_instance_id.contains("#")) if route == "incoming" else (seal.c.stranger.is_(True), ~in_his_threads(c.id))
    return select(*columns).join(seal, seal.c.row_id == c.id).where(
        c.route == route, c.quiet.is_(None), ~blocked, *where, *(seal.c[k] == v for k, v in scope.items()))


def _late_query(book, instances, now):
    """Open outgoing receipts past LATE_AFTER, read from the few open receipts rather than all letters."""
    c, o = mail_letters.c, mail_outbox.c
    late_cutoff = (now - LATE_AFTER).isoformat()
    expired_cutoff = (now - _ACCEPTED_EXPIRE).isoformat()
    name = func.substr(c.to_addr, 1, func.instr(c.to_addr, "@") - 1).label("name")
    scoped = [o[k] == v for k, v in book.scope.items()]
    cols = (c.peer_instance_id.label("peer"), name, c.from_bot.label("bot"))
    letter_where = (c.route == "outgoing", c.quiet.is_(None), c.peer_instance_id.in_(instances), c.from_bot != "")
    joined = mail_outbox.join(mail_letters, c.id == o.row_id)

    # Local open states (waiting, held, files) that have never been sent over the wire: hits ix_mail_outbox_accepted.
    # A row with attempted_at set may already have arrived (the letter page says "uncertain"), so never call it unsent.
    local_open = select(*cols).select_from(joined).where(
        *scoped,
        o.state.in_(("waiting", "held", "files")),
        o.attempted_at.is_(None),
        o.queued_at <= late_cutoff,
        o.reason.is_(None) | ~o.reason.startswith("asks_", autoescape=True),
        o.stranger.is_not(True) | in_his_threads(o.row_id),
        *letter_where,
    )
    # Accepted at avibe.bot but not yet taken (excluding stranger receipts, whose arrival is never told):
    # hits ix_mail_outbox_accepted.
    relay_open = select(*cols).select_from(joined).where(
        *scoped,
        o.state == "accepted",
        o.accepted_at > expired_cutoff,
        o.stranger.is_not(True),
        o.queued_at <= late_cutoff,
        *letter_where,
    )
    pending = union_all(local_open, relay_open).subquery().c
    return select(pending.peer, pending.name, pending.bot, func.count()).group_by(pending.peer, pending.name, pending.bot)


def _late(conn, book, instances) -> dict[tuple[str, str, str], int]:
    if not instances:
        return {}
    return {
        (peer, name, bot): count
        for peer, name, bot, count in conn.execute(_late_query(book, instances, mail._now()))
    }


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
    late = _late(conn, book, instances)
    for peer, name, bot, count, at in conn.execute(select(both.peer, both.name, both.bot, func.count(), last).group_by(both.peer, both.name, both.bot).order_by(last.desc())):
        delayed = late.get((peer, name, bot), 0)
        result.setdefault((peer, name), []).append(dict(**_bot(names, bot), letters=count, last=at, **({"late": delayed} if delayed else {})))
    return result


def not_added(scope, c=mail_letters.c):
    """It went to somebody in his Contacts, the friends' way first, and was turned away there: they have not added us. With a yes of his for that very
    address, or as until 12-29 for its Avibe, it may have gone as a stranger's from the beginning, and nobody has asked."""
    k = mail_known.c
    return in_his_threads(c.id) & ~select(k.who).where(*(k[key] == v for key, v in scope.items()), k.bot == c.from_bot, k.who.in_((c.to_bot, c.peer_instance_id))).exists()


def sent_state(row, *, stranger=False) -> dict:
    """What is known about a letter of ours, as its page and its row in the list say it."""
    state, reason = row.state or "unknown", row.reason
    if stranger and state == "accepted":
        return dict(state="left", reason="not_added" if row.not_added else None, uncertain=False)  # Whether it came is never told, so no day ends the waiting.
    if state == "accepted" and row.accepted_at and row.accepted_at <= (mail._now() - _ACCEPTED_EXPIRE).isoformat():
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
    full = conn.execute(select(c.id, c.from_addr, c.to_addr, c.route, c.outside, c.enclosed, c.stranger, c.subject, c.body, o.state, o.reason, o.attempted_at,
                               o.accepted_at, o.stranger.label("other_road"), not_added(book.scope).label("not_added")).outerjoin(mail_outbox, o.row_id == c.id).where(c.id == row.id)).one()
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
    text, files = (full.body, {}) if full.outside else mail_comes_down.on_page(conn, full, mine=mine)
    return dict(id=row.id, mine=mine, partner=_bot(_partners(conn), bot), friend=dict(address=address, name=name),
                address=full.from_addr.removesuffix(mail._SUFFIX), at=row.date, subject=full.subject, text=text, **files,
                **(sent_state(full, stranger=bool(full.other_road)) if mine else dict(state=None, reason=None, uncertain=False)),
                older=older.id if older else None, more=more, **(dict(stranger=True) if abroad else {}),
                **(dict(proof=json.loads(full.outside)["proof"], **mail_quiet._facts(conn, full)) if full.outside else {}))


def _whoever(history, instance):
    """Of a friendship from before 12-24, which names nobody: everybody there."""
    found = {}
    for each in (each for (peer, _), some in history.items() if peer == instance for each in some):
        one = found.setdefault(each["bot"], {k: v for k, v in each.items() if k != "late"} | {"letters": 0})
        late = one.get("late", 0) + each.get("late", 0)
        one.update(letters=one["letters"] + each["letters"], last=max(one["last"], each["last"]), **({"late": late} if late else {}))
    return sorted(found.values(), key=lambda each: each["last"], reverse=True)


def _by(names, bot, asked_us=False):
    """Who brought it in: he himself, a partner with his yes, or, of a friendship from before 12-29, the other side."""
    return dict(kind="them" if asked_us else "bot" if bot else "owner", **_bot(names, bot))


def _entry(row, names, dates, history):
    by = _by(names, row.added_by, row.asked_us)
    base = dict(id=row.entry_id, avibe=row.label, address=f"{row.name}@{row.label}" if row.name else row.label,
                name=row.nickname or row.display_name, named=bool(row.nickname))
    changed = dict(on=row.key_changed, ask_at=None) if row.key_changed else None
    people = history.get((row.instance_id, row.name), []) if row.name else _whoever(history, row.instance_id)
    return dict(**base, since=row.since, added_by=by, state="stopped" if row.state == "stopped" else "friend", key_changed=changed, same_owner=row.same_owner,
                key_since=dates.get(row.instance_id), remark=row.remark, last=people[0]["last"] if people else None,
                **{"with": people})


def _one(conn, book, instance, name=None):
    """``name``: which address of it, where there is more than one."""
    row, one = grants._friend(conn, book.scope, instance), grants.contacts(conn, book.scope, instance).get(f"{name}@{instance}") if name else None
    date = conn.scalar(select(pins.c.key_since).filter_by(**book.scope, instance_id=instance))
    # No history aggregation under the writer: the settings read fills it in.
    names, beside = _partners(conn), one and one.also
    entry = _beside(one, names, {instance: date}, {}) if beside else _entry(row, names, {instance: date}, {})
    who = f"{(name if beside else row.name) or ''}@{instance}"
    return _labelled(entry, contact_labels.one(conn, book.scope, who), mail_faces.shown(conn, book.scope).get(who))


def _labelled(entry, labels, face=None):
    return dict(entry, **(dict(labels=labels) if labels else {}), **(dict(avatar=face) if face else {}))


def _beside(one, names, dates, history):
    """One more address of a friend's Avibe: what is the Avibe's is that of the friendship."""
    people = history.get((one.row.instance_id, one.name), [])
    return dict(_entry(one.row, names, dates, {}), id=one.id, address=f"{one.name}@{one.row.label}", name=one.shown, named=bool(one.nickname), remark=one.remark, since=one.since,
                added_by=_by(names, one.added_by), last=people[0]["last"] if people else None, **{"with": people})


def _put_out(row, was):
    data = json.loads(row.payload_json)
    return dict(id=row.id, at=row.created_at, was=was, avibe=data["label"], name=data["name"] or None, address=f"{data['address']}@{data['label']}")


def read(conn, book: Friends, *, count: bool, is_owner: bool = True) -> dict:
    now = mail._now().isoformat()
    if count:
        if is_owner:
            waiting = select(func.count()).select_from(work).filter_by(**book.scope).where(
                work.c.kind.in_(("proposal", mail_own.ASK)),  # An answered question may have a day of its own, and counts no more.
                (work.c.kind != mail_own.ASK) & (work.c.due_at > now) | mail_own.open_question(book.scope))
        else:
            waiting = select(func.count()).select_from(work).filter_by(**book.scope, kind="proposal").where(
                work.c.due_at > now)
        return dict(waiting=conn.scalar(waiting))
    result = dict(cannot_check=False, friends=[], proposals=[], blocked=[])
    names = _partners(conn)
    rows = conn.execute(select(friends).filter_by(**book.scope).where(friends.c.state != "ended")).all()
    pending = conn.execute(select(work).filter_by(**book.scope).where(work.c.kind.in_(("proposal", "blocked")))).all()
    quiet = mail_quiet.counts(conn, book) if any(r.blocked_at for r in rows) or any(r.kind == "blocked" for r in pending) else {}
    dates = dict(conn.execute(select(pins.c.instance_id, pins.c.key_since).filter_by(**book.scope)).all())
    dealings = _dealings(conn, book, names, [row.instance_id for row in rows if not row.blocked_at and row.state in ("friend", "stopped")])
    result.update((key, found) for key, found in zip(("own", "own_asks"), mail_own.listed(conn, book.scope, dealings)) if found)
    refused, labels = set(conn.scalars(select(work.c.slot).filter_by(**book.scope, kind=mail_own.NO))), contact_labels.of(conn, book.scope)
    faces = mail_faces.shown(conn, book.scope)
    for row in rows:
        if row.added_by == mail_own.OWN:
            continue
        if row.blocked_at:
            result["blocked"].append(dict(id=row.entry_id, avibe=row.label, address=f"{row.name}@{row.label}",
                                          name=row.nickname or row.display_name, at=row.blocked_at, was="friend",
                                          quiet=quiet.get(row.instance_id, 0)))
            continue
        result["friends"].append(_labelled(_entry(row, names, dates, dealings), labels.get(f"{row.name or ''}@{row.instance_id}"), faces.get(f"{row.name}@{row.instance_id}")))
    result["friends"].extend(_labelled(_beside(one, names, dates, dealings), labels.get(f"{one.name}@{one.row.instance_id}"), faces.get(f"{one.name}@{one.row.instance_id}")) for one in grants.contacts(conn, book.scope).values() if one.also and not one.row.blocked_at)
    if mail_names.outside_released(conn):
        result["friends"].extend(mail_people.listed(conn, book.scope, names))
        if mail_names.outside_word(conn) == "open":
            result["ordinary"] = True
    result["friends"].sort(key=lambda r: (r["last"] or "", r["since"] or ""), reverse=True)
    blocked = {row.instance_id for row in rows if row.blocked_at}
    for row in pending:
        if row.due_at and row.due_at <= now:
            continue
        data = json.loads(row.payload_json)
        if row.kind == "proposal":
            result["proposals"].append(dict(id=row.id, at=row.created_at, name=names.get(data["bot"]) or data["bot"], **data))
        else:
            # Its whole Avibe is blocked too, and goes with it when he lets this one go: the card says so.
            whole = dict(whole=True) if row.slot.rpartition("@")[2] in blocked else {}
            result["blocked"].append(dict(_put_out(row, "own" if row.slot in refused else "request"), quiet=quiet.get(row.slot, 0), **whole))
    return result


@dataclass(frozen=True)
class Target:
    name: str
    label: str


def validate(action, data):
    keys = {"add": {"address", "name", "remark", "confirmed", "letter"}, "answer": {"id", "answer", "confirmed"},
            "edit": {"id", "address", "name", "remark", "labels", "partner"}, "find": {"address"},
            "read": {"id", "bot", "at"}, "hand_over": {"id", "all", "thread"}, "fetch": {"id", "n"}, "own": {"id", "answer"}, "letters": {"box", "card", "bot", "before", "like", "name", "q"},
            "threads": {"box", "card", "bot", "pages", "like", "name", "q"}, "thread": {"id", "before", "alone"}, "decide": {"id", "answer", "digest", "from"}}.get(action, {"id"})
    listing = action in ("letters", "threads")
    if (not isinstance(data, dict) or data.keys() - keys or type(data.get("confirmed", False)) is not bool
            or type(data.get("all", False)) is not bool or type(data.get("thread", False)) is not bool
            or any(not isinstance(data[k], str) or _CONTROL.search(data[k]) for k in data.keys() - {"confirmed", "all", "thread", "labels"})
            or (action not in ("add", "find", "edit") and not listing and not data.get("id"))
            or (action == "edit" and not data.get("id") and (data.keys() != {"address", "labels"} or not data["address"]))
            or (action == "edit" and "id" in data and "address" in data)
            or (listing and (max(map(len, data.values()), default=0) > 256 or data.get("box", "all") not in ("all", "strangers", "junk") or not all(data.values())
                                         or {"card", "like"} <= data.keys()
                                         or "before" in data and not all(data["before"].partition("|"))
                                         or "pages" in data and not re.fullmatch("[1-9][0-9]{0,2}", data["pages"])))
            or (action in ("add", "find") and "address" not in data)
            or (action == "edit" and (not data.keys() & {"name", "remark", "labels"} or not re.fullmatch("[a-z0-9-]{2,32}", data.get("partner", "main"))))
            or (action == "read" and not data.get("bot"))
            or (action == "fetch" and not re.fullmatch("[0-9]", data.get("n", "")))
            or ("name" in data and listing and ("card" not in data or not re.fullmatch("[a-z0-9-]{2,32}", data["name"])))
            or (action == "decide" and (data.get("answer") not in ("send", "decline") or not data.get("digest")))
            or (action == "own" and data.get("answer") not in ("mine", "not_mine"))
            or (action == "answer" and data.get("answer") not in ("agree", "decline"))):
        raise MailError("invalid_request")
    _line(data.get("name", ""), 64)
    _line(data.get("remark", ""), 200)
    if "labels" in data:
        try:
            contact_labels.asked(data["labels"])
        except ValueError:
            raise MailError("invalid_request") from None


def _label(conn, book, slot, data) -> None:
    if "labels" in data:
        try:
            contact_labels.edit(conn, book.scope, slot, data["labels"])
        except ValueError:
            raise MailError("invalid_request") from None


def _by_address(conn, book, address) -> tuple[dict, str]:
    """Somebody in Contacts by the address under which a partner reads him there: his entry, as `edit` takes it, and where his labels lie."""
    who = address.lower().removesuffix(mail._SUFFIX)
    if one := next((one for one in grants.contacts(conn, book.scope).values() if one.name and f"{one.name}@{one.row.label}" == who), None):
        if one.row.blocked_at:
            raise MailError("blocked")
        return dict(id=one.id), f"{one.name}@{one.row.instance_id}"
    name, _, label = who.rpartition("@")
    for entry in mail_own.listed(conn, book.scope, {})[0]:
        if entry["avibe"] == label and name in [each["name"] for each in entry["names"]]:
            instance = conn.scalar(select(friends.c.instance_id).filter_by(**book.scope, entry_id=entry["id"]))
            return dict(id=entry["id"], partner=name), f"{name}@{instance}"
    person = grants._entry(conn, book.scope, mail_people.KIND, address.lower())
    if not person:
        raise MailError("not_a_contact")
    if not mail_people.find(conn, book.scope, person.id):
        raise MailError("blocked")
    return dict(id=person.id), person.slot


def _work(conn, book, entry_id):
    row = conn.execute(select(work).filter_by(**book.scope, id=entry_id).where(
        work.c.kind == "proposal", work.c.due_at > mail._now().isoformat())).first()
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
        kind = "blocked" if row.blocked_at else "friend"
        if kind == "friend" and (one := grants.of(grants.contacts(conn, book.scope, row.instance_id), f"{name}@{row.instance_id}")):
            if grants._again(row):  # It has another key: he may take that one, from its letter or by adding the address again.
                return dict(result="found", avibe=row.label, same_owner=row.same_owner)
            return dict(result="known", kind=kind, id=one.id, name=one.shown)
        if held := grants._entry(conn, book.scope, "blocked", f"{name}@{row.instance_id}"):
            return dict(result="known", kind="blocked", id=held.id, name=json.loads(held.payload_json).get("name"))
        if grants.beside(conn, book.binding, label, name) or grants.anew(conn, book.binding, label, name):
            return dict(result="found", avibe=row.label, same_owner=row.same_owner)
        return dict(result="known", kind=kind, id=row.entry_id, name=row.nickname or row.display_name)
    shut = select(work).filter_by(**book.scope, kind="blocked")
    held = conn.execute(shut.where(work.c.slot.in_((instance, f"{name}@{instance}"))) if instance else shut.where(
        func.json_extract(work.c.payload_json, "$.label") == label, ~work.c.slot.contains("@") | work.c.slot.startswith(name + "@", autoescape=True))).first()
    if held:
        return dict(result="known", kind="blocked", id=held.id, name=json.loads(held.payload_json).get("name"))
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
        result = Target(*_address(data["address"], book.label))
        if action == "find":
            return result
    elif action == "answer" and data["answer"] == "agree":
        result = Target(*_address(json.loads(_work(conn, book, data["id"]).payload_json)["address"], book.label))
    else:
        return None
    _check_label(conn, book, result.label, result.name, his=action == "add")
    if grants.beside(conn, book.binding, result.label, result.name):
        return None  # Another one there stands in Contacts: the pair of keys is known, and avibe.bot need not be asked.
    if not mail_names.open_generation(conn):
        raise MailError("no_own_mailbox")
    return result


def _add_beside(conn, book, name, label, now, *, wrote=None, confirmed=False, **said) -> dict:
    friend = grants.beside(conn, book.binding, label, name)
    if not friend:  # Nobody of it stands there any more since he looked.
        raise MailError("changed")
    if not confirmed and (warnings := grants.not_of(wrote, friend, now)):
        raise MailError("confirm", **warnings)
    grants.also(conn, book.scope, friend, name, now, **said)
    return _one(conn, book, friend.instance_id, name)


def apply(conn, book: Friends, action, data, expected: Target | None, peer: Peer | None, same_owner, *, is_owner: bool = True) -> dict:
    now, uid = mail._now(), data.get("id")
    if address := _ordinary(conn, action, data):
        return mail_people.add(conn, book.scope, address, now, nickname=data.get("name") or None, remark=data.get("remark") or None,
                               name=mail_people.given_name(conn, book.scope, address))
    # He adds whoever wrote this letter. By now somebody else may have that name, or it another key: with a stranger's letter that stands beside it.
    wrote = conn.scalar(select(func.coalesce(mail_peer_refs.c.peer_instance_id, mail_letters.c.peer_instance_id)).select_from(mail_letters.outerjoin(
        mail_peer_refs, mail_peer_refs.c.row_id == mail_letters.c.id)).where(mail_letters.c.id == data["letter"], mail_letters.c.route == "incoming")) if data.get("letter") else None
    if action == "edit" and "address" in data:
        found, slot = _by_address(conn, book, data["address"])
        apply(conn, book, action, dict(found, labels=data["labels"]), None, None, None)
        return dict(labels=contact_labels.one(conn, book.scope, slot))
    if expected:
        if not peer or target(conn, book, action, data) != expected:
            raise MailError("changed")
        by = json.loads(_work(conn, book, uid).payload_json)["bot"] if action == "answer" else None
        book.take_in(
            conn, peer, expected.name, now, confirmed=data.get("confirmed", False),
            nickname=data.get("name") or None, remark=data.get("remark") or None,
            same_owner=same_owner, by=by, wrote=wrote, is_owner=is_owner,
        )
        return _one(conn, book, peer.instance_id, expected.name)
    if action == "add":
        return _add_beside(conn, book, *_address(data["address"], book.label), now, nickname=data.get("name") or None, remark=data.get("remark") or None, wrote=wrote, confirmed=data.get("confirmed", False))
    if action == "answer":
        row = _work(conn, book, uid)
        said = json.loads(row.payload_json)
        if data["answer"] == "agree":
            return _add_beside(conn, book, *_address(said["address"], book.label), now, by=said["bot"])
        grants.decline(conn, said)
        conn.execute(work.delete().filter_by(**book.scope, id=uid))
        grants.changed(conn)
    elif action == "own":
        if not is_owner:
            from vibe.authorization import InstanceAuthorizationError
            raise InstanceAuthorizationError("owner")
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
            mail_quiet.change(conn, book, action, uid, everything=data.get("all") is True, thread=data.get("thread") is True, is_owner=is_owner)
            if let_go and is_owner:
                mail_own.OwnAvibes(book).unblocked(conn, let_go)
    elif action == "remove" and (person := mail_people.find(conn, book.scope, uid)):
        mail_people.remove(conn, person)
    elif action == "remove" and (one := grants.contact(conn, book.scope, uid)) and not one.row.blocked_at and len(grants.contacts(conn, book.scope, one.row.instance_id)) > 1:
        grants.take_out(conn, book.scope, one)  # Somebody else of that Avibe stays, and with him the friendship.
    elif action == "remove":
        book.remove_in(conn, _listed(conn, book, uid, ("friend", "stopped")))
    elif action == "edit" and (person := mail_people.find(conn, book.scope, uid)):
        mail_people.edit(conn, person, data)
        _label(conn, book, person.slot, data)
        return mail_people.entry(mail_people.find(conn, book.scope, uid), labels=contact_labels.one(conn, book.scope, person.slot))
    elif action == "edit" and "partner" not in data and (one := grants.contact(conn, book.scope, uid)):
        if one.row.blocked_at:
            raise MailError("changed")
        grants.annotate(conn, book.scope, one, nickname=data.get("name", one.nickname) or None, remark=data.get("remark", one.remark) or None)
        _label(conn, book, f"{one.name or ''}@{one.row.instance_id}", data)
        return _one(conn, book, one.row.instance_id, one.name)
    elif action == "edit":
        row = _listed(conn, book, uid, grants._ACTIVE)
        if (row.added_by == mail_own.OWN) != ("partner" in data):  # A friend is one entry. Of his own Avibes each partner is.
            raise MailError("invalid_request")
        if "partner" in data:
            mail_own.call(conn, book.scope, row, data["partner"], data)
            _label(conn, book, f"{data['partner']}@{row.instance_id}", data)
            return {}
        conn.execute(friends.update().filter_by(**book.scope, entry_id=uid).values(
            nickname=data.get("name", row.nickname) or None, remark=data.get("remark", row.remark) or None))
        grants.changed(conn)
        return _one(conn, book, row.instance_id)
    else:
        raise MailError("invalid_request")
    return {}
