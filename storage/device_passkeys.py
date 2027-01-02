"""A passkey of its own as the third way to let in a new device (docs/plans/new-device-sign-in.md, Part 3).

For who is away from home without any confirmed device. The owner makes it on this Avibe's own page, where he is in, and this Avibe
alone keeps its public half and judges every touch. Its name is this Avibe's own address, so a browser offers it on no other page.
One at a time: a new one takes the place of the one before. Every function runs under the caller's write lock.
"""

from __future__ import annotations

import base64
import json
import secrets
from typing import Any, Mapping

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert

from storage import device_activity, device_guard, known_devices
from storage.models import remote_device_passkey_asks as asks
from storage.models import remote_device_passkeys as keys
from storage.models import remote_known_devices as known
from storage.models import state_meta
from storage.vault_webauthn import (
    WebAuthnRpContext, WebAuthnVerificationError, b64decode, b64encode, challenge_hash, passkey_provider, rp_context_from_origin, verify_assertion,
    verify_registration)

MOST_WRONG = 5
ASK_SECONDS = 300  # A store has to be unlocked, a code scanned, a PIN typed.
MOST_OPEN = 8  # Questions about one matter at a time: a page asks anew every minute and a half, and there may be a few pages.
# What a question in the settings is for. A question of a waiting device stands under that device's key.
MAKE, TOUCH = "make", "touch"
HOST = "host"  # Asked at this computer: the browser beside it brings the answer, from this Avibe's own address, where nobody need be signed in.
_OFFERED = "new_device_passkey_offered"
_BROKEN = (ValueError, TypeError, AttributeError, KeyError, RecursionError)


def place(public_url: str | None) -> WebAuthnRpContext | None:
    """The one page an answer may come from, and the name the key has."""
    try:
        at = rp_context_from_origin(public_url or "")
    except ValueError:
        return None
    return at if at.origin.startswith("https://") and "@" not in at.origin else None


def text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _his(conn, binding: str, subject: str | None) -> dict[str, Any] | None:
    row = conn.execute(select(keys).where(keys.c.binding == binding, keys.c.subject == subject)).mappings().first()
    return dict(row) if row else None


def _counts(key: Mapping[str, Any] | None, at: WebAuthnRpContext) -> bool:
    return key is not None and key["address"] == at.rp_id and key["stopped"] is None


def standing(conn, binding: str, subject: str, at: WebAuthnRpContext) -> dict[str, Any]:
    """For the settings. ``none``, ``moved``: made for an address this Avibe no longer has; ``stopped`` by the sign-out of a device, or it ``counts``."""
    if (key := _his(conn, binding, subject)) is None:
        return {"state": "none"}
    if key["address"] != at.rp_id:
        return {"state": "moved"}
    said = {"state": "counts", "keeper": key["keeper"], "made_at": key["made_at"]}
    return said if key["stopped"] is None else {**said, "state": "stopped", "stopped": key["stopped"]}


def offer(conn, binding: str, subject: str) -> bool:
    """Whether the press that turns the switch on asks for one: once in the life of a pairing, where there is none."""
    if _his(conn, binding, subject) is not None:
        return False
    return bool(conn.execute(insert(state_meta).values(key=_OFFERED, value_json=json.dumps(binding), updated_at="0").on_conflict_do_nothing()).rowcount)


def named(conn, binding: str, subject: str | None, do: str) -> str:
    """What the browser is told beside the question: which key to touch, or under whom a store keeps the new one. That is another one at
    every making: a store puts a key in the place of one with the same holder, also where this Avibe does not take it."""
    return text(b64decode(_his(conn, binding, subject)["credential_id"]) if do == TOUCH else secrets.token_bytes(16))


def drop_questions(conn) -> None:
    """What was asked before counts no more, in the settings and of whoever waits: another owner, or a key that was stopped and may be touched again
    before they run out. The wrong answers stay counted."""
    conn.execute(asks.delete().where(asks.c.challenge.is_not(None)))


def stop(conn, row: Mapping[str, Any], now: int) -> None:
    """A device that was let in is ended from elsewhere; ``row``: as it stood. The key may lie on it, for keys are synced: it counts no more
    until the owner touches it again where he is in, and a question asked before is too late. The settings name the device ended last."""
    if row["standing"] not in known_devices.CAME_IN or device_guard.owner_of(conn) not in (None, row["subject"]):
        return
    drop_questions(conn)
    conn.execute(keys.update().where(keys.c.binding == row["binding"], keys.c.subject == row["subject"]).values(stopped=row["display_name"] or ""))


def moved(conn, binding: str) -> None:
    """The address changed, and this key was made for the old one: it is over for good, also if that name comes back."""
    drop_questions(conn)
    conn.execute(keys.update().where(keys.c.binding == binding).values(address=""))


def remove(conn, binding: str, subject: str) -> None:
    drop_questions(conn)
    conn.execute(keys.delete().where(keys.c.binding == binding, keys.c.subject == subject))


def retire(conn, binding: str) -> None:
    conn.execute(state_meta.delete().where(state_meta.c.key == _OFFERED))
    conn.execute(asks.delete().where(asks.c.binding == binding))
    conn.execute(keys.delete().where(keys.c.binding == binding))


def way(conn, row: Mapping[str, Any], at: WebAuthnRpContext) -> str | None:
    """Whether the waiting page has this way: ``ask``, ``spent`` after too many wrong answers, or None. For the owner's own account only."""
    if row["standing"] != device_guard.WAITING or row["subject"] != device_guard.owner_of(conn) or not _counts(_his(conn, row["binding"], row["subject"]), at):
        return None
    return "spent" if (conn.scalar(select(func.sum(asks.c.wrong)).where(asks.c.about == row["key"])) or 0) >= MOST_WRONG else "ask"


def ask(conn, *, binding: str, about: str, browser: str, now: int) -> str:
    """The bytes of a question good once and for five minutes. ``about``: a waiting request, or MAKE and TOUCH. ``browser``: who brings the answer.

    Those that are over go, but for the wrong answers of a request that still waits: they go on being counted."""
    waits = select(known.c.key).where(known.c.standing == device_guard.WAITING)
    conn.execute(asks.delete().where(asks.c.until <= now, or_(asks.c.wrong == 0, asks.c.about.not_in(waits))))
    older = select(asks.c.key).where(asks.c.about == about, asks.c.browser == browser, asks.c.wrong == 0).order_by(asks.c.until.desc(), asks.c.key)
    conn.execute(asks.delete().where(asks.c.key.in_(older.limit(-1).offset(MOST_OPEN - 1))))
    raw = secrets.token_bytes(32)
    conn.execute(asks.insert().values(key=secrets.token_hex(16), about=about, binding=binding, challenge=challenge_hash(raw), browser=browser,
                                      until=now + ASK_SECONDS, wrong=0))
    return text(raw)


def asked(conn, binding: str, credential: Any) -> Mapping[str, Any] | None:
    """The open question this answers. Nothing else of the answer is believed before the signature is checked."""
    try:
        challenge = challenge_hash(b64decode(json.loads(b64decode(credential["response"]["clientDataJSON"]))["challenge"]))
    except _BROKEN:
        return None
    return conn.execute(select(asks).where(asks.c.challenge == challenge, asks.c.binding == binding)).mappings().first()


def settle(conn, *, binding: str, subject: str, at: WebAuthnRpContext, browser: str, credential: Any, now: int) -> str:
    """The owner, where he is in, has made his key or touched the one that was stopped.

    ``made``, ``counts``: it lets in a new device from now on; ``late``: its question is gone, too old or was another's; ``wrong``."""
    question = asked(conn, binding, credential)
    if question is None or question["browser"] != browser or (do := question["about"]) not in (MAKE, TOUCH):
        return "late"
    _spend(conn, question)
    if question["until"] <= now:
        return "late"
    if do == TOUCH:
        key = _his(conn, binding, subject)
        if key is None or key["address"] != at.rp_id or (count := _touched(key, credential, question["challenge"], at)) is None:
            return "wrong"
        conn.execute(keys.update().where(keys.c.key == key["key"]).values(sign_count=count, used_at=now, stopped=None))
        keeper = key["keeper"]
    else:
        try:
            made = verify_registration(credential, expected_challenge_hash=question["challenge"], expected_origin=at.origin, rp_id=at.rp_id)
            said = credential["response"].get("transports")
            keeper = passkey_provider(made, [each for each in said if isinstance(each, str)] if isinstance(said, list) else [])
        except _BROKEN:
            return "wrong"
        conn.execute(keys.delete().where(keys.c.binding == binding))
        conn.execute(keys.insert().values(key=secrets.token_hex(16), binding=binding, subject=subject, address=at.rp_id, credential_id=made.credential_id,
                                          public_key=made.public_key, alg=made.alg, sign_count=made.sign_count, keeper=keeper, made_at=now))
    device_activity.record(conn, kind="passkeyCounts", binding=binding, subject=None, device="host", now=now, name=keeper)
    return "counts" if do == TOUCH else "made"


def prove(conn, *, binding: str, at: WebAuthnRpContext, browser: str, credential: Any, now: int) -> str:
    """The touch of a device that waits.

    ``yes``: its request is let in. ``again``: this answer was not good, ``spent``: nor will another be. ``late``: nothing was judged, there is no
    open question of this browser. Anything else: what became of the request meanwhile, as the waiting page reads it too; a no wins here as well."""
    question = asked(conn, binding, credential)
    row = device_guard.by_key(conn, binding, question["about"]) if question and question["browser"] == browser else None
    if row is None:
        return "late"
    about, key = row["key"], _his(conn, binding, row["subject"])
    if min(question["until"], row["waits_until"] or question["until"]) <= now or (stands := way(conn, row, at)) is None and row["standing"] == device_guard.WAITING:
        _spend(conn, question)
        return "late"
    if stands != "ask":
        _spend(conn, question)
        return stands or device_guard.state_of(row, now)
    count = _touched(key, credential, question["challenge"], at)
    _spend(conn, question, wrong=count is None)
    if count is None:
        return "spent" if way(conn, row, at) == "spent" else "again"
    conn.execute(keys.update().where(keys.c.key == key["key"]).values(sign_count=count, used_at=now))
    return device_guard.answer(conn, binding=binding, key=about, yes=True, by="passkey", device=None, actor="passkey", actor_subject=row["subject"], now=now)


def _spend(conn, question: Mapping[str, Any], *, wrong: bool = False) -> None:
    mine = asks.c.key == question["key"]
    conn.execute(asks.update().where(mine).values(challenge=None, wrong=1) if wrong else asks.delete().where(mine))


def _touched(key: Mapping[str, Any], credential: Any, challenge: str, at: WebAuthnRpContext) -> int | None:
    """Its counter, where this key signed this question on this Avibe's own page, with the person verified."""
    try:
        return verify_assertion(credential, credential_id=key["credential_id"], public_key=key["public_key"], alg=key["alg"], stored_sign_count=key["sign_count"],
                                expected_challenge_hash=challenge, expected_origin=at.origin, rp_id=at.rp_id).sign_count
    except _BROKEN:
        return None
