"""A mail ring is only a hint. No request can populate or refresh the key set."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vibe.mail_identity import MailScope

PATH = "/_avibe/mail/ring"
_REFRESH = 6 * 3600
_CHECK = 30
_SAY = 600  # Whoever finds the door can ring it all day, and writes no log with that.


class _NoMailbox(Exception):
    """Go dormant until a local change. An unpaired open mailbox is different."""


def _binding() -> MailScope | None:
    from config.paths import get_sqlite_state_path

    if not get_sqlite_state_path().is_file():
        raise _NoMailbox
    from core.mail import mailbox_enabled
    from storage.db import get_cached_sqlite_engine

    engine = get_cached_sqlite_engine(read_only=True, binding_read=True)
    with engine.connect() as conn:
        if not mailbox_enabled(conn):
            raise _NoMailbox
    from config.v2_config import V2Config
    from storage.device_registry import pairing_retired
    from vibe.binding_admission import reset_in_progress
    from vibe.mail_identity import _scope

    config = V2Config.load(recover=False)
    binding = _scope(config)
    cloud = config.remote_access.vibe_cloud
    if cloud.issuer != binding.backend_origin or cloud.jwks_uri != cloud.issuer + "/oauth/jwks.json":
        return None
    with engine.connect() as conn:
        if not mailbox_enabled(conn):
            raise _NoMailbox
        if reset_in_progress() or pairing_retired(conn, binding=binding.device_binding, epoch=binding.pairing_epoch):
            return None
    return binding


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _decode(segment: bytes) -> bytes:
    data = base64.urlsafe_b64decode(segment + b"=" * (-len(segment) % 4))
    if base64.urlsafe_b64encode(data).rstrip(b"=") != segment:
        raise ValueError
    return data


@dataclass(frozen=True)
class _Keys:
    binding: MailScope
    public: dict
    until: float

    def accepts(self, scope) -> bool:
        import jwt
        from vibe.connection_settings import suspend_elapsed

        if (scope.get("method") != "POST" or scope.get("query_string")
                or scope.get("raw_path", PATH.encode()) != PATH.encode() or suspend_elapsed() >= self.until):
            return False
        bearer = framed = None
        for name, value in scope["headers"]:
            name = name.lower()
            if name == b"authorization":
                if bearer is not None:
                    return False
                bearer = value
            elif name in (b"content-length", b"transfer-encoding"):
                # The tunnel announces the same empty body as length 0 over QUIC and as chunked over HTTP/2. It is never read.
                if framed is not None or value.lower() != (b"0" if name == b"content-length" else b"chunked"):
                    return False
                framed = value
        if not bearer or len(bearer) > 4096 or not bearer.startswith(b"Bearer "):
            return False
        try:
            token = bearer[7:]
            head, body, signature = token.split(b".")
            header = json.loads(_decode(head).decode(), object_pairs_hook=_unique)
            if (not isinstance(header, dict) or header.keys() != {"alg", "typ", "kid"}
                    or header["alg"] != "RS256" or header["typ"] != "avibe-mail-ring+jwt"):
                return False
            key = self.public[header["kid"]]
            _decode(signature)
            claims = json.loads(_decode(body).decode(), object_pairs_hook=_unique)
            if (not isinstance(claims, dict) or claims.keys() != {"iss", "aud", "iat", "exp"}
                    or type(claims["iat"]) is not int or type(claims["exp"]) is not int
                    or claims["exp"] != claims["iat"] + 300):
                return False
            jwt.decode(token, key, algorithms=["RS256"], audience=self.binding.instance_id,
                       issuer=self.binding.backend_origin, leeway=60, options={"strict_aud": True})
            return True
        except (jwt.PyJWTError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return False


class MailRing:
    """One UI lifespan. Only a verified ring can ask the worker for live admission.

    Requests share one pending check. The lock protects the handoff only: no
    database, configuration, socket, validation or future completion under it.
    """

    def __init__(self):
        self._keys: _Keys | None = None
        self._pending: tuple[_Keys, Future, float] | None = None
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._closed = False
        self._transport = None
        self._fetcher: threading.Thread | None = None
        self._binding: MailScope | None = None
        self._fetch_at = 0.0
        self._retry = 30
        self._thread: threading.Thread | None = None
        self._nudged = self._edited = False
        self._refused: dict[str, int] = {}  # Since the last line about it, by why.

    def start(self) -> None:
        self.nudge()

    def nudge(self, *, wake: bool = False) -> None:
        """Re-read local admission. Only committed edits also prompt reconciliation."""
        with self._lock:
            if self._closed:
                return
            self._edited |= wake
            self._nudged = True
            if self._thread is not None:
                self._event.set()
                return
            self._thread = worker = threading.Thread(target=self._run, daemon=True, name="mail-ring")
        try:
            worker.start()
        except RuntimeError:
            with self._lock:
                self._thread = None

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            self._keys = None
            pending, self._pending = self._pending, None
            transport = self._transport
        if transport:
            transport.set()
        if pending:
            pending[1].set_result(False)
        self._event.set()

    async def accept(self, scope) -> bool:
        why = await self._why_not(scope)
        if why:
            with self._lock:
                self._refused[why] = self._refused.get(why, 0) + 1
        return not why

    async def _why_not(self, scope) -> str | None:
        """None: it was taken. Else in one word why a letter that lies at avibe.bot has to wait for the clock."""
        keys = self._keys
        if keys is None:
            return "no keys yet"
        if not keys.accepts(scope):
            return "not from avibe.bot"
        with self._lock:
            if self._closed or not self._keys or self._keys.binding != keys.binding:
                return "pairing changes"
            if not self._pending:
                self._pending = keys, Future(), time.monotonic() + 1
                self._event.set()
            current, result, deadline = self._pending
        if current.binding != keys.binding:
            return "pairing changes"
        try:
            return None if await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(result)), deadline - time.monotonic()) else "pairing changes"
        except asyncio.TimeoutError:
            return "too busy"

    def _say(self, now: float, said_at: float) -> float:
        """One line for all that was refused, at most every ten minutes. When it was written last."""
        if now < said_at + _SAY:
            return said_at
        with self._lock:
            refused, self._refused = self._refused, {}
        if not refused:
            return said_at
        logging.getLogger(__name__).info("Mail ring not taken: %s", ", ".join(f"{why} ({n})" for why, n in sorted(refused.items())))
        return now

    def _current(self, keys: _Keys) -> bool:
        try:
            current = self._keys
            return bool(current and keys.binding == current.binding == _binding() and not self._closed)
        except Exception:
            return False

    def _refresh(self, now: float) -> bool:
        # Called only on startup, timer or a local change. A ring never nudges.
        try:
            binding = _binding()
        except _NoMailbox:
            with self._lock:
                self._keys = self._binding = None
                transport = self._transport
            if transport:
                transport.set()
            return False
        except Exception:
            binding = None
        cancel = None
        with self._lock:
            if self._closed:
                return False
            if self._binding != binding:
                cancel = self._transport
                self._binding = binding
                self._fetch_at = 0
                self._retry = 30
                self._keys = None
            if self._keys and now >= self._keys.until:
                self._keys = None
            busy = self._transport is not None or now < self._fetch_at
        if cancel:
            cancel.set()
        if not binding or busy:
            return True
        from core.mail_relay import RelayStop

        # Keep serving the previous set during a slow refresh. Only one
        # bounded key request can be in flight, independent of wake IPC.
        stop = RelayStop()
        with self._lock:
            if self._closed:
                return False
            self._transport = stop
        self._fetcher = threading.Thread(target=self._fetch, args=(binding, now, stop), daemon=True, name="mail-ring-keys")
        try:
            self._fetcher.start()
        except RuntimeError:
            with self._lock:
                if self._transport is stop:
                    self._transport = None
        return True

    def _fetch(self, binding: MailScope, now: float, stop) -> None:
        from core.mail_relay import sign_in_keys

        replacement = None
        try:
            import jwt

            if stop.is_set() or self._closed:
                return
            entries = sign_in_keys(binding.backend_origin, stop, lambda: not self._closed and binding == _binding())
            public = {}
            seen = set()
            for jwk in entries:
                if jwk.keys() & {"d", "p", "q", "dp", "dq", "qi", "oth", "k"}:
                    return
                kid = jwk.get("kid")
                if not isinstance(kid, str) or not kid:
                    continue
                if kid in seen:
                    return
                seen.add(kid)
                if jwk.get("kty") != "RSA" or jwk.get("alg") != "RS256" or jwk.get("use") != "sig":
                    continue
                public[kid] = jwt.PyJWK.from_dict(jwk, algorithm="RS256").key
            if public and binding == _binding():
                replacement = _Keys(binding, public, now + _REFRESH)
        except Exception:
            pass  # Retry on the timer, never on a request.
        finally:
            with self._lock:
                if self._transport is stop:
                    self._transport = None
                if not self._closed and not stop.is_set() and binding == self._binding:
                    if replacement:
                        self._keys = replacement
                        self._fetch_at = replacement.until - 3600
                        self._retry = 30
                    else:
                        self._fetch_at = now + self._retry
                        self._retry = min(300, 2 * self._retry) if self._retry < 120 else 300
                elif not self._closed and self._binding and self._thread and not self._fetch_at:
                    # A replacement pairing or close/reopen raced the old request.
                    self._nudged = True
                    self._event.set()

    def _run(self) -> None:
        from vibe.connection_settings import suspend_elapsed

        check_at = wake_at = 0
        said_at = -_SAY
        trailing = None
        while True:
            with self._lock:
                self._event.clear()
                if self._closed:
                    return
                nudged, self._nudged = self._nudged, False
                edited, self._edited = self._edited, False
            now = suspend_elapsed()
            said_at = self._say(now, said_at)
            if nudged or now >= check_at:
                active = self._refresh(now)
                if edited and not self._closed:
                    # Even a last close must wake the controller to withdraw.
                    from vibe.internal_client import wake_mail_exchange

                    wake_mail_exchange()
                if not active:
                    with self._lock:
                        # A local open racing the last read must not lose its
                        # nudge between the worker's decision and its exit.
                        if self._nudged:
                            continue
                        self._thread = None
                        pending, self._pending = self._pending, None
                    if pending:
                        pending[1].set_result(False)
                    return
                check_at = now + _CHECK
            with self._lock:
                pending, self._pending = self._pending, None
            admitted = False
            if pending:
                keys, result, deadline = pending
                admitted = self._current(keys) and time.monotonic() < deadline
                result.set_result(admitted)
                if admitted:
                    trailing = keys
            if trailing and suspend_elapsed() >= wake_at:
                from vibe.internal_client import wake_mail_exchange

                if (admitted or self._current(trailing)) and not self._closed:
                    logging.getLogger(__name__).info("Mail ring: something waits at avibe.bot")
                    wake_mail_exchange()
                    wake_at = suspend_elapsed() + 5
                trailing = None
            due = min(check_at, wake_at) if trailing else check_at
            self._event.wait(max(0, due - suspend_elapsed()))
