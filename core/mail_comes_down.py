"""The files of a letter from another Avibe, brought here (mail contract, part F, 26 to 30): the lane of the large files of ordinary mail once more, with facts and
a road of their own, so that a piece of 16 MiB stands before nobody's ordinary mail.

Whose they are decides who asks. From his own Avibes all of them come by themselves; from a contact what fits into the day; a stranger's only when somebody
wants them, and a program of a stranger never. A piece counts from the very pair that signed the letter, and only while our key is the one it was sealed to.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import partial

from sqlalchemy import and_, select

from core import mail, mail_enclosed, mail_fetch, mail_files, mail_goes_up, mail_own
from core.mail_fetch import LargeFiles, Never, Rests, Road, _Bad, _open
from core.private_fs import ensure_private_directory
from storage.models import mail_friends as friends, mail_letters as letters, mail_peer_refs as refs, mail_sending as sending

AVIBES = Road("fetch_avibe", letters.c.enclosed)
FREE = 5 << 30  # Bytes that stay free on this disk, whoever wants a file.
PATIENCE = 20  # Seconds that every piece has on its first line.
logger = logging.getLogger(__name__)
_dials = threading.BoundedSemaphore(2)


def program(name: str) -> bool:
    return mail_goes_up.program([name]) is not None


def arrived(conn, uid: str, now: datetime) -> None:
    """In the transaction that stores the letter of somebody he knows, or that makes a stranger's one a known one's. Whether it is from one of his own Avibes
    is asked here, so that no road to a letter can forget it."""
    c = letters.c
    row = conn.execute(select(c.enclosed, friends.c.added_by).select_from(letters.join(refs, refs.c.row_id == c.id).outerjoin(friends, and_(
        friends.c.instance_id == c.peer_instance_id, friends.c.backend_origin == refs.c.backend_origin,
        friends.c.local_instance_id == refs.c.local_instance_id))).where(c.id == uid)).first()
    if not row or not row.enclosed:
        return
    facts = json.loads(row.enclosed)
    if row.added_by == mail_own.OWN:
        mail_fetch.want(conn, uid, list(_open(facts, now)), now, AVIBES)
    else:
        mail_fetch.by_itself(conn, uid, facts, now, AVIBES)


def wanted(conn, uid: str, ns: list[int], now: datetime) -> None:
    """Somebody asks. Of a stranger's program he hears why not (``states``)."""
    row = conn.execute(select(letters.c.enclosed, letters.c.stranger).where(letters.c.id == uid)).first()
    there = {item["n"]: item for item in states(conn, uid, json.loads(row.enclosed), row.stranger)} if row and row.enclosed else {}
    # One that waits for room is taken up at once when there is some, and otherwise keeps its time.
    if ns := [n for n in ns if n in there and (there[n]["state"] == "waits" or there[n]["state"] == "no_room" and _missing(uid, there[n]) <= 0)]:
        mail_fetch.want(conn, uid, ns, now, AVIBES)


def _missing(uid: str, item: dict) -> int:
    """How many bytes are missing here for the rest of this file."""
    ensure_private_directory(mail_files.root())
    return item["size"] - mail_fetch._here(uid, item["n"]) + FREE - shutil.disk_usage(mail_files.root()).free


def states(conn, uid: str, facts: dict, stranger: str | None) -> list[dict]:
    """As for ordinary mail, and besides: `no_room` (`need`: bytes that are missing here), `again`, sealed for a key that is gone, a stranger's `program`, and of
    one that is `coming` whether it `rests`: nothing of its letter has moved for some minutes."""
    why = {item["n"]: item.get("why") or {} for item in (facts.get("later") or {}).get("files", ())}
    found = []
    for item in mail_fetch.states(conn, uid, facts, AVIBES):
        said = why[item["n"]]
        if stranger and program(item["name"]):
            item = dict(item, state="program")
        elif item["state"] == "gone" and said.get("word") in ("again", "no_room"):
            item = dict(item, state="again") if said["word"] == "again" else dict(item, no_room=True)
        elif item["state"] == "coming" and said.get("word") == "no_room":
            item = dict(item, state="no_room", need=said["need"])
        elif item["state"] == "coming" and mail_goes_up.still(_moved(conn, uid)):
            item = dict(item, rests=True)
        found.append(item)
    return found


def _moved(conn, uid: str) -> str | None:
    """When something last came of this letter's files, or somebody last asked for them. The disk knows the first (``FromAvibes._piece``)."""
    asked, folder = (mail_fetch._wanted(conn, uid, AVIBES) or {}).get("asked"), LargeFiles._beside(uid, 0).parent
    try:
        came = max(path.stat().st_mtime for path in (folder, *folder.glob(".coming-*")))
    except OSError:
        return asked
    return max(filter(None, (asked, datetime.fromtimestamp(came, timezone.utc).isoformat())))


def shown(conn, uid: str, body: str, enclosed: str | None, stranger: str | None) -> dict:
    """A letter that came, for whoever reads it: its text, the files that are here, and those that are not. ``without``: its end names files, and this Avibe
    could take none when it came."""
    text, named = mail_enclosed.of(body, enclosed)
    if not named:
        return dict(text=body, **(dict(without=True) if mail_enclosed.apart(body)[1] else {}))
    facts = json.loads(enclosed)
    return dict(text=text, files=facts["files"], later=states(conn, uid, facts, stranger), until=(facts.get("later") or {}).get("until"))


def on_page(conn, row, *, mine: bool) -> tuple[str, dict]:
    """The same for his pages: the text, and of a letter with files what `mail_quiet._facts` says of an ordinary mail. Of one of ours besides `up`: how much of
    them has gone, of how much, and what it rests for. ``row``: id, body, enclosed, stranger."""
    text, named = mail_enclosed.of(row.body, row.enclosed)
    if not named:
        return row.body, {}
    kept = json.loads(row.enclosed)
    facts = dict(files=[mail_files.shown(row.id, n, file) for n, file in enumerate(kept["files"])], cut=False, missing=[], more_missing=0, later=[])
    if mine:
        return text, facts | mail_goes_up.standing(conn, row.id, sum(file.size for file in named))
    if later := states(conn, row.id, kept, row.stranger):
        facts.update(later=later, later_until=kept["later"]["until"])
    return text, facts


def way(conn, uid: str) -> dict:
    """`up` alone, for the line of a letter of ours in a list."""
    row = conn.execute(select(letters.c.enclosed, sending.c.files_json).outerjoin(sending, sending.c.row_id == letters.c.id).where(letters.c.id == uid, letters.c.route == "outgoing")).first()
    files = (stored(row.enclosed) or json.loads(row.files_json or "[]")) if row else []
    return mail_goes_up.standing(conn, uid, sum(file["size"] for file in files)) if files else {}


def stored(enclosed: str | None) -> list[dict]:
    """The files that lie beside a letter, in the order in which a page names them."""
    return json.loads(enclosed or "{}").get("files", [])


class FromAvibes(LargeFiles):
    road = AVIBES
    seconds = 30.0  # Of one question to avibe.bot. The piece itself has the times of the store.
    _pace: float | None = None  # Seconds for each byte of the last piece that came.

    @staticmethod
    def _full() -> int:
        from vibe.mail_pieces import PIECE

        return PIECE

    def _open_here(self, conn) -> bool:
        return mail_goes_up.OPEN and not mail_goes_up.switched_off(conn)

    def _line(self):
        relay, turn = self._relay(dial_slots=_dials, takes_files=True)
        return relay, turn, turn.snapshot.current.key_id

    def _piece(self, uid: str, later: dict, item: dict) -> None:
        """Asked anew before each piece: is it still wanted, and is there room."""
        with self.engine.connect() as conn:
            row = conn.execute(select(letters.c.quiet, letters.c.stranger).where(letters.c.id == uid)).first()
        if not row or row.quiet == "blocked" or row.stranger and program(item["name"]):
            raise Never()
        if (missing := _missing(uid, item)) > 0:
            raise Rests("no_room", 600, need=missing)
        from core import mail_store

        self._moving = mail_store.signs(partial(os.utime, self._beside(uid, 0).parent))
        super()._piece(uid, later, item)

    def _over_the_line(self, address: str, length: int):
        """One line can crawl while every other is quick: on 01-02 one piece of 1.2 GB took 170 seconds, and those around it two. It is left and the piece asked
        for anew, once; then it has all the time there is. Measured by the piece before it, so a slow connection is not taken for a crawling line."""
        from core import mail_store

        patience = None if self._pace is None else max(PATIENCE, 8 * self._pace * length)
        begun = time.monotonic()
        sealed = mail_store.get(address, length, self.stop, self._moving, patience)
        if patience and isinstance(sealed, mail_store.Said) and sealed.answer == mail_store.Answer.TOO_SLOW:
            logger.info("A piece of a file crawled for %d seconds, and is asked for once more", time.monotonic() - begun)
            begun = time.monotonic()
            sealed = mail_store.get(address, length, self.stop, self._moving)
        if isinstance(sealed, bytes):
            self._pace = (time.monotonic() - begun) / length
        return sealed

    def _fetched(self, later: dict, item: dict, piece: int) -> bytes:
        from core import mail_store
        from core.mail_relay import Failure, NoFiles, RelayError
        from vibe import mail_custody as custody, mail_identity as identity
        from vibe.mail_pieces import Piece

        relay, turn, key_id = self._line()
        if key_id != later["key"]:
            raise Never("again")  # What it was sealed to is gone here, and nothing brings it back.
        try:
            address = relay.get_files(key_id, later["sender"][0], later["letter"], item["n"], [piece])[piece]
        except NoFiles as no:
            if no.word == "gone":
                raise Never() from None
            raise RelayError(Failure.UNAVAILABLE) from None
        which = Piece(later["letter"], item["sha256"], piece, item["size"])
        sealed = self._over_the_line(address, which.sealed)
        if isinstance(sealed, mail_store.Said):
            raise RelayError(Failure.NETWORK, why=sealed.why)
        data = identity.open_piece(turn.snapshot, sender=custody.MailRecipient(*later["sender"]), piece=which, sealed=sealed, config=turn.config)
        if data is None:
            raise _Bad
        return data

    def _owe(self, later: dict, item: dict, wanted: dict) -> None:
        # Whoever sent it is told after seven days which files nobody has said to have. Unsaid, one that lies here whole would be among them.
        now = mail._now()
        wanted.setdefault("owed", []).append(dict(n=item["n"], sender=later["sender"][0], letter=later["letter"], key=later["key"], tries=0, at=now.isoformat(),
                                                  until=(datetime.fromisoformat(later["until"]) + timedelta(days=1)).isoformat()))

    def _drop(self, uid: str, later: dict, item: dict) -> None:
        self._say_done(uid, dict(n=item["n"], sender=later["sender"][0], letter=later["letter"], key=later["key"]))

    def _say_done(self, uid: str, one: dict) -> None:
        """It is here, whole and looked at. Said until avibe.bot has heard it; twice is as true as once."""
        said = True
        try:
            relay, _, key_id = self._line()
            if key_id == one["key"]:  # Under another pair it is not ours any more there.
                relay.done_files(key_id, one["sender"], one["letter"], one["n"])
        except Exception as exc:
            mail_fetch.logger.info("avibe.bot has not heard yet that a file is here: %s", type(exc).__name__)
            said = False

        def noted(facts, wanted):
            for each in [each for each in wanted.get("owed", ()) if each["n"] == one["n"]]:
                if said:
                    wanted["owed"].remove(each)
                else:
                    each["tries"] = min(each["tries"] + 1, 10)
                    each["at"] = (mail._now() + timedelta(seconds=min(mail_fetch._LONGEST, 30 * 2 ** each["tries"]))).isoformat()
            return mail_fetch._next(facts, wanted)

        self._write(uid, noted)
