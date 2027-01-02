"""The v1 direct key statement. No clock, storage, address or transport policy."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import asdict, dataclass
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PREFIX = b"avibe-home-statement-v1\n"
LIFETIME = 86400
MAX_TIME = 2**53 - 1


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(value: str, length: int | None = None) -> bytes:
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("invalid encoding")
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if (length is not None and len(raw) != length) or _encode(raw) != value:
        raise ValueError("invalid encoding")
    return raw


@dataclass(frozen=True)
class Statement:
    instance_id: str
    endpoint_id: str
    tls_spki_sha256: tuple[str, ...]
    issued_at: int
    expires_at: int

    def __post_init__(self) -> None:
        if (not isinstance(self.instance_id, str) or not self.instance_id.strip()
                or not isinstance(self.endpoint_id, str) or not re.fullmatch('[0-9a-f]{64}', self.endpoint_id)
                or type(self.issued_at) is not int or type(self.expires_at) is not int
                or not 0 <= self.issued_at < self.expires_at <= MAX_TIME
                or self.expires_at - self.issued_at > LIFETIME
                or len(self.tls_spki_sha256) not in (1, 2) or len(set(self.tls_spki_sha256)) != len(self.tls_spki_sha256)):
            raise ValueError("invalid statement")
        for fingerprint in self.tls_spki_sha256:
            _decode(fingerprint, 32)

    def sign(self, key: Ed25519PrivateKey) -> dict[str, str]:
        payload = PREFIX + json.dumps(asdict(self), separators=(',', ':')).encode('utf-8')
        return {"payload": _encode(payload), "signature": _encode(key.sign(payload)),
                "public_key": _encode(key.public_key().public_bytes_raw())}


@dataclass(frozen=True)
class Verified:
    fields: Statement
    time: Literal['in_time', 'not_yet', 'expired']


def _reject_constant(value: str) -> None:
    raise ValueError('non-JSON constant')


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate name')
    return result


def verify(statement: dict, *, public_key: str, instance_id: str, now: int) -> Verified | None:
    """None means invalid, never merely out of time. The caller supplies the trusted public key."""
    try:
        if type(now) is not int or not 0 <= now <= MAX_TIME or statement['public_key'] != public_key:
            return None
        key = Ed25519PublicKey.from_public_bytes(_decode(public_key, 32))
        payload = _decode(statement['payload'])
        key.verify(_decode(statement['signature'], 64), payload)
        if not payload.startswith(PREFIX):
            return None
        data = json.loads(payload[len(PREFIX):].decode('utf-8'), object_pairs_hook=_unique, parse_constant=_reject_constant)
        if data['instance_id'] != instance_id or not isinstance(data['tls_spki_sha256'], list):
            return None
        fields = Statement(instance_id, data['endpoint_id'], tuple(data['tls_spki_sha256']),
                           data['issued_at'], data['expires_at'])
    except (InvalidSignature, KeyError, TypeError, ValueError, RecursionError):
        return None
    return Verified(fields, 'not_yet' if now < fields.issued_at else 'expired' if now >= fields.expires_at else 'in_time')
