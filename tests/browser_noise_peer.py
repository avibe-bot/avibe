"""Independent initiator for the hermetic browser-channel tests."""

import hashlib
import hmac

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _derive(salt, material):
    key = hmac.digest(salt, material, "sha256")
    first = hmac.digest(key, b"\x01", "sha256")
    return first, hmac.digest(key, first + b"\x02", "sha256")


class NoiseInitiator:
    def __init__(self, responder_static: bytes, *, prologue: bytes = b"avibe.browser.v2", ephemeral=None):
        self._static = X25519PublicKey.from_public_bytes(responder_static)
        self._ephemeral = ephemeral or X25519PrivateKey.generate()
        self._ck = b"Noise_NK_25519_AESGCM_SHA256".ljust(32, b"\0")
        self._h = hashlib.sha256(self._ck + prologue).digest()
        self._mix(responder_static)
        self.send_nonce = 0
        self.receive_nonce = 0

    def _mix(self, value):
        self._h = hashlib.sha256(self._h + value).digest()

    def write_handshake(self, payload=b""):
        public = self._ephemeral.public_key().public_bytes_raw()
        self._mix(public)
        self._ck, key = _derive(self._ck, self._ephemeral.exchange(self._static))
        encrypted = AESGCM(key).encrypt(bytes(12), payload, self._h)
        self._mix(encrypted)
        return public + encrypted

    def read_handshake(self, response):
        public, encrypted = response[:32], response[32:]
        self._mix(public)
        shared = self._ephemeral.exchange(X25519PublicKey.from_public_bytes(public))
        self._ck, key = _derive(self._ck, shared)
        payload = AESGCM(key).decrypt(bytes(12), encrypted, self._h)
        self._mix(encrypted)
        send, receive = _derive(self._ck, b"")
        self._send, self._receive = AESGCM(send), AESGCM(receive)
        return payload

    @property
    def handshake_hash(self):
        return self._h

    def encrypt(self, payload):
        packet = self._send.encrypt(self.send_nonce.to_bytes(12, "big"), payload, b"")
        self.send_nonce += 1
        return packet

    def decrypt(self, packet):
        payload = self._receive.decrypt(self.receive_nonce.to_bytes(12, "big"), packet, b"")
        self.receive_nonce += 1
        return payload


def respond_in_fixture(static, flight1, *, ephemeral=None):
    """Synthetic helper stand-in for tests of the Python transport and account flow."""
    chaining = b"Noise_NK_25519_AESGCM_SHA256".ljust(32, b"\0")
    transcript = hashlib.sha256(chaining + b"avibe.browser.v2").digest()

    def mix(value):
        nonlocal transcript
        transcript = hashlib.sha256(transcript + value).digest()

    mix(static.public_key().public_bytes_raw())
    initiator = X25519PublicKey.from_public_bytes(flight1[:32])
    mix(flight1[:32])
    chaining, key = _derive(chaining, static.exchange(initiator))
    if AESGCM(key).decrypt(bytes(12), flight1[32:], transcript):
        raise ValueError("Fixture requires an empty first payload")
    mix(flight1[32:])
    ephemeral = ephemeral or X25519PrivateKey.generate()
    responder = ephemeral.public_key().public_bytes_raw()
    mix(responder)
    chaining, key = _derive(chaining, ephemeral.exchange(initiator))
    tag = AESGCM(key).encrypt(bytes(12), b"", transcript)
    receive, send = _derive(chaining, b"")
    return responder + tag, receive, send
