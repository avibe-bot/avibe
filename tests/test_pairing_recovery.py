"""Pairing recovery contracts through real config and binding consumers."""

from __future__ import annotations

import ipaddress
import inspect
import json
import multiprocessing
import os
from pathlib import Path
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import RemoteAccessConfig, V2Config
from storage import remote_access_authorization_service
from tests import hang_guard
from tests._fast_sqlite_fixture import memoize_migration_policy
from tests.test_remote_access_vibe_cloud import _config
from tests.ui_server_test_helpers import csrf_headers
from vibe import api, cli, remote_access, ui_server


@pytest.fixture(scope="module", autouse=True)
def _memoize_migration_policy():
    with memoize_migration_policy():
        yield


def _response(instance_id="inst_A"):
    return {
        "instance_id": instance_id,
        "client_id": "fixture-client",
        "issuer": "https://backend.test",
        "authorization_endpoint": "https://backend.test/oauth/authorize",
        "token_endpoint": "https://backend.test/oauth/token",
        "jwks_uri": "https://backend.test/jwks.json",
        "public_url": "https://fixture.avibe.bot",
        "redirect_uri": "https://fixture.avibe.bot/auth/callback",
        "tunnel_token": f"fixture-tunnel-{instance_id}",
        "instance_secret": f"fixture-secret-{instance_id}",
        "instance_kind": "personal",
    }


_address_opens = remote_access.address_opens


def address_answers(monkeypatch, *answers):
    """The real question to the public address, with what Cloudflare answers, the last one from then on: a status, an
    exception, or a call. ``pairing_host`` has it answer at once. Gives back the addresses that were asked."""
    asked = []

    class Outside:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, url, *, timeout, allow_redirects, headers):
            assert 0 < timeout <= 5 and allow_redirects is False and headers == {"Cache-Control": "no-cache"}
            asked.append(url)
            answer = answers[min(len(asked), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            said = remote_access.requests.Response()
            said.status_code = answer() if callable(answer) else answer
            said.raw = SimpleNamespace(close=lambda: None, release_conn=lambda: None)
            return said

    monkeypatch.setattr(remote_access, "address_opens", _address_opens)
    monkeypatch.setattr(remote_access, "_public_probe_session", Outside)
    monkeypatch.setattr(remote_access, "_ADDRESS_PAUSE_SECONDS", 0.01)
    return asked


@pytest.fixture
def pairing_host(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access = RemoteAccessConfig()
    config.save()
    monkeypatch.setattr(
        remote_access, "_resolve_pairing_backend_addresses",
        lambda host, port: (ipaddress.ip_address("93.184.216.34"),),
    )
    calls = []

    def redeem(url, payload, **kwargs):
        calls.append((url, payload["pairing_key"]))
        return _response("inst_B" if payload["pairing_key"] == "key_B" else "inst_A")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    monkeypatch.setattr(remote_access, "start", lambda config: {"ok": True, "running": True})
    monkeypatch.setattr(
        remote_access, "status",
        lambda config=None, **kwargs: {"ok": True, "paired": True, "running": True},
    )
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_how: True)
    monkeypatch.setattr(remote_access, "address_opens", lambda **_how: True)
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: "running")
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    return tmp_path, calls


def _fail_config_publication_once(monkeypatch):
    import config.v2_config as config_module

    original = config_module.write_atomic
    remaining = [1]

    def write(path, content, **kwargs):
        if Path(path) == paths.get_config_path() and remaining[0]:
            remaining[0] -= 1
            raise OSError("fixture config publication failure")
        return original(path, content, **kwargs)

    monkeypatch.setattr(config_module, "write_atomic", write)


def _clear_identity():
    return {
        key: ""
        for key in _response()
    } | {
        "enabled": False,
        "backend_url": "",
        "session_secret": "",
    }


class _ThreadRedeemGate:
    """Hold one worker thread inside redeem until the test has acted.

    Every wait ends on a state change -- the worker reached redeem, or its
    ``pair`` returned or raised -- never on a guess of how long setup takes.
    """

    def __init__(self):
        self._events = queue.SimpleQueue()
        self._release = threading.Event()
        self.result = None

    def hold(self):
        """Called by the worker's redeem stub."""
        self._events.put("entered")
        self._release.wait()

    def start(self, *args):
        def run():
            try:
                self.result = remote_access.pair(*args)
            finally:
                self._events.put("finished")

        self._worker = threading.Thread(target=run, daemon=True)
        self._worker.start()
        return self

    def wait_entered(self):
        event = hang_guard.get(self._events, "the pairing worker to reach redeem")
        assert event == "entered", "pair() finished before it reached redeem"

    def finish(self):
        self._release.set()
        hang_guard.join(self._worker, "the released pairing worker to finish")
        return self.result


class _ProcessRedeemGate:
    """The cross-process counterpart: a pipe for "entered", the sentinel for death."""

    def __init__(self, ctx):
        self._ctx = ctx
        self._entered_reader, self._entered_writer = ctx.Pipe(duplex=False)
        self._release = ctx.Event()

    def hold(self):
        """Called by the child's redeem stub."""
        self._entered_writer.send(True)
        self._release.wait()

    def start(self, target, *args):
        self._worker = self._ctx.Process(target=target, args=args, daemon=True)
        self._worker.start()
        return self._worker

    def wait_entered(self):
        ready = hang_guard.ready(
            [self._entered_reader, self._worker.sentinel], "the pairing child to reach redeem or exit"
        )
        assert self._entered_reader in ready, (
            f"worker exited with {self._worker.exitcode} before it reached redeem"
        )

    def finish(self):
        self._release.set()
        hang_guard.join(self._worker, "the released pairing child to exit")
        return self._worker


def _write_child_result(path, result):
    path.write_text(json.dumps(result), encoding="utf-8")


def _child_pair(pairing_key, backend_url, result_path):
    try:
        _write_child_result(result_path, remote_access.pair(pairing_key, backend_url))
    except BaseException as exc:
        _write_child_result(result_path, {
            "child_exception": type(exc).__name__,
            "detail": str(exc),
        })


def _child_resume(ready, start, result_path):
    try:
        ready.send(True)
        start.wait()
        _write_child_result(result_path, remote_access.pair("", ""))
    except BaseException as exc:
        _write_child_result(result_path, {
            "child_exception": type(exc).__name__,
            "detail": str(exc),
        })


def _fork_context():
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("cross-process pairing controls require fork")
    return multiprocessing.get_context("fork")


def _save_paired_identity(instance_id="existing"):
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    for field, value in _response(instance_id).items():
        if hasattr(cloud, field):
            setattr(cloud, field, value)
    cloud.backend_url = "https://backend.test"
    cloud.session_secret = f"session-{instance_id}"
    cloud.enabled = True
    config.save()
    return V2Config.load()


@pytest.mark.parametrize("break_fence", [False, True])
def test_direct_pairing_fences_source_before_config_publication(pairing_host, monkeypatch, break_fence):
    from core import device_channel_release
    from core.mobile_health_contract import MobileError
    from vibe import browser_channel_custody as custody, browser_channel_identity as identity

    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    original = V2Config.load()
    epoch = identity.pairing_epoch(original)
    assert not identity._key_path().exists()
    from storage import device_registry

    if break_fence:
        with monkeypatch.context() as patch:
            def refuse(*args, **kwargs):
                raise OSError("fixture retirement transaction unavailable")

            patch.setattr(device_registry, "retire_binding", refuse)
            assert remote_access.pair("key_B", "https://backend.test")["error"] == "pairing_save_failed_after_redeem"
        assert identity.pairing_epoch(V2Config.load()) == epoch
        assert not identity._pairing_retired(epoch=epoch, binding=remote_access.device_binding(original))
        assert remote_access.pair("", "")["ok"]
    else:
        _fail_config_publication_once(monkeypatch)
        assert remote_access.pair("key_B", "https://backend.test")["error"] == "pairing_save_failed_after_redeem"
        assert identity.pairing_epoch(V2Config.load()) == epoch
        assert identity._pairing_retired(epoch=epoch)
        assert remote_access.pair("", "")["ok"]
    assert identity.pairing_epoch(V2Config.load()) != epoch
    assert not identity._key_path().exists()
    # Restore just the config, as may happen independently of the browser key slot.
    original.save()
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(custody, "provision", lambda *args: pytest.fail("Retired epoch reached avault"))
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())


def test_replacing_an_off_pairing_keeps_it_off_across_recovery(pairing_host, monkeypatch):
    _, calls = pairing_host
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    monkeypatch.setattr(remote_access, "start", lambda *_: pytest.fail("recovery enabled remote access"))
    _fail_config_publication_once(monkeypatch)
    failed = remote_access.pair("key_B", "https://backend.test")
    assert failed["error"] == "pairing_save_failed_after_redeem"
    record, error = remote_access._read_pending_pairing_record()
    assert not error and record["target_identity"]["enabled"] is False
    assert remote_access.pair("", "")["ok"]
    cloud = V2Config.load().remote_access.vibe_cloud
    assert not cloud.enabled and cloud.instance_id == "inst_B"
    assert [key for _, key in calls] == ["key_A", "key_B"]


@pytest.mark.parametrize('preference', ['off', 'on', 'stop-before-replay'])
def test_publication_preserves_real_connector_request(pairing_host, monkeypatch, preference):
    assert remote_access.pair('key_A', 'https://backend.test')['ok']
    cfg = V2Config.load()
    requested = remote_access._connector_requested_path()
    requested.touch()  # this paired fixture substitutes the initial connector start
    monkeypatch.setattr(remote_access, '_stop_connector', lambda *_: {'ok': True})
    monkeypatch.setattr(remote_access, '_record_device_access_switch', lambda *_: None)
    starts = []
    monkeypatch.setattr(remote_access, '_ensure_cloudflared_pin', lambda *_: None)
    def start(_, *, record_request, **kw):
        starts.append(record_request)
        return {'ok': True}
    monkeypatch.setattr(remote_access, '_start', start)
    monkeypatch.setattr(remote_access, 'start', lambda *_: pytest.fail('must not write back the user switch'))
    if preference == 'off':
        assert remote_access.stop(cfg)['ok']
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair('key_B', 'https://backend.test')['error'] == 'pairing_save_failed_after_redeem'
    if preference == 'stop-before-replay':
        assert remote_access.stop(cfg)['ok']
    result = remote_access.pair('', '')
    assert result['ok'] and ('start' in result) == (preference == 'on')
    assert starts == ([False] if preference == 'on' else [])
    assert requested.is_file() == (preference == 'on')
    cloud = V2Config.load().remote_access.vibe_cloud
    assert cloud.enabled and cloud.instance_id == 'inst_B'


def test_recovery_really_saves_credentials_and_binding(pairing_host, monkeypatch):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    first = remote_access.pair("key_A", "https://backend.test")
    assert first["error"] == "pairing_save_failed_after_redeem"
    journal = root / "state/pending-pairing.json"
    assert journal.is_file()
    if not sys.platform.startswith("win"):
        assert journal.stat().st_mode & 0o777 == 0o600
    assert V2Config.load().remote_access.vibe_cloud.instance_id == ""

    # Repairing an unrelated setting must not throw away redeemed credentials.
    api.save_config({"ui": {"setup_port": 5124}}, validate_remote_access_network=False)
    assert remote_access.pair("", "")["ok"]
    saved = V2Config.load().remote_access.vibe_cloud
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert saved.instance_id == binding["instance_id"] == "inst_A"
    assert saved.instance_secret == _response()["instance_secret"]
    assert saved.tunnel_token == _response()["tunnel_token"]
    assert saved.session_secret
    assert not journal.exists()
    assert len(calls) == 1


@pytest.mark.parametrize("failure_point", ["save", "retire"])
def test_http_failure_reload_and_keyless_recovery_keep_redeemed_credentials(
    pairing_host, monkeypatch, failure_point,
):
    root, calls = pairing_host
    journal = root / "state/pending-pairing.json"
    if failure_point == "save":
        _fail_config_publication_once(monkeypatch)
    else:
        unlink = Path.unlink
        fail_once = [True]

        def fail_retirement_once(path, *args, **kwargs):
            if path == journal and fail_once[0]:
                fail_once[0] = False
                raise OSError("fixture journal unlink failure")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_retirement_once)
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda: None)
    client = ui_server.app.test_client()
    first = client.post(
        "/api/remote-access/vibe-cloud/pair",
        json={"pairing_key": "key_A", "backend_url": "https://backend.test"},
        headers=csrf_headers(client),
    )
    assert first.status_code == 400
    assert first.get_json()["error"] == (
        "pairing_save_failed_after_redeem" if failure_point == "save" else "pairing_retirement_failed"
    )
    original = json.loads(journal.read_text())
    if failure_point == "retire":
        saved = V2Config.load().remote_access.vibe_cloud
        binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
        assert saved.instance_id == binding["instance_id"] == "inst_A"
    # A fresh HTTP consumer discovers recovery from durable state, not a response
    # object kept by the first caller. No key or credential is exposed by status.
    fresh = ui_server.app.test_client()
    projection = fresh.get("/api/remote-access/status").get_json()["pending_pairing"]
    assert projection == {
        "phase": "redeemed" if failure_point == "save" else "applied", "can_resume": True,
    }
    second = fresh.post(
        "/api/remote-access/vibe-cloud/pair",
        json={"pairing_key": ""},
        headers=csrf_headers(fresh),
    )
    assert second.status_code == 200
    saved = V2Config.load().remote_access.vibe_cloud
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert saved.instance_id == binding["instance_id"] == "inst_A"
    assert saved.session_secret == original["pairing"]["session_secret"]
    assert saved.instance_secret == original["pairing"]["instance_secret"]
    assert len(calls) == 1
    assert not journal.exists()
    assert fresh.get("/api/remote-access/status").get_json()["pending_pairing"] is None


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_pending_http_projection_and_replay_require_owner(pairing_host, monkeypatch, role):
    from vibe.authorization import AuthorizationContext
    from vibe.ui_server import g

    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    remote_access.pair("key_A", "https://backend.test")
    journal = root / "state/pending-pairing.json"
    before = journal.read_bytes()
    with ui_server.app.test_request_context("/api/remote-access/status"):
        g.authorization_context = AuthorizationContext(instance_role=role, is_remote=True)
        assert "pending_pairing" not in json.loads(ui_server.remote_access_status().body)
    with ui_server.app.test_request_context(
        "/api/remote-access/vibe-cloud/pair", method="POST", json={"pairing_key": ""},
    ):
        g.authorization_context = AuthorizationContext(instance_role=role, is_remote=True)
        _, status_code = ui_server.remote_access_vibe_cloud_pair()
        assert status_code == 403
    assert journal.read_bytes() == before
    assert len(calls) == 1


@pytest.mark.parametrize("phase", ["prepared", "revoked", "retirement_pending"])
def test_pending_status_projects_only_phase_and_action(pairing_host, phase):
    claim = remote_access._new_pairing_claim(V2Config.load(), "https://backend.test", "fixture")
    claim["phase"] = phase
    if phase == "retirement_pending":
        claim["retirement"] = {"kind": "definitive_redeem_failure", "error": "invalid_pairing_key"}
    remote_access._write_pending_pairing_record(claim)
    assert remote_access.pending_pairing_status(V2Config.load()) == {
        "phase": phase, "can_resume": phase == "retirement_pending",
    }
    remote_access._pending_pairing_path().write_text("{invalid")
    assert remote_access.pending_pairing_status(V2Config.load()) == {
        "phase": "invalid", "can_resume": False,
    }


@pytest.mark.parametrize("consumer", ["direct", "http", "cli"])
def test_keyless_config_read_failure_preserves_redeemed_recovery(
    pairing_host, monkeypatch, capsys, consumer,
):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    journal = root / "state/pending-pairing.json"
    original_record = journal.read_bytes()
    original_load = V2Config.load

    def fail_recovery_config_read(*args, **kwargs):
        if any(frame.function == "_persist_pairing_impl" for frame in inspect.stack()):
            raise PermissionError("fixture config read failure")
        return original_load(*args, **kwargs)

    monkeypatch.setattr(V2Config, "load", fail_recovery_config_read)
    if consumer == "direct":
        result = remote_access.pair("", "")
        assert result["error"] == "pairing_recovery_unavailable"
        assert "pairing" not in result or not result["pairing"].get("recoverable")
    elif consumer == "http":
        client = ui_server.app.test_client()
        response = client.post(
            "/api/remote-access/vibe-cloud/pair",
            json={"pairing_key": ""},
            headers=csrf_headers(client),
        )
        assert response.status_code == 400
        assert response.get_json()["error"] == "pairing_recovery_unavailable"
    else:
        monkeypatch.setattr(
            cli.getpass, "getpass",
            lambda prompt: pytest.fail("keyless recovery must not ask for another key"),
        )
        assert cli.cmd_remote_pair(SimpleNamespace(pairing_key=None)) == 1
        assert "Local pairing recovery could not start" in capsys.readouterr().err

    assert journal.read_bytes() == original_record
    assert len(calls) == 1
    monkeypatch.setattr(V2Config, "load", original_load)
    assert remote_access.pair("", "")["ok"]
    saved = V2Config.load().remote_access.vibe_cloud
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert saved.instance_id == binding["instance_id"] == "inst_A"
    assert saved.session_secret == json.loads(original_record)["pairing"]["session_secret"]
    assert not journal.exists()
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("phase", "identity", "can_resume"),
    [
        ("redeemed", "source", True),
        ("redeemed", "target", True),
        ("redeemed", "other", False),
        ("applied", "source", False),
        ("applied", "target", True),
        ("applied", "other", False),
    ],
)
def test_owner_status_advertises_only_identity_valid_recovery(
    pairing_host, monkeypatch, phase, identity, can_resume,
):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    journal = root / "state/pending-pairing.json"
    record = json.loads(journal.read_text(encoding="utf-8"))
    record["phase"] = phase
    remote_access._write_pending_pairing_record(record)
    if identity == "target":
        config = V2Config.load()
        for field, value in record["target_identity"].items():
            setattr(config.remote_access.vibe_cloud, field, value)
        config.save()
    elif identity == "other":
        _save_paired_identity("inst_B")

    original_record = journal.read_bytes()
    owner = ui_server.app.test_client()
    response = owner.get("/api/remote-access/status")
    assert response.status_code == 200
    assert response.get_json()["pending_pairing"] == {
        "phase": phase, "can_resume": can_resume,
    }
    assert journal.read_bytes() == original_record
    assert len(calls) == 1


def test_owner_status_does_not_offer_resume_without_readable_config(pairing_host, monkeypatch):
    root, _ = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    journal = root / "state/pending-pairing.json"
    original_record = journal.read_bytes()
    monkeypatch.setattr(ui_server, "_load_remote_access_config", lambda **_: None)

    response = ui_server.app.test_client().get("/api/remote-access/status")
    assert response.status_code == 200
    assert response.get_json()["pending_pairing"] == {
        "phase": "redeemed", "can_resume": False,
    }
    assert journal.read_bytes() == original_record


def test_cli_does_not_prompt_for_unrecoverable_pending_record(pairing_host, monkeypatch, capsys):
    root, _ = pairing_host
    journal = root / "state/pending-pairing.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text('{"schema_version": 1, "phase": "prepared"}', encoding="utf-8")

    monkeypatch.setattr(
        cli.getpass,
        "getpass",
        lambda prompt: pytest.fail("an existing pending operation must not prompt for a new key"),
    )
    result = cli.cmd_remote_pair(SimpleNamespace(
        pairing_key=None,
        backend_url="https://avibe.bot",
        device_name="fixture",
        json=True,
    ))
    assert result == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "pairing_recovery_invalid"


def test_pair_preflight_lock_failure_never_reaches_redeem(pairing_host, monkeypatch):
    _, calls = pairing_host

    class FailingLock:
        def __enter__(self):
            raise OSError("fixture preflight lock failure")

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    monkeypatch.setattr(remote_access, "config_file_lock", lambda: FailingLock())
    result = remote_access.pair("key_A", "https://backend.test")
    assert result["error"] == "pairing_local_write_unavailable"
    assert "config lock" in result["detail"]
    assert not calls


def test_pair_sqlite_initialization_failure_never_reaches_redeem(pairing_host, monkeypatch):
    _, calls = pairing_host
    monkeypatch.setattr(remote_access, "_run_pending_deferred_context_migration", lambda: None)

    def fail_sqlite():
        raise OSError("fixture sqlite initialization failure")

    monkeypatch.setattr("storage.importer.ensure_sqlite_state", fail_sqlite)
    result = remote_access.pair("key_A", "https://backend.test")
    assert result["error"] == "pairing_local_write_unavailable"
    assert "sqlite initialization failure" in result["detail"]
    assert not calls


def test_recovery_lock_entry_failure_is_structured(pairing_host, monkeypatch):
    class FailingLock:
        def __enter__(self):
            raise OSError("fixture recovery lock failure")

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    monkeypatch.setattr(remote_access, "config_file_lock", lambda: FailingLock())
    result = remote_access.pair("", "")
    assert result["error"] == "pairing_recovery_unavailable"
    assert "recovery lock failure" in result["detail"]


def test_recovery_second_lock_entry_failure_is_structured(pairing_host, monkeypatch):
    class FailingSecondLock:
        entries = 0

        def __enter__(self):
            self.entries += 1
            if self.entries == 2:
                raise OSError("fixture second recovery lock failure")
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    lock = FailingSecondLock()
    monkeypatch.setattr(remote_access, "config_file_lock", lambda: lock)
    result = remote_access.pair("", "")
    assert result["error"] == "pairing_recovery_unavailable"
    assert "second recovery lock failure" in result["detail"]
    assert lock.entries == 2


def test_prepared_claim_has_stable_session_secret_before_redeem(pairing_host, monkeypatch):
    root, _ = pairing_host
    observed = []

    def redeem(url, payload, **kwargs):
        observed.append(
            json.loads((root / "state/pending-pairing.json").read_text(encoding="utf-8"))
        )
        return _response()

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    assert observed[0]["phase"] == "prepared"
    assert observed[0]["session_secret"]
    assert (
        V2Config.load().remote_access.vibe_cloud.session_secret
        == observed[0]["session_secret"]
    )


def test_definitive_redeem_failure_retires_prepared_claim(pairing_host, monkeypatch):
    root, _ = pairing_host
    monkeypatch.setattr(
        remote_access,
        "_json_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            remote_access.BackendRequestError(400, {"error": "invalid_pairing_key"})
        ),
    )
    result = remote_access.pair("key_bad", "https://backend.test")
    assert result["error"] == "invalid_pairing_key"
    assert not (root / "state/pending-pairing.json").exists()


@pytest.mark.parametrize(
    "error_code",
    ["invalid_pairing_key", "pairing_key_expired", "pairing_key_used"],
)
def test_only_known_redeem_rejections_retire_prepared_claim(
    pairing_host, monkeypatch, error_code,
):
    root, _ = pairing_host
    monkeypatch.setattr(
        remote_access,
        "_json_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            remote_access.BackendRequestError(400, {"error": error_code})
        ),
    )

    result = remote_access.pair("key_bad", "https://backend.test")

    assert result["error"] == error_code
    assert not (root / "state/pending-pairing.json").exists()


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        (408, "backend_http_error"),
        (429, "backend_http_error"),
        (400, "unknown_pairing_failure"),
    ],
)
def test_ambiguous_redeem_failures_retain_prepared_claim(
    pairing_host, monkeypatch, status, error_code,
):
    root, _ = pairing_host
    monkeypatch.setattr(
        remote_access,
        "_json_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            remote_access.BackendRequestError(status, {"error": error_code})
        ),
    )

    result = remote_access.pair("key_unknown", "https://backend.test")

    assert result["error"] == "pairing_redeem_indeterminate"
    assert json.loads(
        (root / "state/pending-pairing.json").read_text(encoding="utf-8")
    )["phase"] == "prepared"


def _configure_ui_language(monkeypatch, language: str) -> None:
    """A configured UI language the CLI's pairing guidance must not follow."""

    config = V2Config.load()
    config.language = language
    config.save()


@pytest.mark.parametrize("language", ["en", "zh"])
def test_definitive_failure_retirement_can_be_retried_through_cli(
    pairing_host,
    monkeypatch,
    capsys,
    language,
):
    root, calls = pairing_host
    journal = root / "state/pending-pairing.json"
    _configure_ui_language(monkeypatch, language)

    def redeem(url, payload, **kwargs):
        calls.append(payload["pairing_key"])
        if payload["pairing_key"] == "key_bad":
            raise remote_access.BackendRequestError(400, {"error": "invalid_pairing_key"})
        return _response()

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    monkeypatch.setattr(
        cli.getpass, "getpass",
        lambda _: pytest.fail("retirement must not prompt or redeem"),
    )
    original_unlink = Path.unlink

    def fail_journal_unlink(path, missing_ok=False):
        if path == journal:
            assert json.loads(path.read_text(encoding="utf-8"))["phase"] == "retirement_pending"
            raise OSError("fixture definitive retirement failure")
        return original_unlink(path, missing_ok=missing_ok)

    args = SimpleNamespace(pairing_key=None)
    monkeypatch.setattr(Path, "unlink", fail_journal_unlink)
    assert cli.cmd_remote_pair(SimpleNamespace(
        pairing_key="key_bad", backend_url="https://backend.test",
    )) == 1
    first_output = capsys.readouterr().err
    assert "was not applied" in first_output
    assert "vibe remote pair" in first_output
    assert cli.cmd_remote_pair(args) == 1
    assert journal.exists()
    assert "was not applied" in capsys.readouterr().err

    monkeypatch.setattr(Path, "unlink", original_unlink)
    assert cli.cmd_remote_pair(args) == 1
    output = capsys.readouterr().err
    assert "was cleared" in output
    assert "vibe remote login" in output
    assert not journal.exists()
    assert calls == ["key_bad"]
    assert not V2Config.load().remote_access.vibe_cloud.is_runtime_paired()

    # A subsequent normal CLI invocation can securely ask for the replacement.
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "key_good")
    assert cli.cmd_remote_pair(args) == 0
    assert calls == ["key_bad", "key_good"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"


def test_definitive_failure_marker_write_failure_does_not_promise_recovery(
    pairing_host, monkeypatch, capsys,
):
    root, _ = pairing_host
    write_record = remote_access._write_pending_pairing_record

    def fail_terminal_record(record):
        if record["phase"] == "retirement_pending":
            raise OSError("fixture terminal marker write failure")
        return write_record(record)

    monkeypatch.setattr(remote_access, "_write_pending_pairing_record", fail_terminal_record)
    monkeypatch.setattr(
        remote_access, "_json_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            remote_access.BackendRequestError(400, {"error": "invalid_pairing_key"})
        ),
    )
    result = remote_access.pair("key_bad", "https://backend.test")
    assert result["error"] == "pairing_retirement_failed"
    assert result["pairing"]["retirement_pending"] is False
    journal = root / "state/pending-pairing.json"
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "prepared"
    assert remote_access.pair("", "")["error"] == "pairing_recovery_not_ready"
    cli._print_remote_pair_failure(result)
    output = capsys.readouterr().err
    assert "was not applied" in output
    assert "keyless retry cannot recover" in output


@pytest.mark.parametrize(
    "failure",
    [OSError("fixture timeout"), remote_access.BackendRequestError(503, {"error": "backend_http_error"})],
)
def test_uncertain_redeem_failure_retains_prepared_claim(pairing_host, monkeypatch, failure):
    root, _ = pairing_host
    monkeypatch.setattr(
        remote_access,
        "_json_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(failure),
    )
    result = remote_access.pair("key_unknown", "https://backend.test")
    assert result["ok"] is False
    assert result["error"] == "pairing_redeem_indeterminate"
    assert result["pairing"]["recoverable"] is False
    assert json.loads(
        (root / "state/pending-pairing.json").read_text(encoding="utf-8")
    )["phase"] == "prepared"
    assert remote_access.pair("", "")["error"] == "pairing_recovery_not_ready"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_cli_uncertain_failure_instructions_reach_explicit_replacement(
    pairing_host, monkeypatch, capsys, language,
):
    _, calls = pairing_host
    redeem = remote_access._json_request

    def fail_then_redeem(url, payload, **kwargs):
        if payload["pairing_key"] == "uncertain-key":
            raise remote_access.BackendRequestError(503, {"error": "backend_http_error"})
        return redeem(url, payload, **kwargs)

    monkeypatch.setattr(remote_access, "_json_request", fail_then_redeem)
    _configure_ui_language(monkeypatch, language)
    monkeypatch.setattr(cli.getpass, "getpass", lambda *args: pytest.fail("pending operation must not prompt"))
    args = SimpleNamespace(
        pairing_key="uncertain-key", backend_url="https://backend.test", device_name="fixture", json=False,
    )
    assert cli.cmd_remote_pair(args) == 1
    first = capsys.readouterr().err
    command = "vibe remote pair NEW_PAIRING_KEY --backend-url BACKEND_URL"
    assert command in first
    assert "uncertain" in first
    args.pairing_key = None
    assert cli.cmd_remote_pair(args) == 1
    assert command in capsys.readouterr().err
    args.pairing_key = "key_B"
    assert cli.cmd_remote_pair(args) == 0
    assert calls == [("https://backend.test/api/v1/pairing/redeem", "key_B")]
    saved = V2Config.load().remote_access.vibe_cloud
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert saved.instance_id == binding["instance_id"] == "inst_B"
    assert not remote_access.pending_pairing_record_exists()


@pytest.mark.parametrize(
    "response",
    [
        {**_response(), "client_id": 123},
        {
            **_response(),
            "tunnel_origin_update": {
                "ok": False,
                "error": "tunnel_origin_update_failed",
            },
        },
    ],
)
def test_definitive_response_failure_retires_prepared_claim(
    pairing_host,
    monkeypatch,
    response,
):
    root, _ = pairing_host
    monkeypatch.setattr(remote_access, "_json_request", lambda *args, **kwargs: response)
    result = remote_access.pair("key_bad_response", "https://backend.test")
    assert result["ok"] is False
    assert not (root / "state/pending-pairing.json").exists()


@pytest.mark.parametrize("phase", [[], {}])
def test_non_string_pending_phase_fails_closed(pairing_host, phase):
    root, _ = pairing_host
    journal = root / "state/pending-pairing.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(
        json.dumps({
            "schema_version": 1,
            "operation_id": "fixture-operation",
            "phase": phase,
        }),
        encoding="utf-8",
    )
    result = remote_access.pair("", "")
    assert result["error"] == "pairing_recovery_invalid"


def test_retirement_failure_preserves_applied_record_for_local_retry(pairing_host, monkeypatch):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )

    journal = root / "state/pending-pairing.json"
    started = []
    monkeypatch.setattr(
        remote_access,
        "start",
        lambda config: started.append(config) or {"ok": True, "running": True},
    )
    original_unlink = Path.unlink

    def fail_journal_unlink(path, missing_ok=False):
        if path == journal:
            raise OSError("fixture pending record retirement failure")
        return original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_journal_unlink)
    result = remote_access.pair("", "")
    assert result["error"] == "pairing_retirement_failed"
    assert len(calls) == 1
    assert not started

    saved = V2Config.load().remote_access.vibe_cloud
    assert saved.instance_id == "inst_A"
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert binding["instance_id"] == "inst_A"
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "applied"

    monkeypatch.setattr(Path, "unlink", original_unlink)
    assert remote_access.pair("", "")["ok"]
    assert not journal.exists()
    assert len(calls) == 1


def test_cli_resumes_without_asking_for_another_key(pairing_host, monkeypatch, capsys):
    _, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]

    def unexpected_prompt(*args):
        pytest.fail("recoverable pairing must not solicit a new key")

    monkeypatch.setattr(cli.getpass, "getpass", unexpected_prompt)
    result = cli.cmd_remote_pair(SimpleNamespace(
        pairing_key=None, backend_url="https://avibe.bot", device_name="fixture", json=True,
    ))
    assert result == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"
    assert len(calls) == 1


def test_explicit_key_and_backend_supersede_pending(pairing_host, monkeypatch):
    _, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    assert remote_access.pair("key_B", "https://other-backend.test")["ok"]
    saved = V2Config.load().remote_access.vibe_cloud
    assert saved.instance_id == "inst_B"
    assert saved.backend_url == "https://other-backend.test"
    assert [key for _, key in calls] == ["key_A", "key_B"]


def test_new_backend_is_validated_before_pending_selection(pairing_host, monkeypatch):
    _, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    assert not remote_access.pair("key_B", "file:///fixture")["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == ""
    assert len(calls) == 1
    assert remote_access.pair("", "")["ok"]


def test_duplicate_key_preserves_the_inflight_owner_across_processes(pairing_host, monkeypatch):
    ctx = _fork_context()
    root, _ = pairing_host
    gate = _ProcessRedeemGate(ctx)
    entered = root / "duplicate-redeem-entered"
    result_path = root / "duplicate-first-result.json"
    attempts = root / "duplicate-network-attempts"

    def redeem(url, payload, **kwargs):
        with attempts.open("a", encoding="utf-8") as stream:
            stream.write("redeem\n")
        if entered.exists():
            raise remote_access.BackendRequestError(400, {"error": "pairing_key_used"})
        entered.touch()
        gate.hold()
        return _response("inst_A")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start(_child_pair, "key_A", "https://backend.test", result_path)
    try:
        gate.wait_entered()
        journal = root / "state/pending-pairing.json"
        claimed = journal.read_bytes()
        duplicate = remote_access.pair(" key_A ", "https://backend.test", device_name="another tab")
        assert duplicate == {"ok": False, "error": "operation_in_progress", "status": 409}
        # Another key cannot displace this operation while its redeem is in flight either.
        assert remote_access.pair("key_B", "https://backend.test") == duplicate
        assert journal.read_bytes() == claimed
        assert "key_A" not in claimed.decode()
    finally:
        worker = gate.finish()
    assert worker.exitcode == 0
    assert json.loads(result_path.read_text())["ok"]
    assert attempts.read_text().splitlines() == ["redeem"]
    saved = V2Config.load().remote_access.vibe_cloud
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert saved.instance_id == binding["instance_id"] == "inst_A"
    assert not journal.exists()


def test_duplicate_key_recovers_the_same_durable_response(pairing_host, monkeypatch):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    original = json.loads((root / "state/pending-pairing.json").read_text())

    def reject_consumed_key(*args, **kwargs):
        pytest.fail("a duplicate of the durable request must not redeem again")

    monkeypatch.setattr(remote_access, "_json_request", reject_consumed_key)
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    saved = V2Config.load().remote_access.vibe_cloud
    assert saved.session_secret == original["session_secret"]
    assert saved.instance_secret == original["pairing"]["instance_secret"]
    assert len(calls) == 1


def test_same_key_at_different_backend_is_a_new_operation(pairing_host, monkeypatch):
    _, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    assert remote_access.pair("key_A", "https://other-backend.test")["ok"]
    assert len(calls) == 2
    assert V2Config.load().remote_access.vibe_cloud.backend_url == "https://other-backend.test"


def test_uncertain_duplicate_does_not_redeem_or_discard_prepared_evidence(pairing_host, monkeypatch):
    root, calls = pairing_host

    def uncertain(url, payload, **kwargs):
        calls.append((url, payload["pairing_key"]))
        raise remote_access.BackendRequestError(503, {"error": "backend_http_error"})

    monkeypatch.setattr(remote_access, "_json_request", uncertain)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == "pairing_redeem_indeterminate"
    journal = root / "state/pending-pairing.json"
    before = journal.read_bytes()
    assert remote_access.pair("key_A", "https://backend.test")["error"] == "pairing_recovery_not_ready"
    assert journal.read_bytes() == before
    assert len(calls) == 1


@pytest.mark.parametrize("fingerprint", [None, [], 123, "not-a-fingerprint"])
def test_malformed_request_fingerprint_fails_closed(pairing_host, monkeypatch, fingerprint):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    journal = root / "state/pending-pairing.json"
    record = json.loads(journal.read_text())
    record["request_fingerprint"] = fingerprint
    journal.write_text(json.dumps(record))
    assert remote_access.pair("", "")["error"] == "pairing_recovery_invalid"
    assert remote_access.pair("key_B", "https://backend.test")["ok"]
    assert len(calls) == 2
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_B"


def test_duplicate_selection_cannot_resume_a_superseding_operation(pairing_host, monkeypatch):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    persist = remote_access._persist_pairing
    later_record = []

    def supersede_before_duplicate_resume(result, *, device_name, operation_id=None, expected_claim=None):
        if result is None and operation_id:
            _fail_config_publication_once(monkeypatch)
            assert not remote_access.pair("key_B", "https://backend.test")["ok"]
            later_record.append((root / "state/pending-pairing.json").read_bytes())
        return persist(result, device_name=device_name, operation_id=operation_id, expected_claim=expected_claim)

    monkeypatch.setattr(remote_access, "_persist_pairing", supersede_before_duplicate_resume)
    result = remote_access.pair("key_A", "https://backend.test")
    assert result["error"] == "pairing_superseded_after_redeem"
    assert (root / "state/pending-pairing.json").read_bytes() == later_record[0]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == ""
    assert [key for _, key in calls] == ["key_A", "key_B"]


@pytest.mark.parametrize("instance_id", ["../../unrelated", "absolute", "实例/测试"])
def test_remote_id_never_addresses_a_local_file(pairing_host, monkeypatch, instance_id):
    root, calls = pairing_host
    unrelated = root / "unrelated.json"
    original = '{"unrelated_user_data":true}'
    unrelated.write_text(original, encoding="utf-8")
    if instance_id == "absolute":
        instance_id = str(unrelated.with_suffix(""))

    def redeem(url, payload, **kwargs):
        calls.append((url, payload["pairing_key"]))
        return _response(instance_id)

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    assert unrelated.read_text(encoding="utf-8") == original
    assert V2Config.load().remote_access.vibe_cloud.instance_id == instance_id
    assert not (root / "state/pending-pairing.json").exists()


def test_unusable_journal_blocks_before_redeem(pairing_host):
    root, calls = pairing_host
    journal = root / "state/pending-pairing.json"
    journal.mkdir(parents=True)
    result = remote_access.pair("key_A", "https://backend.test")
    assert result["error"] == "pairing_local_write_unavailable"
    assert not calls
    assert V2Config.load().remote_access.vibe_cloud.instance_id == ""


def test_cleared_persisted_identity_cannot_be_restored(pairing_host, monkeypatch):
    root, calls = pairing_host
    monkeypatch.setattr(
        remote_access, "_transition_instance_binding",
        lambda **kwargs: {"ok": False, "error": "fixture reconciliation failure"},
    )
    assert remote_access.pair("key_A", "https://backend.test")["error"] == "pairing_reconciliation_failed"
    # Restore the complete original empty identity, not only a subset of keys:
    # equality with a journal's source identity alone cannot detect this ABA.
    api.save_config(
        {"remote_access": {"vibe_cloud": _clear_identity()}},
        validate_remote_access_network=False,
    )
    result = remote_access.pair("", "")
    assert not result["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == ""
    assert len(calls) == 1
    assert not (root / "state/pending-pairing.json").exists()


def test_malformed_response_is_not_replayable_and_explicit_key_recovers(pairing_host, monkeypatch):
    _, calls = pairing_host
    responses = [
        {**_response(), "client_id": 123},
        _response("inst_B"),
    ]

    def redeem(url, payload, **kwargs):
        calls.append((url, payload["pairing_key"]))
        return responses.pop(0)

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    malformed = remote_access.pair("key_A", "https://backend.test")
    assert malformed["error"] == "invalid_pairing_response"
    assert remote_access.pair("", "")["error"] == "missing_pairing_key"
    assert remote_access.pair("key_B", "https://backend.test")["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_B"
    assert [key for _, key in calls] == ["key_A", "key_B"]


def test_malformed_record_fails_closed_but_new_operation_replaces_it(pairing_host):
    root, calls = pairing_host
    record = root / "state/pending-pairing.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text('{"schema_version": 1, "phase": "redeemed"}', encoding="utf-8")

    assert remote_access.pair("", "")["error"] == "pairing_recovery_invalid"
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    assert len(calls) == 1


def test_record_backend_url_must_be_typed_before_recovery(pairing_host, monkeypatch):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    journal = root / "state/pending-pairing.json"
    payload = json.loads(journal.read_text(encoding="utf-8"))
    payload["pairing"]["backend_url"] = 123
    journal.write_text(json.dumps(payload), encoding="utf-8")

    assert remote_access.pair("", "")["error"] == "pairing_recovery_invalid"
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX mode semantics")
def test_atomic_replace_accepts_readonly_config_inode_in_writable_parent(pairing_host):
    root, _ = pairing_host
    config_path = paths.get_config_path()
    os.chmod(config_path, 0o444)
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"
    assert (config_path.stat().st_mode & 0o777) == 0o600


def test_redeem_response_publication_failure_is_indeterminate(pairing_host, monkeypatch):
    _, calls = pairing_host
    import vibe.remote_access as module

    original = module.write_atomic
    writes = [0]

    def fail_redeemed_record(path, content, **kwargs):
        writes[0] += 1
        if writes[0] == 2:
            raise OSError("fixture journal publication failure")
        return original(path, content, **kwargs)

    monkeypatch.setattr(module, "write_atomic", fail_redeemed_record)
    result = remote_access.pair("key_A", "https://backend.test")
    assert result["error"] == "pairing_redeem_indeterminate"
    assert len(calls) == 1
    assert V2Config.load().remote_access.vibe_cloud.instance_id == ""
    assert remote_access.pair("", "")["error"] == "pairing_recovery_not_ready"


def test_config_lock_failure_after_redeem_is_indeterminate(pairing_host, monkeypatch):
    class FailingLock:
        def __enter__(self):
            raise OSError("fixture config lock failure")

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    def redeem(url, payload, **kwargs):
        monkeypatch.setattr(remote_access, "config_file_lock", lambda: FailingLock())
        return _response()

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    result = remote_access.pair("key_A", "https://backend.test")
    assert result["error"] == "pairing_redeem_indeterminate"
    assert "config lock" in result["detail"]


def test_clear_write_failure_keeps_revocation_fence(pairing_host, monkeypatch):
    root, _ = pairing_host
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    for field, value in _response().items():
        if hasattr(cloud, field):
            setattr(cloud, field, value)
    cloud.backend_url = "https://backend.test"
    cloud.session_secret = "existing-session-secret"
    cloud.enabled = True
    config.save()
    config = V2Config.load()
    claim = remote_access._new_pairing_claim(config, "https://backend.test", "fixture")
    with remote_access.config_file_lock():
        remote_access._write_pending_pairing_record(claim)

    import config.v2_config as config_module

    original = config_module.write_atomic

    def fail_config_only(path, content, **kwargs):
        if Path(path) == paths.get_config_path():
            raise OSError("fixture clear publication failure")
        return original(path, content, **kwargs)

    monkeypatch.setattr(config_module, "write_atomic", fail_config_only)
    with pytest.raises(OSError, match="fixture clear publication failure"):
        api.save_config(
            {"remote_access": {"vibe_cloud": _clear_identity()}},
            validate_remote_access_network=False,
        )
    saved = json.loads((root / "state/pending-pairing.json").read_text(encoding="utf-8"))
    assert saved["phase"] == "revoked"
    assert remote_access.pair("", "")["error"] == "pairing_recovery_revoked"


def test_clear_retirement_failure_keeps_revocation_fence_and_logs(pairing_host, monkeypatch, caplog):
    root, _ = pairing_host
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    for field, value in _response().items():
        if hasattr(cloud, field):
            setattr(cloud, field, value)
    cloud.backend_url = "https://backend.test"
    cloud.session_secret = "existing-session-secret"
    cloud.enabled = True
    config.save()
    config = V2Config.load()
    claim = remote_access._new_pairing_claim(config, "https://backend.test", "fixture")
    with remote_access.config_file_lock():
        remote_access._write_pending_pairing_record(claim)

    journal = root / "state/pending-pairing.json"
    original_unlink = Path.unlink

    def fail_journal_unlink(path, missing_ok=False):
        if path == journal:
            raise OSError("fixture revoked record retirement failure")
        return original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_journal_unlink)
    caplog.set_level("ERROR")
    api.save_config(
        {"remote_access": {"vibe_cloud": _clear_identity()}},
        validate_remote_access_network=False,
    )
    monkeypatch.setattr(Path, "unlink", original_unlink)

    saved = V2Config.load().remote_access.vibe_cloud
    assert not saved.is_runtime_paired()
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "revoked"
    assert any("safety fence remains" in record.message for record in caplog.records)

    api.save_config(
        {"ui": {"setup_port": 5124}},
        validate_remote_access_network=False,
    )
    assert not journal.exists()


def test_revoked_fence_is_reused_after_clear_save_failure(pairing_host, monkeypatch):
    root, _ = pairing_host
    config = _save_paired_identity()
    claim = remote_access._new_pairing_claim(config, "https://backend.test", "fixture")
    with remote_access.config_file_lock():
        remote_access._write_pending_pairing_record(claim)

    import config.v2_config as config_module

    original_write = config_module.write_atomic
    fail_once = [True]

    def fail_config_once(path, content, **kwargs):
        if Path(path) == paths.get_config_path() and fail_once[0]:
            fail_once[0] = False
            raise OSError("fixture first clear publication failure")
        return original_write(path, content, **kwargs)

    monkeypatch.setattr(config_module, "write_atomic", fail_config_once)
    with pytest.raises(OSError, match="first clear publication failure"):
        api.save_config(
            {"remote_access": {"vibe_cloud": _clear_identity()}},
            validate_remote_access_network=False,
        )
    journal = root / "state/pending-pairing.json"
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "revoked"

    monkeypatch.setattr(config_module, "write_atomic", original_write)
    api.save_config(
        {"remote_access": {"vibe_cloud": _clear_identity()}},
        validate_remote_access_network=False,
    )
    assert not journal.exists()
    assert not V2Config.load().remote_access.vibe_cloud.is_runtime_paired()


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        json.dumps({"schema_version": 1, "phase": "prepared"}),
    ],
)
def test_unpaired_settings_save_ignores_unreadable_pending_record(
    pairing_host,
    contents,
):
    root, _ = pairing_host
    journal = root / "state/pending-pairing.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(contents, encoding="utf-8")

    saved = api.save_config(
        {"ui": {"setup_port": 5124}},
        validate_remote_access_network=False,
    )
    assert saved.ui.setup_port == 5124
    assert journal.exists()


@pytest.mark.parametrize("contents", ["{", json.dumps({"schema_version": 1, "phase": "prepared"})])
def test_paired_to_unpaired_save_fails_closed_on_unreadable_record(
    pairing_host,
    contents,
):
    root, _ = pairing_host
    _save_paired_identity()
    journal = root / "state/pending-pairing.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(contents, encoding="utf-8")

    with pytest.raises(remote_access._PairingRevocationUnavailable):
        api.save_config(
            {"remote_access": {"vibe_cloud": _clear_identity()}},
            validate_remote_access_network=False,
        )
    assert V2Config.load().remote_access.vibe_cloud.is_runtime_paired()
    assert journal.exists()


@pytest.mark.parametrize("mutation", ["empty", "disabled", "identity", "readback"])
def test_unchanged_unpaired_save_preserves_durable_recovery(pairing_host, monkeypatch, mutation):
    root, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    journal = root / "state/pending-pairing.json"
    before = journal.read_bytes()
    payload = {
        "empty": {},
        "disabled": {"remote_access": {"vibe_cloud": {"enabled": False}}},
        "identity": {"remote_access": {"vibe_cloud": remote_access._pairing_identity_from_cloud(
            V2Config.load().remote_access.vibe_cloud
        )}},
        "readback": api.config_to_payload(V2Config.load()),
    }[mutation]
    saved = api.save_config(payload, validate_remote_access_network=False)
    assert not saved.remote_access.vibe_cloud.is_runtime_paired()
    assert journal.read_bytes() == before
    assert remote_access.pair("", "")["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"
    assert len(calls) == 1


def test_changed_unpaired_source_does_not_allow_pending_replay(pairing_host, monkeypatch):
    _, calls = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    # Unlike enabled=false -> false, clearing the default backend actually
    # changes the source identity and must not authorize the old response.
    api.save_config(
        {"remote_access": {"vibe_cloud": _clear_identity()}},
        validate_remote_access_network=False,
    )
    assert remote_access.pair("", "")["error"] == "pairing_superseded_after_redeem"
    assert not V2Config.load().remote_access.vibe_cloud.is_runtime_paired()
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["unreadable", "fence_write"])
def test_revocation_admission_precedes_discord_scope_publication(pairing_host, monkeypatch, failure):
    root, _ = pairing_host
    config = _save_paired_identity()
    api.save_config({"discord": {"guild_allowlist": ["before"]}})
    with remote_access.config_file_lock():
        remote_access._write_pending_pairing_record(
            remote_access._new_pairing_claim(config, "https://backend.test", "fixture")
        )
    journal = root / "state/pending-pairing.json"
    valid_record = journal.read_bytes()
    config_before = paths.get_config_path().read_bytes()
    write = remote_access._write_pending_pairing_record
    if failure == "unreadable":
        journal.write_text("{", encoding="utf-8")
    else:
        def reject_fence(record):
            if record["phase"] == "revoked":
                raise OSError("fixture fence admission failed")
            return write(record)

        monkeypatch.setattr(remote_access, "_write_pending_pairing_record", reject_fence)

    payload = {
        "discord": {"guild_allowlist": ["after"]},
        "remote_access": {"vibe_cloud": _clear_identity()},
    }
    with pytest.raises(remote_access._PairingRevocationUnavailable):
        api.save_config(payload, validate_remote_access_network=False)
    assert paths.get_config_path().read_bytes() == config_before
    store = api.SettingsStore()
    try:
        assert set(store.get_guilds_for_platform("discord")) == {"before"}
    finally:
        store.close()
    journal.write_bytes(valid_record)
    monkeypatch.setattr(remote_access, "_write_pending_pairing_record", write)
    api.save_config(payload, validate_remote_access_network=False)
    store = api.SettingsStore()
    try:
        assert set(store.get_guilds_for_platform("discord")) == {"after"}
    finally:
        store.close()
    assert not V2Config.load().remote_access.vibe_cloud.is_runtime_paired()
    assert not journal.exists()


def test_clear_fences_an_applied_record_after_retirement_failure(pairing_host, monkeypatch):
    root, _ = pairing_host
    _save_paired_identity()
    config = V2Config.load()
    response = _response("existing") | {
        "backend_url": "https://backend.test",
        "instance_kind": "personal",
    }
    session_secret = "existing-session-secret"
    claim = remote_access._new_pairing_claim(config, "https://backend.test", "fixture")
    target_identity = remote_access._pairing_target_identity(response, session_secret)
    record = {
        **claim,
        "phase": "applied",
        "pairing": remote_access._pairing_response_payload(response, session_secret),
        "target_identity": target_identity,
        "target_fingerprint": remote_access._pairing_identity_fingerprint(target_identity),
        "applied_at": 1.0,
    }
    with remote_access.config_file_lock():
        remote_access._write_pending_pairing_record(record)

    journal = root / "state/pending-pairing.json"
    original_unlink = Path.unlink

    def fail_journal_unlink(path, missing_ok=False):
        if path == journal:
            raise OSError("fixture applied record retirement failure")
        return original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_journal_unlink)
    api.save_config(
        {"remote_access": {"vibe_cloud": _clear_identity()}},
        validate_remote_access_network=False,
    )
    monkeypatch.setattr(Path, "unlink", original_unlink)

    assert not V2Config.load().remote_access.vibe_cloud.is_runtime_paired()
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "revoked"
    assert remote_access.pair("", "")["error"] == "pairing_recovery_revoked"


def test_unrelated_save_during_redeem_does_not_revoke_claim(pairing_host, monkeypatch):
    _, calls = pairing_host
    gate = _ThreadRedeemGate()

    def redeem(url, payload, **kwargs):
        calls.append((url, payload["pairing_key"]))
        gate.hold()
        return _response("inst_A")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start("key_A", "https://backend.test")
    try:
        gate.wait_entered()
        api.save_config({"ui": {"setup_port": 5124}}, validate_remote_access_network=False)
    finally:
        result = gate.finish()
    assert result["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"


def test_inflight_pairing_excludes_new_key_before_redeem(pairing_host, monkeypatch):
    _, calls = pairing_host
    gate = _ThreadRedeemGate()

    def redeem(url, payload, **kwargs):
        key = payload["pairing_key"]
        calls.append((url, key))
        if key == "key_A":
            gate.hold()
            return _response("inst_A")
        return _response("inst_B")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start("key_A", "https://backend.test")
    try:
        gate.wait_entered()
        result_b = remote_access.pair("key_B", "https://other-backend.test")
    finally:
        result_a = gate.finish()
    assert result_b == {"ok": False, "error": "operation_in_progress", "status": 409}
    assert result_a["ok"]
    assert [key for _, key in calls] == ["key_A"]
    saved = V2Config.load().remote_access.vibe_cloud
    assert saved.instance_id == "inst_A"
    assert saved.backend_url == "https://backend.test"


def test_definitive_failure_releases_admission_for_a_fresh_request(pairing_host, monkeypatch):
    _, calls = pairing_host
    gate = _ThreadRedeemGate()

    def redeem(url, payload, **kwargs):
        key = payload["pairing_key"]
        calls.append((url, key))
        if key == "key_A":
            gate.hold()
            raise remote_access.BackendRequestError(
                400, {"error": "invalid_pairing_key"}
            )
        return _response("inst_B")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start("key_A", "https://backend.test")
    try:
        gate.wait_entered()
        result_b = remote_access.pair("key_B", "https://other-backend.test")
    finally:
        result_a = gate.finish()

    assert result_b == {"ok": False, "error": "operation_in_progress", "status": 409}
    assert result_a["error"] == "invalid_pairing_key"
    assert [key for _, key in calls] == ["key_A"]
    assert not V2Config.load().remote_access.vibe_cloud.instance_id
    assert remote_access.pair("key_B", "https://other-backend.test")["ok"]
    assert [key for _, key in calls] == ["key_A", "key_B"]
    saved = V2Config.load().remote_access.vibe_cloud
    assert saved.instance_id == "inst_B"
    assert saved.backend_url == "https://other-backend.test"
    assert not (Path(paths.get_state_dir()) / "pending-pairing.json").exists()


def test_concurrent_resume_has_one_owner(pairing_host, monkeypatch):
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == "pairing_save_failed_after_redeem"
    barrier = threading.Barrier(3)
    results = []

    def resume():
        barrier.wait()
        results.append(remote_access.pair("", ""))

    workers = [threading.Thread(target=resume, daemon=True) for _ in range(2)]
    for worker in workers:
        worker.start()
    barrier.wait(hang_guard.HANG_GUARD_SECONDS)
    hang_guard.join_all(workers, "the concurrent resumes to finish")
    assert sum(bool(result.get("ok")) for result in results) == 1
    # The loser either contended with publication or arrived after journal retirement.
    assert sum(result.get("error") in {"operation_in_progress", "missing_pairing_key"} for result in results) == 1
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"


def test_concurrent_resume_has_one_owner_across_processes(pairing_host, monkeypatch):
    ctx = _fork_context()
    root, _ = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    process_dir = root / "process-resume"
    process_dir.mkdir()
    start = ctx.Event()
    readies = [ctx.Pipe(duplex=False) for _ in range(2)]
    result_paths = [process_dir / f"result-{index}.json" for index in range(2)]
    workers = [
        ctx.Process(
            target=_child_resume, args=(readies[index][1], start, result_paths[index]), daemon=True,
        )
        for index in range(2)
    ]
    for worker in workers:
        worker.start()
    try:
        for (ready, _), worker in zip(readies, workers):
            woke = hang_guard.ready([ready, worker.sentinel], "a resume child to be ready or exit")
            assert ready in woke, f"worker exited with {worker.exitcode} before it was ready"
    finally:
        start.set()
        hang_guard.join_all(workers, "the resume children to exit")
    for worker in workers:
        assert worker.exitcode == 0
    results = [
        json.loads(result_path.read_text(encoding="utf-8"))
        for result_path in result_paths
    ]
    assert all("child_exception" not in result for result in results)
    assert sum(bool(result.get("ok")) for result in results) == 1
    # The loser either contended with publication or arrived after journal retirement.
    assert sum(result.get("error") in {"operation_in_progress", "missing_pairing_key"} for result in results) == 1
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"


def test_old_response_in_process_cannot_override_new_claim(pairing_host, monkeypatch):
    ctx = _fork_context()
    root, _ = pairing_host
    process_dir = root / "process-late-response"
    process_dir.mkdir()
    gate = _ProcessRedeemGate(ctx)
    result_path = process_dir / "result.json"

    def redeem(url, payload, **kwargs):
        if payload["pairing_key"] == "key_A":
            gate.hold()
            return _response("inst_A")
        return _response("inst_B")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start(_child_pair, "key_A", "https://backend.test", result_path)
    try:
        gate.wait_entered()
        result_b = remote_access.pair("key_B", "https://other-backend.test")
    finally:
        worker = gate.finish()
    assert worker.exitcode == 0
    result_a = json.loads(result_path.read_text(encoding="utf-8"))
    assert result_b == {"ok": False, "error": "operation_in_progress", "status": 409}
    assert result_a["ok"]
    saved = V2Config.load().remote_access.vibe_cloud
    assert saved.instance_id == "inst_A"
    assert saved.backend_url == "https://backend.test"


def test_clear_during_redeem_fences_old_response_across_processes(pairing_host, monkeypatch):
    ctx = _fork_context()
    root, _ = pairing_host
    _save_paired_identity()
    process_dir = root / "process-clear"
    process_dir.mkdir()
    gate = _ProcessRedeemGate(ctx)
    result_path = process_dir / "result.json"

    def redeem(url, payload, **kwargs):
        gate.hold()
        return _response("inst_A")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start(_child_pair, "key_A", "https://backend.test", result_path)
    try:
        gate.wait_entered()
        api.save_config(
            {"remote_access": {"vibe_cloud": _clear_identity()}},
            validate_remote_access_network=False,
        )
    finally:
        worker = gate.finish()
    assert worker.exitcode == 0
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["error"] == "pairing_superseded_after_redeem"
    assert not V2Config.load().remote_access.vibe_cloud.is_runtime_paired()
    assert not (paths.get_state_dir() / "pending-pairing.json").exists()


def test_ordinary_save_during_redeem_does_not_revoke_across_processes(pairing_host, monkeypatch):
    ctx = _fork_context()
    root, _ = pairing_host
    _save_paired_identity()
    process_dir = root / "process-ordinary-save"
    process_dir.mkdir()
    gate = _ProcessRedeemGate(ctx)
    result_path = process_dir / "result.json"

    def redeem(url, payload, **kwargs):
        gate.hold()
        return _response("inst_A")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    gate.start(_child_pair, "key_A", "https://backend.test", result_path)
    try:
        gate.wait_entered()
        api.save_config({"ui": {"setup_port": 5124}}, validate_remote_access_network=False)
        assert json.loads(
            (paths.get_state_dir() / "pending-pairing.json").read_text(encoding="utf-8")
        )["phase"] == "prepared"
    finally:
        worker = gate.finish()
    assert worker.exitcode == 0
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["ok"]
    assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"


@pytest.mark.parametrize(
    ("error", "needle"),
    [
        ("pairing_save_failed_after_redeem", "cloud-side"),
        ("pairing_recovery_unavailable", "could not start"),
        ("pairing_retirement_failed", "retired"),
    ],
)
def test_pairing_recovery_cli_messages_name_the_outcome(capsys, error, needle):
    cli._print_remote_pair_failure({
        "error": error,
        "orphaned_binding": {"instance_id": "inst_A", "device_name": "fixture"},
    })
    output = capsys.readouterr().err
    assert needle in output
    if error == "pairing_retirement_failed":
        assert "vibe remote pair" in output


def test_guided_remote_setup_retries_pending_retirement_without_prompt(
    pairing_host,
    monkeypatch,
):
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair("key_A", "https://backend.test")["ok"]

    monkeypatch.setattr(
        cli, "cmd_remote_login", lambda _: pytest.fail("a saved pairing must be finished, not started beside"),
    )
    monkeypatch.setattr(
        cli.getpass, "getpass", lambda _: pytest.fail("pending recovery must not prompt for a key"),
    )
    assert cli.cmd_remote_setup(SimpleNamespace(remote_command=None)) == 0


def test_guided_remote_setup_retries_persisted_applied_record(
    pairing_host,
    monkeypatch,
):
    root, _ = pairing_host
    _fail_config_publication_once(monkeypatch)
    assert remote_access.pair("key_A", "https://backend.test")["error"] == (
        "pairing_save_failed_after_redeem"
    )
    journal = root / "state/pending-pairing.json"
    original_unlink = Path.unlink
    started = []
    monkeypatch.setattr(
        remote_access,
        "start",
        lambda config: started.append(config) or {"ok": True, "running": True},
    )

    def fail_journal_unlink(path, missing_ok=False):
        if path == journal:
            raise OSError("fixture applied retirement failure")
        return original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_journal_unlink)
    first = remote_access.pair("", "")
    assert first["error"] == "pairing_retirement_failed"
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "applied"
    assert V2Config.load().remote_access.vibe_cloud.is_runtime_paired()
    binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
    assert binding["instance_id"] == "inst_A"
    assert not started

    assert cli.cmd_remote_setup(SimpleNamespace(remote_command=None)) == 1
    assert not started

    monkeypatch.setattr(Path, "unlink", original_unlink)
    assert cli.cmd_remote_setup(SimpleNamespace(remote_command=None)) == 0
    assert len(started) == 1
    assert not journal.exists()


#: What Avibe puts into the environment of a process that it starts.
_STARTED_BY_AVIBE = {
    "Agent": {"AVIBE_SESSION_ID": "sesagent12345"},
    "Task": {"AVIBE_CALLER_SOURCE": "scheduled_task", "AVIBE_RUN_ID": "run_1"},
    "Watch": {"AVIBE_CALLER_SOURCE": "watch"},
}


@pytest.mark.parametrize("caller", [*_STARTED_BY_AVIBE, "a person or his script"])
@pytest.mark.parametrize("road", ["key", "stdin", "pending", "bare"])
def test_pair_asks_the_same_question_as_login(pairing_host, monkeypatch, capsys, caller, road):
    """Whatever Avibe started is refused before a key is read or an attempt goes on; from outside all four roads bind."""
    from vibe import remote_login_agent

    _tmp_path, calls = pairing_host
    pending = road in ("pending", "bare")
    if pending:
        _fail_config_publication_once(monkeypatch)
        assert not remote_access.pair("key_A", "https://backend.test")["ok"]
    record = remote_access._pending_pairing_path().read_bytes() if pending else None
    sent, read = len(calls), []
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: read.append(1) or "key_A")
    refused = caller in _STARTED_BY_AVIBE
    for name, value in _STARTED_BY_AVIBE.get(caller, {}).items():
        monkeypatch.setenv(name, value)
    argv = {"key": ["pair", "key_A"], "stdin": ["pair", "--json"], "pending": ["pair"], "bare": []}[road]
    monkeypatch.setattr(sys, "argv", ["vibe", "remote", *argv, *(["--backend-url", "https://backend.test"] if argv else [])])

    with pytest.raises(SystemExit) as stopped:
        cli.main()

    said, bound = capsys.readouterr(), V2Config.load().remote_access.vibe_cloud.instance_id
    if not refused:
        assert (stopped.value.code, bound) == (0, "inst_A") and not remote_access.pending_pairing_record_exists()
        return
    assert (stopped.value.code, bound, len(calls), read) == (1, "", sent, [])
    assert (remote_access._pending_pairing_path().read_bytes() if pending else remote_access.pending_pairing_record_exists()) == (record if pending else False)
    if road == "stdin":
        answer = json.loads(said.out)
        assert (answer["ok"], answer["error"], answer["hint"]) == (False, "inside_avibe", remote_login_agent.TEXT["inside"])
    else:
        assert said.err.strip() == remote_login_agent.TEXT["inside"] and not said.out
