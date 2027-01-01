"""The passkey of the owner's avibe.bot account as the third way to let in a new device (docs/plans/new-device-sign-in.md, Part 3).

For who is away from home without any confirmed device. avibe.bot says which passkeys his account has, and that lets nobody in: one
counts from the first touch this Avibe has checked by itself, asked for in the settings by the owner where he is in. A touch signs a
word, this Avibe's address and bytes made here for one question of one browser, so that an answer cannot be borrowed by another
Avibe, another browser or another question. Every function runs under the caller's write lock.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Any, Mapping, NamedTuple

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from storage import device_activity, device_guard, known_devices
from storage.models import remote_device_passkey_asks as asks
from storage.models import remote_device_passkeys as keys
from storage.models import remote_known_devices as known
from storage.models import state_meta
from storage.vault_webauthn import (
    SUPPORTED_ALGS, WebAuthnVerificationError, b64decode, b64encode, challenge_hash, validate_stored_public_key, verify_assertion)

# The page a touch is made on, and whose passkey it is. avibe.bot's own sign-in takes no answer of that page, and this Avibe none of any other.
PAGE, NAME = "https://confirm.avibe.bot", "avibe.bot"
MOST_WRONG = 5
ASK_SECONDS = 120
COUNT, PROVE = "count", "prove"
_ADDRESS = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?-app\.avibe\.bot)")  # As the page has it, too.
_OFFERED, _STOPPED = "new_device_passkey_offered", "new_device_passkeys_stopped:"


class Key(NamedTuple):
    public_key: str
    alg: int
    name: str


def address(public_url: str | None) -> str | None:
    """The name the page shows and the touch signs. An Avibe under a domain of its own has no such way."""
    match = _ADDRESS.fullmatch((public_url or "").rstrip("/").lower())
    return match[1] if match else None


def signs(word: str, name: str, raw: bytes) -> bytes:
    return hashlib.sha256(f"avibe-confirm:v1:{word}\n{name}\n".encode() + raw).digest()


def _alg(public_key: str) -> int:
    for alg in SUPPORTED_ALGS:
        try:
            validate_stored_public_key(public_key, alg)
        except WebAuthnVerificationError:
            continue
        return alg
    raise ValueError("a passkey of a kind that cannot be checked here")


def told(answer: Any, owner: str | None) -> dict[str, Key] | None:
    """avibe.bot's answer, as far as it is about this owner: his passkeys by their id as it is written down here. None: no such answer."""
    if not owner or not isinstance(answer, dict) or answer.get("owner_subject") != owner or not isinstance(answer.get("passkeys"), list):
        return None
    found = {}
    for each in answer["passkeys"][:32]:
        try:
            key = b64encode(b64decode(each["public_key"]))
            name = re.sub(r"\s+", " ", "".join(letter if letter.isprintable() else " " for letter in str(each.get("name") or ""))).strip()
            found[b64encode(b64decode(each["credential_id"]))] = Key(key, _alg(key), name[:60])
        except (KeyError, TypeError, ValueError):
            continue  # Of a kind this Avibe cannot check.
    return found


def listed(conn, binding: str, subject: str | None) -> list[dict[str, Any]]:
    """Those of this owner that count."""
    return [dict(row) for row in conn.execute(select(keys).where(keys.c.binding == binding, keys.c.subject == subject)
                                              .order_by(keys.c.counts_since, keys.c.key)).mappings()]


def keep(conn, binding: str, subject: str, theirs: Mapping[str, Key]) -> None:
    """Taken away at avibe.bot, it is gone here too. What was written down of one that stays is never replaced but for its name."""
    for each in listed(conn, binding, subject):
        if (now := theirs.get(each["credential_id"])) is None:
            conn.execute(keys.delete().where(keys.c.key == each["key"]))
        elif now.name and now.name != each["name"]:
            conn.execute(keys.update().where(keys.c.key == each["key"]).values(name=now.name))


def standing(conn, binding: str, subject: str, theirs: Mapping[str, Key] | None) -> dict[str, Any]:
    """For the settings: ``none`` on the account, ``there`` but none counts, or it ``counts``; ``unread`` where avibe.bot did not answer."""
    if theirs is None:
        return {"state": "unread"}
    counted = [each for each in listed(conn, binding, subject) if each["credential_id"] in theirs]
    gone = None if counted else _stopped(conn, binding, subject)
    return {"state": "counts" if counted else "there" if theirs else "none", "names": [each["name"] or None for each in counted], **({"stopped": gone["device"], "counted": gone["counted"]} if gone else {})}


def offer(conn, binding: str, subject: str, theirs: Mapping[str, Key] | None) -> bool:
    """Whether the press that turns the switch on asks for the touch: once in the life of a pairing, where there is a key and none counts."""
    if not theirs or listed(conn, binding, subject) or _stopped(conn, binding, subject) is not None:
        return False
    return bool(conn.execute(insert(state_meta).values(key=_OFFERED, value_json=json.dumps(binding), updated_at="0").on_conflict_do_nothing()).rowcount)


def _stopped(conn, binding: str, subject: str) -> dict[str, Any] | None:
    """Which device of this account was ended from elsewhere last, since a passkey of his began to count; ``counted``: one did then."""
    try:
        said = json.loads(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _STOPPED + subject)) or "{}")
        return {"device": str(said["device"]), "counted": said["counted"] is True} if said.get("binding") == binding else None
    except (KeyError, ValueError, AttributeError):
        return None


def stop(conn, row: Mapping[str, Any], now: int) -> None:
    """A device that was let in is ended from elsewhere; ``row``: as it stood. The same passkey may lie on it, for they are synced: none of
    his counts until he touches one again, and a touch asked for before is too late. The settings name the device ended last, also
    where none counted yet: it may lie on that one all the same."""
    if row["standing"] not in known_devices.CAME_IN:
        return
    binding, subject, device = row["binding"], row["subject"], row["display_name"] or ""
    if device_guard.owner_of(conn) in (None, subject):
        conn.execute(asks.delete().where(asks.c.binding == binding, asks.c.about == COUNT))
    counted = conn.execute(keys.delete().where(keys.c.binding == binding, keys.c.subject == subject)).rowcount > 0
    before = _stopped(conn, binding, subject)
    said = dict(value_json=json.dumps({"binding": binding, "device": device, "counted": counted or bool(before and before["counted"])}), updated_at=str(now))
    conn.execute(insert(state_meta).values(key=_STOPPED + subject, **said).on_conflict_do_update(index_elements=["key"], set_=said))


def way(conn, row: Mapping[str, Any]) -> str | None:
    """Whether the waiting page has this way: ``ask``, ``spent`` after too many wrong answers, or None. For the owner's own account only."""
    if row["standing"] != device_guard.WAITING or row["subject"] != device_guard.owner_of(conn):
        return None
    if not listed(conn, row["binding"], row["subject"]):
        return None
    return "spent" if (conn.scalar(select(asks.c.wrong).where(asks.c.about == row["key"])) or 0) >= MOST_WRONG else "ask"


def ask(conn, *, binding: str, about: str, name: str, browser: str, now: int) -> str:
    """The bytes of a question good once and for two minutes. A new one ends the one before; the wrong answers go on being counted."""
    waits = select(known.c.key).where(known.c.standing == device_guard.WAITING)
    conn.execute(asks.delete().where(asks.c.until <= now - 86400, asks.c.about.not_in(waits)))
    raw = secrets.token_bytes(32)
    values = dict(binding=binding, challenge=challenge_hash(signs(COUNT if about == COUNT else PROVE, name, raw)), browser=browser, until=now + ASK_SECONDS)
    conn.execute(insert(asks).values(about=about, wrong=0, **values).on_conflict_do_update(index_elements=["about"], set_=values))
    return _text(raw)


def _text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _signed(credential: Any) -> str | None:
    """What it says was signed. Nothing of it is believed before the signature is checked."""
    try:
        return challenge_hash(b64decode(json.loads(b64decode(credential["response"]["clientDataJSON"]))["challenge"]))
    except (KeyError, TypeError, ValueError):
        return None


def _named(credential: Any) -> str | None:
    """Which key it says it is of, as home writes that down."""
    try:
        return b64encode(b64decode(credential["rawId"]))
    except (KeyError, TypeError, ValueError):
        return None


def _asked(conn, binding: str, credential: Any, *, before: bool = False):
    """The question this answers. ``before``: the one it has answered already."""
    if (challenge := _signed(credential)) is None:
        return None
    return conn.execute(select(asks).where((asks.c.spent if before else asks.c.challenge) == challenge, asks.c.binding == binding)).mappings().first()


def answers(conn, binding: str, credential: Any) -> bool:
    """Whether a question stands that this answers. Without one ``prove`` writes nothing."""
    return _asked(conn, binding, credential) is not None


def _spend(conn, about: str, *, wrong: bool = False) -> None:
    conn.execute(asks.update().where(asks.c.about == about).values(challenge=None, spent=asks.c.challenge, wrong=asks.c.wrong + wrong))


def count(conn, *, binding: str, subject: str, browser: str, credential: Any, theirs: Mapping[str, Key], now: int) -> str:
    """The owner, where he is in, has touched one of the passkeys of his account: from now on it lets in a new device.

    ``counts``, also when the same answer comes once more because the word of it was lost; ``late`` (its question is gone, too old
    or was another's), or ``wrong``: no touch of a passkey of this account."""
    asked, named = _asked(conn, binding, credential), _named(credential)
    if asked is None or asked["about"] != COUNT or asked["browser"] != browser:
        before = _asked(conn, binding, credential, before=True)
        again = before is not None and before["about"] == COUNT and before["browser"] == browser
        return "counts" if again and any(each["credential_id"] == named for each in listed(conn, binding, subject)) else "late"
    _spend(conn, COUNT)
    if asked["until"] <= now:
        return "late"
    if (key := theirs.get(named or "")) is None:
        return "wrong"
    # One that counts already is checked by what was written down then, whatever avibe.bot says of it now.
    held = next((each for each in listed(conn, binding, subject) if each["credential_id"] == named), None)
    found = _touched([held or {**key._asdict(), "credential_id": named, "sign_count": 0}], credential, asked["challenge"])
    if found is None:
        return "wrong"
    if held:
        conn.execute(keys.update().where(keys.c.key == held["key"]).values(sign_count=found["now"], used_at=now))
        return "counts"
    conn.execute(keys.insert().values(key=secrets.token_hex(16), binding=binding, subject=subject, credential_id=named, **key._asdict(),
                                      sign_count=found["now"], counts_since=now))
    conn.execute(state_meta.delete().where(state_meta.c.key == _STOPPED + subject))
    device_activity.record(conn, kind="passkeyCounts", binding=binding, subject=None, device="host", now=now, name=key.name or None)
    return "counts"


def retire(conn, binding: str) -> None:
    conn.execute(state_meta.delete().where((state_meta.c.key == _OFFERED) | state_meta.c.key.startswith(_STOPPED, autoescape=True)))
    conn.execute(asks.delete().where(asks.c.binding == binding))
    conn.execute(keys.delete().where(keys.c.binding == binding))


def prove(conn, *, binding: str, browser: str, credential: Any, theirs: Mapping[str, Key] | None, now: int) -> tuple[str, Mapping[str, Any] | None]:
    """An answer that a browser brings back. ``theirs``: the passkeys of his account at this moment; without them nobody comes in.

    ``yes``: its own request is let in. ``no``, ``expired``, ``gone``: what became of that request meanwhile; a no wins here too.
    ``again``: this answer was not good, ``spent``: nor will another be. ``late``: nothing was judged, for the two minutes were over
    or avibe.bot did not answer.
    ``stray``: another browser asked for it, the one sign that somebody else is at the door. That request is ended. With it the
    request itself, where the touch was by one of his keys and in time: once, for the answer is spent in the same write.
    ``none``: nothing was brought, or there is no key it could be of.
    """
    asked = _asked(conn, binding, credential)
    if asked is None or asked["about"] == COUNT:
        return _without_question(conn, binding, browser, credential, now), None
    row = device_guard.by_key(conn, binding, asked["about"])
    held = _touched(listed(conn, binding, row["subject"]), credential, asked["challenge"]) if row is not None else None
    if asked["browser"] != browser:
        _spend(conn, asked["about"])
        if row is None or row["standing"] != device_guard.WAITING:
            return "stray", None
        device_guard.answer(conn, binding=binding, key=row["key"], yes=False, by="passkey", device=None, actor="passkey", actor_subject=None, now=now)
        return "stray", row if held and asked["until"] > now else None
    if asked["until"] <= now:
        _spend(conn, asked["about"])
        return "late", None
    if row is None:
        return "gone", None
    if way(conn, row) != "ask":  # Answered meanwhile, no longer the owner's account, or too often wrong.
        _spend(conn, row["key"])
        return _became(row, now), None
    if theirs is None:
        _spend(conn, row["key"])
        return "late", None
    keep(conn, binding, row["subject"], theirs)
    if held is not None and held["credential_id"] not in theirs:
        held = None
    _spend(conn, row["key"], wrong=held is None)
    if held is None:
        return _became(row, now) if (left := way(conn, row)) is None else "spent" if left == "spent" else "again", None
    conn.execute(keys.update().where(keys.c.key == held["key"]).values(sign_count=held["now"], used_at=now))
    return device_guard.answer(conn, binding=binding, key=row["key"], yes=True, by="passkey", device=None, actor="passkey",
                               actor_subject=row["subject"], now=now), None


def _without_question(conn, binding: str, browser: str, credential: Any, now: int) -> str:
    """To an answer that no open question fits: the same as before where it was judged and the word of it was lost, without
    the facts; else what this browser asks for itself. None of it is one of the five.

    Anybody can make up a link to this page: it warns only of what a key of the owner's has signed, whatever its counter says by now."""
    before = _asked(conn, binding, credential, before=True)
    if before is not None and before["about"] != COUNT:
        if before["browser"] != browser:
            return "stray"
        mine = device_guard.by_key(conn, binding, before["about"])
    else:
        mine = device_guard.of_browser(conn, binding, browser)
        if mine is None or not _asks(mine):
            his = [{**each, "sign_count": 0} for each in listed(conn, binding, device_guard.owner_of(conn) or "")]
            return "stray" if _touched(his, credential, _signed(credential)) else "none"
    if mine is None:
        return "gone"
    found = way(conn, mine)
    return _became(mine, now) if found is None else "again" if found == "ask" else found


def _asks(row) -> bool:
    """Whether this browser is at the door, or was let in and has not come in yet. One that is in asks for nothing."""
    return row["standing"] in (device_guard.WAITING, device_guard.REFUSED) or row["standing"] == device_guard.KNOWN and row["waits_until"] is not None


def _became(row, now: int) -> str:
    state = device_guard.state_of(row, now)
    return {"waiting": "spent", "in": "yes", "refused": "no", "none": "gone"}.get(state, state)


def _touched(held: list[dict[str, Any]], credential: Any, challenge: str | None) -> dict[str, Any] | None:
    """The one of these keys that signed this, or None. ``now``: its counter."""
    for each in held if challenge else ():
        try:
            found = verify_assertion(credential, credential_id=each["credential_id"], public_key=each["public_key"], alg=each["alg"],
                                     stored_sign_count=each["sign_count"], expected_challenge_hash=challenge, expected_origin=PAGE, rp_id=NAME)
        except (WebAuthnVerificationError, ValueError, TypeError, AttributeError):
            continue
        return {**each, "now": found.sign_count}
    return None
