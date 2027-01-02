from __future__ import annotations

import asyncio
import base64
import errno
from functools import partial
import hashlib
import json
import math
import os
import socket
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, aclosing, contextmanager, suppress
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from ipaddress import IPv4Interface, IPv4Network
from pathlib import Path
from queue import Queue
from sqlite3 import OperationalError
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa, x25519
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event, func, select
from sqlalchemy.engine import Engine

from config.paths import get_state_dir
from config.v2_config import V2Config
from core import browser_channel_ipc, device_channel_release
from core.browser_channel_contract import MAX_PROTECTED_FRAME_BYTES
from core.browser_channel_ipc import _events, register_browser_channel_ipc
from core.caller_context import CallerContext
from core.handlers import browser_account_channel, browser_channel, devices
from core.internal_server import _bounded_json_object, create_app as create_controller_app
from core.mobile_health_contract import MobileError
from storage import browser_handover, device_channel_registry as registry, message_deliveries
from storage import device_registry, projects_service, workbench_sessions_service
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, browser_account_links
from storage.device_channel_registry import settings_writer
from tests.browser_noise_peer import NoiseInitiator, respond_in_fixture
from tests.browser_publication_account import Account, BINDING, REPLACEMENT
from tests.device_channel_fixture import accept_instance_account
from tests.test_system_secrets import custody as system_custody  # noqa: F401 -- offline system envelopes
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_session_cookie
from vibe import browser_channel_custody as custody
from vibe import account_session_revoke, browser_channel_identity as identity, remote_access
from vibe import browser_loopback, cli, cli_device_channel, internal_client, ui_server
from vibe import browser_publication_recovery as publication_recovery
from vibe.browser_account_authority import check_browser_account
from vibe.browser_noise import MAX_PLAINTEXT_BYTES, SUBPROTOCOL
from vibe import ui_browser_account_channel as account_channel
from vibe.ui_browser_channel_routes import TICKET_PATH

_ORIGIN = "chrome-extension://" + "a" * 32
_OTHER_ORIGIN = "chrome-extension://" + "b" * 32
_PATH = account_channel.CONNECTION_PATH
_CHUNK_BYTES = MAX_PLAINTEXT_BYTES - 1


def _encoded(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@pytest.fixture
def synthetic_custody(monkeypatch):
    """Replace the helper boundary without loading any local keystore or executable."""
    stored = {}

    def provision(_, epoch):
        private = x25519.X25519PrivateKey.generate()
        public = _encoded(private.public_key().public_bytes_raw())
        capsule = _encoded(os.urandom(60))
        stored[capsule] = (epoch, public, private)
        return custody.BrowserStaticKey(public, capsule)

    def respond(_, epoch, key, packet):
        stored_epoch, public, private = stored[key.sealed_key]
        assert (epoch, key.public_key) == (stored_epoch, public)
        return custody.BrowserHandshake(*respond_in_fixture(private, packet))

    monkeypatch.setattr(custody, "provision", provision)
    monkeypatch.setattr(custody, "respond", respond)


@pytest.fixture
def paired_config(monkeypatch, tmp_path, request, synthetic_custody):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind=getattr(request, "param", "organization"))
    cloud = config.remote_access.vibe_cloud
    cloud.backend_url = cloud.issuer = "https://backend.test"
    cloud.jwks_uri = "https://backend.test/oauth/jwks.json"
    cloud.public_url = "https://instance.test"
    config.save()
    ensure_sqlite_state()
    return config


def test_disabled_channel_does_not_create_identity(paired_config, monkeypatch):
    def unexpected_registration(*args, **kwargs):
        pytest.fail("Disabled channel attempted account-service registration")

    monkeypatch.setattr(remote_access, "_device_json_request", unexpected_registration)
    with pytest.raises(MobileError, match="not_found"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert not (get_state_dir() / "browser-channel-key.json").exists()


def test_registration_publishes_only_the_stable_public_key(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    calls = []

    def register(config, method, suffix, payload, *, timeout):
        assert config.remote_access.vibe_cloud.instance_id == paired_config.remote_access.vibe_cloud.instance_id
        assert (method, suffix, timeout) == ("PUT", "browser-channel-key", 5.0)
        calls.append(payload)
        return {"binding_id": "binding-a", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", register)
    with ThreadPoolExecutor(max_workers=2) as pool:
        registrations = list(pool.map(lambda _: identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation()), range(2)))
    path = get_state_dir() / "browser-channel-key.json"
    saved = identity._read_key()["active"]
    expected_public = registrations[0].public_key
    assert calls == [{"public_key": expected_public, "key_version": 1}] * 2
    assert all(reg.static_key == registrations[0].static_key for reg in registrations)
    assert saved["public_key"] == expected_public
    assert "private_key" not in saved
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    old_config = deepcopy(paired_config)
    paired_config.remote_access.vibe_cloud.instance_secret = "new-pairing-secret"
    paired_config.remote_access.vibe_cloud.session_secret = "new-pairing-session"
    paired_config.save()
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert len(calls) == 2
    device_registry.retire_binding(remote_access.device_binding(old_config), epoch=identity.pairing_epoch(old_config), now=1)
    identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert calls[-1]["public_key"] != expected_public
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        registrations[0]._respond(b"x" * 48)
    old_config.save()
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert len(calls) == 3


def test_registration_discards_a_reply_for_a_previous_pairing(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)

    def register(*args, **kwargs):
        paired_config.remote_access.vibe_cloud.instance_secret = "new-pairing-secret"
        paired_config.save()
        return {"binding_id": "stale-binding", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", register)
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())


def test_registration_keeps_refusal_and_receipt_on_sealed_session_rotation(system_custody, paired_config, monkeypatch):
    from vibe import browser_channel_setting as setting, system_secrets

    monkeypatch.setattr(setting, 'release_ready', lambda: True)
    monkeypatch.setattr(device_channel_release, '_browser_account_generation', None)
    store = system_secrets.SystemSecretStore(allow_remote_access_sealing=True)
    key = 'sys.remote.vibe_cloud.default.session_secret'
    store.put_and_commit({key: paired_config.remote_access.vibe_cloud.session_secret})
    decision = setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    device_channel_release.configure_browser_channel_at_startup()
    lifetime = device_channel_release.start_browser_controller()
    account = Account()
    monkeypatch.setattr(publication_recovery, 'request', account.request)
    _publish(lifetime)
    saved = identity._key_path().read_bytes()

    def rotate_during_put(config, method, payload):
        assert method == 'PUT' and payload['loopback_port'] == 19112
        store.put_and_commit({key: 'rotated-session'})
        system_secrets.invalidate_remote_access_cache()
        return account.request(config, method, payload)

    monkeypatch.setattr(publication_recovery, 'request', rotate_during_put)
    with pytest.raises(MobileError, match='authorization_unavailable') as refused:
        _publish(lifetime, 19112)
    assert refused.value.status == 503
    current = V2Config.load()
    assert identity.pairing_epoch(current) == decision.transition.scope[2]
    assert remote_access.device_binding(current) != decision.transition.scope[1]
    assert identity._key_path().read_bytes() == saved


def _ordered_publication(monkeypatch):
    from vibe import browser_channel_setting as setting

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    setting.save_choice(True, owner)
    device_channel_release.configure_browser_channel_at_startup()
    lifetime = device_channel_release.start_browser_controller()
    account = Account()
    monkeypatch.setattr(publication_recovery, "request", account.request)
    return owner, lifetime, account


def _publish(lifetime, port=19111):
    return identity.register_browser_identity(generation=lifetime, publish_sequence=1, loopback_port=port)


def test_non_utf8_ordered_refusal_cannot_clear_the_live_receipt(
    paired_config,
    monkeypatch,
):
    strict_request = publication_recovery.request
    _, lifetime, _account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    before = identity._key_path().read_bytes()
    body = json.dumps({"error": "pairing_changed"}).encode("utf-16")
    response = (
        b"HTTP/1.1 409 Conflict\r\n"
        b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    client, peer = socket.socketpair()
    received = bytearray()

    def serve():
        try:
            peer.settimeout(1)
            while b"\r\n\r\n" not in received:
                received.extend(peer.recv(4096))
            peer.sendall(response)
        finally:
            peer.close()

    worker = threading.Thread(target=serve)
    worker.start()

    class LocalConnection:
        timeout = None
        sock = None

        def connect(self):
            self.sock = client

        def close(self):
            if self.sock is not None:
                self.sock.close()

    target = remote_access._ValidatedPairingBackend(
        base_url="https://backend.test",
        hostname="backend.test",
        port=443,
        host_header="backend.test",
        connect_hosts=("backend.test",),
    )
    monkeypatch.setattr(publication_recovery, "request", strict_request)
    monkeypatch.setattr(
        remote_access,
        "_normalize_pairing_backend_url",
        lambda _url: (target, None),
    )
    monkeypatch.setattr(
        remote_access,
        "_validated_backend_proxy_url",
        lambda _url: None,
    )
    monkeypatch.setattr(
        remote_access,
        "_validated_backend_connections",
        lambda *_args: iter([LocalConnection()]),
    )
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(lifetime, 19112)
    worker.join(timeout=1)
    assert received.startswith(b"PUT ")
    assert identity._key_path().read_bytes() == before


@pytest.mark.parametrize("method,status,reason,cleared", [
    ("PUT", 409, "pairing_changed", True), ("PUT", 409, "key_version_conflict", True),
    ("PUT", 409, "stale_publication", False), ("PUT", 409, "publication_conflict", False),
    ("PUT", 503, "pairing_changed", False), ("PUT", 409, "extra", False),
    ("GET", 409, "pairing_changed", False), ("POST", 409, "pairing_changed", False),
])
def test_ordered_receipt_only_clears_for_exact_identity_put_refusal(
    paired_config, monkeypatch, method, status, reason, cleared,
):
    from storage import browser_publication

    _, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    before = identity._read_key()["active"]
    lifetime = first if method == "PUT" else device_channel_release.start_browser_controller()

    def refuse(config, verb, payload):
        if verb != method:
            return account.request(config, verb, payload)
        error = {"error": reason} if reason != "extra" else {"error": "pairing_changed", "detail": "ambiguous"}
        raise remote_access.BackendRequestError(status, error)

    monkeypatch.setattr(publication_recovery, "request", refuse)
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(lifetime, 19112)
    after = identity._read_key()["active"]
    assert after == ({name: before[name] for name in ("pairing_epoch", "public_key", "sealed_key")} if cleared else before)
    evidence = browser_publication._read()
    assert evidence.ack.binding_id == BINDING and (method != "PUT" or evidence.put is not None)
    assert (method != "POST" or evidence.claim is not None)
    assert identity.registration_allows(paired_config, BINDING, before["receipt_id"]) is not cleared


@pytest.mark.parametrize("change", ["pause", "replace_slot", "rotate"])
def test_ordered_refusal_clears_only_the_same_paused_receipt(paired_config, monkeypatch, change):
    _, first, _ = _ordered_publication(monkeypatch)
    _publish(first)
    old = identity._read_key()["active"]
    replacement = {**old, "receipt_id": _encoded(bytes(16))}

    def refuse(config, verb, payload):
        assert verb == "PUT"
        if change == "pause":
            paired_config.remote_access.vibe_cloud.enabled = False
            paired_config.save()
        elif change == "rotate":
            remote_access.rotate_session_secret(paired_config)
        else:
            identity._write_key(replacement)
        raise remote_access.BackendRequestError(409, {"error": "pairing_changed"})

    monkeypatch.setattr(publication_recovery, "request", refuse)
    with pytest.raises(MobileError):
        _publish(first, 19112)
    if change == "pause":
        paired_config.remote_access.vibe_cloud.enabled = True
        paired_config.save()
        assert not identity.registration_allows(paired_config, BINDING, old["receipt_id"])
        assert "receipt_id" not in identity._read_key()["active"]
    else:
        assert identity._read_key()["active"] == (replacement if change == "replace_slot" else old)


@pytest.mark.parametrize("result", ["exact", "offline", "missing", "foreign", "malformed"])
def test_address_change_requires_a_fresh_exact_observation(paired_config, monkeypatch, result):
    _, first, account = _ordered_publication(monkeypatch)
    old = _publish(first)
    before = identity._key_path().read_bytes()
    paired_config.remote_access.vibe_cloud.public_url = "https://new.fixture.test"
    paired_config.save()
    account.calls.clear()

    def observe(config, method, payload):
        assert method == "GET"
        response = account.request(config, method, payload)
        if result == "offline":
            raise TimeoutError
        if result == "missing":
            return {"registration": None}
        if result == "foreign":
            response["registration"]["binding_id"] = REPLACEMENT
        if result == "malformed":
            response["registration"].pop("publication")
        return response

    monkeypatch.setattr(publication_recovery, "request", observe)
    if result == "exact":
        renewed = _publish(first, None)
        assert renewed.receipt_id != old.receipt_id and renewed.binding_id == old.binding_id
        assert _publish(first, None).receipt_id == renewed.receipt_id
    else:
        with pytest.raises(MobileError):
            _publish(first, None)
        assert identity._key_path().read_bytes() == before
    assert [method for method, _ in account.calls] == ["GET"]


@pytest.mark.parametrize("damage", ["missing", "changed", "malformed", "wrong_binding", "wrong_public_key"])
def test_owner_reports_lost_custody_without_provision_or_network(paired_config, monkeypatch, damage):
    from vibe import browser_channel_setting as setting

    owner, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    saved = identity._read_key()["active"]
    if damage == "missing":
        identity._key_path().unlink()
    elif damage == "malformed":
        identity._key_path().write_bytes(b"damaged")
    else:
        field, value = {"changed": ("sealed_key", _encoded(bytes(60))), "wrong_binding": ("binding_id", REPLACEMENT),
                        "wrong_public_key": ("public_key", _encoded(bytes([1]) * 32))}[damage]
        identity._write_key({**saved, field: value})
    account.calls.clear()
    monkeypatch.setattr(custody, "provision", lambda *_: pytest.fail("Readback must not provision"))
    assert setting.read_settings().blocked == "publication_pairing_required"
    assert setting.save_choice(True, owner).blocked == "publication_pairing_required"
    off = setting.save_choice(False, owner, expected_decision=first.id)
    assert off.closed and not setting.read_settings().can_enable
    assert not setting.save_choice(True, owner).enabled
    assert not account.calls


@pytest.mark.parametrize("orphan", ["receipt", "damaged_journal", "restore", "clean"])
def test_first_opt_in_requires_a_clean_install(paired_config, monkeypatch, orphan):
    from config.paths import get_sqlite_state_path
    from storage import browser_channel_lifecycle as lifecycle, browser_publication as evidence
    from vibe import browser_channel_setting as setting

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    if orphan == "receipt":
        monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
        monkeypatch.setattr(remote_access, "_device_json_request", lambda *a, **kw: {"binding_id": BINDING, "key_version": 1})
        identity.register_browser_identity(generation=True)
        monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
    elif orphan == "damaged_journal":
        evidence._path().write_text("invalid")
    elif orphan == "restore":
        evidence._restore_path(get_sqlite_state_path()).write_text("a" * 32)
    assert lifecycle.read() is None
    assert setting.read_settings().can_enable is (orphan == "clean")
    assert setting.save_choice(True, owner).enabled is (orphan == "clean")
    assert (lifecycle.read() is None) is (orphan != "clean")


@pytest.mark.parametrize("mode", ["marker", "failure", "damaged", "edge_missing", "edge_invalid", "restore", "conflict"])
def test_rejected_on_never_advances_the_off_decision(paired_config, monkeypatch, mode):
    from config.atomic_io import write_atomic
    from config.paths import get_sqlite_state_path
    from storage import browser_channel_lifecycle as lifecycle, browser_publication as evidence
    from vibe import browser_channel_setting as setting

    owner, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    off = setting.save_choice(False, owner, expected_decision=first.id).transition
    with settings_writer() as db:
        if mode in ("edge_missing", "edge_invalid"):
            lifecycle.consume_publication_edge(db)
        if mode == "edge_invalid":
            lifecycle._write_meta(db, lifecycle._PUBLICATION_EDGE, {"invalid": True})
        if mode == "failure":
            lifecycle._write_meta(db, evidence._FAILED_CHECKPOINT_PREFIX + first.scope[2], True)
    if mode == "marker":
        write_atomic(evidence._attempt_path(first.scope), b"pending\n")
    if mode == "damaged":
        write_atomic(evidence._path(), b"not a journal")
    if mode == "restore":
        evidence.note_restore(get_sqlite_state_path())
    if mode == "conflict":
        evidence.store(replace(evidence._read(), conflict=True))
    account.calls.clear()
    shown = setting.read_settings()
    assert not shown.enabled and not shown.can_enable and shown.blocked == "publication_pairing_required"
    refused = setting.save_choice(True, owner)
    assert not refused.enabled and refused.blocked == shown.blocked and not refused.can_enable
    assert lifecycle.read() == off and not account.calls


@pytest.mark.parametrize("outcome", ["success", "conflict"])
@pytest.mark.parametrize("transition", ["close", "retire"])
def test_late_registration_cannot_write_or_clear_an_old_receipt(paired_config, monkeypatch, outcome, transition):
    from vibe import browser_channel_setting as setting

    owner, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    saved = identity._key_path().read_bytes()
    started, release = threading.Event(), threading.Event()

    def stalled(config, method, payload):
        assert method == "PUT" and payload["loopback_port"] == 19112
        started.set()
        assert release.wait(5)
        if outcome == "conflict":
            raise remote_access.BackendRequestError(409, {"error": "pairing_changed"})
        return account.request(config, method, payload)

    monkeypatch.setattr(publication_recovery, "request", stalled)
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(_publish, lifetime, 19112)
        try:
            assert started.wait(5)
            if transition == "close":
                assert setting.save_choice(False, owner, expected_decision=lifetime.id).closed
            else:
                device_registry.retire_binding(remote_access.device_binding(paired_config),
                                               epoch=identity.pairing_epoch(paired_config), now=1)
        finally:
            release.set()
        with pytest.raises(MobileError):
            work.result(timeout=5)
    with pytest.raises(MobileError):
        _publish(lifetime)
    assert identity._key_path().read_bytes() == saved


def test_registration_lock_orders_successor_reservation_after_active_sender(paired_config, monkeypatch):
    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    started, release, allocating = threading.Event(), threading.Event(), threading.Event()

    def stalled(config, method, payload):
        if method == "PUT" and payload.get("loopback_port") == 19112:
            started.set()
            assert release.wait(5)
        return account.request(config, method, payload)

    def successor():
        allocating.set()
        return device_channel_release.start_browser_controller()

    monkeypatch.setattr(publication_recovery, "request", stalled)
    with ThreadPoolExecutor(max_workers=2) as executor:
        old = executor.submit(_publish, lifetime, 19112)
        try:
            assert started.wait(5)
            future = executor.submit(successor)
            assert allocating.wait(5)
            assert not future.done()
        finally:
            release.set()
        assert old.result(timeout=5).binding_id == BINDING
        new = future.result(timeout=5)
    assert new.number > lifetime.number
    with pytest.raises(MobileError, match="authorization_unavailable"):
        _publish(lifetime)
    _publish(new, 19113)
    assert [m for m, _ in account.calls][-3:] == ["GET", "POST", "PUT"]


def test_ui_heartbeat_never_publishes_a_browser_endpoint(paired_config, monkeypatch):
    from vibe import browser_channel_setting as setting

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    opened = setting.save_choice(True, owner).transition
    device_channel_release.configure_browser_channel_at_startup()
    reporting, release_report = threading.Event(), threading.Event()
    registrations = []

    def report(*args, **kwargs):
        reporting.set()
        assert release_report.wait(5)

    def register(_config, method, path, *args, **kwargs):
        registrations.append((method, path))
        return {"binding_id": "heartbeat-binding", "key_version": 1}

    monkeypatch.setattr(remote_access, "report_runtime_status", report)
    monkeypatch.setattr(remote_access, "_device_json_request", register)
    try:
        remote_access._report_runtime_status_async(event="heartbeat")
        assert reporting.wait(3)
        assert setting.save_choice(False, owner, expected_decision=opened.id).closed
        assert setting.save_choice(True, owner).transition.id != opened.id
        device_channel_release.configure_browser_channel_at_startup()
    finally:
        release_report.set()
        remote_access.drain_runtime_status_reports(timeout_seconds=5)
    assert not registrations and not identity._key_path().exists()

    remote_access._report_runtime_status_async(event="heartbeat")
    remote_access.drain_runtime_status_reports(timeout_seconds=5)
    assert not registrations and not identity._key_path().exists()


@pytest.mark.parametrize("bind_fails", [False, True])
def test_controller_registers_https_identity_without_a_local_endpoint(paired_config, monkeypatch, bind_fails):
    from vibe import browser_channel_setting as setting

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    device_channel_release.configure_browser_channel_at_startup()
    lifetime = device_channel_release.start_browser_controller()
    if bind_fails:
        monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, _ORIGIN)
        monkeypatch.setattr(browser_loopback, "_bind", AsyncMock(return_value=None))
    else:
        monkeypatch.delenv(account_channel.EXTENSION_ORIGINS_ENV, raising=False)
    calls, committed = Queue(), Queue()
    account = Account()
    register = browser_loopback.register_browser_identity

    def request(config, method, body):
        result = account.request(config, method, body)
        if method == "PUT":
            calls.put(body)
        return result

    def register_and_observe(**kwargs):
        result = register(**kwargs)
        committed.put(result)
        return result

    monkeypatch.setattr(publication_recovery, "request", request)
    monkeypatch.setattr(browser_loopback, "register_browser_identity", register_and_observe)
    with browser_loopback.serving_browser_loopback(controller=lifetime):
        sent = calls.get(timeout=4)
        # An observed PUT is not a locally committed receipt. Keep the
        # listener live until the publication finishes applying the reply.
        registration = committed.get(timeout=4)
    assert registration == identity.load_registered_browser_identity()
    assert sent == {"public_key": registration.public_key, "key_version": 1,
                    "controller_generation": lifetime.number, "publish_sequence": 1}


@pytest.mark.parametrize(("ready", "override", "expected_origin"), [
    (True, None, "chrome-extension://badbncpidahpfhacoplbflhiagoknoem"),
    (True, "", None),
    (True, _ORIGIN, _ORIGIN),
    (False, None, None),
    (False, _ORIGIN, _ORIGIN),
])
def test_controller_local_listener_uses_the_instance_origin_policy(
    paired_config, monkeypatch, ready, override, expected_origin,
):
    from vibe import browser_channel_setting as setting

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    device_channel_release.configure_browser_channel_at_startup()
    lifetime = device_channel_release.start_browser_controller()
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_EXTENSION_READY", ready)
    if override is None:
        monkeypatch.delenv(account_channel.EXTENSION_ORIGINS_ENV, raising=False)
    else:
        monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, override)
    calls = Queue()

    account = Account()
    bind = AsyncMock(wraps=browser_loopback._bind)
    monkeypatch.setattr(browser_loopback, "_bind", bind)

    def request(config, method, body):
        response = account.request(config, method, body)
        if method == "PUT" and (("loopback_port" in body) == (expected_origin is not None)):
            calls.put(body)
        return response

    monkeypatch.setattr(publication_recovery, "request", request)
    with browser_loopback.serving_browser_loopback(controller=lifetime):
        sent = calls.get(timeout=4)
        if expected_origin is None:
            bind.assert_not_awaited()
            assert "loopback_port" not in sent and "lan_candidates" not in sent
            return
        assert bind.await_args.args[0] == "127.0.0.1"
        url = f"http://127.0.0.1:{sent['loopback_port']}{_PATH}"
        official = "chrome-extension://badbncpidahpfhacoplbflhiagoknoem"
        with httpx.Client(timeout=3, trust_env=False) as http:
            for origin in (official, _ORIGIN, _OTHER_ORIGIN):
                response = http.options(url, headers={"Origin": origin, "Access-Control-Request-Method": "POST"})
                assert response.status_code == (204 if origin == expected_origin else 403)
                assert response.headers.get("Access-Control-Allow-Origin") == (
                    origin if origin == expected_origin else None
                )


@pytest.mark.parametrize("reply", ["timeout", "malformed"])
def test_ambiguous_put_keeps_receipt_and_uses_exact_observation(paired_config, monkeypatch, reply):
    from storage import browser_publication

    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    receipt = identity._key_path().read_bytes()

    def fail(config, method, payload):
        response = account.request(config, method, payload)
        if method == "PUT":
            if reply == "timeout":
                raise TimeoutError
            return {**response, "unexpected": "body"}
        return response

    monkeypatch.setattr(publication_recovery, "request", fail)
    with pytest.raises(MobileError, match="browser_publication_verification_pending"):
        _publish(lifetime, 19112)
    saved = browser_publication._read()
    assert saved.put is not None and saved.ack.publication.publish_sequence < saved.put.publication.publish_sequence
    assert identity._key_path().read_bytes() == receipt
    monkeypatch.setattr(publication_recovery, "request", account.request)
    newer = device_channel_release.start_browser_controller()
    _publish(newer, 19113)
    assert [method for method, _ in account.calls][-4:] == ["GET", "GET", "POST", "PUT"]
    assert [body["loopback_port"] for body in account.lease_writes] == [19111, 19112, 19113]
    assert identity._key_path().read_bytes() == receipt


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="Directory sync fault injection needs POSIX")
@pytest.mark.parametrize("failure", ["unsupported", "directory_open", "directory_sync", "darwin_flush"])
def test_unconfirmed_journal_never_sends_a_put(paired_config, monkeypatch, failure):
    from config import atomic_io
    from storage import browser_publication

    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    receipt = identity._key_path().read_bytes()
    account.calls.clear()
    atomic = browser_publication.write_atomic
    found = []

    def refuse(path, data, **kwargs):
        if json.loads(data).get("put") is None:
            return atomic(path, data, **kwargs)
        assert kwargs == {"require_directory_sync": True}
        with monkeypatch.context() as fault:
            if failure == "unsupported":
                fault.delattr(atomic_io.os, "O_DIRECTORY")
            elif failure == "directory_open":
                open_file = atomic_io.os.open

                def fail_dir(path, flags, *args, **kw):
                    if flags & os.O_DIRECTORY:
                        found.append(failure)
                        raise OSError(errno.EIO, "injected directory open error")
                    return open_file(path, flags, *args, **kw)

                fault.setattr(atomic_io.os, "open", fail_dir)
            elif failure == "directory_sync":
                sync = atomic_io.os.fsync

                def fail_dir(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        found.append(failure)
                        raise OSError(errno.EIO, "injected directory sync error")
                    return sync(fd)

                fault.setattr(atomic_io.os, "fsync", fail_dir)
            else:
                if sys.platform != "darwin":
                    pytest.skip("F_FULLFSYNC is a Darwin operation")
                import fcntl

                def busy(*_):
                    found.append(failure)
                    raise OSError(errno.EIO, "injected full sync error")

                fault.setattr(fcntl, "fcntl", busy)
            return atomic(path, data, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(browser_publication, "write_atomic", refuse)
        with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
            _publish(lifetime, 19112)
    assert found == ([] if failure == "unsupported" else [failure])
    assert account.calls == [] and identity._key_path().read_bytes() == receipt
    # With the failed device repaired, a successor can claim the exact prior
    # ack before its first fresh endpoint write, never replay this intent.
    successor = device_channel_release.start_browser_controller()
    _publish(successor, 19113)
    assert [m for m, _ in account.calls] == ["GET", "POST", "PUT"]
    assert [body["loopback_port"] for body in account.lease_writes] == [19111, 19113]


def test_visible_but_unsynced_intent_cannot_be_retried_without_sync(paired_config, monkeypatch):
    from config import atomic_io
    from storage import browser_publication

    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    previous = identity._key_path().read_bytes()
    account.calls.clear()

    def fail_sync(*_):
        raise OSError(errno.EIO, "injected sync failure after rename")

    with monkeypatch.context() as fault:
        sync_boundary = (
            "_replace_snapshot_windows_durable"
            if os.name == "nt"
            else "_require_directory_sync"
        )
        fault.setattr(atomic_io, sync_boundary, fail_sync)
        for _ in range(2):
            with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
                _publish(lifetime, 19112)
            saved = browser_publication._read(pending=True)
            if os.name == "nt":
                assert saved.put is None
            else:
                assert saved.put is not None
    expected_before_repair = [] if os.name == "nt" else ["GET"]
    assert [method for method, _ in account.calls] == expected_before_repair
    assert identity._key_path().read_bytes() == previous
    _publish(lifetime, 19112)
    expected_after_repair = ["PUT"] if os.name == "nt" else ["GET", "GET", "PUT"]
    assert [method for method, _ in account.calls] == expected_after_repair


def test_ack_write_failure_leaves_the_proving_intent_and_receipt(paired_config, monkeypatch):
    from storage import browser_publication

    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    previous = identity._key_path().read_bytes()
    store = browser_publication.store

    def fail_ack(updated):
        if updated.put and updated.ack and updated.put.matches(updated.ack):
            raise OSError(errno.EIO, "injected receipt sync failure")
        return store(updated)

    with monkeypatch.context() as fault:
        fault.setattr(browser_publication, "store", fail_ack)
        with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
            _publish(lifetime, 19112)
    saved = browser_publication._read()
    assert saved.put is not None and saved.ack.publication.publish_sequence != saved.put.publication.publish_sequence
    assert identity._key_path().read_bytes() == previous
    account.calls.clear()
    _publish(lifetime, 19112)
    assert [method for method, _ in account.calls] == ["GET"]
    assert browser_publication._read().put is None


@pytest.mark.parametrize("damage", ["legacy_marker", "missing_key", "changed_sealed_slot"])
def test_unproved_or_damaged_local_evidence_never_reaches_account(paired_config, monkeypatch, damage):
    from config.atomic_io import write_atomic
    from storage import browser_publication

    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    if damage == "legacy_marker":
        write_atomic(browser_publication._attempt_path(lifetime.scope), b"pending\n")
    elif damage == "missing_key":
        identity._key_path().unlink()
    else:
        identity._write_key({**identity._read_key()["active"], "sealed_key": _encoded(bytes(60))})
    account.calls.clear()
    successor = device_channel_release.start_browser_controller()
    if damage == "legacy_marker":
        assert successor is None
        assert not device_channel_release.browser_account_channel_available(generation=lifetime)
    else:
        with pytest.raises(MobileError, match="pairing_required"):
            _publish(successor, 19112)
    assert not account.calls


@pytest.mark.parametrize("history", [
    "direct_repair", "refusal_before_repair", "damaged_checkpoint", "restored_database",
    "no_retirement", "unmatched_checkpoint",
])
def test_legacy_checkpoint_only_allows_a_proven_replacement(paired_config, monkeypatch, history):
    from config.atomic_io import write_atomic
    from config.paths import get_sqlite_state_path
    from storage import browser_channel_lifecycle as lifecycle, browser_publication
    from vibe import browser_channel_setting as setting

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    choice = setting.save_choice(True, owner).transition
    device_channel_release.configure_browser_channel_at_startup()
    old = lifecycle.ControllerLifetime(choice, 1, "a" * 32)
    with settings_writer() as db:
        lifecycle._write_controller(db, old, active=True)
    account = Account()
    monkeypatch.setattr(publication_recovery, "request", account.request)
    checkpoint = browser_publication._path()
    legacy = {
        "scope": old.scope, "number": old.number, "incarnation": old.incarnation,
        "restore": None, "phase": "ready", "account_binding": BINDING,
    }
    if history == "unmatched_checkpoint":
        legacy["incarnation"] = "b" * 32 if old.incarnation == "a" * 32 else "a" * 32
    write_atomic(checkpoint, b"invalid\n" if history == "damaged_checkpoint" else json.dumps(legacy))
    write_atomic(browser_publication._attempt_path(old.scope), b"pending\n")
    if history == "restored_database":
        browser_publication.note_restore(get_sqlite_state_path())
    saved = checkpoint.read_bytes()
    account.calls.clear()

    if history != "direct_repair":
        refused = device_channel_release.start_browser_controller()
        assert setting.read_settings().blocked == "publication_pairing_required"
        assert not device_channel_release.browser_account_channel_available(generation=old)
        if refused is not None:
            with pytest.raises(MobileError, match="browser_publication_pairing_required"):
                _publish(refused)
        assert not account.calls and checkpoint.read_bytes() == saved

    if history == "no_retirement":
        # A new owner choice alone cannot prove the old binding was retired.
        assert setting.save_choice(False, owner, expected_decision=old.id).closed
    else:
        device_registry.retire_binding(old.scope[1], epoch=old.scope[2], now=1)
    cloud = paired_config.remote_access.vibe_cloud
    cloud.instance_secret, cloud.session_secret = "replacement-fixture-pairing", "replacement-fixture-session"
    paired_config.save()
    choice = setting.save_choice(True, owner)
    if history not in ("direct_repair", "refusal_before_repair"):
        assert not choice.enabled and not choice.can_enable and choice.blocked == "publication_pairing_required"
        assert not setting.read_choice().enabled and not account.calls and checkpoint.read_bytes() == saved
        return
    replacement_choice = choice.transition
    assert replacement_choice.scope[1] != old.scope[1] and replacement_choice.scope[2] != old.scope[2]
    device_channel_release.configure_browser_channel_at_startup()
    replacement = Account(REPLACEMENT)
    monkeypatch.setattr(publication_recovery, "request", replacement.request)
    successor = device_channel_release.start_browser_controller()

    assert successor is not None
    assert successor.number > old.number
    assert _publish(successor).binding_id == REPLACEMENT
    assert [method for method, _ in replacement.calls] == ["GET", "PUT", "PUT"]
    assert "loopback_port" not in replacement.calls[1][1]
    assert replacement.calls[2][1]["loopback_port"] == 19111
    if history == "refusal_before_repair":
        assert refused is None


@pytest.mark.parametrize("kind", ["absent", "malformed", "valid_foreign"])
def test_readback_without_proof_preserves_receipt_and_never_writes(paired_config, monkeypatch, kind):
    from storage import browser_publication

    _, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    receipt = identity._key_path().read_bytes()
    original = account.row
    attempts = []

    def read_only(config, method, payload):
        attempts.append(method)
        assert method == "GET"
        if kind == "absent":
            raise remote_access.BackendRequestError(404, {"error": "not_found"})
        return {"registration": {**original, "publication": {**original["publication"],
            "fingerprint": "bad" if kind == "malformed" else _encoded(bytes(32))}}}

    monkeypatch.setattr(publication_recovery, "request", read_only)
    new = device_channel_release.start_browser_controller()
    with pytest.raises(MobileError, match="pairing_required" if kind == "valid_foreign" else "verification_pending"):
        _publish(new, 19112)
    assert attempts == ["GET"] and identity._key_path().read_bytes() == receipt
    after = browser_publication._read()
    assert after.ack.publication.fingerprint == original["publication"]["fingerprint"]
    assert after.conflict == (kind == "valid_foreign")


@pytest.mark.parametrize("race", ["late_put_before_claim", "late_put_after_claim"])
@pytest.mark.parametrize("restarted", [False, True])
def test_delayed_endpoint_put_is_ordered_against_claim(paired_config, monkeypatch, race, restarted):
    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    late = None

    def lose(config, method, payload):
        nonlocal late
        assert method == "PUT"
        late = payload
        raise TimeoutError

    monkeypatch.setattr(publication_recovery, "request", lose)
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(lifetime, 19112)
    fresh = device_channel_release.start_browser_controller() if restarted else lifetime
    won = False

    def race_on_claim(config, method, payload):
        nonlocal won
        if method == "POST" and race == "late_put_before_claim" and not won:
            won = True
            account.apply("PUT", late)
        response = account.request(config, method, payload)
        if method == "POST" and race == "late_put_after_claim" and not won:
            won = True
            before = list(account.lease_writes)
            with pytest.raises(remote_access.BackendRequestError, match="stale_publication"):
                account.apply("PUT", late)
            assert account.lease_writes == before
        return response

    monkeypatch.setattr(publication_recovery, "request", race_on_claim)
    account.calls.clear()
    _publish(fresh, 19113)
    assert not any(payload == late for method, payload in account.calls if method == "PUT")
    assert account.lease_writes[-1]["loopback_port"] == 19113
    assert account.lease_writes[-1]["controller_generation"] > lifetime.number
    assert len(account.lease_writes) == (3 if race == "late_put_before_claim" else 2)


def test_claim_is_frozen_across_multiple_unknown_results(paired_config, monkeypatch):
    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    receipt = identity._key_path().read_bytes()
    seen = []

    def interrupted(config, method, payload):
        if method == "POST":
            seen.append(payload)
            if len(seen) == 2:
                account.request(config, method, payload)  # Commit, then lose the response.
            if len(seen) <= 2:
                raise TimeoutError
        return account.request(config, method, payload)

    monkeypatch.setattr(publication_recovery, "request", interrupted)
    for _ in range(2):
        successor = device_channel_release.start_browser_controller()
        with pytest.raises(MobileError, match="verification_pending"):
            _publish(successor, 19112)
        assert identity._key_path().read_bytes() == receipt and len(account.lease_writes) == 1
    successor = device_channel_release.start_browser_controller()
    _publish(successor, 19113)
    assert len(seen) == 3 and seen[0] == seen[1] and seen[2] != seen[1]
    assert seen[2]["controller_generation"] == successor.number
    assert [item["loopback_port"] for item in account.lease_writes] == [19111, 19113]


@pytest.mark.parametrize("cut", ["final", "before_commit", "after_commit"])
def test_refused_v2_start_keeps_the_proven_retirement_anchor(paired_config, monkeypatch, cut):
    from config.atomic_io import write_atomic
    from storage import browser_channel_lifecycle as lifecycle, browser_publication as evidence
    from vibe import browser_channel_setting as setting

    owner, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    if cut != "final":
        with settings_writer() as db:
            _, proposal = lifecycle.start_controller(db, first.decision)
            assert proposal is not None
            if cut == "before_commit":
                db.rollback()
    write_atomic(evidence._attempt_path(first.scope), b"pending\n")
    saved = evidence._path().read_bytes()
    account.calls.clear()
    for _ in range(2):
        assert device_channel_release.start_browser_controller() is None
        assert not device_channel_release.browser_account_channel_available(generation=first)
        assert setting.read_settings().blocked == "publication_pairing_required"
        assert evidence._path().read_bytes() == saved and not account.calls
    device_registry.retire_binding(first.scope[1], epoch=first.scope[2], now=1)
    cloud = paired_config.remote_access.vibe_cloud
    cloud.instance_secret, cloud.session_secret = "v2-replacement-secret", "v2-replacement-session"
    paired_config.save()
    assert setting.read_settings().can_enable
    assert setting.save_choice(True, owner).enabled
    device_channel_release.configure_browser_channel_at_startup()
    replacement = Account(REPLACEMENT)
    monkeypatch.setattr(publication_recovery, "request", replacement.request)
    new = device_channel_release.start_browser_controller()
    assert new.number > first.number + (cut != "final")
    assert _publish(new).binding_id == REPLACEMENT
    assert [method for method, _ in replacement.calls] == ["GET", "PUT", "PUT"]
    assert evidence._read().replaced_binding == BINDING


@pytest.mark.parametrize("corruption", ["deep", "malformed"])
def test_corrupt_publication_history_never_rolls_back_owner_off(paired_config, monkeypatch, corruption):
    from storage import browser_channel_lifecycle as lifecycle
    from vibe import browser_channel_setting as setting

    owner, old, account = _ordered_publication(monkeypatch)
    _publish(old)
    with settings_writer() as db:
        lifecycle._write_meta(db, lifecycle._PUBLICATION_EDGE, {})
        if corruption == "deep":
            db.exec_driver_sql("UPDATE state_meta SET value_json=? WHERE key=?",
                               ("[" * 2000 + "]" * 2000, lifecycle._PUBLICATION_EDGE))
    swept = []
    revoke = lifecycle.end_instance_grants

    def record(db, scope, now, *, reason):
        swept.append((scope, reason))
        return revoke(db, scope, now, reason=reason)

    monkeypatch.setattr(lifecycle, "end_instance_grants", record)
    assert setting.save_choice(False, owner, expected_decision=old.id).closed
    assert swept == [(old.scope, "access_disabled")]
    assert lifecycle.read().phase == "off"
    with settings_writer() as db:
        assert lifecycle.publication_edge(db) is None
    assert not device_channel_release.browser_account_channel_available(generation=old)
    assert not setting.save_choice(True, owner).enabled


def test_owner_off_on_after_remote_pause_bridges_same_epoch_with_revocation(paired_config, monkeypatch):
    from storage import browser_channel_lifecycle as lifecycle
    from vibe import browser_channel_setting as setting

    owner, original, account = _ordered_publication(monkeypatch)
    _publish(original)
    remote = V2Config.load(recover=False)
    remote.remote_access.vibe_cloud.enabled = False
    remote.save()
    remote_access.rotate_session_secret(remote)
    remote.remote_access.vibe_cloud.enabled = True
    remote.save()
    assert remote_access.device_binding(remote) != original.scope[1]
    assert identity.pairing_epoch(remote) == original.scope[2]
    assert not device_channel_release.browser_account_channel_available(generation=original)

    swept = []
    sweep = lifecycle.end_instance_grants

    def record(db, scope, now, *, reason):
        swept.append(scope)
        return sweep(db, scope, now, reason=reason)

    monkeypatch.setattr(lifecycle, "end_instance_grants", record)
    first = setting.save_choice(False, owner, expected_decision=original.id)
    assert first.closed
    assert not setting.save_choice(False, owner, expected_decision=first.transition.id).closed
    # Two authorized transitions before the next Controller still retain the
    # publication source rather than inventing evidence for an unstarted On.
    middle = setting.save_choice(True, owner).transition
    setting.save_choice(False, owner, expected_decision=middle.id)
    destination = setting.save_choice(True, owner).transition
    with settings_writer() as db:
        edge = lifecycle.publication_edge(db)
        assert edge.source == original.decision and edge.target == destination
    assert swept == [original.scope, destination.scope]
    device_channel_release.configure_browser_channel_at_startup()
    successor = device_channel_release.start_browser_controller()
    assert _publish(successor, 19113).binding_id == BINDING
    with settings_writer() as db:
        assert lifecycle.publication_edge(db) is None
    assert [method for method, _ in account.calls][-3:] == ["GET", "POST", "PUT"]
    assert successor.scope != original.scope


@pytest.mark.parametrize("history", [
    "retired_off_binding", "retired_source", "retired_target", "retired_both", "normal", "replacement",
])
def test_owner_on_uses_only_a_live_publication_predecessor(paired_config, monkeypatch, history):
    from storage import browser_channel_lifecycle as lifecycle, browser_publication as evidence
    from vibe import browser_channel_setting as setting

    owner, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    off = setting.save_choice(False, owner, expected_decision=first.id).transition
    cloud = paired_config.remote_access.vibe_cloud
    if history in ("retired_source", "retired_target", "retired_both"):
        # An authorized toggle without Controller startup advances the target,
        # but the source is still the last proved publication on the old binding.
        cloud.session_secret = "synthetic-intermediate-binding"
        paired_config.save()
        middle = setting.save_choice(True, owner).transition
        off = setting.save_choice(False, owner, expected_decision=middle.id).transition
        assert off.scope[1] != first.scope[1]
    if history in ("retired_off_binding", "retired_source", "retired_both", "replacement"):
        device_registry.retire_binding(first.scope[1], epoch=first.scope[2] if history == "replacement" else None, now=1)
    if history in ("retired_target", "retired_both"):
        device_registry.retire_binding(off.scope[1], now=1)
    if history == "replacement":
        cloud.instance_secret = "synthetic-new-pairing"
    cloud.session_secret = "synthetic-destination-binding"
    paired_config.save()
    target = (cloud.instance_id, remote_access.device_binding(paired_config), identity.pairing_epoch(paired_config))
    assert target[1] not in (first.scope[1], off.scope[1])
    assert (target[2] != first.scope[2]) is (history == "replacement")
    with settings_writer() as db:
        edge = lifecycle.publication_edge(db)
        assert edge.source == first.decision and edge.target == off
        assert lifecycle.is_retired(db, edge.source.scope) is (history in (
            "retired_off_binding", "retired_source", "retired_both", "replacement",
        ))
        assert lifecycle.is_retired(db, edge.target.scope) is (history in (
            "retired_off_binding", "retired_target", "retired_both", "replacement",
        ))
        assert not lifecycle.is_retired(db, target)
    account.calls.clear()
    saved = evidence._path().read_bytes()
    receipt = identity._key_path().read_bytes()
    permitted = history in ("normal", "replacement")
    shown = setting.read_settings()
    chosen = setting.save_choice(True, owner)
    assert shown.can_enable is permitted and chosen.enabled is permitted
    assert not account.calls
    if not permitted:
        assert shown.blocked == chosen.blocked == "publication_pairing_required"
        assert lifecycle.read() == off and not setting.read_choice().enabled
        assert evidence._path().read_bytes() == saved and identity._key_path().read_bytes() == receipt
        return
    device_channel_release.configure_browser_channel_at_startup()
    if history == "replacement":
        account = Account(REPLACEMENT)
        monkeypatch.setattr(publication_recovery, "request", account.request)
    new = device_channel_release.start_browser_controller()
    assert new is not None and new.scope == target and new.number > first.number
    assert _publish(new).binding_id == account.binding
    assert [method for method, _ in account.calls] == (
        ["GET", "PUT", "PUT"] if history == "replacement" else ["GET", "POST", "PUT"]
    )


def test_system_retirement_or_idempotent_off_cannot_forge_owner_edge(paired_config, monkeypatch):
    from storage import browser_channel_lifecycle as lifecycle
    from vibe import browser_channel_setting as setting

    owner, original, account = _ordered_publication(monkeypatch)
    _publish(original)
    device_registry.retire_binding(original.scope[1], epoch=original.scope[2], now=1)
    off = lifecycle.read()
    assert off.phase == "off"
    assert not setting.save_choice(False, owner, expected_decision=off.id).closed
    with settings_writer() as db:
        assert lifecycle.publication_edge(db) is None
    account.calls.clear()
    with pytest.raises(MobileError):
        _publish(original)
    assert not account.calls


@contextmanager
def _subprocess_account(paired_config, respond, *, framing=None):
    methods = {"GET", "POST", "PUT"}
    cloud = paired_config.remote_access.vibe_cloud

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            assert self.command in methods
            assert self.headers["Host"] == "backend.test"
            assert self.headers["X-Vibe-Device-Secret"] == cloud.instance_secret
            assert self.path == f"/api/v1/instances/{cloud.instance_id}/browser-channel-key"
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"]))) if self.command != "GET" else None
            try:
                result = respond(self.command, data)
                status = 200
            except remote_access.BackendRequestError as error:
                status, result = error.status, error.payload
            raw = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            headers = framing(self.command, len(raw)) if framing else [("Content-Length", str(len(raw)))]
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw)

        do_GET = do_POST = do_PUT = respond

        def log_message(self, *_):
            pass

    import subprocess

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        processes = []

        def start(tmp_path, endpoint, cut="none"):
            p = subprocess.Popen([sys.executable, "-m", "tests.browser_publication_worker", str(tmp_path),
                                  str(http.server_port), cut, str(endpoint)], stdout=subprocess.PIPE, text=True)
            processes.append(p)
            return p

        try:
            yield start
        finally:
            for p in processes:
                if p.poll() is None:
                    p.kill()
                p.communicate(timeout=5)
            http.shutdown()
            thread.join(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="Kills isolated Controller processes")
def test_first_unknown_put_is_not_replaced_after_a_null_read_and_process_death(paired_config, monkeypatch, tmp_path):
    from storage import browser_publication
    from vibe import browser_channel_setting as setting

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    account = Account()
    blocked = Queue()
    release_old, retire_retry = threading.Event(), threading.Event()
    landed = threading.Event()
    delays = 0

    def respond(method, data):
        nonlocal delays
        if method == "PUT" and "loopback_port" not in data:
            delays += 1
            which = delays
            blocked.put(data)
            if which == 1:
                assert release_old.wait(10)
                result = account.request(None, method, data)
                landed.set()
                return result
            assert which == 2 and retire_retry.wait(10)
            return {"ignored": True}
        return account.request(None, method, data)

    with _subprocess_account(paired_config, respond) as worker:
        try:
            a = worker(tmp_path, 19111)
            first = blocked.get(timeout=8)
            assert "lan_candidates" not in first and first["publish_sequence"] == 1
            a.kill()
            a.wait(timeout=5)
            b = worker(tmp_path, 19112)
            same = blocked.get(timeout=8)
            assert same == first and account.row is None
            release_old.set()
            assert landed.wait(5)
            b.kill()
            b.wait(timeout=5)
            retire_retry.set()
            c = worker(tmp_path, 19113)
            stdout, _ = c.communicate(timeout=10)
            assert c.returncode == 0
            result = json.loads(stdout)
            assert result == {"number": first["controller_generation"] + 2, "binding": BINDING}
        finally:
            release_old.set()
            retire_retry.set()
    assert [method for method, _ in account.calls] == ["GET", "GET", "PUT", "GET", "GET", "POST", "PUT"]
    assert [item["loopback_port"] for item in account.lease_writes] == [19113]
    journal = browser_publication._read()
    assert journal.ack.publication.controller_generation == result["number"] and not journal.put and not journal.claim


@pytest.mark.skipif(os.name != "posix", reason="Kills isolated Controller processes")
@pytest.mark.parametrize(("cut", "exitcode"), [("before-sqlite", 31), ("after-sqlite", 32)])
def test_controller_crash_at_each_reservation_boundary_skips_unused_generation(paired_config, monkeypatch, tmp_path, cut, exitcode):
    from storage import browser_publication
    from vibe import browser_channel_setting as setting

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    account = Account()
    with _subprocess_account(paired_config, lambda method, data: account.request(None, method, data)) as worker:
        first = worker(tmp_path, 19111)
        first.communicate(timeout=10)
        assert first.returncode == 0
        account.calls.clear()
        crashed = worker(tmp_path, 19112, cut)
        assert crashed.wait(timeout=10) == exitcode
        journal = browser_publication._read()
        assert journal.proposed.number == journal.stamp.number + 1 and not account.calls
        next_controller = worker(tmp_path, 19113)
        output, _ = next_controller.communicate(timeout=10)
        assert next_controller.returncode == 0 and json.loads(output)["number"] == journal.proposed.number + 1
    assert [m for m, _ in account.calls] == ["GET", "POST", "PUT"]
    assert [data["loopback_port"] for data in account.lease_writes] == [19111, 19113]


def test_listener_withdraws_lan_while_an_unapplied_put_is_unknown(paired_config, monkeypatch):
    _, controller, account = _ordered_publication(monkeypatch)
    enabled, removed = threading.Event(), threading.Event()
    attempts = Queue()
    applied = Queue()
    close = browser_loopback._Listener.close

    async def closing(listener):
        if listener.network is not None:
            removed.set()
        await close(listener)

    def request(config, method, payload):
        if method == "PUT" and payload.get("lan_candidates"):
            attempts.put(payload)
            assert removed.wait(5)
            raise TimeoutError  # The account never received this snapshot.
        response = account.request(config, method, payload)
        if method == "PUT" and "loopback_port" in payload:
            applied.put(payload)
        return response

    monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, _ORIGIN)
    monkeypatch.setattr(browser_loopback, "_SCAN_SECONDS", 0.02)
    monkeypatch.setattr(browser_loopback, "_REFRESH_SECONDS", 0.10)
    monkeypatch.setattr(browser_loopback._Listener, "close", closing)
    monkeypatch.setattr(browser_loopback, "_configured_interfaces",
                        lambda: [IPv4Interface("127.0.0.1/8")] if enabled.is_set() else [])
    monkeypatch.setattr(identity, "private_ipv4", lambda host: host)
    monkeypatch.setattr(publication_recovery, "request", request)
    with browser_loopback.serving_browser_loopback(controller=controller):
        first = applied.get(timeout=5)
        enabled.set()
        withdrawn = attempts.get(timeout=5)
        enabled.clear()
        while True:
            fresh = applied.get(timeout=5)
            if fresh["controller_generation"] > first["controller_generation"]:
                break
        assert withdrawn["controller_generation"] == first["controller_generation"] == controller.number
        assert fresh["loopback_port"] == first["loopback_port"] and fresh["lan_candidates"] == []
        assert device_channel_release.select_browser_controller(controller.id) == controller
    assert attempts.empty()
    assert [m for m, _ in account.calls].count("POST") == 1
    assert all(not entry["lan_candidates"] for entry in account.lease_writes)


async def test_listener_closes_every_bound_socket_when_withdrawal_fails(paired_config, monkeypatch):
    _, controller, _ = _ordered_publication(monkeypatch)
    monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, _ORIGIN)
    monkeypatch.setattr(browser_loopback, "_SCAN_SECONDS", 0.02)
    monkeypatch.setattr(browser_loopback, "_configured_interfaces",
                        Mock(side_effect=([IPv4Interface("127.0.0.1/8")], [])))
    monkeypatch.setattr(identity, "private_ipv4", lambda host: host)
    bind, close = browser_loopback._bind, browser_loopback._Listener.close
    bound, closed = [], []

    async def bind_and_record(*args):
        listener = await bind(*args)
        assert listener is not None
        bound.append(listener)
        return listener

    async def close_and_record(listener):
        await close(listener)
        closed.append(listener)

    state = browser_loopback._EndpointState(asyncio.get_running_loop())
    replace_snapshot = state.replace

    def fail_on_withdrawal(loopback, lans):
        if state.read().lans and not lans:
            raise LookupError("endpoint withdrawal failed")
        replace_snapshot(loopback, lans)

    monkeypatch.setattr(browser_loopback, "_bind", bind_and_record)
    monkeypatch.setattr(browser_loopback._Listener, "close", close_and_record)
    monkeypatch.setattr(state, "replace", fail_on_withdrawal)
    try:
        with pytest.raises(LookupError, match="endpoint withdrawal failed"):
            await asyncio.wait_for(browser_loopback._serve(state, controller, local=True), 5)
        assert len(bound) == len(closed) == 2
        assert {id(listener) for listener in closed} == {id(listener) for listener in bound}
        assert not state.read().accepting and not state.read().bindings()
    finally:
        for listener in bound:
            if all(listener is not completed for completed in closed):
                await close(listener)


async def test_listener_readvertises_scan_priority_without_rebinding(paired_config, monkeypatch):
    first, second = IPv4Interface("192.168.1.2/24"), IPv4Interface("10.0.0.2/24")
    interfaces = [first, second]
    advertised = Queue()
    bound, closed = [], []

    async def bind(host, network, config):
        bound.append(host)

        async def close():
            closed.append(host)

        return SimpleNamespace(address=(host, 5000 + len(bound)), network=network, close=close)

    def publish(*, lan_candidates=(), **kwargs):
        if len(lan_candidates) == 2:
            advertised.put(tuple((candidate["host"], candidate["port"]) for candidate in lan_candidates))

    monkeypatch.setattr(browser_loopback, "_SCAN_SECONDS", 0.02)
    monkeypatch.setattr(browser_loopback, "_bind", bind)
    monkeypatch.setattr(browser_loopback, "_configured_interfaces", lambda: interfaces.copy())
    monkeypatch.setattr(browser_loopback, "register_browser_identity", publish)
    state = browser_loopback._EndpointState(asyncio.get_running_loop())
    task = asyncio.create_task(browser_loopback._serve(state, True, local=True))
    try:
        initial = await asyncio.to_thread(advertised.get, True, 2)
        assert [host for host, _ in initial] == [str(first.ip), str(second.ip)]
        interfaces = [second, first]
        assert await asyncio.to_thread(advertised.get, True, 2) == initial[::-1]
        assert bound == ["127.0.0.1", str(first.ip), str(second.ip)]
        assert closed == []
    finally:
        state.stop()
        await asyncio.wait_for(task, 5)


def test_listener_does_not_retry_an_endpoint_snapshot_withdrawn_during_get(paired_config, monkeypatch):
    _, controller, account = _ordered_publication(monkeypatch)
    _publish(controller)
    still_available = True

    def lose(config, method, payload):
        assert method == "PUT"
        raise TimeoutError

    monkeypatch.setattr(publication_recovery, "request", lose)
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(controller, 19112)

    def observe_withdrawal(config, method, payload):
        nonlocal still_available
        assert method == "GET"
        still_available = False
        return account.request(config, method, payload)

    monkeypatch.setattr(publication_recovery, "request", observe_withdrawal)
    account.calls.clear()
    with pytest.raises(MobileError, match="verification_pending"):
        identity.register_browser_identity(generation=controller, publish_sequence=1, loopback_port=19112,
                                           endpoints_current=lambda: still_available)
    assert [method for method, _ in account.calls] == ["GET"]
    assert [item["loopback_port"] for item in account.lease_writes] == [19111]


@pytest.mark.parametrize(("winner", "observed"), [
    ("claim", "prior"), ("claim", "attempt"), ("attempt", "prior"), ("claim", "winner"), ("attempt", "winner"),
])
def test_only_the_acknowledged_winner_is_eligible_after_cleanup_interruption(paired_config, monkeypatch, winner, observed):
    from storage import browser_publication

    _, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    local_receipt = identity._key_path().read_bytes()
    old = account.row
    late = None

    def still_in_flight(config, method, payload):
        nonlocal late
        assert method == "PUT"
        late = payload
        raise TimeoutError

    monkeypatch.setattr(publication_recovery, "request", still_in_flight)
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(first, 19112)
    successor = device_channel_release.start_browser_controller()
    store = browser_publication.store
    delivered = False

    def settle(config, method, payload):
        nonlocal delivered
        if method == "POST" and winner == "attempt" and not delivered:
            delivered = True
            account.apply("PUT", late)
        return account.request(config, method, payload)

    def fail_after_ack(journal):
        if journal.claim is None and journal.put is None and journal.ack.publication.pair > (first.number, 2):
            raise OSError(errno.EIO, "stopped after syncing the acknowledgment")
        return store(journal)

    monkeypatch.setattr(publication_recovery, "request", settle)
    with monkeypatch.context() as fault:
        fault.setattr(browser_publication, "store", fail_after_ack)
        with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
            _publish(successor, 19113)
    durable = browser_publication._read()
    assert durable.put is not None and durable.claim is not None
    assert durable.ack == (durable.claim.result() if winner == "claim" else publication_recovery.observation({"registration": account.row}))
    if observed == "attempt":
        older_service = Account()
        older_service.row = old
        older_service.apply("PUT", late)
        account.row = older_service.row
    elif observed == "prior":
        account.row = old
    account.calls.clear()
    newest = device_channel_release.start_browser_controller()
    if observed == "winner":
        _publish(newest, 19114)
        assert [m for m, _ in account.calls] == ["GET", "GET", "POST", "PUT"]
        fresh = browser_publication._read()
        assert fresh.ack.publication.controller_generation == newest.number and not (fresh.put or fresh.claim)
    else:
        with pytest.raises(MobileError, match="pairing_required"):
            _publish(newest, 19114)
        assert [m for m, _ in account.calls] == ["GET"]
        fenced = browser_publication._read()
        assert fenced.conflict and (fenced.ack, fenced.put, fenced.claim) == (durable.ack, durable.put, durable.claim)
    assert identity._key_path().read_bytes() == local_receipt


def test_journal_rejects_a_claim_whose_expected_predecessor_is_not_proved(paired_config, monkeypatch):
    from storage import browser_publication

    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)
    controller = device_channel_release.start_browser_controller()

    def lose_claim(config, method, payload):
        if method == "POST":
            raise TimeoutError
        return account.request(config, method, payload)

    monkeypatch.setattr(publication_recovery, "request", lose_claim)
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(controller, 19112)
    original = browser_publication._read()
    unexpected = replace(original.claim.expected, publication=replace(
        original.claim.expected.publication, fingerprint=_encoded(bytes(32)),
    ))
    browser_publication.store(replace(original, claim=replace(original.claim, expected=unexpected)))
    account.calls.clear()
    with pytest.raises(MobileError, match="pairing_required"):
        _publish(controller, 19113)
    assert not account.calls


@pytest.mark.skipif(os.name != "posix", reason="Uses a disposable Controller process")
@pytest.mark.parametrize(("method", "framing"), [("GET", "short"), ("GET", "contradictory"), ("PUT", "short")])
def test_account_http_framing_cannot_turn_a_valid_json_prefix_into_proof(paired_config, monkeypatch, tmp_path, method, framing):
    from storage import browser_publication
    from vibe import browser_channel_setting as setting

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    account = Account()

    def frame(which, length):
        if which != method:
            return [("Content-Length", str(length))]
        if framing == "short":
            return [("Content-Length", str(length + 10))]
        return [("Content-Length", str(length)), ("Transfer-Encoding", "chunked")]

    with _subprocess_account(paired_config, lambda verb, data: account.request(None, verb, data), framing=frame) as worker:
        controller = worker(tmp_path, 19111)
        controller.communicate(timeout=10)
        assert controller.returncode != 0
    journal = browser_publication._read()
    assert journal.ack is None and not journal.conflict
    assert not account.lease_writes
    if method == "GET":
        assert [m for m, _ in account.calls] == ["GET"] and journal.put is None
    else:
        assert [m for m, _ in account.calls] == ["GET", "PUT"] and journal.put.matches(
            publication_recovery.observation({"registration": account.row}),
        )


@pytest.mark.parametrize("advance", [False, True])
def test_database_restore_blocks_even_an_idempotent_first_put(paired_config, monkeypatch, tmp_path, advance):
    import sqlite3
    from contextlib import closing

    from config.paths import get_sqlite_state_path
    from storage import browser_publication
    from storage.db import dispose_cached_sqlite_engines
    from vibe import browser_channel_setting as setting

    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    device_channel_release.configure_browser_channel_at_startup()
    account = Account()
    monkeypatch.setattr(publication_recovery, "request", account.request)
    first = device_channel_release.start_browser_controller()
    identity.register_browser_identity(generation=first, publish_sequence=1, loopback_port=17171)
    database = get_sqlite_state_path()
    snapshot = tmp_path / "browser-rollback.sqlite"
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(snapshot)) as saved:
        source.backup(saved)
    predecessor = first
    if advance:
        predecessor = device_channel_release.start_browser_controller()
        identity.register_browser_identity(generation=predecessor, publish_sequence=1, loopback_port=17171)
    receipt = identity._key_path().read_bytes()
    account.calls.clear()
    # The product's rollback command only accepts pre-device-cut backups.
    # Exercise image replacement in this disposable database, with the same
    # marker for a known restore and no marker for an out-of-band older copy.
    if not advance:
        browser_publication.note_restore(database)
    dispose_cached_sqlite_engines(database)
    with closing(sqlite3.connect(snapshot)) as source, closing(sqlite3.connect(database)) as target:
        source.backup(target)
    assert setting.read_settings().blocked == "publication_pairing_required"
    assert device_channel_release.start_browser_controller() is None
    assert not device_channel_release.browser_account_channel_available(generation=predecessor)
    for sequence in range(1, 4):
        with pytest.raises(MobileError):
            identity.register_browser_identity(generation=predecessor, publish_sequence=sequence, loopback_port=17171)
    assert not account.calls and identity._key_path().read_bytes() == receipt


@pytest.mark.parametrize("reopen", [False, True])
def test_running_old_local_listener_does_not_admit_new_requests(paired_config, monkeypatch, reopen):
    from vibe import browser_channel_setting as setting

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    opened = setting.save_choice(True, owner).transition
    monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, _ORIGIN)
    device_channel_release.configure_browser_channel_at_startup()
    old = device_channel_release.start_browser_controller()
    published = Queue()

    account = Account()

    def publish(config, method, body):
        result = account.request(config, method, body)
        if method == "PUT" and "loopback_port" in body:
            published.put(body)
        return result

    monkeypatch.setattr(publication_recovery, "request", publish)
    headers = {"Origin": _ORIGIN, "Access-Control-Request-Method": "POST"}
    with browser_loopback.serving_browser_loopback(controller=old), httpx.Client(timeout=3, trust_env=False) as http:
        first = published.get(timeout=4)
        old_url = f"http://127.0.0.1:{first['loopback_port']}{_PATH}"
        assert http.options(old_url, headers=headers).status_code == 204
        if reopen:
            setting.save_choice(False, owner, expected_decision=opened.id)
            setting.save_choice(True, owner)
            device_channel_release.configure_browser_channel_at_startup()
        new = device_channel_release.start_browser_controller()
        with browser_loopback.serving_browser_loopback(controller=new):
            second = published.get(timeout=4)
            assert (first["controller_generation"], second["controller_generation"]) == (old.number, new.number)
            assert first["publish_sequence"] == second["publish_sequence"] == 2
            new_url = f"http://127.0.0.1:{second['loopback_port']}{_PATH}"
            assert old_url != new_url
            assert http.options(old_url, headers=headers).status_code == 404
            assert http.options(new_url, headers=headers).status_code == 204


@pytest.mark.skipif(os.name != "posix", reason="The isolated UI processes use Unix signals")
def test_overlapping_web_ui_processes_keep_one_controller_advertisement(paired_config, monkeypatch, tmp_path):
    import subprocess
    import sys

    from vibe import browser_channel_setting as setting, runtime

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, _ORIGIN)
    setting.save_choice(True, owner)
    device_channel_release.configure_browser_channel_at_startup()
    calls = Queue()

    account = Account()

    def publication(config, method, body):
        result = account.request(config, method, body)
        if method == "PUT" and "loopback_port" in body:
            calls.put(body)
        return result

    monkeypatch.setattr(publication_recovery, "request", publication)
    stub_ui = """
import os, sys
from pathlib import Path
from config import paths
from vibe import browser_loopback, browser_publication_recovery, remote_access, runtime, ui_server

port, trace = map(Path, sys.argv[1:3])
assert Path(os.environ["AVIBE_HOME"]) == trace.parent
original_sockets = ui_server._bind_ui_sockets
original_browser_bind = browser_loopback._bind

def web_sockets(*args, **kwargs):
    sockets = original_sockets(*args, **kwargs)
    temporary = port.with_suffix(".new")
    temporary.write_text(str(sockets[0].getsockname()[1]))
    temporary.replace(port)
    return sockets

def unexpected_registration(*args, **kwargs):
    trace.write_text("UI attempted browser registration")
    raise RuntimeError("No account service is reachable from this fixture")

async def trace_browser_bind(*args, **kwargs):
    trace.write_text("UI attempted its own browser listener")
    return await original_browser_bind(*args, **kwargs)

ui_server._bind_ui_sockets = web_sockets
browser_loopback._bind = trace_browser_bind
remote_access._device_json_request = unexpected_registration
browser_publication_recovery.request = unexpected_registration
remote_access.report_runtime_status = lambda *a, **kw: None
ui_server._start_remote_monitors = lambda *a, **kw: remote_access._report_runtime_status_async(event="heartbeat")
ui_server._reconcile_remote_access_for_ui_start = lambda *a: None
ui_server._start_instance_address = lambda: None
# Reload's launcher hands the UI PID record to its successor before startup.
runtime._write_runtime_pid(paths.get_runtime_ui_pid_path(), os.getpid())
ui_server.run_ui_server("127.0.0.1", 0)
"""
    children = []
    runtime.acquire_service_instance_lock()
    try:
        lifetime = device_channel_release.start_browser_controller()
        with browser_loopback.serving_browser_loopback(controller=lifetime), httpx.Client(timeout=1, trust_env=False) as http:
            advertised = calls.get(timeout=5)
            urls = []
            for index in range(2):
                port, trace = (tmp_path / f"ui-{index}.{suffix}" for suffix in ("port", "trace"))
                proc = subprocess.Popen([sys.executable, "-c", stub_ui, str(port), str(trace)])
                children.append((proc, trace))
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    assert proc.poll() is None
                    if port.exists():
                        url = f"http://127.0.0.1:{int(port.read_text())}/api/csrf-token"
                        try:
                            if http.get(url).status_code == 200:
                                urls.append(url)
                                break
                        except httpx.TransportError:
                            pass
                    time.sleep(.025)
                else:
                    pytest.fail("The isolated Web UI did not become ready")
            assert [http.get(url).status_code for url in urls] == [200, 200]
            for child, trace in children:
                child.terminate()
                child.wait(timeout=8)
                assert not trace.exists()
            endpoint = f"http://127.0.0.1:{advertised['loopback_port']}{_PATH}"
            # Cookies are host-scoped, not port-scoped. The browser extension
            # deliberately sends none when calling the dedicated listener.
            http.cookies.clear()
            assert http.options(endpoint, headers={"Origin": _ORIGIN,
                                "Access-Control-Request-Method": "GET"}).status_code == 204
            assert calls.empty()
    finally:
        for child, _ in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
        runtime.release_service_instance_lock()



def test_corrupt_key_is_not_silently_rotated(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    path = get_state_dir() / "browser-channel-key.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{")
    path.chmod(0o600)

    def unexpected_registration(*args, **kwargs):
        pytest.fail("Corrupt key was submitted for registration")

    monkeypatch.setattr(remote_access, "_device_json_request", unexpected_registration)
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert path.read_text() == "{"


def test_registration_serializes_authority_replies_across_both_publishers(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    first = threading.Event()
    finish = threading.Event()
    second = threading.Event()
    posted = []

    def authority(config, method, suffix, body, *, timeout):
        posted.append(body)
        if "loopback_port" not in body:
            first.set()
            assert finish.wait(5)
            return {"binding_id": "old-binding", "key_version": 1}
        second.set()
        return {"binding_id": "new-binding", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(
            identity.register_browser_identity, generation=device_channel_release.browser_account_loaded_generation(),
        )
        assert first.wait(5)
        new = pool.submit(identity.register_browser_identity, generation=device_channel_release.browser_account_loaded_generation(), loopback_port=8080)
        try:
            assert not second.wait(0.1)
        finally:
            finish.set()
        old, new = old.result(), new.result()
    assert old.static_key == new.static_key
    assert posted[0]["public_key"] == posted[1]["public_key"]
    assert identity.load_registered_browser_identity().receipt_id == new.receipt_id
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.require_current_registration(old)


@pytest.mark.parametrize("reason", ["pairing_changed", "key_version_conflict"])
def test_only_explicit_conflict_invalidates_prior_admission(paired_config, monkeypatch, reason):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    error = None

    def authority(*args, **kwargs):
        if error is not None:
            raise error
        return {"binding_id": "same-binding", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    old = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    error = RuntimeError("synthetic timeout")
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert identity.load_registered_browser_identity().receipt_id == old.receipt_id
    error = remote_access.BackendRequestError(409, {"error": reason})
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.load_registered_browser_identity()
    error = None
    new = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    assert (new.binding_id, new.static_key) == (old.binding_id, old.static_key)
    assert new.receipt_id != old.receipt_id
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.require_current_registration(old)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", ["abort", "retire"])
async def test_late_handoff_has_no_effect_after_stream_invalidation(paired_config, monkeypatch, invalidate):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(remote_access, "_device_json_request", lambda *args, **kwargs: {
        "binding_id": "binding-a", "key_version": 1,
    })
    registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    started = asyncio.Event()
    finish = asyncio.Event()
    actual_respond = identity.RegisteredBrowserIdentity.respond

    async def respond(registration, packet):
        result = await actual_respond(registration, packet)
        started.set()
        await finish.wait()
        return result

    monkeypatch.setattr(identity.RegisteredBrowserIdentity, "respond", respond)
    transport = account_channel._HttpTransport(registration, _ORIGIN, generation=device_channel_release.browser_account_loaded_generation())
    peer = NoiseInitiator(custody.decode_field(registration.public_key, 32))
    handoff = asyncio.create_task(transport.accept(peer.write_handshake()))
    await asyncio.wait_for(started.wait(), 2)
    if invalidate == "abort":
        transport.abort()
    else:
        device_registry.retire_binding(remote_access.device_binding(paired_config), now=1)
    finish.set()
    from vibe.browser_noise import InvalidBrowserTransport

    with pytest.raises(InvalidBrowserTransport):
        await handoff
    assert transport.closed and not transport.handshake.is_set()
    assert transport.noise._send is transport.noise._receive is None
    assert transport.downlink.statistics().current_buffer_used == 0


@pytest.mark.asyncio
async def test_two_listeners_discard_queued_ciphertext_when_the_pairing_retires(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(remote_access, "_device_json_request", lambda *args, **kwargs: {
        "binding_id": "binding-a", "key_version": 1,
    })
    registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    listeners = [account_channel._HttpTransport(registration, _ORIGIN, generation=device_channel_release.browser_account_loaded_generation()) for _ in range(2)]
    for transport in listeners:
        peer = NoiseInitiator(custody.decode_field(registration.public_key, 32))
        await transport.accept(peer.write_handshake())
        assert peer.read_handshake(await transport.downlink.receive()) == b""
        await transport.protected.send({"type": "pong", "seq": 1})
    listeners[1].mark_ready()
    device_registry.retire_binding(remote_access.device_binding(paired_config), now=1)
    for transport in listeners:
        frames = account_channel._DownlinkResponse(transport, {}, "fixture", {}).frames()
        assert [packet async for packet in frames] == [b"AVB2"]
        assert transport.aborted and transport.noise._send is transport.noise._receive is None
        assert transport.downlink.statistics().current_buffer_used == 0


def test_helper_failure_does_not_replace_identity_or_publish_a_new_key(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    calls = []

    def publish(config, method, suffix, body, *, timeout):
        calls.append(body)
        return {"binding_id": "binding-a", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", publish)
    registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    before = identity._key_path().read_bytes()

    def fail(*args, **kwargs):
        raise custody.BrowserCustodyError("synthetic helper unavailable")

    monkeypatch.setattr(custody, "respond", fail)
    with pytest.raises(custody.BrowserCustodyError):
        registration._respond(b"x" * 48)
    assert identity._key_path().read_bytes() == before
    assert len(calls) == 1


def test_a_pairing_change_during_handoff_withholds_the_session_keys(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(remote_access, "_device_json_request", lambda *args, **kwargs: {
        "binding_id": "binding-a", "key_version": 1,
    })
    registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    actual_respond = custody.respond

    def respond(*args):
        reply = actual_respond(*args)
        paired_config.remote_access.vibe_cloud.instance_secret = "changed-during-response"
        paired_config.save()
        return reply

    monkeypatch.setattr(custody, "respond", respond)
    initiator = NoiseInitiator(custody.decode_field(registration.public_key, 32))
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        registration._respond(initiator.write_handshake())


@pytest.fixture
def link_assertion(paired_config, monkeypatch):
    cloud = paired_config.remote_access.vibe_cloud
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public.update(kid="current", use="sig", alg="RS256")

    def fetch_jwks(client):
        assert client.uri == cloud.jwks_uri
        return {"keys": [public]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch_jwks)
    now = int(time.time())
    digest = _encoded(hashlib.sha256(bytes(range(32))).digest())
    claims = {
        "v": 1,
        "iss": cloud.issuer,
        "aud": f"avibe-browser-link:{cloud.instance_id}",
        "sub": "linked-account",
        "instance_id": cloud.instance_id,
        "binding_id": "binding-a",
        "key_version": 1,
        "challenge": _encoded(b"c" * 32),
        "credential_digest": digest,
        "account_session_id": str(uuid4()),
        "jti": "assertion-id",
        "iat": now,
        "exp": now + 60,
    }
    registration = identity.RegisteredBrowserIdentity(
        paired_config, custody.provision("fixture", identity.pairing_epoch(paired_config)), "binding-a", 1, "fixture-receipt",
    )

    def make_token(claims, *, purpose="avibe-browser-link+jwt", signer=private):
        return jwt.encode(claims, signer, algorithm="RS256", headers={"typ": purpose, "kid": "current"})

    return registration, claims, make_token


def test_browser_assertion_is_tied_to_raw_credential_and_account_session(link_assertion):
    registration, claims, make_token = link_assertion
    digest = identity.credential_digest(_encoded(bytes(range(32))))
    assert digest == claims["credential_digest"]
    result = identity.verify_browser_link_assertion(
        registration, make_token(claims), challenge=claims["challenge"], digest=digest,
    )
    assert result.subject == "linked-account"
    assert result.account_session_id == claims["account_session_id"]
    assert result.credential_digest == digest


@pytest.mark.parametrize(
    "change",
    [
        {"iss": "https://different.test"},
        {"aud": ["avibe-browser-link:other"]},
        {"instance_id": "other"},
        {"binding_id": "superseded"},
        {"key_version": True},
        {"key_version": 2},
        {"v": True},
        {"challenge": _encoded(b"x" * 32)},
        {"credential_digest": _encoded(b"x" * 32)},
        {"account_session_id": "not-a-session"},
        {"jti": ""},
        {"iat": 1, "exp": 61},
        {"exp": 4_000_000_000},
    ],
)
def test_browser_assertion_rejects_a_mismatched_or_stale_claim(link_assertion, change):
    registration, claims, make_token = link_assertion
    with pytest.raises(MobileError, match="invalid_assertion"):
        identity.verify_browser_link_assertion(
            registration, make_token({**claims, **change}),
            challenge=claims["challenge"], digest=claims["credential_digest"],
        )


def test_browser_assertion_rejects_another_purpose_or_signer(link_assertion):
    registration, claims, make_token = link_assertion
    unrelated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for token in (make_token(claims, purpose="JWT"), make_token(claims, signer=unrelated)):
        with pytest.raises(MobileError, match="invalid_assertion"):
            identity.verify_browser_link_assertion(
                registration, token, challenge=claims["challenge"], digest=claims["credential_digest"],
            )


@pytest.mark.parametrize("kind", ["personal", "organization"])
def test_account_authority_consumes_backend_wire_response(paired_config, monkeypatch, kind):
    fixture = Path(__file__).with_name("fixtures") / "browser-account-authority" / f"{kind}.json"
    response = json.loads(fixture.read_bytes())
    cloud = paired_config.remote_access.vibe_cloud
    cloud.instance_id, cloud.instance_kind = response["vibe_instance_id"], kind
    fields = {key: response[key] for key in ("sub", "account_session_id", "binding_id")}

    def authority(config, method, suffix, body, *, timeout):
        assert (method, suffix, body, timeout) == ("POST", "browser-link/authorization", fields, 5.0)
        return response

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    arguments = dict(subject=fields["sub"], account_session_id=fields["account_session_id"],
                     binding_id=fields["binding_id"])
    result = check_browser_account(paired_config, **arguments)
    assert result.subject == fields["sub"] and result.instance_kind == kind
    assert result.authorization_revision == 17
    if kind == "organization":
        assert result.organization_id == response["vibe_organization_id"]
        assert result.organization_member_id == response["vibe_organization_member_id"]
    response.pop("vibe_authorization_revision")
    with pytest.raises(MobileError, match="authorization_unavailable"):
        check_browser_account(paired_config, **arguments)


def test_account_authority_unavailability_keeps_link_but_offline_sign_out_retires_it(link_assertion, monkeypatch):
    registration, claims, make_token = link_assertion
    cloud = registration.config.remote_access.vibe_cloud
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": cloud.instance_id, "owner_subject": "owner"})
    ensure_sqlite_state()

    outcome = "available"

    def authority(config, method, suffix, body, *, timeout):
        if (method, suffix) == ("PUT", "browser-channel-key"):
            return {"binding_id": claims["binding_id"], "key_version": claims["key_version"]}
        assert (method, suffix, timeout) == ("POST", "browser-link/authorization", 5.0)
        assert body == {key: claims[key] for key in ("sub", "account_session_id", "binding_id")}
        if outcome == "unavailable":
            raise remote_access.BackendRequestError(503, {"error": "authorization_unavailable"})
        if outcome == "signed_out":
            raise remote_access.BackendRequestError(403, {"error": "access_denied"})
        return {
            **body, "instance_kind": cloud.instance_kind, "vibe_instance_id": cloud.instance_id,
            "email": "linked@example.test", "vibe_instance_role": "member",
            "vibe_instance_access_source": "email", "vibe_authorization_revision": 4,
        }

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    digest = claims["credential_digest"]
    browser_account_channel.install_browser_link(registration, make_token(claims), claims["challenge"], digest, decision=None)
    original = browser_account_channel.authenticate_browser_link(registration, digest, decision=None)
    assert original.authority.subject == claims["sub"]
    assert original.authority.email == "linked@example.test"
    outcome = "unavailable"
    with pytest.raises(MobileError, match="authorization_unavailable"):
        browser_account_channel.authenticate_browser_link(registration, digest, decision=None)
    outcome = "available"
    assert browser_account_channel.authenticate_browser_link(registration, digest, decision=None) == original
    outcome = "signed_out"
    with pytest.raises(MobileError, match="invalid_link"):
        browser_account_channel.authenticate_browser_link(registration, digest, decision=None)
    outcome = "available"
    with pytest.raises(MobileError, match="credential_retired"):
        browser_account_channel.authenticate_browser_link(registration, digest, decision=None)


@pytest.fixture
def account_socket(link_assertion, monkeypatch):
    yield from _account_socket(link_assertion, monkeypatch, persisted=False)


@pytest.fixture
def saved_socket(link_assertion, monkeypatch):
    yield from _account_socket(link_assertion, monkeypatch, persisted=True)


def _account_socket(link_assertion, monkeypatch, *, persisted):
    registration, claims, make_token = link_assertion
    cloud = registration.config.remote_access.vibe_cloud
    ipc_request = internal_client.browser_channel_request
    ipc_events = internal_client.browser_channel_events
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, f"{_ORIGIN},{_OTHER_ORIGIN}")
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": cloud.instance_id, "owner_subject": "owner"})
    # App lifecycle callbacks can enqueue status reporting through a separate transport.
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    # So does the mail about the extension's first coming, which the app's own worker sends when it gets to it.
    post_once = account_session_revoke.post_once
    monkeypatch.setattr(account_session_revoke, "post_once", lambda credentials, suffix, *rest:
                        (204, None) if suffix == "/new-device" else post_once(credentials, suffix, *rest))
    ensure_sqlite_state()
    state = SimpleNamespace(
        outcome=None, calls=[], authorization_reads=0, refresh_gate=None, refresh_started=threading.Event(),
        device_request=remote_access._device_json_request, refresh_request=None, live_turns=set(),
        instance_role="member", access_source=None, ticket_envelopes=[],
    )

    def authority(config, method, suffix, body, *, timeout):
        if suffix == "browser-channel-key":
            assert method == "PUT"
            return {"binding_id": claims["binding_id"], "key_version": claims["key_version"]}
        assert suffix == "browser-link/authorization"
        assert body == {key: claims[key] for key in ("sub", "account_session_id", "binding_id")}
        state.authorization_reads += 1
        if state.authorization_reads == 3:
            if state.refresh_request is not None:
                return state.refresh_request(config, method, suffix, body, timeout=timeout)
            if state.refresh_gate is not None:
                state.refresh_started.set()
                assert state.refresh_gate.wait(15)
        if state.outcome is not None:
            status, error = state.outcome
            raise remote_access.BackendRequestError(status, {"error": error})
        organization = {
            "vibe_organization_id": "fixture-org", "vibe_organization_member_id": "fixture-member",
            "vibe_organization_role": "member", "vibe_group_ids": ["fixture-group"],
        } if cloud.instance_kind == "organization" else {}
        return {
            **body, "instance_kind": cloud.instance_kind, "vibe_instance_id": cloud.instance_id,
            "email": "linked@example.test", "vibe_instance_role": state.instance_role,
            "vibe_instance_access_source": state.access_source or ("organization_group" if organization else "email"),
            "vibe_authorization_revision": 4, **organization,
        }

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    if persisted:
        # Seed a real ordered receipt before linking. A forced-mode key without
        # a publication journal is deliberately ineligible for owner opt-in.
        with monkeypatch.context() as startup:
            startup.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
            _, controller, account = _ordered_publication(startup)
            claims["binding_id"] = account.binding
            registration = _publish(controller)
    else:
        registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())
    private = FastAPI()
    manager = SimpleNamespace(browser_receiving_turn_live=lambda *pair: pair in state.live_turns, in_flight={})
    register_browser_channel_ipc(private, manager, _bounded_json_object)

    async def request(operation, data, *, generation=None):
        state.calls.append((operation, set(data)))
        if operation == "account-ticket":
            state.ticket_envelopes.append(data.copy())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=private), base_url="http://controller") as client:
            response = await client.post(f"/internal/browser-channel/{operation}", json=data,
                                         headers=internal_client._browser_generation_headers({}, generation))
            return internal_client._browser_channel_response(response, SimpleNamespace(descriptor=None))

    async def events(ticket, *, generation=None):
        async with aclosing(_events(manager.browser_channel, ticket)) as stream:
            async for line in stream:
                yield json.loads(line)

    monkeypatch.setattr(internal_client, "browser_channel_request", request)
    monkeypatch.setattr(internal_client, "browser_channel_events", events)
    router = ui_server.app.router
    existing_routes = router.routes.copy()
    monkeypatch.setattr(router, "routes", existing_routes.copy())
    account_channel.register_browser_account_channel(ui_server.app)
    # Production registers the account route before the SPA catch-all.
    router.routes[:] = [*router.routes[len(existing_routes):], *existing_routes]
    state.key = custody.decode_field(registration.public_key, 32)
    state.claims, state.make_token = claims, make_token
    state.manager = manager
    state.service = manager.browser_channel
    state.private = private
    state.request = request
    state.ipc_request = ipc_request
    state.ipc_events = ipc_events
    state.ui_decision = device_channel_release.browser_account_loaded_generation()

    async def health():
        generation = state.service.generation
        return {
            "browser_account_loaded_generation": device_channel_release.decision_id(generation),
            "browser_account_controller_generation": device_channel_release.controller_number(generation),
            "browser_account_controller_id": device_channel_release.controller_incarnation(generation),
            "browser_account_channel_active": device_channel_release.browser_account_channel_available(generation=generation),
        }

    monkeypatch.setattr(internal_client, "health_identity", health)
    with TestClient(ui_server.app, base_url="https://127.0.0.1", client=("127.0.0.1", 55123)) as client:
        state.client = client
        yield state


class _Downlink:
    def __init__(self, client):
        self.client = client
        self.messages = asyncio.Queue()
        self.disconnected = asyncio.Event()
        self.first_request = True
        self.before_send = None

    async def serve(self):
        async def receive():
            if self.first_request:
                self.first_request = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await self.disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if self.before_send is not None:
                await self.before_send(message)
            await self.messages.put(message)

        await ui_server.app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "https",
            "path": _PATH, "raw_path": _PATH.encode(), "root_path": "", "query_string": b"",
            "headers": [(b"host", b"127.0.0.1"), (b"origin", _ORIGIN.encode())],
            "client": ("127.0.0.1", 55123), "server": ("127.0.0.1", 443),
        }, receive, send)

    def message(self, timeout=5):
        async def read():
            return await asyncio.wait_for(self.messages.get(), timeout)

        return self.client.portal.call(read)

    def post(self, packet, *, origin=_ORIGIN):
        return self.client.post(_PATH, content=packet, headers={
            "Origin": origin, "Content-Type": "application/octet-stream",
            account_channel.STREAM_HEADER: self.token,
        })

    def receive(self, timeout=5):
        message = self.message(timeout)
        assert message["type"] == "http.response.body"
        if not message.get("more_body"):
            raise EOFError
        body = message["body"]
        assert 1 <= int.from_bytes(body[:4], "big") == len(body) - 4 <= 65535
        return body[4:]


@contextmanager
def _connect_http(state):
    loaded = device_channel_release.browser_account_loaded_generation()
    if state.ui_decision != loaded:
        # Explicitly mount the new UI adapter in tests that model a restart.
        # The previous adapter and any attached stream retain their own stamp.
        routes = ui_server.app.router.routes
        account_channel.register_browser_account_channel(ui_server.app)
        routes.insert(0, routes.pop())
        state.ui_decision = loaded
    stream = _Downlink(state.client)
    task = state.client.portal.start_task_soon(stream.serve)
    try:
        start = stream.message()
        assert start["type"] == "http.response.start" and start["status"] == 200, start
        headers = dict(start["headers"])
        assert headers[b"access-control-allow-origin"] == _ORIGIN.encode()
        assert headers[b"x-accel-buffering"] == b"no"
        assert headers[b"content-type"] == b"application/octet-stream"
        assert headers[b"access-control-expose-headers"] == b"X-Avibe-Stream"
        assert b"access-control-allow-credentials" not in headers
        stream.token = headers[b"x-avibe-stream"].decode()
        assert len(stream.token) == 22
        assert stream.message() == {"type": "http.response.body", "body": b"AVB2", "more_body": True}
        yield stream
    finally:
        state.client.portal.call(stream.disconnected.set)
        task.result(timeout=5)


class _NoiseClient:
    def __init__(self, stream, static_key):
        self.stream = stream
        self.noise = NoiseInitiator(static_key)
        response = stream.post(self.noise.write_handshake())
        assert response.status_code == 204, response.text
        assert not self.noise.read_handshake(stream.receive())

    def encode(self, frame):
        plaintext = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode()
        assert len(plaintext) <= _CHUNK_BYTES
        return self.noise.encrypt(b"\x01" + plaintext)

    def send(self, frame, *, round_trip_delay=0):
        plaintext = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_bytes(plaintext, round_trip_delay=round_trip_delay)

    def send_bytes(self, plaintext, *, round_trip_delay=0):
        for offset in range(0, len(plaintext), _CHUNK_BYTES):
            end = offset + _CHUNK_BYTES
            marker = b"\x01" if end >= len(plaintext) else b"\x00"
            if round_trip_delay:
                time.sleep(round_trip_delay)
            assert self.stream.post(self.noise.encrypt(marker + plaintext[offset:end])).status_code == 204

    def receive(self, timeout=5):
        plaintext = bytearray()
        while True:
            chunk = self.noise.decrypt(self.stream.receive(timeout))
            assert 1 < len(chunk) <= MAX_PLAINTEXT_BYTES and chunk[0] in (0, 1)
            plaintext.extend(chunk[1:])
            assert len(plaintext) <= MAX_PROTECTED_FRAME_BYTES
            if chunk[0] == 1:
                return json.loads(plaintext)


@pytest.mark.parametrize(
    ("suffix", "headers"),
    [
        ("", {"cookie": "session=test"}),
        ("", {"authorization": "Bearer test"}),
        ("?ticket=test", {}),
        ("", {"origin": "chrome-extension://" + "c" * 32}),
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST", "OPTIONS"])
def test_v2_outer_requests_reject_credentials_and_unconfigured_origins(account_socket, method, suffix, headers):
    response = account_socket.client.request(method, _PATH + suffix, headers={"origin": _ORIGIN, **headers})
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-max-age" not in response.headers
    assert account_socket.calls == []


def test_v2_preflight_exposes_only_protocol_headers(account_socket):
    # The signed public origin uses the native device route, without Web login.
    response = account_socket.client.options("https://instance.test" + _PATH, headers={
        "Origin": _ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type, x-avibe-stream",
    })
    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == _ORIGIN
    assert response.headers["Access-Control-Allow-Headers"] == "Content-Type, X-Avibe-Stream"
    assert response.headers["Access-Control-Allow-Methods"] == "GET, POST"
    assert response.headers["Access-Control-Max-Age"] == "600"
    assert "Access-Control-Allow-Credentials" not in response.headers


@pytest.mark.parametrize(
    ("ready", "override", "allowed"), [
        (False, None, "neither"),
        (True, None, "official"),
        (False, _ORIGIN, "development"),
        (True, _ORIGIN, "development"),
        (True, "", "neither"),
    ],
)
def test_browser_origin_default_obeys_release_gate_without_changing_overrides(
    account_socket, monkeypatch, ready, override, allowed,
):
    official = "chrome-extension://badbncpidahpfhacoplbflhiagoknoem"
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_EXTENSION_READY", ready)
    if override is None:
        monkeypatch.delenv(account_channel.EXTENSION_ORIGINS_ENV)
    else:
        monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, override)
    for kind, origin in (("official", official), ("development", _ORIGIN), ("other", _OTHER_ORIGIN)):
        response = account_socket.client.options(_PATH, headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
        })
        assert response.status_code == (204 if kind == allowed else 403)
        assert response.headers.get("Access-Control-Allow-Origin") == (origin if kind == allowed else None)
    assert not account_socket.calls


@pytest.mark.parametrize(("method", "headers"), [("DELETE", "content-type"), ("POST", "authorization")])
def test_v2_rejected_preflight_is_not_cached(account_socket, method, headers):
    response = account_socket.client.options(_PATH, headers={
        "Origin": _ORIGIN, "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": headers,
    })
    assert response.status_code == 403
    assert "Access-Control-Max-Age" not in response.headers
    assert "Access-Control-Allow-Methods" not in response.headers


def test_loopback_listener_advertises_its_bound_port_and_serves_only_the_channel(account_socket, monkeypatch):
    advertised = []
    ready = threading.Event()

    def register(config, method, suffix, body, *, timeout):
        assert (method, suffix) == ("PUT", "browser-channel-key")
        advertised.append(body)
        ready.set()
        return {"binding_id": account_socket.claims["binding_id"], "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", register)
    with browser_loopback.serving_browser_loopback():
        assert ready.wait(5)
        [registration] = advertised
        port = registration["loopback_port"]
        assert registration == {"public_key": _encoded(account_socket.key), "key_version": 1,
                                "loopback_port": port, "lan_candidates": []}
        assert 1024 <= port <= 65535
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False) as http:
            assert http.get("/api/session").status_code == 404
            assert http.get(_PATH, headers={"Host": "other.example", "Origin": _ORIGIN}).status_code == 403
            assert http.get(_PATH, headers={"Origin": _ORIGIN, "Cookie": "fixture=only"}).status_code == 403
            response = http.options(_PATH, headers={"Origin": _ORIGIN, "Access-Control-Request-Method": "POST"})
            assert response.status_code == 204
            assert response.headers["Access-Control-Allow-Origin"] == _ORIGIN
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_lan_listener_withdraws_and_closes_only_its_own_stream(account_socket, monkeypatch):
    from vibe import ui_browser_account_channel as transport

    registrations = Queue()
    enabled = threading.Event()
    closing, allow_close = threading.Event(), threading.Event()
    close_listener = browser_loopback._Listener.close

    async def delayed_close(listener):
        if listener.network is not None:
            closing.set()
            assert await asyncio.to_thread(allow_close.wait, 5)
        await close_listener(listener)

    def register(config, method, suffix, body, *, timeout):
        assert (method, suffix) == ("PUT", "browser-channel-key")
        registrations.put(body)
        return {"binding_id": account_socket.claims["binding_id"], "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", register)
    monkeypatch.setattr(browser_loopback, "_SCAN_SECONDS", 0.03)
    monkeypatch.setattr(browser_loopback._Listener, "close", delayed_close)
    # Exercise actual TCP sockets, but never listen on the test machine's LAN.
    monkeypatch.setattr(browser_loopback, "_configured_interfaces",
                        lambda: [IPv4Interface("127.0.0.1/8")] if enabled.is_set() else [])
    monkeypatch.setattr(transport, "direct_peer", lambda host, network: host == "127.0.0.1")
    monkeypatch.setattr(identity, "private_ipv4", lambda host: host)
    origin = {"Origin": _ORIGIN}

    with browser_loopback.serving_browser_loopback(), httpx.Client(timeout=3, trust_env=False) as http:
        initial = registrations.get(timeout=5)
        local = f"http://127.0.0.1:{initial['loopback_port']}"
        assert initial["lan_candidates"] == []
        enabled.set()
        candidates = registrations.get(timeout=5)["lan_candidates"]
        [candidate] = candidates
        lan = f"http://127.0.0.1:{candidate['port']}"
        assert lan != local
        assert http.get(lan + "/api/session", headers=origin).status_code == 404
        assert http.get(lan + _PATH, headers={**origin, "Host": "ignored.example"}).status_code == 403
        assert http.get(lan + _PATH, headers={**origin, "Cookie": "fixture=1"}).status_code == 403
        with http.stream("GET", lan + _PATH, headers=origin) as stream:
            assert stream.status_code == 200
            raw = stream.iter_raw()
            assert next(raw) == b"AVB2"
            headers = {**origin, "X-Avibe-Stream": stream.headers["X-Avibe-Stream"]}
            assert http.post(local + _PATH, headers=headers, content=b"test").status_code == 404
            enabled.clear()
            try:
                assert closing.wait(4)
                assert registrations.get(timeout=4)["lan_candidates"] == []
            finally:
                allow_close.set()
            with pytest.raises(httpx.RemoteProtocolError):
                next(raw)
        with pytest.raises(httpx.ConnectError):
            http.get(lan + _PATH, headers=origin)
        assert http.options(local + _PATH, headers={**origin, "Access-Control-Request-Method": "POST"}).status_code == 204


def test_browser_lan_prefers_the_default_private_interface_and_excludes_virtual_or_invalid_addresses(monkeypatch):
    from vibe import browser_lan_addresses as addresses

    def entry(host, mask="255.255.255.0"):
        return SimpleNamespace(family=socket.AF_INET, address=host, netmask=mask, ptp=None)

    interfaces = {
        "eth0": [entry("10.22.4.20"), entry("10.22.4.20"), entry("169.254.1.20")],
        "wlan0": [entry("192.168.70.20"), entry("192.168.70.255")],
        "enp0s3": [entry("172.16.5.20")],
        "enp0s8": [entry("10.1.0.2", "128.0.0.0")],
        "utun0": [entry("10.0.0.22")],
        "veth0": [entry("172.16.1.20")],
        "bridge0": [entry("192.168.1.20")],
    }
    monkeypatch.setattr(addresses.psutil, "net_if_addrs", lambda: interfaces)
    monkeypatch.setattr(addresses.psutil, "net_if_stats",
                        lambda: {name: SimpleNamespace(isup=True, flags="up") for name in interfaces})
    monkeypatch.setattr(addresses, "_default_source", lambda: "192.168.70.20")
    assert addresses.lan_interfaces() == [IPv4Interface("192.168.70.20/24"), IPv4Interface("10.22.4.20/24")]


def test_browser_lan_windows_uses_the_os_physical_inventory_not_english_or_virtual_adapter_names(monkeypatch):
    from vibe import browser_lan_addresses as addresses

    interfaces = {"Wi-Fi": "192.168.70.20", "Réseau bureau": "10.22.4.20", "Ethernet 5": "172.16.5.20"}
    monkeypatch.setattr(addresses, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(addresses, "_default_source", lambda: "192.168.70.20")
    monkeypatch.setattr(addresses.psutil, "net_if_stats",
                        lambda: {name: SimpleNamespace(isup=True, flags="") for name in interfaces})
    monkeypatch.setattr(addresses.psutil, "net_if_addrs", lambda: {
        name: [SimpleNamespace(family=socket.AF_INET, address=host, netmask="255.255.255.0", ptp=None)]
        for name, host in interfaces.items()
    })

    def list_physical(command, **kwargs):
        assert "Get-NetAdapter -Physical" in command[-1]
        assert "-NoProfile" in command
        return SimpleNamespace(stdout='["Wi-Fi","Réseau Bureau"]')

    monkeypatch.setattr(addresses.subprocess, "run", list_physical)
    assert addresses.lan_interfaces() == [IPv4Interface("192.168.70.20/24"), IPv4Interface("10.22.4.20/24")]


@pytest.mark.asyncio
async def test_lan_channel_uses_socket_peer_and_endpoint_not_forwarded_headers(account_socket):
    from vibe.ui_browser_account_channel import create_local_browser_app

    endpoint = "192.168.70.20", 49152
    app = create_local_browser_app({endpoint: IPv4Network("192.168.70.0/24")})
    base = f"http://{endpoint[0]}:{endpoint[1]}"
    headers = {"Origin": _ORIGIN, "Access-Control-Request-Method": "POST"}
    for peer, expected in (("192.168.70.21", 204), ("192.168.71.21", 403), ("192.168.70.255", 403)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 12345)), base_url=base) as http:
            response = await http.options(_PATH, headers={**headers, "X-Forwarded-For": "192.168.70.21"})
            assert response.status_code == expected
            assert (response.headers.get("Access-Control-Allow-Origin") == _ORIGIN) is (expected == 204)


def test_v2_downlink_headers_flush_before_the_first_post(account_socket):
    async def tls_terminated_app(scope, receive, send):
        # Model the HTTPS boundary on the test-owned loopback listener.
        await ui_server.app({**scope, "scheme": "https"}, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(tls_terminated_app, lifespan="off", log_config=None))

        async def serve():
            await server.serve(sockets=[listener])

        async def ready():
            while not server.started:
                await asyncio.sleep(0.01)

        portal = account_socket.client.portal
        task = portal.start_task_soon(serve)
        try:
            portal.call(asyncio.wait_for, ready(), 3)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False) as http:
                with http.stream("GET", _PATH, headers={"Origin": _ORIGIN}) as downstream:
                    assert downstream.status_code == 200
                    token = downstream.headers[account_channel.STREAM_HEADER]
                    body = downstream.iter_bytes()
                    assert next(body) == b"AVB2"
                    noise = NoiseInitiator(account_socket.key)
                    response = http.post(_PATH, content=noise.write_handshake(), headers={
                        "Origin": _ORIGIN, account_channel.STREAM_HEADER: token,
                        "Content-Type": "application/octet-stream",
                    })
                    assert response.status_code == 204
                    frame = next(body)
                    assert int.from_bytes(frame[:4], "big") == len(frame) - 4 == 48
                    assert not noise.read_handshake(frame[4:])
        finally:
            server.should_exit = True
            task.result(timeout=5)


def test_v2_does_not_offer_the_old_websocket(account_socket):
    with pytest.raises(WebSocketDisconnect):
        with account_socket.client.websocket_connect("wss://127.0.0.1" + _PATH, subprotocols=[SUBPROTOCOL]):
            pytest.fail("WebSocket was accepted for the HTTP account transport")


def test_v2_error_send_tolerates_a_closed_cipher(account_socket, monkeypatch):
    async def run():
        registration = identity.load_registered_browser_identity()
        stream = account_channel._HttpTransport(registration, _ORIGIN, generation=device_channel_release.browser_account_loaded_generation())
        peer = NoiseInitiator(account_socket.key)
        await stream.accept(peer.write_handshake())

        async def bootstrap(*_):
            # A concurrent invalid upload has already discarded the Noise state.
            with pytest.raises(account_channel.InvalidBrowserTransport):
                await stream.accept(b"invalid")
            raise MobileError("invalid_frame")

        monkeypatch.setattr(account_channel, "_bootstrap", bootstrap)
        await stream.run()
        assert stream.closed
        with pytest.raises(account_channel.ClosedResourceError):
            await stream.uplink.send(b"")

    asyncio.run(run())


@pytest.mark.parametrize("case", ["duplicate", "out_of_order", "oversize"])
def test_v2_invalid_post_ends_the_noise_stream(account_socket, case):
    with _connect_http(account_socket) as stream:
        client = _NoiseClient(stream, account_socket.key)
        first = client.encode({"type": "link_challenge"})
        if case == "duplicate":
            assert stream.post(first).status_code == 204
            assert client.receive()["type"] == "link_challenge"
            bad_packet = first
        elif case == "out_of_order":
            bad_packet = client.encode({"type": "link_challenge"})
        else:
            bad_packet = b"x" * 65536
        assert stream.post(bad_packet, origin=_OTHER_ORIGIN).status_code == 404
        assert stream.post(bad_packet).status_code == 400
        with pytest.raises(EOFError):
            stream.receive()
        assert stream.post(first).status_code == 404


def test_v2_concurrent_post_rejects_and_ends_the_stream(account_socket):
    with _connect_http(account_socket) as stream:
        client = _NoiseClient(stream, account_socket.key)
        packet = client.encode({"type": "link_challenge"})
        uploading = threading.Event()
        finish_upload = asyncio.Event()

        async def upload():
            async def chunks():
                uploading.set()
                await finish_upload.wait()
                yield packet

            transport = httpx.ASGITransport(app=ui_server.app, client=("127.0.0.1", 55124))
            async with httpx.AsyncClient(transport=transport, base_url="https://127.0.0.1") as http:
                return await http.post(_PATH, content=chunks(), headers={
                    "Origin": _ORIGIN, "Content-Type": "application/octet-stream",
                    account_channel.STREAM_HEADER: stream.token,
                })

        first = account_socket.client.portal.start_task_soon(upload)
        try:
            assert uploading.wait(3)
            assert stream.post(packet).status_code == 409
            with pytest.raises(EOFError):
                stream.receive()
        finally:
            account_socket.client.portal.call(finish_upload.set)
        assert first.result(timeout=5).status_code == 404


@pytest.mark.parametrize("chunk", [b"", b"\x00", b"\x01", b"\x02x"])
def test_v2_invalid_protected_chunk_closes_without_forwarding(account_socket, chunk):
    with _connect_http(account_socket) as stream:
        peer = _NoiseClient(stream, account_socket.key)
        assert stream.post(peer.noise.encrypt(chunk)).status_code == 204
        with pytest.raises(EOFError):
            stream.receive()
    assert account_socket.calls == []


def test_v2_oversized_protected_frame_closes_without_forwarding(account_socket):
    with _connect_http(account_socket) as stream:
        peer = _NoiseClient(stream, account_socket.key)
        peer.send_bytes(b"x" * (MAX_PROTECTED_FRAME_BYTES + 1))
        with pytest.raises(EOFError):
            stream.receive()
    assert account_socket.calls == []


def test_v2_disconnect_discards_an_unfinished_frame(account_socket):
    with _connect_http(account_socket) as stream:
        peer = _NoiseClient(stream, account_socket.key)
        assert stream.post(peer.noise.encrypt(b'\x00{"type":"link_challenge"}')).status_code == 204
    assert account_socket.calls == []

    with _connect_http(account_socket) as stream:
        peer = _NoiseClient(stream, account_socket.key)
        peer.send({"type": "link_challenge"})
        assert peer.receive()["type"] == "link_challenge"


@pytest.mark.asyncio
async def test_v2_downstream_serializes_whole_protected_frames():
    key = x25519.X25519PrivateKey.generate()
    peer = NoiseInitiator(key.public_key().public_bytes_raw())

    async def respond(packet):
        return custody.BrowserHandshake(*respond_in_fixture(key, packet))

    noise = account_channel.BrowserNoise(respond)
    assert not peer.read_handshake(await noise.handshake(peer.write_handshake()))
    packets = []
    first_packet = asyncio.Event()
    waiting_writer = asyncio.Event()
    finish_first = asyncio.Event()

    async def send(packet):
        packets.append(peer.decrypt(packet))
        if len(packets) == 1:
            first_packet.set()
            await finish_first.wait()

    stream = account_channel._ProtectedStream(noise, asyncio.Queue().get, send, generation=True)
    large = {"type": "fixture", "content": "café\n" * 24_000}
    small = {"type": "pong", "seq": 1}

    async def send_small():
        waiting_writer.set()
        await stream.send(small)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(stream.send(large))
        await asyncio.wait_for(first_packet.wait(), timeout=3)
        tasks.create_task(send_small())
        await asyncio.wait_for(waiting_writer.wait(), timeout=3)
        assert len(packets) == 1
        finish_first.set()
    assert [packet[0] for packet in packets] == [0, 0, 1, 1]
    assert max(map(len, packets)) == 65_519
    assert json.loads(b"".join(packet[1:] for packet in packets[:-1])) == large
    assert json.loads(packets[-1][1:]) == small

    with pytest.raises(account_channel.InvalidBrowserTransport):
        await stream.send({"type": "fixture", "content": "x" * MAX_PROTECTED_FRAME_BYTES})
    assert len(packets) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", ["complete", "truncated", "oversized"])
async def test_v2_controller_event_reader_bounds_each_utf8_line(monkeypatch, tail):
    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            prefix = b'{"type":"fixture","text":"'
            end = b'"}'
            payload = b"a" * (MAX_PROTECTED_FRAME_BYTES - len(prefix) - len(end) - 2)
            yield b'{"type":"ready"}\n' + prefix
            yield payload + b"\xc3"
            if tail == "oversized":
                yield b"\xa9x" + end
            else:
                yield b"\xa9" + end
                if tail == "complete":
                    yield b'\n{"type":"pong","seq":1}\n'

    async def endpoint(_):
        return SimpleNamespace(base_url="http://controller", headers={}, descriptor=None)

    def transport(_):
        return httpx.MockTransport(lambda _: httpx.Response(200, stream=EventStream()))

    monkeypatch.setattr(internal_client, "_resolve_endpoint_async", endpoint)
    monkeypatch.setattr(internal_client, "_async_transport", transport)
    async with aclosing(internal_client.browser_channel_events("fixture")) as events:
        assert await anext(events) == {"type": "ready"}
        if tail == "complete":
            frame = await anext(events)
            assert frame["type"] == "fixture" and frame["text"].endswith("aé")
            assert await anext(events) == {"type": "pong", "seq": 1}
            with pytest.raises(StopAsyncIteration):
                await anext(events)
        else:
            with pytest.raises(MobileError, match="invalid_frame"):
                await anext(events)


def _link(client, state, credential):
    client.send({"type": "link_challenge"})
    challenge = client.receive()
    assert challenge["type"] == "link_challenge" and challenge["expires_in"] == 60
    assertion = state.make_token({**state.claims, "challenge": challenge["challenge"],
                                  "credential_digest": identity.credential_digest(credential)})
    request = {"type": "link", "assertion": assertion, "credential": credential}
    client.send(request)
    assert client.receive() == {"type": "linked"}
    return request


def test_link_challenge_expires_across_suspend(account_socket, monkeypatch):
    state = account_socket
    elapsed = 100.0
    monkeypatch.setattr(account_channel, "suspend_elapsed", lambda: elapsed)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "link_challenge"})
        challenge = client.receive()
        assert challenge["type"] == "link_challenge"
        elapsed += account_channel._CHALLENGE_TTL + 1
        client.send({"type": "link", "assertion": "unused", "credential": credential})
        assert client.receive() == {"type": "error", "code": "invalid_assertion"}
        assert not state.calls


def test_link_challenge_only_installs_one_browser_link(account_socket):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        request = _link(client, state, _encoded(bytes(range(32))))
        # Fresh Noise frame with the same application assertion and challenge.
        client.send(request)
        assert client.receive() == {"type": "error", "code": "invalid_assertion"}
        with pytest.raises(EOFError):
            client.receive()
    assert [operation for operation, _ in state.calls] == ["account-install"]
    with settings_writer() as db:
        assert db.scalar(select(func.count()).select_from(browser_account_links)) == 1
        assert db.scalar(select(func.count()).select_from(registry.links)) == 1


@pytest.mark.parametrize(("edge", "offset", "expected"), [
    ("issued", 1, "linked"), ("expires", -1, "linked"),
    ("issued", identity.ASSERTION_CLOCK_LEEWAY_SECONDS + 1, "invalid_assertion"),
    ("expires", -identity.ASSERTION_CLOCK_LEEWAY_SECONDS - 1, "invalid_assertion"),
], ids=["clock-behind", "clock-ahead", "too-far-behind", "too-far-ahead"])
def test_browser_link_install_uses_show_clock_tolerance(account_socket, monkeypatch, edge, offset, expected):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    now = int(time.time())

    class InstanceClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now, tz=timezone.utc)

    monkeypatch.setattr(jwt.api_jwt, "datetime", InstanceClock)
    iat, exp = ((now + offset, now + offset + 60) if edge == "issued" else (now + offset - 60, now + offset))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "link_challenge"})
        challenge = client.receive()["challenge"]
        assertion = state.make_token({**state.claims, "challenge": challenge, "iat": iat, "exp": exp})
        client.send({"type": "link", "assertion": assertion, "credential": credential})
        assert client.receive() == ({"type": "linked"} if expected == "linked" else {"type": "error", "code": expected})
    with settings_writer() as db:
        assert db.scalar(select(func.count()).select_from(browser_account_links)) == (expected == "linked")


@pytest.mark.parametrize("failure", ["registry", "expired-grant", "retired"])
def test_browser_attach_refuses_without_discarding_a_usable_link(account_socket, monkeypatch, failure):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    require_connection = browser_channel._require_connection
    with _connect_http(state) as stream:
        live = _NoiseClient(stream, state.key)
        _link(live, state, credential)
        if failure == "registry":
            def refuse_attach(*args, **kwargs):
                raise OperationalError("fixture busy")

            monkeypatch.setattr(browser_channel, "_require_connection", refuse_attach)
        elif failure == "retired":
            attach = state.service.attach

            async def retire_before_attach(ticket):
                async with state.service._lock:
                    _, admission = state.service._tickets[registry.digest(ticket)]
                await asyncio.to_thread(browser_account_channel.revoke_browser_link, admission, decision=None)
                return await attach(ticket)

            monkeypatch.setattr(state.service, "attach", retire_before_attach)
        else:
            attach = state.service.attach

            async def expire_grant_before_attach(ticket):
                async with state.service._lock:
                    key = registry.digest(ticket)
                    deadline, admission = state.service._tickets[key]
                    state.service._tickets[key] = (
                        deadline, replace(admission, account=replace(admission.account, checked_at=-1e9)),
                    )
                return await attach(ticket)

            monkeypatch.setattr(state.service, "attach", expire_grant_before_attach)
        with _connect_http(state) as retry:
            client = _NoiseClient(retry, state.key)
            client.send({"type": "authenticate", "credential": credential})
            expected = "invalid_link" if failure == "retired" else "authorization_unavailable"
            assert client.receive() == {"type": "error", "code": expected}
            with pytest.raises(EOFError):
                client.receive()
    if failure != "retired":
        monkeypatch.setattr(browser_channel, "_require_connection", require_connection)
        if failure == "expired-grant":
            monkeypatch.setattr(state.service, "attach", attach)
        with _connect_http(state) as retry:
            client = _NoiseClient(retry, state.key)
            client.send({"type": "authenticate", "credential": credential})
            assert client.receive() == {"type": "ready"}
    with settings_writer() as db:
        assert (db.execute(select(registry.links.c.revoked_at)).scalar_one() is not None) == (failure == "retired")


def test_browser_ipc_reconnect_uses_a_single_use_sealed_credential(account_socket):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        envelope, = state.ticket_envelopes
        assert set(envelope) == {"binding_id", "key_version", "receipt_id", "recipient", "sealed_credential"}
        assert credential not in envelope.values() and identity.credential_digest(credential) not in envelope.values()
        with pytest.raises(MobileError, match="authorization_unavailable"):
            state.client.portal.call(state.request, "account-ticket", envelope)
        with pytest.raises(MobileError, match="invalid_payload"):
            state.client.portal.call(state.request, "account-ticket", {
                "binding_id": state.claims["binding_id"], "key_version": state.claims["key_version"],
                "digest": identity.credential_digest(credential),
            })


@pytest.mark.skipif(os.name != "posix", reason="This exercise uses a private Unix socket")
@pytest.mark.parametrize("phase", ["authenticate", "take_back"])
def test_controller_route_missing_pauses_browser_until_fresh_authorization(account_socket, monkeypatch, phase):
    state = account_socket
    # The temporary socket is for this browser request only. The UI's inbox
    # relay otherwise follows it too and keeps a long-lived SSE request open
    # while this test waits for the private server to shut down.
    state.client.portal.call(ui_server._stop_inbox_bridge)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        _, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    # The UI stays enabled while an independently booted Controller has no route.
    with monkeypatch.context() as boot:
        boot.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
        off_app = create_controller_app(Mock())

    with (
        ExitStack() as open_browser,
        TemporaryDirectory(prefix="browser-ipc-") as directory,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        active = None
        if phase == "take_back":
            active = _NoiseClient(open_browser.enter_context(_connect_http(state)), state.key)
            active.send({"type": "authenticate", "credential": credential})
            assert active.receive() == {"type": "ready"}
            assert _recover(active, hold_id=hold_id)["code"] == "attached"
        checks = state.authorization_reads
        path = Path(directory) / "c.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        server = uvicorn.Server(uvicorn.Config(off_app, lifespan="off", log_config=None))
        portal = state.client.portal

        async def ready():
            while not server.started:
                await asyncio.sleep(0.01)

        with monkeypatch.context() as outage:
            outage.setattr(internal_client, "browser_channel_request", state.ipc_request)
            outage.setattr(internal_client, "default_socket_path", lambda: path)
            task = portal.start_task_soon(server.serve, [listener])
            try:
                portal.call(asyncio.wait_for, ready(), 3)
                with httpx.Client(transport=httpx.HTTPTransport(uds=str(path)), base_url="http://controller") as http:
                    missing = http.post("/internal/browser-channel/account-recipient", json={})
                    assert (missing.status_code, missing.json()) == (404, {"detail": "Not Found"})
                with ExitStack() as attempt:
                    if active is None:
                        peer = _NoiseClient(attempt.enter_context(_connect_http(state)), state.key)
                        peer.send({"type": "authenticate", "credential": credential})
                    else:
                        peer = active
                        peer.send({"type": "hold.take_back", "hold_id": hold_id, "reason": "taken_back",
                                   "consent_nonce": _RECOVERY_NONCE})
                    assert peer.receive() == {"type": "error", "code": "authorization_unavailable"}
                    with pytest.raises(EOFError):
                        peer.receive()
            finally:
                server.should_exit = True
                task.result(timeout=5)

            path.unlink(missing_ok=True)
            with _connect_http(state) as stream:
                peer = _NoiseClient(stream, state.key)
                peer.send({"type": "authenticate", "credential": credential})
                with pytest.raises(EOFError):
                    peer.receive()

    assert state.authorization_reads == checks
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    # The restored route must still authenticate the link and prove prior consent.
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        assert state.authorization_reads > checks
        peer.send({"type": "hold.recover", "state": "present", "hold_id": hold_id,
                   "consent_nonce": _encoded(bytes(32))})
        assert peer.receive() == {"type": "hold.recovery", "code": "ended"}
        assert _recover(peer, hold_id=hold_id)["code"] == "attached"

    state.outcome = (403, "access_denied")
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "error", "code": "invalid_link"}
    state.outcome = None
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "error", "code": "credential_retired"}


def test_provisional_streams_are_capped_and_idle_noise_does_not_keep_a_slot(account_socket, monkeypatch):
    state = account_socket
    monkeypatch.setattr(account_channel, "_MAX_PROVISIONAL_STREAMS", 2)
    with ExitStack() as stack:
        active = _NoiseClient(stack.enter_context(_connect_http(state)), state.key)
        credential = _encoded(bytes(range(32)))
        _link(active, state, credential)
        active.send({"type": "authenticate", "credential": credential})
        assert active.receive() == {"type": "ready"}
        monkeypatch.setattr(account_channel, "_FRAME_TIMEOUT", 1)
        idle = stack.enter_context(_connect_http(state))
        _NoiseClient(idle, state.key)
        stack.enter_context(_connect_http(state))
        response = state.client.get(_PATH, headers={"Origin": _ORIGIN})
        assert response.status_code == 503 and account_channel.STREAM_HEADER not in response.headers
        active.send({"type": "ping", "seq": 1})
        assert active.receive() == {"type": "pong", "seq": 1}
        with pytest.raises(EOFError):
            idle.receive()
        with _connect_http(state) as fresh:
            _NoiseClient(fresh, state.key)


def assert_account_link_and_reconnect_keep_credentials_inside_noise(account_socket):
    state = account_socket
    assert state.client.post(TICKET_PATH).status_code == 404
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        client.send({"type": "ping", "seq": 1})
        assert client.receive() == {"type": "pong", "seq": 1}
        previous = stream

    state.outcome = (503, "authorization_unavailable")
    with _connect_http(state) as stream:
        assert stream.token != previous.token
        assert previous.post(b"x").status_code == 404
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "error", "code": "authorization_unavailable"}
    state.outcome = None
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        client.send({"type": "link.revoke"})
        assert client.receive() == {"type": "link.revoked"}
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "error", "code": "credential_retired"}
    assert state.calls[0] == ("account-install", {"binding_id", "key_version", "receipt_id", "assertion", "digest", "challenge"})
    assert state.calls[1] == ("account-recipient", set())
    assert state.calls[2] == ("account-ticket", {"binding_id", "key_version", "receipt_id", "recipient", "sealed_credential"})


def _account_caller(state, session_id="ses_browser_account", turn_id="turn-browser-account"):
    return CallerContext(
        session_id, turn_id=turn_id, is_remote=True,
        resource_user_context={"sub": state.claims["sub"], "vibe_instance_id": state.claims["instance_id"]},
    )


def _create_session(db, session_id, *, title="Private", scope_id=None):
    db.execute(agent_sessions.insert().values(
        id=session_id, scope_id=scope_id, agent_backend="fixture", agent_variant="default",
        session_anchor=session_id, native_session_id=session_id, title=title,
        status="active", metadata_json="{}", created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
    ))


def _request_handover(state, caller):
    async def offer():
        device_id, = state.service._by_device
        return await state.service.create(caller, device_id)

    return state.client.portal.call(offer)


def _click_offer(client, offer):
    client.send({
        "type": "handover.click", "request_id": offer["request_id"], "target": offer["target"], "decision": "accept",
        "consent_nonce": _RECOVERY_NONCE,
    })
    return client.receive()


def _take_hold(state, client, caller=None):
    caller = caller or _account_caller(state)
    with settings_writer() as db:
        _create_session(db, caller.session_id)
    created = _request_handover(state, caller)
    offer_frame = client.receive()
    assert offer_frame["request_id"] == created["request_id"]
    result = _click_offer(client, offer_frame)
    assert result["code"] == "accepted"
    state.client.portal.call(state.live_turns.add, (caller.session_id, caller.turn_id))
    assert _recover(client, hold_id=result["hold_id"])["code"] == "attached"
    return result["hold_id"]


def _start_snapshot_turn(state, caller):
    identity_context = caller.resource_user_context
    context = SimpleNamespace(
        platform="avibe", user_id=f"remote:{identity_context['sub']}" if identity_context else "local",
        platform_specific={
            "agent_session_id": caller.session_id, "task_execution_id": caller.run_id,
            "message_metadata": {"resource_user_context": identity_context} if identity_context else {},
        },
    )
    state.manager.in_flight[caller.session_id] = SimpleNamespace(
        task=SimpleNamespace(done=lambda: False), context=context, logical_turn_id=caller.turn_id,
    )
    state.live_turns.add((caller.session_id, caller.turn_id))


def _snapshot_call(state, caller, hold_id):
    return state.request("agent", {"verb": "snapshot", "target": hold_id, "caller_env": caller.to_env()})


def _snapshot_reply(read, code, **fields):
    return {
        "type": "browser.result", "operation_id": read["operation_id"], "hold_id": read["hold_id"],
        "code": code, **fields,
    }


def _activate_snapshot_hold(state, client, caller=None):
    credential = _encoded(bytes(range(32)))
    _link(client, state, credential)
    client.send({"type": "authenticate", "credential": credential})
    assert client.receive() == {"type": "ready"}
    caller = replace(caller or _account_caller(state), run_id="fixture-active-run")
    hold_id = _take_hold(state, client, caller)
    _start_snapshot_turn(state, caller)
    return caller, hold_id


@contextmanager
def _serve_test_browser_controller(state, monkeypatch):
    with TemporaryDirectory(prefix="browser-ipc-") as directory, socket.socket(socket.AF_UNIX) as listener:
        path = Path(directory) / "c.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        server = uvicorn.Server(uvicorn.Config(state.private, lifespan="off", log_config=None))
        portal = state.client.portal

        async def ready():
            while not server.started:
                await asyncio.sleep(0.01)

        monkeypatch.setattr(internal_client, "default_socket_path", lambda: path)
        # Exercise the production client and stream parser over the Unix
        # socket, not the fixtures' in-process request/event shortcuts.
        monkeypatch.setattr(internal_client, "browser_channel_request", state.ipc_request)
        monkeypatch.setattr(internal_client, "browser_channel_events", state.ipc_events)
        task = portal.start_task_soon(server.serve, [listener])
        try:
            portal.call(asyncio.wait_for, ready(), 3)
            yield path
        finally:
            server.should_exit = True
            task.result(timeout=5)


@pytest.mark.parametrize("interrupt", ["after_sweep_before_commit", "after_commit"])
def test_explicit_close_fences_old_grant_across_interruptions(saved_socket, monkeypatch, interrupt):
    from config import paths
    from storage import browser_channel_lifecycle as lifecycle
    from storage.models import browser_handover_successors
    from vibe import browser_channel_setting as setting

    state = saved_socket
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    opened = setting.save_choice(True, owner).transition
    original_config = paths.get_config_path().read_bytes()
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        offer = _request_handover(state, caller)
        assert peer.receive()["request_id"] == offer["request_id"]
        with settings_writer() as db:
            db.execute(browser_handover_successors.insert().values(
                hold_id=hold_id, definition_id="fixture-successor", reference="{}",
            ))
            # Invalid history cannot undo a grant sweep, but a failed
            # decision write must still roll the whole transaction back.
            lifecycle._write_meta(db, lifecycle._PUBLICATION_EDGE, {})
            db.exec_driver_sql("UPDATE state_meta SET value_json=? WHERE key=?",
                               ("[" * 2000 + "]" * 2000, lifecycle._PUBLICATION_EDGE))
        if interrupt == "after_sweep_before_commit":
            def refuse(*args):
                raise OSError("fixture: decision write failed after grant sweep")

            with monkeypatch.context() as fault:
                fault.setattr(lifecycle, "_write", refuse)
                with pytest.raises(OSError):
                    setting.save_choice(False, owner, expected_decision=setting.read_settings().transition.id)
            paths.get_config_path().write_bytes(original_config)
            assert lifecycle.read() == opened and setting.read_choice().enabled
            assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
            expected_successors = 1
        else:
            closed = setting.save_choice(False, owner, expected_decision=setting.read_settings().transition.id).transition
            assert closed.phase == "off" and lifecycle.read() == closed
            assert not setting.read_choice().enabled
            assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "access_disabled"
            expected_successors = 0
        with settings_writer() as db:
            assert db.scalar(select(func.count()).select_from(browser_handover_successors).where(
                browser_handover_successors.c.hold_id == hold_id,
            )) == expected_successors
            state_of_offer = browser_handover.read(db, offer["request_id"])["state"]
            assert (state_of_offer == "request_cancelled") is (expected_successors == 0)


def test_config_read_failure_pauses_account_handover_without_revoking_it(saved_socket, monkeypatch):
    from config import paths
    from vibe import browser_channel_setting as setting

    state = saved_socket
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    device_channel_release.configure_browser_channel_at_startup()
    path = paths.get_config_path()
    good = path.read_bytes()
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _, hold_id = _activate_snapshot_hold(state, peer)
        connection, = state.service._by_device.values()
        grant = connection.admission.account
        reads = state.authorization_reads
        with monkeypatch.context() as production_gate:
            production_gate.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
            production_gate.setattr(device_channel_release, "_browser_account_generation", setting.read_choice().transition.id)
            try:
                path.write_text("{")
                with pytest.raises(MobileError, match="authorization_unavailable"):
                    browser_account_channel.refresh_browser_account(
                        connection.admission, grant.binding_id, grant.key_version, grant.receipt_id, grant.session_id,
                        generation=device_channel_release.browser_account_loaded_generation(),
                    )
                assert state.authorization_reads == reads
                assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
            finally:
                path.write_bytes(good)
            assert device_channel_release.browser_account_channel_available(generation=device_channel_release.browser_account_loaded_generation())
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id)["code"] == "attached"


@pytest.mark.parametrize("payload", ["page", "screenshot-shape", "limit", "user_turn"])
def test_snapshot_command_round_trips_through_the_protected_channel(account_socket, monkeypatch, capsys, payload):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        args = cli.build_parser().parse_args(["device", "tab", "snapshot", hold_id])
        for key, value in caller.to_env().items():
            monkeypatch.setenv(key, value)

        controller_loop = state.client.portal.call(asyncio.get_running_loop)

        async def request(operation, data, *, generation=None):
            call = partial(state.request, operation, data, generation=generation)
            if asyncio.get_running_loop() is controller_loop:
                return await call()
            return await asyncio.to_thread(state.client.portal.call, call)

        monkeypatch.setattr(internal_client, "browser_channel_request", request)
        with ThreadPoolExecutor(max_workers=1) as commands:
            call = commands.submit(cli_device_channel.cmd_device, args)
            read = client.receive()
            assert read == {
                "type": "browser.read", "hold_id": hold_id, "kind": "snapshot", "operation_id": read["operation_id"],
            }
            code = "user_turn" if payload == "user_turn" else "ok"
            snapshot = "Example invoice café\n" * 4600
            if payload == "screenshot-shape":
                size = (400, 400)
                pixels = hashlib.shake_256(b"synthetic image").digest(size[0] * size[1] * 3)
                image = BytesIO()
                Image.frombytes("RGB", size, pixels).save(image, format="PNG")
                snapshot = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii")
                assert len(snapshot) > 8 * _CHUNK_BYTES
            elif payload == "limit":
                envelope = _snapshot_reply(read, code, snapshot="")
                overhead = len(json.dumps(envelope, separators=(",", ":")).encode())
                snapshot = "x" * (MAX_PROTECTED_FRAME_BYTES - overhead)
            reply = _snapshot_reply(read, code, **({"snapshot": snapshot} if code == "ok" else {}))
            # A full 4 MiB frame uses 65 sequential POSTs. At 200 ms each,
            # the upload crosses the old ten-second snapshot deadline.
            client.send(reply, round_trip_delay=0.2 if payload == "limit" else 0)
            assert call.result(timeout=4) == (0 if code == "ok" else 1)
        output = capsys.readouterr()
        if code == "ok":
            shown = json.loads(output.out)
            assert list(shown).index("source") < list(shown).index("snapshot"), "whose words they are is read before them"
            assert "not the user" in shown.pop("source")
            assert shown == {
                "schema_version": 1, "ok": True, "kind": "browser_snapshot", "hold_id": hold_id,
                "code": "ok", "snapshot": snapshot,
            }
            assert not output.err
        else:
            failure = json.loads(output.err)
            assert failure["code"] == code and not failure["ok"] and "snapshot" not in failure
            assert not output.out


def test_snapshot_refuses_other_runs_and_user_wait(account_socket):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)

        async def refused(other, code):
            with pytest.raises(MobileError, match=code):
                await _snapshot_call(state, other, hold_id)

        state.client.portal.call(refused, replace(caller, run_id="finished-run"), "active_turn_required")
        foreign = replace(caller, session_id="ses_other")
        state.client.portal.call(_start_snapshot_turn, state, foreign)
        state.client.portal.call(refused, foreign, "hold_inactive")
        state.client.portal.call(_start_snapshot_turn, state, replace(caller, turn_id="other-turn"))
        state.client.portal.call(refused, caller, "hold_inactive")
        wrong_account = replace(caller, resource_user_context={**caller.resource_user_context, "sub": "other-account"})
        state.client.portal.call(_start_snapshot_turn, state, wrong_account)
        state.client.portal.call(refused, caller, "account_changed")
        state.client.portal.call(_start_snapshot_turn, state, caller)
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        assert client.receive() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
        state.client.portal.call(refused, caller, "user_turn")


def test_snapshot_result_must_match_the_pending_operation(account_socket):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)

        async def call_snapshot():
            return await _snapshot_call(state, caller, hold_id)

        first = state.client.portal.start_task_soon(call_snapshot)
        read_first = client.receive()
        with pytest.raises(MobileError, match="busy"):
            state.client.portal.call(call_snapshot)
        client.send(_snapshot_reply(read_first, "ok", snapshot="first"))
        assert first.result(timeout=4)["snapshot"] == "first"

        second = state.client.portal.start_task_soon(call_snapshot)
        read_second = client.receive()
        assert read_first["operation_id"] != read_second["operation_id"]
        result = _snapshot_reply(read_second, "ok", snapshot="wrong")
        client.send(_snapshot_reply(read_first, "ok", snapshot="duplicate"))
        client.send({**result, "hold_id": "bhold_" + "1" * 32})
        state.client.portal.call(state.request, "snapshot-result", {
            "connection_id": "wrong-connection", "frame": result,
        })
        client.send(_snapshot_reply(read_second, "user_turn", snapshot="malformed"))
        assert client.receive() == {"type": "error", "code": "invalid_frame"}
        assert not second.done()
        client.send(_snapshot_reply(read_second, "ok", snapshot="second"))
        assert second.result(timeout=4)["snapshot"] == "second"


@pytest.mark.parametrize("change", ["end", "transfer"])
def test_snapshot_upload_rejects_a_grant_changed_after_the_read(account_socket, change):
    from core.browser_channel_contract import SnapshotResult
    from storage import browser_handover_grants as grants

    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        task = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        read = client.receive()
        pending = connection.snapshot
        assert read["type"] == "browser.read" and pending is not None
        with settings_writer() as db:
            row = grants.find(db, hold_id=hold_id)
            if change == "end":
                assert grants.end(db, row, "taken_back", int(time.time()))
            else:
                assert grants.transfer(db, row, "next-turn")
        state.client.portal.call(state.service.snapshot_result, connection.id,
                                 SnapshotResult(hold_id, read["operation_id"], "ok", "old page"))
        # Inspect the future itself, before the caller can independently reject
        # the data at return time.
        assert pending.result.result() == "hold_inactive"
        with pytest.raises(MobileError, match="hold_inactive"):
            task.result(timeout=3)


def test_retirement_ends_a_ready_stream_and_withholds_a_late_snapshot(account_socket):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        pending = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        read = client.receive()
        device_registry.retire_binding(connection.admission.owner.binding, now=1)
        # A late controller result is denied even before a disconnected GET is reaped.
        state.client.portal.call(state.request, "snapshot-result", {
            "connection_id": connection.id, "frame": _snapshot_reply(read, "ok", snapshot="late data"),
        })
        with pytest.raises(MobileError):
            pending.result(timeout=4)
        assert stream.post(client.encode({"type": "ping", "seq": 1})).status_code in (400, 404)
        with pytest.raises(EOFError):
            client.receive()
        state.client.portal.call(asyncio.wait_for, connection.closed.wait(), 4)
        assert connection.id not in state.service._connections


@pytest.mark.parametrize(("outcome", "error_code"), [
    (None, None),
    ((403, "access_denied"), "invalid_link"),
    ((503, "authorization_unavailable"), "authorization_unavailable"),
], ids=["allowed", "denied", "unavailable"])
def test_snapshot_refreshes_stale_authority_before_request_and_delivery(account_socket, outcome, error_code):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        admission = connection.admission

        def expire_grant():
            current = connection.admission
            stale_at = time.monotonic() - browser_channel.ACCOUNT_OPERATION_MAX_AGE - 1
            connection.admission = replace(current, account=replace(current.account, checked_at=stale_at))

        async def call_snapshot():
            return await _snapshot_call(state, caller, hold_id)

        state.client.portal.call(expire_grant)
        pending = state.client.portal.start_task_soon(call_snapshot)
        read = client.receive()
        assert state.authorization_reads == 3
        assert connection.admission.account is not admission.account
        state.client.portal.call(expire_grant)
        state.outcome = outcome
        client.send(_snapshot_reply(read, "ok", snapshot="fixture snapshot"))
        if error_code is None:
            assert pending.result(timeout=4)["snapshot"] == "fixture snapshot"
        else:
            with pytest.raises(MobileError, match=error_code):
                pending.result(timeout=4)
        assert state.authorization_reads == 4
        assert connection.snapshot is None


def test_snapshot_delivery_refresh_obeys_the_snapshot_deadline(account_socket, monkeypatch):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        monkeypatch.setattr(browser_channel, "SNAPSHOT_TIMEOUT", 2.0)
        state.refresh_gate = threading.Event()
        try:
            pending = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
            read = client.receive()
            admission = connection.admission
            stale = replace(admission.account, checked_at=time.monotonic() - browser_channel.ACCOUNT_OPERATION_MAX_AGE - 1)
            state.client.portal.call(setattr, connection, "admission", replace(admission, account=stale))
            client.send(_snapshot_reply(read, "ok", snapshot="fixture snapshot"))
            assert state.refresh_started.wait(3)
            with pytest.raises(MobileError, match="operation_timeout"):
                pending.result(timeout=3)
            assert connection.snapshot is None
        finally:
            state.refresh_gate.set()


@pytest.mark.parametrize("end", ["take-back", "turn-finish", "disconnect", "wait", "timeout"])
def test_snapshot_pending_read_ends_with_its_hold_or_deadline(account_socket, monkeypatch, end):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        if end == "timeout":
            monkeypatch.setattr(browser_channel, "SNAPSHOT_TIMEOUT", 0.25)

        async def call_snapshot():
            return await _snapshot_call(state, caller, hold_id)

        pending = state.client.portal.start_task_soon(call_snapshot)
        read = client.receive()
        if end == "take-back":
            client.send({"type": "hold.take_back", "hold_id": hold_id, "reason": "taken_back"})
            grant = browser_channel._read_grant(hold_id=hold_id)
            assert client.receive() == _ended_frame(grant, "taken_back")
        elif end == "turn-finish":
            state.client.portal.call(state.service.finish_turn, caller)
        elif end == "disconnect":
            state.client.portal.call(stream.disconnected.set)
        elif end == "wait":
            state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        code = {"wait": "user_turn", "timeout": "operation_timeout", "disconnect": "connection_interrupted"}.get(
            end, "hold_inactive",
        )
        with pytest.raises(MobileError, match=code):
            pending.result(timeout=4)
        assert connection.snapshot is None
        if end == "timeout":
            monkeypatch.setattr(browser_channel, "SNAPSHOT_TIMEOUT", 10.0)
            current = state.client.portal.start_task_soon(call_snapshot)
            new_read = client.receive()
            client.send(_snapshot_reply(read, "ok", snapshot="late"))
            client.send(_snapshot_reply(new_read, "ok", snapshot="current"))
            assert current.result(timeout=4)["snapshot"] == "current"
        if end == "take-back":
            with pytest.raises(MobileError, match="hold_inactive"):
                state.client.portal.call(call_snapshot)
    if end == "disconnect":
        monkeypatch.setattr(browser_channel, "SNAPSHOT_RECONNECT_WAIT", 0.01)
        with _connect_http(state) as stream:
            client = _NoiseClient(stream, state.key)
            client.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
            assert client.receive() == {"type": "ready"}
            with pytest.raises(MobileError, match="browser_offline"):
                state.client.portal.call(call_snapshot)
            assert _recover(client, hold_id=hold_id)["code"] == "attached"


@pytest.mark.parametrize("paired_config", ["personal"], indirect=True)
@pytest.mark.parametrize("platform", ["avibe", "slack"], ids=["local", "im"])
def test_local_handover_cannot_target_another_accounts_browser_on_personal_instance(account_socket, platform):
    state = account_socket
    caller = _account_caller(state)
    local_caller = replace(caller, is_remote=False, resource_user_context=None, platform=platform)
    with settings_writer() as db:
        _create_session(db, caller.session_id)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        with pytest.raises(MobileError, match="account_changed"):
            _request_handover(state, local_caller)
        with settings_writer() as db:
            assert db.scalar(select(func.count()).select_from(browser_handover.requests)) == 0
        created = _request_handover(state, caller)
        assert client.receive()["request_id"] == created["request_id"]


@pytest.mark.parametrize("can_read", [True, False], ids=["readable", "private"])
def test_organization_handover_matches_running_account_and_projects_only_readable_title(
    account_socket, tmp_project_folder, can_read,
):
    state = account_socket
    state.instance_role = "viewer"
    caller = _account_caller(state)
    accept_instance_account(state.claims["instance_id"], caller.resource_user_context["sub"], "viewer",
                            kind="organization")
    title = "Synthetic browser chat"
    with settings_writer() as db:
        # An unscoped session on an organization instance is owner-only.
        scope_id = projects_service.create_project(db, str(tmp_project_folder))["scope_id"] if can_read else None
        _create_session(db, caller.session_id, title=title, scope_id=scope_id)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        connection, = state.service._by_device.values()
        authority = connection.admission.account.authority
        assert authority.is_active_organization_member
        with settings_writer() as db:
            if can_read:
                assert workbench_sessions_service.get_active_session(
                    db, caller.session_id, authorization_context=authority,
                )["title"] == title
            else:
                with pytest.raises(LookupError):
                    workbench_sessions_service.get_active_session(db, caller.session_id, authorization_context=authority)
        for wrong_identity in ({"sub": "other-account"}, {"vibe_instance_id": "other-instance"}):
            with pytest.raises(MobileError, match="account_changed"):
                _request_handover(state, replace(
                    caller, resource_user_context={**caller.resource_user_context, **wrong_identity},
                ))
        created = _request_handover(state, caller)
        offer = client.receive()
        assert offer["request_id"] == created["request_id"]
        assert ("chat_title" in offer, offer.get("chat_title")) == (can_read, title if can_read else None)
        with settings_writer() as db:
            row = browser_handover.read(db, created["request_id"])
            assert row["chat_title"] == (title if can_read else None)
        assert _click_offer(client, offer)["code"] == "accepted"


@pytest.mark.parametrize("termination", ["disconnect", "silence"])
def test_v2_downlink_loss_keeps_the_hold_and_link(account_socket, monkeypatch, termination):
    state = account_socket
    if termination == "silence":
        monkeypatch.setattr(account_channel, "_SILENCE_TIMEOUT", 1)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        hold_id = _take_hold(state, client)
        client.send({"type": "ping", "seq": 1})
        assert client.receive() == {"type": "pong", "seq": 1}
        if termination == "silence":
            # The authenticated POST succeeds. A stale sequence cannot keep the hold.
            client.send({"type": "ping", "seq": 1})
            assert client.receive() == {"type": "error", "code": "invalid_frame"}
            with pytest.raises(EOFError):
                client.receive()
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None

    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        assert _recover(client, hold_id=hold_id)["code"] == "attached"


def test_definitive_authority_denial_ends_a_live_hold(account_socket, monkeypatch):
    state = account_socket
    state.refresh_gate = threading.Event()
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        try:
            assert client.receive() == {"type": "ready"}
            hold_id = _take_hold(state, client)
            state.outcome = (403, "access_denied")
            connection, = state.service._by_device.values()
            _advance_account_clock(monkeypatch, 15)
            state.client.portal.call(connection.account_changed.set)
        finally:
            state.refresh_gate.set()
        assert client.receive() == {"type": "error", "code": "invalid_link"}
        with pytest.raises(EOFError):
            client.receive()
        assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "device_removed"
        with settings_writer() as db:
            revoked_at = db.execute(select(registry.links.c.revoked_at)).scalar_one()
            assert revoked_at is not None
    monkeypatch.setattr(browser_channel, "time", time)
    state.outcome = None
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "error", "code": "credential_retired"}


def _accept_reply(caller, turn_id, *, source="user"):
    identity_context = caller.resource_user_context
    with settings_writer() as db:
        reply = message_deliveries.enqueue_queued(
            db, scope_id=None, session_id=caller.session_id, text="Please continue",
            author_id=f"remote:{identity_context['sub']}" if identity_context else "local",
            source=source,
            metadata={"resource_user_context": identity_context} if identity_context else {},
        )
        message_deliveries.insert_turn(
            db, turn_id=turn_id, session_id=caller.session_id, initial_delivery_id=reply["id"],
            state="active", backend="fixture",
        )
        attempt_id = message_deliveries.new_attempt_id()
        message_deliveries.cas_delivery(
            db, reply["id"], expected_version=reply["version"], expected_states=("queued",),
            values={
                "state": "pending_steer", "current_target_turn_id": turn_id,
                "current_attempt_id": attempt_id, "current_attempt_kind": "steer",
            },
        )
        accepted = message_deliveries.materialize_acceptance(
            db, delivery_id=reply["id"], expected_attempt_id=attempt_id, turn_id=turn_id,
            evidence={"kind": "fixture"},
        )
        assert accepted["state"] == "accepted"
        return accepted["id"]


def test_accepted_offline_receipt_moves_custody_without_the_live_switch(account_socket, monkeypatch):
    from core import device_channel_release as release

    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        assert peer.receive() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
    with monkeypatch.context() as unavailable:
        unavailable.setattr(release, "browser_account_channel_available", lambda **kwargs: False)
        unavailable.setattr(release, "browser_account_channel_enabled", lambda: False)
        _accept_reply(caller, "next-exact-accepted-turn")
    updated = browser_channel._read_grant(hold_id=hold_id)
    assert updated["owner_turn_id"] == "next-exact-accepted-turn"
    assert updated["wait_started_at"] is None and updated["ended_reason"] is None


def _production_decision_for_ipc(monkeypatch, state):
    from vibe import browser_channel_setting as setting

    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    generation = setting.save_choice(True, owner).transition.id
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
    device_channel_release.configure_browser_channel_at_startup()
    # Install the real production stamp at the private ASGI boundary as a
    # fresh Controller would. The fixture keeps its manager and synthetic peer.
    _replace_ipc_lifetime(monkeypatch, state)
    return owner, generation


def _replace_ipc_lifetime(monkeypatch, state):
    from core.browser_channel_runtime import AccountOutput

    lifetime = device_channel_release.start_browser_controller()
    monkeypatch.setattr(state.service, "generation", lifetime)
    middleware, = [item for item in state.private.user_middleware if item.cls is AccountOutput]
    monkeypatch.setitem(middleware.kwargs, "generation", lifetime)
    monkeypatch.setattr(state.private, "middleware_stack", None)
    return lifetime


def test_snapshot_body_is_fenced_when_owner_closes_after_headers(saved_socket, monkeypatch):
    from vibe import browser_channel_setting as setting

    state = saved_socket
    caller = replace(_account_caller(state), run_id="fixture-snapshot-run")
    _start_snapshot_turn(state, caller)
    payload = {"snapshot": "synthetic browser result that may not leave after closing"}
    # Replace only the browser round trip. The real private route still
    # constructs its JSONResponse and hands it to the production ASGI fence.
    async def browser_round_trip(requester, hold_id):
        assert requester.turn_id == caller.turn_id and hold_id == "fixture-hold"
        return payload

    monkeypatch.setattr(state.service, "snapshot", browser_round_trip)
    owner, _ = _production_decision_for_ipc(monkeypatch, state)
    body = json.dumps({"verb": "snapshot", "target": "fixture-hold", "caller_env": caller.to_env()}).encode()
    started, release_body = asyncio.Event(), asyncio.Event()
    sent = []

    async def request(pause):
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)
            if pause and message["type"] == "http.response.start":
                started.set()
                await release_body.wait()

        await state.private({
            "type": "http", "asgi": {"version": "3.0"}, "method": "POST", "scheme": "http",
            "path": "/internal/browser-channel/agent", "query_string": b"", "headers": [],
            "client": ("127.0.0.1", 55123), "server": ("127.0.0.1", 80),
        }, receive, send)

    state.client.portal.call(request, False)
    assert sent[0]["status"] == 200 and json.loads(sent[1]["body"]) == payload
    sent.clear()
    call = state.client.portal.start_task_soon(request, True)
    try:
        state.client.portal.call(asyncio.wait_for, started.wait(), 3)
        assert sent[0]["status"] == 200 and len(sent) == 1
        closed = setting.save_choice(False, owner, expected_decision=setting.read_settings().transition.id).transition
        assert closed.phase == "off"
    finally:
        state.client.portal.call(release_body.set)
    call.result(timeout=5)
    assert sent[1:] == [{"type": "http.response.body", "body": b"", "more_body": False}]


@pytest.mark.parametrize("change_decision", [False, True])
def test_replacement_fences_late_account_ticket_writer_after_waiter_cancellation(saved_socket, monkeypatch, change_decision):
    from core.browser_credential_ipc import seal_credential
    from vibe import browser_channel_setting as setting

    state = saved_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _, hold_id = _activate_snapshot_hold(state, peer)
    browser_link = browser_channel._read_grant(hold_id=hold_id)["link_epoch"]
    registration = identity.load_registered_browser_identity()
    owner, generation = _production_decision_for_ipc(monkeypatch, state)
    old_lifetime = state.service.generation
    pending, release_auth, returned = threading.Event(), threading.Event(), threading.Event()
    authority = remote_access._device_json_request

    def late_denial(*args, **kwargs):
        if not pending.is_set():
            pending.set()
            assert release_auth.wait(8)
            raise remote_access.BackendRequestError(403, {"error": "access_denied"})
        return authority(*args, **kwargs)

    async def post(operation, data):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(state.private), base_url="http://controller") as client:
            return await client.post("/internal/browser-channel/" + operation, json=data,
                                     headers=internal_client._browser_generation_headers({}, old_lifetime))

    revoke = browser_account_channel.revoke_browser_link

    def observe_revocation(*args, **kwargs):
        try:
            return revoke(*args, **kwargs)
        finally:
            returned.set()

    monkeypatch.setattr(browser_account_channel, "revoke_browser_link", observe_revocation)
    recipient = state.client.portal.call(post, "account-recipient", {}).json()["recipient"]
    with monkeypatch.context() as fault:
        fault.setattr(remote_access, "_device_json_request", late_denial)
        admission = state.client.portal.start_task_soon(post, "account-ticket", {
            "binding_id": registration.binding_id, "receipt_id": registration.receipt_id,
            "key_version": registration.key_version, "recipient": recipient,
            "sealed_credential": seal_credential(recipient, credential),
        })
        try:
            assert pending.wait(3)
            admission.cancel()
            if change_decision:
                assert setting.save_choice(False, owner, expected_decision=generation).closed
                assert setting.save_choice(True, owner).transition.id != generation
                device_channel_release.configure_browser_channel_at_startup()
            newer = _replace_ipc_lifetime(monkeypatch, state)
            assert newer.number > old_lifetime.number and not returned.is_set()
            assert state.client.portal.call(post, "account-recipient", {}).status_code == 503
        finally:
            release_auth.set()
        assert returned.wait(5)
    assert remote_access._device_json_request is authority
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        if not change_decision:
            assert _recover(peer, hold_id=hold_id)["code"] == "attached"
            assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
            return
        caller = _account_caller(state)
        _start_snapshot_turn(state, caller)
        offer = _request_handover(state, caller)
        frame = peer.receive()
        assert frame["request_id"] == offer["request_id"]
        fresh = _click_offer(peer, frame)["hold_id"]
        assert fresh != hold_id and browser_channel._read_grant(hold_id=fresh)["link_epoch"] == browser_link


def test_replacement_expires_orphan_offer_without_touching_its_successor(saved_socket, monkeypatch):
    from storage import browser_handover

    state = saved_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _link(peer, state, credential)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        connection, = state.service._by_device.values()
        admission = connection.admission

    _production_decision_for_ipc(monkeypatch, state)
    old_lifetime = state.service.generation
    portal = state.client.portal
    caller = _account_caller(state)
    with settings_writer() as db:
        _create_session(db, caller.session_id)
    old_ticket = portal.call(state.service.issue_admission_ticket, admission)
    old = portal.call(state.service.attach, old_ticket)
    prior = portal.call(state.service.create, caller, admission.link.device_id)["request_id"]
    assert portal.call(state.service.status, caller, prior)["code"] == "pending"

    # No detach on the old connection: simulate a crash after offering it.
    current_lifetime = device_channel_release.start_browser_controller()
    assert current_lifetime.id == old_lifetime.id and current_lifetime.number > old_lifetime.number
    current = portal.call(partial(browser_channel.BrowserChannel, state.manager.browser_receiving_turn_live,
                                  generation=current_lifetime))
    assert portal.call(current.status, caller, prior)["code"] == "request_expired"
    with pytest.raises(MobileError, match="request_expired"):
        portal.call(current.cancel, caller, prior)
    assert browser_channel._read_request(prior)["state"] == "pending"

    ticket = portal.call(current.issue_admission_ticket, admission)
    fresh = portal.call(current.attach, ticket)
    successor = portal.call(current.create, caller, admission.link.device_id)["request_id"]
    row = browser_channel._read_request(successor)
    assert row["state"] == "pending" and row["connection_id"] == fresh.id
    assert browser_channel._read_request(prior)["connection_id"] == old.id
    with settings_writer() as db:
        db.execute(browser_handover.requests.update().where(browser_handover.requests.c.id == prior).values(expires_at=1))
    from storage.db import get_cached_sqlite_engine

    browser_handover.prune_expired(get_cached_sqlite_engine(), int(time.time()))
    assert browser_channel._read_request(prior) is None
    assert browser_channel._read_request(successor) == row
    portal.call(state.service.detach, old)
    assert browser_channel._read_request(successor) == row


def test_outer_ui_can_deliver_one_admitted_frame_but_close_fences_next_operation(saved_socket, monkeypatch):
    from vibe import browser_channel_setting as setting

    state = saved_socket
    owner, generation = _production_decision_for_ipc(monkeypatch, state)
    admitted, deliver = asyncio.Event(), asyncio.Event()

    async def trap_first_body(message):
        if message["type"] == "http.response.body" and message.get("body") and not admitted.is_set():
            admitted.set()
            await deliver.wait()

    with _connect_http(state) as old:
        peer = _NoiseClient(old, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        predecessor, = state.service._by_device.values()
        detach = state.service.detach
        cleanup_waiting, release_cleanup, cleanup_done = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def delayed_detach(connection):
            if connection is predecessor:
                cleanup_waiting.set()
                await release_cleanup.wait()
            await detach(connection)
            if connection is predecessor:
                cleanup_done.set()

        monkeypatch.setattr(state.service, "detach", delayed_detach)
        old.before_send = trap_first_body
        in_flight = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        try:
            try:
                state.client.portal.call(asyncio.wait_for, admitted.wait(), 4)
                assert not in_flight.done()
                closed = setting.save_choice(False, owner, expected_decision=setting.read_settings().transition.id).transition
                assert closed.phase == "off" and not setting.read_choice().enabled
                assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "access_disabled"
                with pytest.raises(MobileError, match="authorization_unavailable"):
                    state.client.portal.call(_snapshot_call, state, caller, hold_id)
                assert old.post(peer.encode({"type": "ping", "seq": 1})).status_code == 404
            finally:
                state.client.portal.call(deliver.set)
            assert peer.receive()["type"] == "browser.read"
            state.client.portal.call(old.disconnected.set)
            state.client.portal.call(asyncio.wait_for, cleanup_waiting.wait(), 4)
            reopened = setting.save_choice(True, owner).transition
            assert reopened.id != generation and not device_channel_release.browser_account_channel_available(generation=device_channel_release.browser_account_loaded_generation())
            device_channel_release.configure_browser_channel_at_startup()
            _replace_ipc_lifetime(monkeypatch, state)
            with _connect_http(state) as new:
                fresh = _NoiseClient(new, state.key)
                fresh.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
                assert fresh.receive() == {"type": "ready"}
                offer = _request_handover(state, caller)
                offered = fresh.receive()
                assert offered["request_id"] == offer["request_id"]
                renewed = _click_offer(fresh, offered)["hold_id"]
                assert renewed != hold_id and not cleanup_done.is_set()
                with pytest.raises(setting.DecisionChanged):
                    setting.save_choice(False, owner, expected_decision=generation)
                assert browser_channel._read_grant(hold_id=renewed)["ended_reason"] is None
                state.client.portal.call(release_cleanup.set)
                state.client.portal.call(asyncio.wait_for, cleanup_done.wait(), 4)
                assert _recover(fresh, hold_id=renewed)["code"] == "attached"
        finally:
            state.client.portal.call(release_cleanup.set)
        with pytest.raises(MobileError):
            in_flight.result(timeout=5)


@pytest.mark.parametrize("terminal", ["completed", "canceled"])
def test_reply_proof_returns_after_receiving_turn_already_ended(account_socket, monkeypatch, terminal):
    from storage import browser_handover_receipts as receipts

    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        assert peer.receive()["type"] == "hold.waiting_for_user"
    receiving, later = "accepted-while-proof-missing", "later-turn-must-not-get-custody"
    with monkeypatch.context() as missing:
        missing.setattr(receipts, "_owner_subject", lambda *args: None)
        original = _accept_reply(caller, receiving)
        with settings_writer() as db:
            assert message_deliveries.terminalize_turn(
                db, receiving, outcome=terminal, settled_by="stopped" if terminal == "canceled" else None,
                evidence_kind="native_terminal",
            )["changed"]
        assert browser_channel._read_grant(hold_id=hold_id)["wait_started_at"] is not None
    _accept_reply(caller, later)
    receipts.reconcile(later)
    grant = browser_channel._read_grant(hold_id=hold_id)
    assert grant["ended_reason"] == "round_finished" and grant["owner_turn_id"] != later
    with settings_writer() as db:
        assert message_deliveries.get_delivery(db, original)["turn_id"] == receiving



def _advance_account_clock(monkeypatch, offset):
    now = time.monotonic() + offset
    monkeypatch.setattr(browser_channel, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))


def _expire_account_check(monkeypatch, connection):
    checked_at = connection.admission.account.checked_at
    max_age = browser_channel.ACCOUNT_ACTIVE_MAX_AGE
    expired_at = checked_at + max_age
    # Crossing a power of two can round the sum down, leaving the observed age just below max_age.
    if expired_at - checked_at < max_age:
        expired_at = math.nextafter(expired_at, math.inf)
    monkeypatch.setattr(browser_account_channel, "account_checked_at", lambda: expired_at)


@pytest.mark.parametrize("action", ["park", "resume", "resume-writer-timeout"])
def test_committed_hold_is_projected_after_fresh_account_check(account_socket, monkeypatch, action):
    state = account_socket
    state.refresh_gate = threading.Event()
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        if action != "park":
            state.client.portal.call(state.service.wait_for_user, caller, hold_id)
            assert client.receive() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
            next_turn = replace(caller, turn_id="projection-receiving-turn")
            state.client.portal.call(_start_snapshot_turn, state, next_turn)
            accepted = _accept_reply(caller, next_turn.turn_id)

        refresh = state.client.portal.start_task_soon(
            state.service._refresh_account, connection, connection.admission.account,
        )
        try:
            assert state.refresh_started.wait(2)
            with monkeypatch.context() as expired:
                _expire_account_check(expired, connection)
                if action == "park":
                    state.client.portal.call(state.service.wait_for_user, caller, hold_id)
                else:
                    if action == "resume-writer-timeout":
                        # Delivery acceptance has already moved custody.
                        def writer_unavailable(*args, **kwargs):
                            raise registry.ChannelRegistryUnavailable

                        expired.setattr(browser_channel, "_resume_grants", writer_unavailable)
                    state.client.portal.call(partial(
                        state.service.resume_reply, caller.session_id, next_turn.turn_id,
                        role="steer", delivery_ids=(accepted,),
                    ))
                row = browser_channel._read_grant(hold_id=hold_id)
                assert (row["wait_started_at"] is not None) == (action == "park")
                if action != "park":
                    assert row["owner_turn_id"] == next_turn.turn_id
                with pytest.raises(asyncio.TimeoutError):
                    client.receive(timeout=0.05)
        finally:
            state.refresh_gate.set()
        refresh.result(timeout=3)
        assert client.receive(timeout=1) == {
            "type": "hold.waiting_for_user" if action == "park" else "hold.resumed",
            "hold_id": hold_id,
        }


@pytest.mark.parametrize("kind", ["park", "proof-reply"])
def test_hold_projection_replays_after_controller_stream_temporarily_refuses_it(account_socket, monkeypatch, kind):
    state = account_socket
    queued = threading.Event()
    refused = threading.Event()
    available = device_channel_release.browser_account_channel_available
    send = state.service._send

    def observe(connection, frame):
        send(connection, frame)
        frame_type = "hold.waiting_for_user" if kind == "park" else "hold.recovery"
        if frame["type"] == frame_type:
            queued.set()

    def temporary_unavailability(*args, **kwargs):
        if queued.is_set() and not refused.is_set():
            refused.set()
            return False
        return available(*args, **kwargs)

    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        monkeypatch.setattr(state.service, "_send", observe)
        stream_gates = SimpleNamespace(**vars(device_channel_release))
        stream_gates.browser_account_channel_available = temporary_unavailability
        monkeypatch.setattr(browser_channel_ipc, "device_channel_release", stream_gates)
        if kind == "park":
            state.client.portal.call(state.service.wait_for_user, caller, hold_id)
            assert browser_channel._read_grant(hold_id=hold_id)["wait_started_at"] is not None
            expected = {"type": "hold.waiting_for_user", "hold_id": hold_id}
        else:
            client.send({"type": "hold.recover", "state": "present", "hold_id": hold_id, "consent_nonce": _RECOVERY_NONCE})
            expected = {"type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False}
        assert refused.wait(2)
        with pytest.raises(asyncio.TimeoutError):
            client.receive(timeout=0.05)
        state.client.portal.call(state.service._refresh_account, connection, connection.admission.account)
        assert client.receive(timeout=1) == expected


def test_park_retry_does_not_repeat_a_revision_replayed_to_the_stream(account_socket, monkeypatch):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        with monkeypatch.context() as expired:
            _expire_account_check(expired, connection)
            state.client.portal.call(state.service.wait_for_user, caller, hold_id)
            with pytest.raises(asyncio.TimeoutError):
                client.receive(timeout=0.05)
        state.client.portal.call(state.service._refresh_account, connection, connection.admission.account)
        assert client.receive() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
        parked = browser_channel._read_grant(hold_id=hold_id)
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        assert browser_channel._read_grant(hold_id=hold_id) == parked
        with pytest.raises(asyncio.TimeoutError):
            client.receive(timeout=0.1)


@pytest.mark.parametrize("case", [
    "deferred-attachment", "deferred-proof", "same-stream-withdrawal", "unavailable", "ends-while-parked",
], ids=["A-attachment", "B-proof", "C-withdrawal", "D-deadline", "E-turn-ended"])
def test_snapshot_read_follows_released_attachment(account_socket, monkeypatch, case):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
        owner = (caller.session_id, caller.turn_id)
        if case == "same-stream-withdrawal":
            # A fresh proof on this same stream withdraws its previous attachment.
            # There is no injected failure in this case.
            state.client.portal.call(state.live_turns.discard, owner)
            _assert_pending_recovery(peer, hold_id)
            state.client.portal.call(state.live_turns.add, owner)
            call = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
            _assert_attached_then_snapshot(peer, hold_id, call)
            return

    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        refused = threading.Event()
        read_checked = threading.Event()
        read_custody = browser_channel._read_custody_projection
        snapshot_frame = state.service.snapshot_frame

        def custody_reader(*args, **kwargs):
            if not refused.is_set() or case == "unavailable":
                refused.set()
                raise registry.ChannelRegistryUnavailable
            return read_custody(*args, **kwargs)

        async def track_read(*args, **kwargs):
            result = await snapshot_frame(*args, **kwargs)
            read_checked.set()
            return result

        if case == "deferred-proof":
            monkeypatch.setattr(browser_channel, "_read_custody_projection", custody_reader)
            peer.send({"type": "hold.recover", "state": "present", "hold_id": hold_id, "consent_nonce": _RECOVERY_NONCE})
            assert refused.wait(3)
        else:
            state.client.portal.call(state.live_turns.discard, owner)
            _assert_pending_recovery(peer, hold_id)
            state.client.portal.call(state.live_turns.add, owner)
            monkeypatch.setattr(browser_channel, "_read_custody_projection", custody_reader)
        if case == "unavailable":
            monkeypatch.setattr(browser_channel, "SNAPSHOT_TIMEOUT", 3)
        if case == "ends-while-parked":
            monkeypatch.setattr(state.service, "snapshot_frame", track_read)
        call = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        if case == "unavailable":
            assert refused.wait(3)
            with pytest.raises(asyncio.TimeoutError):
                peer.receive(timeout=3.5)
            with pytest.raises(MobileError, match="operation_timeout"):
                call.result(timeout=2)
        elif case == "ends-while-parked":
            assert refused.wait(3)
            assert read_checked.wait(3)
            state.client.portal.call(state.live_turns.discard, owner)
            assert peer.receive(timeout=5) == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
            with pytest.raises(MobileError, match="connection_interrupted"):
                call.result(timeout=2)
            with pytest.raises(asyncio.TimeoutError):
                peer.receive(timeout=0.1)
        else:
            _assert_attached_then_snapshot(peer, hold_id, call)
            assert refused.is_set()
            if case == "deferred-proof":
                with pytest.raises(asyncio.TimeoutError):
                    peer.receive(timeout=browser_channel.ACCOUNT_RETRY_DELAY + 0.5)


def _assert_pending_recovery(peer, hold_id):
    assert _recover(peer, hold_id=hold_id) == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}


def _assert_attached_then_snapshot(peer, hold_id, call):
    assert peer.receive(timeout=5) == {
        "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False,
    }
    read = peer.receive(timeout=3)
    assert read["type"] == "browser.read" and read["hold_id"] == hold_id
    peer.send(_snapshot_reply(read, "ok", snapshot="Fixture snapshot after attachment"))
    assert call.result(timeout=5)["snapshot"] == "Fixture snapshot after attachment"


def test_snapshot_read_follows_released_resume(account_socket, monkeypatch):
    """Probe F: the previous attachment is still waiting on this protected stream."""
    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        assert peer.receive() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
        successor = replace(caller, turn_id="snapshot-successor")
        state.client.portal.call(_start_snapshot_turn, state, successor)
        accepted = _accept_reply(caller, successor.turn_id)
        read_custody = browser_channel._read_custody_projection
        refused = threading.Event()

        def refuse_resume_once(*args, **kwargs):
            if not refused.is_set():
                refused.set()
                raise registry.ChannelRegistryUnavailable
            return read_custody(*args, **kwargs)

        monkeypatch.setattr(browser_channel, "_read_custody_projection", refuse_resume_once)
        state.client.portal.call(partial(
            state.service.resume_reply, caller.session_id, successor.turn_id, role="steer", delivery_ids=(accepted,),
        ))
        assert refused.wait(3)
        row = browser_channel._read_grant(hold_id=hold_id)
        assert row["owner_turn_id"] == successor.turn_id and row["wait_started_at"] is None
        call = state.client.portal.start_task_soon(_snapshot_call, state, successor, hold_id)
        with pytest.raises(asyncio.TimeoutError):
            peer.receive(timeout=0.1)
        assert peer.receive(timeout=5) == {"type": "hold.resumed", "hold_id": hold_id}
        read = peer.receive(timeout=3)
        assert read["type"] == "browser.read" and read["hold_id"] == hold_id
        peer.send(_snapshot_reply(read, "ok", snapshot="Fixture snapshot after resume"))
        assert call.result(timeout=5)["snapshot"] == "Fixture snapshot after resume"
        with pytest.raises(asyncio.TimeoutError):
            peer.receive(timeout=browser_channel.ACCOUNT_RETRY_DELAY + 0.5)


def test_watch_registration_preserves_readable_attachment(account_socket):
    """Probe G: a continuation changes the grant revision, not the browser's state."""
    from storage.models import run_definitions

    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
        portal = state.client.portal
        call = portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        read = peer.receive(timeout=3)
        assert read["type"] == "browser.read"
        before = browser_channel._read_grant(hold_id=hold_id)
        armed = "2026-12-17T00:00:00+00:00"
        with settings_writer() as db:
            db.execute(run_definitions.insert().values(
                id="read-watch", definition_type="watch", enabled=True, session_policy="existing",
                session_id=caller.session_id, created_at=armed, updated_at=armed, last_started_at=armed,
                metadata_json=json.dumps({"resource_user_context": caller.resource_user_context}),
            ))
        portal.call(state.service.register_continuation, caller, hold_id, "read-watch")
        assert browser_channel._read_grant(hold_id=hold_id)["revision"] > before["revision"]
        peer.send(_snapshot_reply(read, "ok", snapshot="Before watch"))
        assert call.result(timeout=5)["snapshot"] == "Before watch"
        call = portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        second = peer.receive(timeout=5)
        assert second["type"] == "browser.read" and second["operation_id"] != read["operation_id"]
        peer.send(_snapshot_reply(second, "ok", snapshot="After watch"))
        assert call.result(timeout=5)["snapshot"] == "After watch"


def test_queued_withdrawal_spares_later_snapshot(account_socket, monkeypatch):
    """Probe H: delay the stream until a new proof and read follow the old pending."""
    state = account_socket
    _no_background_tick(monkeypatch)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
        portal = state.client.portal
        owner = (caller.session_id, caller.turn_id)
        connection, = state.service._by_device.values()
        blocked = threading.Event()
        withdrawn = threading.Event()
        restored = threading.Event()
        admitted = threading.Event()
        release = portal.call(asyncio.Event)
        send = state.service._send
        get = connection.frames.get

        async def delayed_get():
            blocked.set()
            await release.wait()
            return await get()

        def track_send(conn, frame):
            send(conn, frame)
            if frame.get("code") == "pending":
                withdrawn.set()
            if frame.get("code") == "attached":
                restored.set()
            if frame["type"] == "browser.read":
                admitted.set()

        monkeypatch.setattr(connection.frames, "get", delayed_get)
        # Drain the already outstanding get before holding the next dequeue.
        portal.call(state.live_turns.discard, owner)
        _assert_pending_recovery(peer, hold_id)
        assert blocked.wait(3)
        monkeypatch.setattr(state.service, "_send", track_send)
        try:
            peer.send({"type": "hold.recover", "state": "present", "hold_id": hold_id, "consent_nonce": _RECOVERY_NONCE})
            assert withdrawn.wait(3)
            portal.call(state.live_turns.add, owner)
            peer.send({"type": "hold.recover", "state": "present", "hold_id": hold_id, "consent_nonce": _RECOVERY_NONCE})
            assert restored.wait(3)
            call = portal.start_task_soon(_snapshot_call, state, caller, hold_id)
            assert admitted.wait(3)
        finally:
            portal.call(release.set)
        assert peer.receive(timeout=3) == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
        _assert_attached_then_snapshot(peer, hold_id, call)


@pytest.mark.parametrize("refresh_in_flight", [False, True], ids=["H2-no-proof", "I-refresh-writer"])
def test_queued_withdrawal_reprojects_without_another_proof(account_socket, monkeypatch, refresh_in_flight):
    """Probe H2: the new read outlives withdrawal without a second proof."""
    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
        portal = state.client.portal
        owner = (caller.session_id, caller.turn_id)
        connection, = state.service._by_device.values()
        blocked = threading.Event()
        withdrawn = threading.Event()
        admitted = threading.Event()
        operations = []
        release = portal.call(asyncio.Event)
        send = state.service._send
        get = connection.frames.get

        async def delayed_get():
            blocked.set()
            await release.wait()
            return await get()

        def track_send(conn, frame):
            send(conn, frame)
            if frame.get("code") == "pending":
                withdrawn.set()
            if frame["type"] == "browser.read":
                operations.append(frame["operation_id"])
                admitted.set()

        monkeypatch.setattr(connection.frames, "get", delayed_get)
        # Drain the already outstanding get before holding the next dequeue.
        warmup = portal.start_task_soon(_snapshot_call, state, caller, hold_id)
        first = peer.receive(timeout=3)
        assert first["type"] == "browser.read"
        peer.send(_snapshot_reply(first, "ok", snapshot="Before withdrawal"))
        assert warmup.result(timeout=5)["snapshot"] == "Before withdrawal"
        assert blocked.wait(3)
        monkeypatch.setattr(state.service, "_send", track_send)
        portal.call(state.live_turns.discard, owner)
        try:
            peer.send({"type": "hold.recover", "state": "present", "hold_id": hold_id, "consent_nonce": _RECOVERY_NONCE})
            assert withdrawn.wait(3)
            portal.call(state.live_turns.add, owner)
            call = portal.start_task_soon(_snapshot_call, state, caller, hold_id)
            assert admitted.wait(3)
            if refresh_in_flight:
                _park_during_refresh_writer(state, connection, release, monkeypatch)
        finally:
            portal.call(release.set)
        assert peer.receive(timeout=3) == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
        _assert_attached_then_snapshot(peer, hold_id, call)
        assert len(operations) == 2 and operations[0] == operations[1]
        with pytest.raises(asyncio.TimeoutError):
            peer.receive(timeout=0.2)


def _park_during_refresh_writer(state, connection, release, monkeypatch):
    """Probe I: a normal refresh has selected no hold when its SQLite writer blocks."""
    portal = state.client.portal
    writing = threading.Event()
    parked = threading.Event()
    snapshot_frame = state.service.snapshot_frame

    def observe_writer(conn, cursor, statement, parameters, context, executemany):
        if statement == "BEGIN IMMEDIATE":
            writing.set()

    async def observe_read(*args):
        frame = await snapshot_frame(*args)
        assert frame is None
        parked.set()
        return frame

    with settings_writer() as db:
        # Observe the second transaction only after this one owns the writer.
        event.listen(db.engine, "before_cursor_execute", observe_writer)
        try:
            refresh = portal.start_task_soon(state.service._refresh_account, connection, connection.admission.account)
            assert writing.wait(3)
            monkeypatch.setattr(state.service, "snapshot_frame", observe_read)
            portal.call(release.set)
            assert parked.wait(3)
        finally:
            event.remove(db.engine, "before_cursor_execute", observe_writer)
    refresh.result(timeout=5)
    monkeypatch.setattr(state.service, "snapshot_frame", snapshot_frame)


def test_offer_survives_sqlite_writer_timeout_before_stream_delivery(account_socket, monkeypatch):
    state = account_socket
    start_delivery = threading.Event()
    writer_timed_out = threading.Event()
    entered_delivery = threading.Event()
    offer_frame = browser_channel._offer_frame

    def deliver(*args, **kwargs):
        if not entered_delivery.is_set():
            entered_delivery.set()
            assert start_delivery.wait(3)
        try:
            return offer_frame(*args, **kwargs)
        except registry.ChannelRegistryUnavailable:
            writer_timed_out.set()
            raise

    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, _ = _activate_snapshot_hold(state, client)
        monkeypatch.setattr(browser_channel, "_offer_frame", deliver)
        offer = _request_handover(state, caller)
        assert entered_delivery.wait(2)
        try:
            with settings_writer():
                start_delivery.set()
                assert writer_timed_out.wait(7)
            assert browser_channel._read_request(offer["request_id"])["state"] == "pending"
        finally:
            start_delivery.set()
        # The original stream already consumed its only queue marker.
        frame = client.receive(timeout=4)
        assert frame["type"] == "handover.offer" and frame["request_id"] == offer["request_id"]
        assert frame["target"]
        with pytest.raises(asyncio.TimeoutError):
            client.receive(timeout=0.05)


@pytest.mark.parametrize(("outcome", "public_code", "reason"), [
    (None, None, None),
    ((403, "access_denied"), "invalid_link", "device_removed"),
    ((503, "authorization_unavailable"), "authorization_unavailable", None),
], ids=["refresh-ok", "refresh-403", "refresh-503"])
def test_browser_operations_share_refresh_and_reply_state_can_move(account_socket, monkeypatch, outcome, public_code, reason):
    state = account_socket
    state.refresh_gate = threading.Event()
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        pending = _request_handover(state, caller)
        offer = client.receive()
        assert offer["request_id"] == pending["request_id"]
        _advance_account_clock(monkeypatch, 11)
        started = asyncio.Event()
        joined = 0
        original = state.service._refresh_account

        async def observe(*args):
            nonlocal joined
            joined += 1
            if joined == 3:
                started.set()
            await original(*args)

        monkeypatch.setattr(state.service, "_refresh_account", observe)
        create = state.client.portal.start_task_soon(state.service.create, caller, connection.admission.link.device_id)
        click = state.client.portal.start_task_soon(
            state.service.click, connection.id, browser_channel.Click(offer["request_id"], offer["target"], "decline"),
        )
        async def snapshot():
            return await _snapshot_call(state, caller, hold_id)

        read = state.client.portal.start_task_soon(snapshot)
        try:
            state.client.portal.call(asyncio.wait_for, started.wait(), 2)
            assert state.refresh_started.wait(2)
            assert not any(call.done() for call in (create, click, read))
            # No network wait holds the global channel lock. Reply state can
            # still move, while operations wait for the shared service result.
            state.client.portal.call(state.service.wait_for_user, caller, hold_id)
            assert client.receive() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
            next_caller = replace(caller, turn_id="another-turn")
            state.client.portal.call(_start_snapshot_turn, state, next_caller)
            async def resume():
                await state.service.resume_reply(
                    caller.session_id, next_caller.turn_id, role="steer", delivery_ids=(_accept_reply(caller, next_caller.turn_id),),
                )

            state.client.portal.call(resume)
            assert client.receive() == {"type": "hold.resumed", "hold_id": hold_id}
            assert state.authorization_reads == 3
        finally:
            state.outcome = outcome
            state.refresh_gate.set()
        if outcome is None:
            assert create.result(timeout=3)["request_id"] == client.receive()["request_id"]
            assert click.result(timeout=3)["code"] == "declined"
            with pytest.raises(MobileError, match="active_turn_required|hold_inactive"):
                read.result(timeout=3)
            assert browser_channel._read_grant(hold_id=hold_id)["owner_turn_id"] == next_caller.turn_id
        else:
            with pytest.raises(MobileError, match=public_code):
                create.result(timeout=3)
            with pytest.raises(MobileError, match="hold_inactive"):
                read.result(timeout=3)
            assert click.result(timeout=3)["code"] == public_code
            assert client.receive() == (
                {"type": "error", "code": public_code} if outcome[0] == 403
                else {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
            )
            assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == reason
            with settings_writer() as db:
                revoked_at = db.execute(select(registry.links.c.revoked_at)).scalar_one()
                assert (revoked_at is not None) == (outcome[0] == 403)


@pytest.mark.parametrize("tier", ["idle", "offer", "hold", "waiting", "expired-offer", "cancelled-offer"])
def test_account_refresh_cadence_follows_live_browser_state(account_socket, monkeypatch, tier):
    state = account_socket
    state.refresh_gate = threading.Event()
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        credential = _encoded(bytes(range(32)))
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        connection, = state.service._by_device.values()
        caller = _account_caller(state)
        if tier in {"hold", "waiting"}:
            hold_id = _take_hold(state, client)
            if tier == "waiting":
                state.client.portal.call(state.service.wait_for_user, caller, hold_id)
                assert client.receive()["type"] == "hold.waiting_for_user"
        elif tier != "idle":
            with settings_writer() as db:
                _create_session(db, caller.session_id)
            offer = _request_handover(state, caller)
            assert client.receive()["type"] == "handover.offer"
            if tier == "cancelled-offer":
                state.client.portal.call(state.service.cancel, caller, offer["request_id"])
                assert client.receive()["type"] == "handover.cancelled"
            elif tier == "expired-offer":
                monkeypatch.setattr(browser_channel, "time", SimpleNamespace(
                    time=lambda: offer["expires_at"], monotonic=time.monotonic,
                ))
        shortened = tier in {"hold", "waiting", "offer"}
        due = 14 if shortened else 50
        grant = connection.admission.account

        async def advance(age):
            monkeypatch.setattr(browser_channel, "time", SimpleNamespace(
                time=browser_channel.time.time, monotonic=lambda: grant.checked_at + age,
            ))
            connection.account_changed.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        try:
            state.client.portal.call(advance, due - 0.1)
            assert state.authorization_reads == 2
            state.client.portal.call(advance, due + 0.1)
            assert state.refresh_started.wait(2)
            assert state.authorization_reads == 3
        finally:
            state.refresh_gate.set()


def test_create_does_not_publish_if_its_turn_finishes_during_refresh(account_socket, monkeypatch):
    state = account_socket
    state.refresh_gate = threading.Event()
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, _ = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        _advance_account_clock(monkeypatch, 11)
        create = state.client.portal.start_task_soon(state.service.create, caller, connection.admission.link.device_id)
        try:
            assert state.refresh_started.wait(2)
            state.client.portal.call(state.live_turns.discard, (caller.session_id, caller.turn_id))
            state.client.portal.call(state.service.finish_turn, caller)
            assert client.receive()["reason"] == "round_finished"
        finally:
            state.refresh_gate.set()
        with pytest.raises(MobileError, match="active_turn_required"):
            create.result(timeout=3)
        assert not connection.pending_offers


def test_late_denial_on_a_disconnected_stream_cannot_revoke_its_replacement(account_socket, monkeypatch):
    state = account_socket
    entered, release = threading.Event(), threading.Event()
    original = browser_account_channel.refresh_browser_account

    def deny(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(browser_account_channel, "refresh_browser_account", deny)
    credential = _encoded(bytes(range(32)))
    try:
        with _connect_http(state) as stream:
            client = _NoiseClient(stream, state.key)
            caller, hold_id = _activate_snapshot_hold(state, client)
            previous, = state.service._by_device.values()
            _advance_account_clock(monkeypatch, 11)
            create = state.client.portal.start_task_soon(state.service.create, caller, previous.admission.link.device_id)
            assert entered.wait(2)
            state.client.portal.call(stream.disconnected.set)
        assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
        monkeypatch.setattr(browser_channel, "time", time)
        monkeypatch.setattr(browser_account_channel, "refresh_browser_account", original)
        with _connect_http(state) as stream:
            client = _NoiseClient(stream, state.key)
            client.send({"type": "authenticate", "credential": credential})
            assert client.receive() == {"type": "ready"}
            current, = state.service._by_device.values()
            assert current.id != previous.id
            release.set()
            with pytest.raises(MobileError, match="browser_offline"):
                create.result(timeout=3)
            assert not current.closed.is_set() and current.recovered_hold_id is None
            assert _recover(client, hold_id=hold_id)["code"] == "attached"
            with settings_writer() as db:
                assert db.execute(select(registry.links.c.revoked_at)).scalar_one() is None
    finally:
        release.set()


@pytest.mark.parametrize("slow_denial", [False, True], ids=["read-timeout", "slow-denial"])
def test_real_refresh_timeout_pauses_hold_and_keeps_link(account_socket, monkeypatch, slow_denial):
    state = account_socket
    refresh_account = browser_account_channel.refresh_browser_account
    request_received = threading.Event()
    finish_response = threading.Event()
    refresh_finished = threading.Event()
    outcomes = []
    error_body = b'{"error":"access_denied"}'

    class Authority(BaseHTTPRequestHandler):
        def do_POST(self):
            received_at = time.monotonic()
            request_received.set()
            if not slow_denial:
                finish_response.wait(10)
                return
            # Keep each socket read active, while the entire response takes
            # longer than the client's five-second timeout.
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error_body) + 24))
            self.end_headers()
            sent = 0
            while sent < 24 and not finish_response.wait(0.5):
                self.wfile.write(b" ")
                sent += 1
            time.sleep(max(0, received_at + 5.1 - time.monotonic()))
            self.wfile.write(b" " * (24 - sent) + error_body)

        def log_message(self, *args):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(browser_channel, "ACCOUNT_RECHECK_LEAD", 10)

    def record_refresh_completion(*args, **kwargs):
        try:
            return refresh_account(*args, **kwargs)
        finally:
            refresh_finished.set()

    monkeypatch.setattr(browser_account_channel, "refresh_browser_account", record_refresh_completion)
    with ThreadingHTTPServer(("127.0.0.1", 0), Authority) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()

        target = remote_access._ValidatedPairingBackend(
            base_url="https://backend.test",
            hostname="backend.test",
            port=443,
            host_header="backend.test",
            connect_hosts=("backend.test",),
        )

        class LocalConnection:
            timeout = None
            sock = None

            def connect(self):
                self.sock = socket.create_connection(
                    ("127.0.0.1", server.server_port),
                    timeout=self.timeout,
                )

            def close(self):
                if self.sock is not None:
                    self.sock.close()

        monkeypatch.setattr(
            remote_access,
            "_normalize_pairing_backend_url",
            lambda _url: (target, None),
        )
        monkeypatch.setattr(
            remote_access,
            "_validated_backend_proxy_url",
            lambda _url: None,
        )
        monkeypatch.setattr(
            remote_access,
            "_validated_backend_connections",
            lambda *_args: iter([LocalConnection()]),
        )

        def refresh(config, method, suffix, body, *, timeout):
            assert timeout == 5.0
            started_at = time.monotonic()
            try:
                return state.device_request(config, method, suffix, body, timeout=timeout)
            except remote_access.BackendRequestError as error:
                outcomes.append((error.status, time.monotonic() - started_at))
                raise
            except RuntimeError as error:
                outcomes.append((type(error.__cause__), time.monotonic() - started_at))
                raise

        state.refresh_request = refresh
        credential = _encoded(bytes(range(32)))
        try:
            with _connect_http(state) as stream:
                client = _NoiseClient(stream, state.key)
                _link(client, state, credential)
                client.send({"type": "authenticate", "credential": credential})
                assert client.receive() == {"type": "ready"}
                hold_id = _take_hold(state, client)
                connection, = state.service._by_device.values()
                _advance_account_clock(monkeypatch, 15)
                state.client.portal.call(connection.account_changed.set)
                assert request_received.wait(2)
                assert connection.wait is None
                assert client.receive(timeout=8) == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
                assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
                client.send({"type": "ping", "seq": 1})
                assert client.receive() == {"type": "pong", "seq": 1}
                # Keep the response socket open until the transport's own
                # deadline. The supervisor can publish its pause first.
                assert refresh_finished.wait(3)
                transport_result, elapsed = outcomes[0]
                assert transport_result is TimeoutError
                assert 4.5 < elapsed < 6
                finish_response.set()
            with settings_writer() as db:
                assert db.execute(select(registry.links.c.revoked_at)).scalar_one() is None
            monkeypatch.setattr(browser_channel, "time", time)
            with _connect_http(state) as stream:
                client = _NoiseClient(stream, state.key)
                client.send({"type": "authenticate", "credential": credential})
                assert client.receive() == {"type": "ready"}
                assert _recover(client, hold_id=hold_id)["code"] == "attached"
        finally:
            finish_response.set()
            server.shutdown()
            worker.join()


# The recovery proof belongs to the browser peer. The agent only sees the hold ID.
_RECOVERY_NONCE = _encoded(bytes(range(32, 64)))


def _recovery_offer(state, peer):
    caller = replace(_account_caller(state), run_id="fixture-recovery-run")
    with settings_writer() as db:
        _create_session(db, caller.session_id)
    state.client.portal.call(_start_snapshot_turn, state, caller)
    requested = _request_handover(state, caller)
    frame = peer.receive()
    assert frame["request_id"] == requested["request_id"]
    return caller, frame


def _accept_for_recovery(peer, offer):
    peer.send({
        "type": "handover.click", "request_id": offer["request_id"], "target": offer["target"],
        "decision": "accept", "consent_nonce": _RECOVERY_NONCE,
    })


def _recover(peer, **identifier):
    peer.send({"type": "hold.recover", "state": "present", "consent_nonce": _RECOVERY_NONCE, **identifier})
    return peer.receive()


@pytest.mark.parametrize("mode", ["lost", "rerun", "waiting"])
def test_handover_survives_replacement_of_the_controller_process(saved_socket, monkeypatch, tmp_path, tmp_project_folder, mode):
    from tests.browser_recovery_process import RestartableBrowserController
    from vibe import browser_channel_setting as setting

    state = saved_socket
    caller = _account_caller(state)
    credential = _encoded(bytes(range(32)))
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    opened = setting.read_choice().transition
    assert opened.phase == "on"
    device_channel_release.configure_browser_channel_at_startup()
    with _connect_http(state) as stream:
        link = _NoiseClient(stream, state.key)
        _link(link, state, credential)
    # Link through the bootstrap fixture, then use the real saved generation
    # at the UI ingress and at each independent Controller startup.
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
    assert opened.id == device_channel_release.browser_account_loaded_generation()
    accept_instance_account(state.claims["instance_id"], state.claims["sub"], "member", kind="organization")
    with settings_writer() as db:
        project = projects_service.create_project(db, str(tmp_project_folder))
        _create_session(db, caller.session_id, scope_id=project["scope_id"])
        backend = "vibey" if mode == "rerun" else "codex"
        db.execute(agent_sessions.update().where(agent_sessions.c.id == caller.session_id).values(agent_backend=backend))
    child = RestartableBrowserController(caller.session_id, state.claims, tmp_path, instance_setting=True)
    monkeypatch.setattr(internal_client, "health_identity", child.health)
    invoke = state.client.portal.call

    def action(**data):
        return invoke(partial(child.control, **data))

    monkeypatch.setattr(internal_client, "browser_channel_request", child.request)
    monkeypatch.setattr(internal_client, "browser_channel_events", child.events)
    try:
        child.start()
        original = action(reply=True)
        initial_turn, = original["started"]
        with _connect_http(state) as stream:
            peer = _NoiseClient(stream, state.key)
            peer.send({"type": "authenticate", "credential": credential})
            assert peer.receive() == {"type": "ready"}
            offer = action(create=True)
            frame = peer.receive()
            assert frame["request_id"] == offer["request_id"]
            _accept_for_recovery(peer, frame)
            hold_id = peer.receive()["hold_id"]
            assert _recover(peer, hold_id=hold_id)["code"] == "attached"
            if mode == "waiting":
                action(wait=hold_id)
                assert peer.receive()["type"] == "hold.waiting_for_user"
        child.stop()
        child.start()
        recovered = action()
        assert recovered["pid"] != original["pid"]
        assert recovered["grants"] == [{"id": hold_id, "owner": initial_turn["turn_id"], "waiting": mode != "rerun"}]
        if mode == "rerun":
            assert recovered["started"] == [{**initial_turn, "resumed": True}]
        else:
            assert recovered["started"] == []
        assert len(recovered["notices"]) == (1 if mode == "lost" else 0)
        with _connect_http(state) as stream:
            peer = _NoiseClient(stream, state.key)
            peer.send({"type": "authenticate", "credential": credential})
            assert peer.receive() == {"type": "ready"}
            assert _recover(peer, hold_id=hold_id) == {
                "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": mode != "rerun",
            }
            if mode != "rerun":
                continued = action(reply=True)
                assert peer.receive() == {"type": "hold.resumed", "hold_id": hold_id}
                assert continued["grants"][0]["owner"] == continued["started"][0]["turn_id"] != initial_turn["turn_id"]
            pending = state.client.portal.start_task_soon(child.request, "agent", {
                "verb": "snapshot", "target": hold_id, "caller_env": caller.to_env(),
            })
            read = peer.receive()
            peer.send(_snapshot_reply(read, "ok", snapshot="Synthetic page after restart"))
            assert pending.result(timeout=4)["snapshot"] == "Synthetic page after restart"
    finally:
        child.close()


def test_concurrent_writers_grant_a_device_to_only_one_request(account_socket):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _link(peer, state, credential)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        connection, = state.service._by_device.values()
        admission = connection.admission
    ready = threading.Barrier(2)

    def accept(request_id):
        request = {"id": request_id, "session_id": "fixture-chat", "run_chain_id": request_id, "topic_id": None}
        click = browser_channel.Click(request_id, "fixture-target", "accept", _RECOVERY_NONCE)
        ready.wait(timeout=3)
        with settings_writer() as db:
            try:
                browser_channel._accept_grant(db, request, admission, click, int(time.time()))
            except browser_channel.BrowserHoldError as exc:
                return exc.code
            return "accepted"

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(accept, ("offer-1", "offer-2"))) == ["accepted", "busy"]
    with settings_writer() as db:
        rows = browser_channel.grants.active_for_session(db, "fixture-chat")
        assert len(rows) == 1 and rows[0]["device_id"] == admission.link.device_id


def test_revoke_ends_the_detached_grant_in_the_registry_transaction(account_socket):
    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _, hold_id = _activate_snapshot_hold(state, peer)
        connection, = state.service._by_device.values()
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    browser_account_channel.revoke_browser_link(connection.admission, decision=None)
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "device_removed"


@pytest.mark.parametrize("waiting", [False, True])
def test_reconnect_retries_when_registration_changes_before_account_ticket(account_socket, monkeypatch, waiting):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    if waiting:
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)

    version = identity._KEY_VERSION
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        monkeypatch.setattr(identity, "_KEY_VERSION", version + 1)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "error", "code": "authorization_unavailable"}
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": waiting,
        }


def test_retirement_proof_is_exact_and_keeps_a_newer_browser_link(account_socket):
    state = account_socket
    old_credential = _encoded(bytes(range(32)))
    new_credential = _encoded(bytes(range(32, 64)))
    with _connect_http(state) as stream:
        _, old_hold = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
        old_connection, = state.service._by_device.values()

    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(32))})
        assert peer.receive() == {"type": "error", "code": "invalid_link"}
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _link(peer, state, new_credential)
        peer.send({"type": "authenticate", "credential": new_credential})
        assert peer.receive() == {"type": "ready"}
        successor = replace(_account_caller(state), session_id="new-link-session", turn_id="new-link-turn")
        new_hold = _take_hold(state, peer, successor)
        browser_account_channel.revoke_browser_link(old_connection.admission, decision=None)
        with _connect_http(state) as retry:
            old_peer = _NoiseClient(retry, state.key)
            old_peer.send({"type": "authenticate", "credential": old_credential})
            assert old_peer.receive() == {"type": "error", "code": "credential_retired"}
        assert browser_channel._read_grant(hold_id=old_hold)["ended_reason"] == "device_removed"
        grant = browser_channel._read_grant(hold_id=new_hold)
        assert grant["ended_reason"] is None and grant["link_epoch"] != old_connection.admission.link.link_epoch
        peer.send({"type": "ping", "seq": 1})
        assert peer.receive() == {"type": "pong", "seq": 1}


def test_archive_ends_a_parked_handover_while_the_browser_is_offline(account_socket):
    from storage.workbench_sessions_service import archive_session

    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
    state.client.portal.call(state.service.wait_for_user, caller, hold_id)
    with settings_writer() as db:
        archive_session(db, caller.session_id)
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "round_finished"
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "ended", "hold_id": hold_id, "reason": "round_finished",
        }


@pytest.mark.parametrize("role,named", [("owner", True), ("owner", False), ("member", True), ("member", False)])
def test_a_handover_is_shown_in_the_topic_its_partner_named_or_was_spoken_to_in(saved_socket, monkeypatch, role, named):
    from core.bots import BotService
    from core.vibe_agents import VibeAgentStore
    from storage import message_deliveries as deliveries
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY, metadata_with_resource_user_context
    from tests.test_partner_topic_talk import accept
    from tests.two_rooms import wait_here
    from vibe.authorization import AuthorizationContext

    state = saved_socket
    agents = VibeAgentStore()
    agents.ensure_builtin_default_agents([])
    with BotService(agents) as bots:
        bots.ensure_main_bot()
        other = bots.create_bot(display_name="Research", handle="research")
        with settings_writer() as db:
            topic, foreign = (workbench_sessions_service.create_partner_topic(
                db, agent_id=bot.agent.id, title="Private matter", project_id=None, opened_from=None,
            ) for bot in (next(bot for bot in bots.list_bots() if bot.handle == "main"), other))
    agents.close()
    who = AuthorizationContext(
        instance_role=role, subject=state.claims["sub"], instance_id=state.claims["instance_id"], is_remote=True,
        instance_access_source="owner" if role == "owner" else "email",
    )
    snapshot = metadata_with_resource_user_context({}, who)[RESOURCE_USER_CONTEXT_METADATA_KEY]
    caller = replace(_account_caller(state, session_id="ses_main"), resource_user_context=snapshot)

    def authenticated():
        ui_server.g.remote_session_identity = {"_device_binding": remote_access.device_binding(V2Config.load())}
        return who

    monkeypatch.setattr(ui_server, "_request_authorization_context", authenticated)
    state.instance_role, state.access_source = who.instance_role, who.instance_access_source
    accept_instance_account(state.claims["instance_id"], who.subject, role,
                            kind=V2Config.load().remote_access.vibe_cloud.instance_kind)

    def ask(named=None):
        async def offer():
            device_id, = state.service._by_device
            return await state.service.create(caller, device_id, named)

        return state.client.portal.call(offer)

    def shown(room):
        answer = state.client.get(f"/api/sessions/{room}/browser-handovers")
        return [row["hold_id"] for row in answer.json()["handovers"]] if answer.status_code == 200 else answer.status_code

    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        credential = _encoded(bytes(range(32)))
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        for wrong in ("top0000000000", foreign):  # Not there, or of another partner: one answer.
            with pytest.raises(MobileError, match="room_not_found"):
                ask(wrong)
        if not named:  # The partner says no topic. The Turn took its words from one.
            with settings_writer() as db:
                spoken = wait_here(db, topic, "Log in for me", metadata={RESOURCE_USER_CONTEXT_METADATA_KEY: snapshot})
                deliveries.claim_start_batch(db, turn_id="turn_said", session_id="ses_main", backend="vibey",
                                             deliveries=[spoken], dispatch_text="Log in for me")
                assert accept(db, "turn_said")
        asked = ask(topic if named else None)
        assert asked.get("stands_in") == topic
        offer = client.receive()
        assert offer.get("chat_title") == "Private matter"
        hold_id = _click_offer(client, offer)["hold_id"]
    _production_decision_for_ipc(monkeypatch, state)
    assert (shown(topic), shown("ses_main"), shown(foreign)) == ([hold_id], [], [])
    # Put away, the topic leaves the card to the main chat. Whose tab it is never changed.
    with settings_writer() as db:
        db.execute(agent_sessions.update().where(agent_sessions.c.id == topic).values(status="archived"))
    assert (shown(topic), shown("ses_main")) == ([], [hold_id])
    headers = {"X-Vibe-CSRF-Token": state.client.get("/api/csrf-token").json()["csrf_token"], "Origin": "https://127.0.0.1"}
    taken = state.client.post(f"/api/sessions/ses_main/browser-handovers/{hold_id}/take-back", headers=headers)
    assert taken.status_code == 200 and shown("ses_main") == []


def test_chat_only_reports_definitive_off_for_an_authorized_projection(saved_socket, monkeypatch):
    from vibe import browser_channel_setting as setting
    from vibe.authorization import AuthorizationContext

    state = saved_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
    who = AuthorizationContext(
        instance_role="member", subject=state.claims["sub"], instance_id=state.claims["instance_id"], is_remote=True,
    )

    def authenticated():
        ui_server.g.remote_session_identity = {"_device_binding": remote_access.device_binding(V2Config.load())}
        return who

    monkeypatch.setattr(ui_server, "_request_authorization_context", authenticated)
    monkeypatch.setattr(ui_server, "_session_can_chat", lambda db, actor, session: session == caller.session_id)
    owner, generation = _production_decision_for_ipc(monkeypatch, state)
    base = f"/api/sessions/{caller.session_id}/browser-handovers"
    response = state.client.get(base)
    assert response.status_code == 200, response.text
    assert response.json()["handovers"][0]["hold_id"] == hold_id
    with monkeypatch.context() as damaged:
        def corrupt():
            raise setting.ConfigRepairRequired

        damaged.setattr(setting, "_trusted_config", corrupt)
        unavailable = state.client.get(base)
        assert unavailable.status_code == 503 and unavailable.json() == {"code": "authorization_unavailable"}
        assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
        assert setting.save_choice(False, owner, expected_decision=generation).closed
        assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "access_disabled"
        hidden = state.client.get(base)
        assert hidden.status_code == 404 and hidden.json() == {"code": "not_found"}
    disabled = state.client.get(base)
    assert disabled.status_code == 503 and disabled.json() == {"code": "browser_access_disabled"}
    foreign = state.client.get("/api/sessions/another-session/browser-handovers")
    assert foreign.status_code == 404 and foreign.json() == {"code": "not_found"}
    with monkeypatch.context() as other:
        other.setattr(ui_server, "_request_authorization_context", lambda: replace(who, instance_id="another-instance"))
        hidden = state.client.get(base)
        assert hidden.status_code == 404 and hidden.json() == {"code": "not_found"}
    device_channel_release.configure_browser_channel_at_startup()
    assert not device_channel_release.browser_account_channel_enabled()
    assert state.client.get(base).json() == {"code": "browser_access_disabled"}
    foreign = state.client.get("/api/sessions/another-session/browser-handovers")
    assert foreign.status_code == 404 and foreign.json() == {"code": "not_found"}


@pytest.mark.parametrize("paired_config", ["personal"], indirect=True)
def test_forwarded_chat_keeps_typed_refusals_and_checks_the_authenticated_binding(saved_socket, paired_config, monkeypatch):
    from storage import remote_access_authorization_service
    from vibe import browser_channel_setting as setting

    state = saved_socket
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    subject, instance = state.claims["sub"], state.claims["instance_id"]
    accept_instance_account(instance, subject, "member")
    cookie = remote_session_cookie(paired_config, "linked@example.test", subject, role="member", access_source="email")
    owner, generation = _production_decision_for_ipc(monkeypatch, state)
    monkeypatch.setattr(ui_server, "_session_can_chat", lambda db, actor, session: session == caller.session_id)
    authority = ui_server._request_authorization_context
    forwarded = []

    def read_authority():
        result = authority()
        forwarded.append(ui_server.request._request.scope["scheme"])
        return result

    monkeypatch.setattr(ui_server, "_request_authorization_context", read_authority)
    headers = {"X-Forwarded-Proto": "https", "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie}"}
    path = f"http://instance.test/api/sessions/{caller.session_id}/browser-handovers"
    opened = state.client.get(path, headers=headers)
    assert opened.status_code == 200, opened.text
    assert opened.json()["handovers"][0]["hold_id"] == hold_id
    assert forwarded[-1] == "https"  # The real app rewrote a copied scope.
    handled = len(forwarded)
    signed_out = state.client.get(path, headers={"X-Forwarded-Proto": "https"})
    assert signed_out.status_code == 401 and signed_out.json() == {
        "ok": False, "error": "remote_access_login_required",
    }
    assert len(forwarded) == handled
    request_ipc = internal_client.browser_channel_request

    async def close_during_output(operation, payload, *, generation):
        response = await request_ipc(operation, payload, generation=generation)
        choice = await asyncio.to_thread(
            setting.save_choice, False, owner, expected_decision=device_channel_release.decision_id(generation),
        )
        assert choice.closed
        return response

    with monkeypatch.context() as delayed:
        delayed.setattr(internal_client, "browser_channel_request", close_during_output)
        racing = state.client.get(path, headers=headers)
        assert racing.status_code == 503 and racing.json() == {"code": "browser_access_disabled"}
    disabled = state.client.get(path, headers=headers)
    assert disabled.status_code == 503 and disabled.json() == {"code": "browser_access_disabled"}
    foreign = state.client.get("http://instance.test/api/sessions/unrelated/browser-handovers", headers=headers)
    assert foreign.status_code == 404 and foreign.json() == {"code": "not_found"}

    def prior_binding():
        result = read_authority()
        ui_server.g.remote_session_identity = {**ui_server.g.remote_session_identity, "_device_binding": "retired-binding"}
        return result

    with monkeypatch.context() as retired:
        retired.setattr(ui_server, "_request_authorization_context", prior_binding)
        unknown = state.client.get(path, headers=headers)
        assert unknown.status_code == 404 and unknown.json() == {"code": "not_found"}
    with monkeypatch.context() as denied:
        denied.setattr(ui_server, "_request_authorization_context", lambda: None)
        forbidden = state.client.get(path, headers=headers)
        assert forbidden.status_code == 403 and forbidden.json() == {"code": "forbidden"}

    record_scope = {"instance_id": instance, "subject": subject, "scope_kind": "instance", "scope_ref": instance}
    record = remote_access_authorization_service.load_scoped(**record_scope)
    now = int(time.time())
    remote_access_authorization_service.upsert_scoped(
        **record_scope, reference=record["id"], email=record["email"], claims=record["claims"],
        authorization_state="revoked", last_checked_at=now, updated_at=now,
    )
    session = remote_access.parse_session_identity(paired_config, cookie)
    assert remote_access.resolve_current_authorization(paired_config, session).state == "revoked"
    assert device_channel_release.browser_account_loaded_generation() == generation
    handled = len(forwarded)
    revoked = state.client.get(path, headers=headers)
    assert revoked.status_code == 403 and revoked.json() == {"ok": False, "error": "remote_access_revoked"}
    assert len(forwarded) == handled  # The revoked cookie was rejected before the handler.


@pytest.mark.parametrize("paired_config", ["personal"], indirect=True)
@pytest.mark.parametrize("blocked", ["config", "pairing_changed"])
def test_open_chat_clears_after_owner_closes_with_unavailable_scope(saved_socket, paired_config, monkeypatch, blocked):
    from config import paths

    state = saved_socket
    monkeypatch.setattr(devices, "live_owner", lambda _: {
        "id": state.claims["instance_id"], "owner_subject": state.claims["sub"],
    })
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    _, generation = _production_decision_for_ipc(monkeypatch, state)
    path = f"/api/sessions/{caller.session_id}/browser-handovers"
    assert state.client.get(path).json()["handovers"][0]["hold_id"] == hold_id

    config_path = paths.get_config_path()
    config = V2Config.load()
    if blocked == "pairing_changed":
        config.remote_access.vibe_cloud.session_secret = "synthetic-replacement"
        config.save()
    else:
        damaged = json.loads(config_path.read_bytes())
        damaged["runtime"]["skill_observability_enabled"] = "invalid"
        config_path.write_text(json.dumps(damaged))
    before = config_path.read_bytes()
    unavailable = state.client.get(path)
    assert unavailable.status_code == 503
    assert unavailable.json()["code"] != "browser_access_disabled"

    settings_route = "/api/settings/browser-extension"
    view = state.client.get(settings_route)
    assert view.json()["decision_id"] == generation and view.json()["blocked"] == blocked
    headers = {
        "Origin": "https://127.0.0.1",
        "X-Vibe-CSRF-Token": state.client.get("/api/csrf-token").json()["csrf_token"],
    }
    closed = state.client.put(settings_route, json={"enabled": False, "decision_id": generation}, headers=headers)
    assert closed.status_code == 200 and closed.json()["closure"] == "closed"
    response = state.client.get(path)
    assert response.status_code == 404 and response.json() == {"code": "not_found"}
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "access_disabled"
    assert config_path.read_bytes() == before


def test_closed_chat_preserves_unmarked_status_but_discards_unmarked_stream(saved_socket, monkeypatch):
    from starlette.responses import StreamingResponse

    from vibe import browser_channel_setting as setting

    owner, generation = _production_decision_for_ipc(monkeypatch, saved_socket)
    assert setting.save_choice(False, owner, expected_decision=generation).closed
    base = "/api/sessions/synthetic-chat/browser-handovers"

    def temporary_limit():
        if ui_server.request.path == base:
            return StreamingResponse(iter([b"unmarked content", b"another chunk"]), status_code=429,
                                     media_type="text/plain", headers={"Retry-After": "3"})
        return None

    hooks = ui_server.app._before_request_handlers
    monkeypatch.setattr(ui_server.app, "_before_request_handlers", [temporary_limit, *hooks])
    response = saved_socket.client.get(base)
    assert response.status_code == 429 and response.json() == {"code": "browser_handover_request_refused"}
    assert response.headers["Retry-After"] == "3"
    assert response.headers["Content-Type"] == "application/json"
    assert int(response.headers["Content-Length"]) == len(response.content)


def test_take_back_preserves_csrf_refresh_contract_at_the_fenced_route(saved_socket, monkeypatch):
    from vibe.authorization import AuthorizationContext

    state = saved_socket
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    principal = AuthorizationContext(
        instance_role="member", subject=state.claims["sub"], instance_id=state.claims["instance_id"], is_remote=True,
    )
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda: principal)
    monkeypatch.setattr(ui_server, "_session_can_chat", lambda db, actor, session: session == caller.session_id)
    _production_decision_for_ipc(monkeypatch, state)
    path = f"/api/sessions/{caller.session_id}/browser-handovers/{hold_id}/take-back"
    headers = {"Origin": "https://127.0.0.1", "X-Vibe-CSRF-Token": "stale-token"}
    stale = state.client.post(path, headers=headers)
    assert stale.status_code == 403 and stale.json() == {"ok": False, "message": "Forbidden: invalid csrf token"}
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    headers["X-Vibe-CSRF-Token"] = state.client.get("/api/csrf-token").json()["csrf_token"]
    assert state.client.post(path, headers=headers).json() == {"ok": True}
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "taken_back"


def test_linked_chat_can_take_back_offline_without_an_active_turn(account_socket, monkeypatch):
    from vibe.authorization import AuthorizationContext

    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
    assert not state.service._by_device
    state.client.portal.call(state.service.wait_for_user, caller, hold_id)
    owner = AuthorizationContext(
        instance_role="member", subject=state.claims["sub"], instance_id=state.claims["instance_id"], is_remote=True,
    )
    identity = owner
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda: identity)
    monkeypatch.setattr(ui_server, "_session_can_chat", lambda db, actor, session: session == caller.session_id)
    base = f"/api/sessions/{caller.session_id}/browser-handovers"

    # These requests exercise the same-origin chat handlers and real private IPC.
    # The ordinary CSRF tests cover the shared middleware used by this route.
    csrf = state.client.get("/api/csrf-token").json()["csrf_token"]
    headers = {"X-Vibe-CSRF-Token": csrf, "Origin": "https://127.0.0.1"}
    for identity in (replace(owner, subject="other-account"), replace(owner, instance_id="other-instance")):
        assert state.client.get(base).json() == {"handovers": []}
        assert state.client.post(f"{base}/{hold_id}/take-back", headers=headers).status_code == 403
    identity = owner
    assert state.client.post(
        f"/api/sessions/foreign-chat/browser-handovers/{hold_id}/take-back", headers=headers,
    ).status_code == 404
    assert state.client.get(base).json() == {"handovers": [
        {"hold_id": hold_id, "online": False, "waiting_for_user": True},
    ]}
    state.live_turns.clear()
    for _ in range(2):
        assert state.client.post(f"{base}/{hold_id}/take-back", headers=headers).json() == {"ok": True}
    assert state.client.get(base).json() == {"handovers": []}
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "taken_back"
    state.client.cookies.clear()  # Extension requests omit all credentials.
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "ended", "hold_id": hold_id, "reason": "taken_back",
        }


@pytest.mark.parametrize("paired_config", ["personal", "organization"], indirect=True)
def test_local_workbench_owner_can_take_back_only_their_personal_handover(account_socket, paired_config, monkeypatch):
    from vibe.authorization import AuthorizationContext, instance_owner_context

    state = account_socket
    personal = paired_config.remote_access.vibe_cloud.instance_kind == "personal"
    owner = instance_owner_context()
    monkeypatch.setattr(devices, "live_owner", lambda _: {
        "id": state.claims["instance_id"], "owner_subject": state.claims["sub"],
    })
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    base = f"/api/sessions/{caller.session_id}/browser-handovers"
    take_back = f"{base}/{hold_id}/take-back"
    csrf = state.client.get("/api/csrf-token").json()["csrf_token"]
    headers = {"X-Vibe-CSRF-Token": csrf, "Origin": "https://127.0.0.1"}
    with monkeypatch.context() as patch:
        for actor in (None, AuthorizationContext(instance_role="member"),
                      replace(owner, is_remote=True), replace(owner, subject=state.claims["sub"])):
            patch.setattr(ui_server, "_request_authorization_context", lambda: actor)
            assert state.client.get(base).status_code == 403
            assert state.client.post(take_back, headers=headers).status_code == 403
        patch.setattr(ui_server, "_request_authorization_context", lambda: owner)
        before = len(state.calls)
        assert state.client.post(take_back, headers={**headers, "X-Forwarded-For": "192.0.2.1"}).status_code in (403, 503)
        assert len(state.calls) == before
    if not personal:
        assert state.client.get(base).json() == {"handovers": []}
        assert state.client.post(take_back, headers=headers).status_code == 403
        return
    with monkeypatch.context() as patch:
        patch.setattr(ui_server, "_session_can_chat", lambda *_: False)
        assert state.client.post(take_back, headers=headers).status_code == 404
    assert state.client.get(base).json() == {"handovers": [
        {"hold_id": hold_id, "online": False, "waiting_for_user": False},
    ]}
    state.live_turns.clear()
    assert state.client.post(take_back, headers=headers).json() == {"ok": True}
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "taken_back"


@pytest.mark.parametrize("blocker", ["stop", "paused", "revoked"])
def test_first_snapshot_does_not_promote_unauthorized_pending_recovery(account_socket, monkeypatch, blocker):
    state = account_socket
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
        _accept_reply(caller, caller.turn_id)
    state.client.portal.call(state.live_turns.discard, (caller.session_id, caller.turn_id))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
        connection, = state.service._by_device.values()
        if blocker == "stop":
            with settings_writer() as db:
                turn = message_deliveries.get_turn(db, caller.turn_id)
                message_deliveries.cas_turn(
                    db, caller.turn_id, expected_version=turn["version"], expected_states=("active",),
                    values={"control_state": "pending"},
                )
        elif blocker == "paused":
            monkeypatch.setattr(browser_channel, "SNAPSHOT_RECONNECT_WAIT", 0)
            state.client.portal.call(setattr, connection, "authority_paused", True)
        else:
            state.outcome = (403, "access_denied")
            state.client.portal.call(state.service._run_account_refresh, connection, connection.admission.account)
        state.client.portal.call(state.live_turns.add, (caller.session_id, caller.turn_id))
        code = {"stop": "active_turn_required", "paused": "browser_offline", "revoked": "hold_inactive"}[blocker]
        with pytest.raises(MobileError, match=code):
            state.client.portal.call(_snapshot_call, state, caller, hold_id)
        assert connection.recovered_hold_id is None
        assert connection.snapshot is None


@pytest.mark.parametrize("changed", ["version", "receipt", "receipt-and-revocation"])
def test_registration_change_preserves_handover_only_with_authority(account_socket, monkeypatch, changed):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
        connection, = state.service._by_device.values()
        if changed == "version":
            monkeypatch.setattr(identity, "_KEY_VERSION", connection.admission.account.key_version + 1)
        else:
            identity._write_key({**identity._read_key()["active"], "receipt_id": _encoded(bytes(16))})
        if changed == "receipt-and-revocation":
            state.outcome = (403, "access_denied")
        state.client.portal.call(state.service._run_account_refresh, connection, connection.admission.account)
        assert connection.closed.is_set()
        ended = browser_channel._read_grant(hold_id=hold_id)["ended_reason"]
        assert ended is None
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        if changed == "receipt-and-revocation":
            # The failed old refresh cannot revoke. A denial under the new
            # receipt can still retire the link and end its hold.
            assert peer.receive() == {"type": "error", "code": "invalid_link"}
            assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "device_removed"
            return
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False,
        }


@pytest.mark.parametrize("kind", ["watch", "scheduled"])
@pytest.mark.parametrize("action", ["accepted", "wrong-occurrence", "repointed", "cancelled", "user-wait"])
def test_handover_transfers_only_to_the_registered_harness_occurrence(account_socket, kind, action):
    from storage.models import agent_runs, browser_handover_successors, run_definitions

    state = account_socket
    armed = "2026-12-17T00:00:00+00:00"
    fire_at = "2026-12-17T06:30:00+00:00"
    claimant = "harness-continuation-turn"
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
    owner = {"resource_user_context": caller.resource_user_context}
    with settings_writer() as db:
        db.execute(run_definitions.insert().values(
            id="fixture-continuation", definition_type=kind, enabled=True, session_policy="existing",
            session_id=caller.session_id, created_at=armed, updated_at=armed,
            last_started_at=armed if kind == "watch" else None,
            schedule_type="at" if kind == "scheduled" else None,
            run_at=fire_at if kind == "scheduled" else None,
            timezone="UTC" if kind == "scheduled" else None,
            metadata_json=json.dumps(owner),
        ))
    assert state.client.portal.call(state.service.register_continuation, caller, hold_id, "fixture-continuation") is None
    if action == "user-wait":
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
    with settings_writer() as db:
        assert message_deliveries.terminalize_turn(
            db, caller.turn_id, outcome="completed", settled_by=None, evidence_kind="native_terminal",
        )["changed"]
    state.client.portal.call(state.service.finish_turn, caller)
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    state.client.portal.call(state.live_turns.discard, (caller.session_id, caller.turn_id))
    state.live_turns.add((caller.session_id, claimant))
    delivery_id = _accept_reply(caller, claimant, source="harness")
    occurrence = "different-occurrence" if action == "wrong-occurrence" else armed
    metadata = {
        **owner,
        "watch_hook_outcome": "event",
        "browser_watch_cycle_started_at": occurrence,
        "task_schedule_consumed": {
            "run_at": fire_at, "timezone": "UTC", "updated_at": occurrence, "job_id": "fixture-job", "retired_at": fire_at,
        },
    }
    with settings_writer() as db:
        db.execute(agent_runs.insert().values(
            id="fixture-fire", definition_id="fixture-continuation", run_type=kind, status="running",
            source_kind="watch" if kind == "watch" else "scheduler", session_policy="existing",
            session_id=caller.session_id, delivery_id=delivery_id, created_at=fire_at, updated_at=fire_at,
            cancel_requested=action == "cancelled", metadata_json=json.dumps(metadata),
        ))
        db.execute(run_definitions.update().where(run_definitions.c.id == "fixture-continuation").values(
            enabled=False, retired_at=fire_at, last_run_id="fixture-fire",
            post_to="different-account" if action == "repointed" else None,
            metadata_json=json.dumps({**owner, "watch_follow_up_run_id": "fixture-fire"}),
        ))

    async def resume():
        await state.service.resume_reply(caller.session_id, claimant, role="steer", delivery_ids=(delivery_id,))

    state.client.portal.call(resume)
    settled = browser_channel._read_grant(hold_id=hold_id)
    with devices._preflight_read() as db:
        registration_count = db.scalar(select(func.count()).select_from(browser_handover_successors).where(
            browser_handover_successors.c.hold_id == hold_id,
        ))
    if action == "accepted":
        assert settled["owner_turn_id"] == claimant and registration_count == 0
    elif action == "user-wait":
        assert settled["owner_turn_id"] == caller.turn_id and settled["wait_started_at"] is not None
        assert registration_count == 1
    else:
        assert settled["owner_turn_id"] == caller.turn_id and settled["ended_reason"] == "round_finished"
        assert registration_count == 0


@contextmanager
def _handover_query_plans():
    executed, plans = [], []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "browser_handover_" in statement or "device_channel_" in statement:
            executed.append((statement, parameters[0] if executemany else parameters))

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        yield plans
    finally:
        event.remove(Engine, "before_cursor_execute", capture)
    with devices._preflight_read() as db:
        for statement, parameters in executed:
            for row in db.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters):
                detail = row[3]
                plans.append(detail)
                assert not detail.startswith(("SCAN browser_handover_", "SCAN device_channel_")), (statement, detail)
                if "ix_browser_handover_grants_session" in detail:
                    assert "ended_reason=?" in detail, (statement, detail)


def _active_watch_successor(state, caller, hold_id):
    from storage.models import run_definitions

    _accept_reply(caller, caller.turn_id)
    armed = "2026-12-17T00:00:00+00:00"
    with settings_writer() as db:
        db.execute(run_definitions.insert().values(
            id="terminal-watch", definition_type="watch", enabled=True, session_policy="existing",
            session_id=caller.session_id, created_at=armed, updated_at=armed, last_started_at=armed,
            metadata_json=json.dumps({"resource_user_context": caller.resource_user_context}),
        ))
    state.client.portal.call(state.service.register_continuation, caller, hold_id, "terminal-watch")
    with settings_writer() as db:
        assert message_deliveries.terminalize_turn(
            db, caller.turn_id, outcome="completed", settled_by=None, evidence_kind="native_terminal",
        )["changed"]
    state.client.portal.call(state.service.finish_turn, caller)
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None


def _project_for_test(state, connection):
    async def project():
        async with state.service._lock:
            await state.service._project_ended(connection)

    state.client.portal.call(project)


def _no_background_tick(monkeypatch):
    async def until_detach(self, connection):
        await connection.closed.wait()

    monkeypatch.setattr(browser_channel.BrowserChannel, "supervise_account", until_detach)


def _ended_frame(grant, reason="round_finished"):
    return {"type": "hold.ended", "hold_id": grant["id"], "request_id": grant["request_id"], "reason": reason}


@pytest.mark.parametrize("trigger", ["supervision", "next-offer"])
def test_live_browser_converges_after_watch_disables(account_socket, monkeypatch, trigger):
    from config.paths import get_sqlite_state_path
    from storage.background import SQLiteBackgroundTaskStore

    state = account_socket
    if trigger == "next-offer":
        _no_background_tick(monkeypatch)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        grant = browser_channel._read_grant(hold_id=hold_id)
        connection, = state.service._by_device.values()
        _active_watch_successor(state, caller, hold_id)
        assert SQLiteBackgroundTaskStore(get_sqlite_state_path()).set_definition_enabled("terminal-watch", False)
        if trigger == "supervision":
            state.client.portal.call(connection.account_changed.set)
            assert peer.receive() == _ended_frame(grant)
            assert all(getattr(connection, field) is None for field in browser_channel._ACCOUNT_HOLD_FIELDS)
            state.client.portal.call(connection.account_changed.set)
            peer.send({"type": "ping", "seq": 1})
            assert peer.receive() == {"type": "pong", "seq": 1}
        else:
            next_caller = replace(caller, turn_id="next-turn")
            state.client.portal.call(_start_snapshot_turn, state, next_caller)
            offer = _request_handover(state, next_caller)
            assert peer.receive() == _ended_frame(grant)
            frame = peer.receive()
            assert frame["type"] == "handover.offer" and frame["request_id"] == offer["request_id"]
            accepted = _click_offer(peer, frame)
            assert accepted["code"] == "accepted" and accepted["hold_id"] != hold_id
            assert state.service._by_device[connection.admission.link.device_id] is connection


@pytest.mark.parametrize("blocked", ["watch", "waiting", "paused", "read-error", "missing", "closed-during-read"])
def test_grant_projection_preserves_unconfirmed_or_disconnected_ends(account_socket, monkeypatch, blocked):
    from storage import browser_handover_grants as grants

    state = account_socket
    _no_background_tick(monkeypatch)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        connection, = state.service._by_device.values()
        if blocked == "watch":
            _active_watch_successor(state, caller, hold_id)
        elif blocked == "waiting":
            state.client.portal.call(state.service.wait_for_user, caller, hold_id)
            assert peer.receive()["type"] == "hold.waiting_for_user"
            _advance_account_clock(monkeypatch, 8 * 3600)
        elif blocked == "paused":
            state.client.portal.call(setattr, connection, "authority_paused", True)
        elif blocked != "missing":
            with settings_writer() as db:
                grants.end(db, grants.find(db, hold_id=hold_id), "round_finished", int(time.time()))
        before = tuple(getattr(connection, field) for field in browser_channel._ACCOUNT_HOLD_FIELDS)
        original = browser_channel._read_grants

        def broken_read(ids):
            if blocked == "read-error":
                raise OSError("synthetic read failure")
            if blocked == "missing":
                return {}
            if blocked == "closed-during-read":
                state.client.portal.call(connection.closed.set)
            return original(ids)

        with monkeypatch.context() as patch:
            if blocked in ("read-error", "missing", "closed-during-read"):
                patch.setattr(browser_channel, "_read_grants", broken_read)
            for _ in range(3):
                _project_for_test(state, connection)
        assert tuple(getattr(connection, field) for field in browser_channel._ACCOUNT_HOLD_FIELDS) == before
        if blocked != "closed-during-read":
            peer.send({"type": "ping", "seq": 1})
            assert peer.receive() == {"type": "pong", "seq": 1}
        if blocked in ("read-error", "paused"):
            with settings_writer() as db:
                row = grants.find(db, hold_id=hold_id)
                if row["ended_reason"] is None:
                    grants.end(db, row, "round_finished", int(time.time()))
            _project_for_test(state, connection)
            assert peer.receive() == _ended_frame(browser_channel._read_grant(hold_id=hold_id))


def test_projector_uses_primary_keys_and_only_sees_committed_ends(account_socket, monkeypatch):
    from config.paths import get_sqlite_state_path
    from storage.background_definitions import _reconcile_browser_successors
    from storage.db import create_sqlite_engine
    from storage.models import run_definitions

    state = account_socket
    _no_background_tick(monkeypatch)
    writer = create_sqlite_engine(get_sqlite_state_path())
    try:
        with _connect_http(state) as stream:
            peer = _NoiseClient(stream, state.key)
            caller, hold_id = _activate_snapshot_hold(state, peer)
            grant = browser_channel._read_grant(hold_id=hold_id)
            connection, = state.service._by_device.values()
            _active_watch_successor(state, caller, hold_id)

            def disable(db):
                db.execute(run_definitions.update().where(run_definitions.c.id == "terminal-watch").values(enabled=False))
                _reconcile_browser_successors(db, "terminal-watch")

            with writer.connect() as db:
                disable(db)
                _project_for_test(state, connection)
                assert connection.verified_hold_id == hold_id
                db.rollback()
            _project_for_test(state, connection)
            assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
            peer.send({"type": "ping", "seq": 1})
            assert peer.receive() == {"type": "pong", "seq": 1}
            with writer.begin() as db:
                disable(db)
            with _handover_query_plans() as plans:
                _project_for_test(state, connection)
            assert plans and all("browser_handover_grants" in line and "(id=?)" in line for line in plans)
            assert peer.receive() == _ended_frame(grant)
    finally:
        writer.dispose()


@pytest.mark.parametrize("entry", ["finish", "resume"])
def test_committed_end_fast_paths_find_any_attachment_field(account_socket, monkeypatch, entry):
    from storage import browser_handover_grants as grants

    state = account_socket
    _no_background_tick(monkeypatch)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        grant = browser_channel._read_grant(hold_id=hold_id)
        connection, = state.service._by_device.values()
        field = "verified_hold_id" if entry == "finish" else "retained_hold_id"
        for other in browser_channel._ACCOUNT_HOLD_FIELDS:
            if other != field:
                state.client.portal.call(setattr, connection, other, None)
        if entry == "finish":
            state.client.portal.call(state.service.finish_turn, caller)
        else:
            from storage.models import run_definitions

            _active_watch_successor(state, caller, hold_id)
            with settings_writer() as db:
                # The receiving Turn is the first reconciler to observe the ineligible Watch.
                db.execute(run_definitions.update().where(run_definitions.c.id == "terminal-watch").values(enabled=False))
                assert grants.find(db, hold_id=hold_id)["ended_reason"] is None
            successor = replace(caller, turn_id="reply-turn")
            reply_id = _accept_reply(successor, successor.turn_id)
            state.client.portal.call(_start_snapshot_turn, state, successor)

            async def resume():
                await state.service.resume_reply(caller.session_id, successor.turn_id, role="steer", delivery_ids=(reply_id,))

            state.client.portal.call(resume)
        assert peer.receive() == _ended_frame(grant)
        _project_for_test(state, connection)
        peer.send({"type": "ping", "seq": 1})
        assert peer.receive() == {"type": "pong", "seq": 1}


def test_online_archive_notifies_the_original_connection_before_next_offer(account_socket, monkeypatch):
    state = account_socket
    _no_background_tick(monkeypatch)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        grant = browser_channel._read_grant(hold_id=hold_id)
        connection, = state.service._by_device.values()
        successor = replace(caller, session_id="another-session", turn_id="another-turn")
        with settings_writer() as db:
            workbench_sessions_service.archive_session(db, caller.session_id)
            _create_session(db, successor.session_id)
        state.client.portal.call(_start_snapshot_turn, state, successor)
        request = _request_handover(state, successor)
        assert peer.receive() == _ended_frame(grant)
        offer = peer.receive()
        assert offer["request_id"] == request["request_id"]
        assert _click_offer(peer, offer)["code"] == "accepted"
        assert state.service._by_device[connection.admission.link.device_id] is connection


def test_late_end_keeps_the_new_hold_and_its_pending_snapshot(account_socket, monkeypatch):
    state = account_socket
    _no_background_tick(monkeypatch)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        grant = browser_channel._read_grant(hold_id=hold_id)
        connection, = state.service._by_device.values()
        state.client.portal.call(state.service.finish_turn, caller)
        assert peer.receive() == _ended_frame(grant)
        next_caller = replace(caller, turn_id="next-snapshot-turn")
        state.client.portal.call(_start_snapshot_turn, state, next_caller)
        _request_handover(state, next_caller)
        new_hold = _click_offer(peer, peer.receive())["hold_id"]
        assert _recover(peer, hold_id=new_hold)["code"] == "attached"
        snapshot = state.client.portal.start_task_soon(_snapshot_call, state, next_caller, new_hold)
        frame = peer.receive()
        state.client.portal.call(setattr, connection, "predecessor_hold_id", hold_id)
        _project_for_test(state, connection)
        assert peer.receive() == _ended_frame(grant)
        assert connection.recovered_hold_id == new_hold
        peer.send(_snapshot_reply(frame, "ok", snapshot="Synthetic page"))
        assert snapshot.result(timeout=3)["snapshot"] == "Synthetic page"


def test_successor_reconciliation_seeks_only_the_affected_grants(account_socket):
    from config.paths import get_sqlite_state_path
    from storage.background import SQLiteBackgroundTaskStore
    from storage import browser_handover_grants as grants
    from storage.models import browser_handover_grants, browser_handover_successors, run_definitions

    state = account_socket
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
    armed = "2026-12-17T00:00:00+00:00"
    with settings_writer() as db:
        db.execute(run_definitions.insert().values(
            id="fixture-watch", definition_type="watch", enabled=True, session_policy="existing",
            session_id=caller.session_id, created_at=armed, updated_at=armed, last_started_at=armed,
            metadata_json=json.dumps({"resource_user_context": caller.resource_user_context}),
        ))
    assert state.client.portal.call(state.service.register_continuation, caller, hold_id, "fixture-watch") is None
    with settings_writer() as db:
        grant = dict(grants.find(db, hold_id=hold_id))
        grants.create(db, {
            **grant, "id": "other-hold", "request_id": "other-request", "device_id": "other-device",
            "owner_turn_id": "other-turn",
        })
        db.execute(browser_handover_grants.insert(), [
            {**grant, "id": f"ended-{i}", "request_id": f"ended-request-{i}", "owner_turn_id": f"ended-turn-{i}",
             "ended_reason": "round_finished", "ended_at": 1}
            for i in range(40)
        ])
        db.execute(browser_handover_successors.insert().values(
            hold_id="other-hold", definition_id="unrelated-watch", reference="{}",
        ))
    with _handover_query_plans() as settle_plan:
        with settings_writer() as db:
            assert message_deliveries.terminalize_turn(
                db, caller.turn_id, outcome="completed", settled_by=None, evidence_kind="native_terminal",
            )["changed"]
    assert any("ix_browser_handover_grants_owner (owner_turn_id=? AND ended_reason=?)" in s for s in settle_plan)
    with _handover_query_plans() as finish_plan:
        state.client.portal.call(state.service.finish_turn, caller)
    assert any("ix_browser_handover_grants_owner (owner_turn_id=?)" in s for s in finish_plan)
    store = SQLiteBackgroundTaskStore(get_sqlite_state_path())
    with _handover_query_plans() as disable_plan:
        assert store.set_definition_enabled("fixture-watch", False)
    assert any("ix_browser_handover_successors_definition (definition_id=?)" in s for s in disable_plan)
    with devices._preflight_read() as db:
        assert grants.find(db, hold_id=hold_id)["ended_reason"] == "round_finished"
        other = grants.find(db, hold_id="other-hold")
        assert (other["ended_reason"], other["wait_started_at"], other["revision"]) == (None, None, grant["revision"])
        assert db.scalar(select(func.count()).select_from(browser_handover_grants).where(
            browser_handover_grants.c.id.like("ended-%"),
            browser_handover_grants.c.revision == grant["revision"],
        )) == 40
        assert list(db.scalars(select(browser_handover_successors.c.hold_id))) == ["other-hold"]


@pytest.mark.parametrize("paired_config", ["personal", "organization"], indirect=True)
@pytest.mark.parametrize("kind", ["watch", "task"])
def test_registered_handover_follows_the_harness_produced_run(account_socket, monkeypatch, kind, paired_config):
    from config.paths import get_sqlite_state_path
    from core import scheduled_tasks_store, task_execution_store, watches as watches_module
    from core.scheduled_tasks import ScheduledTaskService
    from core.scheduled_tasks_store import ScheduledTaskStore
    from core.task_execution_store import TaskExecutionStore
    from core.watches import ManagedWatchService, ManagedWatchStore
    from storage.background import SQLiteBackgroundTaskStore, attach_agent_run_delivery_in_connection

    state = account_socket
    local = paired_config.remote_access.vibe_cloud.instance_kind == "personal"
    if local:
        monkeypatch.setattr(devices, "live_owner", lambda _: {
            "id": state.claims["instance_id"], "owner_subject": state.claims["sub"],
        })
    database = get_sqlite_state_path()

    def open_store(**kwargs):
        return SQLiteBackgroundTaskStore(database, **kwargs)

    # The test app has already initialized this database. Bind the fixture stores
    # directly so their constructors do not race the app's startup import probe.
    for module in (task_execution_store, scheduled_tasks_store, watches_module):
        monkeypatch.setattr(module, "SQLiteBackgroundTaskStore", open_store)
    requests = TaskExecutionStore()
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller = replace(_account_caller(state), is_remote=False, resource_user_context=None) if local else None
        caller, hold_id = _activate_snapshot_hold(state, peer, caller)
        if local:
            grant = browser_channel._read_grant(hold_id=hold_id)
            assert grant["binding_id"] != remote_access.device_binding(paired_config)
        _accept_reply(caller, caller.turn_id)
        connection, = state.service._by_device.values()
        owner = None if local else connection.admission.account.authority
        if kind == "watch":
            watches = ManagedWatchStore()
            definition = watches.add_watch(
                name="Synthetic handover continuation", session_key="", session_id=caller.session_id,
                command=["true"], shell_command=None, prefix=None, cwd=None, mode="once",
                timeout_seconds=5, lifetime_timeout_seconds=0, retry_exit_codes=[75], retry_delay_seconds=1,
                post_to=None, deliver_key=None, message="Resume the synthetic test", user_context=owner,
            )
            with _handover_query_plans() as cycle_plan:
                assert watches.mark_cycle_start(definition.id)
            assert any("ix_browser_handover_successors_definition (definition_id=?)" in s for s in cycle_plan)
        else:
            tasks = ScheduledTaskStore()
            definition = tasks.add_task(
                session_key="", session_id=caller.session_id, session_policy="existing",
                prompt="Resume the synthetic test", schedule_type="at",
                run_at="2030-01-01T09:00:00+00:00", timezone_name="UTC", user_context=owner,
            )
        async def register():
            return await state.request("agent", {
                "verb": "continue-with", "target": hold_id, "occurrence_id": definition.id, "caller_env": caller.to_env(),
            })

        with _handover_query_plans() as register_plan:
            assert state.client.portal.call(register)["code"] == "continuation_registered"
        assert any("device_channel_links" in s and "(epoch=?)" in s for s in register_plan)
        assert any("device_channel_observations" in s and "(binding=? AND instance_id=?)" in s for s in register_plan)
    with settings_writer() as db:
        assert message_deliveries.terminalize_turn(
            db, caller.turn_id, outcome="completed", settled_by=None, evidence_kind="native_terminal",
        )["changed"]
    state.client.portal.call(state.service.finish_turn, caller)
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    if kind == "watch":
        service = ManagedWatchService(SimpleNamespace(), store=watches, request_store=requests)
        with _handover_query_plans() as fire_plan:
            assert service._commit_cycle_result(
                watches.get_watch(definition.id), exit_code=0, error=None, event_detected=True, disable=True,
                hook_outcome="event", prompt="Synthetic event",
            )
        assert any("ix_browser_handover_successors_definition (definition_id=?)" in s for s in fire_plan)
    else:
        service = ScheduledTaskService(SimpleNamespace(platform_settings_managers={}), store=tasks, request_store=requests)
        service._job_ids[definition.id] = "test-at-job"
        with _handover_query_plans():
            state.client.portal.call(
                service._run_task, definition.id, definition.run_at, definition.timezone, definition.updated_at, "test-at-job",
            )
    run, = [item for item in requests.list_pending() if item.task_id == definition.id]
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] is None
    with _handover_query_plans():
        assert requests.claim(run.id) is not None
    claimant = replace(caller, turn_id="actual-harness-claimant", run_id=run.id)
    state.client.portal.call(_start_snapshot_turn, state, claimant)
    receipt = _accept_reply(claimant, claimant.turn_id, source="harness")
    with settings_writer() as db:
        assert attach_agent_run_delivery_in_connection(
            db, run.id, session_id=caller.session_id, delivery_id=receipt,
        )

    async def resume():
        await state.service.resume_reply(caller.session_id, claimant.turn_id, role="steer", delivery_ids=(receipt,))

    with _handover_query_plans() as resume_plan:
        state.client.portal.call(resume)
    assert any("device_channel_links" in s and "(epoch=?)" in s for s in resume_plan)
    row = browser_channel._read_grant(hold_id=hold_id)
    assert row["owner_turn_id"] == claimant.turn_id and row["ended_reason"] is None
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False,
        }


@pytest.mark.parametrize("paired_config", ["personal"], indirect=True)
@pytest.mark.parametrize("lost", ["revoked", "missing-link", "link-instance", "link-pairing", "link-device",
                                  "observation-subject", "observation-pairing"])
def test_local_successor_requires_the_original_registry_link(account_socket, monkeypatch, paired_config, lost):
    from storage import browser_handover_grants as grants
    from storage.models import device_channel_links, device_channel_observations, run_definitions

    state = account_socket
    monkeypatch.setattr(devices, "live_owner", lambda _: {
        "id": state.claims["instance_id"], "owner_subject": state.claims["sub"],
    })
    caller = replace(_account_caller(state), is_remote=False, resource_user_context=None)
    with _connect_http(state) as stream:
        caller, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key), caller)
        _accept_reply(caller, caller.turn_id)
    armed = "2026-12-17T00:00:00+00:00"
    with settings_writer() as db:
        db.execute(run_definitions.insert().values(
            id="local-watch", definition_type="watch", enabled=True, session_policy="existing",
            session_id=caller.session_id, created_at=armed, updated_at=armed, last_started_at=armed,
            metadata_json="{}",
        ))
    state.client.portal.call(state.service.register_continuation, caller, hold_id, "local-watch")
    with settings_writer() as db:
        grant = grants.find(db, hold_id=hold_id)
        assert grants.has_pending_successor(db, grant)
        link = device_channel_links
        observation = device_channel_observations
        exact_link = link.c.epoch == grant["link_epoch"]
        exact_observation = (observation.c.binding == remote_access.device_binding(paired_config)) & (
            observation.c.instance_id == grant["instance_id"]
        )
        if lost == "missing-link":
            db.execute(link.delete().where(exact_link))
        elif lost.startswith("observation-"):
            field = {"observation-subject": "subject", "observation-pairing": "pairing_epoch"}[lost]
            db.execute(observation.update().where(exact_observation).values(**{field: "changed"}))
        else:
            changed = {
                "revoked": {"revoked_at": 1}, "link-instance": {"instance_id": "different-instance"},
                "link-pairing": {"pairing_epoch": "different-epoch"}, "link-device": {"device_id": "different-device"},
            }[lost]
            db.execute(link.update().where(exact_link).values(**changed))
        assert message_deliveries.terminalize_turn(
            db, caller.turn_id, outcome="completed", settled_by=None, evidence_kind="native_terminal",
        )["changed"]
        assert grants.find(db, hold_id=hold_id)["ended_reason"] == "round_finished"


@pytest.mark.parametrize(
    ("outcome", "settled_by", "evidence_kind", "control_mode", "will_park"),
    [
        ("failed", None, "restart_runtime_missing", None, True),
        ("failed", None, "restart_runtime_missing", "stop_only", False),
        ("failed", None, "restart_runtime_missing", "pending-state-only", False),
        ("failed", None, "restart_runtime_missing", "replace", False),
        ("canceled", "stopped", "native_terminal", None, False),
        ("completed", None, "native_terminal", None, False),
    ],
    ids=["restart", "stop-before-restart", "pending-state-without-mode", "replace-before-restart", "stop", "finish"],
)
def test_restart_only_parks_the_exact_accepted_owner(
    account_socket, outcome, settled_by, evidence_kind, control_mode, will_park,
):
    from storage import browser_handover_grants as grants

    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, peer)
        _accept_reply(caller, caller.turn_id)
    with settings_writer() as db:
        grant = dict(grants.find(db, hold_id=hold_id))
        other = {**grant, "id": "other-hold", "request_id": "other-request", "device_id": "other-device",
                 "owner_turn_id": "other-turn"}
        grants.create(db, other)
        turn = message_deliveries.get_turn(db, caller.turn_id)
        if control_mode is not None:
            control = {"control_mode": None if control_mode == "pending-state-only" else control_mode,
                       "control_state": "pending"}
            if control_mode == "replace":
                successor = message_deliveries.enqueue_queued(
                    db, scope_id=None, session_id=caller.session_id, text="Replace this turn",
                )
                message_deliveries.insert_turn(
                    db, turn_id="replacement", session_id=caller.session_id, initial_delivery_id=successor["id"],
                    state="waiting", backend="fixture",
                )
                control.update(control_successor_delivery_id=successor["id"], control_successor_turn_id="replacement")
            message_deliveries.cas_turn(
                db, caller.turn_id, expected_version=turn["version"], expected_states=("active",),
                values=control,
            )
        terminal = message_deliveries.terminalize_turn(
            db, caller.turn_id, outcome=outcome, settled_by=settled_by, evidence_kind=evidence_kind,
        )
        assert terminal["changed"]
        assert dict(grants.find(db, hold_id="other-hold")) == other
    settled = browser_channel._read_grant(hold_id=hold_id)
    if not will_park:
        assert settled["ended_reason"] == "round_finished"
        return
    assert settled["ended_reason"] is None and settled["wait_started_at"] is not None
    state.client.portal.call(state.live_turns.discard, (caller.session_id, caller.turn_id))
    next_caller = replace(caller, turn_id="after-restart")
    state.client.portal.call(_start_snapshot_turn, state, next_caller)
    with pytest.raises(MobileError, match="hold_inactive"):
        state.client.portal.call(_snapshot_call, state, next_caller, hold_id)
    accepted = _accept_reply(next_caller, next_caller.turn_id)

    async def resume():
        await state.service.resume_reply(caller.session_id, next_caller.turn_id, role="steer", delivery_ids=(accepted,))

    state.client.portal.call(resume)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False,
        }
    assert browser_channel._read_grant(hold_id=hold_id)["owner_turn_id"] == next_caller.turn_id


def test_transient_authority_failure_pauses_work_on_the_live_stream(account_socket, monkeypatch):
    state = account_socket
    monkeypatch.setattr(browser_channel, "ACCOUNT_RECHECK_LEAD", browser_channel.ACCOUNT_ACTIVE_MAX_AGE)
    monkeypatch.setattr(browser_channel, "ACCOUNT_RETRY_DELAY", 0.01)
    first = threading.Event()
    second = threading.Event()
    checked = threading.Event()
    refresh = browser_account_channel.refresh_browser_account
    checks = 0

    def controlled_refresh(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 1:
            assert first.wait(5)
            raise MobileError("authorization_unavailable", 503)
        if checks == 2:
            checked.set()
            assert second.wait(5)
            monkeypatch.setattr(browser_channel, "ACCOUNT_RECHECK_LEAD", 0)
        return refresh(*args, **kwargs)

    monkeypatch.setattr(browser_account_channel, "refresh_browser_account", controlled_refresh)
    credential = _encoded(bytes(range(32)))
    try:
        with _connect_http(state) as stream:
            peer = _NoiseClient(stream, state.key)
            _link(peer, state, credential)
            peer.send({"type": "authenticate", "credential": credential})
            assert peer.receive() == {"type": "ready"}
            caller, offer = _recovery_offer(state, peer)
            _accept_for_recovery(peer, offer)
            hold_id = peer.receive()["hold_id"]
            assert _recover(peer, hold_id=hold_id)["code"] == "attached"
            pending = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
            frame = peer.receive()
            assert frame["type"] == "browser.read"
            first.set()
            assert peer.receive() == {"type": "hold.recovery", "code": "pending", "hold_id": hold_id}
            assert checked.wait(2)
            with pytest.raises(MobileError, match="connection_interrupted"):
                pending.result(timeout=2)
            peer.send({"type": "ping", "seq": 1})
            assert peer.receive() == {"type": "pong", "seq": 1}
            peer.send(_snapshot_reply(frame, "ok", snapshot="Late fixture"))
            with pytest.raises(MobileError, match="authorization_unavailable"):
                _request_handover(state, caller)
            second.set()
            assert peer.receive() == {
                "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False,
            }
            new_read = state.client.portal.start_task_soon(_snapshot_call, state, caller, hold_id)
            fresh = peer.receive()
            assert fresh["operation_id"] != frame["operation_id"]
            peer.send(_snapshot_reply(fresh, "ok", snapshot="Fresh fixture"))
            assert new_read.result(timeout=2)["snapshot"] == "Fresh fixture"
    finally:
        first.set()
        second.set()


@pytest.mark.parametrize("lose_reply", [False, True], ids=["confirmed", "lost-acceptance"])
def test_account_handover_recovers_once_on_same_link_replacement(account_socket, lose_reply):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as first:
        old = _NoiseClient(first, state.key)
        _link(old, state, credential)
        old.send({"type": "authenticate", "credential": credential})
        assert old.receive() == {"type": "ready"}
        caller, offer = _recovery_offer(state, old)
        _accept_for_recovery(old, offer)
        accepted = old.receive()
        assert accepted["code"] == "accepted"
        hold_id = accepted["hold_id"]
        if not lose_reply:
            assert _recover(old, hold_id=hold_id)["code"] == "attached"
        with _connect_http(state) as second:
            peer = _NoiseClient(second, state.key)
            peer.send({"type": "authenticate", "credential": credential})
            assert peer.receive() == {"type": "ready"}
            proof = {"request_id": offer["request_id"]} if lose_reply else {"hold_id": hold_id}
            assert _recover(peer, **proof) == {
                "type": "hold.recovery", "code": "attached", "hold_id": hold_id, "waiting_for_user": False,
            }
            state.client.portal.call(first.disconnected.set)
            status = state.client.portal.call(state.service.status, caller, offer["request_id"])
            assert status["hold_id"] == hold_id
            peer.send({"type": "ping", "seq": 1})
            assert peer.receive() == {"type": "pong", "seq": 1}


@pytest.mark.parametrize("proof", ["missing", "wrong", "unknown-request"])
def test_recovery_requires_positive_proof_of_original_consent(account_socket, proof):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _link(peer, state, credential)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        _, offer = _recovery_offer(state, peer)
        _accept_for_recovery(peer, offer)
        accepted = peer.receive()
        assert accepted["code"] == "accepted"
        recovery = {"type": "hold.recover", "state": "present", "hold_id": accepted["hold_id"]}
        if proof != "missing":
            recovery["consent_nonce"] = _encoded(bytes(32)) if proof == "wrong" else _RECOVERY_NONCE
        if proof == "unknown-request":
            del recovery["hold_id"]
            recovery["request_id"] = "bhreq_" + "0" * 32
        peer.send(recovery)
        expected = {"type": "error", "code": "invalid_frame"} if proof == "missing" else {
            "type": "hold.recovery", "code": "ended",
        }
        assert peer.receive() == expected
        assert _recover(peer, hold_id=accepted["hold_id"])["code"] == "attached"


@pytest.mark.parametrize("nonce_matches", [False, True])
def test_offline_take_back_checks_a_promoted_handover_nonce(account_socket, nonce_matches):
    state = account_socket
    with _connect_http(state) as stream:
        _, hold_id = _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": _encoded(bytes(range(32)))})
        assert peer.receive() == {"type": "ready"}
        peer.send({"type": "hold.take_back", "hold_id": hold_id, "reason": "taken_back",
                   "consent_nonce": _RECOVERY_NONCE if nonce_matches else _encoded(bytes(32))})
        grant = browser_channel._read_grant(hold_id=hold_id)
        assert peer.receive() == (_ended_frame(grant, "taken_back") if nonce_matches else {"type": "hold.ended"})
        peer.send({"type": "ping", "seq": 1})
        assert peer.receive() == {"type": "pong", "seq": 1}
        assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == ("taken_back" if nonce_matches else None)


@pytest.mark.parametrize("dispatch", ["before", "after", "timeout"])
def test_snapshot_interrupt_or_wait_does_not_replay_a_dispatched_read(account_socket, monkeypatch, dispatch):
    state = account_socket
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        _link(peer, state, credential)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        caller, offer = _recovery_offer(state, peer)
        _accept_for_recovery(peer, offer)
        hold_id = peer.receive()["hold_id"]
        assert _recover(peer, hold_id=hold_id)["code"] == "attached"

        async def read():
            return await _snapshot_call(state, caller, hold_id)

        if dispatch == "after":
            old_read = state.client.portal.start_task_soon(read)
            old_frame = peer.receive()
            assert old_frame["type"] == "browser.read"
    if dispatch == "timeout":
        monkeypatch.setattr(browser_channel, "SNAPSHOT_RECONNECT_WAIT", 0.01)
    if dispatch == "after":
        with pytest.raises(MobileError, match="connection_interrupted"):
            old_read.result(timeout=2)
    else:
        pending = state.client.portal.start_task_soon(read)
    if dispatch == "timeout":
        with pytest.raises(MobileError, match="browser_offline"):
            pending.result(timeout=2)
        state.client.portal.call(state.service.wait_for_user, caller, hold_id)
        state.client.portal.call(state.service.finish_turn, caller)
    with _connect_http(state) as stream:
        peer = _NoiseClient(stream, state.key)
        peer.send({"type": "authenticate", "credential": credential})
        assert peer.receive() == {"type": "ready"}
        assert _recover(peer, hold_id=hold_id) == {
            "type": "hold.recovery", "code": "attached", "hold_id": hold_id,
            "waiting_for_user": dispatch == "timeout",
        }
        if dispatch == "before":
            frame = peer.receive()
            assert frame["type"] == "browser.read" and frame["hold_id"] == hold_id
            peer.send(_snapshot_reply(frame, "ok", snapshot="Synthetic recovery fixture"))
            assert pending.result(timeout=2)["snapshot"] == "Synthetic recovery fixture"
        else:
            if dispatch == "after":
                peer.send(_snapshot_reply(old_frame, "ok", snapshot="stale"))
            peer.send({"type": "ping", "seq": 1})
            assert peer.receive() == {"type": "pong", "seq": 1}
