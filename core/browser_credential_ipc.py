"""Single-use credential envelopes for the private browser admission IPC."""

import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from core.mobile_health_contract import MobileError

_SUITE = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
_CONTEXT = b"avibe.browser.account-ticket.ipc.v1"
_TTL = 5
_MAX_PENDING = 32


def seal_credential(recipient: str, credential: str) -> str:
    public_key = X25519PublicKey.from_public_bytes(bytes.fromhex(recipient))
    return _SUITE.encrypt(credential.encode("ascii"), public_key, info=_CONTEXT).hex()


class CredentialEnvelopes:
    """Controller-owned recipients, kept only in memory until used or expired."""

    def __init__(self):
        self._pending: dict[str, tuple[float, X25519PrivateKey]] = {}

    def issue(self) -> str:
        now = time.monotonic()
        self._pending = {key: entry for key, entry in self._pending.items() if entry[0] > now}
        if len(self._pending) >= _MAX_PENDING:
            raise MobileError("authorization_unavailable", 503)
        private_key = X25519PrivateKey.generate()
        recipient = private_key.public_key().public_bytes_raw().hex()
        self._pending[recipient] = (now + _TTL, private_key)
        return recipient

    def open_once(self, recipient: str, sealed: str) -> str:
        if not isinstance(recipient, str) or not isinstance(sealed, str):
            raise MobileError("invalid_frame")
        entry = self._pending.pop(recipient, None)
        if entry is None or entry[0] <= time.monotonic():
            raise MobileError("authorization_unavailable", 503)
        # 32-byte encapsulated key, 43-byte canonical credential and 16-byte tag.
        if len(sealed) != 2 * (32 + 43 + 16):
            raise MobileError("invalid_frame")
        try:
            return _SUITE.decrypt(bytes.fromhex(sealed), entry[1], info=_CONTEXT).decode("ascii")
        except (InvalidTag, ValueError):
            raise MobileError("invalid_frame") from None
