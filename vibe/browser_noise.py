"""Browser Noise transport. avault owns the fixed NK responder."""

from collections.abc import Awaitable, Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.mobile_health_contract import MobileError
from vibe.browser_channel_custody import BrowserCustodyError, BrowserHandshake

SUBPROTOCOL = "avibe.browser.v2"
MAX_MESSAGE_BYTES = 65535
_KEY_BYTES = 32
_TAG_BYTES = 16
MAX_PLAINTEXT_BYTES = MAX_MESSAGE_BYTES - _TAG_BYTES
_HANDSHAKE_BYTES = _KEY_BYTES + _TAG_BYTES
_RESERVED_NONCE = (1 << 64) - 1


class InvalidBrowserTransport(ValueError):
    """The socket cannot continue after a transport failure."""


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


class BrowserNoise:
    def __init__(self, respond: Callable[[bytes], Awaitable[BrowserHandshake]]):
        self._respond = respond
        self._closed = False
        self._receive: _CipherState | None = None
        self._send: _CipherState | None = None

    def close(self) -> None:
        self._closed = True
        self._respond = self._receive = self._send = None

    async def handshake(self, message: bytes) -> bytes:
        respond = self._respond
        if respond is None or not isinstance(message, bytes) or len(message) != _HANDSHAKE_BYTES:
            self.close()
            raise InvalidBrowserTransport
        self._respond = None
        try:
            result = await respond(message)
        except (BrowserCustodyError, MobileError):
            self.close()
            raise InvalidBrowserTransport from None
        if self._closed:
            raise InvalidBrowserTransport
        self._receive, self._send = _CipherState(result.receive_key), _CipherState(result.send_key)
        return result.flight2

    def encrypt(self, plaintext: bytes) -> bytes:
        if self._send is None or not isinstance(plaintext, bytes) or len(plaintext) > MAX_PLAINTEXT_BYTES:
            self.close()
            raise InvalidBrowserTransport
        try:
            return self._send.encrypt(plaintext)
        except InvalidBrowserTransport:
            self.close()
            raise

    def decrypt(self, message: bytes) -> bytes:
        if (self._receive is None or not isinstance(message, bytes)
                or not _TAG_BYTES <= len(message) <= MAX_MESSAGE_BYTES):
            self.close()
            raise InvalidBrowserTransport
        try:
            return self._receive.decrypt(message)
        except (InvalidTag, InvalidBrowserTransport):
            self.close()
            raise InvalidBrowserTransport from None
