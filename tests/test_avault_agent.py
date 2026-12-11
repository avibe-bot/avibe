from __future__ import annotations

import json
import signal
import stat
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from vibe.avault_agent import DEFAULT_AGENT_IDLE_TIMEOUT_SECS, AvaultAgentClient, AvaultAgentError, AvaultAgentManager
from vibe.avault_agent import AvaultAgentAuthorizationRequiredError
from vibe.avault_agent import _ensure_agent_socket_parent, _remove_stale_agent_socket, default_agent_socket_path


class FakeAgentServer:
    def __init__(self, socket_path: Path, responses: list[dict[str, Any]]) -> None:
        self.socket_path = socket_path
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._thread.start()
        assert self._ready.wait(2)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._thread.join(2)

    def _serve(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.socket_path))
            listener.listen(8)
            self._ready.set()
            for response in self.responses:
                conn, _ = listener.accept()
                with conn:
                    self.requests.append(_read_frame(conn))
                    _write_frame(conn, response)


def _read_frame(conn: socket.socket) -> dict[str, Any]:
    length = int.from_bytes(conn.recv(4), "big")
    body = conn.recv(length)
    return json.loads(body.decode("utf-8"))


def _write_frame(conn: socket.socket, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    conn.sendall(len(body).to_bytes(4, "big"))
    conn.sendall(body)


def test_agent_client_round_trips_pubkey_grant_deliver_and_release(tmp_path):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-agent-", dir="/tmp")) / "s"
    responses = [
        {"ok": True, "result": {"public_key": "pk", "fingerprint": "fp"}},
        {"ok": True, "result": {"granted": 1, "ttl_secs": 300}},
        {"ok": True, "result": {"ok": True}},
        {"ok": True, "result": {"released": True}},
    ]
    with FakeAgentServer(socket_path, responses) as server:
        client = AvaultAgentClient(socket_path)

        assert client.pubkey() == {"public_key": "pk", "fingerprint": "fp"}
        assert client.grant(
            grant_id="vgr_api",
            ttl_secs=300,
            deks=[
                {
                    "name": "API_TOKEN",
                    "dek_blindbox": {"scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1", "enc": "enc", "ct": "ct"},
                    "approval": {"nonce": "bm9uY2UtMTIzNDU2", "expires_at_unix": 4102444800},
                }
            ],
        ) == {"granted": 1, "ttl_secs": 300}
        assert client.deliver_inject(
            grant_id="vgr_api",
            path=str(tmp_path / "out.env"),
            fmt="dotenv",
            secrets=[
                {
                    "name": "API_TOKEN",
                    "key": "API_TOKEN",
                    "envelope": {"ciphertext": "ct", "nonce": "n", "wrap_meta": "wm"},
                }
            ],
        ) == {"ok": True}
        assert client.release(grant_id="vgr_api") == {"released": True}

    assert [request["type"] for request in server.requests] == ["pubkey", "grant", "deliver.inject", "release"]
    assert server.requests[1]["purpose"] == "deliver"
    assert server.requests[1]["ttl_secs"] == 300
    assert "value" not in json.dumps(server.requests)


def test_agent_client_surfaces_agent_errors(tmp_path):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-agent-", dir="/tmp")) / "s"
    with FakeAgentServer(socket_path, [{"ok": False, "error": "grant is missing or expired"}]):
        client = AvaultAgentClient(socket_path)

        with pytest.raises(AvaultAgentError, match="grant is missing or expired"):
            client.deliver_run(
                grant_id="vgr_api",
                command=["/bin/true"],
                secrets=[
                    {
                        "name": "API_TOKEN",
                        "env": "API_TOKEN",
                        "envelope": {"ciphertext": "ct", "nonce": "n", "wrap_meta": "wm"},
                    }
                ],
            )


@pytest.mark.parametrize(
    ("frame", "authorization_required"),
    [
        ({"ok": False, "error": "macOS Keychain needs a one-time authorization", "code": "keychain_authorization_required"}, True),
        # Pre-0.1.8 agents send no code; a code Avibe does not know is ignored.
        ({"ok": False, "error": "failed to load the master key"}, False),
        ({"ok": False, "error": "failed to load the master key", "code": "some_future_code"}, False),
    ],
)
def test_agent_client_types_only_the_keychain_authorization_code(frame, authorization_required):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-agent-", dir="/tmp")) / "s"
    with FakeAgentServer(socket_path, [frame]):
        with pytest.raises(AvaultAgentError, match=frame["error"]) as exc:
            AvaultAgentClient(socket_path).release(grant_id="vgr_api")

    assert isinstance(exc.value, AvaultAgentAuthorizationRequiredError) is authorization_required


def test_agent_socket_path_uses_avibe_home_and_secures_directories(tmp_path, monkeypatch):
    avibe_home = tmp_path / "avibe-home"
    monkeypatch.setenv("AVIBE_HOME", str(avibe_home))

    socket_path = default_agent_socket_path()
    assert socket_path == avibe_home / "run" / "avault.sock"

    _ensure_agent_socket_parent(socket_path.parent)

    assert stat.S_IMODE(avibe_home.stat().st_mode) == 0o700
    assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700


def test_agent_default_idle_timeout_covers_longest_grant_ttl():
    from storage.vault_service import GRANT_TTL_OPTIONS_SECONDS

    assert DEFAULT_AGENT_IDLE_TIMEOUT_SECS >= max(GRANT_TTL_OPTIONS_SECONDS)


def test_agent_manager_preserves_live_socket_with_cached_grants(tmp_path, monkeypatch):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-live-", dir="/tmp")) / "s"
    with FakeAgentServer(socket_path, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp"}}]) as server:
        manager = AvaultAgentManager(socket_path=socket_path)
        monkeypatch.setattr(manager, "_spawn_locked", lambda: pytest.fail("live agent socket should be reused"))

        manager.ensure_running()

    assert socket_path.exists()
    assert [request["type"] for request in server.requests] == ["pubkey"]


def test_agent_manager_does_not_kill_owned_agent_on_slow_liveness_probe(tmp_path, monkeypatch):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-slow-", dir="/tmp")) / "s"
    socket_path.touch()
    manager = AvaultAgentManager(socket_path=socket_path)
    manager._process = MockProcess()
    monkeypatch.setattr(manager, "_socket_responds", lambda: False)
    monkeypatch.setattr(manager, "_terminate_process_locked", lambda: pytest.fail("live agent should be preserved"))
    monkeypatch.setattr(manager, "_spawn_locked", lambda: pytest.fail("live agent should not be replaced"))

    manager.ensure_running()

    assert manager._process is not None


def test_agent_manager_recreates_owned_agent_when_socket_disappears(tmp_path, monkeypatch):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-missing-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(socket_path=socket_path)
    old_process = MockProcess()
    replacement = MockProcess()
    manager._process = old_process
    spawned: list[bool] = []
    waited: list[bool] = []
    monkeypatch.setattr(manager, "_socket_responds", lambda: False)

    def _spawn() -> None:
        spawned.append(True)
        manager._process = replacement

    monkeypatch.setattr(manager, "_spawn_locked", _spawn)
    monkeypatch.setattr(manager, "_wait_for_socket_locked", lambda: waited.append(True))

    manager.ensure_running()

    assert old_process.terminated is True
    assert old_process.killed is False
    assert manager._process is replacement
    assert spawned == [True]
    assert waited == [True]


def test_agent_manager_reset_signals_process_group(tmp_path, monkeypatch):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-reset-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(socket_path=socket_path)
    proc = MockProcess()
    manager._process = proc
    signals: list[int] = []

    def _signal_process_tree(process, sig, logger, label):
        assert process is proc
        assert label == "avault agent"
        signals.append(sig)

    monkeypatch.setattr("vibe.avault_agent.signal_process_tree", _signal_process_tree)

    manager.reset()

    assert signals == [signal.SIGTERM]
    assert proc.terminated is False
    assert proc.killed is False
    assert manager._process is None


def test_agent_manager_reset_kills_process_group_after_timeout(tmp_path, monkeypatch):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-reset-kill-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(socket_path=socket_path)
    proc = MockProcess(wait_timeout=True)
    manager._process = proc
    signals: list[int] = []
    monkeypatch.setattr("vibe.avault_agent.signal_process_tree", lambda process, sig, logger, label: signals.append(sig))

    manager.reset()

    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert proc.terminated is False
    assert proc.killed is False
    assert manager._process is None


def test_agent_client_does_not_retry_deliver_after_frame_write_timeout(tmp_path):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-timeout-", dir="/tmp")) / "s"
    ready = threading.Event()
    requests: list[dict[str, Any]] = []

    def _serve() -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(socket_path))
            listener.listen(8)
            ready.set()
            conn, _ = listener.accept()
            with conn:
                requests.append(_read_frame(conn))
                time.sleep(0.2)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    assert ready.wait(2)
    ensure_calls = 0

    def _ensure() -> None:
        nonlocal ensure_calls
        ensure_calls += 1

    client = AvaultAgentClient(socket_path, timeout=0.05, ensure_agent=_ensure)
    with pytest.raises(AvaultAgentError, match="request failed"):
        client.deliver_fetch(
            grant_id="vgr_api",
            name="API_TOKEN",
            envelope={"ciphertext": "ct", "nonce": "n", "wrap_meta": "wm"},
            request={"headers": []},
        )

    thread.join(1)
    assert len(requests) == 1
    assert requests[0]["type"] == "deliver.fetch"
    assert ensure_calls == 0


def test_remove_stale_agent_socket_unlinks_dead_socket(tmp_path):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-stale-", dir="/tmp")) / "s"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(socket_path))
    finally:
        listener.close()

    assert socket_path.exists()
    _remove_stale_agent_socket(socket_path)
    assert not socket_path.exists()


class MockProcess:
    def __init__(self, *, wait_timeout: bool = False):
        self.terminated = False
        self.killed = False
        self.wait_timeout = wait_timeout
        self.wait_calls = 0

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.wait_timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired("mock", timeout)
        return None

    def kill(self):
        self.killed = True


def _spawn_recording_manager(binary: Path, monkeypatch) -> AvaultAgentManager:
    from vibe.avault_agent import _binary_identity

    socket_path = Path(tempfile.mkdtemp(prefix="avault-ident-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(socket_path=socket_path, binary_resolver=lambda: str(binary))
    monkeypatch.setattr(manager, "_socket_responds", lambda: False)

    def _spawn() -> None:
        manager.binary_identity_path.unlink(missing_ok=True)
        manager._spawned_binary = manager._binary_resolver()
        manager._spawned_identity = _binary_identity(manager._spawned_binary)
        manager._spawned_fingerprint = "fp-recorded"
        manager._process = MockProcess()

    monkeypatch.setattr(manager, "_spawn_locked", _spawn)
    monkeypatch.setattr(manager, "_wait_for_socket_locked", lambda: None)
    return manager


def test_agent_manager_records_the_binary_it_started(tmp_path, monkeypatch):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    manager = _spawn_recording_manager(binary, monkeypatch)

    assert manager.serves_current_binary() is False
    manager.ensure_running()

    assert stat.S_IMODE(manager.binary_identity_path.stat().st_mode) == 0o600
    assert manager.serves_current_binary() is True


def test_agent_manager_distrusts_an_agent_after_the_binary_is_replaced(tmp_path, monkeypatch):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    manager = _spawn_recording_manager(binary, monkeypatch)
    manager.ensure_running()

    binary.write_text("v2-replaced")

    assert manager.serves_current_binary() is False


def test_agent_manager_distrusts_an_agent_it_did_not_record(tmp_path):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    socket_path = Path(tempfile.mkdtemp(prefix="avault-unrec-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(socket_path=socket_path, binary_resolver=lambda: str(binary))

    assert manager.serves_current_binary() is False


def test_agent_manager_reset_clears_binary_identity(tmp_path, monkeypatch):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    manager = _spawn_recording_manager(binary, monkeypatch)
    manager.ensure_running()
    assert manager.binary_identity_path.exists()

    manager.reset()

    assert not manager.binary_identity_path.exists()
    assert manager.serves_current_binary() is False


def test_agent_manager_ensure_current_binary_rotates_legacy_store_args_and_skips_mismatch_on_cold_start(
    tmp_path, monkeypatch
):
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15")
    socket_path = Path(tempfile.mkdtemp(prefix="avault-rot-", dir="/tmp")) / "s"
    spawns: list[list[str]] = []
    mismatches: list[str] = []

    manager = AvaultAgentManager(
        socket_path=socket_path,
        binary_resolver=lambda: str(binary),
        store_args=lambda: [],
    )
    socket_alive = {"value": False}

    class MockProcess:
        def poll(self):
            return None

    def _spawn() -> None:
        from vibe.avault_agent import _binary_identity

        manager.binary_identity_path.unlink(missing_ok=True)
        manager._spawned_binary = manager._binary_resolver()
        manager._spawned_identity = _binary_identity(manager._spawned_binary)
        manager._spawned_store_args = manager._store_args()
        manager._spawned_fingerprint = f"fp-rot-{len(spawns)}"
        spawns.append(list(manager._spawned_store_args))
        manager._process = MockProcess()
        socket_alive["value"] = True

    monkeypatch.setattr(manager, "_socket_responds", lambda: socket_alive["value"])
    monkeypatch.setattr(
        manager,
        "_socket_fingerprint",
        lambda *, expected_pid=None: manager._spawned_fingerprint if socket_alive["value"] else None,
    )
    monkeypatch.setattr(manager, "_spawn_locked", _spawn)
    monkeypatch.setattr(manager, "_wait_for_socket_locked", lambda: None)

    # Cold start: no existing socket or binary identity, so on_mismatch is not triggered.
    manager.ensure_current_binary(on_mismatch=lambda: mismatches.append("cold"))
    assert mismatches == []
    assert spawns == [[]]
    assert manager.serves_current_binary() is True

    # Simulate an inherited pre-rc11 resident agent (legacy binary.json without store_args).
    recorded = json.loads(manager.binary_identity_path.read_text(encoding="utf-8"))
    recorded.pop("store_args", None)
    manager.binary_identity_path.write_text(json.dumps(recorded), encoding="utf-8")
    manager._process = None
    assert manager.serves_current_binary() is False

    def _on_mismatch() -> None:
        mismatches.append("rotated")
        manager.reset()
        socket_alive["value"] = False

    manager.ensure_current_binary(on_mismatch=_on_mismatch)
    assert mismatches == ["rotated"]
    assert spawns == [[], []]
    assert manager.serves_current_binary() is True


def test_agent_manager_rejects_binary_swap_during_startup_and_rotates(tmp_path, monkeypatch):
    from vibe.avault_agent import AvaultAgentBinaryMismatchError, _binary_identity

    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15")
    socket_path = Path(tempfile.mkdtemp(prefix="avault-swap-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(
        socket_path=socket_path,
        binary_resolver=lambda: str(binary),
        store_args=lambda: [],
    )
    terminated: list[str] = []
    spawn_generations: list[str] = []

    class MockProcess:
        def __init__(self, gen: str) -> None:
            self.gen = gen
            self.alive = True

        def poll(self):
            return None if self.alive else 0

    def _spawn() -> None:
        manager.binary_identity_path.unlink(missing_ok=True)
        manager._spawned_binary = manager._binary_resolver()
        manager._spawned_identity = _binary_identity(manager._spawned_binary)
        manager._spawned_store_args = manager._store_args()
        gen = binary.read_text()
        spawn_generations.append(gen)
        manager._process = MockProcess(gen)

    def _wait() -> None:
        # Simulate atomic binary replacement between exec and socket readiness on the first spawn.
        if len(spawn_generations) == 1:
            binary.write_text("avault-0.1.16-replaced-mid-spawn")
        manager._spawned_fingerprint = f"fp-{len(spawn_generations)}"

    def _term() -> None:
        proc = manager._process
        manager._process = None
        if proc is not None:
            proc.alive = False
            terminated.append(proc.gen)

    monkeypatch.setattr(manager, "_spawn_locked", _spawn)
    monkeypatch.setattr(manager, "_wait_for_socket_locked", _wait)
    monkeypatch.setattr(manager, "_terminate_process_locked", _term)
    monkeypatch.setattr(
        manager,
        "_socket_fingerprint",
        lambda *, expected_pid=None: manager._spawned_fingerprint if manager._process else None,
    )

    # Direct ensure_running() must refuse to record the new binary's identity for the old child.
    with pytest.raises(AvaultAgentBinaryMismatchError):
        manager.ensure_running()
    assert terminated == ["avault-0.1.15"]
    assert not manager.binary_identity_path.exists()
    assert manager.serves_current_binary() is False

    # ensure_current_binary() cleanly starts the new binary and records its matching identity.
    mismatches: list[bool] = []
    manager.ensure_current_binary(on_mismatch=lambda: mismatches.append(True))
    assert spawn_generations == ["avault-0.1.15", "avault-0.1.16-replaced-mid-spawn"]
    assert manager.serves_current_binary(fingerprint="fp-2") is True


def test_two_independent_managers_serialize_rotation_across_shared_socket(tmp_path, monkeypatch):
    from vibe.avault_agent import _binary_identity

    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15")
    socket_dir = Path(tempfile.mkdtemp(prefix="avault-xproc-", dir="/tmp"))
    socket_path = socket_dir / "avault.sock"

    # Two independent managers (modeling Web UI process + Controller process sharing one socket).
    web_mgr = AvaultAgentManager(socket_path=socket_path, binary_resolver=lambda: str(binary), store_args=lambda: [])
    ctrl_mgr = AvaultAgentManager(socket_path=socket_path, binary_resolver=lambda: str(binary), store_args=lambda: [])

    # Seed legacy pre-rc11 sidecar without store_args.
    legacy = _binary_identity(str(binary))
    assert legacy is not None
    web_mgr.binary_identity_path.write_text(json.dumps(legacy), encoding="utf-8")

    live_fp = {"value": "fp-stale"}
    web_started = threading.Event()
    allow_web_finish = threading.Event()
    spawns: list[str] = []
    mismatches: list[str] = []

    class MockProcess:
        def poll(self):
            return None

    def _wire(mgr: AvaultAgentManager, label: str, *, pause_in_spawn: bool = False) -> None:
        def _spawn() -> None:
            mgr.binary_identity_path.unlink(missing_ok=True)
            mgr._spawned_binary = mgr._binary_resolver()
            mgr._spawned_identity = _binary_identity(mgr._spawned_binary)
            mgr._spawned_store_args = mgr._store_args()
            if pause_in_spawn:
                web_started.set()
                assert allow_web_finish.wait(2.0)
            live_fp["value"] = f"fp-fresh-{label}"
            mgr._spawned_fingerprint = live_fp["value"]
            spawns.append(label)
            mgr._process = MockProcess()

        monkeypatch.setattr(mgr, "_spawn_locked", _spawn)
        monkeypatch.setattr(mgr, "_wait_for_socket_locked", lambda: None)
        monkeypatch.setattr(mgr, "_socket_fingerprint", lambda *, expected_pid=None: live_fp["value"])

    _wire(web_mgr, "web", pause_in_spawn=True)
    _wire(ctrl_mgr, "ctrl")

    def run_web() -> None:
        def _web_mismatch() -> None:
            mismatches.append("web")
            web_mgr.reset()
            live_fp["value"] = None

        web_mgr.ensure_current_binary(on_mismatch=_web_mismatch)

    t_web = threading.Thread(target=run_web)
    t_web.start()
    assert web_started.wait(2.0)

    ctrl_done = threading.Event()
    ctrl_result: dict[str, bool] = {}

    def run_ctrl() -> None:
        # Controller waits on the shared cross-process lock, then sees web's fresh generation!
        with ctrl_mgr.lifecycle_lock(create_parent=False):
            ctrl_result["serves_current"] = ctrl_mgr.serves_current_binary(fingerprint=live_fp["value"])
        ctrl_done.set()

    t_ctrl = threading.Thread(target=run_ctrl)
    t_ctrl.start()
    time.sleep(0.05)
    assert not ctrl_done.is_set(), "controller must block on the cross-process socket lock while web rotates"
    allow_web_finish.set()
    t_web.join(2.0)
    t_ctrl.join(2.0)

    assert not t_web.is_alive() and not t_ctrl.is_alive()
    assert spawns == ["web"]
    assert mismatches == ["web"]
    assert ctrl_result == {"serves_current": True}
    assert ctrl_mgr.serves_current_binary(fingerprint="fp-fresh-web") is True


def test_ensure_running_refuses_to_spawn_over_busy_inherited_listener(tmp_path, monkeypatch):
    """A busy inherited listener that rejects pubkey probes at capacity must never be
    attributed to a newly spawned child or stamped with the new binary's identity."""
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.16-new")
    socket_dir = Path(tempfile.mkdtemp(prefix="avault-busy-", dir="/tmp"))
    socket_path = socket_dir / "avault.sock"
    spawned: list[bool] = []
    ready = threading.Event()
    stop = threading.Event()
    pubkey_replies = [
        {"ok": False, "error": "agent busy at capacity"},
        {"ok": False, "error": "agent busy at capacity"},
        {"ok": True, "result": {"public_key": "old-pk", "fingerprint": "old-fp"}},
    ]

    def _serve_busy() -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(socket_path))
            listener.listen(8)
            listener.settimeout(0.05)
            ready.set()
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                with conn:
                    header = conn.recv(4)
                    if len(header) < 4:
                        continue
                    length = int.from_bytes(header, "big")
                    _ = conn.recv(length)
                    reply = pubkey_replies.pop(0) if pubkey_replies else {"ok": True, "result": {"public_key": "old-pk", "fingerprint": "old-fp"}}
                    _write_frame(conn, reply)

    thread = threading.Thread(target=_serve_busy, daemon=True)
    thread.start()
    assert ready.wait(2.0)
    try:
        manager = AvaultAgentManager(
            socket_path=socket_path,
            binary_resolver=lambda: str(binary),
            store_args=lambda: [],
        )
        monkeypatch.setattr(manager, "_spawn_locked", lambda: spawned.append(True))

        with pytest.raises(AvaultAgentError, match="busy|live listener"):
            manager.ensure_running()

        assert spawned == []
        assert not manager.binary_identity_path.exists()
        assert manager.serves_current_binary() is False
        # Listener returns to service after transient capacity error: still the old agent.
        assert AvaultAgentClient(socket_path).pubkey()["fingerprint"] == "old-fp"
    finally:
        stop.set()
        thread.join(2.0)


def test_socket_fingerprint_fails_closed_on_mismatched_or_unavailable_peer_pid(tmp_path, monkeypatch):
    """When verifying a newly launched child by expected_pid, only an exact peer PID match
    is accepted; both a different PID and an unavailable (None) kernel attestation fail closed."""
    from vibe import avault_agent as avault_agent_mod

    socket_dir = Path(tempfile.mkdtemp(prefix="avault-pid-", dir="/tmp"))
    socket_path = socket_dir / "avault.sock"
    ready = threading.Event()
    stop = threading.Event()

    def _serve() -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(socket_path))
            listener.listen(8)
            listener.settimeout(0.05)
            ready.set()
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                with conn:
                    header = conn.recv(4)
                    if len(header) < 4:
                        continue
                    length = int.from_bytes(header, "big")
                    _ = conn.recv(length)
                    _write_frame(conn, {"ok": True, "result": {"public_key": "pk", "fingerprint": "fp-child"}})

    srv = threading.Thread(target=_serve, daemon=True)
    srv.start()
    assert ready.wait(2.0)
    try:
        manager = AvaultAgentManager(socket_path=socket_path)

        # Matching peer PID -> accepted.
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_pid", lambda _sock: 4242)
        assert manager._socket_fingerprint(expected_pid=4242) == "fp-child"

        # Different peer PID -> rejected without reading/accepting.
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_pid", lambda _sock: 9999)
        assert manager._socket_fingerprint(expected_pid=4242) is None

        # Unavailable kernel attestation (None) -> rejected (fail closed).
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_pid", lambda _sock: None)
        assert manager._socket_fingerprint(expected_pid=4242) is None
    finally:
        stop.set()
        srv.join(2.0)


def test_cmdline_matches_avault_agent_socket_enforces_binary_and_exact_socket(tmp_path):
    from vibe.avault_agent import _cmdline_matches_avault_agent_socket, _exe_matches_avault

    target = tmp_path / "run" / "avault.sock"
    other = tmp_path / "other" / "avault.sock"
    target.parent.mkdir(parents=True, exist_ok=True)
    other.parent.mkdir(parents=True, exist_ok=True)

    # Positive cases: pre-rc11 `--store file` after or before `agent`, `--socket=`, plain form.
    assert _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--socket", str(target), "--idle-timeout-secs", "3600"],
        target,
    )
    assert _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--store", "file", "--socket", str(target)],
        target,
    )
    assert _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "--store", "file", "agent", f"--socket={target}"],
        target,
    )
    assert _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "--store=file", "agent", "--socket", str(target)],
        target,
    )

    # Negative cases: different home socket, relative --socket, non-avault wrapper/python, non-agent, missing --socket.
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--socket", str(other)],
        target,
    )
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--socket", "avault.sock"],
        target,
    )
    assert not _cmdline_matches_avault_agent_socket(
        ["/usr/bin/python3", "helper.py", "agent", "--socket", str(target)],
        target,
    )
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "seal", "--name", "FOO", "--socket", str(target)],
        target,
    )
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--idle-timeout-secs", "3600"],
        target,
    )

    # Symlink at the socket entry aliasing another home must never match.
    alias = tmp_path / "alias_run" / "avault.sock"
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(other)
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--socket", str(other)],
        alias,
    )

    # Symlink at run/ directory aliasing another home's run/ must also never match.
    alias_run_dir = tmp_path / "home_a" / "run"
    alias_run_dir.parent.mkdir(parents=True, exist_ok=True)
    alias_run_dir.symlink_to(other.parent)
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--socket", str(other)],
        alias_run_dir / "avault.sock",
    )

    # Parent traversal (`..`) in candidate `--socket` must be rejected before normalization.
    traversal_arg = str(tmp_path / "other" / ".." / "run" / "avault.sock")
    assert not _cmdline_matches_avault_agent_socket(
        ["/Users/x/.local/bin/avault", "agent", "--socket", traversal_arg],
        target,
    )

    # Kernel-reported executable image checks (including upgraded/deleted Linux binaries).
    assert _exe_matches_avault("/Users/x/.local/bin/avault")
    assert _exe_matches_avault("/home/u/.local/bin/avault (deleted)")
    assert not _exe_matches_avault("/usr/bin/python3")
    assert not _exe_matches_avault("")
    assert not _exe_matches_avault(None)


def test_reap_superseded_agents_preserves_attested_live_owner_and_reaps_orphans(monkeypatch):
    import os
    from types import SimpleNamespace
    import vibe.avault_agent as avault_agent_mod

    base = Path(tempfile.mkdtemp(prefix="avault-reap-", dir="/tmp"))
    socket_path = base / "avault.sock"
    other_socket = base / "other.sock"
    ready = threading.Event()
    stop = threading.Event()

    def _serve():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(socket_path))
            listener.listen(4)
            listener.settimeout(0.1)
            ready.set()
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                conn.close()

    srv = threading.Thread(target=_serve, daemon=True)
    srv.start()
    assert ready.wait(2.0)

    terminated: list[int] = []
    my_uid = os.getuid()

    def _fake_proc(
        pid: int,
        cmdline: list[str],
        uid: int = my_uid,
        exe: str | None = "/usr/local/bin/avault",
        create_time: float | None = None,
    ):
        ct = (1000.0 + pid) if create_time is None else create_time
        return SimpleNamespace(
            info={"pid": pid, "uids": SimpleNamespace(real=uid), "exe": exe, "cmdline": cmdline, "create_time": ct}
        )

    fake_procs = [
        _fake_proc(2001, ["/usr/local/bin/avault", "agent", "--socket", str(socket_path)]),  # live owner
        _fake_proc(1001, ["/old/avault", "agent", "--store", "file", "--socket", str(socket_path)], exe="/old/avault (deleted)"),  # orphan 1
        _fake_proc(1002, ["/old/avault", "--store", "file", "agent", "--socket", str(socket_path)]),  # orphan 2
        _fake_proc(3001, ["/usr/local/bin/avault", "agent", "--socket", str(other_socket)]),  # other home
        _fake_proc(4001, ["/old/avault", "agent", "--socket", str(socket_path)], uid=my_uid + 1),  # other uid
        _fake_proc(5001, ["/fake/avault", "agent", "--socket", str(socket_path)], exe="/usr/bin/python3"),  # forged argv0
        SimpleNamespace(info={"pid": 6001, "uids": SimpleNamespace(real=my_uid), "exe": "/old/avault", "cmdline": ["/old/avault", "agent", "--socket", str(socket_path)], "create_time": None}),  # missing birth time
    ]

    try:
        import psutil

        monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(fake_procs))
        monkeypatch.setattr(
            avault_agent_mod,
            "_terminate_verified_agent_pid",
            lambda pid, *, socket_path, expected_create_time=None: terminated.append(pid) or True,
        )
        manager = AvaultAgentManager(socket_path=socket_path)

        # Attested peer PID 2001: keep 2001, reap only verified same-UID/same-socket/avault-exe orphans 1001 & 1002.
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_pid", lambda _sock: 2001)
        assert manager.reap_superseded_agents(keep_live_owner=True) == 2
        assert terminated == [1001, 1002]

        # Unavailable peer PID against a live socket: fail closed for BOTH keep_live_owner=True and reset().
        terminated.clear()
        monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(fake_procs))
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_pid", lambda _sock: None)
        assert manager.reap_superseded_agents(keep_live_owner=True) == 0
        assert terminated == []
        sidecar = socket_path.with_name(f"{socket_path.name}.binary.json")
        sidecar.write_text('{"binary":"/old/avault"}', encoding="utf-8")
        assert manager.reset() is avault_agent_mod.RESET_DEFERRED
        assert terminated == []
        assert sidecar.exists(), "deferred reset must not unlink binary identity sidecar"

        # On explicit reset() with attested peer PID 2001, terminate 2001 + verified orphans 1001 & 1002 only.
        terminated.clear()
        monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(fake_procs))
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_pid", lambda _sock: 2001)
        reaped = manager.reset()
        assert reaped == 3
        assert terminated == [2001, 1001, 1002]
        assert not ({3001, 4001, 5001, 6001} & set(terminated))

        # Missing parent directory skips sweep without enumerating processes, and reset()
        # returns RESET_DEFERRED (no flock held) instead of authorizing filesystem cleanup.
        missing_mgr = AvaultAgentManager(socket_path=base / "missing-run" / "avault.sock")
        monkeypatch.setattr(psutil, "process_iter", lambda _attrs: (_ for _ in ()).throw(AssertionError("should not scan")))
        assert missing_mgr.reap_superseded_agents(keep_live_owner=True) == 0
        assert missing_mgr.reset() is avault_agent_mod.RESET_DEFERRED

        # Symlinked run/ directory raises AvaultAgentError on lifecycle_lock instead of yielding unlocked.
        alias_home = Path(tempfile.mkdtemp(prefix="avault-symlink-lock-", dir="/tmp"))
        (alias_home / "run").symlink_to(base)
        symlink_mgr = AvaultAgentManager(socket_path=alias_home / "run" / "avault.sock")
        with pytest.raises(avault_agent_mod.AvaultAgentError, match="symlinked"):
            with symlink_mgr.lifecycle_lock():
                pass
    finally:
        stop.set()
        srv.join(2.0)


def test_terminate_verified_agent_pid_rejects_drifted_birth_time_and_non_avault_exe(monkeypatch, tmp_path):
    import os
    from types import SimpleNamespace
    import psutil
    from vibe.avault_agent import _terminate_verified_agent_pid

    sock = tmp_path / "run" / "avault.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)
    my_uid = os.getuid()
    called: list[str] = []

    class _FakeProc:
        def __init__(self, *, exe: str, create_time: float):
            self._exe = exe
            self._ct = create_time

        def uids(self):
            return SimpleNamespace(real=my_uid)

        def create_time(self):
            return self._ct

        def exe(self):
            return self._exe

        def cmdline(self):
            return ["/usr/local/bin/avault", "agent", "--socket", str(sock)]

        def terminate(self):
            called.append("terminate")

        def wait(self, timeout=None):
            return 0

    # Drifted birth time (even 10ms) must be rejected.
    monkeypatch.setattr(psutil, "Process", lambda _pid: _FakeProc(exe="/usr/local/bin/avault", create_time=2000.01))
    assert not _terminate_verified_agent_pid(8888, socket_path=sock, expected_create_time=2000.00)
    assert called == []

    # Forged argv0 with non-avault kernel executable image must be rejected.
    monkeypatch.setattr(psutil, "Process", lambda _pid: _FakeProc(exe="/usr/bin/python3", create_time=2000.00))
    assert not _terminate_verified_agent_pid(8888, socket_path=sock, expected_create_time=2000.00)
    assert called == []

    # Exact birth time + kernel avault executable + matching absolute socket -> terminated.
    monkeypatch.setattr(psutil, "Process", lambda _pid: _FakeProc(exe="/usr/local/bin/avault", create_time=2000.00))
    assert _terminate_verified_agent_pid(8888, socket_path=sock, expected_create_time=2000.00)
    assert called == ["terminate"]


def test_lifecycle_lock_allows_symlinked_avibe_home_but_rejects_symlinks_below_home(monkeypatch, tmp_path):
    """A symlinked ~/.avibe home (trust anchor) is allowed, while symlinked run/ or avault.sock
    strictly below the home anchor are still rejected with AvaultAgentError."""
    from config import paths as config_paths
    import vibe.avault_agent as avault_agent_mod

    real_home = tmp_path / "volume-avibe-home"
    (real_home / "run").mkdir(parents=True)
    symlink_home = tmp_path / "dot-avibe"
    symlink_home.symlink_to(real_home)
    monkeypatch.setattr(config_paths, "get_vibe_remote_dir", lambda: symlink_home)

    # Normal run/ and avault.sock inside a symlinked home anchor -> allowed.
    home_sock = symlink_home / "run" / "avault.sock"
    mgr = AvaultAgentManager(socket_path=home_sock)
    with mgr.lifecycle_lock(create_parent=False):
        assert mgr.lock_path.exists()

    # Symlinked avault.sock below the symlinked home -> rejected.
    other_sock = tmp_path / "other.sock"
    other_sock.write_text("", encoding="utf-8")
    home_sock.symlink_to(other_sock)
    with pytest.raises(avault_agent_mod.AvaultAgentError, match="symlinked"):
        with mgr.lifecycle_lock(create_parent=False):
            pass
    home_sock.unlink()

    # Symlinked run/ directory below the symlinked home -> rejected.
    other_run = tmp_path / "other-run"
    other_run.mkdir()
    mgr.lock_path.unlink(missing_ok=True)
    (real_home / "run").rmdir()
    (real_home / "run").symlink_to(other_run)
    with pytest.raises(avault_agent_mod.AvaultAgentError, match="symlinked"):
        with mgr.lifecycle_lock(create_parent=False):
            pass


def test_terminate_verified_agent_pid_linux_nondumpable_comm_fallback(monkeypatch, tmp_path):
    """On Linux, real avault calls PR_SET_DUMPABLE=0 so /proc/<pid>/exe raises AccessDenied
    for same-UID non-root callers. Only on Linux and only on AccessDenied should verification
    fall back to kernel comm=='avault'; readable non-avault executables and non-Linux hosts
    must still fail closed."""
    import os
    from types import SimpleNamespace
    import psutil
    from vibe.avault_agent import _reap_matching_agent_processes, _terminate_verified_agent_pid

    sock = tmp_path / "run" / "avault.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)
    my_uid = os.getuid()
    called: list[int] = []

    class _FakeProc:
        def __init__(self, *, pid: int, exe_value: str | Exception, comm: str, uid: int = my_uid):
            self._pid = pid
            self._exe = exe_value
            self._comm = comm
            self._uid = uid
            self.info = {
                "pid": pid,
                "uids": SimpleNamespace(real=uid, effective=uid),
                "exe": None if isinstance(exe_value, Exception) else exe_value,
                "cmdline": ["/old/avault", "agent", "--store", "file", "--socket", str(sock)],
                "create_time": 3000.0 + pid,
            }

        def uids(self):
            return SimpleNamespace(real=self._uid, effective=self._uid)

        def create_time(self):
            return 3000.0 + self._pid

        def exe(self):
            if isinstance(self._exe, Exception):
                raise self._exe
            return self._exe

        def name(self):
            return self._comm

        def cmdline(self):
            return self.info["cmdline"]

        def terminate(self):
            called.append(self._pid)

        def wait(self, timeout=None):
            return 0

    # Linux + AccessDenied on exe + comm == "avault" -> terminated.
    monkeypatch.setattr(sys, "platform", "linux")
    p_nondump = _FakeProc(pid=9101, exe_value=psutil.AccessDenied(9101), comm="avault")
    p_wrong_comm = _FakeProc(pid=9102, exe_value=psutil.AccessDenied(9102), comm="python3")
    p_readable_lookalike = _FakeProc(pid=9103, exe_value="/usr/bin/python3", comm="avault")
    p_other_uid = _FakeProc(pid=9104, exe_value=psutil.AccessDenied(9104), comm="avault", uid=my_uid + 1)

    real_process_cls = psutil.Process
    procs_by_pid = {p._pid: p for p in (p_nondump, p_wrong_comm, p_readable_lookalike, p_other_uid)}
    monkeypatch.setattr(psutil, "Process", lambda pid: procs_by_pid[pid])
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter(procs_by_pid.values()))

    reaped = _reap_matching_agent_processes(sock, keep_pids=set())
    assert reaped == 1
    assert called == [9101]

    # Non-Linux (macOS) must NEVER fall back to comm on AccessDenied.
    called.clear()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert not _terminate_verified_agent_pid(9101, socket_path=sock, expected_create_time=3000.0 + 9101)
    assert called == []

    # Real psutil.Process on Linux must use direct os.readlink(/proc/<pid>/exe) + /proc/<pid>/comm,
    # bypassing psutil.Process.exe()'s argv[0] substitution completely.
    import vibe.avault_agent as avault_agent_mod

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(psutil, "Process", real_process_cls)
    real_proc = real_process_cls(os.getpid())
    monkeypatch.setattr(
        real_proc,
        "exe",
        lambda: (_ for _ in ()).throw(AssertionError("psutil.Process.exe() must not be used on Linux")),
    )
    monkeypatch.setattr(avault_agent_mod, "_read_linux_proc_exe", lambda _pid: (_ for _ in ()).throw(PermissionError("EACCES")))
    monkeypatch.setattr(avault_agent_mod, "_read_linux_proc_comm", lambda _pid: b"not_avault\n")
    assert not avault_agent_mod._proc_image_matches_avault(real_proc, pid=os.getpid(), psutil_mod=psutil)
    # A task name containing a trailing newline (b"avault\n\n") must NOT match exact b"avault\n".
    monkeypatch.setattr(avault_agent_mod, "_read_linux_proc_comm", lambda _pid: b"avault\n\n")
    assert not avault_agent_mod._proc_image_matches_avault(real_proc, pid=os.getpid(), psutil_mod=psutil)
    monkeypatch.setattr(avault_agent_mod, "_read_linux_proc_comm", lambda _pid: b"avault\n")
    assert avault_agent_mod._proc_image_matches_avault(real_proc, pid=os.getpid(), psutil_mod=psutil)
    monkeypatch.setattr(avault_agent_mod, "_read_linux_proc_exe", lambda _pid: "/usr/bin/python3")
    assert not avault_agent_mod._proc_image_matches_avault(real_proc, pid=os.getpid(), psutil_mod=psutil)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PR_SET_DUMPABLE=0 kernel test")
def test_reap_superseded_agents_real_linux_nondumpable_child_and_dumpable_lookalike(tmp_path):
    """Real Linux kernel proof:
    1. A real PR_SET_DUMPABLE=0 child whose /proc/<pid>/exe fails with kernel EACCES and whose
       kernel /proc/<pid>/comm is 'avault' is reaped.
    2. A PR_SET_DUMPABLE=0 child with wrong comm ('not_avault') whose argv[0] points to an
       existing executable 'avault' binary MUST survive (proving psutil's argv[0] guess is bypassed).
    3. A dumpable look-alike with forged argv[0] and forged comm=='avault' MUST survive because
       kernel os.readlink(/proc/<pid>/exe) resolves to 'not_avault'."""
    import os
    import shutil
    import subprocess

    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("C compiler unavailable for Linux PR_SET_DUMPABLE=0 child test")
    if os.geteuid() == 0:
        pytest.skip("Linux PR_SET_DUMPABLE=0 EACCES proof requires a non-root user")

    src = tmp_path / "stub.c"
    src.write_text(
        """
#include <stdio.h>
#include <stdlib.h>
#include <sys/prctl.h>
#include <unistd.h>
int main(void) {
    if (getenv("TEST_FORGE_COMM")) {
        prctl(PR_SET_NAME, "avault", 0, 0, 0);
    }
    if (getenv("TEST_NONDUMPABLE")) {
        if (prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0) return 2;
    }
    const char *ready = getenv("TEST_READY_FILE");
    if (ready) {
        FILE *fp = fopen(ready, "w");
        if (fp) { fputs("ready\\n", fp); fclose(fp); }
    }
    for (;;) pause();
}
""".lstrip(),
        encoding="utf-8",
    )
    avault_bin = tmp_path / "avault"
    lookalike_bin = tmp_path / "not_avault"
    subprocess.run([cc, "-O2", str(src), "-o", str(avault_bin)], check=True)
    shutil.copy2(avault_bin, lookalike_bin)

    socket_dir = Path(tempfile.mkdtemp(prefix="avault-linux-reap-", dir="/tmp"))
    socket_path = socket_dir / "avault.sock"
    ready_real = socket_dir / "real.ready"
    ready_wrong_comm = socket_dir / "wrong_comm.ready"
    ready_fake = socket_dir / "fake.ready"

    env_real = {**os.environ, "TEST_NONDUMPABLE": "1", "TEST_READY_FILE": str(ready_real)}
    env_wrong_comm = {**os.environ, "TEST_NONDUMPABLE": "1", "TEST_READY_FILE": str(ready_wrong_comm)}
    env_fake = {**os.environ, "TEST_FORGE_COMM": "1", "TEST_READY_FILE": str(ready_fake)}

    real_child = subprocess.Popen(
        [str(avault_bin), "agent", "--store", "file", "--socket", str(socket_path)],
        env=env_real,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    wrong_comm_child = subprocess.Popen(
        [str(avault_bin), "agent", "--store", "file", "--socket", str(socket_path)],
        executable=str(lookalike_bin),
        env=env_wrong_comm,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    fake_child = subprocess.Popen(
        [str(avault_bin), "agent", "--store", "file", "--socket", str(socket_path)],
        executable=str(lookalike_bin),
        env=env_fake,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (
            ready_real.exists() and ready_wrong_comm.exists() and ready_fake.exists()
        ):
            time.sleep(0.02)
        assert ready_real.exists() and ready_wrong_comm.exists() and ready_fake.exists()
        assert real_child.poll() is None and wrong_comm_child.poll() is None and fake_child.poll() is None

        # Verify actual kernel /proc/<pid>/exe readlink denial (not psutil's argv[0] guess).
        with pytest.raises(PermissionError):
            os.readlink(f"/proc/{real_child.pid}/exe")
        with pytest.raises(PermissionError):
            os.readlink(f"/proc/{wrong_comm_child.pid}/exe")
        assert Path(os.readlink(f"/proc/{fake_child.pid}/exe")).name == "not_avault"

        manager = AvaultAgentManager(socket_path=socket_path)
        assert manager.reap_superseded_agents(keep_live_owner=True) == 1
        assert real_child.wait(timeout=3.0) is not None
        assert wrong_comm_child.poll() is None, "nondumpable wrong-comm child with existing avault argv[0] must survive"
        assert fake_child.poll() is None, "dumpable look-alike with readable non-avault exe must survive"
    finally:
        for child in (real_child, wrong_comm_child, fake_child):
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3.0)
        shutil.rmtree(socket_dir, ignore_errors=True)
