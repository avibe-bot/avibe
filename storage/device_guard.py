"""「New devices need my confirmation」: a device not confirmed yet gets a page and nothing else (docs/plans/new-device-sign-in.md).

A waiting device holds no session. A yes marks its browser as known, and it then signs in once more by itself through
the one ordinary door. While the switch is on, a session counts only with a confirmed device (``holds``), whoever wrote
it: that is asked where every request, stream and socket asks whether a session is over.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any, Mapping

from sqlalchemy import exists, func, literal, or_, select
from sqlalchemy.dialects.sqlite import insert

from storage import device_activity, known_devices
from storage.known_devices import EXTENSION, GONE, SEEN, Origin
from storage.models import remote_device_passkeys as passkeys
from storage.models import remote_device_push_links as push_links
from storage.models import remote_device_sessions as sessions
from storage.models import remote_known_devices as known
from storage.models import remote_new_device_mails as mails
from storage.models import state_meta
from storage.models import web_push_subscriptions as push

KNOWN, WAITING, REFUSED = "known", "waiting", "refused"
WAIT_SECONDS = 86400
YES_SECONDS = 3600  # A yes that nobody used by then is none.
RING_SECONDS = 600  # Between two notices about one account's devices. Later, never left out; the card and the list have each one at once.
MAX_WAITING = 10  # Of one account: nobody who was invited fills the owner's list.
_KEY = "remote_access.new_device_guard.v1"  # There: on. Its value only says who the owner was.
_RUNG = "remote_access.new_device_rung.v1."  # And an account: when its last notice went out.


class TooManyWaiting(Exception):
    """More strangers than anybody could look through already wait."""


def is_on(conn) -> bool:
    return conn.scalar(select(state_meta.c.key).where(state_meta.c.key == _KEY)) is not None


def owner_of(conn) -> str | None:
    """The owner's account when the switch was turned on. avibe.bot may name another later; that one is not believed here."""
    try:
        value = json.loads(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _KEY)) or "{}")
        return value.get("owner") or None
    except (ValueError, AttributeError):
        return None


def counts_on(conn, browser: str, road: str | None) -> bool:
    """Whether the number a browser shows is its own on this road. Where an entry with a road of its own carries the
    number, it is that device's only there: by any other way it says nothing, and whoever shows it is a new device.
    With the switch off no road is asked for, as in ``holds``."""
    return not is_on(conn) or set(conn.scalars(select(known.c.road).where(known.c.browser == browser, known.c.road.is_not(None)))) <= {road}


def on_another_road(conn, session_id: str, road: str | None) -> bool:
    """Whether this session is one that ``holds`` refuses here for its road alone. Then whoever shows it ends nothing
    with it either: what the device has stays as it is."""
    if not is_on(conn):
        return False
    roads = set(conn.scalars(select(known.c.road).where(known.c.session_id == session_id, known.c.road.is_not(None))))
    return bool(roads) and road not in roads


def holds(conn, session_id: str, road: str | None) -> bool:
    """Whether this session may be used as far as the switch goes: it is off, or the device is confirmed.

    ``road``: the transport key the request came by, None by any other way. A device that has a road of its own is
    confirmed only there: the same entry says both. Nothing is written here, whatever the answer.
    Every request asks this. By the session alone: with the standing beside it SQLite walks all confirmed devices instead."""
    if not is_on(conn):
        return True
    rows = conn.execute(select(known.c.standing, known.c.road).where(known.c.session_id == session_id)).all()
    return any(standing == KNOWN and own in (None, road) for standing, own in rows)


def reaches():
    """The same for what goes out by itself, a notice or a card on the lock screen: it needs no session, so it asks here."""
    link = push_links.alias()
    return or_(
        ~exists().where(state_meta.c.key == _KEY), ~push.c.user_key.startswith("remote:"),
        exists().where(link.c.subscription_id == push.c.id, push.c.user_key == literal("remote:") + link.c.subject,
                       push.c.device_id.is_not_distinct_from(link.c.push_id), known.c.binding == link.c.binding,
                       known.c.subject == link.c.subject, known.c.device_id == link.c.device_id, known.c.standing == KNOWN).correlate(push))


def is_named(row, named: Mapping[str, Any] | None) -> bool:
    """Whether this account is the one avibe.bot last named as this Avibe's owner."""
    if not named:
        return False
    if named["owner_subject"]:
        return row["subject"] == named["owner_subject"]
    return bool(named["owner"]) and (row["email"] or "").casefold() == named["owner"].casefold()


def _only_his(conn, owner: str | None) -> None:
    """A passkey goes with the owner it was made for: named another one, it lets nobody in for him. Nor does what was asked under the one before."""
    from storage import device_passkeys

    device_passkeys.drop_questions(conn)
    if owner:
        conn.execute(passkeys.delete().where(passkeys.c.subject != owner))


def unpin(conn) -> None:
    """The pairing ended, and with it who the owner was. The switch stays on."""
    conn.execute(state_meta.update().where(state_meta.c.key == _KEY).values(value_json="{}"))


def turn_on(conn, *, binding: str, owner: str | None, actor: str, actor_subject: str | None, now: int) -> int:
    """Whoever is signed in at this moment is known from now on, and nobody else. Returns how many devices that are."""
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    live = conn.execute(select(sessions).where(
        sessions.c.binding == binding, sessions.c.cookie_exp > now, sessions.c.expires_at > now,
        ~exists().where(state_meta.c.key == literal(REVOKED_BROWSER_SESSION_KEY_PREFIX) + sessions.c.session_id))).mappings().all()
    if is_on(conn):
        return len({row["device_id"] for row in live})
    conn.execute(insert(state_meta).values(key=_KEY, value_json=json.dumps({"owner": owner}), updated_at=str(now)))
    _only_his(conn, owner)
    conn.execute(known.update().where(known.c.binding == binding, known.c.standing == KNOWN).values(standing=SEEN))
    yes = dict(standing=KNOWN, yes_by="guardOn", yes_device=None, yes_at=now, waits_until=None)
    for row in live:
        if conn.execute(known.update().where(known.c.session_id == row["session_id"]).values(**yes)).rowcount:
            continue
        # Signed in before devices were remembered and not seen since: its browser is asked for its cookie when it comes.
        conn.execute(known.insert().values(
            key=secrets.token_hex(16), binding=binding, recorded=0, first_at=row["signed_in_at"], last_seen=now, browser=None,
            **{name: row[name] for name in ("subject", "email", "session_id", "device_id", "kind", "display_name")}, **yes))
    links = _confirm_links(conn, binding, now, yes)
    device_activity.record(conn, kind="guardOn", binding=binding, subject=None, device="host", now=now, actor=actor, actor_subject=actor_subject)
    return len({row["device_id"] for row in live}) + links


def turn_off(conn, *, binding: str, actor: str, actor_subject: str | None, now: int) -> list:
    """Whoever waits is not let in by this: their request ends, and they sign in like anybody else.

    Returns what is left to clear in Health after the commit (``device_health_registry.finish_pending``)."""
    from storage import device_registry

    if not conn.execute(state_meta.delete().where(state_meta.c.key == _KEY)).rowcount:
        return []
    conn.execute(state_meta.delete().where(state_meta.c.key >= _RUNG, state_meta.c.key < _RUNG + "g"))
    for row in conn.execute(select(known).where(known.c.binding == binding, known.c.standing == WAITING, known.c.kind == EXTENSION)).mappings().all():
        known_devices.end_link(conn, row, now)
    waiting = select(known.c.key).where(known.c.binding == binding, known.c.standing == WAITING)
    conn.execute(mails.delete().where(mails.c.device_key.in_(waiting)))
    conn.execute(known.update().where(known.c.binding == binding, known.c.standing == WAITING).values(waits_until=now))
    # Nor who signed in under an older version, which does not know the switch. That session has not held here; signed out like
    # any other, it takes along what needs no session, its notices first.
    confirmed = exists().where(known.c.session_id == sessions.c.session_id, known.c.standing == KNOWN)
    pending = []
    for each in conn.execute(select(sessions.c.session_id, sessions.c.expires_at).where(
            sessions.c.binding == binding, sessions.c.cookie_exp > now, sessions.c.expires_at > now, ~confirmed)).all():
        pending += device_registry.revoke_sid(conn, each.session_id, each.expires_at, now, binding=binding)
    device_activity.record(conn, kind="guardOff", binding=binding, subject=None, device="host", now=now, actor=actor, actor_subject=actor_subject)
    return pending


def admits(conn, *, binding: str, subject: str, browser: str | None, replaces: str | None, now: int, road: str | None) -> bool:
    """Whether this browser is confirmed for this account, asked under the write lock of the sign-in.

    ``road`` as for ``holds``: an entry with a road of its own lets its device in only where the sign-in came by it."""
    mine = (known.c.binding == binding, known.c.subject == subject, known.c.standing == KNOWN,
            known.c.road.is_(None) | (known.c.road == road))
    rows = [select(known).where(*mine, known.c.session_id == replaces)] if replaces else []
    if browser:
        rows.append(select(known).where(*mine, known.c.browser == browser, known.c.waits_until.is_(None) | (known.c.waits_until > now)))
    return any(row is not None and known_devices.still_known(conn, row, now) for row in (conn.execute(each).mappings().first() for each in rows))


def _rung(subject: str) -> str:
    return _RUNG + hashlib.sha256(subject.encode()).hexdigest()[:32]


def rings_at(conn, subject: str, now: int) -> int:
    """When the next notice about a waiting device of this account may go out."""
    last = int(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _rung(subject))) or 0)
    return last + RING_SECONDS if last <= now else now  # The clock was set back: that one says nothing.


def rang(conn, subject: str, now: int) -> None:
    """A notice about a waiting device of this account goes out now: whoever comes again and again rings once in a while only."""
    conn.execute(insert(state_meta).values(key=_rung(subject), value_json=str(now), updated_at=str(now))
                 .on_conflict_do_update(index_elements=["key"], set_=dict(value_json=str(now), updated_at=str(now))))


def knock(conn, *, binding: str, identity: Mapping[str, Any], browser: str, device: Mapping[str, Any], origin: Origin,
          epoch: str | None, now: int, road: str | None) -> bool:
    """A device that is not confirmed signed in: it waits, once, however often it tries meanwhile. True: it asks for the first time.

    It waits under a number of its own. What it writes and drops is filed under the number, so one that an entry with
    another road carries is refused here: the sign-in gives such a comer a fresh number before it asks."""
    subject = identity["sub"]
    if not counts_on(conn, browser, road):
        raise LookupError("this number is another device's on this road")
    row = conn.execute(select(known).where(known.c.binding == binding, known.c.subject == subject, known.c.browser == browser)).mappings().first()
    if row and row["standing"] == WAITING and row["waits_until"] > now:
        conn.execute(known.update().where(known.c.key == row["key"]).values(last_seen=now))  # What its page is about from now on.
        return False
    waiting = conn.scalar(select(func.count()).select_from(known).where(
        known.c.binding == binding, known.c.standing == WAITING, known.c.waits_until > now, known.c.subject == subject))
    if waiting >= MAX_WAITING:
        raise TooManyWaiting
    if row:
        known_devices.drop(conn, row["key"])
    key, token = secrets.token_hex(16), secrets.token_urlsafe(32)
    listed = device["device_id"] if device["kind"] == EXTENSION else "new." + key
    conn.execute(known.insert().values(
        key=key, binding=binding, subject=subject, email=identity["email"], browser=browser, session_id=None, device_id=listed,
        kind=device["kind"], display_name=device["display_name"], standing=WAITING, recorded=1, first_at=now, last_seen=now,
        **origin._asdict(), link_hash=known_devices.link_hash(token), link_until=now + known_devices.LINK_SECONDS, waits_until=now + WAIT_SECONDS))
    if epoch:
        known_devices.owe(conn, device_key=key, epoch=epoch, kind="asks", token=token, now=now)
    device_activity.record(conn, kind="asked", binding=binding, subject=subject, device=listed, now=now,
                           name=device["display_name"], origin=origin)
    return True


# ── A browser extension: its link stands where another device has its cookie, and it never has a session ──


def _of_link(link_epoch: str) -> str:
    return hashlib.sha256(b"browser-link:v1:" + link_epoch.encode()).hexdigest()


def link_admits(conn, *, binding: str, subject: str, link_epoch: str, now: int) -> bool:
    """``holds`` for a link: the switch is off, or this extension is confirmed."""
    # An extension's link has no session and no road: its entry is another kind.
    return not is_on(conn) or admits(conn, binding=binding, subject=subject, browser=_of_link(link_epoch), replaces=None, now=now, road=None)


def link_comes(conn, *, binding: str, identity: Mapping[str, Any], device_id: str, name: str, link_epoch: str, epoch: str, now: int) -> str:
    """An extension whose account avibe.bot has just confirmed: ``in``, ``asks`` the first time, ``waits`` from then on, or ``over`` after a no, a day without an
    answer, or where too many wait: linked again by a person, it may ask again.

    With the switch off its first coming is written down and told, as for any other new device."""
    browser, subject = _of_link(link_epoch), identity["sub"]
    row = conn.execute(select(known).where(known.c.binding == binding, known.c.subject == subject, known.c.browser == browser)).mappings().first()
    came = dict(device_id=device_id, email=identity["email"], last_seen=now, waits_until=None)
    device = {"kind": EXTENSION, "display_name": name, "device_id": device_id}
    if row is not None and (row["standing"] in (REFUSED, GONE) or row["standing"] == WAITING and row["waits_until"] <= now):
        return "over"
    if not is_on(conn):
        if row is None:
            known_devices.arrive_link(conn, binding=binding, identity=identity, browser=browser, device=device, epoch=epoch, now=now)
        else:
            conn.execute(known.update().where(known.c.key == row["key"]).values(
                **came, standing=row["standing"] if row["standing"] == KNOWN else SEEN))
        return "in"
    if link_admits(conn, binding=binding, subject=subject, link_epoch=link_epoch, now=now):
        conn.execute(known.update().where(known.c.key == row["key"]).values(**came))
        return "in"
    try:
        asks = knock(conn, binding=binding, identity=identity, browser=browser, device=device, origin=Origin(None, None, None), epoch=epoch, now=now, road=None)
    except TooManyWaiting:
        return "over"
    return "asks" if asks else "waits"


def _confirm_links(conn, binding: str, now: int, yes: Mapping[str, Any]) -> int:
    """The switch goes on: an extension that has been in, and still can come, is known from now on. One that never came is asked."""
    from storage import device_channel_registry as channel

    links = channel.read_links(conn, (channel.links.c.binding == binding) & channel.links.c.credential_hash.is_not(None), now)
    return sum(conn.execute(known.update().where(
        known.c.binding == binding, known.c.subject == link["subject"], known.c.browser == _of_link(link["epoch"]), known.c.kind == EXTENSION,
        known.c.standing == SEEN, known.c.waits_until.is_(None)).values(**yes)).rowcount for link in links if link["link_state"] == "usable")


def waiting(conn, binding: str, subject: str | None, now: int) -> list[dict[str, Any]]:
    """Who waits, the first first. ``subject``: only this account's own."""
    query = select(known).where(known.c.binding == binding, known.c.standing == WAITING, known.c.waits_until > now)
    if subject is not None:
        query = query.where(known.c.subject == subject)
    return [dict(row) for row in conn.execute(query.order_by(known.c.waits_until)).mappings()]


def by_key(conn, binding: str, key: str):
    return conn.execute(select(known).where(known.c.key == key, known.c.binding == binding)).mappings().first()


def answer(conn, *, binding: str, key: str, yes: bool, by: str, device: str | None, actor: str, actor_subject: str | None, now: int,
           named: Mapping[str, Any] | None = None) -> str:
    """One waiting device, one decision, taken under the write lock.

    A no wins: it stands against a later yes, and against an earlier one it answers ``end``, for the caller to sign the
    device out. Returns ``yes``, ``no``, ``end``, ``expired`` or ``gone``.

    ``named``: at the computer only, whom avibe.bot last named as the owner. While nobody is pinned, a yes there pins the
    account it was given to, if that is the one. No other account, and never by a no.
    """
    row = by_key(conn, binding, key)
    if row is None or row["standing"] in (GONE, SEEN):
        return "gone"
    if row["standing"] == REFUSED:
        return "no"
    if row["standing"] == KNOWN:
        if yes:
            return "yes"
        from storage import device_passkeys

        device_passkeys.stop(conn, row, now)  # In this write: by the next one it may have signed out by itself.
        if row["session_id"]:
            return "end"
    elif row["waits_until"] <= now:
        return "expired"
    values = dict(standing=KNOWN, yes_by=by, yes_device=device, yes_at=now, waits_until=now + YES_SECONDS) if yes else dict(standing=REFUSED)
    conn.execute(known.update().where(known.c.key == key).values(**values))
    owed = mails.c.device_key == key
    if yes and by == "passkey":
        # None of his devices said this yes: what has not gone out by now says that the device is in, and is not put off.
        conn.execute(mails.update().where(owed).values(kind="signed_in", next_at=now, rung=0))
    else:
        conn.execute(mails.delete().where(owed))
    if not yes:
        known_devices.end_link(conn, row, now)
    device_activity.record(conn, kind="letIn" if yes else "keptOut", binding=binding, subject=row["subject"], device=row["device_id"], now=now,
                           actor=actor, actor_subject=actor_subject, name=row["display_name"])
    if yes and is_named(row, named) and owner_of(conn) is None:
        conn.execute(state_meta.update().where(state_meta.c.key == _KEY).values(value_json=json.dumps({"owner": row["subject"]}), updated_at=str(now)))
        _only_his(conn, row["subject"])
    return "yes" if yes else "no"


# ── The waiting device itself, known by its cookie alone ─────────────────────────────────────────────


def of_browser(conn, binding: str, browser: str):
    """What this browser asked for last. The cookie is the proof; an account's name is never asked for.

    A request before a device that is in: one browser may be in for one account and ask for another."""
    return conn.execute(select(known).where(known.c.browser == browser, known.c.binding == binding)
                        .order_by(known.c.waits_until.is_(None), known.c.last_seen.desc(), known.c.first_at.desc()).limit(1)).mappings().first()


def state_of(row, now: int) -> str:
    if row is None or row["standing"] in (GONE, SEEN):
        return "none"
    if row["standing"] == WAITING:
        return "waiting" if row["waits_until"] > now else "expired"
    return "refused" if row["standing"] == REFUSED else "in"


def account_of(conn, binding: str, email: str, now: int) -> str | None:
    """The account that is signed in here with this address, where it is one."""
    found = set(conn.scalars(select(sessions.c.subject).where(
        sessions.c.binding == binding, func.lower(sessions.c.email) == email, sessions.c.cookie_exp > now, sessions.c.expires_at > now)))
    return found.pop() if email and len(found) == 1 else None


def of_another(conn, subject: str) -> bool:
    """An account that is not the owner's, as far as he was named here."""
    owner = owner_of(conn)
    return owner is not None and subject != owner


def somebody_answers(conn, binding: str, subject: str, now: int) -> bool:
    """Whether this account has a confirmed device of its own that could say yes. That there is one, not which."""
    return conn.scalar(select(known.c.key).select_from(known.join(sessions, sessions.c.session_id == known.c.session_id)).where(
        known.c.binding == binding, known.c.standing == KNOWN, known.c.subject == subject,
        sessions.c.cookie_exp > now, sessions.c.expires_at > now).limit(1)) is not None


def leave(conn, binding: str, browser: str, road: str | None) -> None:
    """The waiting device gives up, also where somebody has just said yes to it and it has not come in."""
    row = of_browser(conn, binding, browser)
    if row and counts_on(conn, browser, road) and (row["standing"] in (WAITING, REFUSED) or row["standing"] == KNOWN and row["waits_until"] is not None):
        known_devices.drop(conn, row["key"])
