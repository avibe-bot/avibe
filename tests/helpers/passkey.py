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
    """One key. ``count``: a keeper that counts its touches; the ones of Apple and Google do not."""

    def __init__(self, *, name="confirm.avibe.bot", aaguid="fbfc3007-154e-4ecc-8c0b-6e020557d7bd", count=0):
        self.name, self.aaguid, self.count = name, bytes.fromhex(aaguid.replace("-", "")), count
        self.id, self.private, self.user = os.urandom(20), ec.generate_private_key(ec.SECP256R1()), b""

    def _data(self, flags, more=b""):
        return hashlib.sha256(self.name.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big") + more

    @staticmethod
    def _client(kind, challenge, origin, more):
        return json.dumps({"type": kind, "challenge": text(challenge), "origin": origin, "crossOrigin": False, **more}).encode()

    def made(self, challenge: bytes, user: bytes, *, origin="https://confirm.avibe.bot", flags=0x45, **more):
        self.user, point = user, self.private.public_key().public_numbers()
        public = _cbor({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")})
        data = self._data(flags, self.aaguid + len(self.id).to_bytes(2, "big") + self.id + public)
        return {"rawId": text(self.id), "type": "public-key", "response": {
            "clientDataJSON": text(self._client("webauthn.create", challenge, origin, more)), "transports": ["internal", "hybrid"],
            "attestationObject": text(_cbor({"fmt": "none", "attStmt": {}, "authData": data}))}}

    def touched(self, challenge: bytes, *, origin="https://confirm.avibe.bot", flags=0x05, user=None, **more):
        self.count += bool(self.count)
        client, data = self._client("webauthn.get", challenge, origin, more), self._data(flags)
        signature = self.private.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"rawId": text(self.id), "type": "public-key", "response": {
            "clientDataJSON": text(client), "authenticatorData": text(data), "signature": text(signature), "userHandle": text(self.user if user is None else user)}}
