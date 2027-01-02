"""The devices that signed in here, remembered beyond their sessions (docs/plans/new-device-sign-in.md).

A device is one browser, or one app, of one account. This instance gives each a private cookie before its sign-in
and keeps only a hash of it: nothing avibe.bot says makes a device known. Every write runs in the transaction of the
sign-in or sign-out it belongs to, so a session never exists without its device.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any, Mapping, NamedTuple

from sqlalchemy import and_, exists, literal, or_, select
from sqlalchemy.dialects.sqlite import insert

from storage.models import remote_device_sessions as sessions
from storage.models import remote_known_devices as known
from storage.models import remote_new_device_mails as mails
from storage.models import state_meta

REMEMBERED_SECONDS = 400 * 86400  # As long as a browser keeps a cookie at most.
LINK_SECONDS = 7 * 86400
_MOVES_SECONDS = 3600  # The pass is good for ten minutes, and the sign-in at avibe.bot takes its time.
SEEN, GONE = "seen", "gone"  # And, for the switch: storage/device_guard.py.
EXTENSION = "browser_extension"
CAME_IN = (SEEN, "known")
_TOUCH_SECONDS = 3600
_BEFORE_MARKS = "remote_access.device_numbers_before_marks.v1"
_SAYS_WHO_SECONDS = 25  # Measured 2026-12-31: 29 of 30 Desktop sign-ins named themselves within 11 seconds, the slowest in 23.


class Origin(NamedTuple):
    """From where a sign-in came, as this instance itself knows it. ``via``: ``tunnel`` (Cloudflare says so), ``direct``, or None."""

    ip: str | None = None
    country: str | None = None
    via: str | None = None


def browser_hash(token: str) -> str:
    return hashlib.sha256(b"known-device:v1:" + token.encode()).hexdigest()


def link_hash(token: str) -> str:
    return hashlib.sha256(b"new-device-link:v1:" + token.encode()).hexdigest()


def _owed(conn, device_key: str) -> None:
    conn.execute(mails.delete().where(mails.c.device_key == device_key))


def owe(conn, *, device_key: str, epoch: str, kind: str, token: str, now: int, wait: int = 0) -> None:
    conn.execute(mails.insert().values(id=secrets.token_urlsafe(32), device_key=device_key, epoch=epoch, kind=kind, token=token,
                                       rung=0, attempts=0, created_at=now, next_at=now + wait))


def drop(conn, key: str) -> None:
    _owed(conn, key)
    conn.execute(known.delete().where(known.c.key == key))


def counts_on(conn, browser: str, road: str | None) -> bool:
    """Whether the number a browser shows is its own on this road. Where an entry with a road of its own carries the
    number, it is that device's only there: by any other way it says nothing, and whoever shows it is a new device."""
    return set(conn.scalars(select(known.c.road).where(known.c.browser == browser, known.c.road.is_not(None)))) <= {road}


def held_by(conn, binding: str, subject: str, browser: str) -> str | None:
    """The session this browser holds as far as we know. It has room for one: the next sign-in takes it over."""
    return conn.scalar(select(known.c.session_id).where(known.c.binding == binding, known.c.subject == subject, known.c.browser == browser))


def before_marks(engine) -> list[str]:
    """Which numbers stood here when this Avibe began to mark those it gives: written down once, before the first without a mark is entered since,
    and never added to. A Desktop app's are left out: it makes them itself, and what an entry calls itself can change later."""
    kept = select(state_meta.c.value_json).where(state_meta.c.key == _BEFORE_MARKS)
    with engine.connect() as conn:
        value = conn.scalar(kept)
    if value is None:
        with engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            stood = conn.scalars(select(known.c.browser).where(known.c.browser.is_not(None), known.c.kind != "desktop_app").distinct()).all()
            conn.execute(insert(state_meta).values(key=_BEFORE_MARKS, value_json=json.dumps(sorted(stood)), updated_at=str(int(time.time())))
                         .on_conflict_do_nothing())
            value = conn.scalar(kept)
    return json.loads(value)


def still_known(conn, row, now: int) -> bool:
    """Seen within the time, and not signed out by a version that knows nothing of this table: that leaves only its tombstone."""
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    if row["standing"] not in CAME_IN or row["last_seen"] <= now - REMEMBERED_SECONDS or (row["waits_until"] or now + 1) <= now:
        return False
    return not row["session_id"] or not conn.scalar(select(exists().where(
        state_meta.c.key == literal(REVOKED_BROWSER_SESSION_KEY_PREFIX) + row["session_id"])))


def _had_desktop(conn, binding: str, subject: str, key: str, session_id: str) -> bool:
    """Whether this account had a Desktop app here before. Anybody can call himself one, and gets no time by that alone."""
    return bool(conn.scalar(select(exists().where(
        known.c.binding == binding, known.c.subject == subject, known.c.kind == "desktop_app", known.c.standing.in_(CAME_IN), known.c.key != key)))
        or conn.scalar(select(exists().where(
            sessions.c.binding == binding, sessions.c.subject == subject, sessions.c.kind == "desktop_app", sessions.c.session_id != session_id))))


def arrive(conn, *, binding: str, identity: Mapping[str, Any], browser: str, device: Mapping[str, Any], origin: Origin,
           epoch: str | None, now: int, replaces: str | None = None) -> bool:
    """A sign-in of this browser, in the transaction that records its session. True: the first one of this device.

    ``replaces``: the live session this browser proved it held until now. Whoever held one was here before.
    """
    sid, subject = identity["browser_session_id"], identity["sub"]
    current = dict(session_id=sid, device_id=device["device_id"], kind=device["kind"], display_name=device["display_name"],
                   email=identity["email"], last_seen=now, waits_until=None)
    mine = (known.c.binding == binding, known.c.subject == subject)
    row = conn.execute(select(known).where(*mine, known.c.browser == browser)).mappings().first()
    if row and still_known(conn, row, now):
        conn.execute(known.update().where(known.c.key == row["key"]).values(**current))
        return False
    if row:
        drop(conn, row["key"])
    if replaces:
        # The browser lost its private cookie, or had none yet: the session it still held says who it is.
        if conn.execute(known.update().where(*mine, known.c.session_id == replaces, known.c.standing != GONE)
                        .values(**current, browser=browser)).rowcount:
            return False
    key = secrets.token_hex(16)
    values = dict(key=key, binding=binding, subject=subject, browser=browser, standing=SEEN, first_at=now, **current)
    if replaces:
        conn.execute(known.insert().values(**values, recorded=0))
        return False
    token = secrets.token_urlsafe(32)
    conn.execute(known.insert().values(**values, recorded=1, **origin._asdict(), link_hash=link_hash(token), link_until=now + LINK_SECONDS))
    if epoch:
        # A Desktop app that kept no cookie says in a moment which device it is (`continues`).
        wait = _SAYS_WHO_SECONDS if device["kind"] == "desktop_app" and _had_desktop(conn, binding, subject, key, sid) else 0
        owe(conn, device_key=key, epoch=epoch, kind="signed_in", token=token, now=now, wait=wait)
    return True


def arrive_link(conn, *, binding: str, identity: Mapping[str, Any], browser: str, device: Mapping[str, Any], epoch: str, now: int) -> None:
    """The first coming of a device that has a link of its own instead of a session. Where it came from is not known here."""
    from storage import device_activity

    key, token = secrets.token_hex(16), secrets.token_urlsafe(32)
    conn.execute(known.insert().values(
        key=key, binding=binding, subject=identity["sub"], email=identity["email"], browser=browser, session_id=None, device_id=device["device_id"],
        kind=device["kind"], display_name=device["display_name"], standing=SEEN, recorded=1, first_at=now, last_seen=now,
        link_hash=link_hash(token), link_until=now + LINK_SECONDS))
    owe(conn, device_key=key, epoch=epoch, kind="signed_in", token=token, now=now)
    device_activity.record(conn, kind="firstSignedIn", binding=binding, subject=identity["sub"], device=device["device_id"], now=now, name=device["display_name"])


def end_link(conn, row: Mapping[str, Any], now: int) -> None:
    """An extension asks again by itself for as long as its link lives, so the link ends in the write that ends its device."""
    if row["kind"] == EXTENSION:
        from storage import device_channel_registry as channel

        links = channel.links
        channel.revoke(conn, and_(links.c.binding == row["binding"], links.c.subject == row["subject"], links.c.device_id == row["device_id"]), now)


def tell_ended(conn, row: Mapping[str, Any], *, now: int, actor: str, actor_subject: str | None) -> None:
    """The activity's line about an extension that was signed out, or refused while it waited."""
    from storage import device_activity

    device_activity.record(conn, kind="keptOut" if row["standing"] == "waiting" else "signedOut", binding=row["binding"], subject=row["subject"],
                           device=row["device_id"], now=now, actor=actor, actor_subject=actor_subject, name=row["display_name"])


def recorded(conn, session_id: str) -> bool:
    """Whether the browser of this session is known by its cookie."""
    return conn.scalar(select(known.c.key).where(known.c.session_id == session_id, known.c.browser.is_not(None)).limit(1)) is not None


def take_over(conn, *, binding: str, subject: str, session_id: str, browser: str, now: int, road: str | None) -> None:
    """A device that was signed in before devices were remembered. Nobody is told about it, and it gets no first coming."""
    row = conn.execute(select(sessions).where(sessions.c.session_id == session_id, sessions.c.binding == binding,
                                              sessions.c.subject == subject, sessions.c.expires_at > now)).mappings().first()
    if row is None or recorded(conn, session_id) or not counts_on(conn, browser, road):
        return
    current = {name: row[name] for name in ("session_id", "device_id", "kind", "display_name", "email")}
    # The switch wrote this device down by its session alone: now its browser is there.
    unnamed = conn.scalar(select(known.c.key).where(known.c.session_id == session_id))
    held = conn.execute(select(known.c.key, known.c.standing).where(known.c.binding == binding, known.c.subject == subject,
                                                                    known.c.browser == browser)).first()
    if unnamed:
        if held:
            drop(conn, held.key)
        conn.execute(known.update().where(known.c.key == unnamed).values(browser=browser, last_seen=now))
        return
    if held:
        # One the owner signed out stays gone, whatever session an older version gave it since.
        if held.standing in CAME_IN:
            conn.execute(known.update().where(known.c.key == held.key).values(**current, last_seen=now, waits_until=None))
        return
    conn.execute(known.insert().values(key=secrets.token_hex(16), binding=binding, subject=subject, browser=browser, standing=SEEN,
                                       recorded=0, first_at=row["signed_in_at"], last_seen=now, **current))


def of_session(conn, session_id: str):
    """``(key, browser)`` of the device that holds this session: what a pass to a new address is made for."""
    row = conn.execute(select(known.c.key, known.c.browser).where(known.c.session_id == session_id, known.c.browser.is_not(None))).first()
    return tuple(row) if row else None


def move(conn, *, binding: str, key: str, from_browser: str, to_browser: str, now: int, road: str | None) -> bool:
    """The same device under another cookie, once: the pass names the cookie it leaves, and that one is gone afterwards.

    A device with a road of its own is moved only by a request that came there, and takes no such device's cookie."""
    row = conn.execute(select(known).where(known.c.key == key, known.c.binding == binding)).mappings().first()
    if row is None or row["browser"] != from_browser or not still_known(conn, {**row, "session_id": None}, now):
        return False
    if row["road"] not in (None, road) or not counts_on(conn, to_browser, road):
        return False
    other = conn.execute(select(known.c.key, known.c.session_id, known.c.road).where(
        known.c.binding == binding, known.c.subject == row["subject"], known.c.browser == to_browser, known.c.key != key)).first()
    if other:
        from storage.device_guard import holds

        # Asked of the entry, not of a request: whether it is signed in where it counts, on its own road.
        if conn.scalar(select(sessions.c.session_id).where(
                sessions.c.session_id == other.session_id, sessions.c.cookie_exp > now, sessions.c.expires_at > now)) and holds(conn, other.session_id, other.road):
            return False  # It is signed in there already, as a device of its own.
        drop(conn, other.key)
    conn.execute(known.update().where(known.c.key == key).values(browser=to_browser, last_seen=now))
    return True


def touch(conn, session_id: str, now: int) -> None:
    conn.execute(known.update().where(known.c.session_id == session_id, known.c.last_seen < now - _TOUCH_SECONDS).values(last_seen=now))


def renamed(conn, session_id: str, **values) -> None:
    """The list files this session's device under another id, or by the name the app gives itself."""
    conn.execute(known.update().where(known.c.session_id == session_id).values(**values))


def continues(conn, session_id: str, now: int) -> list[Mapping[str, Any]] | None:
    """The Desktop app up to 3.3.0 kept no cookie between its runs, so every run came as a new device.

    Right after the sign-in it says by its installation which device it is. Only that app and this instance know the
    installation; the list shows a hash of it. What was written down about the device then goes on here, once: nobody is told again.
    Returns the sessions of its earlier runs, which nobody holds any more, for the caller to end; None: it is a new device.
    """
    row = conn.execute(select(known).where(known.c.session_id == session_id)).mappings().first()
    if row is None or row["kind"] != "desktop_app" or not row["recorded"]:
        return None
    runs = conn.execute(select(sessions).where(
        sessions.c.binding == row["binding"], sessions.c.subject == row["subject"], sessions.c.device_id == row["device_id"],
        sessions.c.kind == "desktop_app", sessions.c.session_id != session_id, sessions.c.expires_at > now)).mappings().all()
    earlier = conn.execute(select(known).where(
        known.c.binding == row["binding"], known.c.subject == row["subject"], known.c.device_id == row["device_id"],
        known.c.kind == "desktop_app", known.c.key != row["key"]).order_by(known.c.last_seen.desc())).mappings().all()
    # One with a road of its own is another device as far as this goes: it is neither carried on here nor dropped.
    earlier = [each for each in earlier if each["road"] is None and still_known(conn, each, now)]
    if not earlier:
        # A run from before devices were remembered: its session is still in the list, and nobody ever wrote down whose it is.
        since = [run["signed_in_at"] for run in runs if not conn.scalar(select(exists().where(known.c.session_id == run["session_id"])))]
        if not since:
            return None
        _owed(conn, row["key"])
        conn.execute(known.update().where(known.c.key == row["key"]).values(recorded=0, first_at=min(since), ip=None, country=None, via=None,
                                                                            link_hash=None, link_until=None))
        return runs
    _owed(conn, row["key"])
    conn.execute(mails.update().where(mails.c.device_key == earlier[0]["key"]).values(device_key=row["key"]))
    for each in earlier:
        drop(conn, each["key"])
    conn.execute(known.update().where(known.c.key == row["key"]).values(
        {name: earlier[0][name] for name in ("recorded", "first_at", "ip", "country", "via", "link_hash", "link_until", "link_used_at")}))
    return runs


def signed_out_itself(conn, session_id: str) -> None:
    """Signed out on the device itself: it was here all the same, and no mail comes when it is back. A yes ends with it."""
    conn.execute(known.update().where(known.c.session_id == session_id).values(session_id=None, standing=SEEN))


def address_changed(conn, session_ids, *, binding: str, now: int) -> None:
    """Every session ended with the address. Nobody removed a device.

    A device that was not open then keeps its cookie at the old name. A cookie belongs to its address, so an hour later it counts for nothing."""
    from storage import device_passkeys

    device_passkeys.moved(conn, binding)
    conn.execute(known.update().where(known.c.session_id.in_(session_ids)).values(session_id=None))
    conn.execute(known.update().where(known.c.binding == binding, known.c.standing.in_(CAME_IN), known.c.kind != EXTENSION,
                                      known.c.waits_until.is_(None)).values(waits_until=now + _MOVES_SECONDS))


def forget(conn, session_ids, *, binding: str, subject: str | None, device_id: str | None, keep: str | None, now: int) -> list[Mapping[str, Any]]:
    """Signed out by somebody else, or by the mail's link: it comes back as a new device. Its link can still say that it is gone.

    What was signed out is the entry in the list, not only a session: a device whose sign-in ran out and which still
    gets notifications is forgotten as well. ``subject`` and ``device_id``: None is every one; ``keep``: the caller's session.

    An extension that waits goes along, for its link has ended with the others. Returns the extensions as they stood: they
    have no session by which the sign-out could tell of them.

    His passkey may lie on a device that was let in here: it counts no more until he touches it again (`device_passkeys.stop`).
    """
    from storage import device_passkeys

    chosen = [known.c.binding == binding]
    if subject is not None:
        chosen.append(known.c.subject == subject)
    if device_id is not None:
        chosen.append(known.c.device_id == device_id)
    if keep:
        chosen.append(known.c.session_id.is_distinct_from(keep))
    rows = conn.execute(select(known).where(or_(
        and_(known.c.standing.in_(CAME_IN), or_(known.c.session_id.in_(session_ids), and_(*chosen))),
        and_(known.c.standing == "waiting", known.c.kind == EXTENSION, *chosen)))).mappings().all()
    ended = [row["key"] for row in rows]
    for row in sorted(rows, key=lambda each: each["last_seen"]):
        device_passkeys.stop(conn, row, now)
    conn.execute(mails.delete().where(mails.c.device_key.in_(ended)))
    conn.execute(known.update().where(known.c.key.in_(ended)).values(standing=GONE, session_id=None))
    return [row for row in rows if row["kind"] == EXTENSION]


def retire(conn, binding: str) -> None:
    from storage import device_passkeys
    from storage.device_guard import unpin

    unpin(conn)
    device_passkeys.retire(conn, binding)
    conn.execute(mails.delete().where(mails.c.device_key.in_(select(known.c.key).where(known.c.binding == binding))))
    conn.execute(known.delete().where(known.c.binding == binding))


def prune(conn, now: int) -> None:
    """A small page each time a session is written. Each walk has an index that holds only what it may remove."""
    old = select(known.c.key).where(known.c.last_seen <= now - REMEMBERED_SECONDS).order_by(known.c.last_seen).limit(32)
    ended = [select(known.c.key).where(known.c.standing == standing, known.c.last_seen <= now - LINK_SECONDS,
                                       or_(known.c.link_until.is_(None), known.c.link_until <= now)).order_by(known.c.last_seen).limit(32)
             for standing in (GONE, "waiting", "refused")]
    for page in (old, *ended):
        if keys := list(conn.scalars(page)):
            for row in conn.execute(select(known).where(known.c.key.in_(keys), known.c.kind == EXTENSION)).mappings().all():
                end_link(conn, row, now)
            conn.execute(mails.delete().where(mails.c.device_key.in_(keys)))
            conn.execute(known.delete().where(known.c.key.in_(keys)))


def first_comings(conn, session_ids) -> dict[str, dict[str, Any]]:
    """What was written down when a device first came, by the session it holds now."""
    rows = conn.execute(select(known).where(known.c.session_id.in_(session_ids),
                                            (known.c.recorded == 1) | known.c.yes_by.is_not(None))).mappings()
    said = {}
    for row in rows:
        came = {"at": row["first_at"], "ip": row["ip"], "country": row["country"], "via": row["via"]}
        if not row["recorded"]:
            came["recorded"] = False  # Taken over: nothing was written down when it first came.
        if row["standing"] == "known":  # Who said yes counts only while the device is confirmed.
            came["yes"] = {"by": row["yes_by"], "device": row["yes_device"]}
        if row["recorded"] or "yes" in came:
            said[row["session_id"]] = came
    return said


# ── The link in the mail ──────────────────────────────────────────────────────────────────────────


def by_link(conn, binding: str, token: str):
    return conn.execute(select(known).where(known.c.link_hash == link_hash(token), known.c.binding == binding)).mappings().first()


def link_state(row, now: int) -> str:
    """``gone`` also answers a token nobody was given: it says nothing about which devices there are."""
    if row is None:
        return "gone"
    if row["link_used_at"]:
        return "used"
    if row["standing"] in (GONE, "refused"):
        return "gone"
    return "expired" if row["link_until"] <= now else "ask"


def use_link(conn, binding: str, token: str, now: int):
    """Spend it, once, under the write lock. Returns the state before and the device. One that still waits is refused."""
    from storage import device_passkeys

    row = by_link(conn, binding, token)
    state = link_state(row, now)
    if state == "ask":
        device_passkeys.stop(conn, row, now)
        conn.execute(known.update().where(known.c.key == row["key"]).values(
            link_used_at=now, standing="refused" if row["standing"] == "waiting" else GONE))
        end_link(conn, row, now)
        _owed(conn, row["key"])
        if row["kind"] == EXTENSION and row["standing"] in CAME_IN:
            tell_ended(conn, row, now=now, actor="link", actor_subject=None)
    return state, row
