"""Tell the owner about a device that signed in for the first time, or waits for a yes: one notice on his devices, one mail.

The sign-in leaves both as one row in its own transaction and never waits for them. The notice goes out from here; the
mail goes through avibe.bot, which knows the owner's address and decides the words. What is said is what this instance
wrote down itself. ``docs/plans/new-device-sign-in.md``.
"""

from __future__ import annotations

from datetime import datetime
from functools import cache
import json
import logging
from pathlib import Path
import time

from sqlalchemy import func, select

from storage import device_guard, known_devices
from storage.db import get_cached_sqlite_engine
from storage.models import remote_known_devices as known
from storage.models import remote_new_device_mails as mails

logger = logging.getLogger(__name__)

LEASE = 60
# A mail about a sign-in of the day before yesterday still says something; later the list of devices says it better.
MAX_AGE = 2 * 86400
_BACKOFF = (60, 300, 1800, 7200, 28800)
_FALLBACK = 30
_wake = None


def notify_committed() -> None:
    """A hint of this process only. A lost one costs at most the fallback scan."""
    if _wake is not None:
        loop, event = _wake
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # The UI loop shut down after the commit.
            pass


def delay() -> float:
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        due = conn.scalar(select(func.min(mails.c.next_at)))
    return _FALLBACK if due is None else min(_FALLBACK, max(0, due - time.time()))


def _claim(epoch, now):
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if conn.execute(mails.delete().where(mails.c.created_at <= now - MAX_AGE)).rowcount:
            logger.warning("a mail about a new device could not be sent within two days and is let go")
        if epoch:
            conn.execute(mails.delete().where(mails.c.epoch != epoch))
        row = conn.execute(select(mails).where(mails.c.next_at <= now).order_by(mails.c.next_at, mails.c.created_at).limit(1)).mappings().first()
        if row is None:
            return None
        device = conn.execute(select(known).where(known.c.key == row["device_key"])).mappings().first()
        # What it would say is not true any more: the device is gone, or somebody has answered.
        if device is None or device["standing"] == known_devices.GONE or (
                row["kind"] == "asks" and (device["standing"] != device_guard.WAITING or device["waits_until"] <= now)):
            conn.execute(mails.delete().where(mails.c.id == row["id"]))
            return None
        if row["kind"] == "asks" and not row["rung"]:
            if (later := device_guard.rings_at(conn, device["subject"], now)) > now:
                conn.execute(mails.update().where(mails.c.id == row["id"]).values(next_at=later))
                return None
            device_guard.rang(conn, device["subject"], now)
        # Marked before it rings: cut in between it has not rung, which is better than twice.
        conn.execute(mails.update().where(mails.c.id == row["id"]).values(attempts=row["attempts"] + 1, next_at=now + LEASE, rung=1))
        return row, device


def _settle(row, answer, now):
    status, wait = answer if answer else (None, None)
    with get_cached_sqlite_engine().begin() as conn:
        mine = (mails.c.id == row["id"], mails.c.attempts == row["attempts"] + 1)
        # Refused for good: the same words would be refused again. Anything else may pass, a changing secret included.
        if status is not None and (200 <= status < 300 or status in (400, 413, 415, 422)):
            conn.execute(mails.delete().where(*mine))
            if status >= 300:
                logger.warning("the mail about a new device was refused (%s)", status)
            return
        pause = _BACKOFF[min(row["attempts"], len(_BACKOFF) - 1)]
        if status == 429 and wait and wait.isdecimal():
            pause = max(pause, min(int(wait), MAX_AGE))
        conn.execute(mails.update().where(*mine).values(next_at=now + pause))


@cache
def _country_names() -> dict[str, list[str]]:
    """``[English, Chinese]`` by code, as ``Intl.DisplayNames`` has them, which the pages and the mail ask."""
    return json.loads((Path(__file__).parent / "data" / "country_names.json").read_text(encoding="utf-8"))


def _ring(device, kind, language) -> None:
    from core.web_push_notifications import push_new_device
    from vibe.i18n import t

    clock = datetime.fromtimestamp(device["first_at"]).strftime("%H:%M")
    names = _country_names().get(device["country"] or "")
    line = t("newDevice.line" if names else "newDevice.linePlain", language, device=device["display_name"] or t("newDevice.unknown", language),
             time=clock, **({"country": names[language == "zh"]} if names else {}))
    key, asks = device["key"], kind == "asks"

    def still_there() -> bool:
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            standing = conn.scalar(select(known.c.standing).where(known.c.key == key))
        return standing == device_guard.WAITING if asks else standing not in (None, known_devices.GONE)

    push_new_device(t("newDevice.asks" if asks else "newDevice.signedIn", language), line, key, still_there)


def _words(row, device, language):
    offset = datetime.fromtimestamp(device["first_at"]).astimezone().utcoffset()
    return {
        "id": row["id"], "kind": row["kind"], "locale": "zh" if language == "zh" else "en", "token": row["token"],
        "device": (device["display_name"] or "")[:400], "account": device["email"], "at": device["first_at"],
        "utc_offset_minutes": int(offset.total_seconds() // 60) if offset else 0,
        "country": device["country"], "ip": device["ip"], "seen": device["via"],
    }


def run_once(load_config) -> None:
    from vibe.account_session_revoke import pairing_epoch, post_once
    from vibe.binding_admission import reset_in_progress
    from vibe.system_secrets import remote_config_lock, request_credentials

    now = int(time.time())
    # What another pairing left is dropped here: the config is read and the claim written on one side of its publication.
    with remote_config_lock():
        if reset_in_progress():
            return
        config = load_config()
        epoch = pairing_epoch(config)
        job = _claim(epoch, now)
    if job is None:
        return
    row, device = job
    if not row["rung"]:
        try:
            _ring(device, row["kind"], config.language if config else "en")
        except Exception:
            logger.warning("the notice about a new device could not be sent", exc_info=True)
    credentials = request_credentials(config.remote_access.vibe_cloud) if config and epoch == row["epoch"] else None
    if credentials:
        answer = post_once(credentials, "/new-device", _words(row, device, config.language),
                           lambda response: (response.status, response.getheader("Retry-After")))
        _settle(row, answer, int(time.time()))
    else:
        _settle(row, None, now)


def attach(loop, event) -> None:
    global _wake
    _wake = (loop, event)


def detach() -> None:
    global _wake
    _wake = None
