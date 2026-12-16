from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from tests.browser_noise_peer import NoiseInitiator
from vibe import browser_noise
from vibe.browser_noise import (
    MAX_MESSAGE_BYTES,
    MAX_PLAINTEXT_BYTES,
    PATTERN,
    SUBPROTOCOL,
    BrowserNoise,
    InvalidBrowserTransport,
)

_VECTORS = Path(__file__).parent / "fixtures" / "browser_noise"


def _private(hex_key):
    return X25519PrivateKey.from_private_bytes(bytes.fromhex(hex_key))


def _pair(static=None):
    static = static or X25519PrivateKey.generate()
    return BrowserNoise(static), NoiseInitiator(static.public_key().public_bytes_raw())


def _connected_pair():
    responder, initiator = _pair()
    assert initiator.read_handshake(responder.handshake(initiator.write_handshake())) == b""
    return responder, initiator


@pytest.mark.parametrize("name", ["cacophony-nk", "avibe-v2"])
def test_browser_noise_vectors(name, monkeypatch):
    vector = json.loads((_VECTORS / f"{name}.json").read_text())
    assert vector["protocol_name"].encode() == PATTERN
    prologue = bytes.fromhex(vector["resp_prologue"])
    assert prologue == bytes.fromhex(vector["init_prologue"])
    messages = [(bytes.fromhex(m["payload"]), bytes.fromhex(m["ciphertext"])) for m in vector["messages"]]
    (init_payload, request), (resp_payload, response) = messages[:2]
    static, ephemeral = _private(vector["resp_static"]), _private(vector["resp_ephemeral"])
    initiator = NoiseInitiator(bytes.fromhex(vector["init_remote_static"]), prologue=prologue,
                               ephemeral=_private(vector["init_ephemeral"]))
    assert initiator.write_handshake(init_payload) == request
    result = browser_noise._respond(static, request, prologue=prologue, response_payload=resp_payload, ephemeral=ephemeral)
    assert result.received_payload == init_payload
    assert result.response == response
    assert initiator.read_handshake(response) == resp_payload
    assert result.handshake_hash.hex() == initiator.handshake_hash.hex() == vector["handshake_hash"]

    if name == "avibe-v2":
        # Snow used the exact production prologue and empty handshake payloads.
        assert prologue == SUBPROTOCOL.encode() and init_payload == resp_payload == b""
        monkeypatch.setattr(browser_noise, "X25519PrivateKey", SimpleNamespace(generate=lambda: ephemeral))
        responder = BrowserNoise(static)
        assert responder.handshake(request) == response
        encrypt, decrypt = responder.encrypt, responder.decrypt
    else:
        # Cacophony checks the same algorithm with nonempty handshake payloads.
        encrypt, decrypt = result.send.encrypt, result.receive.decrypt

    for index, (payload, packet) in enumerate(messages[2:]):
        if index % 2 == 0:
            assert initiator.encrypt(payload) == packet
            assert decrypt(packet) == payload
        else:
            assert encrypt(payload) == packet
            assert initiator.decrypt(packet) == payload


@pytest.mark.parametrize("case", ["wrong-key", "wrong-prologue", "zero-dh", "tampered-tag", "payload", "oversize"])
def test_bad_handshake_permanently_closes_responder(case):
    static = X25519PrivateKey.generate()
    responder, initiator = _pair(static)
    public = static.public_key().public_bytes_raw()
    valid = initiator.write_handshake()
    if case == "wrong-key":
        bad = NoiseInitiator(X25519PrivateKey.generate().public_key().public_bytes_raw()).write_handshake()
    elif case == "wrong-prologue":
        bad = NoiseInitiator(public, prologue=b"other-protocol").write_handshake()
    elif case == "zero-dh":
        bad = bytes(32) + valid[32:]
    elif case == "tampered-tag":
        bad = valid[:-1] + bytes([valid[-1] ^ 1])
    elif case == "payload":
        bad = NoiseInitiator(public).write_handshake(b"nonempty")
    else:
        bad = b"x" * (MAX_MESSAGE_BYTES + 1)
    with pytest.raises(InvalidBrowserTransport):
        responder.handshake(bad)
    with pytest.raises(InvalidBrowserTransport):
        responder.handshake(valid)


@pytest.mark.parametrize("case", ["tamper", "replay", "out-of-order", "short", "oversize"])
def test_bad_transport_packet_closes_both_directions(case):
    responder, initiator = _connected_pair()
    first = initiator.encrypt(b"first")
    second = initiator.encrypt(b"second")
    if case == "tamper":
        bad = first[:-1] + bytes([first[-1] ^ 1])
    elif case == "replay":
        assert responder.decrypt(first) == b"first"
        bad = first
    elif case == "out-of-order":
        bad = second
    elif case == "short":
        bad = first[:15]
    else:
        bad = bytes(MAX_MESSAGE_BYTES + 1)
    with pytest.raises(InvalidBrowserTransport):
        responder.decrypt(bad)
    with pytest.raises(InvalidBrowserTransport):
        responder.decrypt(second if case == "replay" else first)
    with pytest.raises(InvalidBrowserTransport):
        responder.encrypt(b"reply")


@pytest.mark.parametrize("operation", ["encrypt", "decrypt", "handshake"])
def test_transport_refuses_operations_in_the_wrong_phase(operation):
    responder, initiator = _pair()
    request = initiator.write_handshake()
    if operation == "handshake":
        assert initiator.read_handshake(responder.handshake(request)) == b""
    with pytest.raises(InvalidBrowserTransport):
        getattr(responder, operation)(request)
    with pytest.raises(InvalidBrowserTransport):
        responder.handshake(request)


def test_transport_accepts_limit_and_closes_on_oversize_send():
    responder, initiator = _connected_pair()
    for plaintext in (b"", bytes(MAX_PLAINTEXT_BYTES)):
        incoming = initiator.encrypt(plaintext)
        outgoing = responder.encrypt(plaintext)
        assert len(incoming) == len(outgoing) == len(plaintext) + 16 <= MAX_MESSAGE_BYTES
        assert responder.decrypt(incoming) == initiator.decrypt(outgoing) == plaintext
    with pytest.raises(InvalidBrowserTransport):
        responder.encrypt(bytes(MAX_PLAINTEXT_BYTES + 1))
    with pytest.raises(InvalidBrowserTransport):
        responder.decrypt(initiator.encrypt(b"still closed"))


@pytest.mark.parametrize("direction", ["send", "receive"])
def test_transport_closes_at_reserved_nonce(direction):
    responder, initiator = _connected_pair()
    last = (1 << 64) - 2
    if direction == "send":
        responder._send._nonce = initiator.receive_nonce = last
        assert initiator.decrypt(responder.encrypt(b"last")) == b"last"
        operation, after_exhaustion = responder.encrypt, b"too late"
    else:
        responder._receive._nonce = initiator.send_nonce = last
        assert responder.decrypt(initiator.encrypt(b"last")) == b"last"
        # An authenticated packet at the reserved nonce is still forbidden.
        operation, after_exhaustion = responder.decrypt, initiator.encrypt(b"too late")
    with pytest.raises(InvalidBrowserTransport):
        operation(after_exhaustion)
    with pytest.raises(InvalidBrowserTransport):
        responder.encrypt(b"closed")
    with pytest.raises(InvalidBrowserTransport):
        responder.decrypt(bytes(16))
