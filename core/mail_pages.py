"""「邮件」 as its owner reads it: one row is one matter between somebody outside and one partner here, with the letters of both.

It opens nothing new either. Every letter in it comes from a condition of `mail_list._sources`, which is that of the page that
opens the letter. Junk never stands in a thread among other letters: it is a thread of its own, in its own box.
Read only, but for what he has seen. That is his, and no partner's read state.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from sqlalchemy import case, func, or_, select
from sqlalchemy.dialects.sqlite import insert

from core import mail, mail_asks, mail_comes_down, mail_files, mail_friends as grants, mail_list, mail_names, mail_own, mail_people, mail_quiet, mail_sending, mail_threads
from core.mail import MailError
from core.mail_list import _among
from core.mail_outside import NOBODY
from storage.models import mail_friend_work as work, mail_friends as friends, mail_letters as letters, mail_outbox as outbox, mail_sending as sending, state_meta

PAGE = 30
SHOWN = 60  # Letters of an open thread at once.
_FIRST = 300
#: What came before there were threads counts as seen: nobody opens the new page to find all his old mail waiting.
SINCE = "2026-12-28T13:00:00+00:00"
#: And whatever is older than this, so that nobody has to remember for ever what he has seen.
REMEMBERED = timedelta(days=365)


def _key(c):
    """One matter: the thread, the partner, and between Avibes the other one too, for it names its threads itself. Junk by its reason."""
    ordinary = func.instr(c.peer_instance_id, "@") > 0
    return func.json_array(c.thread_id, case((c.route == "outgoing", c.from_bot), else_=c.to_bot),
                           case((ordinary, ""), else_=func.coalesce(c.peer_instance_id, "")), func.coalesce(c.quiet, ""))


def _count(facts, path):
    return func.coalesce(func.json_array_length(facts, path), 0)


def _replaced(c):
    """An ordinary mail, or a letter to an Avibe that is no friend, that its partner took back before it went. Its card in the chat says so;
    「邮件」 has no row for what never was one."""
    return select(outbox.c.row_id).outerjoin(sending, sending.c.row_id == outbox.c.row_id).where(
        outbox.c.row_id == c.id, outbox.c.reason == "taken_back", or_(sending.c.row_id.is_not(None), outbox.c.stranger)).exists()


def _heads(conn, sources, keys, *, asked=None) -> dict[str, list]:
    """The letters of these threads that may be read, oldest first, and no word of what they say. From the letters of these
    threads alone to the conditions, never the other way: those begin at everything that ever went out or lies with the strangers.
    `asked`: the letter whose own place, its card, asks for it. That one is here, whatever became of it."""
    at, ours = letters.alias("at"), sending.alias("ours")
    c = at.c
    facts, came = (case((func.json_valid(column), column)) for column in (c.outside, c.enclosed))
    sent = select(func.json_array_length(ours.c.files_json)).where(ours.c.row_id == c.id).scalar_subquery()
    stands = select(outbox.c.row_id).where(outbox.c.row_id == c.id, mail_threads.stands(outbox.c)).exists()
    asks = or_(select(outbox.c.row_id).where(outbox.c.row_id == c.id, outbox.c.state == "asks").exists(),
               select(outbox.c.row_id).join(ours, ours.c.row_id == outbox.c.row_id).where(outbox.c.row_id == c.id, outbox.c.state == "waiting", ours.c.state == "asks").exists())
    rows = conn.execute(select(
        _key(c).label("key"), c.id, c.date, c.route, c.from_addr, c.to_addr, c.stranger, c.quiet, c.peer_instance_id,
        case((c.route == "outgoing", stands), else_=False).label("ours"),
        case((c.route == "outgoing", asks), else_=False).label("asks"),
        (_count(facts, "$.files") + _count(facts, "$.later.files") + _count(facts, "$.missing") + func.coalesce(sent, 0)
         + _count(came, "$.files") + _count(came, "$.later.files")).label("files"),
    ).where(_among(c.thread_id, {json.loads(key)[0] for key in keys}), _among(_key(c), keys), or_(c.id == asked, ~_replaced(c)),
            or_(*(query.where(letters.c.id == c.id).exists() for _, query in sources)))).all()
    threads = {}
    for row in sorted(rows, key=lambda row: (row.date, row.id)):
        threads.setdefault(row.key, []).append(row)
    return threads


def _other(row) -> str:
    return (row.to_addr if row.route == "outgoing" else row.from_addr).lower()


def _ours(row) -> str:
    return (row.from_addr if row.route == "outgoing" else row.to_addr).removesuffix(mail._SUFFIX)


#: What stands before the last part of a domain without being anybody's name.
_SHELVES = frozenset({"co", "com", "net", "org", "gov", "edu", "ac"})


def _skeleton(text: str) -> str:
    """What an eye makes of it at a glance."""
    for pair, one in (("rn", "m"), ("vv", "w"), ("cl", "d"), ("0", "o"), ("1", "l"), ("i", "l"), ("5", "s"), ("-", ""), ("_", ""), (".", "")):
        text = text.replace(pair, one)
    return text


def _house(domain: str) -> str:
    """Whose domain it is, as somebody reads it: acme in acme.example, in mail.acme.example and in acme.co.uk."""
    parts = domain.split(".")[:-1]
    while len(parts) > 1 and parts[-1] in _SHELVES:
        parts.pop()
    return parts[-1] if parts else domain


def _words(domain: str) -> set[str]:
    """Every name that somebody reads in it."""
    return {_skeleton(word) for part in domain.split(".")[:-1] for word in (part, *part.split("-"))}


def _slip(a: str, b: str) -> bool:
    """One letter added, left out or changed, or two that changed places."""
    if abs(len(a) - len(b)) > 1:
        return False
    at = next((n for n, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return any(a[at + x:] == b[at + y:] for x, y in ((1, 1), (1, 0), (0, 1))) or a[at:at + 2] == b[at:at + 2][::-1] and a[at + 2:] == b[at + 2:]


def _alike(mine: str, there: str) -> int:
    """How easily one is taken for the other: 0 not at all, 2 at a glance. Two people of one company are nobody's trap, however short their names."""
    (a, _, at), (b, _, bt) = mine.rpartition("@"), there.rpartition("@")
    same_name = _skeleton(a) == _skeleton(b)
    slip = min(len(a), len(b)) > 4 and _slip(a, b)
    if at == bt:
        return 2 if same_name else 1 if slip else 0
    one, other = _house(at), _house(bt)
    if _skeleton(one) == _skeleton(other):
        return 2 if same_name else 1 if slip else 0
    # acme-pay.example and acme.example.evil.com beside acme.example, whoever of the two stands in Contacts.
    borrowed = len(other) > 3 and _skeleton(other) in _words(at) or len(one) > 3 and _skeleton(one) in _words(bt)
    return 1 if same_name and (borrowed or min(len(one), len(other)) > 3 and _slip(one, other)) else 0


def _like_a_friend(conn, scope, address: str) -> dict | None:
    """The same among Avibes: a friend's address that this one could be taken for. A name alone is nobody's, only the Avibe behind it is."""
    mine, best = address.lower(), (0, None)
    own = conn.execute(select(friends.c.name, friends.c.label, friends.c.nickname, friends.c.display_name).filter_by(**scope, added_by="@own").where(
        friends.c.state.in_(("friend", "stopped"))))
    known = [(one.name, one.row.label, one.shown) for one in grants.contacts(conn, scope).values()] + [(row.name, row.label, row.nickname or row.display_name) for row in own]
    for name, label, shown in sorted(known, key=lambda each: each[1]):
        # As if each Avibe were a domain, which is how somebody reads it.
        theirs = f"{name or mine.partition('@')[0]}@{label}"
        if theirs != mine and (alike := _alike(mine + ".avibe", theirs + ".avibe")) > best[0]:
            best = alike, dict(name=shown or theirs, address=theirs)
    return best[1]


def _lookalike(conn, scope, address: str) -> dict | None:
    """Somebody in his Contacts whose address this could be taken for, and is not."""
    mine, best = address.lower(), (0, None)
    for entry in conn.execute(select(work.c.slot, work.c.payload_json).filter_by(**scope, kind=mail_people.KIND).order_by(work.c.slot)).all():
        if entry.slot == mine:
            return None  # It is he himself.
        if (alike := _alike(mine, entry.slot)) > best[0]:
            best = alike, json.loads(entry.payload_json)
    data = best[1]
    return data and dict(name=data.get("nickname") or data.get("name") or data["address"], address=data["address"])


def _question(conn, scope, row) -> dict:
    """What he has to know before he says yes to a mail of ours that waits. Asked anew each time: he may have added him since."""
    c, address = letters.c, row.to_addr
    before = conn.scalar(select(c.id).where(c.peer_instance_id == row.peer_instance_id, c.id != row.id).limit(1))
    # From which others of that partner's addresses he can let it go. The one on the letter first.
    mine, _, here = row.from_addr.partition("@")
    n = mail_names.names.c
    own = conn.scalars(select(n.name).where(n.bot == select(c.from_bot).where(c.id == row.id).scalar_subquery(), n.closed_at.is_(None), ~n.removed).order_by(n.name != mine, n.name)).all()
    if row.digest is not None:  # Under these no ordinary mail goes out.
        own = [name for name in own if name == mine or not mail_names.reserved(name)]
    froms = dict(froms=[f"{name}@{here.removesuffix(mail._SUFFIX)}" for name in own]) if len(own) > 1 else {}
    if row.digest is None:  # To an Avibe that is no friend. It has no subject, no files and no other reason.
        return dict(froms, asksWhy="stranger", first=not before, lookalike=_like_a_friend(conn, scope, address.removesuffix(mail._SUFFIX)), digest=mail_asks.digest(conn, scope, row.id))
    why = row.why
    if why == "automatic" and mail_sending.by_themselves(conn, conn.scalar(select(c.thread_id).where(c.id == row.id)), address) < mail.MAX_HOPS:
        why = "one_automatic"  # He has pressed Send on another one since, or it waits from before they were counted.
    return dict(froms, asksWhy=why, first=row.why == "stranger" and not before, lookalike=_lookalike(conn, scope, address) if row.why == "stranger" else None, digest=mail_sending.on_card(conn, row.id, row.digest))


def _box(rows) -> str:
    came = [row for row in rows if row.route == "incoming"]
    return "junk" if rows[0].quiet else "strangers" if came and all(row.stranger for row in came) else "all"


def _mark(key: str) -> str:
    return mail_names.SEEN + hashlib.sha256(key.encode()).hexdigest()[:32]


def _floor() -> str:
    return max(SINCE, (mail._now() - REMEMBERED).isoformat())


def _seen(conn, keys) -> dict[str, tuple]:
    names = {_mark(key): key for key in keys}
    marks = {names[name]: tuple(json.loads(at)) for name, at in conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(_among(state_meta.c.key, names)))}
    return {key: max(marks.get(key, ()), (_floor(),)) for key in keys}


def _ends(conn, rows) -> dict[str, str]:
    """When each of these letters is deleted by itself, if it ever is."""
    ids = {row.id for row in rows if row.stranger or row.quiet}
    return {uid: due for uid, due in conn.execute(select(work.c.slot, work.c.due_at).filter_by(**mail_quiet._LOCAL).where(_among(work.c.slot, ids)))
            if due != mail_quiet.FOR_GOOD} if ids else {}


def page(conn, book, names, *, box="all", card=None, bot=None, pages=1, like=None, name=None, q="", strangers=True) -> dict:
    """The first `pages` pages in one look, so that a letter that comes meanwhile puts no thread between two of them. A thread stands
    where its newest letter does: the newest of those that were looked for."""
    scope = book.scope
    writer = mail_list._like(conn, scope, box, like, strangers) if like else None
    whose = mail_list._whose(conn, scope, card) if card else ("writer", writer.peer_instance_id) if writer else None
    who = whose and (mail_people.person(whose[1]) if whose[0] == mail_people.KIND else whose[1])
    words = q.split()[:mail_list.WORDS]
    shown = mail_list._names_shown(conn, scope, names) if words else None
    sources = list(mail_list._sources(scope, box, whose, bot, strangers, mail_list.named(conn, scope, card, name)))
    who = mail_list._peer(whose, who)
    whole = sources if box == "junk" else list(mail_list._sources(scope, "all", None, None, strangers))
    wanted, size, at, passed, threads = int(pages) * PAGE, 4 * (PAGE + 1), None, set(), {}
    while len(threads) <= wanted:
        # Each letter is looked at once: on from the last one, past the threads that are here, in ever greater steps.
        found = mail_list._found(conn, scope, sources, who, bot, at, lambda c: [
            ~_among(_key(c), passed), ~_replaced(c), *(mail_list._saying(c, word, shown) for word in words)], size=size)
        keys = dict(conn.execute(select(letters.c.id, _key(letters.c)).where(_among(letters.c.id, {uid for _, uid in found}))).all())
        new = dict.fromkeys(keys[uid] for _, uid in found if uid in keys)  # One may have been deleted a moment ago.
        there = _heads(conn, whole, new) if new else {}
        # Among the strangers only what is between him and strangers alone.
        threads |= {key: there[key] for key in new if key in there and (box != "strangers" or _box(there[key]) == box)}
        if len(found) < size:
            break
        passed |= new.keys()
        at, size = found[-1], min(4 * size, 4000)
    return dict(threads=_rows(conn, scope, names, list(threads.items())[:wanted]), more=len(threads) > wanted,
                **(dict(of=writer.from_addr.removesuffix(mail._SUFFIX)) if writer else {}))


def _rows(conn, scope, names, threads) -> list[dict]:
    first = {key: {_other(row): row for row in reversed(rows)} for key, rows in threads}
    wanted = {row.id for people in first.values() for row in people.values()} | {rows[at].id for _, rows in threads for at in (0, -1)}
    came = {key: [row for row in rows if row.route == "incoming"] for key, rows in threads}
    wanted |= {rows[-1].id for rows in came.values() if rows}
    full = {row["id"]: row for row in mail_list._rows(conn, scope, names, list(wanted), first=_FIRST)}
    marks, ends = _seen(conn, [key for key, _ in threads]), _ends(conn, [row for rows in came.values() for row in rows])
    result = []
    for key, rows in threads:
        if any(uid not in full for uid in (rows[0].id, rows[-1].id)):
            continue  # Deleted a moment ago.
        newest, box, last = full[rows[-1].id], _box(rows), came[key][-1] if came[key] else None
        people = sorted((row for row in first[key].values() if row.id in full), key=lambda row: (row.date, row.id))
        result.append(dict(
            id=rows[0].id, subject=full[rows[0].id]["title"], partner=dict(full[rows[0].id]["partner"], address=_ours(rows[-1])), box=box, count=len(rows),
            people=[_party(full[row.id]) for row in people], files=any(row.files for row in rows),
            about=_party(full[last.id]) if last and last.id in full else None, ours=any(row.ours for row in rows),
            reason=full[last.id]["reason"] if last and last.id in full and box != "all" else None,
            deleteOn=max(ends[row.id] for row in came[key]) if last and box != "all" and all(row.id in ends for row in came[key]) else None,
            unread=bool(last and box != "junk" and (last.date, last.id) > marks[key]),
            newest=dict(id=newest["id"], at=newest["at"], mine=newest["mine"], text=newest["first"], **_sent(newest),
                        **(mail_comes_down.way(conn, newest["id"]) if newest["mine"] and newest["files"] and not newest["ordinary"] else {})),
            asks=next((row.id for row in reversed(rows) if row.asks), None)))
    return result


def _party(row) -> dict:
    who = row["who"]
    outside = who.get("outside")
    return dict(kind=who.get("kind"), id=who.get("id"), name=who["name"], address=who["address"], known=who.get("known"),
                proven=outside["proof"] == "domain" if outside else True, **{key: who[key] for key in ("own", "avatar") if who.get(key)},
                **(dict(nobody=True) if who["address"] == NOBODY else {}))


def _sent(row) -> dict:
    """How far a letter of ours is. To an ordinary address in the words of `mail_sending`, to an Avibe as on its card."""
    if not row["mine"]:
        return {}
    told = {key: row[key] for key in ("state", "reason", "uncertain")}
    if row["ordinary"] or told["state"] == "asks":
        return dict(state=told["state"])
    return dict(state=told["reason"]) if told["reason"] in ("declined", "undecided", "taken_back", "label_changed") else dict(delivery=told)  # He was asked, and it ended there.


def _find(conn, scope, uid, strangers) -> tuple[str, list]:
    """The thread of a letter he may read, and what may be read of it."""
    c = letters.c
    key = conn.execute(select(_key(c), c.quiet).where(c.id == uid)).first()
    if key:
        sources = list(mail_list._sources(scope, "junk" if key.quiet else "all", None, None, strangers))
        rows = _heads(conn, sources, [key[0]], asked=uid).get(key[0], [])
        if any(row.id == uid for row in rows):
            return key[0], rows
    raise MailError("changed")


def thread(conn, book, names, uid, *, before=None, alone=False, strangers=True) -> dict:
    """One matter, open: the newest letters whole, oldest first. By any of its letters, so that every place may name one.
    `alone`: this letter, however many came after it, and the one before it that it answers. So its card in a chat shows it."""
    scope, c, s = book.scope, letters.c, sending.c
    key, rows = _find(conn, scope, uid, strangers)
    summary = _rows(conn, scope, names, [(key, rows)])
    if not summary:
        raise MailError("changed")
    place = next((n for n, row in enumerate(rows) if row.id == before), 0) if before else len(rows)
    some = [row.id for row in rows[max(0, place - SHOWN):place]]
    if alone:  # What it answers is written on it. That need not be the newest that came before it.
        answered = select(c.in_reply_to).where(c.id == uid).scalar_subquery()
        some = [*conn.scalars(select(c.id).where(c.message_id == answered, _among(c.id, {row.id for row in rows}))), uid]
    full = {row["id"]: row for row in mail_list._rows(conn, scope, names, some, first=_FIRST)}
    result, people = [], grants.contacts(conn, scope)
    for row in conn.execute(select(c.id, c.body, c.outside, c.enclosed, c.stranger, c.subject, c.from_addr, c.to_addr, c.peer_instance_id, s.files_json, s.digest, s.display, s.reason.label("why"),
                                   (s.approved_at.is_not(None)).label("approved")).outerjoin(
            sending, s.row_id == c.id).where(c.id.in_(some)).order_by(c.date, c.id)):
        if not (head := full.get(row.id)):
            continue
        text, facts = (row.body, mail_quiet._facts(conn, row)) if row.outside or row.files_json else mail_comes_down.on_page(conn, row, mine=head["mine"])
        files = facts.get("files") or [mail_files.shown(row.id, n, file) for n, file in enumerate(json.loads(row.files_json or "[]"))]
        result.append(dict(
            id=row.id, at=head["at"], mine=head["mine"], who=_party(head), text=text, preview=head["first"], files=files, later=facts.get("later", []),
            later_until=facts.get("later_until"), missing=facts.get("missing", []), more_missing=facts.get("more_missing", 0), cut=facts.get("cut", False), **({"up": facts["up"]} if "up" in facts else {}), **_sent(head),
            **(_question(conn, scope, row) if head["state"] == "asks" else {}),
            # An ordinary mail of ours as it goes, or went. The page builds its own elements of it by its list of tags; without it the text is all there is.
            # And without a text there is none: he took it back, under a version that left the page behind.
            **(dict(html=page) if row.digest is not None and row.body and (page := mail_sending.formatted(conn, row.id, bool(row.approved))) else {}),
            # Of ours, under which name, address and subject it goes: none need be that of the thread, nor what its partner is called by now.
            **({"from": row.from_addr.removesuffix(mail._SUFFIX), "fromName": row.display or None, "subject": row.subject,
                "otherSubject": mail_threads.matter(row.subject) != mail_threads.matter(summary[0]["subject"])} if head["mine"] else dict(reason=head["reason"], replyTo=json.loads(row.outside).get("reply_to") if row.outside else None))))
        if head["state"] == "asks" and (one := grants.of(people, f"{row.to_addr.partition('@')[0]}@{row.peer_instance_id}")):
            result[-1]["who"].update(kind="friend", id=one.id)  # He has become one while it waited: nobody is told that he is not in Contacts.
    last = next((row for row in reversed(rows) if row.route == "incoming"), None)
    ordinary = bool(last) and "@" in (last.peer_instance_id or "")
    blockable = bool(last) and summary[0]["box"] == "strangers" and not (
        ordinary and (last.peer_instance_id == NOBODY or mail_people.holds(conn, scope, last.peer_instance_id)))
    # One of his own Avibes under another key: 「是我的」 on its card is the answer, not adding or blocking it.
    peer = grants._friend(conn, scope, last.peer_instance_id) if last and not ordinary else None
    own = bool(peer) and peer.state != "ended" and peer.added_by == mail_own.OWN and not mail_own.missing(conn, scope, peer.instance_id)
    return dict(summary[0], letters=result, earlier=some[0] if some and rows[0].id != some[0] and not alone else None, last=last.id if last else None, blockable=blockable and not own,
                addable=not own and (not last or last.peer_instance_id != NOBODY))


def look(conn, book, uid, *, strangers=True) -> dict:
    """He has it open and has seen everything up to this letter. What comes after it is new again."""
    # This one letter and never its thread, however long that is: here everybody else who writes has to wait.
    at = letters.alias("at").c
    row = conn.execute(select(_key(at).label("key"), at.id, at.date).where(at.id == uid, at.route == "incoming", at.quiet.is_(None), or_(
        *(query.where(letters.c.id == uid).exists() for _, query in mail_list._sources(book.scope, "all", None, None, strangers))))).first()
    if not row:
        raise MailError("changed")  # Only what came can be new, and junk never is.
    key = row.key
    if (row.date, row.id) > _seen(conn, [key])[key]:
        c, now = state_meta.c, mail._now()
        values = dict(value_json=json.dumps([row.date, row.id]), updated_at=now.isoformat())
        conn.execute(insert(state_meta).values(key=_mark(key), **values).on_conflict_do_update(index_elements=["key"], set_=values))
        conn.execute(state_meta.delete().where(c.key.between(mail_names.SEEN, mail_names.SEEN + "~"), c.updated_at < (now - REMEMBERED).isoformat()))
        conn.execution_options(mail_friends_changed=True)  # His other devices.
    return dict(ok=True)
