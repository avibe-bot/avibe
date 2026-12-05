"""Opt-in managed bootstrap. The only plaintext copy belongs to this listener."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
from uuid import uuid4

from .provision import websocket_address

API_VERSION = 1
WINDOW_SECONDS = 120


def _current(row, attempt_id):
    attempt = row.get("attempt")
    if not attempt or attempt["id"] != attempt_id:
        raise ValueError("attempt_changed")
    return attempt


def _end(pairing, row, attempt):
    if attempt["closed"]:
        return
    if not attempt["offered"] and row["generation"] == attempt["generation"]:
        pairing._write({"enabled": False, "generation": row["generation"] + 1})
    else:
        attempt["closed"] = True
        pairing._write(row)


def close_attempt(pairing, attempt_id):
    """Cancel exactly the observed attempt, never unpair a possible recipient."""
    with pairing._locked():
        row = pairing._read()
        _end(pairing, row, _current(row, attempt_id))


def _has_listener(pairing):
    # A later ordinary listener may own serve.lock. Only the original process
    # holds this separate lock, which the kernel drops on crash, even on reboot.
    import fcntl

    try:
        with (pairing.root / "attempt.lock").open("rb") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def attempt_status(pairing):
    """Read-only public projection. Do not expose the internal row or file paths."""
    with pairing._locked():
        row = pairing._read()
        attempt = row.get("attempt")
        if not attempt:
            return None
        active = (not attempt["closed"] and row["generation"] == attempt["generation"]
                  and attempt["until"] is not None and time.monotonic() < attempt["until"] and _has_listener(pairing))
        return {"attempt_id": attempt["id"], "open": active,
                "expires_at": attempt["expires_at"] if active else None,
                "confirmed_at": attempt["confirmed_at"], "host": attempt["host"], "port": attempt["port"]}


def confirm(pairing, device_id, authorization, generation):
    """Call only at an already-authenticated endpoint's successful admission."""
    with pairing._locked():
        row = pairing._read()
        attempt = row.get("attempt")
        if (attempt and attempt["offered"] and attempt["confirmed_at"] is None
                and row["generation"] == generation and row["enabled"]
                and pairing._matches(row, device_id, authorization)):
            # Stop/start can change the listener generation without rotating a
            # credential. This is still proof for THIS row, not a prior binding.
            attempt.update(confirmed_at=time.time(), closed=True)
            pairing._write(row)


class ManagedWindow:
    """Created by the sole serve.lock holder, for a previously unpaired store."""

    def __init__(self, pairing, *, device_id, bot, bind, port):
        import fcntl

        self.url = f"ws://{bind}:{port}/device/ws"
        websocket_address(self.url)
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", device_id):
            raise ValueError("invalid_device_id")
        pairing.validate_bot(bot)
        self.pairing = pairing
        self.id = uuid4().hex
        self.device_id = device_id
        self.token = secrets.token_urlsafe(32)
        self.fd = None
        with pairing._locked():
            row = pairing._read()
            if row.get("device_id"):
                raise ValueError("revoke_existing_device_first")
            fd = os.open(pairing.root / "attempt.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                gen = row.get("generation", 0) + 1
                attempt = {"id": self.id, "generation": gen, "closed": False, "offered": False,
                           "confirmed_at": None, "expires_at": None, "until": None, "host": bind, "port": port}
                pairing._write({"device_id": device_id, "name": "Vibey", "bot": bot,
                                "generation": gen, "enabled": True, "attempt": attempt,
                                "digest": hashlib.sha256(self.token.encode()).hexdigest()})
                self.fd = fd
            finally:
                if self.fd is None:
                    os.close(fd)

    def ready(self):
        """Start the clock only after the selected endpoint bound successfully."""
        with self.pairing._locked():
            row = self.pairing._read()
            attempt = _current(row, self.id)
            if attempt["closed"] or attempt["until"] is not None or attempt["generation"] != row["generation"]:
                raise ValueError("attempt_changed")
            attempt.update(until=time.monotonic() + WINDOW_SECONDS, expires_at=time.time() + WINDOW_SECONDS)
            self.pairing._write(row)

    def response(self, device_id):
        if self.token is None or device_id != self.device_id:
            return None
        with self.pairing._locked():
            row = self.pairing._read()
            attempt = row.get("attempt", {})
            if (attempt.get("id") != self.id or attempt["closed"] or row["generation"] != attempt["generation"]
                    or not row["enabled"] or attempt["until"] is None or time.monotonic() >= attempt["until"]):
                return None
            if not attempt["offered"]:
                attempt["offered"] = True
                self.pairing._write(row)
            return {"websocket": {"url": self.url, "version": 2, "token": self.token}}

    def tick(self):
        if self.fd is not None and not (attempt_status(self.pairing) or {}).get("open"):
            self.close()

    def close(self):
        self.token = None
        if self.fd is not None:
            try:
                try:
                    close_attempt(self.pairing, self.id)
                except ValueError as error:
                    if error.args != ("attempt_changed",):
                        raise
            finally:
                os.close(self.fd)
                self.fd = None
