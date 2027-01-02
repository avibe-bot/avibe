"""Certificate-client boundary: fake paired backend, real local keys/files/TLS.

These contracts were not reachable through the Phase 0 ingress tests: issuance,
restart recovery, scheduling, retirement, and atomic selection precede ingress.
Each test names the regression it protects. No CA, cloud API, or real home is used.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import ssl
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import V2Config, config_file_lock
from vibe import direct_certificates as certificates
from vibe import remote_access
from vibe.direct_certificates import DirectCertificateClient, discard_direct_certificates
from vibe.direct_ingress import DirectIngress

HOST = "hermetic-app.avibe.bot"
_DEVICE_REQUEST = remote_access._device_json_request


def fingerprint(public_key):
    return base64.urlsafe_b64encode(hashlib.sha256(public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )).digest()).decode().rstrip("=")


class Backend:
    """Only the documented wire contract; no replacement of client logic."""

    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.orders = {}
        self.first_order_id = "certord_1"
        self.current = None
        self.error = None
        self.lose_start = False
        self.advance_response = None
        self.start_next_poll = 120
        self.ca_key = ec.generate_private_key(ec.SECP256R1())
        self.ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Hermetic certificate test CA")])
        now = datetime.fromtimestamp(clock.now, timezone.utc)
        self.ca = (x509.CertificateBuilder().subject_name(self.ca_name).issuer_name(self.ca_name)
                   .public_key(self.ca_key.public_key()).serial_number(1)
                   .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                   .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.ca_key.public_key()), critical=False)
                   .sign(self.ca_key, hashes.SHA256()))

    def issue(self, public_key=None, *, sans=None, expired=False, future=False):
        if public_key is None:
            public_key = next(reversed(self.orders.values()))["csr"].public_key()
        now = datetime.fromtimestamp(self.clock.now, timezone.utc)
        start = now + timedelta(days=1) if future else now - timedelta(days=2)
        end = now - timedelta(days=1) if expired else now + timedelta(days=14)
        leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)]))
                .issuer_name(self.ca_name).public_key(public_key).serial_number(x509.random_serial_number())
                .not_valid_before(start).not_valid_after(end)
                .add_extension(x509.SubjectAlternativeName(sans or [x509.DNSName(HOST)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.ca_key.public_key()), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
                .sign(self.ca_key, hashes.SHA256()))
        return {
            "certificate_pem": (leaf.public_bytes(serialization.Encoding.PEM) + self.ca.public_bytes(serialization.Encoding.PEM)).decode(),
            "public_key_fingerprint": fingerprint(public_key),
            "certificate_not_after": leaf.not_valid_after_utc.isoformat(),
            "direct_access_allowed": True,
        }

    def __call__(self, config, method, suffix, payload=None, **kwargs):
        assert config.remote_access.vibe_cloud.instance_id == "instance-one"
        assert kwargs["timeout"] == 8.0
        self.calls.append((method, suffix, copy.deepcopy(payload)))
        if self.error:
            if callable(self.error):
                return self.error(config, method, suffix, payload)
            raise self.error
        if suffix == "certificates/current":
            assert method == "GET" and payload is None
            return copy.deepcopy(self.current)
        if suffix == "certificates/orders":
            assert method == "POST"
            assert set(payload) == {"csr_pem", "purpose"}
            csr = x509.load_pem_x509_csr(payload["csr_pem"].encode())
            assert csr.is_signature_valid
            assert isinstance(csr.public_key().curve, ec.SECP256R1)
            assert list(csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value) == [x509.DNSName(HOST)]
            fp = fingerprint(csr.public_key())
            if fp not in self.orders:
                self.orders[fp] = {"csr": csr, "pem": payload["csr_pem"], "id": self.first_order_id if not self.orders else f"certord_{len(self.orders) + 1}"}
            assert payload["csr_pem"] == self.orders[fp]["pem"], "restart/lost reply changed the CSR"
            if self.lose_start:
                self.lose_start = False
                raise TimeoutError("synthetic lost start response")
            response = {"order_id": self.orders[fp]["id"], "status": "queued", "hostname": HOST,
                        "public_key_fingerprint": fp, "certificate_pem": None, "certificate_not_after": None}
            if self.start_next_poll is not None:
                response["next_poll_at"] = datetime.fromtimestamp(
                    self.clock.now + self.start_next_poll, timezone.utc
                ).isoformat()
            return response
        assert suffix.endswith("/advance") and method == "POST" and payload is None
        order = next(order for order in self.orders.values() if order["id"] == suffix.split("/")[-2])
        self.current = self.issue(order["csr"].public_key())
        if self.advance_response is not None:
            return {**self.advance_response, "order_id": order["id"], "hostname": HOST}
        return {**self.current, "order_id": order["id"], "hostname": HOST, "status": "issued", "next_poll_at": None}


@pytest.fixture
def setup(monkeypatch):
    """Real config under conftest's temporary AVIBE_HOME; only HTTP is faked."""
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = "instance-one"
    cloud.instance_secret = "test-device-secret-not-a-real-credential"
    cloud.public_url = f"https://{HOST}"
    cloud.backend_url = "https://control.invalid"
    config.save()
    clock = SimpleNamespace(now=float(int(time.time())), monotonic=time.monotonic())
    monkeypatch.setattr(certificates, 'suspend_elapsed', lambda: clock.monotonic)
    monkeypatch.setattr(certificates, "time", SimpleNamespace(time=lambda: clock.now))
    backend = Backend(clock)
    monkeypatch.setattr(remote_access, "_device_json_request", backend)
    return SimpleNamespace(client=DirectCertificateClient(), clock=clock, backend=backend, config=config)


def due(env, result):
    env.clock.now = result.next_poll_at
    return env.client.poll(allowed=True)


def installed(env):
    first = env.client.poll(allowed=True)
    result = due(env, first)
    assert result.ready and result.reload_required
    return result


def test_expected_pairing_fence_rejects_replacement_before_order_request(setup):
    """A worker authorized for A cannot order after B is installed while it waits."""
    env = setup
    expected = remote_access._pairing_identity_fingerprint(
        remote_access._pairing_identity_from_cloud(env.config.remote_access.vibe_cloud)
    )
    replacement = json.loads(paths.get_config_path().read_text(encoding="utf-8"))
    replacement["remote_access"]["vibe_cloud"]["instance_id"] = "instance-two"
    result_box = []

    with config_file_lock():
        worker = threading.Thread(
            target=lambda: result_box.append(
                env.client.poll(
                    allowed=True,
                    expected_pairing_fingerprint=expected,
                )
            )
        )
        worker.start()
        time.sleep(0.05)
        write_atomic(paths.get_config_path(), json.dumps(replacement) + "\n")

    worker.join(timeout=5)
    assert not worker.is_alive()
    assert result_box and result_box[0].status == "pairing_changed"
    assert result_box[0].last_error_code == "pairing_changed"
    assert env.backend.calls == []
    assert not (paths.get_state_dir() / "direct").exists()


def _caller_grant(env):
    env.config.remote_access.vibe_cloud.direct = True
    env.config.save()
    return {
        "allowed": True,
        "expected_pairing_fingerprint": remote_access._pairing_identity_fingerprint(
            remote_access._pairing_identity_from_cloud(env.config.remote_access.vibe_cloud)
        ),
        "permission_deadline": env.clock.monotonic + 900,
    }


def _withdraw_grant(env, change):
    if change == "expired":
        env.clock.monotonic += 901
    else:
        with config_file_lock():
            config = V2Config.load()
            if change == "off":
                config.remote_access.vibe_cloud.direct = False
            else:
                config.remote_access.vibe_cloud.instance_id = "instance-two"
            config.save()


@pytest.mark.parametrize("change", ["expired", "off", "pairing"])
def test_initial_worker_waiting_for_lock_cannot_allocate_after_withdrawal(setup, monkeypatch, change):
    env = setup
    grant = _caller_grant(env)
    waiting = threading.Event()
    real_lock = certificates.config_file_lock

    @contextmanager
    def observed_lock():
        waiting.set()
        with real_lock():
            yield

    monkeypatch.setattr(certificates, "config_file_lock", observed_lock)
    results = []
    with real_lock():
        worker = threading.Thread(target=lambda: results.append(env.client.poll(**grant)))
        worker.start()
        assert waiting.wait(2)
        _withdraw_grant(env, change)
    worker.join(3)
    assert not worker.is_alive()
    assert results[0].status in {"disabled", "pairing_changed"}
    assert not env.backend.calls
    assert not (paths.get_state_dir() / "direct").exists()


@pytest.mark.parametrize("change", ["expired", "off", "pairing"])
def test_prepared_order_rechecks_live_authorization_before_dispatch(setup, monkeypatch, change):
    env = setup
    grant = _caller_grant(env)
    prepared, release = threading.Event(), threading.Event()
    real_lock = certificates.config_file_lock
    entered = 0

    @contextmanager
    def pause_after_preparation():
        nonlocal entered
        entered += 1
        first = entered == 1
        with real_lock():
            yield
        if first:
            prepared.set()
            assert release.wait(3)

    monkeypatch.setattr(certificates, "config_file_lock", pause_after_preparation)
    results = []
    worker = threading.Thread(target=lambda: results.append(env.client.poll(**grant)))
    worker.start()
    try:
        assert prepared.wait(2)
        _withdraw_grant(env, change)
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()
    assert results[0].status in {"disabled", "pairing_changed"}
    assert not env.backend.calls


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), float("-inf"), 0, True, "900"])
def test_invalid_or_expired_permission_deadline_is_inert(setup, deadline):
    grant = _caller_grant(setup)
    grant["permission_deadline"] = deadline
    result = setup.client.poll(**grant)
    assert result.last_error_code == "permission_expired"
    assert not setup.backend.calls
    assert not (paths.get_state_dir() / "direct").exists()


def test_fresh_caller_grant_positive_control(setup):
    result = setup.client.poll(**_caller_grant(setup))
    assert result.status == "queued"
    assert len(setup.backend.calls) == 1


@pytest.mark.parametrize("change", ["expired", "off", "pairing"])
def test_response_after_authorization_withdrawal_is_not_published(setup, change):
    env = setup
    grant = _caller_grant(env)
    issued = installed(env)
    env.clock.now = issued.next_poll_at
    previous = json.loads((paths.get_state_dir() / "direct/state.json").read_text())
    renewed = env.backend.issue()

    def late_response(config, method, suffix, payload):
        _withdraw_grant(env, change)
        return renewed

    env.backend.error = late_response
    result = env.client.poll(**grant)
    assert not result.ready and not result.reload_required
    assert result.certificate_file is None and result.key_file is None
    current = json.loads((paths.get_state_dir() / "direct/state.json").read_text())
    assert current["active_certificate"] == previous["active_certificate"]


@pytest.mark.parametrize('refusal', ['403', 'current_false'])
async def test_late_certificate_refusal_fences_pre_refusal_heartbeat(setup, monkeypatch, refusal):
    import asyncio
    from vibe import direct_lifecycle as lifecycle
    from tests.test_direct_lifecycle import FakeSupervisor, _owner, _permission, _wait

    env = setup
    installed(env)
    entered, release = threading.Event(), threading.Event()
    def refuse(config, method, suffix, payload):
        assert (method, suffix) == ('GET', 'certificates/current')
        entered.set()
        assert release.wait(3)
        if refusal == '403':
            raise remote_access.BackendRequestError(403, {'error': 'direct_access_not_allowed'})
        return {'direct_access_allowed': False}
    class Trial(FakeSupervisor):
        def __init__(self, *args, relay_policy):
            assert relay_policy == 'public-trial-v1'
            super().__init__(*args)
    env.backend.error = refuse
    monkeypatch.setattr(lifecycle, 'time', SimpleNamespace(time=lambda: env.clock.now))
    monkeypatch.setattr(lifecycle, 'suspend_elapsed', lambda: env.clock.monotonic)
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
    async with _owner(env.config, [], cert=env.client, supervisor_type=Trial) as (owner, _, _, rv):
        try:
            await _permission(owner, env.config, public_traversal_allowed=True)
            await _wait(lambda: rv.endpoint is not None)
            env.clock.now = owner._poll_at
            owner._wake.set()
            await _wait(entered.is_set)
            env.clock.monotonic += 899
            await _permission(owner, env.config, public_traversal_allowed=True)
            stale = owner.runtime_status_request(env.config)
            env.clock.monotonic += 2  # original worker deadline passed; renewed grant is live
            assert owner._permission_fresh()
        finally:
            release.set()
        await _wait(lambda: owner.status().reason == 'permission_denied' and rv.endpoint is None)
        owner.submit_runtime_status_response(stale, {'direct_access_allowed': True, 'public_traversal_allowed': True})
        await asyncio.sleep(0)
        assert not owner._permission_fresh() and not owner._public_traversal_allowed
        assert certificates._load().blocked
        env.backend.error = None
        await _permission(owner, env.config, public_traversal_allowed=True)
        await _wait(lambda: rv.endpoint is not None)


@pytest.mark.parametrize('change,expected', [('pairing', 'pairing_changed'), ('off', 'direct_paths_disabled')])
def test_late_403_does_not_latch_against_replaced_pairing_or_local_off(setup, change, expected):
    env = setup
    grant = _caller_grant(env)
    def refuse(config, method, suffix, payload):
        _withdraw_grant(env, change)
        env.clock.monotonic += 901
        raise remote_access.BackendRequestError(403, {'error': 'direct_access_not_allowed'})
    env.backend.error = refuse
    result = env.client.poll(**grant)
    assert result.last_error_code == expected and not result.ready
    assert not certificates._load().blocked


def test_backend_shared_spki_fingerprint_vector():
    """Pin the cross-language wire fingerprint, not merely a self-consistent hash.

    Public-only vector from avibe-backend#325, docs/direct-certificates.md §2.1.
    """
    key = serialization.load_pem_public_key(b"""-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEDwM6UHPKK/wooGd23NPde6d+Jw66
AwBoSuuvp3E1xcvJVobl+aNNp6tMByJ5TupmdROp/Tg2kCYAZ0eo85R0QA==
-----END PUBLIC KEY-----
""")
    assert certificates._public_fingerprint(key) == "t25CGk8zgvqwtE3DKL27jeWKBiNqUvVC7CZpPRChs98"


def test_order_server_deadline_uses_five_second_floor_and_missing_deadline_keeps_thirty_seconds(setup):
    """Backend scheduling is authoritative when present; absent means the conservative floor."""
    env = setup
    env.backend.start_next_poll = 2
    queued = env.client.poll(allowed=True)
    assert queued.next_poll_at - env.clock.now == 5
    env.backend.advance_response = {
        "status": "pending", "public_key_fingerprint": queued.public_key_fingerprint,
        "certificate_pem": None, "next_poll_at": None,
    }
    pending = due(env, queued)
    assert pending.next_poll_at - env.clock.now == 30


def test_first_issuance_and_restart_reuse_exact_csr_and_never_send_a_key(setup, caplog):
    """A lost POST response/restart must not duplicate the key or signing request."""
    env = setup
    env.backend.lose_start = True
    first = env.client.poll(allowed=True)
    assert not first.ready and first.last_error_code == "backend_unavailable"
    env.client = DirectCertificateClient()
    queued = due(env, first)
    assert len(env.backend.orders) == 1
    before = len(env.backend.calls)
    env.client = DirectCertificateClient()
    assert not env.client.poll(allowed=True).ready
    assert len(env.backend.calls) == before
    result = due(env, queued)
    assert result.ready and result.reload_required
    key = Path(result.key_file).read_text()
    assert key.startswith("-----BEGIN PRIVATE KEY-----")
    assert key not in caplog.text
    assert key not in json.dumps([asdict(first), asdict(queued), asdict(result), env.backend.calls])
    state = (paths.get_state_dir() / "direct/state.json").read_text()
    assert key not in state and env.config.remote_access.vibe_cloud.instance_secret not in state
    assert result.public_key_fingerprint == next(iter(env.backend.orders))
    if os.name == "posix":
        assert stat.S_IMODE(Path(result.key_file).stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(result.key_file).parent.stat().st_mode) == 0o700
    assert env.backend.calls[-1][0:2] == ("POST", "certificates/orders/certord_1/advance")


@pytest.mark.parametrize("bad", ["key", "san", "extra_san", "expired", "future", "garbage", "broken_intermediate", "private_key_suffix"])
def test_invalid_chain_keeps_previous_pair_byte_for_byte(setup, bad):
    """No key/name/validity/parse failure may replace a previously usable pair."""
    env = setup
    previous = installed(env)
    key_before, chain_before = Path(previous.key_file).read_bytes(), Path(previous.certificate_file).read_bytes()
    kwargs = {}
    if bad == "key":
        kwargs["public_key"] = ec.generate_private_key(ec.SECP256R1()).public_key()
    if bad == "san":
        kwargs["sans"] = [x509.DNSName("wrong-app.avibe.bot")]
    if bad == "extra_san":
        kwargs["sans"] = [x509.DNSName(HOST), x509.UniformResourceIdentifier("https://other.invalid")]
    if bad in {"expired", "future"}:
        kwargs[bad] = True
    candidate = env.backend.issue(**kwargs)
    # Correct envelope metadata must not substitute for checking the actual key.
    candidate["public_key_fingerprint"] = previous.public_key_fingerprint
    if bad == "garbage":
        candidate["certificate_pem"] = "not a certificate"
    if bad == "broken_intermediate":
        candidate["certificate_pem"] += "\n-----BEGIN CERTIFICATE-----\nYmFk\n-----END CERTIFICATE-----\n"
    if bad == "private_key_suffix":
        candidate["certificate_pem"] += key_before.decode()
    env.backend.current = candidate
    result = due(env, previous)
    assert not result.reload_required
    assert result.last_error_code == "invalid_certificate"
    assert Path(previous.key_file).read_bytes() == key_before
    assert Path(previous.certificate_file).read_bytes() == chain_before
    assert result.key_file == previous.key_file and result.certificate_file == previous.certificate_file


def test_current_renewal_is_reload_once_without_new_order(setup):
    """Backend-owned same-key renewal changes the active leaf, not the local key."""
    env = setup
    first = installed(env)
    same = due(env, first)
    assert same.ready and not same.reload_required
    env.backend.current = env.backend.issue()
    renewed = due(env, same)
    assert renewed.ready and renewed.reload_required
    assert renewed.key_file == first.key_file and renewed.certificate_file != first.certificate_file
    assert not Path(first.certificate_file).exists()
    assert not due(env, renewed).reload_required
    assert len(env.backend.orders) == 1
    assert [method for method, suffix, _ in env.backend.calls if suffix == "certificates/current"] == ["GET"] * 3


@pytest.mark.parametrize("code,status", [
    ("invalid_device_secret", 401), ("instance_credential_mismatch", 409),
    ("instance_inactive", 403), ("instance_not_found", 404),
    ("cloud_policy_unavailable", 503), ("missing_route", 404), ("timeout", 0),
    ("certificate_key_rotation_rate_limited", 429),
])
def test_backend_failures_are_quiet_bounded_and_resumable(setup, caplog, code, status):
    """Credential failures, old backends and transport errors cannot escape or spin."""
    env = setup
    env.backend.error = TimeoutError("sensitive synthetic detail") if not status else remote_access.BackendRequestError(status, {
        "error": code, "detail": "sensitive synthetic detail",
        "retry_at": datetime.fromtimestamp(env.clock.now + 900, timezone.utc).isoformat(),
    })
    result = env.client.poll(allowed=True)
    assert not result.ready and not result.reload_required
    assert result.next_poll_at >= env.clock.now + (60 if not status else 900)
    assert result.last_error_code == {"missing_route": "unavailable", "timeout": "backend_unavailable"}.get(code, code)
    env.client = DirectCertificateClient()
    for _ in range(3):
        env.client.poll(allowed=True)
    assert len(env.backend.calls) == 1
    assert "sensitive synthetic detail" not in caplog.text + repr(result)
    if not status:
        for interval in (120, 240, 480, 960, 1920, 3600, 3600):
            env.clock.now = result.next_poll_at
            result = env.client.poll(allowed=True)
            assert result.next_poll_at == env.clock.now + interval
    env.backend.error = None
    recovered = due(env, result)
    assert recovered.status == "queued"


@pytest.mark.parametrize("source", ["error", "current"])
def test_policy_denial_stays_blocked_across_restart_until_explicit_permission(setup, source):
    """A stale allowed=True input must not override backend denial on every tick."""
    env = setup
    if source == "current":
        previous = installed(env)
        env.backend.current["direct_access_allowed"] = False
        result = due(env, previous)
    else:
        env.backend.error = remote_access.BackendRequestError(403, {"error": "direct_access_not_allowed"})
        result = env.client.poll(allowed=True)
    assert not result.ready and result.status == "blocked"
    count = len(env.backend.calls)
    env.client = DirectCertificateClient()
    env.clock.now += 86400
    assert not env.client.poll(allowed=True).ready
    assert len(env.backend.calls) == count
    env.backend.error = None
    if env.backend.current:
        env.backend.current["direct_access_allowed"] = True
    env.client.poll(allowed=True, resume=True)
    assert len(env.backend.calls) == count + 1


def test_no_request_or_key_without_opt_in_and_no_poll_before_server_deadline(setup):
    """Creation is opt-in only; next_poll_at survives restart and clock rollback."""
    env = setup
    assert env.client.poll(allowed=False).status == "disabled"
    assert not (paths.get_state_dir() / "direct").exists() and not env.backend.calls
    result = env.client.poll(allowed=True)
    assert result.next_poll_at == env.clock.now + 120
    env.client = DirectCertificateClient()
    env.clock.now = result.next_poll_at - 0.01
    assert env.client.poll(allowed=True).status == "queued"
    assert len(env.backend.calls) == 1
    assert due(env, result).ready


def test_rotation_keeps_active_pair_until_new_pair_commits_then_deletes_old(setup):
    """Pending rotation must never pair an old leaf with a new private key."""
    env = setup
    old = installed(env)
    queued = env.client.poll(allowed=True, rotate_key=True)
    assert queued.ready and not queued.reload_required and queued.key_file == old.key_file
    assert len(list(Path(old.key_file).parent.glob("key-*.pem"))) == 2
    assert env.backend.calls[-1][2]["purpose"] == "key_rotation"
    env.client = DirectCertificateClient()
    new = due(env, queued)
    assert new.ready and new.reload_required and new.key_file != old.key_file
    assert queued.public_key_fingerprint == old.public_key_fingerprint
    assert queued.pending_key_fingerprint == new.public_key_fingerprint != old.public_key_fingerprint
    assert new.pending_key_fingerprint is None
    assert not Path(old.key_file).exists() and not Path(old.certificate_file).exists()
    assert len(list(Path(new.key_file).parent.glob("key-*.pem"))) == 1


@pytest.mark.parametrize("field,value", [
    ("instance_id", "instance-two"), ("public_url", "https://different-app.avibe.bot"),
    ("instance_secret", "replacement-test-device-secret"), ("session_secret", "replacement-test-session-secret"),
    ("enabled", False),
])
def test_pairing_change_and_unpair_discard_every_pair_through_real_config_save(setup, field, value):
    """The generic config save must retire active and pending keys, not only pair()."""
    from vibe import api

    env = setup
    old = installed(env)
    env.client.poll(allowed=True, rotate_key=True)
    assert len(list(Path(old.key_file).parent.glob("key-*.pem"))) == 2
    api.save_config({"remote_access": {"vibe_cloud": {field: value}}})
    assert not Path(old.key_file).parent.exists()
    discard_direct_certificates()  # idempotent no-op


@pytest.mark.parametrize("field,value", [("instance_id", "different"), ("public_url", "http://invalid-for-tls.test")])
def test_client_detects_out_of_band_identity_change_without_request(setup, field, value):
    """A restored/externally edited config cannot adopt another pairing's key."""
    env = setup
    old = installed(env)
    setattr(env.config.remote_access.vibe_cloud, field, value)
    env.config.save()
    assert not env.client.poll(allowed=False).ready
    assert not Path(old.key_file).exists()


@pytest.mark.parametrize("content", [b"{broken", b'{"schema_version": 999}', b'[]'])
def test_unknown_or_corrupt_state_is_discarded_with_no_startup_failure(setup, content, caplog):
    """Optional-file corruption/version skew must retire credentials, not crash."""
    env = setup
    old = installed(env)
    Path(old.key_file).parent.joinpath("state.json").write_bytes(content)
    assert env.client.poll(allowed=False).status == "disabled"
    assert not Path(old.key_file).parent.exists()
    assert "Discarding invalid or unsupported direct certificate state" in caplog.text


def test_late_backend_response_cannot_recreate_unpaired_files(setup):
    """An in-flight order completion loses publication authority after unpair."""
    from vibe import api

    env = setup
    def revoke(*_args):
        api.save_config({"remote_access": {"vibe_cloud": {"enabled": False}}})
        return {"untrusted": "late response"}
    env.backend.error = revoke
    result = env.client.poll(allowed=True)
    assert result.status == "pairing_changed" and not result.ready
    assert not (paths.get_state_dir() / "direct").exists()


def test_atomic_chain_write_failure_preserves_active_pair_and_sanitizes_exception(setup, monkeypatch, caplog):
    """A failed rename must not publish paths or leak exception text/key bytes."""
    env = setup
    old = installed(env)
    key = Path(old.key_file).read_bytes()
    chain = Path(old.certificate_file).read_bytes()
    env.backend.current = env.backend.issue()
    original = certificates.write_atomic
    def fail_chain(path, data, **kwargs):
        if path.name.startswith("chain-"):
            raise OSError(key.decode())
        return original(path, data, **kwargs)
    monkeypatch.setattr(certificates, "write_atomic", fail_chain)
    result = due(env, old)
    assert result.ready and not result.reload_required and result.certificate_file == old.certificate_file
    assert Path(old.key_file).read_bytes() == key and Path(old.certificate_file).read_bytes() == chain
    assert key.decode() not in caplog.text + repr(result)


def test_manifest_commit_failure_keeps_old_selection_and_recovers_on_restart(setup, monkeypatch):
    """Publishing a chain is not an install until the manifest swap succeeds."""
    env = setup
    old = installed(env)
    old_chain = Path(old.certificate_file).read_bytes()
    env.backend.current = env.backend.issue()
    original = certificates.write_atomic
    fail = True
    def fail_manifest(path, data, **kwargs):
        nonlocal fail
        if path.name == "state.json" and json.loads(data).get("active_certificate") != Path(old.certificate_file).stem.removeprefix("chain-") and fail:
            fail = False
            raise OSError("synthetic full disk")
        return original(path, data, **kwargs)
    monkeypatch.setattr(certificates, "write_atomic", fail_manifest)
    result = due(env, old)
    assert not result.ready and not result.reload_required and result.last_error_code == "local_state_unavailable"
    assert Path(old.certificate_file).read_bytes() == old_chain and Path(old.key_file).exists()
    env.client = DirectCertificateClient()
    result = due(env, result)
    assert result.ready and result.reload_required and result.key_file == old.key_file
    assert not Path(old.certificate_file).exists()


def test_second_client_observes_persisted_request_lease_without_another_request(setup):
    """Separate clients/process restarts must not concurrently advance one order."""
    env = setup
    observed = []
    def concurrent(*_args):
        observed.append(DirectCertificateClient().poll(allowed=True))
        raise TimeoutError("synthetic first request in progress")
    env.backend.error = concurrent
    result = env.client.poll(allowed=True)
    assert len(env.backend.calls) == 1 and len(observed) == 1
    assert observed[0].next_poll_at > env.clock.now and result.next_poll_at > env.clock.now


def test_key_not_in_state_migration_backup_or_config_projection(setup):
    """State backups must remain allowlisted, never recursively bundle direct/."""
    import sqlite3

    from storage.backups import create_sqlite_migration_backup
    from storage.importer import _backup_json_state
    from vibe import api

    result = installed(setup)
    key = Path(result.key_file).read_bytes()
    database = paths.get_sqlite_state_path()
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE fixture(value TEXT)")
    backups = [_backup_json_state(paths.get_state_dir()), create_sqlite_migration_backup(database)]
    for backup in backups:
        assert not (backup / "direct").exists()
        for path in backup.rglob("*"):
            if path.is_file():
                assert key not in path.read_bytes()
    assert key.decode() not in json.dumps(api.config_to_payload(V2Config.load(), include_secrets=True))


@pytest.mark.parametrize("known", [True, False])
def test_conflicting_order_resumes_owned_key_or_cancels_unrecoverable_key(setup, known):
    """A conflict supplies its own scoped ID; never invent a list/lookup route."""
    env = setup
    queued = env.client.poll(allowed=True)
    conflict_fp = next(iter(env.backend.orders))
    if not known:
        discard_direct_certificates()  # loss of the prior key, not a backend reset
    else:
        # Simulate a lost response without losing the original key/CSR.
        state_path = paths.get_state_dir() / "direct/state.json"
        saved = json.loads(state_path.read_text())
        saved.update(order_id=None, status="new")
        state_path.write_text(json.dumps(saved))
    deadline = queued.next_poll_at + 600
    conflict = remote_access.BackendRequestError(409, {
        "error": "certificate_order_in_progress", "order_id": "certord_1",
        "public_key_fingerprint": conflict_fp,
        "next_poll_at": datetime.fromtimestamp(deadline, timezone.utc).isoformat(),
    })
    env.backend.error = conflict
    env.clock.now = queued.next_poll_at
    result = env.client.poll(allowed=True)
    assert result.next_poll_at == deadline
    count = len(env.backend.calls)
    env.client = DirectCertificateClient()
    env.client.poll(allowed=True)
    assert len(env.backend.calls) == count
    if known:
        env.backend.error = None
        result = due(env, result)
        assert result.ready and result.public_key_fingerprint == conflict_fp
        assert env.backend.calls[-1][1] == "certificates/orders/certord_1/advance"
    else:
        # A cancellation acknowledgement may contain a later cleanup deadline.
        env.backend.error = lambda *_: {"next_poll_at": datetime.fromtimestamp(deadline + 120, timezone.utc).isoformat()}
        cancelled = due(env, result)
        assert env.backend.calls[-1][1] == "certificates/orders/certord_1/cancel"
        assert cancelled.next_poll_at == deadline + 120
        env.backend.error = conflict
        waiting = due(env, cancelled)
        assert env.backend.calls[-1][1] == "certificates/orders"
        waiting = due(env, waiting)
        assert env.backend.calls[-1][1] == "certificates/orders", "cleanup waiting must not cancel in a loop"
        env.backend.error = None
        replacement = due(env, waiting)
        result = due(env, replacement)
        assert result.ready and result.public_key_fingerprint != conflict_fp


def test_conflict_with_still_owned_active_key_abandons_pending_rotation_safely(setup):
    """An in-flight backend renewal may own the old key when rotation is requested."""
    env = setup
    old = installed(env)
    env.backend.error = remote_access.BackendRequestError(409, {
        "error": "certificate_order_in_progress", "order_id": "certord_1",
        "public_key_fingerprint": old.public_key_fingerprint,
        "next_poll_at": datetime.fromtimestamp(env.clock.now + 300, timezone.utc).isoformat(),
    })
    result = env.client.poll(allowed=True, rotate_key=True)
    assert result.key_file == old.key_file and len(list(Path(old.key_file).parent.glob("key-*.pem"))) == 1
    env.backend.error = None
    result = due(env, result)
    assert result.ready and result.key_file == old.key_file
    assert not any(suffix.endswith("/cancel") for _, suffix, _ in env.backend.calls)


async def test_failed_order_body_cleans_up_then_retries_same_key_under_live_permission(setup, monkeypatch):
    """#425 orderBody carries a status/deadline, not the provider's failure code."""
    import asyncio
    from vibe import direct_lifecycle as lifecycle
    from tests.test_direct_lifecycle import _owner, _permission, _wait

    env = setup
    monkeypatch.setattr(lifecycle, 'time', SimpleNamespace(time=lambda: env.clock.now))
    monkeypatch.setattr(lifecycle, 'suspend_elapsed', lambda: env.clock.monotonic)
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
    order = env.backend.first_order_id = 'certord_' + 'a' * 32
    polls = []
    poll = env.client.poll
    def counted(**kwargs):
        polls.append(kwargs)
        return poll(**kwargs)
    monkeypatch.setattr(env.client, 'poll', counted)
    async with _owner(env.config, [], cert=env.client) as (owner, _, _, rv):
        await _permission(owner, env.config)
        await _wait(lambda: owner._certificate_result and owner._certificate_result.status == 'queued')
        fp, = env.backend.orders
        past = datetime.fromtimestamp(env.clock.now - 60, timezone.utc).isoformat()
        env.backend.advance_response = dict(status='failed_cleanup_pending', certificate_pem=None,
                                            public_key_fingerprint=fp, next_poll_at=past)
        async def advance(status):
            env.clock.now = owner._poll_at
            owner._wake.set()
            count = len(polls)
            await _wait(lambda: len(polls) > count and owner._poll_task is None and owner._certificate_result.status == status)
        await advance('failed_cleanup_pending')
        assert owner._poll_at >= env.clock.now + 60 and rv.endpoint is None
        await advance('failed_cleanup_pending')
        assert owner._poll_at >= env.clock.now + 120
        env.backend.advance_response['status'] = 'failed'
        await advance('failed')
        assert owner.report_fields(owner.runtime_status_request(env.config)) == {
            'direct_state': 'certificate_failed', 'direct_reason': 'other',
            'direct_error_code': 'order_failed', 'direct_order_id': order,
        }
        assert owner._poll_at >= env.clock.now + 6 * 3600
        count = len(polls)
        await asyncio.sleep(2 * lifecycle.TICK_SECONDS)
        assert len(polls) == count and env.config.remote_access.vibe_cloud.enabled
        env.backend.advance_response = None
        await advance('queued')
        assert polls[-1]['retry']
        await advance('issued')
        await _wait(lambda: rv.endpoint is not None)
        routes = [suffix for _, suffix, _ in env.backend.calls]
        assert routes == ['certificates/orders', *[f'certificates/orders/{order}/advance'] * 3,
                          'certificates/orders', f'certificates/orders/{order}/advance']
        assert list(env.backend.orders) == [fp]


def test_replacement_wait_keeps_only_the_failed_orders_reference(setup):
    env = setup
    order = env.backend.first_order_id = 'certord_' + 'a' * 32
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    env.backend.advance_response = dict(status='failed', public_key_fingerprint=fp)
    failed = due(env, queued)
    waiting = env.client.poll(allowed=True, retry=True)
    assert waiting.status == 'new' and waiting.order_id == order
    restarted = DirectCertificateClient().poll(allowed=True)
    assert restarted.last_error_code == 'order_failed' and restarted.order_id == order
    env.backend.error = TimeoutError('fixture')
    replacement = due(env, failed)
    assert env.backend.calls[-1][1] == 'certificates/orders'
    assert replacement.last_error_code == 'backend_unavailable' and replacement.order_id is None


def test_settled_server_failures_retry_after_backoff_not_the_weekly_budget(setup):
    env = setup
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    env.backend.advance_response = dict(status='failed', certificate_pem=None, public_key_fingerprint=fp,
                                        failure_origin='server')
    for delay in (60, 120, 240):
        env.client = DirectCertificateClient()  # The start receipt survives restart.
        deadline = queued.next_poll_at + delay
        if delay == 120:
            deadline += 7200  # A server floor can exceed the ordinary backoff.
            env.backend.advance_response['retry_at'] = datetime.fromtimestamp(deadline, timezone.utc).isoformat()
        else:
            env.backend.advance_response.pop('retry_at', None)
        failure = due(env, queued)
        assert failure.status == 'failed' and failure.next_poll_at == deadline
        assert certificates._HostOrders.load(HOST).starts == []
        env.clock.now = deadline - 1
        count = len(env.backend.calls)
        env.client = DirectCertificateClient()
        env.client.poll(allowed=True, retry=True)
        assert len(env.backend.calls) == count
        env.clock.now = deadline
        queued = env.client.poll(allowed=True)
        assert queued.status == 'queued' and env.backend.calls[-1][1] == 'certificates/orders'


@pytest.mark.parametrize('origin', [None, 'provider', 'client', True])
def test_unknown_attribution_charges_start_and_server_fault_cannot_refund_it(setup, origin):
    env = setup
    first = env.clock.now
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    env.backend.advance_response = dict(status='failed', certificate_pem=None,
                                        public_key_fingerprint=fp, failure_origin=origin)
    opaque = due(env, queued)
    assert opaque.next_poll_at == env.clock.now + 6 * 3600
    env.clock.now = opaque.next_poll_at
    retry = env.client.poll(allowed=True, retry=True)
    env.backend.advance_response['failure_origin'] = 'server'
    assert due(env, retry).status == 'failed'
    budget = certificates._HostOrders.load(HOST)
    assert budget.starts == [first] and budget.failure_at is not None


def test_server_marker_on_cleanup_pending_does_not_refund_or_replace_order(setup):
    env = setup
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    env.backend.advance_response = dict(status='failed_cleanup_pending', public_key_fingerprint=fp,
                                        certificate_pem=None, failure_origin='server')
    cleaning = due(env, queued)
    assert cleaning.status == 'failed_cleanup_pending'
    assert len(certificates._HostOrders.load(HOST).starts) == 1
    env.clock.now = cleaning.next_poll_at
    env.backend.advance_response.update(status='failed', retry_at='not-a-timestamp')
    opaque = env.client.poll(allowed=True, retry=True)
    assert env.backend.calls[-1][1].endswith('/advance')
    assert opaque.status == 'failed' and opaque.next_poll_at == env.clock.now + 6 * 3600
    assert len(certificates._HostOrders.load(HOST).starts) == 1


@pytest.mark.parametrize('fail_suffix', ['.floor', '.json'])
def test_server_settlement_write_failure_keeps_order_pollable_and_floor(setup, monkeypatch, fail_suffix):
    env = setup
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    floor = queued.next_poll_at + 8 * 3600
    env.backend.advance_response = dict(status='failed', public_key_fingerprint=fp, certificate_pem=None,
                                        failure_origin='server', retry_at=datetime.fromtimestamp(floor, timezone.utc).isoformat())
    target = certificates._HostOrders.path(HOST).with_suffix(fail_suffix)
    original = certificates.write_atomic
    def fail_once(path, data, **kwargs):
        if path == target:
            monkeypatch.setattr(certificates, 'write_atomic', original)
            raise OSError('synthetic write failure')
        return original(path, data, **kwargs)
    monkeypatch.setattr(certificates, 'write_atomic', fail_once)
    pending = due(env, queued)
    assert pending.status == 'pending' and pending.last_error_code == 'local_state_unavailable'
    assert pending.next_poll_at >= floor
    env.client = DirectCertificateClient()
    env.clock.now = floor - 1
    calls = len(env.backend.calls)
    env.client.poll(allowed=True, retry=True)
    assert len(env.backend.calls) == calls
    assert due(env, pending).status == 'failed' and env.backend.calls[-1][1].endswith('/advance')
    assert not certificates._HostOrders.load(HOST).starts


@pytest.mark.parametrize('fail_suffix', [None, '.floor', '.json'])
def test_server_floor_survives_repair_and_is_checked_at_final_admission(setup, monkeypatch, fail_suffix):
    env = setup
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    floor = queued.next_poll_at + 8 * 3600
    env.backend.advance_response = dict(status='failed', public_key_fingerprint=fp, certificate_pem=None,
                                        failure_origin='server', retry_at=datetime.fromtimestamp(floor, timezone.utc).isoformat())
    original = certificates.write_atomic
    if fail_suffix:
        target = certificates._HostOrders.path(HOST).with_suffix(fail_suffix)
        def fail_target(path, data, **kwargs):
            if path == target:
                raise OSError('synthetic settlement write failure')
            return original(path, data, **kwargs)
        monkeypatch.setattr(certificates, 'write_atomic', fail_target)
    result = due(env, queued)
    assert result.next_poll_at == floor
    assert result.status == ('pending' if fail_suffix else 'failed')
    monkeypatch.setattr(certificates, 'write_atomic', original)
    prior_starts = certificates._HostOrders.load(HOST).starts
    discard_direct_certificates()
    env.config.remote_access.vibe_cloud.instance_secret = 'replacement-fixture'
    env.config.save()
    env.client = DirectCertificateClient()
    env.clock.now = floor - 100
    calls = len(env.backend.calls)
    assert env.client.poll(allowed=True).next_poll_at == floor and len(env.backend.calls) == calls
    env.clock.now = floor
    real_save = certificates._save
    def rewind_after_intent(state):
        real_save(state)
        monkeypatch.setattr(certificates, '_save', real_save)
        env.clock.now = floor - 100  # Selection passed; actual HTTP admission has not.
    monkeypatch.setattr(certificates, '_save', rewind_after_intent)
    waiting = env.client.poll(allowed=True)
    assert waiting.next_poll_at >= floor and len(env.backend.calls) == calls
    assert certificates._HostOrders.load(HOST).starts == prior_starts
    assert due(env, waiting).status == 'queued' and env.backend.calls[-1][1] == 'certificates/orders'


@pytest.mark.skipif(os.name != 'posix' or getattr(os, 'geteuid', lambda: 0)() == 0,
                    reason='requires unprivileged POSIX directory permissions')
@pytest.mark.parametrize('recover_before_repair', [False, True])
def test_retirement_reconciles_manifest_floor_after_budget_directory_outage(setup, recover_before_repair):
    env = setup
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    floor = queued.next_poll_at + 8 * 3600
    env.backend.advance_response = dict(status='failed', public_key_fingerprint=fp, certificate_pem=None,
                                        failure_origin='server', retry_at=datetime.fromtimestamp(floor, timezone.utc).isoformat())
    ledger_dir = certificates._HostOrders.path(HOST).parent
    mode = stat.S_IMODE(ledger_dir.stat().st_mode)
    ledger_dir.chmod(0o500)
    try:
        assert due(env, queued).status == 'pending'
        calls = len(env.backend.calls)
        if recover_before_repair:
            ledger_dir.chmod(mode)
        discard_direct_certificates()
        env.config.remote_access.vibe_cloud.instance_secret = 'replacement-fixture'
        env.config.save()
        if not recover_before_repair:
            env.client = DirectCertificateClient()
            assert env.client.poll(allowed=True).last_error_code == 'local_state_unavailable'
            assert len(env.backend.calls) == calls
            remaining = list(certificates._directory().iterdir())
            assert [path.name for path in remaining] == ['state.json']
            assert json.loads(remaining[0].read_bytes()) == {'hostname': HOST, 'uncommitted_floor': floor}
    finally:
        ledger_dir.chmod(mode)
    env.client = DirectCertificateClient()
    env.clock.now = floor - 1
    assert env.client.poll(allowed=True).next_poll_at == floor and len(env.backend.calls) == calls
    env.clock.now = floor
    assert env.client.poll(allowed=True).status == 'queued' and len(env.backend.calls) == calls + 1


def test_server_fault_restores_displaced_start_without_erasing_prior_history(setup):
    env = setup
    history = [env.clock.now - t for t in (300, 200, 100)]
    certificates._HostOrders(history, None).save(HOST)
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    assert certificates._HostOrders.load(HOST).starts == [*history[1:], env.clock.now]
    env.backend.advance_response = dict(status='failed', certificate_pem=None, public_key_fingerprint=fp,
                                        failure_origin='server')
    assert due(env, queued).status == 'failed'
    assert certificates._HostOrders.load(HOST).starts == history


def test_permanent_opaque_failure_budget_survives_restart_and_repair_with_same_hostname(setup):
    env = setup
    gap, week = 6 * 3600, 7 * 86400
    first_start = env.clock.now
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    env.backend.advance_response = dict(status='failed', certificate_pem=None, public_key_fingerprint=fp)
    starts = [first_start]
    for attempt in range(3):
        failed = due(env, queued)
        assert failed.status == 'failed' and failed.last_error_code == 'order_failed' and not failed.ready
        earliest = max(env.clock.now + gap, starts[-1] + gap, starts[-3] + week if len(starts) >= 3 else 0)
        assert failed.next_poll_at == earliest
        env.client = DirectCertificateClient()
        env.clock.now = earliest - 1
        count = len(env.backend.calls)
        env.client.poll(allowed=True, retry=True)
        assert len(env.backend.calls) == count
        if attempt == 2:
            # Discard all keys/order state and replace the pairing on the same name.
            discard_direct_certificates()
            env.config.remote_access.vibe_cloud.instance_secret = 'replacement-fixture'
            env.config.save()
            assert env.client.poll(allowed=True).next_poll_at == earliest
            assert len(env.backend.calls) == count
        env.clock.now = earliest
        queued = env.client.poll(allowed=True)
        assert queued.status == 'queued' and env.backend.calls[-1][1] == 'certificates/orders'
        starts.append(env.clock.now)
    assert starts[3] == first_start + week
    assert all(sum(t - week < s <= t for s in starts) <= 3 for t in starts)


def test_lost_retry_response_spends_its_hostname_slot_before_http(setup):
    env = setup
    queued = env.client.poll(allowed=True)
    fp, = env.backend.orders
    env.backend.advance_response = dict(status='failed', certificate_pem=None, public_key_fingerprint=fp)
    failure = due(env, queued)
    env.clock.now = failure.next_poll_at
    env.backend.lose_start = True
    env.client.poll(allowed=True, retry=True)
    lost_at = env.clock.now
    assert len(env.backend.calls) == 3
    env.client = DirectCertificateClient()
    env.clock.now += 3600
    waiting = env.client.poll(allowed=True)
    assert len(env.backend.calls) == 3 and waiting.next_poll_at >= lost_at + 6 * 3600
    assert due(env, waiting).status == 'queued' and len(env.backend.calls) == 4


def test_unreadable_budget_refuses_fresh_order_but_not_other_hostnames(setup):
    env = setup
    path = certificates._HostOrders.path(HOST)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, 'broken')
    assert env.client.poll(allowed=True).status == 'unavailable'
    assert not env.backend.calls
    assert certificates._HostOrders.load('different-app.avibe.bot').deadline() == 0


def test_terminal_failure_requires_explicit_retry_and_preserves_retry_deadline(setup):
    """CA failure cannot silently open fresh orders, including after restart."""
    env = setup
    deadline = env.clock.now + 3600
    env.backend.error = remote_access.BackendRequestError(400, {
        "error": "acme_authorization_invalid",
        "retry_at": datetime.fromtimestamp(deadline, timezone.utc).isoformat(),
    })
    result = env.client.poll(allowed=True)
    assert result.status == "failed"
    env.client = DirectCertificateClient()
    env.client.poll(allowed=True, retry=True)  # command survives the wait/restart
    assert len(env.backend.calls) == 1
    env.client = DirectCertificateClient()
    env.backend.error = None
    assert due(env, result).status == "queued"


def test_installed_leaf_expiring_while_offline_is_not_offered_and_does_not_start_renewal(setup):
    """After long sleep only the backend may renew; expired local files are unusable."""
    env = setup
    result = installed(env)
    env.clock.now += 20 * 86400
    env.backend.current = {"certificate_pem": None, "public_key_fingerprint": None,
                           "certificate_not_after": None, "direct_access_allowed": True}
    result = env.client.poll(allowed=True)
    assert not result.ready and result.key_file is None and result.certificate_file is None
    assert env.backend.calls[-1][0:2] == ("GET", "certificates/current")
    assert len(env.backend.orders) == 1 and result.next_poll_at > env.clock.now
    count = len(env.backend.calls)
    for _ in range(3):
        assert env.client.poll(allowed=True).next_poll_at == result.next_poll_at
    assert len(env.backend.calls) == count, "expiry must not erase the recovery poll deadline"
    assert not due(env, result).ready
    assert len(env.backend.calls) == count + 1


def test_policy_resume_does_not_erase_independent_rotation_retry_at(setup):
    """An allowlist toggle cannot bypass a still-live order admission rate limit."""
    env = setup
    installed(env)
    env.backend.error = remote_access.BackendRequestError(429, {
        "error": "certificate_key_rotation_rate_limited",
        "retry_at": datetime.fromtimestamp(env.clock.now + 7 * 86400, timezone.utc).isoformat(),
    })
    env.client.poll(allowed=True, rotate_key=True)
    post_count = sum(method == "POST" for method, _, _ in env.backend.calls)
    env.backend.error = None
    env.backend.current["direct_access_allowed"] = False
    env.clock.now += 6 * 3600
    assert env.client.poll(allowed=True).status == "blocked"
    env.clock.now += 60
    env.backend.current["direct_access_allowed"] = True
    env.client = DirectCertificateClient()
    env.client.poll(allowed=True, resume=True)
    assert sum(method == "POST" for method, _, _ in env.backend.calls) == post_count
    assert env.backend.calls[-1][:2] == ("GET", "certificates/current")


def test_terminal_order_retry_at_does_not_starve_active_current_fetch(setup):
    """A terminal order's retry_at belongs to explicit order retry, not K1's GET."""
    env = setup
    old = installed(env)
    old_public = next(iter(env.backend.orders.values()))["csr"].public_key()
    expiry = datetime.fromisoformat(old.certificate_not_after).timestamp()
    env.clock.now = expiry - 600
    env.client.poll(allowed=True)
    queued = env.client.poll(allowed=True, rotate_key=True)
    env.backend.error = remote_access.BackendRequestError(400, {
        "error": "acme_authorization_invalid",
        "retry_at": datetime.fromtimestamp(env.clock.now + 3600, timezone.utc).isoformat(),
    })
    assert due(env, queued).status == "failed"
    env.backend.error = None
    env.clock.now = expiry + 1
    env.backend.current = env.backend.issue(old_public)
    env.client = DirectCertificateClient()
    result = env.client.poll(allowed=True)
    assert result.ready and result.reload_required and result.key_file == old.key_file
    assert result.status == "failed" and env.backend.calls[-1][:2] == ("GET", "certificates/current")


def test_current_null_keeps_short_recovery_when_existing_leaf_is_still_valid(setup):
    """A null current response must retry within five minutes, not six hours."""
    env = setup
    active = installed(env)
    env.backend.current = {"certificate_pem": None, "public_key_fingerprint": None,
                           "certificate_not_after": None, "direct_access_allowed": True}
    waiting = due(env, active)
    assert waiting.ready and waiting.next_poll_at - env.clock.now <= 300


def test_current_retry_at_survives_successful_pending_order_install(setup):
    """Order progress must not erase the current endpoint's separate retry bound."""
    env = setup
    installed(env)
    start = env.clock.now
    env.backend.error = remote_access.BackendRequestError(429, {
        "error": "certificate_budget_queued",
        "retry_at": datetime.fromtimestamp(start + 12 * 3600, timezone.utc).isoformat(),
    })
    env.client.poll(allowed=True, rotate_key=True)
    env.backend.error = remote_access.BackendRequestError(409, {
        "error": "certificate_cleanup_pending",
        "retry_at": datetime.fromtimestamp(start + 48 * 3600, timezone.utc).isoformat(),
    })
    env.clock.now = start + 6 * 3600
    env.client.poll(allowed=True)
    assert env.backend.calls[-1][:2] == ("GET", "certificates/current")
    env.backend.error = None
    env.clock.now = start + 12 * 3600
    queued = env.client.poll(allowed=True)
    result = due(env, queued)
    assert result.ready and result.reload_required
    count = len(env.backend.calls)
    env.clock.now = start + 18 * 3600 + 120
    env.client = DirectCertificateClient()
    result = env.client.poll(allowed=True)
    assert len(env.backend.calls) == count
    assert result.next_poll_at >= start + 48 * 3600
    due(env, result)
    assert env.backend.calls[-1][:2] == ("GET", "certificates/current")


def test_existing_device_http_boundary_sends_secret_only_in_header(setup, monkeypatch):
    """The client must reuse paired-device URL escaping, auth and redirect refusal."""
    # Restore only the high-level HTTP boundary; never undo the home isolation.
    monkeypatch.setattr(remote_access, "_device_json_request", _DEVICE_REQUEST)
    seen = []
    def request(method, url, **kwargs):
        seen.append((method, url, kwargs))
        return SimpleNamespace(status_code=404, json=lambda: {"error": "not_found"})
    monkeypatch.setattr(remote_access.requests, "request", request)
    result = DirectCertificateClient().poll(allowed=True)
    assert result.last_error_code == "unavailable"
    method, url, kwargs = seen[0]
    secret = setup.config.remote_access.vibe_cloud.instance_secret
    assert method == "POST" and url == "https://control.invalid/api/v1/instances/instance-one/certificates/orders"
    assert kwargs["headers"]["X-Vibe-Device-Secret"] == secret
    assert kwargs["allow_redirects"] is False and kwargs["timeout"] == 8
    assert secret not in url + json.dumps(kwargs["json"])


@pytest.mark.parametrize("failure", ["failed", "rate_limited"])
def test_pending_rotation_cannot_starve_active_key_renewal(setup, failure):
    """Failed/queued K2 must not stop backend-owned renewals of still-active K1."""
    env = setup
    old = installed(env)
    old_public = next(iter(env.backend.orders.values()))["csr"].public_key()
    if failure == "rate_limited":
        env.backend.error = remote_access.BackendRequestError(429, {
            "error": "certificate_key_rotation_rate_limited",
            "retry_at": datetime.fromtimestamp(env.clock.now + 7 * 86400, timezone.utc).isoformat(),
        })
        env.client.poll(allowed=True, rotate_key=True)
    else:
        queued = env.client.poll(allowed=True, rotate_key=True)
        env.backend.error = remote_access.BackendRequestError(400, {"error": "acme_authorization_invalid"})
        assert due(env, queued).status == "failed"
    env.client = DirectCertificateClient()
    env.backend.error = None
    # Only K1 is renewed: the backend still considers it current.
    env.clock.now += 6 * 3600
    env.backend.current = env.backend.issue(old_public)
    result = env.client.poll(allowed=True)
    assert env.backend.calls[-1][0:2] == ("GET", "certificates/current")
    assert result.ready and result.reload_required and result.key_file == old.key_file
    assert result.certificate_file != old.certificate_file
    assert result.status != "issued", "refreshing K1 must not complete K2's order"


def test_current_fetch_is_due_before_installed_certificate_expires(setup):
    """The six-hour idle cadence must shrink near expiry, including after restart."""
    env = setup
    old = installed(env)
    expiry = datetime.fromisoformat(old.certificate_not_after).timestamp()
    env.clock.now = expiry - 60
    near_expiry = env.client.poll(allowed=True)
    assert not near_expiry.reload_required
    env.backend.current = env.backend.issue()
    env.clock.now = expiry + 1
    env.client = DirectCertificateClient()
    result = env.client.poll(allowed=True)
    assert result.ready and result.reload_required


def test_parseable_but_tls_unloadable_chain_never_replaces_usable_files(setup):
    """OpenSSL security-level rejection must happen before retiring the old chain."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    env = setup
    old = installed(env)
    env.backend.ca_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    now = datetime.fromtimestamp(env.clock.now, timezone.utc)
    env.backend.ca = (x509.CertificateBuilder().subject_name(env.backend.ca_name).issuer_name(env.backend.ca_name)
                      .public_key(env.backend.ca_key.public_key()).serial_number(3)
                      .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
                      .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                      .sign(env.backend.ca_key, hashes.SHA256()))
    env.backend.current = env.backend.issue()
    old_bytes = Path(old.certificate_file).read_bytes()
    result = due(env, old)
    assert not result.reload_required and result.certificate_file == old.certificate_file
    assert result.ready and Path(old.certificate_file).read_bytes() == old_bytes


def test_certificate_time_validation_uses_response_time_after_sleep(setup):
    """A machine sleeping during HTTP must not publish an already expired leaf."""
    env = setup
    queued = env.client.poll(allowed=True)
    candidate = env.backend.issue()
    def sleeping_request(*_args):
        env.clock.now = datetime.fromisoformat(candidate["certificate_not_after"]).timestamp() + 1
        return {**candidate, "hostname": HOST, "order_id": "certord_1", "status": "issued", "next_poll_at": None}
    env.backend.error = sleeping_request
    result = due(env, queued)
    assert not result.ready and result.last_error_code == "invalid_certificate"
    assert result.next_poll_at > env.clock.now


def test_valid_current_chain_repairs_corrupted_selected_file_even_for_same_leaf(setup):
    """Leaf-identity deduplication must not make a broken public file permanent."""
    env = setup
    old = installed(env)
    correct = Path(old.certificate_file).read_bytes()
    Path(old.certificate_file).write_bytes(b"corrupted public chain")
    env.client = DirectCertificateClient()
    result = due(env, old)
    assert result.ready and result.reload_required
    assert result.key_file == old.key_file and Path(result.certificate_file).read_bytes() == correct
    assert not due(env, result).reload_required


@pytest.mark.asyncio
async def test_installed_files_start_real_ingress_and_reload_new_leaf(setup):
    """Client output must be usable by SSL and a live ingress, not merely parse."""
    env = setup
    result = await asyncio.to_thread(installed, env)
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})
    ingress = DirectIngress(app, hostname=HOST, certfile=result.certificate_file, keyfile=result.key_file)
    context = ssl.create_default_context(cadata=env.backend.ca.public_bytes(serialization.Encoding.PEM).decode())
    async def presented():
        reader, writer = await asyncio.open_connection(*ingress.address, ssl=context, server_hostname=HOST)
        try:
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            writer.write(f"GET / HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
            response = await reader.read()
            assert b"200 OK" in response and response.endswith(b"ok")
            return x509.load_der_x509_certificate(der).serial_number
        finally:
            writer.close()
            await writer.wait_closed()
    await ingress.start()
    try:
        first_serial = await presented()
        env.backend.current = env.backend.issue()
        renewed = await asyncio.to_thread(due, env, result)
        assert renewed.reload_required
        await asyncio.to_thread(ingress.reload_certificate, renewed.certificate_file, renewed.key_file)
        second_serial = await presented()
        expected = x509.load_pem_x509_certificate(env.backend.current["certificate_pem"].encode()).serial_number
        assert second_serial == expected and second_serial != first_serial
    finally:
        await ingress.stop()
