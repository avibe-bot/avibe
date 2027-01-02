"""A passkey made of software, for tests: real keys, real signatures, and whatever a page claims."""
import base64
import hashlib
import json
import os
import uuid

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


def holder(name: str) -> bytes:
    return hashlib.sha256(f"avibe-new-device:{name}".encode()).digest()


class Passkey:
    """One key as a browser and its keeper give it. ``count``: a keeper that counts its touches; the ones of Apple and Google do not."""

    def __init__(self, *, name, count=0, keeper="bada5566-a7aa-401f-bd96-45619a55120d"):
        self.name, self.count, self.keeper = name, count, uuid.UUID(keeper)
        self.id, self.private = os.urandom(20), ec.generate_private_key(ec.SECP256R1())

    @property
    def public(self) -> bytes:
        point = self.private.public_key().public_numbers()
        return _cbor({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")})

    def _said(self, kind, challenge, flags, origin, more):
        self.count += bool(self.count)
        client = json.dumps({"type": kind, "challenge": text(challenge), "origin": origin or f"https://{self.name}", "crossOrigin": False, **more}).encode()
        return client, hashlib.sha256(self.name.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")

    def made(self, challenge: bytes, *, origin=None, flags=0x5D, transports=("internal", "hybrid"), **more):
        client, data = self._said("webauthn.create", challenge, flags, origin, more)
        data += self.keeper.bytes + len(self.id).to_bytes(2, "big") + self.id + self.public
        return {"rawId": text(self.id), "type": "public-key", "response": {
            "clientDataJSON": text(client), "attestationObject": text(_cbor({"fmt": "none", "attStmt": {}, "authData": data})), "transports": list(transports)}}

    def touched(self, challenge: bytes, *, origin=None, flags=0x1D, user=None, **more):
        client, data = self._said("webauthn.get", challenge, flags, origin, more)
        signature = self.private.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"rawId": text(self.id), "type": "public-key", "response": {
            "clientDataJSON": text(client), "authenticatorData": text(data), "signature": text(signature), "userHandle": text(user or holder(self.name))}}
