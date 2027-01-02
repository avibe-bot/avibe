"""Code pairing (protocol v2): synthetic devices, isolated state, loopback TLS only."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import errno
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import tempfile

import pytest

from tests.fixtures.voice_codec import voice_codec  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The device plugin is a POSIX process")
PACKAGE = Path(__file__).parents[1] / "packaging" / "avibe-device"


@pytest.fixture(autouse=True)
def plugin(monkeypatch):
    monkeypatch.syspath_prepend(str(PACKAGE))


def _report_pairing_leftovers(root: Path) -> None:
    import psutil

    print(f"Pairing teardown failed for {root}")
    try:
        for entry in root.iterdir():
            try:
                stat = entry.lstat()
                print(f"leftover {entry.name!r}: size={stat.st_size} mtime_ns={stat.st_mtime_ns}")
            except OSError as error:
                print(f"leftover {entry.name!r}: stat errno={error.errno}")
    except OSError as error:
        print(f"directory listing errno={error.errno}")

    # Command lines can contain credentials. Use them only to select processes.
    matches = []
    for process in psutil.process_iter():
        try:
            if any(str(root) in arg for arg in process.cmdline()):
                matches.append((process.pid, process.name()))
        except (psutil.Error, OSError):
            continue  # A process may already have exited or deny inspection.
    print(f"matching processes (pid, name): {matches!r}")


def _force_last_exit(root, monkeypatch):
    import threading
    from avibe_device import listener_log, v2_service

    launch, event, rmdir = v2_service.launch, listener_log.event, os.rmdir
    waiting, release, written = (threading.Event() for _ in range(3))
    children, writers = [], []

    def observe(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    def gate(path, action, origin, **fields):
        if path != root or action != "exit":
            return event(path, action, origin, **fields)
        writers.append((os.getpid(), threading.current_thread().name))
        waiting.set()  # The original reap has already called child.wait().
        assert release.wait(15)
        event(path, action, origin, **fields)
        written.set()

    def at_rmdir(path, *args, **kwargs):
        if os.fspath(path) == str(root):
            assert waiting.wait(5)
            child, = children
            assert child.returncode == 0 and not list(root.iterdir())
            assert writers == [(os.getpid(), "avibe-device-reaper")]
            release.set()
            assert written.wait(5)
            entry, = root.iterdir()
            assert entry.name == "plugin.log"
            row = json.loads(entry.read_text())
            assert (row["action"], row["pid"], row["exit_code"]) == ("exit", child.pid, 0)
            print(f"EXIT-PROOF: child={child.pid} reaped=0 empty -> {writers} -> plugin.log exit -> rmdir")
        return rmdir(path, *args, **kwargs)

    monkeypatch.setattr(v2_service, "launch", observe)
    monkeypatch.setattr(listener_log, "event", gate)
    monkeypatch.setattr(os, "rmdir", at_rmdir)
    return release


@pytest.fixture
def short_root(request, monkeypatch):
    # AF_UNIX paths on macOS have a 104-byte limit.
    directory = tempfile.TemporaryDirectory(prefix="avv2-", dir="/tmp")
    root = Path(directory.name)
    release = None
    if request.node.name in {"test_service_starts_and_stops_a_detached_listener",
                              "test_cross_process_listener_claims_while_the_host_redeems_and_unpairs"}:
        release = _force_last_exit(root, monkeypatch)
    try:
        with directory:
            yield root
    except OSError as error:
        if error.errno == errno.ENOTEMPTY:
            # Best-effort evidence must never replace the original cleanup failure.
            with suppress(Exception):
                _report_pairing_leftovers(root)
        raise
    finally:
        if release is not None:
            release.set()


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

    def claim(self, store, codes, now=None, peer=""):
        body = self.claim_body()
        return store.claim(fingerprint=self.fingerprint, codes=codes, now=now, peer=peer, **body)

    def ws_headers(self) -> dict:
        counter, signature = self.sign("ws", self.public)
        return {"Device-Key": self.public, "Device-Counter": str(counter), "Device-Signature": signature}


def fingerprint_of(root: Path) -> str:
    """Create state and identity the way the listener does, and return the fingerprint."""
    from avibe_device.v2 import Identity, Store

    return Store(root).initialize(Identity(root))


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
    # The unpaired key may ask again like any device; it gets a code, never the binding back.
    assert board.claim(store, {})["state"] == "code"
    assert store.status()["paired"] is False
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
async def test_loopback_listener_end_to_end(short_root, caplog, voice_codec):
    pytest.importorskip("audioop")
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
                assert (await reply.json())["state"] == "code"  # Asks again; only a new code.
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


def test_service_starts_and_stops_a_detached_listener(short_root, monkeypatch, voice_codec):
    pytest.importorskip("audioop")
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


# The one invariant (voicebox-pairing-v2-binding-invariant.md): a binding exists only for the key
# whose code the Owner redeemed. Each case states the member it exercises.
def _assert_bound_only_to(store, device=None):
    status = store.status()
    if device is None:
        assert status == {"paired": False, "binding": None}
    else:
        assert status["paired"] and store._read()["binding"]["public_key"] == device.public


def _redeemed(store, device):
    store.redeem(device.claim(store, {})["code"], "main")
    return device


def test_binding_only_through_owner_redemption_matrix(tmp_path):
    from avibe_device.v2 import Identity, PairingError, Store

    root = tmp_path / "instance"
    store = Store(root)
    fingerprint = store.initialize(Identity(root))
    first = _redeemed(store, Device(fingerprint))
    _assert_bound_only_to(store, first)

    # unpair then ask (same and new request ID): a code, never bound, voice refused.
    store.unpair(store.status()["binding"]["binding_id"])
    for request_id in (first.request_id, secrets.token_hex(16)):
        first.request_id = request_id
        assert first.claim(store, {})["state"] == "code"
        headers = first.ws_headers()
        with pytest.raises(PairingError, match="unauthorized"):
            store.admit(fingerprint=fingerprint, public_key=headers["Device-Key"],
                        counter=headers["Device-Counter"], signature=headers["Device-Signature"])
        _assert_bound_only_to(store)

    # request/binding interleaving: another key's pending request dies with the redemption.
    loser, winner = Device(fingerprint), Device(fingerprint)
    loser_code = loser.claim(Store(root), {})["code"]
    _redeemed(store, winner)
    assert store._read()["requests"] == {}
    with pytest.raises(PairingError, match="occupied"):
        store.redeem(loser_code, "main")
    with pytest.raises(PairingError, match="occupied"):
        loser.claim(store, {})
    _assert_bound_only_to(store, winner)

    # noncanonical spelling and counter regression for the bound key.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    alias = Device(fingerprint)
    alias.key = winner.key
    alias.public = winner.public[:-1] + alphabet[alphabet.index(winner.public[-1]) | 1]
    with pytest.raises(PairingError, match="invalid_request"):
        alias.claim(store, {})
    stale = winner.claim_body()
    winner.claim(store, {})
    with pytest.raises(PairingError, match="unauthorized"):
        store.claim(fingerprint=fingerprint, codes={}, **stale)

    # restart: a fresh store object and listener memory reach the same conclusions.
    store.reset_requests()
    assert winner.claim(Store(root), {}) == {"state": "bound"}
    _assert_bound_only_to(Store(root), winner)

    # other instance: A's code and signatures mean nothing in B.
    other_root = tmp_path / "other"
    other = Store(other_root)
    other_fingerprint = other.initialize(Identity(other_root))
    neighbor = Device(other_fingerprint)
    neighbor_code = neighbor.claim(other, {})["code"]
    store.unpair(store.status()["binding"]["binding_id"])
    own_code = Device(fingerprint).claim(store, {})["code"]
    if own_code != neighbor_code:
        with pytest.raises(PairingError, match="wrong_or_expired"):
            other.redeem(own_code, "main")
    with pytest.raises(PairingError, match="unauthorized"):
        other.claim(fingerprint=other_fingerprint, codes={}, **winner.claim_body())
    _assert_bound_only_to(other)


def test_concurrent_writers_never_bind_an_unredeemed_key(tmp_path):
    from avibe_device.v2 import PairingError, Store

    fingerprint = fingerprint_of(tmp_path)
    devices = [Device(fingerprint) for _ in range(4)]
    bound_rounds = 0
    for round_ in range(5):
        codes, shown = {}, {}
        for index, device in enumerate(devices):
            device.request_id = secrets.token_hex(16)
            shown[device.public] = device.claim(Store(tmp_path), codes, peer=f"d{index}")["code"]
        target = devices[round_ % len(devices)]
        redeemed = [0]

        def act(index):
            store = Store(tmp_path)
            try:
                if index == 0:
                    store.redeem(shown[target.public], "main")
                    redeemed[0] = 1
                elif index == 1:
                    binding = store.status()["binding"]
                    if binding:
                        store.unpair(binding["binding_id"])
                else:
                    device = devices[index % len(devices)]
                    device.claim(store, codes, peer=f"d{devices.index(device)}")
            except PairingError:
                pass

        with ThreadPoolExecutor(6) as pool:
            list(pool.map(act, range(6)))
        binding = Store(tmp_path)._read()["binding"]
        assert binding is None or binding["public_key"] == target.public
        bound_rounds += redeemed[0]
        if binding:
            Store(tmp_path).unpair(binding["binding_id"])
    assert bound_rounds > 0  # The race was real: redemptions did happen.


@pytest.mark.parametrize("damage", ["state_deleted", "state_unreadable", "state_undecodable", "identity_deleted",
                                    "identity_replaced", "identity_key_damaged", "stale_null_fingerprint"])
def test_a_damaged_pair_fails_closed_until_the_owner_resets(tmp_path, damage):
    from avibe_device import v2_service
    from avibe_device.v2 import Identity, PairingError, Store

    root = tmp_path / "instance"
    store = Store(root)
    fingerprint = store.initialize(Identity(root))
    board = _redeemed(store, Device(fingerprint))
    if damage == "state_deleted":
        (root / "v2.json").unlink()
    elif damage == "state_unreadable":
        (root / "v2.json").write_text("{torn")
    elif damage == "state_undecodable":
        (root / "v2.json").write_bytes(b"{\xff}")
    elif damage == "identity_deleted":
        (root / "service-key.pem").unlink()
        (root / "service-cert.pem").unlink()
    elif damage == "identity_key_damaged":
        (root / "service-key.pem").write_text("-----BEGIN PRIVATE KEY-----\ndamaged")
    elif damage == "stale_null_fingerprint":
        row = json.loads((root / "v2.json").read_text())
        row["identity_fingerprint"] = None  # A state that held a binding cannot adopt an identity.
        (root / "v2.json").write_text(json.dumps(row))
    else:
        donor = tmp_path / "donor"
        Store(donor).initialize(Identity(donor))
        for name in ("service-key.pem", "service-cert.pem"):
            (root / name).write_bytes((donor / name).read_bytes())
    headers = board.ws_headers()
    for operation in (
        lambda: board.claim(Store(root), {}),
        lambda: Store(root).redeem("123456", "main"),
        lambda: Store(root).unpair("0" * 32),
        lambda: Store(root).set_bot("main", running=False),
        lambda: Store(root).admit(fingerprint=fingerprint, public_key=headers["Device-Key"],
                                  counter=headers["Device-Counter"], signature=headers["Device-Signature"]),
        lambda: Store(root).initialize(Identity(root)),  # A listener start refuses too.
        lambda: v2_service.start(root, bind="127.0.0.1", port=_port()),
    ):
        with pytest.raises(PairingError, match="state_unavailable"):
            operation()
    assert v2_service.status(root)["state"] == "unavailable"
    assert not (root / "service-cert.pem").exists() or damage != "identity_deleted"  # No silent rebuild.
    v2_service.reset(root)
    with pytest.raises(PairingError, match="state_available"):
        v2_service.reset(root)  # Only an unavailable pair can be reset.
    fresh = Store(root).initialize(Identity(root))
    assert fresh != fingerprint
    _assert_bound_only_to(Store(root))
    with pytest.raises(PairingError, match="unauthorized"):  # Old signatures name the old key.
        Store(root).claim(fingerprint=fresh, codes={}, **board.claim_body())
    again = _redeemed(Store(root), Device(fresh))
    _assert_bound_only_to(Store(root), again)


def test_first_creation_survives_a_crash_between_state_and_identity(tmp_path, monkeypatch):
    from avibe_device.v2 import Identity, Store

    store, identity = Store(tmp_path), Identity(tmp_path)

    def crash():
        raise KeyboardInterrupt  # Dies after the state (null fingerprint) was written.

    monkeypatch.setattr(identity, "ensure", crash)
    with pytest.raises(KeyboardInterrupt):
        store.initialize(identity)
    assert json.loads((tmp_path / "v2.json").read_text())["identity_fingerprint"] is None
    assert store.status() == {"paired": False, "binding": None}  # Not "unavailable".
    monkeypatch.undo()
    identity._create_key()  # Even a key written before the crash is resumed, not rejected.
    fingerprint = Store(tmp_path).initialize(Identity(tmp_path))
    assert fingerprint == Identity(tmp_path).fingerprint()


def test_a_transient_read_error_never_suggests_reset(tmp_path, monkeypatch):
    import errno
    from avibe_device import v2_service
    from avibe_device.v2 import PairingError, Store

    fingerprint_of(tmp_path)
    real, real_bytes = Path.read_text, Path.read_bytes

    def flaky(self, *args, **kwargs):
        if self.name == "v2.json":
            raise OSError(errno.EIO, "I/O error")
        return real(self, *args, **kwargs)

    for target in ("v2.json", "service-cert.pem", "service-key.pem"):
        def flaky(self, *args, _target=target, **kwargs):
            if self.name == _target:
                raise OSError(errno.EIO, "I/O error")
            return (real_bytes if kwargs.pop("_bytes", False) else real)(self, *args, **kwargs)

        def flaky_bytes(self, *args, _target=target, **kwargs):
            if self.name == _target:
                raise OSError(errno.EIO, "I/O error")
            return real_bytes(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky)
        monkeypatch.setattr(Path, "read_bytes", flaky_bytes)
        with pytest.raises(PairingError, match="state_io"):
            Store(tmp_path).status()
        with pytest.raises(PairingError, match="state_io"):
            v2_service.status(tmp_path)
        with pytest.raises(PairingError, match="state_io"):
            v2_service.reset(tmp_path)
        monkeypatch.undo()
        assert v2_service.status(tmp_path)["state"] == "ok"


def test_rollback_restores_the_recorded_pairing_as_documented(tmp_path):
    import shutil
    from avibe_device.v2 import Store

    fingerprint = fingerprint_of(tmp_path / "live")
    board = _redeemed(Store(tmp_path / "live"), Device(fingerprint))
    shutil.copytree(tmp_path / "live", tmp_path / "backup")
    Store(tmp_path / "live").unpair(Store(tmp_path / "live").status()["binding"]["binding_id"])
    shutil.rmtree(tmp_path / "live")
    shutil.copytree(tmp_path / "backup", tmp_path / "live")
    # Stated boundary: restoring a backup restores its pairing; review and Unpair in Settings.
    _assert_bound_only_to(Store(tmp_path / "live"), board)


def test_service_start_resolves_a_relative_root(short_root, monkeypatch, voice_codec):
    pytest.importorskip("audioop")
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


def test_cross_process_listener_claims_while_the_host_redeems_and_unpairs(short_root, monkeypatch, voice_codec):
    """The listener process writes requests while the host process redeems and unpairs."""
    pytest.importorskip("audioop")
    import http.client
    from avibe_device import v2_service
    from avibe_device.v2 import Identity, PairingError, Store

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(PACKAGE), os.environ.get("PYTHONPATH", "")]))
    port = _port()
    v2_service.start(short_root, bind="127.0.0.1", port=port)
    try:
        fingerprint = Identity(short_root).fingerprint()
        context = _pinned_context(short_root)

        def claim(device):
            connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)
            try:
                connection.request("POST", "/device/v2/claim", body=json.dumps(device.claim_body()),
                                   headers={"Content-Type": "application/json"})
                return json.loads(connection.getresponse().read() or b"{}")
            finally:
                connection.close()

        devices = [Device(fingerprint) for _ in range(3)]
        bound_rounds = 0
        for round_ in range(4):
            # Every claim here comes from 127.0.0.1, so one request per peer: the last claim's
            # code is the only live one; it is the target, and the others race against it.
            shown = {device.public: claim(device).get("code") for device in devices}
            target = devices[-1]
            redeemed = [0]

            def host_side():
                try:
                    v2_service.bind(short_root, code=shown[target.public], bot="main")
                    redeemed[0] = 1
                    v2_service.unpair(short_root, binding_id=v2_service.status(short_root)["binding"]["binding_id"])
                    v2_service.bind(short_root, code="000000", bot="main")
                except PairingError:
                    pass

            with ThreadPoolExecutor(4) as pool:
                futures = [pool.submit(host_side)] + [pool.submit(claim, d) for d in devices]
                [future.result() for future in futures]
            binding = Store(short_root)._read()["binding"]
            assert binding is None or binding["public_key"] == target.public
            bound_rounds += redeemed[0]
            if binding:
                v2_service.unpair(short_root, binding_id=binding["binding_id"])
        assert bound_rounds > 0
    finally:
        v2_service.stop(short_root)


def test_target_is_serialized_with_the_listener_lease(tmp_path):
    from avibe_device import lifecycle, v2_service
    from avibe_device.v2 import PairingError, Store

    store = Store(tmp_path)
    store.redeem(Device(fingerprint_of(tmp_path)).claim(store, {})["code"], "main")

    class Lease:
        root = tmp_path

    with lifecycle.locked(Lease):
        held = lifecycle.claim(Lease)  # A listener holds the lease (started between check and write).
    try:
        with pytest.raises(PairingError, match="stop_device_before_target_change"):
            v2_service.target(tmp_path, bot="other")
        assert store.status()["binding"]["bot"] == "main"
    finally:
        os.close(held)
    assert v2_service.target(tmp_path, bot="other")["binding"]["bot"] == "other"


def test_a_start_that_times_out_ends_its_own_child(tmp_path, monkeypatch):
    import subprocess
    from avibe_device import v2_service
    from avibe_device.v2 import PairingError

    fingerprint_of(tmp_path)
    children = []

    class SlowChild:
        def __init__(self, *args, **kwargs):
            from io import BytesIO
            self.stderr = BytesIO()
            self.pid = 123
            self.terminated = False
            children.append(self)

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True

    monkeypatch.setattr(subprocess, "Popen", SlowChild)
    with pytest.raises(PairingError, match="listener_failed"):
        v2_service.start(tmp_path, bind="127.0.0.1", port=_port(), timeout=0.2)
    assert children and children[0].terminated  # A failed start can never come up later.


def test_start_cannot_report_success_with_a_stuck_loser(tmp_path, monkeypatch):
    import subprocess
    from unittest.mock import Mock
    from avibe_device import v2_service
    from avibe_device.v2 import PairingError

    child = Mock(pid=123)
    child.poll.return_value = None
    child.wait.side_effect = subprocess.TimeoutExpired("serve-v2", 1)
    monkeypatch.setattr(v2_service, "launch", lambda *args, **kwargs: child)
    monkeypatch.setattr(v2_service, "_ready_listener", lambda root: (456, {"host": "127.0.0.1", "port": 9000}))
    with pytest.raises(PairingError, match="listener_failed"):
        v2_service.start(tmp_path, bind="127.0.0.1", port=9000, timeout=2)
    child.terminate.assert_called_once_with()
    child.kill.assert_called_once_with()
    assert child.wait.call_count == 2
    assert all(0 <= call.kwargs["timeout"] <= 2 for call in child.wait.call_args_list)


def test_listener_diagnostics_drop_free_text_and_bound_storage(tmp_path):
    from io import BytesIO
    from types import SimpleNamespace
    from avibe_device import listener_log

    child = SimpleNamespace(pid=100, stderr=BytesIO(b'x' * 50000 + b'\n127.0.0.1/012345 bearer secret\naddress_in_use\n'), wait=lambda: 1)
    listener_log.reap(tmp_path, child, 'untrusted-source-with-secret')
    path = tmp_path / 'plugin.log'
    row = json.loads(path.read_text())
    assert row['source'] == 'service' and row['stderr'] == ['address_in_use']
    assert row['stderr_truncated'] and row['stderr_redacted'] and row['exit_code'] == 1
    assert not any(secret in path.read_text() for secret in ('127.0.0.1', '012345', 'secret'))
    assert path.stat().st_mode & 0o777 == 0o600
    with path.open('ab') as f:
        f.write(b'x' * listener_log.FILE_LIMIT)
    listener_log.event(tmp_path, 'ready', 'runtime')
    assert json.loads(path.read_text())['action'] == 'ready' and path.stat().st_size < listener_log.FILE_LIMIT
    path.unlink()
    unrelated = tmp_path / 'unrelated'
    unrelated.write_text('unchanged')
    path.symlink_to(unrelated)
    listener_log.event(tmp_path, 'ready', 'runtime')
    assert unrelated.read_text() == 'unchanged'


def test_listener_diagnostics_explain_stop_signal_and_bind_failure(short_root, monkeypatch, voice_codec):
    import signal
    import time
    from avibe_device import v2_service
    from avibe_device.v2 import PairingError

    monkeypatch.setenv('PYTHONPATH', os.pathsep.join([str(PACKAGE), os.environ.get('PYTHONPATH', '')]))
    def rows():
        return [json.loads(line) for line in (short_root / 'plugin.log').read_text().splitlines()]

    def exited(pid):
        for _ in range(100):
            match = [r for r in rows() if r['action'] == 'exit' and r['pid'] == pid]
            if match:
                return match[0]
            time.sleep(0.02)
        pytest.fail('listener exit was not recorded')

    for origin in ('settings', 'experiment_off', 'uninstall', 'cli', 'signal'):
        v2_service.start(short_root, bind='127.0.0.1', port=_port(), source='settings')
        pid = next(r['pid'] for r in reversed(rows()) if r['action'] == 'spawn')
        try:
            if origin == 'signal':
                os.kill(pid, signal.SIGTERM)
            else:
                v2_service.stop(short_root, source=origin)
            assert exited(pid)['exit_code'] == 0
            assert any(r['action'] == 'stop_received' and r['pid'] == pid and r['source'] == origin
                       and r['reason'] == ('SIGTERM' if origin == 'signal' else 'control') for r in rows())
        finally:
            v2_service.stop(short_root)
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen()
        with pytest.raises(PairingError, match='listener_failed'):
            v2_service.start(short_root, bind='127.0.0.1', port=occupied.getsockname()[1])
    pid = next(r['pid'] for r in reversed(rows()) if r['action'] == 'spawn')
    failure = exited(pid)
    assert failure['exit_code'] != 0 and failure['stderr'] == ['address_in_use']
    assert '127.0.0.1' not in (short_root / 'plugin.log').read_text()


# Listener lifecycle and lease coherence: every member of the class, against real processes.
def _spawned_pid(root):
    return json.loads((root / "serve.lock").read_text())["pid"]


@pytest.fixture
def lifecycle_env(short_root, monkeypatch, voice_codec):
    pytest.importorskip("audioop")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(PACKAGE), os.environ.get("PYTHONPATH", "")]))
    fingerprint_of(short_root)
    return short_root


def test_stop_after_concurrent_starts_cannot_revive_listener(lifecycle_env, monkeypatch):
    import queue
    import subprocess
    import time
    from avibe_device import v2_service
    from avibe_device.v2_server import lease_held, listener

    root = lifecycle_env
    address = {"host": "127.0.0.1", "port": _port()}
    spawned = queue.Queue()
    popen = subprocess.Popen

    def gated(argv, **kwargs):
        if "serve-v2" not in argv:
            return popen(argv, **kwargs)
        # Keep the same PID and exec the real, unmodified command only on stdin EOF.
        wait = "import os, sys; os.read(0, 1); os.execv(sys.argv[1], sys.argv[1:])"
        kwargs["stdin"] = subprocess.PIPE
        child = popen([argv[0], "-S", "-c", wait, *argv], **kwargs)
        spawned.put(child)
        return child

    def start():
        return v2_service.start(root, bind=address["host"], port=address["port"])["listener"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        with monkeypatch.context() as gate:
            gate.setattr(subprocess, "Popen", gated)
            first = pool.submit(start)
            delayed = spawned.get(timeout=8)
        try:
            assert start() == first.result(timeout=8) == address
            assert _spawned_pid(root) != delayed.pid
            exited_at_return = delayed.poll() is not None
            assert v2_service.stop(root)["listener"] is None
            delayed.stdin.close()
            # Wait for exit or readiness, not just a quiet instant before the child runs.
            deadline = time.monotonic() + 8
            while delayed.poll() is None and listener(root) is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert listener(root) is None and not lease_held(root)
            assert exited_at_return
        finally:
            delayed.kill()
            delayed.stdin.close()
            delayed.wait(timeout=5)
            v2_service.stop(root)


def test_listener_lifecycle_matrix(lifecycle_env, monkeypatch):
    import signal
    import threading
    import time
    from avibe_device import lifecycle, v2_service
    from avibe_device.v2 import PairingError
    from avibe_device.v2_server import lease_held, listener

    root = lifecycle_env

    class Lease:
        pass

    Lease.root = root

    # (3)(4) A killed listener leaves its record; nothing reads it as ready, before or during a restart.
    port = _port()
    v2_service.start(root, bind="127.0.0.1", port=port)
    record = (root / "listener.json").read_text()
    os.kill(_spawned_pid(root), signal.SIGKILL)
    for _ in range(100):
        if not lease_held(root):
            break
        time.sleep(0.05)
    assert (root / "listener.json").read_text() == record  # The stale record survived the crash.
    assert listener(root) is None and v2_service.status(root)["descriptor"] is None
    with lifecycle.locked(Lease):
        held = lifecycle.claim(Lease)  # A target/reset-style holder that has not stamped yet.
    try:
        # The narrowest window: the lease taken over, not stamped yet, the record still present and
        # naming the same (dead) owner. The owner's liveness check refuses it.
        assert listener(root) is None
        lifecycle.register(held)  # A new holder stamps its nonce: the old record never matches.
        assert listener(root) is None
    finally:
        os.close(held)

    # Port taken: the new listener holds the lease, never publishes, and start reports failure.
    with socket.socket() as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        taken = blocker.getsockname()[1]
        with pytest.raises(PairingError, match="listener_failed"):
            v2_service.start(root, bind="127.0.0.1", port=taken, timeout=4)
    assert listener(root) is None and not lease_held(root)

    # (8) Put all three starts past the idempotent fast path before any child wins.
    port = _port()
    results = []
    children = []
    contenders = threading.Barrier(3, timeout=8)
    launch = v2_service.launch

    def concurrent_launch(*args, **kwargs):
        contenders.wait()
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    def begin():
        try:
            results.append(v2_service.start(root, bind="127.0.0.1", port=port)["listener"])
        except PairingError as error:
            results.append(error.code)

    with monkeypatch.context() as starts:
        starts.setattr(v2_service, "launch", concurrent_launch)
        threads = [threading.Thread(target=begin) for _ in range(3)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
    assert results == [{"host": "127.0.0.1", "port": port}] * 3  # Every caller sees the one listener.
    pid = _spawned_pid(root)
    assert len(children) == 3
    for child in children:
        if child.pid != pid:
            child.wait(timeout=5)
    assert [child.pid for child in children if child.poll() is None] == [pid]

    # (2) target and (6) reset need the lease: refused while a listener serves.
    with pytest.raises(PairingError, match="stop_device_before_target_change"):
        v2_service.target(root, bot="other")
    with pytest.raises(PairingError, match="stop_listener_first"):
        v2_service.reset(root)

    # (5) stop racing start: afterwards either nothing runs, or exactly one ready listener.
    def stopper():
        v2_service.stop(root)

    threads = [threading.Thread(target=stopper), threading.Thread(target=begin)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    ready = listener(root)
    assert ready is None or ready == {"host": "127.0.0.1", "port": port}
    assert lease_held(root) == (ready is not None)
    v2_service.stop(root)
    assert not lease_held(root) and listener(root) is None
    import psutil

    for _ in range(100):
        if not psutil.pid_exists(pid):
            break
        time.sleep(0.05)
    assert not psutil.pid_exists(pid)  # Gone and reaped: neither orphaned nor a zombie.

    # (C) Readers never take the lease: hammering listener()/status() never makes a start fail.
    stop_reading = threading.Event()

    def reader():
        while not stop_reading.is_set():
            listener(root)
            v2_service.status(root)

    readers = [threading.Thread(target=reader) for _ in range(4)]
    [thread.start() for thread in readers]
    try:
        for _ in range(10):
            assert v2_service.start(root, bind="127.0.0.1", port=port)["listener"] == {
                "host": "127.0.0.1", "port": port}
            v2_service.stop(root)
    finally:
        stop_reading.set()
        [thread.join() for thread in readers]

    # A record whose protocol is not v2, or whose process is alive but is not the lease owner,
    # is not ready either.
    v2_service.start(root, bind="127.0.0.1", port=port)
    good = json.loads((root / "listener.json").read_text())
    for forged in ({**good, "protocol": "v1"}, {**good, "pid": os.getpid()}, {**good, "created": 0}):
        (root / "listener.json").write_text(json.dumps(forged))
        assert listener(root) is None
    (root / "listener.json").write_text(json.dumps(good))
    assert listener(root) == {"host": "127.0.0.1", "port": port}
    v2_service.stop(root)

    # (1) is test_a_start_that_times_out_ends_its_own_child; (7) bind against a stopped listener:
    with pytest.raises(PairingError, match="wrong_or_expired"):
        v2_service.bind(root, code="123456", bot="main")
