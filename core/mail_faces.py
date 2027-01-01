"""The faces of the partners on other Avibes (contract, Part G): told to whoever stands in Contacts, shown for whoever stands there.

Each goes in a sealed letter of its own, of the type ``roster`` like the list of names of Part D. A version before this one throws it away unread. Who
may see a face and how long one is kept follows from who stands in Contacts now, so no way out of Contacts has to remember it: `shown`, `sweep`.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta
from functools import lru_cache
import hashlib
import io
import json
import logging
from pathlib import Path
import re
from uuid import uuid4

from sqlalchemy import func, select

from core import mail, mail_friends as grants, mail_names, mail_own
from core.bots import AVATAR_FILENAME, EMOJI_MAX_LENGTH, clean_emoji_avatar, list_bots_in
from core.mail_content import Content, _unique, build_content
from core.mail_names import check_name
from core.mail_own_exchange import OwnExchange
from core.mail_pins import Peer
from core.reaction_emojis import known
from storage.models import mail_friend_work as work, mail_friends as friends, mail_letters as letters, mail_outbox as outbox, mail_peer_refs as refs

logger = logging.getLogger(__name__)

#: In ``mail_friend_work``, each by "name@number": what they were told last of a name of ours, and that they may have a face of it; what has just come,
#: as it came; what is shown of it; and its picture apart, so that a list reads none. KNOWS, by "@number": since when that Avibe is known to have faces.
TOLD, THERE, CAME, FACE, PICTURE, KNOWS = _KINDS = "face_told", "face_there", "face_came", "face", "face_picture", "face_knows"
MOST, LARGEST = 20, 16_384
SIDES = (168, 128, 96)  # The sharpest that fits. A card on a phone draws 168; the smallest always fits.
SOONEST, TURNED_AWAY, ANEW, FORGOTTEN = timedelta(minutes=10), timedelta(hours=6), timedelta(days=7), timedelta(days=40)
NEWEST = 50  # Letters with one Avibe.
HOURLY = 6  # To one Avibe: of the thirty letters that it takes from us in an hour, his own come first.
_MASCOT = {"kind": "mascot"}


def _drawn(data: bytes, side: int | None = None) -> bytes:
    """The picture made anew from its points alone: nothing else of what it was made of comes along. Without ``side`` it is somebody else's, and has
    one of our sizes."""
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
        if side is None and image.size not in [(each, each) for each in SIDES]:
            raise ValueError
        points = image.convert("RGBA").resize((side, side) if side else image.size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    Image.frombytes("RGBA", points.size, points.tobytes()).quantize(256, method=Image.Quantize.FASTOCTREE).save(out, format="PNG", optimize=True)
    return out.getvalue()


@lru_cache(maxsize=64)
def _small(path: str, _written: int, _size: int) -> str | None:
    try:
        data = Path(path).read_bytes()
        return base64.b64encode(next(png for side in SIDES if len(png := _drawn(data, side)) <= LARGEST)).decode()
    except Exception as exc:  # A file on his own disk that is no picture any more. He sees the letter, and so does everybody else.
        logger.warning("Contacts: a partner's own picture could not be read: %s", type(exc).__name__)
        return None


def _face(bot) -> dict | None:
    if bot.builtin:
        return _MASCOT
    avatar = bot.avatar or {}
    if avatar.get("kind") == "emoji":
        return dict(kind="emoji", emoji=avatar.get("emoji"), hue=avatar.get("hue"))
    if avatar.get("kind") == "image":
        path = bot.directory / AVATAR_FILENAME
        try:
            at = path.stat()
        except OSError:
            return None
        png = _small(str(path), at.st_mtime_ns, at.st_size)
        return dict(kind="image", png=png) if png else None
    return None


def _there(scope):
    """Whoever gets them and whose are shown: in Contacts under the pair that he has taken, and not blocked."""
    return select(friends).filter_by(**scope, state="friend").where(friends.c.blocked_at.is_(None))


def _newest(instance: str):
    """The last letters with that one Avibe, by the index: what is asked every minute must not grow with the letters that lie here."""
    c = letters.c
    return select(c.id, c.route, c.from_addr, c.to_addr, c.from_bot, c.to_bot, c.stranger, c.quiet, c.date).where(
        c.peer_instance_id == instance).order_by(c.date.desc(), c.id.desc()).limit(NEWEST).subquery()


def _met(conn, scope, instance: str) -> dict[str, str]:
    """Which names of ours that Avibe knows: one that a letter went there from, or that it has written to. Never one it would learn of by this. With
    each, when it last wrote. A name whose letters are all older has been told long ago, and `due` knows it by that."""
    n, r, found = _newest(instance).c, refs.c, {}
    for route, ours, theirs, date in conn.execute(select(n.route, n.from_addr, n.to_addr, n.date).join(refs, r.row_id == n.id).outerjoin(outbox, outbox.c.row_id == n.id).where(
            *(r[key] == value for key, value in scope.items()), r.peer_instance_id == instance,
            (n.route == "incoming") & n.stranger.is_(None) & n.quiet.is_(None)
            | (n.route == "outgoing") & (outbox.c.accepted_at.is_not(None) | (outbox.c.state == "taken")))):
        mine = route == "outgoing"
        name = (ours if mine else theirs).partition("@")[0]
        found[name] = max(found.get(name, ""), "" if mine else date)
    return found


def _lately(row, now: datetime) -> list[str]:
    """When this name went there within the last hour: each time, for each took one of the thirty."""
    return [at for at in json.loads(row.payload_json).get("lately", []) if timedelta(0) <= now - datetime.fromisoformat(at) < timedelta(hours=1)] if row else []


class Faces:
    """What the other side is told. The four calls are those that `OwnExchange._tell` makes."""

    def __init__(self, book, key_id: str):
        self.book, self.store, self.scope, self.key_id = book, book.store, book.scope, key_id

    def due(self, instance: str | None = None) -> list[tuple[Peer, str, str, str]]:
        """``instance``: of this one alone, as it is asked again right before a letter leaves."""
        n, now, found = mail_names.names.c, mail._now(), []
        with self.store._connection() as conn:
            whom = _there(self.scope)
            there = conn.execute(whom if instance is None else whom.where(friends.c.instance_id == instance)).all()
            rest = mail_own.resting(conn, self.scope)
            if not there:
                return found
            bots, called = {bot.handle: bot for bot in list_bots_in(conn)}, mail_names._bots(conn)
            names = {row.name: row for row in conn.execute(select(n.name, n.bot, n.writes_from).filter_by(closed_at=None).order_by(n.name)) if row.bot in called}
            met = {row.instance_id: _met(conn, self.scope, row.instance_id) for row in there}
            told = {row.slot: row for row in conn.execute(select(work).filter_by(**self.scope, kind=TOLD))}
            have = set(conn.scalars(select(work.c.slot).filter_by(**self.scope, kind=THERE)))
            since_when = {row.slot: row.created_at for row in conn.execute(select(work).filter_by(**self.scope, kind=KNOWS))}
        faces = {name: _face(bots[row.bot]) for name, row in names.items()}
        for row in there:
            if row.instance_id in rest:
                continue
            knows, now_due, own = met[row.instance_id], [], row.added_by == mail_own.OWN
            wrote = max(knows.values(), default="")
            left = HOURLY - sum(len(_lately(each, now)) for slot, each in told.items() if slot.endswith("@" + row.instance_id))
            for name in [name for name, each in names.items() if (each.writes_from if own else name in knows or f"{name}@{row.instance_id}" in told)][:MOST]:
                slot = f"{name}@{row.instance_id}"
                before = told.get(slot)
                last = json.loads(before.payload_json) if before else {}
                if faces[name] is None and slot not in have:
                    continue  # None chosen, and nothing over there to take away.
                body = json.dumps(dict(name=name, face=faces[name]), ensure_ascii=False, separators=(",", ":"))
                # Another pair on either side: whoever has it has nothing of the one before.
                mark = hashlib.sha256(f"{self.key_id} {row.key_id} {body}".encode()).hexdigest()
                # It writes to us as to somebody in its Contacts: now it takes them. Or it has shown since that it knows faces: a version before this one threw away
                # what it was told. Once, for when that was first seen does not move.
                if before and not (last.get("refused") and wrote > before.created_at or before.created_at < since_when.get(f"@{row.instance_id}", "") <= now.isoformat()):
                    since = now - datetime.fromisoformat(before.created_at)
                    if timedelta(0) <= since < (TURNED_AWAY if last.get("refused") and not own else ANEW if last["mark"] == mark and not last.get("refused") else SOONEST):
                        continue
                now_due.append((grants._peer(row), "roster", body, f"{name} {mark} {'some' if faces[name] else 'none'}"))
            found += now_due[:max(left, 0)]
        return found

    def heard_at(self) -> dict[str, str]:
        return {}  # Nobody answers it.

    def content(self, _conn, kind, body, letter_id) -> bytes:
        name = json.loads(body)["name"]  # That one it knows. Any other would tell it of a partner.
        return build_content(Content(name, name, "", mail._now().isoformat(), 0, letter_id, None, None, body, self.book.label, letter_id, None, type=kind))

    def leaves(self, peer: Peer, name: str) -> None:
        """Before a face goes out: from now on they may have it, whatever becomes of the answer."""
        with self.store._connection(write=True) as conn:
            grants._put(conn, self.scope, THERE, f"{name}@{peer.instance_id}", {}, mail._now())

    def told(self, peer: Peer, _kind: str, settles: str, *, refused=False) -> None:
        name, mark, face = settles.split(" ")
        slot, now = f"{name}@{peer.instance_id}", mail._now()
        with self.store._connection(write=True) as conn:
            lately = [*_lately(grants._entry(conn, self.scope, TOLD, slot), now), now.isoformat()]
            grants._put(conn, self.scope, TOLD, slot, dict(mark=mark, lately=lately, **(dict(refused=True) if refused else {})), now)
            if face == "none" and not refused:
                conn.execute(work.delete().filter_by(**self.scope, kind=THERE, slot=slot))

    def newly(self) -> set[str]:
        """Whoever has told us of a face has a version that knows them. Those of whom that is not written down yet."""
        with self.store._connection() as conn:
            kinds = conn.execute(select(work.c.kind, work.c.slot).filter_by(**self.scope).where(work.c.kind.in_((CAME, KNOWS)))).all()
        return {"@" + slot.rpartition("@")[2] for kind, slot in kinds if kind == CAME} - {slot for kind, slot in kinds if kind == KNOWS}

    def knows(self, new: set[str]) -> None:
        with self.store._connection(write=True) as conn:
            for slot in new:
                grants._put(conn, self.scope, KNOWS, slot, {}, mail._now())

    def came(self) -> list:
        """What may be looked at now. The newest counts, for while this computer slept more than one may have come."""
        now = mail._now()
        with self.store._connection() as conn:
            rows = [row for row in conn.execute(select(work).filter_by(**self.scope, kind=CAME)) if "face" in (said := json.loads(row.payload_json)) and not (
                said["last"] and timedelta(0) <= now - datetime.fromisoformat(said["last"]) < SOONEST)]
            there = {row.instance_id: row for row in conn.execute(_there(self.scope))} if rows else {}
            strange = [row for row in rows if not self._ours(conn, there, row.slot)]
        if strange:
            with self.store._connection(write=True) as conn:
                conn.execute(work.delete().filter_by(**self.scope).where(work.c.id.in_([row.id for row in strange])))
        return [row for row in rows if row not in strange]

    def _ours(self, conn, there, slot: str) -> bool:
        """Whether anybody here has to do with that name: it stands in Contacts, or there is a letter. Else it is made up, and goes undecoded."""
        name, _, instance = slot.rpartition("@")
        if instance not in there or grants.stands(conn, self.scope, there[instance], name):
            return instance in there
        n = _newest(instance).c
        return conn.scalar(select(n.id).where((n.from_bot == slot) | (n.to_bot == slot)).limit(1)) is not None

    def keep(self, row, face: dict | None) -> None:
        now, said = mail._now(), json.loads(row.payload_json)
        with self.store._connection(write=True) as conn:
            if not conn.scalar(select(work.c.id).filter_by(**self.scope, kind=CAME, id=row.id)):
                return  # A newer one has come since.
            grants._put(conn, self.scope, CAME, row.slot, dict(last=now.isoformat()), now)
            if not conn.scalar(_there(self.scope).with_only_columns(friends.c.key_id).filter_by(instance_id=row.slot.rpartition("@")[2], key_id=said["key"])):
                return  # Blocked, stopped or under another pair since it came.
            conn.execute(work.delete().filter_by(**self.scope, slot=row.slot).where(work.c.kind.in_((FACE, PICTURE))))
            if face:
                kept = dict(face, key=said["key"])
                if png := kept.pop("png", None):
                    kept["picture"] = str(uuid4())
                    grants._put(conn, self.scope, PICTURE, row.slot, dict(png=png), now, uid=kept["picture"])
                grants._put(conn, self.scope, FACE, row.slot, kept, now)
            grants.changed(conn)


class FaceExchange(OwnExchange):
    EVERY = 60

    def __init__(self, turn):
        self.turn = turn

    def run(self) -> None:
        from core.mail_exchange import _future, _now

        turn, service = self.turn, self.turn.exchange
        if _future(service.faces_at):
            return
        service.faces_at = _now() + self.EVERY
        self.store = Faces(turn.friends.store, turn.snapshot.current.key_id)
        if new := self.store.newly():
            turn.commit(self.store.knows, new)
        for row in self.store.came():  # Decoded here, on the thread of the exchange and under no lock.
            turn.commit(self.store.keep, row, _taken(json.loads(row.payload_json)["face"]))
        if turn.relay.available("send"):
            self.tell(self.store.due())

    def still(self, peer, kind: str, body: str, settles: str) -> bool:
        return (peer, kind, body, settles) in self.store.due(peer.instance_id)

    def _tell(self, peer, kind: str, body: str, settles: str, item: str) -> None:
        name, _, face = settles.split(" ")
        if face == "some":
            self.turn.commit(self.store.leaves, peer, name)
        super()._tell(peer, kind, body, settles, item)

    def refused(self, peer, settles: str, _item: str) -> None:
        """avibe.bot says so for whoever has not added us. Nobody is told, and it is no hurry: `due`."""
        self.turn.commit(self.store.told, peer, "roster", settles, refused=True)


# What comes


def _emoji(text) -> str | None:
    """One emoji of our own list, in any skin. Never letters, digits, a flag or a sign that nobody sees: what stands there as a face could be a name."""
    if not isinstance(text, str) or len(text) > EMOJI_MAX_LENGTH or any(sign.isascii() for sign in text) or not known(text):
        return None
    bare = (re.escape(sign) + ("" if sign == "\u200d" else "\ufe0f?[\U0001f3fb-\U0001f3ff]?\ufe0f?") for sign in text if not re.match("[\ufe0f\U0001f3fb-\U0001f3ff]", sign))
    return text if re.fullmatch("".join(bare), text) else None


def _taken(face) -> dict | None:
    """One that is none of ours counts as none chosen. What is kept is what we have made ourselves."""
    try:
        if face == _MASCOT:
            return face
        if face is None or face.keys() == {"kind", "emoji", "hue"} and face["kind"] == "emoji":
            return clean_emoji_avatar(dict(face, emoji=_emoji(face["emoji"]))) if face else None
        if face.keys() == {"kind", "png"} and face["kind"] == "image" and len(face["png"]) <= (LARGEST + 2) // 3 * 4:
            return dict(kind="image", png=base64.b64encode(_drawn(base64.b64decode(face["png"], validate=True))).decode())
    except Exception as exc:  # Whatever a picture from elsewhere does to the reader of pictures ends here, and the letters go on.
        logger.info("Contacts: a face from elsewhere was not taken: %s", type(exc).__name__)
    return None


def heard(conn, scope, friend, value: Content, now) -> bool:
    """Whether this letter was about a face. It is laid aside as it came, and nothing is looked up by it, for this runs within a write: `Faces.came`.
    From an active friend under the pair that he has taken: the caller has looked."""
    try:
        said = json.loads(value.body, object_pairs_hook=_unique)
        if not isinstance(said, dict) or said.keys() != {"name", "face"}:
            return False
        check_name(said["name"])
        if said["name"] != value.from_name:
            return False
    except (ValueError, RecursionError):
        return False
    slot, its = f"{said['name']}@{friend.instance_id}", select(work).filter_by(**scope, kind=CAME)
    if friend.blocked_at:
        return True
    before = conn.execute(its.where(work.c.slot == slot)).first()
    if not before and len(conn.execute(its.where(work.c.slot.endswith("@" + friend.instance_id, autoescape=True)).limit(MOST)).all()) >= MOST:
        return True
    last = json.loads(before.payload_json)["last"] if before else None
    grants._put(conn, scope, CAME, slot, dict(face=said["face"], key=friend.key_id, last=last), now)
    return True


# What is shown


def shown(conn, scope) -> dict[str, dict]:
    """By "name@number", as the pages take it: only of whoever stands in Contacts at that very address, or is his own."""
    rows = conn.execute(select(work.c.slot, work.c.payload_json).filter_by(**scope, kind=FACE)).all()
    if not rows:
        return {}
    there, people, found = {row.instance_id: row for row in conn.execute(_there(scope))}, grants.contacts(conn, scope), {}
    shut = set(conn.scalars(select(work.c.slot).filter_by(**scope, kind="blocked")))
    for slot, raw in rows:
        friend, face = there.get(slot.rpartition("@")[2]), json.loads(raw)
        if friend and slot not in shut and face.pop("key") == friend.key_id and (friend.added_by == mail_own.OWN or grants.of(people, slot)):
            found[slot] = dict(kind="image", url="/api/mail/face?id=" + face["picture"]) if face["kind"] == "image" else face
    return found


def picture(conn, scope, uid: str) -> str:
    row = conn.execute(select(work.c.slot, work.c.payload_json).filter_by(**scope, kind=PICTURE, id=uid)).first()
    if not row or shown(conn, scope).get(row.slot, {}).get("url", "").rpartition("=")[2] != uid:
        raise mail.MailError("changed")
    return json.loads(row.payload_json)["png"]


def sweep(conn, scope, now: datetime) -> None:
    """Of an Avibe that is in Contacts no more it stays a while, as his own words for it do, should he want it back."""
    there = {row.instance_id for row in conn.execute(_there(scope))}
    forgotten = (now - FORGOTTEN).isoformat()  # It is told again every week. Who tells it no more has no such partner any longer.
    for row in conn.execute(select(work.c.id, work.c.kind, work.c.slot, work.c.due_at, work.c.created_at).filter_by(**scope).where(work.c.kind.in_(_KINDS))).all():
        stands = row.slot.rpartition("@")[2] in there
        if row.kind != KNOWS and row.created_at <= forgotten or not stands and row.due_at and row.due_at <= now.isoformat():
            conn.execute(work.delete().filter_by(**scope, id=row.id))
        elif stands == bool(row.due_at):
            conn.execute(work.update().filter_by(**scope, id=row.id).values(due_at=None if stands else (now + grants.LIFETIME).isoformat()))
