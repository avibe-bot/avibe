"""Responder for the browser channel's Noise NK transport."""

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from noise.connection import Keypair, NoiseConnection
from noise.exceptions import NoiseHandshakeError, NoiseInvalidMessage, NoiseValueError

SUBPROTOCOL = "avibe.browser.v2"
PATTERN = b"Noise_NK_25519_AESGCM_SHA256"
MAX_MESSAGE_BYTES = 65535
MAX_PLAINTEXT_BYTES = MAX_MESSAGE_BYTES - 16
_NOISE_ERRORS = (InvalidTag, NoiseHandshakeError, NoiseInvalidMessage, NoiseValueError, ValueError, OverflowError)


class InvalidBrowserTransport(ValueError):
    """The socket cannot continue after a transport failure."""


class BrowserNoise:
    def __init__(self, private_key: X25519PrivateKey):
        self._noise = NoiseConnection.from_name(PATTERN)
        self._noise.set_as_responder()
        self._noise.set_keypair_from_private_bytes(Keypair.STATIC, private_key.private_bytes_raw())
        self._noise.set_prologue(SUBPROTOCOL.encode("ascii"))
        self._noise.start_handshake()

    def handshake(self, message: bytes) -> bytes:
        # NK's first flight has a 32-byte ephemeral key and a 16-byte tag.
        if not isinstance(message, bytes) or len(message) != 48:
            raise InvalidBrowserTransport
        try:
            if self._noise.read_message(message):
                raise InvalidBrowserTransport
            return bytes(self._noise.write_message())
        except _NOISE_ERRORS:
            raise InvalidBrowserTransport from None

    def encrypt(self, plaintext: bytes) -> bytes:
        if len(plaintext) > MAX_PLAINTEXT_BYTES:
            raise InvalidBrowserTransport
        try:
            return self._noise.encrypt(plaintext)
        except _NOISE_ERRORS:
            raise InvalidBrowserTransport from None

    def decrypt(self, message: bytes) -> bytes:
        if not isinstance(message, bytes) or not 16 <= len(message) <= MAX_MESSAGE_BYTES:
            raise InvalidBrowserTransport
        try:
            return self._noise.decrypt(message)
        except _NOISE_ERRORS:
            raise InvalidBrowserTransport from None
