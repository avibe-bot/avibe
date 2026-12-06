"""Code pairing (protocol v2): synthetic devices, isolated state, loopback TLS only."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import tempfile

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The device plugin is a POSIX process")
PACKAGE = Path(__file__).parents[1] / "packaging" / "avibe-device"


@pytest.fixture(autouse=True)
def plugin(monkeypatch):
    monkeypatch.syspath_prepend(str(PACKAGE))


@pytest.fixture
def short_root():
    # AF_UNIX paths on macOS have a 104-byte limit.
    with tempfile.TemporaryDirectory(prefix="avv2-", dir="/tmp") as root:
        yield Path(root)


class Device:
    """What the firmware does, in Python: own P-256 key, request ID, strictly rising counter."""

    def __init__(self, fingerprint: str, device_id: str = "02:00:00:00:00:01"):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        from avibe_device.v2 import b64url

        self.key = ec.generate_private_key(ec.SECP256R1())
        self.public = b64url(self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
        self.request_id = secrets.token_hex(16)
        self.fingerprint = fingerprint
        self.device_id = device_id
        self.counter = 0

    def sign(self, purpose: str, *fields: str) -> tuple[int, str]:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from avibe_device.v2 import b64url, message

        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        self.counter += 1
        data = message(purpose, self.fingerprint, *fields, str(self.counter))
        r, s = decode_dss_signature(self.key.sign(data, ec.ECDSA(hashes.SHA256())))
        return self.counter, b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))

    def claim_body(self) -> dict:
        counter, signature = self.sign("claim", self.request_id, self.public)
        return {"request_id": self.request_id, "public_key": self.public, "device_id": self.device_id,
                "counter": counter, "signature": signature}

    def claim(self, store, codes, now=None):
        body = self.claim_body()
        return store.claim(fingerprint=self.fingerprint, codes=codes, now=now, **body)

    def ws_headers(self) -> dict:
        counter, signature = self.sign("ws", self.public)
        return {"Device-Key": self.public, "Device-Counter": str(counter), "Device-Signature": signature}


def fingerprint_of(root: Path) -> str:
    from avibe_device.v2 import Identity

    identity = Identity(root)
    identity.ensure()
    return identity.fingerprint()


def test_owner_code_binds_exactly_the_device_that_showed_it(tmp_path):
    from avibe_device.v2 import PairingError, Store

    store, codes = Store(tmp_path), {}
    fingerprint = fingerprint_of(tmp_path)
    board, other = Device(fingerprint), Device(fingerprint, "02:00:00:00:00:02")
    shown = board.claim(store, codes)
    assert shown["state"] == "code" and len(shown["code"]) == 6
    assert board.claim(store, codes)["code"] == shown["code"]  # Stable while it lives.
    decoy = other.claim(store, codes)["code"]
    assert decoy != shown["code"]
    result = store.redeem(shown["code"], "main")
    assert result["binding"]["device_id"] == board.device_id
    assert board.claim(store, codes) == {"state": "bound"}
    with pytest.raises(PairingError, match="occupied"):
        other.claim(store, codes)
    with pytest.raises(PairingError, match="occupied"):
        store.redeem(decoy, "main")  # Never overwritten.
    with pytest.raises(PairingError, match="occupied"):
        store.redeem(shown["code"], "main")  # Single use.


def test_codes_rotate_and_wrong_codes_are_rate_limited(tmp_path):
    from avibe_device.v2 import CODE_SECONDS, FAILURE_LIMIT, PairingError, Store

    store, codes = Store(tmp_path), {}
    board = Device(fingerprint_of(tmp_path))
    first = board.claim(store, codes, now=1000)["code"]
    second = board.claim(store, codes, now=1000 + CODE_SECONDS)["code"]
    failures = 0
    if first != second:  # Rotation: the expired code is dead the moment a new one is issued.
        with pytest.raises(PairingError, match="wrong_or_expired"):
            store.redeem(first, "main", now=1000 + CODE_SECONDS)
        failures = 1
    wrong = f"{(int(second) + 1) % 10**6:06d}"
    for _ in range(FAILURE_LIMIT - 1 - failures):
        with pytest.raises(PairingError, match="wrong_or_expired"):
            store.redeem(wrong, "main", now=1001 + CODE_SECONDS)
    with pytest.raises(PairingError, match="wrong_or_expired"):
        store.redeem(wrong, "main", now=1001 + CODE_SECONDS)  # Fifth failure: lockout, codes die.
    with pytest.raises(PairingError, match="too_many_attempts"):
        store.redeem(second, "main", now=1002 + CODE_SECONDS)
    with pytest.raises(PairingError, match="wrong_or_expired"):
        store.redeem(second, "main", now=1100 + CODE_SECONDS)  # Killed by the lockout.
    fresh = board.claim(store, codes, now=1100 + CODE_SECONDS)["code"]
    assert store.redeem(fresh, "main", now=1100 + CODE_SECONDS)["paired"]
    for malformed in ("12345", "1234567", "12a456", 123456, None):
        with pytest.raises(PairingError):
            store.redeem(malformed, "main")


def test_signatures_bind_purpose_instance_counter_and_request(tmp_path):
    from avibe_device.v2 import PairingError, Store

    a_root, b_root = tmp_path / "a", tmp_path / "b"
    store_a, store_b, codes = Store(a_root), Store(b_root), {}
    board = Device(fingerprint_of(a_root))
    fingerprint_b = fingerprint_of(b_root)
    body = board.claim_body()
    store_a.claim(fingerprint=board.fingerprint, codes=codes, **body)
    for replay in (dict(body), {**body, "counter": body["counter"] + 1}):
        with pytest.raises(PairingError, match="unauthorized"):
            store_a.claim(fingerprint=board.fingerprint, codes=codes, **replay)
    with pytest.raises(PairingError, match="unauthorized"):  # Signed for A, presented to B.
        store_b.claim(fingerprint=fingerprint_b, codes={}, **board.claim_body())
    thief = Device(board.fingerprint)
    thief.request_id = board.request_id  # Another key cannot take over a pending request.
    with pytest.raises(PairingError, match="unauthorized"):
        thief.claim(store_a, codes)
    code = board.claim(store_a, codes)["code"]
    with pytest.raises(PairingError, match="wrong_or_expired"):
        store_b.redeem(code, "main")  # A code is meaningless in another instance.
    store_a.redeem(code, "main")
    counter, signature = board.sign("claim", board.request_id, board.public)  # Wrong purpose for ws.
    with pytest.raises(PairingError, match="unauthorized"):
        store_a.admit(fingerprint=board.fingerprint, public_key=board.public, counter=counter, signature=signature)
    headers = board.ws_headers()
    admitted = store_a.admit(fingerprint=board.fingerprint, public_key=headers["Device-Key"],
                             counter=headers["Device-Counter"], signature=headers["Device-Signature"])
    with pytest.raises(PairingError, match="unauthorized"):  # Replayed handshake.
        store_a.admit(fingerprint=board.fingerprint, public_key=headers["Device-Key"],
                      counter=headers["Device-Counter"], signature=headers["Device-Signature"])
    assert admitted["binding_id"] == store_a.status()["binding"]["binding_id"]


def test_lost_responses_and_restarts_recover_one_binding(tmp_path):
    from avibe_device.v2 import PairingError, Store

    fingerprint = fingerprint_of(tmp_path)
    board = Device(fingerprint)
    code = board.claim(Store(tmp_path), {})["code"]
    Store(tmp_path).redeem(code, "main")  # The Owner's response is lost: status still tells.
    assert Store(tmp_path).status()["paired"]
    board.claim(Store(tmp_path), {})  # The device's "bound" response is lost too.
    # Both sides restart: a fresh store object, an empty listener memory, the device's key kept.
    assert board.claim(Store(tmp_path), {}) == {"state": "bound"}
    store = Store(tmp_path)
    first = store.status()["binding"]["binding_id"]
    headers = board.ws_headers()
    store.admit(fingerprint=fingerprint, public_key=headers["Device-Key"],
                counter=headers["Device-Counter"], signature=headers["Device-Signature"])
    assert store.status()["binding"]["binding_id"] == first
    assert store.status()["binding"]["confirmed_at"] is not None
    impostor = Device(fingerprint)
    impostor.request_id = board.request_id
    with pytest.raises(PairingError, match="occupied"):
        impostor.claim(store, {})
    with pytest.raises(PairingError, match="unauthorized"):
        bad = impostor.ws_headers()
        store.admit(fingerprint=fingerprint, public_key=bad["Device-Key"], counter=bad["Device-Counter"],
                    signature=bad["Device-Signature"])


def test_concurrent_redemptions_create_one_binding(tmp_path):
    from avibe_device.v2 import PairingError, Store

    store = Store(tmp_path)
    board = Device(fingerprint_of(tmp_path))
    code = board.claim(store, {})["code"]

    def redeem(_):
        try:
            return Store(tmp_path).redeem(code, "main")["binding"]["binding_id"]
        except PairingError as error:
            return error.code

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(redeem, range(8)))
    winners = [r for r in results if r not in {"occupied", "wrong_or_expired"}]
    assert len(winners) == 1 and set(results) - set(winners) <= {"occupied"}


def test_unpair_is_conditional_and_then_allows_a_fresh_pairing(tmp_path):
    from avibe_device.v2 import PairingError, Store

    store = Store(tmp_path)
    fingerprint = fingerprint_of(tmp_path)
    board = Device(fingerprint)
    store.redeem(board.claim(store, {})["code"], "main")
    first = store.status()["binding"]["binding_id"]
    with pytest.raises(PairingError, match="binding_changed"):
        store.unpair(secrets.token_hex(16))
    store.unpair(first)
    with pytest.raises(PairingError, match="binding_changed"):
        store.unpair(first)  # A stale dialog cannot remove a successor either.
    headers = board.ws_headers()
    with pytest.raises(PairingError, match="unauthorized"):  # The old key is never revived.
        store.admit(fingerprint=fingerprint, public_key=headers["Device-Key"],
                    counter=headers["Device-Counter"], signature=headers["Device-Signature"])
    with pytest.raises(PairingError, match="revoked"):
        board.claim(store, {})  # Not even as a fresh pending request.
    board.request_id = secrets.token_hex(16)
    with pytest.raises(PairingError, match="revoked"):
        board.claim(store, {})
    successor = Device(fingerprint)
    store.redeem(successor.claim(store, {})["code"], "main")
    with pytest.raises(PairingError, match="binding_changed"):
        store.unpair(first)
    assert store.status()["paired"]


def test_projection_carries_no_secret(tmp_path):
    from avibe_device.v2 import Store

    store, codes = Store(tmp_path), {}
    board = Device(fingerprint_of(tmp_path))
    code = board.claim(store, codes)["code"]
    unpaired = json.dumps(store.status())
    store.redeem(code, "main")
    paired = store.status()
    assert set(paired["binding"]) == {"binding_id", "device_id", "bot", "created_at", "confirmed_at"}
    raw = (tmp_path / "v2.json").read_text()
    for text in (unpaired, json.dumps(paired)):
        assert code not in text and board.public not in text and "pepper" not in text
    assert code not in raw  # Only a keyed hash ever reaches disk.
    assert oct((tmp_path / "v2.json").stat().st_mode & 0o777) == "0o600"
    assert oct((tmp_path / "service-key.pem").stat().st_mode & 0o777) == "0o600"


def test_target_requires_a_stopped_listener(tmp_path):
    from avibe_device.v2 import PairingError, Store

    store = Store(tmp_path)
    with pytest.raises(PairingError, match="pair_device_first"):
        store.set_bot("main", running=False)
    board = Device(fingerprint_of(tmp_path))
    store.redeem(board.claim(store, {})["code"], "main")
    with pytest.raises(PairingError, match="stop_device_before_target_change"):
        store.set_bot("other", running=True)
    assert store.set_bot("other", running=False)["binding"]["bot"] == "other"
    with pytest.raises(PairingError, match="invalid_bot"):
        store.set_bot("../x", running=False)


def _pinned_context(root: Path) -> ssl.SSLContext:
    """The simulated device trusts exactly this instance's service key."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.load_verify_locations(cafile=str(root / "service-cert.pem"))
    return context


def _port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


@pytest.mark.asyncio
async def test_loopback_listener_end_to_end(short_root, caplog):
    pytest.importorskip("audioop")
    pytest.importorskip("opuslib_next")
    import aiohttp
    from avibe_device import v2_service
    from avibe_device.v2 import Identity
    from avibe_device.v2_server import serve_v2

    other_root = short_root / "other"
    port = _port()
    stopped, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(serve_v2(short_root, bind="127.0.0.1", port=port, stopped=stopped,
                                        host=object(), ready=ready))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        status = v2_service.status(short_root)
        fingerprint = Identity(short_root).fingerprint()
        assert status["descriptor"] == f"https://127.0.0.1:{port}/device/v2#{fingerprint}"
        assert status["paired"] is False and status["listener"] == {"host": "127.0.0.1", "port": port}
        board = Device(fingerprint)
        base = f"https://127.0.0.1:{port}/device/v2"
        async with aiohttp.ClientSession() as client:
            pin = _pinned_context(short_root)
            async with client.post(base + "/claim", json=board.claim_body(), ssl=pin) as reply:
                assert reply.status == 200
                shown = await reply.json()
            # A device pinned to another instance refuses this listener before sending anything.
            Identity(other_root).ensure()
            with pytest.raises(aiohttp.ClientConnectorCertificateError):
                await client.post(base + "/claim", json=board.claim_body(), ssl=_pinned_context(other_root))
            # Plain HTTP is not served.
            with pytest.raises(aiohttp.ClientError):
                await client.post(f"http://127.0.0.1:{port}/device/v2/claim", json=board.claim_body())
            assert v2_service.bind(short_root, code=shown["code"], bot="main")["paired"]
            async with client.post(base + "/claim", json=board.claim_body(), ssl=pin) as reply:
                assert await reply.json() == {"state": "bound"}
            headers = board.ws_headers()
            async with client.ws_connect(base + "/ws", headers=headers, ssl=pin) as ws:
                await ws.close()
            assert v2_service.status(short_root)["binding"]["confirmed_at"] is not None
            with pytest.raises(aiohttp.WSServerHandshakeError) as replayed:
                await client.ws_connect(base + "/ws", headers=headers, ssl=pin)
            assert replayed.value.status == 401
            stranger = Device(fingerprint)
            async with client.post(base + "/claim", json=stranger.claim_body(), ssl=pin) as reply:
                assert reply.status == 409 and await reply.json() == {"state": "occupied"}
            binding_id = v2_service.status(short_root)["binding"]["binding_id"]
            v2_service.unpair(short_root, binding_id=binding_id)
            with pytest.raises(aiohttp.WSServerHandshakeError) as revoked:
                await client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin)
            assert revoked.value.status == 401
            async with client.post(base + "/claim", json=board.claim_body(), ssl=pin) as reply:
                assert reply.status == 410 and await reply.json() == {"state": "revoked"}
            async with client.post(base + "/claim", json=Device(fingerprint).claim_body(), ssl=pin) as reply:
                assert (await reply.json())["state"] == "code"  # A fresh request after Unpair.
        transcript = caplog.text + json.dumps(v2_service.status(short_root))
        assert shown["code"] not in transcript and board.public not in transcript
    finally:
        stopped.set()
        await task
    assert v2_service.status(short_root)["listener"] is None


@pytest.mark.asyncio
async def test_listener_refuses_public_binds_and_a_second_instance(short_root):
    from avibe_device.v2 import PairingError
    from avibe_device.v2_server import serve_v2

    for bind in ("0.0.0.0", "8.8.8.8", "::1"):
        with pytest.raises((PairingError, ValueError)):
            await serve_v2(short_root, bind=bind, port=_port(), stopped=asyncio.Event())
    port = _port()
    stopped, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(serve_v2(short_root, bind="127.0.0.1", port=port, stopped=stopped,
                                        host=object(), ready=ready))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        with pytest.raises(PairingError, match="listener_already_running"):
            await serve_v2(short_root, bind="127.0.0.1", port=_port(), stopped=asyncio.Event())
    finally:
        stopped.set()
        await task


def test_instances_never_share_state(tmp_path):
    from avibe_device.v2 import Store

    a, b = tmp_path / "instance-a", tmp_path / "instance-b"
    board = Device(fingerprint_of(a))
    Store(a).redeem(board.claim(Store(a), {})["code"], "main")
    assert Store(b).status() == {"paired": False, "binding": None}
    assert fingerprint_of(a) != fingerprint_of(b)


def test_spki_fingerprint_matches_the_certificate_key(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from avibe_device.v2 import b64url

    fingerprint = fingerprint_of(tmp_path)
    cert = x509.load_pem_x509_certificate((tmp_path / "service-cert.pem").read_bytes())
    spki = cert.public_key().public_bytes(serialization.Encoding.DER,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)
    assert fingerprint == b64url(hashlib.sha256(spki).digest()) and len(fingerprint) == 43


def test_service_starts_and_stops_a_detached_listener(short_root, monkeypatch):
    pytest.importorskip("audioop")
    pytest.importorskip("opuslib_next")
    from avibe_device import v2_service
    from avibe_device.v2 import PairingError

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(PACKAGE), os.environ.get("PYTHONPATH", "")]))
    port = _port()
    with pytest.raises(PairingError, match="explicit_lan_address_required"):
        v2_service.start(short_root, bind="0.0.0.0", port=port)
    started = v2_service.start(short_root, bind="127.0.0.1", port=port)
    try:
        assert started["listener"] == {"host": "127.0.0.1", "port": port}
        assert started["descriptor"].startswith(f"https://127.0.0.1:{port}/device/v2#")
        assert v2_service.start(short_root, bind="127.0.0.1", port=port) == started  # Idempotent.
    finally:
        stopped = v2_service.stop(short_root)
    assert stopped["listener"] is None and stopped["descriptor"] is None
    assert v2_service.stop(short_root)["listener"] is None


def test_shared_vectors_verify():
    from avibe_device.v2 import message, verify

    vectors = json.loads((Path(__file__).parent / "fixtures" / "voicebox-pairing-v2.json").read_text())
    for purpose, fields in (("claim", (vectors["request_id"], vectors["public_key"])),
                            ("ws", (vectors["public_key"],))):
        case = vectors[purpose]
        data = message(purpose, vectors["fingerprint"], *fields, str(case["counter"]))
        assert data.decode() == case["message"]
        verify(vectors["public_key"], case["signature"], data)


def test_every_key_and_signature_has_exactly_one_spelling(tmp_path):
    from avibe_device.v2 import PairingError, Store, b64url, unb64url

    store = Store(tmp_path)
    fingerprint = fingerprint_of(tmp_path)
    board = Device(fingerprint)
    raw = unb64url(board.public, limit=88)
    # 65 bytes leave two unused bits in the last character; set them to spell the same point.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    alias = board.public[:-1] + alphabet[alphabet.index(board.public[-1]) | 1]
    assert alias != board.public and b64url(raw) == board.public
    with pytest.raises(PairingError, match="invalid_request"):
        unb64url(alias, limit=88)
    store.redeem(board.claim(store, {})["code"], "main")
    store.unpair(store.status()["binding"]["binding_id"])
    spoof = Device(fingerprint)
    spoof.key, spoof.public = board.key, alias  # Same private key, second spelling.
    with pytest.raises(PairingError, match="invalid_request"):
        spoof.claim(store, {})
    with pytest.raises(PairingError, match="revoked"):
        board.claim(store, {})


def test_codes_die_at_the_listener_lifecycle_boundary(tmp_path):
    from avibe_device.v2 import PairingError, Store

    store, codes = Store(tmp_path), {}
    board = Device(fingerprint_of(tmp_path))
    old = board.claim(store, codes)["code"]
    store.reset_requests()  # What serve_v2 does when it starts and when it stops.
    codes.clear()
    with pytest.raises(PairingError, match="wrong_or_expired"):
        store.redeem(old, "main")
    new = board.claim(store, codes)["code"]  # The device simply files its request again.
    assert store.redeem(new, "main")["paired"]


def test_request_slots_cannot_be_squatted(tmp_path):
    from avibe_device.v2 import MAX_REQUESTS, PairingError, Store

    store, codes = Store(tmp_path), {}
    fingerprint = fingerprint_of(tmp_path)
    for _ in range(MAX_REQUESTS * 3):  # One host cycling keys keeps a single slot.
        attacker = Device(fingerprint)
        body = attacker.claim_body()
        store.claim(fingerprint=fingerprint, codes=codes, peer="10.0.0.66", **body)
    assert len(store._read()["requests"]) == 1
    for index in range(MAX_REQUESTS - 1):
        squatter = Device(fingerprint)
        store.claim(fingerprint=fingerprint, codes=codes, peer=f"10.0.1.{index}", **squatter.claim_body())
    board = Device(fingerprint)
    with pytest.raises(PairingError, match="busy"):
        store.claim(fingerprint=fingerprint, codes=codes, peer="10.0.2.1", **board.claim_body())
    store.reset_requests()  # The Owner turns the connection point off and on.
    shown = store.claim(fingerprint=fingerprint, codes=codes, peer="10.0.2.1", **board.claim_body())
    assert shown["state"] == "code"


def test_identity_survives_a_crash_between_key_and_certificate(tmp_path):
    from avibe_device.v2 import Identity

    identity = Identity(tmp_path)
    key = identity._create_key()  # Crash here: key on disk, no certificate.
    assert not identity.exists()
    identity.ensure()
    from cryptography.hazmat.primitives import serialization
    from cryptography import x509

    cert = x509.load_pem_x509_certificate(identity.cert_path.read_bytes())
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    assert cert.public_key().public_bytes(serialization.Encoding.DER, spki) == key.public_key().public_bytes(
        serialization.Encoding.DER, spki)
    other = Identity(tmp_path / "torn")
    other.key_path.parent.mkdir()
    other.key_path.write_bytes(b"-----BEGIN PRIVATE KEY-----\ntorn")  # Interrupted write.
    other.ensure()
    assert other.exists() and len(other.fingerprint()) == 43
    assert oct(other.key_path.stat().st_mode & 0o777) == "0o600"


@pytest.mark.asyncio
async def test_a_restarted_listener_never_honors_an_earlier_code(short_root):
    pytest.importorskip("audioop")
    import aiohttp
    from avibe_device import v2_service
    from avibe_device.v2 import Identity, PairingError
    from avibe_device.v2_server import serve_v2

    port = _port()

    async def listen():
        stopped, ready = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(serve_v2(short_root, bind="127.0.0.1", port=port, stopped=stopped,
                                            host=object(), ready=ready))
        await asyncio.wait_for(ready.wait(), 10)
        return stopped, task

    stopped, task = await listen()
    fingerprint = Identity(short_root).fingerprint()
    board = Device(fingerprint)
    url = f"https://127.0.0.1:{port}/device/v2/claim"
    async with aiohttp.ClientSession() as client:
        async with client.post(url, json=board.claim_body(), ssl=_pinned_context(short_root)) as reply:
            old = (await reply.json())["code"]
        stopped.set()
        await task
        with pytest.raises(PairingError, match="wrong_or_expired"):
            v2_service.bind(short_root, code=old, bot="main")  # Listener off: nothing is redeemable.
        stopped, task = await listen()
        try:
            with pytest.raises(PairingError, match="wrong_or_expired"):
                v2_service.bind(short_root, code=old, bot="main")
            async with client.post(url, json=board.claim_body(), ssl=_pinned_context(short_root)) as reply:
                fresh = (await reply.json())["code"]
            assert v2_service.bind(short_root, code=fresh, bot="main")["paired"]
        finally:
            stopped.set()
            await task


# The invariant "an unpaired key never comes back to this instance", over every member of that
# class: another spelling of the key, a bounded memory of revocations, another instance's state,
# and loss of the state file that holds the revocations.
@pytest.mark.parametrize("member", ["noncanonical_spelling", "many_cycles", "other_instance", "state_loss"])
def test_an_unpaired_key_never_returns(tmp_path, member):
    from avibe_device.v2 import Identity, PairingError, Store

    root = tmp_path / "instance"
    store = Store(root)
    identity = Identity(root)
    store.prepare_identity(identity)
    fingerprint = identity.fingerprint()
    revoked = Device(fingerprint)
    store.redeem(revoked.claim(store, {})["code"], "main")
    store.unpair(store.status()["binding"]["binding_id"])

    def refused(device, target=store):
        with pytest.raises(PairingError, match="revoked|invalid_request|unauthorized"):
            device.claim(target, {})

    if member == "noncanonical_spelling":
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        alias = Device(fingerprint)
        alias.key = revoked.key
        alias.public = revoked.public[:-1] + alphabet[alphabet.index(revoked.public[-1]) | 1]
        refused(alias)
    elif member == "many_cycles":
        for _ in range(300):
            other = Device(fingerprint)
            store.redeem(other.claim(store, {})["code"], "main")
            store.unpair(store.status()["binding"]["binding_id"])
            refused(other)
    elif member == "other_instance":
        elsewhere = Store(tmp_path / "elsewhere")
        other_identity = Identity(tmp_path / "elsewhere")
        elsewhere.prepare_identity(other_identity)
        guest = Device(other_identity.fingerprint())
        guest.key, guest.public = revoked.key, revoked.public
        elsewhere.redeem(guest.claim(elsewhere, {})["code"], "main")  # A separate Owner may pair it.
        elsewhere.unpair(elsewhere.status()["binding"]["binding_id"])
        assert elsewhere.status() == {"paired": False, "binding": None}
    else:
        (root / "v2.json").unlink()  # Revocations lost: the identity they protected must go too.
        store.prepare_identity(identity)
        current = identity.fingerprint()
        assert current != fingerprint
        # Every device, the revoked one included, pinned and signed for the old identity: the
        # listener (which answers with the current identity) refuses all of them, and a device
        # can only start over after the Owner shares the new address.
        for request_id in (revoked.request_id, secrets.token_hex(16)):
            revoked.request_id = request_id
            with pytest.raises(PairingError, match="unauthorized"):
                store.claim(fingerprint=current, codes={}, **revoked.claim_body())
        return
    refused(revoked)
    revoked.request_id = secrets.token_hex(16)
    refused(revoked)


def test_service_start_resolves_a_relative_root(short_root, monkeypatch):
    pytest.importorskip("audioop")
    pytest.importorskip("opuslib_next")
    from avibe_device import v2_service

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(PACKAGE), os.environ.get("PYTHONPATH", "")]))
    monkeypatch.chdir(short_root)
    started = v2_service.start(Path("relative"), bind="127.0.0.1", port=_port())
    try:
        assert started["listener"] is not None
        assert (short_root / "relative" / "listener.json").exists()
        assert not (short_root / "relative" / "relative").exists()
    finally:
        assert v2_service.stop(Path("relative"))["listener"] is None
