"""A passkey made of software, for tests: real keys, real signatures, and whatever a page claims."""
import base64
import hashlib
import json
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


def text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def raw(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _cbor(value) -> bytes:
    def head(major, count):
        return bytes([major << 5 | count]) if count < 24 else bytes([major << 5 | 24, count]) if count < 256 else bytes([major << 5 | 25]) + count.to_bytes(2, "big")

    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    return head(5, len(value)) + b"".join(_cbor(key) + _cbor(each) for key, each in value.items())


class Passkey:
    """One key of an avibe.bot account. ``count``: a keeper that counts its touches; the ones of Apple and Google do not."""

    def __init__(self, *, name="avibe.bot", count=0):
        self.name, self.count = name, count
        self.id, self.private = os.urandom(20), ec.generate_private_key(ec.SECP256R1())

    @property
    def public(self) -> bytes:
        point = self.private.public_key().public_numbers()
        return _cbor({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")})

    def touched(self, challenge: bytes, *, origin="https://confirm.avibe.bot", flags=0x05, **more):
        self.count += bool(self.count)
        client = json.dumps({"type": "webauthn.get", "challenge": text(challenge), "origin": origin, "crossOrigin": False, **more}).encode()
        data = hashlib.sha256(self.name.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")
        signature = self.private.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"rawId": text(self.id), "type": "public-key", "response": {
            "clientDataJSON": text(client), "authenticatorData": text(data), "signature": text(signature)}}


class Account:
    """What avibe.bot says of an owner's passkeys. ``down``: it does not answer."""

    def __init__(self, owner="owner"):
        self.owner, self.held, self.down, self.asked = owner, {}, False, 0

    def add(self, *keys, name="1Password"):
        self.held.update({key.id: {"credential_id": text(key.id), "public_key": text(key.public), "name": name, "created_at": "2026-11-07T04:00:00.000Z"} for key in keys})
        return keys[0]

    def answer(self):
        self.asked += 1
        if self.down:
            raise RuntimeError("resource_acl_device_unavailable")
        return {"owner_subject": self.owner, "passkeys": list(self.held.values())}
