"""Numbered remote letters. Caller owns the snapshot, writer and Session check."""
from datetime import datetime, timedelta
import json

from sqlalchemy import case, func, select, text
from sqlalchemy.exc import SQLAlchemyError

from core import contact_labels, mail, mail_comes_down, mail_enclosed, mail_failures, mail_fetch, mail_files, mail_friends, mail_names, mail_outside, mail_own, mail_people
from core.mail_friends import contacts
from storage.agent_session_rows import try_reserve_write_lock
from storage.models import (
    mail_friend_work as work, mail_friends as friends, mail_known as known_to, mail_letters as letters, mail_names as names, mail_numbers as numbers, mail_outbox as outbox, mail_peer_refs as refs,
    mail_sending, messages, runtime_records,
)
from config.v2_config import V2Config
from vibe.authorization import InstanceAuthorizationError, current_invocation_authority, instance_owner_context, require_manager


def manager():
    authority = current_invocation_authority() or instance_owner_context()
    require_manager(authority)
    if authority.instance_kind == "organization":
        raise InstanceAuthorizationError("owner")
    return authority


def history_manager():
    """Who may inspect or purge local mail history: any Personal manager, or an Organization Avibe's true Owner."""
    authority = current_invocation_authority() or instance_owner_context()
    require_manager(authority)
    if authority.instance_kind == "organization" and not (
        authority.is_instance_owner and (not authority.is_remote or authority.instance_access_source == "owner")
    ):
        raise InstanceAuthorizationError("owner")
    return authority


def offered(conn) -> bool:
    try:
        authority = manager()
        if not mail_names.letters_released(conn):
            return False
        cloud = V2Config.read_network(recover=False).remote_access.vibe_cloud
        return cloud.instance_kind != "organization" and (not authority.is_remote or bool(
            cloud.instance_id and cloud.instance_id == authority.instance_id))
    except (InstanceAuthorizationError, OSError, ValueError):
        return False


def caller(conn, sid):
    if offered(conn):
        try:
            return mail._sender(conn, sid)
        except mail.MailError:
            pass
    return None


_SHOWN_NAMES_CHUNK = 400


def shown_names(conn, addresses) -> dict[str, str | None]:
    """What each address is called in his Contacts, or None when absent or unnamed.

    Covers partners of his own other Avibes (his name first, else ``display · avibe``),
    active Avibe friends, and ordinary email addresses in Contacts. Every query is
    bounded strictly to the requested addresses via primary-key or ``ix_mail_friends_label``
    index lookups. Fails closed when letters are not offered or the instance is unbound.
    """
    requested = list(dict.fromkeys(str(addr) for addr in addresses if isinstance(addr, str) and addr))
    if not requested:
        return {}
    empty = {addr: None for addr in requested}
    if not offered(conn):
        return empty
    try:
        cloud = V2Config.load(recover=False, persist_migrations=False).remote_access.vibe_cloud
        if not cloud.is_runtime_paired():
            return empty
        origin = cloud.backend_url.strip().rstrip("/")
        local = cloud.instance_id.strip()
    except (OSError, ValueError):
        return empty
    if not origin or not local:
        return empty
    scope = dict(backend_origin=origin, local_instance_id=local)

    avibe_labels: list[str] = []
    seen_labels: set[str] = set()
    avibe_names_by_label: dict[str, set[str]] = {}
    outside_slots: list[str] = []
    seen_outside: set[str] = set()
    for addr in requested:
        low = addr.lower()
        local_part, sep, domain = low.rpartition("@")
        if not sep or not local_part or not domain:
            continue
        stripped = domain.removesuffix(mail._SUFFIX) if domain.endswith(mail._SUFFIX) else domain
        if "." in stripped:
            if low not in seen_outside:
                seen_outside.add(low)
                outside_slots.append(low)
        else:
            avibe_names_by_label.setdefault(stripped, set()).add(local_part)
            if stripped not in seen_labels:
                seen_labels.add(stripped)
                avibe_labels.append(stripped)

    by_addr: dict[str, str | None] = {}
    if avibe_labels:
        own_rows: list[tuple[str, str]] = []
        friend_rows = []
        for offset in range(0, len(avibe_labels), _SHOWN_NAMES_CHUNK):
            chunk = avibe_labels[offset : offset + _SHOWN_NAMES_CHUNK]
            for row in conn.execute(
                select(
                    friends.c.instance_id,
                    friends.c.label,
                    friends.c.name,
                    friends.c.nickname,
                    friends.c.display_name,
                    friends.c.added_by,
                )
                .filter_by(**scope)
                .where(
                    friends.c.label.in_(chunk),
                    friends.c.state.in_(("friend", "stopped")),
                    friends.c.blocked_at.is_(None),
                )
            ):
                if row.added_by == mail_own.OWN:
                    own_rows.append((row.instance_id, row.label))
                else:
                    friend_rows.append(row)
        if friend_rows:
            # Match mail_friends.contacts() / of() semantics (primary row, ALSO rows,
            # pre-12-24 whole-Avibe rows, and per-address blocks) via bounded PK seeks.
            who_slots = [
                f"{partner_name}@{row.instance_id}"
                for row in friend_rows
                for partner_name in sorted(avibe_names_by_label.get(row.label.lower(), ()))
            ]
            also_nick_by_slot: dict[str, str | None] = {}
            blocked_who: set[str] = set()
            for offset in range(0, len(who_slots), _SHOWN_NAMES_CHUNK):
                chunk = who_slots[offset : offset + _SHOWN_NAMES_CHUNK]
                for wrow in conn.execute(
                    select(work.c.kind, work.c.slot, work.c.payload_json)
                    .filter_by(**scope)
                    .where(
                        work.c.kind.in_((mail_friends.ALSO, "blocked")),
                        work.c.slot.in_(chunk),
                    )
                ):
                    if wrow.kind == "blocked":
                        blocked_who.add(wrow.slot)
                    else:
                        try:
                            payload = json.loads(wrow.payload_json)
                        except (TypeError, ValueError):
                            continue
                        nick = payload.get("nickname")
                        also_nick_by_slot[wrow.slot] = (
                            nick.strip() if isinstance(nick, str) and nick.strip() else None
                        )
            for row in friend_rows:
                row_label = row.label.lower()
                row_name = row.name.lower() if isinstance(row.name, str) and row.name else None
                row_shown = (row.nickname or row.display_name or "").strip() or None
                for partner_name in avibe_names_by_label.get(row_label, ()):
                    who = f"{partner_name}@{row.instance_id}"
                    if who in blocked_who:
                        continue
                    addr_key = f"{partner_name}@{row_label}"
                    if row_name == partner_name:
                        by_addr.setdefault(addr_key, row_shown)
                    elif who in also_nick_by_slot:
                        by_addr.setdefault(addr_key, also_nick_by_slot[who])
                    elif row_name is None:
                        by_addr.setdefault(addr_key, row_shown)
        if own_rows:
            own_label_by_id = dict(own_rows)
            own_ids = list(own_label_by_id)
            away_ids: set[str] = set()
            own_names_by_id: dict[str, list[dict]] = {}
            for offset in range(0, len(own_ids), _SHOWN_NAMES_CHUNK):
                chunk = own_ids[offset : offset + _SHOWN_NAMES_CHUNK]
                for wrow in conn.execute(
                    select(work.c.kind, work.c.slot, work.c.payload_json)
                    .filter_by(**scope)
                    .where(
                        work.c.kind.in_((mail_own.NAMES, mail_own.AWAY)),
                        work.c.slot.in_(chunk),
                    )
                ):
                    if wrow.kind == mail_own.AWAY:
                        away_ids.add(wrow.slot)
                    else:
                        try:
                            payload = json.loads(wrow.payload_json)
                        except (TypeError, ValueError):
                            continue
                        names_list = payload.get("names")
                        if isinstance(names_list, list):
                            own_names_by_id[wrow.slot] = names_list
            called_slots = [
                f"{inst_id} {partner_name}"
                for inst_id, avibe in own_label_by_id.items()
                if inst_id not in away_ids
                for partner_name in sorted(avibe_names_by_label.get(avibe.lower(), ()))
            ]
            own_called_by_slot: dict[str, str] = {}
            for offset in range(0, len(called_slots), _SHOWN_NAMES_CHUNK):
                chunk = called_slots[offset : offset + _SHOWN_NAMES_CHUNK]
                for wrow in conn.execute(
                    select(work.c.slot, work.c.payload_json)
                    .filter_by(**scope, kind=mail_own.CALLED)
                    .where(work.c.slot.in_(chunk))
                ):
                    try:
                        payload = json.loads(wrow.payload_json)
                    except (TypeError, ValueError):
                        continue
                    called_str = payload.get("name")
                    if isinstance(called_str, str) and called_str.strip():
                        own_called_by_slot[wrow.slot] = called_str.strip()
            for inst_id, avibe in own_label_by_id.items():
                if inst_id in away_ids:
                    continue
                for each in own_names_by_id.get(inst_id, ()):
                    if not isinstance(each, dict) or not each.get("name"):
                        continue
                    partner_name = each["name"]
                    addr_key = f"{partner_name}@{avibe}".lower()
                    called_name = own_called_by_slot.get(f"{inst_id} {partner_name.lower()}")
                    display = each.get("display")
                    label = (
                        called_name
                        if called_name
                        else f"{display.strip()} · {avibe}"
                        if isinstance(display, str) and display.strip()
                        else None
                    )
                    by_addr[addr_key] = label

    if outside_slots and mail_names.outside_released(conn):
        matched_outside: list[tuple[str, str]] = []
        for offset in range(0, len(outside_slots), _SHOWN_NAMES_CHUNK):
            chunk = outside_slots[offset : offset + _SHOWN_NAMES_CHUNK]
            for row in conn.execute(
                select(work.c.slot, work.c.payload_json)
                .filter_by(**scope, kind=mail_people.KIND)
                .where(work.c.slot.in_(chunk))
            ):
                matched_outside.append((row.slot, row.payload_json))
        if matched_outside:
            person_keys = list(dict.fromkeys(mail_outside.person(slot) for slot, _ in matched_outside))
            shut: set[str] = set()
            for offset in range(0, len(person_keys), _SHOWN_NAMES_CHUNK):
                chunk = person_keys[offset : offset + _SHOWN_NAMES_CHUNK]
                shut.update(
                    conn.scalars(
                        select(work.c.slot)
                        .filter_by(**scope, kind="blocked")
                        .where(work.c.slot.in_(chunk))
                    )
                )
            for slot, payload_json in matched_outside:
                if mail_outside.person(slot) in shut:
                    continue
                try:
                    data = json.loads(payload_json)
                except (TypeError, ValueError):
                    continue
                name = (data.get("nickname") or data.get("name") or "").strip() or None
                by_addr.setdefault(slot.lower(), name)

    def _lookup(addr: str) -> str | None:
        key = addr.lower()
        if key in by_addr:
            return by_addr[key]
        if key.endswith(mail._SUFFIX):
            return by_addr.get(key.removesuffix(mail._SUFFIX))
        return None

    return {addr: _lookup(addr) for addr in requested}


PEOPLE_SHOWN = 50


def _contacts(conn, config, bot, words=()) -> dict:
    """Contacts as a partner reads them. `called` is his own name for them, `note` his own words about them, `display` what they call themselves.
    `items` are on other Avibes, `people` have an ordinary address, the newest first: with ``words`` whoever has one of them, looked for among all."""
    from core import mail_sending

    origin, local = config.remote_access.vibe_cloud.runtime_credentials()[:2]
    scope = dict(backend_origin=origin, local_instance_id=local)

    labels = contact_labels.of(conn, scope)

    def item(address, state, called, note, goes=False, display=None, labels=None):
        said = dict(called=called, note=note, labels=contact_labels.ordered(labels or {}), display=display, goes=goes)
        return dict(address=address, state=state, **{key: value for key, value in said.items() if value})

    writes = conn.scalar(select(names.c.name).where(names.c.bot == bot, names.c.closed_at.is_(None), names.c.writes_from).limit(1)) is not None
    # `goes`: blocked, and a letter of ours goes there all the same; not where its key has changed too.
    items = [item(f"{one.name}@{one.row.label}", "blocked" if one.row.blocked_at else one.row.state, one.nickname, one.remark, bool(one.row.blocked_at) and one.row.state == "friend", labels=labels.get(who))
             for who, one in contacts(conn, scope).items() if one.name]
    items += [item(json.loads(row.payload_json)["address"], "waiting_for_user", None, None)
              for row in conn.execute(select(work.c.payload_json).filter_by(**scope, kind="proposal").where(work.c.due_at > mail._now().isoformat()))]
    items += [item(f"{each['name']}@{entry['avibe']}", "own", each["called"], each["remark"], display=each["display"], labels=each.get("labels"))
              for entry in mail_own.listed(conn, scope, {})[0] if entry["state"] == "friend" for each in entry["names"]]
    people = []
    if mail_names.outside_released(conn):
        shut = set(conn.scalars(select(work.c.slot).filter_by(**scope, kind="blocked")))
        for row in conn.execute(select(work.c.slot, work.c.payload_json).filter_by(**scope, kind=mail_people.KIND).order_by(work.c.created_at.desc(), work.c.id)):
            data = json.loads(row.payload_json)
            people.append(item(data["address"], "blocked" if mail_outside.person(row.slot) in shut else "friend", data.get("nickname"), data.get("remark"), display=data.get("name"), labels=labels.get(row.slot)))
    if words:
        there = lambda one: any(word in " ".join([*(one.get(key, "") for key in ("address", "called", "note", "display")), *one.get("labels", ())]).casefold() for word in words)  # noqa: E731
        items, people = list(filter(there, items)), list(filter(there, people))
    shown = dict(can_write=writes, items=sorted(items, key=lambda each: each["address"]))
    if words:
        shown["searched"] = True  # Whoever is not in it may stand in Contacts all the same.
    if people:
        shown["people"] = people[:PEOPLE_SHOWN]
        if (more := len(people) - PEOPLE_SHOWN) > 0:
            shown["people_more"] = more
        # Whom a mail reaches from here, for the example: not everybody has a mailbox, and not every Avibe sends ordinary mail.
        if writes and mail_sending.open_by_word(conn) and (to := next((one["address"] for one in shown["people"] if one["state"] != "blocked" and mail_names.sending_released(conn, one["address"])), None)):
            shown["people_example"] = to
    return shown


def found(conn, bot, words) -> dict | None:
    """His contacts that have one of the words in their address, his name for them, his note, his labels or their own name: for `vibe who --q`."""
    group: dict = {}
    describe(conn, {}, bot, group=group, words=words)
    friends = group.get("friends")
    return friends if friends and (friends["items"] or friends.get("people")) else None


def describe(conn, out, bot, *, own=False, group=None, words=()):
    if not offered(conn):
        return
    from vibe.mailboxes import availability

    try:
        config = V2Config.load(recover=False, persist_migrations=False)
        if availability(manager(), config):
            return
    except (OSError, ValueError, InstanceAuthorizationError):
        return
    if group is not None:
        group["friends"] = _contacts(conn, config, bot, words)
    from core.mail_exchange_work import registered

    label = mail.instance_label(config) + mail_names.address_suffix(conn)
    c = names.c
    query = select(c.name, c.writes_from).where(c.bot == bot, c.closed_at.is_(None), ~c.removed)
    query = query.add_columns(c.note) if own else query.where(c.writes_from)
    addresses = []
    for row in conn.execute(query.order_by(c.writes_from.desc(), c.name)).all() if registered(conn, config) and not mail_names.opening(conn, bot) else ():  # Else nobody reaches it yet.
        item = dict(address=f"{row.name}@{label}", writes_from=row.writes_from)
        if own and row.note:
            item["note"] = row.note
        addresses.append(item)
    if own or addresses:
        out["letters"] = dict(open=bool(addresses), addresses=addresses) if own else dict(addresses=addresses)


def parse(text: str, *, pattern=False):
    # An ordinary address may hold a slash of its own; ours never do.
    address, sep, suffix = text.lower().rpartition("/")
    if not sep or "@" not in address:
        address, sep, suffix = text.lower(), "", ""
    name, _, label = address.rpartition("@")
    label = label.removesuffix(mail._SUFFIX)
    if not text.isascii() or sep and not (suffix.isdigit() and len(suffix) <= 19 and 0 < int(suffix) < 2**63):
        raise mail.MailError("invalid_address")
    if "." in label:
        from core.mail_outside import domain_address

        if not domain_address(address) and not (pattern and name == "*" and not sep and domain_address(f"x@{label}")):
            raise mail.MailError("invalid_address")
        return name, label, int(suffix) if sep else None
    if not mail._LABEL.fullmatch(label):
        raise mail.MailError("invalid_address")
    if not (pattern and name == "*" and not sep):
        try:
            mail_names.check_name(name)
        except mail_names.Refused:
            raise mail.MailError("invalid_address") from None
    return name, label, int(suffix) if sep else None


def _source(bot, incoming, address=None, number=None, *, live=False):
    c = letters.c
    endpoint = c.from_addr if incoming else c.to_addr
    query = mail.numbered(bot, incoming, live=live).add_columns(numbers.c.number, endpoint.label("address"), c.date)
    if number:
        query = query.where(numbers.c.number == number)
    if address and "." in address.rpartition("@")[2]:
        endpoint = func.lower(endpoint)
        query = query.where(endpoint.endswith(address[1:]) if address.startswith("*") else endpoint == address)
    elif address:
        match = address + mail._SUFFIX
        query = query.where(endpoint.endswith(match[1:]) if address.startswith("*") else endpoint == match)
    return query


def parent(conn, bot, address, number):
    row = conn.execute(_source(bot, True, address, number).add_columns(letters.c.read_at)).first()
    if row is None:
        raise mail.MailError("wrong_answer", number=number)
    if not row.read_at:
        raise mail.MailError("unread_answer", number=number)
    return row.id


def _answered(incoming):
    reply, c = letters.alias(), letters.c
    answer = select(reply.c.id).where(reply.c.thread_id == c.thread_id, reply.c.in_reply_to == c.message_id,
                                      reply.c.peer_instance_id == c.peer_instance_id)
    if incoming:
        status = outbox.alias()
        answer = answer.join(status, status.c.row_id == reply.c.id).where(
            reply.c.route == "outgoing", reply.c.from_bot == c.to_bot,
            (status.c.state != "failed") | status.c.reason.in_(mail.UNCERTAIN))
    else:
        answer = answer.where(reply.c.route == "incoming", reply.c.to_bot == c.from_bot,
                              reply.c.quiet.is_(None) | reply.c.read_at.is_not(None))
    return answer.exists().label("answered")


_REFUSED = {"refused", "no_such_bot", "unreadable", "unverified_sender", "key_replaced", "mailbox_full", "rate_limited",
            "no_mailbox", "key_changed", "held", "blocked", "given_up", "withdrawn", "pairing_reset", "failed",
            # Ordinary mail.
            "not_out", "not_offered", "declined", "undecided", "contact_blocked", "day_full", "address_full", "stopped", "stopped_still", "label_changed",
            "file_changed", "file_is_ours", "takes_no_files", "files_full", "files_missing", "not_up", "not_yours", "kind_refused", "too_many_avibes", "too_large_there", "file_refused_there"} | mail.SENDING_NOTES - {"complained"}


def _state(row, now):
    if row.stranger and row.state == "accepted":
        return ("answered" if row.answered else "left"), None  # Nothing more is ever told.
    if row.state == "taken":
        return ("answered" if row.answered else "delivered"), None
    if row.state == "waiting" and row.attempted_at:
        return "not_certain", "unconfirmed"
    if row.state == "accepted" and row.accepted_at and row.accepted_at <= (now - timedelta(days=14)).isoformat():
        return "not_certain", "expired"
    if row.state in ("waiting", "asks") and row.reason in ("asks_stranger", "asks_automatic", "asks_complained"):
        return "waiting_for_your_user", row.reason
    if row.state == "accepted":
        return "on_its_way", None  # It lies at avibe.bot, and the other Avibe has not said that it is there.
    if row.state in ("waiting", "files"):
        return "waiting", None
    if row.state == "failed" and row.reason == "taken_back":
        return "withdrawn", None
    reason = mail.came_back(row.reason, row.why) if row.state == "failed" else "held" if row.state == "held" else "unknown"
    if reason == "complained":  # He has it, and did not want it.
        return "delivered", reason
    if reason == "address_changed":
        reason = "failed"
    if reason in _REFUSED:
        return "not_delivered", reason
    return "not_certain", reason if reason in mail.UNCERTAIN else "unknown"


def _newest(result, ranked):
    # Never displace a local message. Rank only the letter half, by priority
    # then by unique admission number, before merging in display order.
    if len(ranked) > 50:
        result["remaining"] += len(ranked) - 50
        result["letters_cut"] = True
        ranked = sorted(ranked, reverse=True)[:50]
    return [item for _, _, item in ranked]


def add_list(conn, bot, result, *, incoming, address, number, q, all_rows, now, owed):
    c, o = letters.c, outbox.c
    words = (q or "").casefold().split()
    history = all_rows or bool(words)
    query = _source(bot, incoming, address, number, live=not history)
    ranked = []
    if incoming and not history:
        # One name per friend before any friend's second name, strangers last. Resolve
        # the peer of the latest use, even if an address changed hands.
        groups = query.where(mail._unread()).with_only_columns(
            func.max(numbers.c.number).label("latest"), func.count().label("n"),
            func.min(c.date).label("since")).group_by(c.from_addr, c.stranger.is_(None)).subquery()
        seen = set()
        senders = query.join(groups, groups.c.latest == numbers.c.number).add_columns(
            c.peer_instance_id, c.stranger, groups.c.n, groups.c.since).order_by(numbers.c.number.desc())
        for row in conn.execute(senders):
            item = dict(address=row.address.removesuffix(mail._SUFFIX), count=row.n, since=row.since)
            if row.stranger:
                item["stranger"] = row.stranger
            who = row.peer_instance_id, bool(row.stranger)
            ranked.append(((not row.stranger, who not in seen), row.number, item))
            seen.add(who)
            result["unread"] += row.n
        result["senders"].extend(_newest(result, ranked))
        result["senders"].sort(key=lambda item: ("stranger" in item, item["since"]))
        return result
    if history:
        query = query.where(c.date >= (now - timedelta(days=30)).isoformat())
    unseen = set()
    if not incoming:
        pending = mail_failures.pending(conn, bot)
        unseen = set(pending)
        if not history:
            # Drive the lookup by the live states, recent endings and remaining notice debt.
            query = query.where(c.id.in_(text("""
                SELECT row_id FROM mail_outbox WHERE state IN ('waiting', 'asks', 'files') OR (state='accepted' AND accepted_at>:relay)
                UNION ALL SELECT row_id FROM mail_numbers WHERE ended_at>:week
                UNION ALL SELECT value FROM json_each(:unseen)
                UNION ALL SELECT id FROM mail_letters WHERE from_bot=:sender AND date>:week AND route='outgoing'
            """).bindparams(relay=(now - timedelta(days=21)).isoformat(), week=(now - timedelta(days=7)).isoformat(),
                            unseen=json.dumps(pending), sender=bot)), (o.state != "taken") | mail_enclosed.unfetched(c), o.reason.is_distinct_from("taken_back"))
    query = query.add_columns(_answered(incoming))
    if incoming:
        query = query.add_columns(c.read_at, c.quiet, c.stranger)
    else:
        query = query.add_columns(o.state, o.reason, o.attempted_at, o.accepted_at, o.queued_at, o.stranger, numbers.c.ended_at,
                                  select(mail_sending.c.reason).where(mail_sending.c.row_id == c.id).scalar_subquery().label("why"), mail_enclosed.told(c).label("told"))
    if words:
        query = query.add_columns(case((c.read_at.is_not(None), mail_enclosed.words(c))).label("body") if incoming else mail_enclosed.words(c).label("body"))
    debts = {}
    for row in conn.execute(query):
        reason = None
        if incoming:
            if words and not row.read_at:
                result["unsearched"] += int(not row.quiet)
                continue
            state = ("answered" if row.answered else "read" if row.read_at else
                     "unread" if not row.quiet else "blocked" if row.quiet == "blocked" else "junk")
        else:
            notice = row.id in unseen
            state, reason = _state(row, now)
            if not history and not notice and state not in ("waiting", "on_its_way") and reason != "unconfirmed":
                end = datetime.fromisoformat(row.ended_at or row.accepted_at or row.queued_at)
                if row.state == "accepted":
                    end += timedelta(days=14)
                if not reason or end <= now - timedelta(days=7):
                    continue
        if words and not any(word in row.body.casefold() for word in words):
            continue
        item = _item(row, state)
        if reason:
            item["reason"] = reason
        if not incoming and notice:
            debts[row.number] = (row.id, row.reason, row.ended_at, row.told)
        if row.stranger:
            item["stranger"] = row.stranger
        priority = (not row.quiet, not row.stranger) if incoming else not history and notice
        ranked.append((priority, row.number, item))
    page = _newest(result, ranked)
    result["items"].extend(page)
    shown = {i["number"]: i for i in page if i["state"] not in ("unread", "blocked", "junk")}
    owed.extend(debts[n] for n in shown if n in debts)
    if shown:
        bodies = select(numbers.c.number, c.id, c.body, c.enclosed).join_from(numbers, letters, c.id == numbers.c.row_id)
        if incoming:
            bodies = bodies.where(c.read_at.is_not(None))
        for n, uid, body, enclosed in conn.execute(bodies.where(numbers.c.number.in_(list(shown)))):
            if body := mail_enclosed.beginning(body, enclosed):
                shown[n]["text"] = next((line.strip()[:80] for line in body.splitlines() if line.strip()), "")
            if not incoming:
                shown[n].update(mail_comes_down.way(conn, uid))
            if enclosed and not incoming:  # How far its files are and what they wait for, or which of them nobody fetched.
                facts = json.loads(enclosed)
                shown[n].update(**(dict(unfetched=[facts["files"][at]["name"] for at in facts["unfetched"]]) if "unfetched" in facts else {}))
    return _ordered(result)


_FRESH = timedelta(hours=1)


def arrived(conn, bot, *, address, after, now):
    """Unread letters of the last hour, also what told nobody: a code taken for junk is the likeliest mistake.

    Never one of a sender he has blocked, or anybody could end a wait at will. Known people first, junk last."""
    c = letters.c
    query = _source(bot, True, address).add_columns(c.stranger, c.quiet).where(
        c.read_at.is_(None), c.quiet.is_(None) | c.quiet.not_in(("blocked", "virus")), c.date > (now - _FRESH).isoformat(),
        numbers.c.number > (after or 0))
    items = []
    rows = conn.execute(query.order_by(c.quiet.is_not(None), c.stranger.is_not(None), numbers.c.number.desc()).limit(11)).all()
    for row in rows[:10]:
        item = _item(row, "junk" if row.quiet else "unread")
        if row.stranger:
            item["stranger"] = row.stranger
        if row.quiet:
            item["junk"] = row.quiet
        items.append(item)
    return _ordered(dict(ok=True, items=items, more=len(rows) > 10))


def settle(engine, sid, bot, owed):
    # The list has already been read. Never queue behind a writer or acknowledge
    # new information that arrived after that snapshot.
    try:
        with mail.transaction(engine) as conn:
            if not try_reserve_write_lock(conn) or caller(conn, sid) != bot:
                return
            rows = conn.exec_driver_sql("""
                SELECT o.row_id FROM json_each(?) AS seen
                JOIN mail_outbox o ON o.row_id=json_extract(seen.value,'$[0]')
                JOIN mail_numbers n ON n.row_id=o.row_id JOIN (SELECT id, from_bot, route,
                    json_extract(CASE WHEN json_valid(enclosed) THEN enclosed END,'$.unfetched') AS told FROM mail_letters) l ON l.id=o.row_id
                WHERE l.from_bot=? AND l.route='outgoing' AND (o.state='failed' OR l.told IS NOT NULL)
                  AND o.reason IS json_extract(seen.value,'$[1]') AND n.ended_at IS json_extract(seen.value,'$[2]') AND l.told IS json_extract(seen.value,'$[3]')
            """, (json.dumps(owed), bot)).scalars().all()
            mail_failures.forget(conn, bot, rows, listed=True)
    except SQLAlchemyError:
        pass  # A missed acknowledgement costs one extra notice.


def _item(row, state):
    return dict(letter=True, number=row.number, address=row.address.removesuffix(mail._SUFFIX), at=row.date, state=state)


def _ordered(result):
    result["items"].sort(key=lambda item: (item["at"], item["number"]))
    return result


def add_read(conn, bot, result, *, address, number, now, budget, sid):
    c = letters.c
    query = _source(bot, True, address, number)
    if not number:
        query = query.where(mail._unread())
    items, changed = result["items"], []
    # The writer is reserved. Count by metadata, and fetch text only for the
    # prefix that fits the bytes and slots left by ordinary messages.
    total = conn.scalar(query.with_only_columns(func.count()))
    if not total:
        return dict(ok=False, code="not_to_you", number=number) if number else _ordered(result)
    selected = {}
    if len(items) < 100 and budget > 0:
        # A stranger's letters come by themselves, once nothing of anybody known is left.
        known = bool(items)
        page = query.add_columns(c.size_bytes, c.stranger).order_by(
            c.stranger.is_not(None), c.date, numbers.c.number).limit(100 - len(items))
        for row in conn.execute(page).all():
            if (items or selected) and row.size_bytes > budget or known and row.stranger:
                break
            known = known or not row.stranger
            selected[row.id] = _item(row, "read")
            if row.stranger:
                selected[row.id]["stranger"] = row.stranger
            budget -= row.size_bytes
    result["remaining"] += total - len(selected)
    if not selected:
        return _ordered(result)
    parent = letters.alias()
    answer = select(numbers.c.number).join_from(parent, numbers, parent.c.id == numbers.c.row_id).where(
        parent.c.message_id == c.in_reply_to, parent.c.peer_instance_id == c.peer_instance_id,
        parent.c.route == "outgoing", parent.c.from_bot == bot).scalar_subquery()
    contact = select(work.c.id).join(refs, (refs.c.backend_origin == work.c.backend_origin) & (
        refs.c.local_instance_id == work.c.local_instance_id)).where(
        c.outside.is_not(None), refs.c.row_id == c.id, work.c.kind == "outside", work.c.slot == func.lower(c.from_addr)).exists()
    wrote = select(known_to.c.who).join(refs, (refs.c.backend_origin == known_to.c.backend_origin) & (
        refs.c.local_instance_id == known_to.c.local_instance_id)).where(
        c.outside.is_not(None), refs.c.row_id == c.id, known_to.c.bot == bot, known_to.c.who == func.lower(c.from_addr)).exists()
    own = select(friends.c.entry_id).join(refs, (refs.c.backend_origin == friends.c.backend_origin) & (
        refs.c.local_instance_id == friends.c.local_instance_id)).where(
        refs.c.row_id == c.id, friends.c.instance_id == c.peer_instance_id, friends.c.added_by == mail_own.OWN).exists()
    bodies = select(c.id, c.body, c.subject, c.quiet, c.stranger, c.read_at, c.outside, c.enclosed, answer.label("answers"), contact.label("known"), wrote.label("wrote"), own.label("own")).where(
        c.id.in_(list(selected)))
    for row in conn.execute(bodies):
        item = selected[row.id]
        item["text"] = row.body
        if row.answers:
            item["answers"] = row.answers
        if row.subject:
            item["subject"] = row.subject
        if row.own:
            item["own"] = True
        if row.outside:
            _outside(conn, bot, row.id, item, dict(json.loads(row.outside), known=bool(row.known), wrote=bool(row.wrote)), row.quiet)
        else:
            seen = mail_comes_down.shown(conn, row.id, row.body, row.enclosed, row.stranger)
            item["text"] = seen.pop("text")
            if seen:
                item["enclosed"] = seen
            if row.quiet:
                item["blocked"] = True
        items.append(item)
        if not row.read_at:
            changed.append(row.id)
    if changed:
        conn.execute(letters.update().where(c.id.in_(changed)).values(read_at=now.isoformat(), read_by_session=sid))
        unread = mail.numbered(bot, True).where(mail._telling()).exists()
        conn.execute(runtime_records.delete().where(runtime_records.c.id == mail._notice_id(bot), ~unread))
    return _ordered(result)


def _outside(conn, bot, uid, item, facts, quiet):
    """Ordinary mail: what is proven, where its files lie, and as much of a long text as one reading shows."""
    shown = item["text"].encode()
    if facts["whole"] and len(shown) > mail_files.SHOWN:
        item["text"] = shown[:mail_files.SHOWN].decode(errors="ignore")
    else:
        facts["whole"] = None
    item["outside"] = {key: facts[key] for key in ("proof", "known", "wrote", "name", "cut", "files", "whole", "missing", "more")}
    if not quiet:
        from core.mail_sending import answer

        pairing, to = select(refs.c.backend_origin, refs.c.local_instance_id).where(refs.c.row_id == uid), select(letters.c.to_addr, letters.c.thread_id).where(letters.c.id == uid)
        if scope := conn.execute(pairing).first():
            name, thread = conn.execute(to).one()
            item["outside"]["answer"] = answer(conn, scope._asdict(), bot, item["address"], name.partition("@")[0], facts, thread)
    if later := mail_fetch.states(conn, uid, facts):
        item["outside"].update(later=later, until=facts["later"]["until"])
    if quiet:
        item["junk"] = quiet


def fetch(conn, bot, *, address, number, now):
    """The large files of one letter are brought here. Asked again, it says how far that is."""
    row = conn.execute(_source(bot, True, address, number).add_columns(letters.c.outside, letters.c.enclosed, letters.c.stranger)).first()
    if not row:
        return dict(ok=False, code="not_to_you", number=number)
    if mail_names.open_generation(conn) is None:
        return dict(ok=False, code="no_letters")
    if row.enclosed:
        facts = json.loads(row.enclosed)
        mail_comes_down.wanted(conn, row.id, [item["n"] for item in mail_comes_down.states(conn, row.id, facts, row.stranger)], now)
        later = mail_comes_down.states(conn, row.id, facts, row.stranger)
        return dict(ok=True, number=row.number, files=[dict(name=f["name"], size=f["size"], path=f["path"]) for f in facts["files"]],
                    later=later, until=facts["later"]["until"] if later else None)
    facts = json.loads(row.outside) if row.outside else {}
    if ns := [item["n"] for item in mail_fetch.states(conn, row.id, facts) if item["state"] == "waits"]:
        mail_fetch.want(conn, row.id, ns, now)
    later = mail_fetch.states(conn, row.id, facts)
    return dict(ok=True, number=row.number, files=[dict(name=f["name"], size=f["size"], path=f["path"]) for f in facts.get("files", ())],
                later=later, until=facts["later"]["until"] if later else None)


def withdraw(conn, bot, number, *, address=None):
    o = outbox.c
    owned = _source(bot, False, address=address, number=number)
    row = conn.execute(owned.add_columns(o.state, o.reason, o.attempted_at)).first()
    if not row:
        return None
    fields = dict(number=number, address=row.address.removesuffix(mail._SUFFIX), letter=True)
    if row.reason == "taken_back":
        return dict(ok=True, already=True, **fields)
    if row.state in ("waiting", "asks", "files") and row.attempted_at is None:
        changed = conn.execute(outbox.update().where(o.row_id.in_(owned.with_only_columns(letters.c.id)),
                               o.state == row.state, o.attempted_at.is_(None)).values(
            state="failed", reason="taken_back", sealed=None, sealed_at=None, sealed_for=None))
        if changed.rowcount != 1:
            raise RuntimeError("mailbox_changed")
        conn.execution_options(mail_friends_changed=True)
        conn.execute(letters.update().where(letters.c.id == row.id).values(body="", subject="", size_bytes=0))
        from core.mail_sending import forget_page

        forget_page(conn, row.id)
        # Only where a card stands in the chat: it is put there a moment after the mail is written, and not any more once this is done.
        carded = conn.scalar(select(messages.c.id).where(
            messages.c.platform == "avibe", messages.c.scope_id.is_(None), messages.c.native_message_id == f"mail-send:{row.id}").limit(1))
        return dict(ok=True, already=False, **fields, **(dict(card=True) if carded else {}))
    code = {"taken": "already_read", "accepted": "left"}.get(row.state, "not_delivered")
    if row.reason in mail.UNCERTAIN or row.state == "waiting":
        code = "may_have_left"
    return dict(ok=False, code=code, **fields)
