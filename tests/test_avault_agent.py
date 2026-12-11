from __future__ import annotations

import json
import os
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
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._thread.start()
        assert self._ready.wait(2)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        self._thread.join(2)

    def _serve(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.socket_path))
            listener.listen(8)
            listener.settimeout(0.05)
            self._ready.set()
            idx = 0
            while not self._stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                with conn:
                    header = conn.recv(4)
                    if len(header) < 4:
                        continue
                    length = int.from_bytes(header, "big")
                    body = conn.recv(length)
                    if not body:
                        continue
                    self.requests.append(json.loads(body.decode("utf-8")))
                    response = self.responses[min(idx, len(self.responses) - 1)]
                    idx += 1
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
    import hashlib
    from core.avault_verification import write_agent_launch_receipt
    from vibe.runtime import process_start_token

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True)
    binary = tmp_path / "avault"
    binary.write_bytes(b"fake-avault-v1")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    socket_path = Path(tempfile.mkdtemp(prefix="avault-live-", dir="/tmp")) / "s"
    with FakeAgentServer(socket_path, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp"}}]) as server:
        token = process_start_token(os.getpid())
        assert token is not None
        write_agent_launch_receipt(
            home_dir=home,
            socket_path=socket_path,
            pid=os.getpid(),
            start_token=token,
            exec_path=str(binary),
            sha256=digest,
            target="macos-arm64",
            store_args=["--store", "file"],
            fingerprint="fp",
        )
        manager = AvaultAgentManager(
            socket_path=socket_path,
            home_dir=lambda: home,
            current_digest_resolver=lambda: digest,
            version_lookup=lambda _t, d: "0.1.16" if d == digest else None,
            staged_verifier=lambda p, d, _t: p == str(binary) and d == digest,
        )
        monkeypatch.setattr(manager, "_spawn_locked", lambda: pytest.fail("live agent socket should be reused"))

        manager.ensure_running()
        manager.reset()

    assert [request["type"] for request in server.requests] == ["pubkey"]


def test_agent_manager_does_not_kill_owned_agent_on_slow_liveness_probe(tmp_path, monkeypatch):
    socket_path = Path(tempfile.mkdtemp(prefix="avault-slow-", dir="/tmp")) / "s"
    socket_path.touch()
    manager = AvaultAgentManager(socket_path=socket_path)
    manager._process = MockProcess()
    monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)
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
    monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)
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
    def __init__(self, *, wait_timeout: bool = False, pid: int | None = None):
        self.terminated = False
        self.killed = False
        self.wait_timeout = wait_timeout
        self.wait_calls = 0
        self.pid = os.getpid() if pid is None else pid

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


def _fake_launch_for(binary: Path, *, version: str = "0.1.16", target: str = "macos-arm64"):
    import hashlib
    from core.avault_verification import VerifiedAvaultLaunch

    data = binary.read_bytes()
    return VerifiedAvaultLaunch(
        exec_path=str(binary),
        exec_dir=str(binary.parent),
        source_path=str(binary),
        resolved_source_path=str(binary),
        version=version,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        target=target,
    )


def _spawn_recording_manager(binary: Path, tmp_path: Path, monkeypatch) -> tuple[AvaultAgentManager, FakeAgentServer]:
    import hashlib
    from core.avault_verification import clear_agent_launch_receipt

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True, exist_ok=True)
    socket_path = Path(tempfile.mkdtemp(prefix="avault-ident-", dir="/tmp")) / "s"
    server = FakeAgentServer(socket_path, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp-recorded"}}])

    def _current_digest() -> str | None:
        return hashlib.sha256(binary.read_bytes()).hexdigest() if binary.exists() else None

    manager = AvaultAgentManager(
        socket_path=socket_path,
        home_dir=lambda: home,
        launch_preparer=lambda: _fake_launch_for(binary),
        current_digest_resolver=_current_digest,
        version_lookup=lambda _t, _d: "0.1.16",
        staged_verifier=lambda p, d, _t: Path(p).exists() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == d,
    )
    monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)
    monkeypatch.setattr(manager, "_socket_responds", lambda: False)

    def _spawn() -> None:
        clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
        manager._spawned_launch = manager._prepare_launch()
        manager._spawned_store_args = manager._store_args()
        manager._spawned_fingerprint = "fp-recorded"
        manager._process = MockProcess(pid=os.getpid())

    monkeypatch.setattr(manager, "_spawn_locked", _spawn)
    monkeypatch.setattr(manager, "_wait_for_socket_locked", lambda: None)
    return manager, server


def test_agent_manager_records_the_binary_it_started(tmp_path, monkeypatch):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    manager, server = _spawn_recording_manager(binary, tmp_path, monkeypatch)
    with server:
        assert manager.serves_current_binary() is False
        manager.ensure_running()

        receipt = manager.recorded_identity()
        assert receipt is not None
        assert receipt["schema"] == 2
        assert receipt["pid"] == os.getpid()
        assert manager.serves_current_binary() is True
        assert not manager.binary_identity_path.exists()
        manager.reset()


def test_agent_manager_distrusts_an_agent_after_the_binary_is_replaced(tmp_path, monkeypatch):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    manager, server = _spawn_recording_manager(binary, tmp_path, monkeypatch)
    with server:
        manager.ensure_running()
        assert manager.serves_current_binary() is True

        binary.write_text("v2-replaced")

        assert manager.serves_current_binary() is False
        manager.reset()


def test_agent_manager_distrusts_an_agent_it_did_not_record(tmp_path):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    socket_path = Path(tempfile.mkdtemp(prefix="avault-unrec-", dir="/tmp")) / "s"
    manager = AvaultAgentManager(socket_path=socket_path, home_dir=lambda: tmp_path / "home", binary_resolver=lambda: str(binary))

    assert manager.serves_current_binary() is False


def test_agent_manager_reset_clears_binary_identity(tmp_path, monkeypatch):
    binary = tmp_path / "avault"
    binary.write_text("v1")
    manager, server = _spawn_recording_manager(binary, tmp_path, monkeypatch)
    with server:
        manager.ensure_running()
        assert manager.recorded_identity() is not None

        manager.reset()

        assert manager.recorded_identity() is None
        assert manager.serves_current_binary() is False


def test_agent_manager_ensure_current_binary_rotates_legacy_store_args_and_skips_mismatch_on_cold_start(
    tmp_path, monkeypatch
):
    import hashlib
    from core.avault_verification import clear_agent_launch_receipt, write_agent_launch_receipt
    from vibe.runtime import process_start_token

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True)
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    socket_path = Path(tempfile.mkdtemp(prefix="avault-rot-", dir="/tmp")) / "s"
    spawns: list[list[str]] = []
    mismatches: list[str] = []

    with FakeAgentServer(socket_path, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp-rot-0"}}] * 10):
        manager = AvaultAgentManager(
            socket_path=socket_path,
            home_dir=lambda: home,
            launch_preparer=lambda: _fake_launch_for(binary),
            current_digest_resolver=lambda: digest,
            version_lookup=lambda _t, _d: "0.1.16",
            staged_verifier=lambda p, d, _t: p == str(binary) and d == digest,
            store_args=lambda: [],
        )
        socket_alive = {"value": False}

        def _spawn() -> None:
            clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
            manager._spawned_launch = manager._prepare_launch()
            manager._spawned_store_args = manager._store_args()
            manager._spawned_fingerprint = f"fp-rot-{len(spawns)}"
            spawns.append(list(manager._spawned_store_args))
            manager._process = MockProcess(pid=os.getpid())
            socket_alive["value"] = True

        monkeypatch.setattr(manager, "_socket_responds", lambda: socket_alive["value"])
        monkeypatch.setattr(
            manager,
            "_socket_fingerprint",
            lambda *, expected_pid=None: manager._spawned_fingerprint if socket_alive["value"] else None,
        )
        monkeypatch.setattr(manager, "_spawn_locked", _spawn)
        monkeypatch.setattr(manager, "_wait_for_socket_locked", lambda: None)

        # Simulate cold start (no receipt & no socket):
        monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)
        monkeypatch.setattr(manager, "_has_existing_agent_locked", lambda: False)
        monkeypatch.setattr(manager, "inspect_live_agent", lambda **_kw: "absent" if not socket_alive["value"] else "current")
        manager.ensure_current_binary(on_mismatch=lambda: mismatches.append("cold"))
        assert mismatches == []
        assert spawns == [[]]

        # Restore real inspect_live_agent and write a receipt with mismatched store_args.
        monkeypatch.undo()
        monkeypatch.setattr(manager, "_socket_responds", lambda: socket_alive["value"])
        monkeypatch.setattr(
            manager,
            "_socket_fingerprint",
            lambda *, expected_pid=None: manager._spawned_fingerprint if socket_alive["value"] else None,
        )
        monkeypatch.setattr(manager, "_spawn_locked", _spawn)
        monkeypatch.setattr(manager, "_wait_for_socket_locked", lambda: None)

        token = process_start_token(os.getpid())
        assert token is not None
        write_agent_launch_receipt(
            home_dir=home,
            socket_path=socket_path,
            pid=os.getpid(),
            start_token=token,
            exec_path=str(binary),
            sha256=digest,
            target="macos-arm64",
            store_args=["--store", "file"],
            fingerprint="fp-rot-0",
        )
        manager._process = None
        assert manager.serves_current_binary() is False

        def _on_mismatch() -> None:
            mismatches.append("rotated")
            clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
            socket_alive["value"] = False

        monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)
        manager.ensure_current_binary(on_mismatch=_on_mismatch)
        assert mismatches == ["rotated"]
        assert spawns == [[], []]
        assert manager.serves_current_binary() is True
        clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)


def test_agent_manager_rejects_binary_swap_during_startup_and_rotates(tmp_path, monkeypatch):
    import hashlib
    from core.avault_verification import clear_agent_launch_receipt
    from vibe.avault_agent import AvaultAgentBinaryMismatchError

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True)
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15")
    socket_path = Path(tempfile.mkdtemp(prefix="avault-swap-", dir="/tmp")) / "s"
    with FakeAgentServer(socket_path, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp-2"}}] * 5):
        manager = AvaultAgentManager(
            socket_path=socket_path,
            home_dir=lambda: home,
            launch_preparer=lambda: _fake_launch_for(binary),
            current_digest_resolver=lambda: hashlib.sha256(binary.read_bytes()).hexdigest(),
            version_lookup=lambda _t, _d: "0.1.16",
            staged_verifier=lambda p, d, _t: Path(p).exists() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == d,
            store_args=lambda: [],
        )
        terminated: list[str] = []
        spawn_generations: list[str] = []

        class _SwapProc(MockProcess):
            def __init__(self, gen: str) -> None:
                super().__init__(pid=os.getpid())
                self.gen = gen
                self.alive = True

            def poll(self):
                return None if self.alive else 0

        def _spawn() -> None:
            clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
            manager._spawned_launch = manager._prepare_launch()
            manager._spawned_store_args = manager._store_args()
            gen = binary.read_text()
            spawn_generations.append(gen)
            manager._process = _SwapProc(gen)

        def _wait() -> None:
            if len(spawn_generations) == 1:
                binary.write_text("avault-0.1.16-replaced-mid-spawn")
            manager._spawned_fingerprint = f"fp-{len(spawn_generations)}"

        def _term() -> None:
            proc = manager._process
            manager._process = None
            if proc is not None:
                proc.alive = False
                terminated.append(proc.gen)

        monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)
        monkeypatch.setattr(manager, "_spawn_locked", _spawn)
        monkeypatch.setattr(manager, "_wait_for_socket_locked", _wait)
        monkeypatch.setattr(manager, "_terminate_process_locked", _term)
        monkeypatch.setattr(
            manager,
            "_socket_fingerprint",
            lambda *, expected_pid=None: manager._spawned_fingerprint if manager._process else None,
        )

        # Direct ensure_running() must refuse to publish receipt if staged image changed mid-spawn.
        with pytest.raises(AvaultAgentBinaryMismatchError):
            manager.ensure_running()
        assert terminated == ["avault-0.1.15"]
        assert manager.recorded_identity() is None
        assert manager.serves_current_binary() is False

        # Re-open fresh socket for second attempt (first failure unlinked it).
        socket_path_2 = Path(tempfile.mkdtemp(prefix="avault-swap2-", dir="/tmp")) / "s"
        with FakeAgentServer(socket_path_2, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp-2"}}] * 5):
            manager.socket_path = socket_path_2
            mismatches: list[bool] = []
            manager.ensure_current_binary(on_mismatch=lambda: mismatches.append(True))
            assert spawn_generations == ["avault-0.1.15", "avault-0.1.16-replaced-mid-spawn"]
            assert manager.serves_current_binary(fingerprint="fp-2") is True
            clear_agent_launch_receipt(home_dir=home, socket_path=socket_path_2)


def test_two_independent_managers_serialize_rotation_across_shared_socket(tmp_path, monkeypatch):
    import hashlib
    from core.avault_verification import clear_agent_launch_receipt

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True)
    binary = tmp_path / "avault"
    binary.write_text("avault-0.1.15")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    socket_dir = Path(tempfile.mkdtemp(prefix="avault-xproc-", dir="/tmp"))
    socket_path = socket_dir / "avault.sock"

    with FakeAgentServer(socket_path, [{"ok": True, "result": {"public_key": "pk", "fingerprint": "fp-fresh-web"}}] * 10):
        common = dict(
            socket_path=socket_path,
            home_dir=lambda: home,
            launch_preparer=lambda: _fake_launch_for(binary),
            current_digest_resolver=lambda: digest,
            version_lookup=lambda _t, _d: "0.1.16",
            staged_verifier=lambda p, d, _t: p == str(binary) and d == digest,
            store_args=lambda: [],
        )
        web_mgr = AvaultAgentManager(**common)
        ctrl_mgr = AvaultAgentManager(**common)

        # Seed legacy in-home sidecar only (no OS-runtime receipt -> must be treated as mismatch).
        web_mgr.binary_identity_path.write_text('{"binary":"/old"}', encoding="utf-8")

        live_fp: dict[str, str | None] = {"value": "fp-stale"}
        web_started = threading.Event()
        allow_web_finish = threading.Event()
        spawns: list[str] = []
        mismatches: list[str] = []

        def _wire(mgr: AvaultAgentManager, label: str, *, pause_in_spawn: bool = False) -> None:
            def _spawn() -> None:
                clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
                mgr._spawned_launch = mgr._prepare_launch()
                mgr._spawned_store_args = mgr._store_args()
                if pause_in_spawn:
                    web_started.set()
                    assert allow_web_finish.wait(2.0)
                live_fp["value"] = f"fp-fresh-{label}"
                mgr._spawned_fingerprint = live_fp["value"]
                spawns.append(label)
                mgr._process = MockProcess(pid=os.getpid())

            monkeypatch.setattr(mgr, "_spawn_locked", _spawn)
            monkeypatch.setattr(mgr, "_wait_for_socket_locked", lambda: None)
            monkeypatch.setattr(mgr, "_socket_fingerprint", lambda *, expected_pid=None: live_fp["value"])

        _wire(web_mgr, "web", pause_in_spawn=True)
        _wire(ctrl_mgr, "ctrl")
        monkeypatch.setattr("vibe.avault_agent._socket_is_connectable", lambda _p: False)

        def run_web() -> None:
            def _web_mismatch() -> None:
                mismatches.append("web")
                clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)
                live_fp["value"] = None

            web_mgr.ensure_current_binary(on_mismatch=_web_mismatch)

        t_web = threading.Thread(target=run_web)
        t_web.start()
        assert web_started.wait(2.0)

        ctrl_done = threading.Event()
        ctrl_result: dict[str, bool] = {}

        def run_ctrl() -> None:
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
        clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)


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

        with pytest.raises(AvaultAgentError, match="unattested|busy|live listener"):
            manager.ensure_running()

        assert spawned == []
        assert not manager.binary_identity_path.exists()
        assert manager.serves_current_binary() is False
        # Unattested listener never received any pubkey frame from manager.
        assert len(pubkey_replies) == 3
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

        # Matching peer PID and UID -> accepted.
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_credentials", lambda _sock: (4242, os.getuid()))
        assert manager._socket_fingerprint(expected_pid=4242) == "fp-child"

        # Different peer UID -> rejected.
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_credentials", lambda _sock: (4242, os.getuid() + 1))
        assert manager._socket_fingerprint(expected_pid=4242) is None

        # Different peer PID -> rejected without reading/accepting.
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_credentials", lambda _sock: (9999, os.getuid()))
        assert manager._socket_fingerprint(expected_pid=4242) is None

        # Unavailable kernel attestation (None) -> rejected (fail closed).
        monkeypatch.setattr(avault_agent_mod, "_socket_peer_credentials", lambda _sock: (None, None))
        assert manager._socket_fingerprint(expected_pid=4242) is None
    finally:
        stop.set()
        srv.join(2.0)


def test_reset_uses_receipt_attested_termination_and_never_signals_unattested_pids(tmp_path, monkeypatch):
    from core.avault_verification import clear_agent_launch_receipt, write_agent_launch_receipt
    import vibe.avault_agent as avault_agent_mod

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True)
    base = Path(tempfile.mkdtemp(prefix="avault-reap-", dir="/tmp"))
    socket_path = base / "avault.sock"
    terminated: list[tuple[int, str]] = []
    monkeypatch.setattr(
        avault_agent_mod,
        "_terminate_receipted_agent_pid",
        lambda pid, *, expected_start_token: terminated.append((pid, expected_start_token)) or True,
    )
    manager = AvaultAgentManager(socket_path=socket_path, home_dir=lambda: home)

    # Without an authoritative OS-runtime receipt, reset() never signals any PID (even if forged .binary.json exists).
    manager.binary_identity_path.write_text('{"pid":2001,"binary":"/fake"}', encoding="utf-8")
    assert manager.reset() == 0
    assert terminated == []
    assert not manager.binary_identity_path.exists()

    # With an authoritative OS-runtime receipt, reset() passes exact (pid, start_token) to identity-bound termination.
    write_agent_launch_receipt(
        home_dir=home,
        socket_path=socket_path,
        pid=2001,
        start_token="boot-id:42",
        exec_path=str(tmp_path / "staged" / "avault"),
        sha256="a" * 64,
        target="linux-x64",
        store_args=["--store", "file"],
        fingerprint="fp-2001",
    )
    # keep_live_owner=True preserves the receipted live owner.
    assert manager.reap_superseded_agents(keep_live_owner=True) == 0
    assert terminated == []
    # Explicit reset() terminates the receipted PID and clears the receipt.
    assert manager.reset() == 1
    assert terminated == [(2001, "boot-id:42")]
    assert manager.recorded_identity() is None

    # Missing parent directory returns RESET_DEFERRED (no flock held).
    missing_mgr = AvaultAgentManager(socket_path=base / "missing-run" / "avault.sock", home_dir=lambda: home)
    assert missing_mgr.reap_superseded_agents(keep_live_owner=True) == 0
    assert missing_mgr.reset() is avault_agent_mod.RESET_DEFERRED

    # Symlinked run/ directory raises AvaultAgentError on lifecycle_lock.
    alias_home = Path(tempfile.mkdtemp(prefix="avault-symlink-lock-", dir="/tmp"))
    (alias_home / "run").symlink_to(base)
    symlink_mgr = AvaultAgentManager(socket_path=alias_home / "run" / "avault.sock", home_dir=lambda: alias_home)
    with pytest.raises(avault_agent_mod.AvaultAgentError, match="symlinked"):
        with symlink_mgr.lifecycle_lock():
            pass
    clear_agent_launch_receipt(home_dir=home, socket_path=socket_path)


def test_terminate_receipted_agent_pid_uses_pidfd_and_rejects_token_or_uid_mismatch(monkeypatch):
    from types import SimpleNamespace
    import psutil
    import vibe.avault_agent as avault_agent_mod

    my_uid = os.getuid()
    sent: list[tuple[int, int]] = []
    closed: list[int] = []
    state = {"uid": my_uid, "token": "boot-id:1234", "alive": True}

    class _FakeProc:
        def uids(self):
            return SimpleNamespace(real=state["uid"], effective=state["uid"])

    def _fake_pidfd_open(pid: int, flags: int = 0) -> int:
        assert pid == 8888 and flags == 0
        return 77

    def _fake_pidfd_send_signal(fd: int, sig: int) -> None:
        assert fd == 77
        if sig == 0:
            if not state["alive"]:
                raise ProcessLookupError
            return
        sent.append((fd, sig))
        if sig == signal.SIGTERM:
            state["alive"] = False

    monkeypatch.setattr(psutil, "Process", lambda _pid: _FakeProc())
    monkeypatch.setattr(avault_agent_mod, "process_start_token", lambda _pid: state["token"])
    monkeypatch.setattr(os, "pidfd_open", _fake_pidfd_open, raising=False)
    monkeypatch.setattr(signal, "pidfd_send_signal", _fake_pidfd_send_signal, raising=False)
    real_close = os.close
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd) if fd == 77 else real_close(fd))

    # Mismatched start_token -> never signals, closes pidfd.
    assert not avault_agent_mod._terminate_receipted_agent_pid(8888, expected_start_token="boot-id:9999")
    assert sent == [] and closed == [77]

    # Mismatched UID -> never signals, closes pidfd.
    closed.clear()
    state["uid"] = my_uid + 1
    assert not avault_agent_mod._terminate_receipted_agent_pid(8888, expected_start_token="boot-id:1234")
    assert sent == [] and closed == [77]

    # Matching UID + start_token -> signals via pidfd, closes pidfd.
    closed.clear()
    state["uid"] = my_uid
    assert avault_agent_mod._terminate_receipted_agent_pid(8888, expected_start_token="boot-id:1234")
    assert sent == [(77, signal.SIGTERM)] and closed == [77]

    # Platform without pidfd -> refuses numeric kill(pid).
    sent.clear()
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    assert not avault_agent_mod._terminate_receipted_agent_pid(8888, expected_start_token="boot-id:1234")
    assert sent == []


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



