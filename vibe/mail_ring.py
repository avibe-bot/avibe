"""A mail ring is only a hint. No request can populate or refresh the key set."""

from __future__ import annotations

import asyncio
import base64
import json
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


def _binding() -> MailScope | None:
    from config.paths import get_sqlite_state_path

    if not get_sqlite_state_path().is_file():
        return None
    from core.mail import mailbox_enabled
    from storage.db import get_cached_sqlite_engine

    engine = get_cached_sqlite_engine(read_only=True, binding_read=True)
    with engine.connect() as conn:
        if not mailbox_enabled(conn):
            return None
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
        if (reset_in_progress() or not mailbox_enabled(conn)
                or pairing_retired(conn, binding=binding.device_binding, epoch=binding.pairing_epoch)):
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
        bearer = length = None
        for name, value in scope["headers"]:
            name = name.lower()
            if name == b"authorization":
                if bearer is not None:
                    return False
                bearer = value
            elif name == b"content-length":
                if length is not None or value != b"0":
                    return False
                length = value
            elif name == b"transfer-encoding":
                return False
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
        self._thread = threading.Thread(target=self._run, daemon=True, name="mail-ring")

    def start(self) -> None:
        self._thread.start()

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
        keys = self._keys
        if keys is None or not keys.accepts(scope):
            return False
        with self._lock:
            if self._closed or self._keys is not keys:
                return False
            if not self._pending:
                self._pending = keys, Future(), time.monotonic() + 1
                self._event.set()
            current, result, deadline = self._pending
        if current is not keys:
            return False
        try:
            return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(result)), deadline - time.monotonic())
        except asyncio.TimeoutError:
            return False

    def _current(self, keys: _Keys) -> bool:
        try:
            return keys is self._keys and keys.binding == _binding() and not self._closed
        except Exception:
            return False

    def _refresh(self, now: float) -> None:
        # Only the timer calls this method, even after a miss or a new kid.
        try:
            binding = _binding()
            keys = self._keys
            if binding and keys and keys.binding == binding and now < keys.until:
                return
            self._keys = None
            if not binding or self._closed:
                return
            import jwt
            from core.mail_relay import RelayStop, sign_in_keys

            with self._lock:
                if self._closed:
                    return
                self._transport = RelayStop()
            entries = sign_in_keys(binding.backend_origin, self._transport, lambda: not self._closed and binding == _binding())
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
                with self._lock:
                    if not self._closed:
                        self._keys = _Keys(binding, public, now + _REFRESH)
        except Exception:
            self._keys = None
        finally:
            self._transport = None

    def _run(self) -> None:
        from vibe.connection_settings import suspend_elapsed

        check_at = wake_at = 0
        trailing = None
        while True:
            self._event.clear()
            if self._closed:
                return
            now = suspend_elapsed()
            if now >= check_at:
                self._refresh(now)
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
            if trailing and now >= wake_at:
                from vibe.internal_client import wake_mail_exchange

                if (admitted or self._current(trailing)) and not self._closed:
                    wake_mail_exchange()
                    wake_at = suspend_elapsed() + 5
                trailing = None
            due = min(check_at, wake_at) if trailing else check_at
            self._event.wait(max(0, due - suspend_elapsed()))
