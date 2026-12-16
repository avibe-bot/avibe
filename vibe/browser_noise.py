"""Fixed Noise NK responder for the browser channel (Noise revision 34)."""

from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SUBPROTOCOL = "avibe.browser.v2"
PATTERN = b"Noise_NK_25519_AESGCM_SHA256"
MAX_MESSAGE_BYTES = 65535
_KEY_BYTES = 32
_TAG_BYTES = 16
MAX_PLAINTEXT_BYTES = MAX_MESSAGE_BYTES - _TAG_BYTES
_HANDSHAKE_BYTES = _KEY_BYTES + _TAG_BYTES
_ZERO_NONCE = bytes(12)
_RESERVED_NONCE = (1 << 64) - 1


class InvalidBrowserTransport(ValueError):
    """The socket cannot continue after a transport failure."""


def _sha256(data: bytes) -> bytes:
    digest = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return digest.finalize()


def _hkdf2(chaining_key: bytes, material: bytes) -> tuple[bytes, bytes]:
    # Noise HKDF with two output blocks (section 4.3) is RFC 5869 with empty info.
    output = HKDF(hashes.SHA256(), length=64, salt=chaining_key, info=b"").derive(material)
    return output[:32], output[32:]


class _CipherState:
    def __init__(self, key: bytes):
        self._cipher = AESGCM(key)
        self._nonce = 0

    def _nonce_bytes(self) -> bytes:
        if self._nonce >= _RESERVED_NONCE:
            raise InvalidBrowserTransport
        return bytes(4) + self._nonce.to_bytes(8, "big")

    def encrypt(self, plaintext: bytes) -> bytes:
        packet = self._cipher.encrypt(self._nonce_bytes(), plaintext, b"")
        self._nonce += 1
        return packet

    def decrypt(self, packet: bytes) -> bytes:
        plaintext = self._cipher.decrypt(self._nonce_bytes(), packet, b"")
        self._nonce += 1
        return plaintext


@dataclass(frozen=True, repr=False)
class _HandshakeResult:
    response: bytes
    received_payload: bytes
    handshake_hash: bytes
    receive: _CipherState
    send: _CipherState


def _respond(
    static: X25519PrivateKey,
    request: bytes,
    *,
    prologue: bytes,
    response_payload: bytes = b"",
    ephemeral: X25519PrivateKey | None = None,
) -> _HandshakeResult:
    """Process the two NK flights. The public adapter fixes empty payloads."""
    # InitializeSymmetric, MixHash(prologue), and the responder's `s` pre-message.
    chaining_key = PATTERN.ljust(32, b"\0")
    transcript = _sha256(chaining_key + prologue)
    transcript = _sha256(transcript + static.public_key().public_bytes_raw())

    # Initiator -> responder: e, es, payload. MixKey resets the cipher nonce.
    initiator_public, tag_and_payload = request[:_KEY_BYTES], request[_KEY_BYTES:]
    initiator = X25519PublicKey.from_public_bytes(initiator_public)
    transcript = _sha256(transcript + initiator_public)
    chaining_key, key = _hkdf2(chaining_key, static.exchange(initiator))
    received_payload = AESGCM(key).decrypt(_ZERO_NONCE, tag_and_payload, transcript)
    transcript = _sha256(transcript + tag_and_payload)

    # Responder -> initiator: e, ee, payload. MixKey resets the nonce again.
    if ephemeral is None:
        ephemeral = X25519PrivateKey.generate()
    responder_public = ephemeral.public_key().public_bytes_raw()
    transcript = _sha256(transcript + responder_public)
    chaining_key, key = _hkdf2(chaining_key, ephemeral.exchange(initiator))
    encrypted_payload = AESGCM(key).encrypt(_ZERO_NONCE, response_payload, transcript)
    transcript = _sha256(transcript + encrypted_payload)

    # Split produces initiator-to-responder first and responder-to-initiator second.
    receive_key, send_key = _hkdf2(chaining_key, b"")
    return _HandshakeResult(
        responder_public + encrypted_payload, received_payload, transcript,
        _CipherState(receive_key), _CipherState(send_key),
    )


class BrowserNoise:
    def __init__(self, private_key: X25519PrivateKey):
        self._static: X25519PrivateKey | None = private_key
        self._receive: _CipherState | None = None
        self._send: _CipherState | None = None

    def _close(self) -> None:
        self._static = self._receive = self._send = None

    def handshake(self, message: bytes) -> bytes:
        static = self._static
        if static is None or not isinstance(message, bytes) or len(message) != _HANDSHAKE_BYTES:
            self._close()
            raise InvalidBrowserTransport
        self._static = None
        try:
            result = _respond(static, message, prologue=SUBPROTOCOL.encode("ascii"))
        except (InvalidTag, ValueError):
            self._close()
            raise InvalidBrowserTransport from None
        self._receive, self._send = result.receive, result.send
        return result.response

    def encrypt(self, plaintext: bytes) -> bytes:
        if self._send is None or not isinstance(plaintext, bytes) or len(plaintext) > MAX_PLAINTEXT_BYTES:
            self._close()
            raise InvalidBrowserTransport
        try:
            return self._send.encrypt(plaintext)
        except InvalidBrowserTransport:
            self._close()
            raise

    def decrypt(self, message: bytes) -> bytes:
        if (self._receive is None or not isinstance(message, bytes)
                or not _TAG_BYTES <= len(message) <= MAX_MESSAGE_BYTES):
            self._close()
            raise InvalidBrowserTransport
        try:
            return self._receive.decrypt(message)
        except (InvalidTag, InvalidBrowserTransport):
            self._close()
            raise InvalidBrowserTransport from None
