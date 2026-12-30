"""「邮件」: one list of the letters the owner may read, newest first.

It opens nothing new. Each row comes from the same condition that opens its letter: `mail_friend_settings._between` for friends,
`mail_people` for people he knows, `mail_quiet._current` for strangers and junk. Read only: nobody's read state changes.
"""
from __future__ import annotations

import json

from sqlalchemy import case, func, or_, select, tuple_

from config.v2_config import V2Config
from core import mail, mail_comes_down, mail_enclosed, mail_fetch, mail_files, mail_friend_settings as settings, mail_friends as grants, mail_names, mail_own, mail_people, mail_quiet
from core.mail import MailError
from storage import messages_service, topic_summary
from storage.models import (
    mail_friend_work as work, mail_friends as friends, mail_known as known, mail_letters as letters, mail_outbox as outbox, mail_peer_refs as refs,
    mail_sending as sending,
)
from vibe.authorization import InstanceAuthorizationError, instance_owner_context
from vibe.i18n import get_supported_languages, t

PAGE = 30
WORDS = 8
STEP, STEPS = 1000, 10
BOXES = ("all", "strangers", "junk")
_FIRST = 140


def _among(column, values):
    """However many: a list of its own would end at some thousands."""
    return column.in_(select(func.json_each(json.dumps(sorted(values))).table_valued("value").c.value))


def _of(table, scope):
    return [table.c[k] == v for k, v in scope.items()]


def _whose(conn, scope, card):
    """What a card stands for: the kind, and whom its letters name as their writer. A card that is gone stands for nobody."""
    if one := grants.contact(conn, scope, card):
        return "friend", one.row.instance_id
    if friend := conn.execute(select(friends).filter_by(**scope, entry_id=card, added_by=mail_own.OWN).where(_live(friends.c))).first():
        return "friend", friend.instance_id
    row = conn.execute(select(work).filter_by(**scope, id=card).where(work.c.kind.in_((mail_people.KIND, "blocked")))).first()
    if not row:
        raise MailError("changed")
    return row.kind, row.slot


def named(conn, scope, card, name=None) -> str | None:
    """Which partner of that Avibe a card is of. A friend's says so itself; of his own Avibes the page says it."""
    one = grants.contact(conn, scope, card) if card else None
    return one.name if one else name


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
            query = mail_people.everybody(scope, c.date, c.id).where(work.c.slot == who) if who else mail_people.let_in(scope, c.date, c.id)
            yield True, query.where(c.to_bot == bot) if bot else query
        if kind in (None, mail_people.KIND):  # What went out to an ordinary address, whoever stands there. Not to one he has blocked, as with friends.
            shut = work.alias("shut_out").c
            # From the table of what went out, which has at most fifty a day; never through all letters.
            query = select(c.date, c.id).join(sending, sending.c.row_id == c.id).where(*_of(sending, scope), ~select(shut.id).where(
                *(shut[k] == v for k, v in scope.items()), shut.kind == "blocked", shut.slot == c.peer_instance_id).exists())
            query = query.where(func.lower(c.to_addr) == who) if who else query
            yield False, query.where(c.from_bot == bot) if bot else query
        if not whose and strangers:
            for route, side in (("incoming", c.to_bot), ("outgoing", c.from_bot)):
                yield True, settings._abroad(scope, route, c.date, c.id).where(side == bot if bot else side != "")
    if box != "all" or not whose and strangers:
        query = mail_quiet._current(scope, c.date, c.id, box=mail_quiet._JUNK if box == "junk" else mail_quiet._STRANGERS)
        if whose:
            it = mail_people.person(who) if kind == mail_people.KIND else who
            query = query.where((c.peer_instance_id == it) | (c.from_bot == it))  # A block may be of one address of an Avibe.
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
    """Everybody with a card who had a letter by then, and whoever a partner here writes with though he has none, whose last one is
    newest first. One question for all of them."""
    people, shut = ({mail_people.person(slot) if "@" in slot else slot for slot in conn.scalars(select(work.c.slot).filter_by(**scope, kind=kind))}
                    for kind in (mail_people.KIND, "blocked"))
    ids = {*people - shut, *conn.scalars(select(friends.c.instance_id).where(
        *_of(friends, scope), friends.c.blocked_at.is_(None), _live(friends.c))), *(who if "." in who else who.rpartition("@")[2] for who in conn.scalars(select(known.c.who).filter_by(**scope).distinct())),
        *(who.split("#")[0] for who in _written_with(conn, scope) if "#" in who or "@" in who)} - shut
    who, c = func.json_each(json.dumps(sorted(ids))).table_valued("value").c.value, letters.c
    last = select(c.date).where(c.peer_instance_id == who, *([c.date <= before[0]] if before else []), *_with(c, bot)).order_by(
        c.date.desc(), c.id.desc()).limit(1).scalar_subquery()
    rows = conn.execute(select(who, last.label("last"))).all()
    return sorted((row for row in rows if row.last), key=lambda row: row.last, reverse=True)


def _newest(conn, sources, before, saying, size):
    """What stands there among the newest letters of all. For most that is the page. Also the place it came to, and whether that is
    enough: a few steps, for behind what others left there may lie nothing at all."""
    each, c, found = letters.alias("each"), letters.c, []
    there = case(*((query.where(c.id == each.c.id).exists(), 1) for _, query in sources), else_=0).label("there")  # No further than the first that holds.
    for _ in range(STEPS):
        step = select(each.c.date, each.c.id, there).where(*saying(each.c)).order_by(each.c.date.desc(), each.c.id.desc()).limit(STEP)
        rows = conn.execute(step.where(tuple_(each.c.date, each.c.id) < before) if before else step).all()
        found += [(row.date, row.id) for row in rows if row.there]
        if len(rows) < STEP or len(found) >= size:
            return found[:size], before, True
        before = rows[-1].date, rows[-1].id
    return found, before, False


def _found(conn, scope, sources, who, bot, before, saying, size=None):
    """The newest of a page, and one more. Nothing is read of what other correspondents, an earlier pairing or a removed
    friend have left behind: this is asked every few seconds while the page is open, and letters are kept for good."""
    each, c, found, size = letters.alias("each"), letters.c, [], size or PAGE + 1
    if not who and any(carded for carded, _ in sources):
        found, before, enough = _newest(conn, sources, before, saying, size)
        if enough:
            return found

    def take(query, at):
        query = query.where(*saying(at))
        if before:
            query = query.where(tuple_(at.date, at.id) < before)
        if len(found) >= size:
            query = query.where(tuple_(at.date, at.id) > found[-1])  # Nothing older has a place any more.
        rows = conn.execute(query.order_by(at.date.desc(), at.id.desc()).limit(size)).all()
        found[:] = sorted({*found, *((row.date, row.id) for row in rows)}, reverse=True)[:size]

    for query in (query for carded, query in sources if not carded):
        take(query, c)
    if carded := [query.where(c.id == each.c.id).exists() for under, query in sources if under]:
        for peer, last in [(who, None)] if who else _correspondents(conn, scope, bot, before):
            if last and len(found) >= size and found[-1][0] > last:
                break  # The page is full, and nobody after this one has anything as new.
            take(select(each.c.date, each.c.id).where(each.c.peer_instance_id == peer, *_with(each.c, bot), or_(*carded)), each.c)
    return found


def _like(conn, scope, box, uid, strangers):
    """In one of the two boxes, where an address has no card: only what the writer of this letter wrote. The letter itself
    may have left the box since: handed over, blocked, its writer added. He must only be able to read it."""
    c = letters.c
    there = (conn.execute(query.where(c.id == uid)).first() for at in ("all", "junk") for _, query in _sources(scope, at, None, None, strangers))
    writer = box != "all" and any(there) and conn.execute(select(c.peer_instance_id, c.from_addr).where(c.id == uid)).first()
    if not writer:  # It may also have been deleted between the two looks.
        raise MailError("changed")
    return writer


def _names_shown(conn, scope, names):
    """Everything that a row can be called by, and for whom it stands there. As `_row` says it: what no row shows finds nothing."""
    f = friends.c
    own = [(row.instance_id, row.nickname or row.display_name) for row in conn.execute(
        select(f.instance_id, f.nickname, f.display_name).where(*_of(friends, scope), _live(f), f.added_by == mail_own.OWN))]
    mates = [(who, one.shown) for who, one in grants.contacts(conn, scope).items() if one.shown]
    people = [(row.slot, data.get("nickname") or data.get("name")) for row in conn.execute(select(work).where(*_of(work, scope), work.c.kind == mail_people.KIND))
              if (data := json.loads(row.payload_json))]
    # The page calls the main partner by its name in his language, as long as nobody has given it another.
    main = [("main", t("error.bots.mainBotDefaultName", language)) for language in get_supported_languages()] if not names.get("main") else []
    return dict(own=own, friends=mates, people=people, partners=mail_own.partners(conn, scope), bots=main + [(bot, name or bot) for bot, name in names.items() if name or bot != "main"])


def _short(address):
    """As a row shows it: without the ending that every Avibe has, and only at the end."""
    return case((address.endswith(mail._SUFFIX, autoescape=True), func.substr(address, 1, func.length(address) - len(mail._SUFFIX))), else_=address)


def _saying(c, word, shown):
    """This word somewhere in the letter or in its row: title, text, the other side's address, a name, or the name of a file."""
    # SQLite takes capitals for small letters in ASCII alone.
    forms = {word} if word.isascii() else {word, word.lower(), word.upper(), word.capitalize()}
    low = word.lower()

    def has(column):
        return or_(*(column.contains(form, autoescape=True) for form in forms))

    def among(column, found):
        return column.in_(select(func.json_each(json.dumps(list(found))).table_valued("value").c.value))

    mine, facts = c.route == "outgoing", case((func.json_valid(c.outside), c.outside))
    other, ours = case((mine, c.to_addr), else_=c.from_addr), case((mine, c.from_bot), else_=c.to_bot)
    abroad = c.outside.is_(None) & case((mine, select(outbox.c.row_id).where(outbox.c.row_id == c.id, outbox.c.stranger.is_(True)).correlate_except(outbox).exists() & ~settings.in_his_threads(c.id)),
                                        else_=c.stranger.is_(None) & c.quiet.is_(None) & select(refs.c.row_id).where(
                                            refs.c.row_id == c.id, refs.c.peer_instance_id.contains("#")).correlate_except(refs).exists())
    called = [who for who, name in shown["friends"] if low in name.lower()]
    there = [f"{name}@{instance}" for instance, name, display in shown["partners"] if low in display.lower()]
    person, sound = func.lower(c.from_addr), func.coalesce(func.json_extract(facts, "$.proof"), "").in_(mail_people.SOUND)
    said = [has(c.subject), has(mail_enclosed.words(c.body)), has(_short(other)),
            among(ours, [bot for bot, name in shown["bots"] if low in name.lower()]),
            has(ours) & ~among(ours, [bot for bot, _ in shown["bots"]]),  # One that is gone goes by its handle.
            ~mine & (c.to_bot == "") & has(_short(c.to_addr)),  # Nobody has this name here: the row shows it as it was written.
            # A partner on his other Avibe stands under the name it has there, not under what he once called that Avibe.
            ~abroad & among(case((mine, c.to_bot), else_=c.from_bot), called),
            ~abroad & c.stranger.is_not(None) & among(c.peer_instance_id, [instance for instance, name in shown["own"] if low in (name or "").lower()]),
            ~abroad & c.stranger.is_(None) & among(func.substr(other, 1, func.instr(other, "@")).concat(c.peer_instance_id), there),
            # His own name for somebody, before what the writer calls himself; neither where the mail only uses the address.
            c.outside.is_not(None) & sound & among(person, named := [slot for slot, name in shown["people"] if low in (name or "").lower()]),
            mine & among(func.lower(c.to_addr), named),  # To whom one of ours went.
            has(func.json_extract(facts, "$.name")) & ~among(person, [slot for slot, name in shown["people"] if name])
            & (sound | ~among(person, [slot for slot, _ in shown["people"]]))]
    for at, name in (("$.files", "files"), ("$.later.files", "later")):
        each = func.json_each(facts, at).table_valued("value", "type", name=name)
        said.append(select(1).select_from(each).where(has(case((each.c.type == "object", func.json_extract(each.c.value, "$.name"))))).correlate(c.id.table).exists())
    return or_(*said)


def _peer(whose, who):
    """The Avibe behind a card, by which its letters lie in the index. The block of one address names both."""
    return who.rpartition("@")[2] if whose and whose[0] == "blocked" and "@" in who and "." not in who else who


def page(conn, book, names, *, box="all", card=None, bot=None, before=None, like=None, name=None, q="", strangers=True) -> dict:
    """`next` is where the following page begins. It names a place in the order, so a letter that is gone does no harm."""
    scope = book.scope
    writer = _like(conn, scope, box, like, strangers) if like else None
    whose = _whose(conn, scope, card) if card else ("writer", writer.peer_instance_id) if writer else None
    who = whose and (mail_people.person(whose[1]) if whose[0] == mail_people.KIND else whose[1])
    words = q.split()[:WORDS]
    shown = _names_shown(conn, scope, names) if words else None
    found = _found(conn, scope, list(_sources(scope, box, whose, bot, strangers, named(conn, scope, card, name))), _peer(whose, who), bot, tuple(before.split("|", 1)) if before else None,
                   lambda at: [_saying(at, word, shown) for word in words])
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
             for row in conn.execute(query.where(_among(letters.c.id, ids)))}
    return {row["id"]: row for row in _rows(conn, scope, settings._partners(conn), there)}


def _rows(conn, scope, names, ids, first=_FIRST) -> list[dict]:
    """Whole letters are read for one page only. The names stand beside them as in the two boxes."""
    c, o, f, p, b, s = letters.c, outbox.c, friends.c, work.alias("person").c, work.alias("blocked").c, sending.c
    query = select(c.id, c.date, c.route, c.from_addr, c.to_addr, c.from_bot, c.to_bot, c.peer_instance_id, c.subject, func.substr(c.body, 1, 600).label("body"),
                   c.read_at, c.quiet, c.stranger, c.outside, c.enclosed, case((c.route == "outgoing", func.instr(c.body, mail_enclosed._HEAD) > 0), else_=False).label("sent_files"), o.state, o.reason, o.attempted_at, o.accepted_at, f.nickname, f.display_name,
                   select(refs.c.row_id).where(refs.c.row_id == c.id, refs.c.peer_instance_id.contains("#")).exists().label("abroad"), o.stranger.label("other_road"), settings.in_his_threads(c.id).label("in_his_threads"), settings.not_added(scope).label("not_added"),
                   s.state.label("sent"), s.reason.label("why"), f.entry_id, f.blocked_at, p.id.label("person_id"), p.payload_json.label("contact"), b.id.label("block_id")).select_from(letters).outerjoin(
        outbox, o.row_id == c.id).outerjoin(sending, s.row_id == c.id).outerjoin(
        friends, (f.instance_id == c.peer_instance_id) & (f.backend_origin == scope["backend_origin"])
        & (f.local_instance_id == scope["local_instance_id"]) & _live(f)).outerjoin(
        p.id.table, (c.outside.is_not(None) | s.row_id.is_not(None)) & (p.kind == mail_people.KIND)
        & (p.slot == func.lower(case((c.route == "outgoing", c.to_addr), else_=c.from_addr)))
        & (p.backend_origin == scope["backend_origin"]) & (p.local_instance_id == scope["local_instance_id"])).outerjoin(
        b.id.table, (b.kind == "blocked") & ((b.slot == c.peer_instance_id) | (b.slot == c.from_bot))
        & (b.backend_origin == scope["backend_origin"]) & (b.local_instance_id == scope["local_instance_id"]))
    his, people = mail_own.called(conn, scope), grants.contacts(conn, scope)
    return [_row(row, names, his, people, first) for row in conn.execute(query.where(_among(c.id, ids)).order_by(c.date.desc(), c.id.desc())).all()]


def _whole(conn, book, uid, strangers) -> dict:
    """What came with a letter that stands in this list, and with no other."""
    c = letters.c
    if any(conn.execute(query.where(c.id == uid)).first() for box in ("all", "junk") for _, query in _sources(book.scope, box, None, None, strangers)):
        if row := conn.execute(select(c.outside, c.enclosed, c.route, c.body, sending.c.files_json).outerjoin(sending, sending.c.row_id == c.id).where(c.id == uid)).first():
            if row.outside or row.files_json:
                return json.loads(row.outside or "{}") or dict(files=json.loads(row.files_json))
            return dict(files=mail_comes_down.stored(row.body, row.route, row.enclosed), enclosed=bool(row.enclosed))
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
    if facts.get("enclosed"):
        row = conn.execute(select(letters.c.enclosed, letters.c.stranger).where(letters.c.id == uid)).one()
        mail_comes_down.wanted(conn, uid, [n], mail._now())
        return dict(later=mail_comes_down.states(conn, uid, json.loads(row.enclosed), row.stranger))
    if {"n": n, "state": "waits"}.items() <= next((item for item in mail_fetch.states(conn, uid, facts) if item["n"] == n), {}).items():
        mail_fetch.want(conn, uid, [n], mail._now())
    return dict(later=mail_fetch.states(conn, uid, facts))


#: What the page has words of its own for. Everything else that never left says that alone.
_TOLD = frozenset({"too_large_there", "file_refused_there", "day_full", "address_full", "stopped", "known_dead", "virus", "label_changed", "taken_back", "declined", "undecided", "no_such_address", "not_taken", "rejected", "complained"})


def page_state(sent, state, reason) -> str:
    """How far a letter of ours to an ordinary address is. That it arrived is known to nobody, so it is never said."""
    if state == "waiting":
        return sent if sent in ("asks", "uncertain") else "sending"
    if state == "accepted":
        return "sent"
    if reason == "stopped_still":
        return "stopped"
    return reason if reason in _TOLD else "uncertain" if reason in mail.UNCERTAIN else "not_sent"


def _spoken(body: str) -> str:
    """The words of what a partner wrote, without their Markdown, as in the Inbox. In ordinary mail that came in, the marks are its own, and stand."""
    return " ".join(topic_summary.strip_markdown_line(line) for line in body.splitlines() if not messages_service._FIND_MD_FENCE_RE.match(line))


def _row(row, names, his, people, first=_FIRST) -> dict:
    mine, facts = row.route == "outgoing", json.loads(row.outside) if row.outside else None
    body = mail_enclosed.beginning(row.route, row.body, row.enclosed)
    came = facts or json.loads(row.enclosed or "{}")
    place = "letters" if mine or not row.quiet and not row.stranger else "junk" if row.quiet else "strangers"
    if mine:
        who, partner = dict(address=row.to_addr.removesuffix(mail._SUFFIX), name=None), settings._bot(names, row.from_bot)
    else:
        who, partner = mail_quiet._sender(row), mail_quiet._receiver(row, names)
    # A friend is one address. Whoever else writes from there, or did before that was so, stands under his address alone.
    own, one = row.entry_id in his, grants.of(people, f"{who['address'].partition('@')[0]}@{row.peer_instance_id}")
    entry = row.entry_id if own else one.id if one else None
    if not facts and not row.sent and (mine or not own):
        who["name"] = one.shown if one else None
    ordinary = bool(facts or row.sent)
    abroad = place == "letters" and not ordinary and (row.other_road and not row.in_his_threads if mine else row.abroad)
    if own and not row.stranger and not abroad:
        who["name"], who["own"] = his[row.entry_id].get(who["address"].split("@")[0]), True
    # Only a letter that counts as his is shown under his card. Whoever merely uses the address of somebody known is an address.
    if abroad:  # Its address alone: whatever name it had, nobody here has agreed to it.
        who.update(kind="stranger", id=None, name=None)
    elif row.sent:
        data = json.loads(row.contact) if row.contact else {}
        who.update(kind="person" if data else "address", id=row.person_id, name=data.get("nickname") or data.get("name"))
    elif place == "letters" and not facts:
        who["kind"], who["id"] = "friend" if entry else "stranger", entry
    elif place == "letters" and row.contact and facts["proof"] in mail_people.SOUND:
        who["kind"], who["id"] = "person", row.person_id
    else:
        who["kind"] = "address" if facts else "friend" if entry and not row.stranger else "stranger"
        # As on its page: a blocked friend has his own card, a blocked stranger that of the block.
        blocked = row.blocked_at or not row.block_id
        who["id"] = entry if who["kind"] == "friend" and (row.quiet != "blocked" or blocked) else row.block_id
        if facts and row.contact and facts["proof"] not in mail_people.SOUND:
            # His own name for somebody is never lent to a mail that only uses the address. The warning says it, as `known`.
            who["known"], who["name"] = who["name"] or who["address"], None
    return dict(id=row.id, at=row.date, mine=mine, box=place, who=who, partner=partner, title=row.subject,
                ordinary=ordinary, first=" ".join((body if ordinary and not mine else _spoken(body)).split())[:first], files=len(came["files"]) + len(came.get("later", {}).get("files", ())) if came else int(row.sent_files), read=bool(row.read_at),
                **(dict(state=page_state(row.sent, row.state, mail.came_back(row.reason, row.why)), reason=None, uncertain=False) if row.sent else
                   settings.sent_state(row, stranger=bool(row.other_road) and not ordinary) if mine else dict(state=None, reason=row.quiet or row.stranger, uncertain=False)))
