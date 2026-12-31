"""The owner's passkey as the third way to let in a new device (docs/plans/new-device-sign-in.md, Part 3).

For who is away from home without any confirmed device. The key belongs to a name of its own, ``confirm.avibe.bot``, and never to
the Vault. A touch signs a word, this Avibe's address and bytes made here for one question of one browser, so that an answer cannot
be borrowed by another Avibe, another browser or another question. Every function runs under the caller's write lock.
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
from storage.models import remote_new_device_mails as mails
from storage.vault_webauthn import WebAuthnVerificationError, b64decode, b64encode, challenge_hash, passkey_provider, verify_assertion, verify_registration

PAGE, NAME = "https://confirm.avibe.bot", "confirm.avibe.bot"
MOST, MOST_WRONG = 5, 5
ASK_SECONDS = 120
MAKE, PROVE = "make", "prove"
OWED = "passkey"  # The mail and the notice about a new key, among those about new devices.
_ADDRESS = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?-app\.avibe\.bot)")  # As the page has it, too.


class Ask(NamedTuple):
    """What the page is handed. ``bytes``: the question's own; ``user``: under which handle a new key is filed."""

    bytes: str
    user: str | None = None


def address(public_url: str | None) -> str | None:
    """The name the page shows and the touch signs. An Avibe under a domain of its own has no such way."""
    match = _ADDRESS.fullmatch((public_url or "").rstrip("/").lower())
    return match[1] if match else None


def signs(word: str, name: str, raw: bytes) -> bytes:
    return hashlib.sha256(f"avibe-confirm:v1:{word}\n{name}\n".encode() + raw).digest()


def listed(conn, binding: str, subject: str | None = None) -> list[dict[str, Any]]:
    """``subject``: those of one owner. Without it all, for the computer itself."""
    mine = [keys.c.binding == binding, *([keys.c.subject == subject] if subject is not None else [])]
    return [dict(row) for row in conn.execute(select(keys).where(*mine).order_by(keys.c.made_at, keys.c.key)).mappings()]


def way(conn, row: Mapping[str, Any]) -> str | None:
    """Whether the waiting page has this way: ``ask``, ``spent`` after too many wrong answers, or None. For the owner's own account only."""
    if row["standing"] != device_guard.WAITING or row["subject"] != device_guard.owner_of(conn):
        return None
    if not listed(conn, row["binding"], row["subject"]):
        return None
    return "spent" if (conn.scalar(select(asks.c.wrong).where(asks.c.about == row["key"])) or 0) >= MOST_WRONG else "ask"


def ask(conn, *, binding: str, about: str, name: str, browser: str | None, now: int) -> Ask:
    """A question good once and for two minutes. A new one ends the one before; the wrong answers go on being counted."""
    waits = select(known.c.key).where(known.c.standing == device_guard.WAITING)
    conn.execute(asks.delete().where(asks.c.until <= now - 86400, asks.c.about.not_in(waits)))
    raw, user = secrets.token_bytes(32), secrets.token_bytes(16) if about == MAKE else None
    values = dict(binding=binding, challenge=challenge_hash(signs(MAKE if about == MAKE else PROVE, name, raw)), browser=browser,
                  user_handle=user and user.hex(), until=now + ASK_SECONDS)
    conn.execute(insert(asks).values(about=about, wrong=0, **values).on_conflict_do_update(index_elements=["about"], set_=values))
    return Ask(_text(raw), user and _text(user))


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


def make(conn, *, binding: str, subject: str, credential: Any, made_on: str | None, now: int, epoch: str) -> tuple[str, str | None]:
    """Keep a new key of this owner's, and owe him the word of it: the one sign of a key that he did not make.

    ``made`` with its name here, also when the same answer comes once more because the word of it was lost; ``late`` (its
    question is gone or too old), ``full`` or ``wrong``."""
    asked, held = _asked(conn, binding, credential), listed(conn, binding)
    if asked is None or asked["about"] != MAKE:
        return next((("made", each["key"]) for each in held if each["credential_id"] == _named(credential)), ("late", None))
    _spend(conn, MAKE)
    if asked["until"] <= now:
        return "late", None
    if len(held) >= MOST:
        return "full", None
    try:
        new = verify_registration(credential, expected_challenge_hash=asked["challenge"], expected_origin=PAGE, rp_id=NAME)
    except (WebAuthnVerificationError, ValueError):
        return "wrong", None
    if any(each["credential_id"] == new.credential_id for each in held):
        return "wrong", None
    ways = credential["response"].get("transports")
    keeper = passkey_provider(new, [each for each in ways if isinstance(each, str)] if isinstance(ways, list) else [])
    key, keeper = secrets.token_hex(16), None if keeper == "unknown" else keeper
    conn.execute(keys.insert().values(
        key=key, binding=binding, subject=subject, credential_id=new.credential_id, public_key=new.public_key, alg=new.alg,
        sign_count=new.sign_count, user_handle=asked["user_handle"], keeper=keeper, made_on=made_on, made_at=now))
    device_activity.record(conn, kind="passkeyMade", binding=binding, subject=None, device="host", now=now, name=keeper or made_on)
    known_devices.owe(conn, device_key=key, epoch=epoch, kind=OWED, token="", now=now)
    return "made", key


def remove(conn, *, binding: str, key: str, actor: str | None, actor_subject: str | None, now: int) -> bool:
    row = conn.execute(select(keys).where(keys.c.binding == binding, keys.c.key == key)).mappings().first()
    if row is None:
        return False
    conn.execute(keys.delete().where(keys.c.key == key))
    conn.execute(mails.delete().where(mails.c.device_key == key))
    device_activity.record(conn, kind="passkeyRemoved", binding=binding, subject=None, device="host", now=now, actor=actor,
                           actor_subject=actor_subject, name=row["keeper"] or row["made_on"])
    return True


def retire(conn, binding: str) -> None:
    conn.execute(mails.delete().where(mails.c.device_key.in_(select(keys.c.key).where(keys.c.binding == binding))))
    conn.execute(asks.delete().where(asks.c.binding == binding))
    conn.execute(keys.delete().where(keys.c.binding == binding))


def prove(conn, *, binding: str, browser: str, credential: Any, now: int) -> tuple[str, Mapping[str, Any] | None]:
    """An answer that a browser brings back.

    ``yes``: its own request is let in. ``no``, ``expired``, ``gone``: what became of that request meanwhile; a no wins here too.
    ``again``: this answer was not good, ``spent``: nor will another be. ``late``: the two minutes were over.
    ``stray``: another browser asked for it, the one sign that somebody else is at the door. That request is ended. With it the
    request itself, where the touch was by one of his keys and in time: once, for the answer is spent in the same write.
    ``none``: nothing was brought, or there is no key it could be of.
    """
    asked = _asked(conn, binding, credential)
    if asked is None or asked["about"] == MAKE:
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
    _spend(conn, row["key"], wrong=held is None)
    if held is None:
        return ("spent" if way(conn, row) == "spent" else "again"), None
    conn.execute(keys.update().where(keys.c.key == held["key"]).values(sign_count=held["now"], used_at=now))
    return device_guard.answer(conn, binding=binding, key=row["key"], yes=True, by="passkey", device=None, actor="passkey",
                               actor_subject=row["subject"], now=now), None


def _without_question(conn, binding: str, browser: str, credential: Any, now: int) -> str:
    """To an answer that no open question fits: the same as before where it was judged and the word of it was lost, without
    the facts; else what this browser asks for itself. None of it is one of the five.

    Anybody can make up a link to this page: it warns only of what a key of the owner's has signed, whatever its counter says by now."""
    before = _asked(conn, binding, credential, before=True)
    if before is not None and before["about"] != MAKE:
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
                                     stored_sign_count=each["sign_count"], expected_challenge_hash=challenge, expected_origin=PAGE, rp_id=NAME,
                                     expected_user_handles=(bytes.fromhex(each["user_handle"]),))
        except (WebAuthnVerificationError, ValueError, TypeError, AttributeError):
            continue
        return {**each, "now": found.sign_count}
    return None
