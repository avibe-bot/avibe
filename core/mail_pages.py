"""「邮件」 as its owner reads it: one row is one matter between somebody outside and one partner here, with the letters of both.

It opens nothing new either. Every letter in it comes from a condition of `mail_list._sources`, which is that of the page that
opens the letter. Junk never stands in a thread among other letters: it is a thread of its own, in its own box.
Read only, but for what he has seen. That is his, and no partner's read state.
"""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import case, func, select
from sqlalchemy.dialects.sqlite import insert

from core import mail, mail_files, mail_list, mail_names, mail_people, mail_quiet
from core.mail import MailError
from core.mail_outside import NOBODY
from storage.models import mail_friend_work as work, mail_letters as letters, mail_sending as sending, state_meta

PAGE = 30
SHOWN = 60  # Letters of an open thread at once.
_FIRST = 300
#: What came before there were threads counts as seen: nobody opens the new page to find all his old mail waiting.
SINCE = "2026-12-28T13:00:00+00:00"


def _key(c):
    """One matter: the thread, the partner, and between Avibes the other one too, for it names its threads itself."""
    ordinary = func.instr(c.peer_instance_id, "@") > 0
    return func.json_array(c.thread_id, case((c.route == "outgoing", c.from_bot), else_=c.to_bot),
                           case((ordinary, ""), else_=func.coalesce(c.peer_instance_id, "")), c.quiet.is_not(None))


def _count(facts, path):
    return func.coalesce(func.json_array_length(facts, path), 0)


def _heads(conn, sources, keys, *where) -> dict[str, list]:
    """The letters of these threads that may be read, oldest first, and no word of what they say."""
    ours_of = sending.alias("ours")
    ours = select(func.json_array_length(ours_of.c.files_json))
    c, threads = letters.c, json.dumps(sorted({json.loads(key)[0] for key in keys}))
    named = select(func.json_each(threads).table_valued("value").c.value)
    facts, sent = case((func.json_valid(c.outside), c.outside)), ours.where(ours_of.c.row_id == c.id).scalar_subquery()
    columns = (_key(c).label("key"), c.route, c.from_addr, c.to_addr, c.stranger, c.quiet, c.peer_instance_id,
               (_count(facts, "$.files") + _count(facts, "$.later.files") + _count(facts, "$.missing") + func.coalesce(sent, 0)).label("files"))
    found = {row.id: row for _, query in sources for row in conn.execute(query.add_columns(*columns).where(c.thread_id.in_(named), *where))}
    threads = {}
    for row in sorted(found.values(), key=lambda row: (row.date, row.id)):
        if row.key in keys:
            threads.setdefault(row.key, []).append(row)
    return threads


def _other(row) -> str:
    return (row.to_addr if row.route == "outgoing" else row.from_addr).lower()


def _ours(row) -> str:
    return (row.from_addr if row.route == "outgoing" else row.to_addr).removesuffix(mail._SUFFIX)


def _box(rows) -> str:
    came = [row for row in rows if row.route == "incoming"]
    return "junk" if rows[0].quiet else "strangers" if came and all(row.stranger for row in came) else "all"


def _mark(key: str) -> str:
    return mail_names.SEEN + hashlib.sha256(key.encode()).hexdigest()[:32]


def _seen(conn, keys) -> dict[str, str]:
    names = {_mark(key): key for key in keys}
    marks = {names[name]: json.loads(at) for name, at in conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(state_meta.c.key.in_(names)))}
    return {key: max(marks.get(key, ""), SINCE) for key in keys}


def _ends(conn, ids) -> dict[str, str]:
    """When a letter is deleted by itself, if it ever is."""
    return {uid: due for uid, due in conn.execute(select(work.c.slot, work.c.due_at).filter_by(**mail_quiet._LOCAL).where(work.c.slot.in_(ids)))
            if due != mail_quiet.FOR_GOOD}


def page(conn, book, names, *, box="all", card=None, bot=None, before=None, like=None, name=None, q="", strangers=True) -> dict:
    """`more` is a place in the order of the letters. A thread stands where its newest one does, and only once."""
    scope = book.scope
    writer = mail_list._like(conn, scope, box, like, strangers) if like else None
    whose = mail_list._whose(conn, scope, card) if card else ("writer", writer.peer_instance_id) if writer else None
    who = whose and (mail_people.person(whose[1]) if whose[0] == mail_people.KIND else whose[1])
    words = q.split()[:mail_list.WORDS]
    shown = mail_list._names_shown(conn, scope, names) if words else None
    sources = list(mail_list._sources(scope, box, whose, bot, strangers, name))
    whole = sources if box == "junk" else list(mail_list._sources(scope, "all", None, None, strangers))

    def saying(at):
        return [mail_list._saying(at, word, shown) for word in words]

    at, passed, rows = tuple(before.split("|", 1)) if before else None, set(), []
    while len(rows) <= PAGE:
        found = mail_list._found(conn, scope, sources, who, bot, at, lambda c: [
            *saying(c), _key(c).not_in(select(func.json_each(json.dumps(sorted(passed))).table_valued("value").c.value))], size=4 * (PAGE + 1))
        if not found:
            break
        places = {uid: (date, uid) for date, uid in found}
        c, new = letters.c, {}
        for key, uid in conn.execute(select(_key(c), c.id).where(c.id.in_(places))):
            new[key] = max(new.get(key, ("", "")), places[uid])
        # One that has a newer letter like these stands on an earlier page.
        earlier = {key: (there[-1].date, there[-1].id) for key, there in _heads(conn, sources, new.keys(), *saying(c)).items()} if before else {}
        rows += [(place, key) for key, place in new.items() if earlier.get(key, place) <= place]
        passed |= new.keys()
    rows = sorted(rows, reverse=True)
    more = "|".join(rows[PAGE - 1][0]) if len(rows) > PAGE else None
    threads = _heads(conn, whole, {key for _, key in rows[:PAGE]})
    if box == "strangers":
        threads = {key: there for key, there in threads.items() if _box(there) == box}
    order = [key for _, key in rows[:PAGE] if key in threads]
    return dict(threads=_rows(conn, scope, names, [(key, threads[key]) for key in order]), more=more,
                **(dict(of=writer.from_addr.removesuffix(mail._SUFFIX)) if writer else {}))


def _rows(conn, scope, names, threads) -> list[dict]:
    first = {key: {_other(row): row for row in reversed(rows)} for key, rows in threads}
    wanted = {row.id for people in first.values() for row in people.values()} | {rows[at].id for _, rows in threads for at in (0, -1)}
    came = {key: [row for row in rows if row.route == "incoming"] for key, rows in threads}
    wanted |= {rows[-1].id for rows in came.values() if rows}
    full = {row["id"]: row for row in mail_list._rows(conn, scope, names, list(wanted), first=_FIRST)}
    marks, ends = _seen(conn, [key for key, _ in threads]), _ends(conn, [row.id for rows in came.values() for row in rows])
    result = []
    for key, rows in threads:
        if any(uid not in full for uid in (rows[0].id, rows[-1].id)):
            continue  # Deleted a moment ago.
        newest, box, last = full[rows[-1].id], _box(rows), came[key][-1] if came[key] else None
        people = sorted((row for row in first[key].values() if row.id in full), key=lambda row: (row.date, row.id))
        result.append(dict(
            id=rows[0].id, subject=full[rows[0].id]["title"], partner=dict(full[rows[0].id]["partner"], address=_ours(rows[-1])), box=box, count=len(rows),
            people=[_party(full[row.id]) for row in people], files=any(row.files for row in rows),
            reason=full[last.id]["reason"] if last and last.id in full and box != "all" else None,
            deleteOn=max((ends[row.id] for row in came[key] if row.id in ends), default=None),
            unread=bool(last and box != "junk" and last.date > marks[key]),
            newest=dict(id=newest["id"], at=newest["at"], mine=newest["mine"], text=newest["first"], **_sent(newest)), asks=None))
    return result


def _party(row) -> dict:
    who = row["who"]
    outside = who.get("outside")
    return dict(kind=who.get("kind"), id=who.get("id"), name=who["name"], address=who["address"], known=who.get("known"),
                proven=outside["proof"] == "domain" if outside else True, **(dict(own=True) if who.get("own") else {}))


def _sent(row) -> dict:
    """How far a letter of ours is. To an ordinary address in the words of `mail_sending`, to an Avibe as on its card."""
    if not row["mine"]:
        return {}
    told = {key: row[key] for key in ("state", "reason", "uncertain")}
    return dict(state=told["state"]) if row["ordinary"] else dict(delivery=told)


def _find(conn, scope, uid, strangers) -> tuple[str, list]:
    """The thread of a letter he may read, and what may be read of it."""
    c = letters.c
    key = conn.execute(select(_key(c), c.quiet).where(c.id == uid)).first()
    if key:
        sources = list(mail_list._sources(scope, "junk" if key.quiet else "all", None, None, strangers))
        rows = _heads(conn, sources, {key[0]}).get(key[0], [])
        if any(row.id == uid for row in rows):
            return key[0], rows
    raise MailError("changed")


def thread(conn, book, names, uid, *, before=None, strangers=True) -> dict:
    """One matter, open: the newest letters whole, oldest first. By any of its letters, so that every place may name one."""
    scope, c, s = book.scope, letters.c, sending.c
    key, rows = _find(conn, scope, uid, strangers)
    summary = _rows(conn, scope, names, [(key, rows)])
    if not summary:
        raise MailError("changed")
    place = next((n for n, row in enumerate(rows) if row.id == before), 0) if before else len(rows)
    some = [row.id for row in rows[max(0, place - SHOWN):place]]
    full = {row["id"]: row for row in mail_list._rows(conn, scope, names, some)}
    result = []
    for row in conn.execute(select(c.id, c.body, c.outside, c.in_reply_to, c.peer_instance_id, s.files_json, s.signature, s.signed).outerjoin(
            sending, s.row_id == c.id).where(c.id.in_(some)).order_by(c.date, c.id)):
        if not (head := full.get(row.id)):
            continue
        facts = mail_quiet._facts(conn, row)
        files = facts.get("files") or [mail_files.shown(row.id, n, file) for n, file in enumerate(json.loads(row.files_json or "[]"))]
        result.append(dict(
            id=row.id, at=head["at"], mine=head["mine"], who=_party(head), text=row.body, files=files, later=facts.get("later", []),
            later_until=facts.get("later_until"), missing=facts.get("missing", []), more_missing=facts.get("more_missing", 0), cut=facts.get("cut", False), **_sent(head),
            **({} if head["mine"] else dict(reason=head["reason"], replyTo=json.loads(row.outside).get("reply_to") if row.outside else None))))
    last = next((row for row in reversed(rows) if row.route == "incoming"), None)
    ordinary = bool(last) and "@" in (last.peer_instance_id or "")
    blockable = bool(last) and summary[0]["box"] == "strangers" and not (
        ordinary and (last.peer_instance_id == NOBODY or mail_people.holds(conn, scope, last.peer_instance_id)))
    return dict(summary[0], letters=result, earlier=some[0] if some and rows[0].id != some[0] else None, last=last.id if last else None, blockable=blockable,
                addable=not last or last.peer_instance_id != NOBODY)


def look(conn, book, uid, *, strangers=True) -> dict:
    """He has it open and has seen everything up to this letter. What comes after it is new again."""
    key, rows = _find(conn, book.scope, uid, strangers)
    at = next(row.date for row in rows if row.id == uid)
    if at > _seen(conn, [key])[key]:
        values = dict(value_json=json.dumps(at), updated_at=mail._now().isoformat())
        conn.execute(insert(state_meta).values(key=_mark(key), **values).on_conflict_do_update(index_elements=["key"], set_=values))
    return dict(ok=True)
