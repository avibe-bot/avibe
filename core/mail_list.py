"""「邮件」: one list of the letters the owner may read, newest first.

It opens nothing new. Each row comes from the same condition that opens its letter: `mail_friend_settings._between` for friends,
`mail_people` for people he knows, `mail_quiet._current` for strangers and junk. Read only: nobody's read state changes.
"""
from __future__ import annotations

import json

from sqlalchemy import and_, func, or_, select, tuple_

from config.v2_config import V2Config
from core import mail, mail_fetch, mail_files, mail_friend_settings as settings, mail_names, mail_own, mail_people, mail_quiet
from core.mail import MailError
from storage.models import (
    mail_friend_work as work, mail_friends as friends, mail_known as known, mail_letters as letters, mail_outbox as outbox, mail_peer_refs as refs,
)
from vibe.authorization import InstanceAuthorizationError, instance_owner_context

PAGE = 30
WORDS = 8
BOXES = ("all", "strangers", "junk")
_FIRST = 140


def _of(table, scope):
    return [table.c[k] == v for k, v in scope.items()]


def _whose(conn, scope, card):
    """What a card stands for: the kind, and whom its letters name as their writer. A card that is gone stands for nobody."""
    if friend := conn.execute(select(friends).filter_by(**scope, entry_id=card).where(_live(friends.c))).first():
        return "friend", friend.instance_id
    row = conn.execute(select(work).filter_by(**scope, id=card).where(work.c.kind.in_((mail_people.KIND, "blocked")))).first()
    if not row:
        raise MailError("changed")
    return row.kind, row.slot


def _live(f):
    return f.state.in_(("friend", "stopped"))  # Blocked ones too: they have a card, and junk.


def _sources(scope, box, whose, bot, strangers, name=None):
    """The conditions of the pages that open such a letter; first those under a card, each with True, then those of a box."""
    c = letters.c
    kind, who = whose or (None, None)
    if box == "all":
        if kind in (None, "friend"):
            for route, side in (("incoming", c.to_bot), ("outgoing", c.from_bot)):
                query = settings._between(scope, route, c.date, c.id).join(friends, friends.c.instance_id == c.peer_instance_id).where(
                    *_of(friends, scope), friends.c.blocked_at.is_(None), _live(friends.c), side == bot if bot else side != "")
                if name:  # One partner of that Avibe.
                    query = query.where((c.from_addr if route == "incoming" else c.to_addr).startswith(name + "@", autoescape=True))
                yield True, query.where(friends.c.instance_id == who) if who else query
        if kind in (None, mail_people.KIND):
            query = mail_people.everybody(scope, c.date, c.id)
            query = query.where(work.c.slot == who) if who else query
            yield True, query.where(c.to_bot == bot) if bot else query
        if not whose and strangers:
            for route, side in (("incoming", c.to_bot), ("outgoing", c.from_bot)):
                yield True, settings._abroad(scope, route, c.date, c.id).where(side == bot if bot else side != "")
    if box != "all" or not whose and strangers:
        query = mail_quiet._current(scope, c.date, c.id, box=mail_quiet._JUNK if box == "junk" else mail_quiet._STRANGERS)
        if whose:
            query = query.where(c.peer_instance_id == (mail_people.person(who) if kind == mail_people.KIND else who))
        if name:
            query = query.where(c.from_addr.startswith(name + "@", autoescape=True))
        yield False, query.where(c.to_bot == bot) if bot else query


def _with(at, bot):
    """Only with this partner. The index holds both sides, so what others wrote to each other costs next to nothing."""
    return [(at.to_bot == bot) | (at.from_bot == bot)] if bot else []


def _written_with(conn, scope) -> list[str]:
    """Each once, from one to the next in the index: what it costs is their number, not that of their letters."""
    at = refs.c.peer_instance_id
    each = select(func.min(at).label("who")).filter_by(**scope).cte(recursive=True)
    each = each.union_all(select(select(func.min(at)).filter_by(**scope).where(at > each.c.who).scalar_subquery()).where(each.c.who.is_not(None)))
    return conn.scalars(select(each.c.who).where(each.c.who.is_not(None))).all()


def _correspondents(conn, scope, bot, before):
    """Everybody with a card who had a letter by then, and every Avibe that a partner here writes with though it is no friend,
    whose last one is newest first. One question for all of them."""
    people, shut = (set(map(mail_people.person, conn.scalars(select(work.c.slot).filter_by(**scope, kind=kind)))) for kind in (mail_people.KIND, "blocked"))
    ids = {*people - shut, *conn.scalars(select(friends.c.instance_id).where(
        *_of(friends, scope), friends.c.blocked_at.is_(None), _live(friends.c))), *conn.scalars(select(known.c.who).filter_by(**scope).distinct()),
        *(who.split("#")[0] for who in _written_with(conn, scope) if "#" in who)}
    who, c = func.json_each(json.dumps(sorted(ids))).table_valued("value").c.value, letters.c
    last = select(c.date).where(c.peer_instance_id == who, *([c.date <= before[0]] if before else []), *_with(c, bot)).order_by(
        c.date.desc(), c.id.desc()).limit(1).scalar_subquery()
    rows = conn.execute(select(who, last.label("last"))).all()
    return sorted((row for row in rows if row.last), key=lambda row: row.last, reverse=True)


def _found(conn, scope, sources, who, bot, before, saying):
    """The newest of a page, and one more. Nothing is read of what other correspondents, an earlier pairing or a removed
    friend have left behind: this is asked every few seconds while the page is open, and letters are kept for good."""
    each, c, found = letters.alias("each"), letters.c, []

    def take(query, at):
        query = query.where(*saying(at))
        if before:
            query = query.where(tuple_(at.date, at.id) < before)
        rows = conn.execute(query.order_by(at.date.desc(), at.id.desc()).limit(PAGE + 1)).all()
        found[:] = sorted({*found, *((row.date, row.id) for row in rows)}, reverse=True)[:PAGE + 1]

    for query in (query for carded, query in sources if not carded):
        take(query, c)
    if carded := [query.where(c.id == each.c.id).exists() for under, query in sources if under]:
        for peer, last in [(who, None)] if who else _correspondents(conn, scope, bot, before):
            if last and len(found) > PAGE and found[-1][0] > last:
                break  # The page is full, and nobody after this one has anything as new.
            take(select(each.c.date, each.c.id).where(each.c.peer_instance_id == peer, *_with(each.c, bot), or_(*carded)), each.c)
    return found


def _like(conn, scope, box, uid, strangers):
    """In one of the two boxes, where an address has no card: only what the writer of this letter wrote. The letter itself
    may have left the box since: handed over, blocked, its writer added. He must only be able to read it."""
    c = letters.c
    there = (conn.execute(query.where(c.id == uid)).first() for at in ("all", "junk") for _, query in _sources(scope, at, None, None, strangers))
    if box == "all" or not any(there):
        raise MailError("changed")
    return conn.execute(select(c.peer_instance_id, c.from_addr).where(c.id == uid)).one()


def _saying(c, scope, names, words, partners):
    """Every word somewhere in it: in its title or text, in an address, in the name of a file, or in a name as the row shows it."""
    person, files = work.alias("said"), func.json_each(c.outside, "$.files").table_valued("value", name="files")
    later = func.json_each(c.outside, "$.later.files").table_valued("value", name="later")
    for word in words:
        has = lambda column: column.contains(word, autoescape=True)  # noqa: E731
        called = [bot for bot, name in names.items() if word.lower() in (name or bot).lower()]
        there = [(instance, name) for instance, name, display in partners if word.lower() in display.lower()]
        yield or_(has(c.subject), has(c.from_addr), has(c.to_addr), c.to_bot.in_(called), c.from_bot.in_(called), has(func.json_extract(c.outside, "$.name")),
                  select(friends.c.entry_id).where(*_of(friends, scope), friends.c.instance_id == c.peer_instance_id, _live(friends.c),
                                                   friends.c.added_by.is_distinct_from(mail_own.OWN),  # They stand under the names they have there.
                                                   has(friends.c.nickname) | has(friends.c.display_name)).correlate_except(friends).exists(),
                  select(person.c.id).where(*_of(person, scope), person.c.kind == mail_people.KIND, person.c.slot == func.lower(c.from_addr),
                                            has(func.json_extract(person.c.payload_json, "$.nickname"))
                                            | has(func.json_extract(person.c.payload_json, "$.name"))).correlate_except(person).exists(),
                  *(select(1).select_from(each).where(has(func.json_extract(each.c.value, "$.name"))).correlate(c.id.table).exists() for each in (files, later)),
                  *(and_(c.peer_instance_id == instance, or_(at.startswith(name + "@", autoescape=True) for at in (c.from_addr, c.to_addr))) for instance, name in there),
                  has(c.body))


def page(conn, book, names, *, box="all", card=None, bot=None, before=None, like=None, name=None, q="", strangers=True) -> dict:
    """`next` is where the following page begins. It names a place in the order, so a letter that is gone does no harm."""
    scope = book.scope
    writer = _like(conn, scope, box, like, strangers) if like else None
    whose = _whose(conn, scope, card) if card else ("writer", writer.peer_instance_id) if writer else None
    who = whose and (mail_people.person(whose[1]) if whose[0] == mail_people.KIND else whose[1])
    words = q.split()[:WORDS]
    partners = mail_own.partners(conn, scope) if words else ()
    found = _found(conn, scope, list(_sources(scope, box, whose, bot, strangers, name)), who, bot, tuple(before.split("|", 1)) if before else None,
                   lambda at: _saying(at, scope, names, words, partners))
    return dict(letters=_rows(conn, scope, names, [uid for _, uid in found[:PAGE]]), next="|".join(found[PAGE - 1]) if len(found) > PAGE else None,
                **(dict(of=writer.from_addr.removesuffix(mail._SUFFIX)) if writer else {}))


def quotable(conn, book, uid, bot, *, strangers) -> dict | None:
    """One letter to or from this partner that he may talk about with it. None of junk: it told nobody, and goes on doing so."""
    row = next(filter(None, (conn.execute(query.where(letters.c.id == uid)).first() for _, query in _sources(book.scope, "all", None, bot, strangers))), None)
    return dict(id=row.id, at=row.date, **book.scope) if row else None


def quoted(conn, refs, reader=None) -> dict:
    """The rows of letters that messages point at, by id, as they stand in the list today: for the page and for the partner alike.
    Junk by now, of another pairing than today's, or on an Avibe that has no letters: not among them, whatever a message remembers."""
    from vibe.mailboxes import availability

    if not mail_names.letters_released(conn):
        return {}
    try:
        config = V2Config.load(recover=False, persist_migrations=False)
        if availability(reader or instance_owner_context(), config):
            return {}
    except (OSError, ValueError, InstanceAuthorizationError):
        return {}
    cloud = config.remote_access.vibe_cloud  # The name of the pairing is no secret. Its credentials stay sealed.
    scope = dict(backend_origin=cloud.backend_url.rstrip("/"), local_instance_id=cloud.instance_id)
    ids = [ref["id"] for ref in refs if scope.items() <= ref.items()]
    there = {row.id for _, query in _sources(scope, "all", None, None, mail_names.strangers_released(conn))
             for row in conn.execute(query.where(letters.c.id.in_(ids)))}
    return {row["id"]: row for row in _rows(conn, scope, settings._partners(conn), there)}


def _rows(conn, scope, names, ids) -> list[dict]:
    """Whole letters are read for one page only. The names stand beside them as in the two boxes."""
    c, o, f, p, b = letters.c, outbox.c, friends.c, work.alias("person").c, work.alias("blocked").c
    query = select(c.id, c.date, c.route, c.from_addr, c.to_addr, c.from_bot, c.to_bot, c.subject, func.substr(c.body, 1, 600).label("body"),
                   c.read_at, c.quiet, c.stranger, c.outside, o.state, o.reason, o.attempted_at, o.accepted_at, f.nickname, f.display_name,
                   select(refs.c.row_id).where(refs.c.row_id == c.id, refs.c.peer_instance_id.contains("#")).exists().label("abroad"), o.stranger.label("to_stranger"),
                   f.entry_id, f.blocked_at, p.id.label("person_id"), p.payload_json.label("contact"), b.id.label("block_id")).select_from(letters).outerjoin(
        outbox, o.row_id == c.id).outerjoin(
        friends, (f.instance_id == c.peer_instance_id) & (f.backend_origin == scope["backend_origin"])
        & (f.local_instance_id == scope["local_instance_id"]) & _live(f)).outerjoin(
        p.id.table, c.outside.is_not(None) & (p.kind == mail_people.KIND) & (p.slot == func.lower(c.from_addr))
        & (p.backend_origin == scope["backend_origin"]) & (p.local_instance_id == scope["local_instance_id"])).outerjoin(
        b.id.table, (b.kind == "blocked") & (b.slot == c.peer_instance_id)
        & (b.backend_origin == scope["backend_origin"]) & (b.local_instance_id == scope["local_instance_id"]))
    his = mail_own.called(conn, scope)
    return [_row(row, names, his) for row in conn.execute(query.where(c.id.in_(ids)).order_by(c.date.desc(), c.id.desc())).all()]


def _whole(conn, book, uid, strangers) -> dict:
    """What came with a letter that stands in this list, and with no other."""
    c = letters.c
    if any(conn.execute(query.where(c.id == uid)).first() for box in ("all", "junk") for _, query in _sources(book.scope, box, None, None, strangers)):
        return json.loads(conn.scalar(select(c.outside).where(c.id == uid)) or "{}")
    raise MailError("changed")


def file(conn, book, token, *, strangers=True) -> dict:
    uid, n = mail_files.named(token) or (None, 0)
    files = _whole(conn, book, uid, strangers).get("files", ())
    if n < len(files):
        return dict(path=str(mail_files.place(uid, files[n])))
    raise MailError("changed")


def fetch(conn, book, uid, n, *, strangers=True) -> dict:
    """He wants a large file that still waits at avibe.bot."""
    facts = _whole(conn, book, uid, strangers)
    if mail_names.open_generation(conn) is None:
        raise MailError("no_own_mailbox")
    if {"n": n, "state": "waits"}.items() <= next((item for item in mail_fetch.states(conn, uid, facts) if item["n"] == n), {}).items():
        mail_fetch.want(conn, uid, [n], mail._now())
    return dict(later=mail_fetch.states(conn, uid, facts))


def _row(row, names, his) -> dict:
    mine, facts = row.route == "outgoing", json.loads(row.outside) if row.outside else None
    place = "letters" if mine or not row.quiet and not row.stranger else "junk" if row.quiet else "strangers"
    if mine:
        who = dict(address=row.to_addr.removesuffix(mail._SUFFIX), name=row.nickname or row.display_name)
        partner = settings._bot(names, row.from_bot)
    else:
        who, partner = mail_quiet._sender(row), mail_quiet._receiver(row, names)
    abroad = place == "letters" and not facts and (row.to_stranger if mine else row.abroad)
    if row.entry_id in his and not row.stranger and not abroad:
        who["name"], who["own"] = his[row.entry_id].get(who["address"].split("@")[0]), True
    # Only a letter that counts as his is shown under his card. Whoever merely uses the address of somebody known is an address.
    if abroad:  # Its address alone: whatever name it had, nobody here has agreed to it.
        who.update(kind="stranger", id=None, name=None)
    elif place == "letters":
        who["kind"], who["id"] = ("person", row.person_id) if facts else ("friend", row.entry_id)
    else:
        who["kind"] = "address" if facts else "friend" if row.entry_id and not row.stranger else "stranger"
        # As on its page: a blocked friend has his own card, a blocked stranger that of the block.
        blocked = row.blocked_at or not row.block_id
        who["id"] = row.entry_id if who["kind"] == "friend" and (row.quiet != "blocked" or blocked) else row.block_id
        if facts and row.contact and facts["proof"] not in mail_people.SOUND:
            # His own name for somebody is never lent to a mail that only uses the address. The warning says it, as `known`.
            who["known"], who["name"] = who["name"], None
    return dict(id=row.id, at=row.date, mine=mine, box=place, who=who, partner=partner, title=row.subject,
                first=" ".join(row.body.split())[:_FIRST], files=len(facts["files"]) + len(facts.get("later", {}).get("files", ())) if facts else 0, read=bool(row.read_at),
                **(settings.sent_state(row, stranger=abroad) if mine else dict(state=None, reason=row.quiet or row.stranger, uncertain=False)))
