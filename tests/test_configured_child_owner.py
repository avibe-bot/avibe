"""Restart recovery must use only private launch receipts and verified OS identities."""
import asyncio
import json
import os
import shutil
import sys
from contextlib import contextmanager, suppress
from functools import partial
from types import SimpleNamespace

import psutil
import pytest

from config import paths
from core import configured_backend_runtime as configured
from core.process_isolation import PROCESS_IDENTITY_ENV, capture_spawned_process_identity, fingerprint_process_marker, new_process_identity_marker
from modules.agents.acp import child_owner
from modules.agents.acp.client import AcpClient, AcpTransportError
from storage import configured_assistants as registry
from storage.db import get_cached_sqlite_engine
from tests.helpers.fake_acp_server import fake_acp_server_command
from vibe import runtime

BACKEND = "assistant-1234567890abcdef"
pytestmark = pytest.mark.usefixtures("configured_service_lock")


def test_empty_registry_and_receipt_state_need_no_process_work_or_files(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    sentinel = root / "keep"
    sentinel.write_bytes(b"existing state")
    monkeypatch.setattr(paths, "get_state_dir", lambda: root)
    monkeypatch.setattr(configured, "definitions", lambda: [])
    ctl = SimpleNamespace()
    configured.register_enabled(ctl)
    owner = child_owner.for_controller(ctl)
    with monkeypatch.context() as m:
        m.setattr(child_owner.os, "scandir", lambda *_: pytest.fail("empty state must not enumerate"))
        m.setattr(child_owner, "reap_marked_processes", lambda *a, **kw: pytest.fail("unexpected signal/scan"))
        m.setattr(child_owner, "reap_orphaned_process_tree", lambda *a, **kw: pytest.fail("unexpected reap"))
        owner.sweep()
    assert list(root.iterdir()) == [sentinel] and sentinel.read_bytes() == b"existing state"


@pytest.mark.asyncio
async def test_receipt_is_required_before_exec_and_removed_only_after_close(tmp_path, monkeypatch):
    owner = child_owner.ConfiguredChildOwner(tmp_path / "receipts")
    argv = fake_acp_server_command(state_file=tmp_path / "command-canary")
    env = {**os.environ, "ACP_TEST_CANARY": "env-canary"}
    client = AcpClient(argv, env=env, prepare_launch=partial(owner.prepare, BACKEND))
    spawn = asyncio.create_subprocess_exec
    observed = []

    async def observe(*args, **kwargs):
        path, = owner.root.rglob("*.json")
        marker = kwargs["env"][PROCESS_IDENTITY_ENV]
        before = json.loads(path.read_bytes())
        assert before == {"backend": BACKEND, "worker_fingerprint": fingerprint_process_marker(marker)}
        assert all(s not in path.read_text() for s in (marker, "command-canary", "env-canary"))
        if os.name != "nt":
            assert all(p.stat().st_mode & 0o077 == 0 for p in (owner.root, path.parent, path))
        observed.append(path)
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    with monkeypatch.context() as m:
        def no_write(*_):
            raise OSError("fixture receipt unavailable")
        m.setattr(child_owner, "write_atomic", no_write)
        with pytest.raises(OSError):
            await client.start()
        assert observed == [] and client.pid is None
    try:
        await client.start()
        await client.initialize()
        path, = observed
        data = json.loads(path.read_text())
        assert set(data) == {"backend", "worker_fingerprint", "pid", "create_time"}
        assert data["pid"] == client.pid and data["create_time"] == psutil.Process(client.pid).create_time()
        assert not any(s in path.read_text() for s in ("command-canary", "env-canary"))
    finally:
        await client.close()
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_only", [False, True])
async def test_next_owner_reaps_survivor_after_definition_deletion(tmp_path, monkeypatch, marker_only):
    # Two separate exclusive owner lifetimes. Keep the test's original child
    # handle only to observe its exit, never to help the second owner find it.
    engine = get_cached_sqlite_engine(paths.get_sqlite_state_path())
    with engine.begin() as conn:
        backend = registry.create(conn, name="Fixture", verified=registry.CheckedCommand("fixture", False, []))
    owner = child_owner.for_controller(SimpleNamespace())
    peer = AcpClient(fake_acp_server_command(config={"holdAfterEof": True}), env=dict(os.environ),
                     prepare_launch=partial(owner.prepare, backend))
    control = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
    try:
        await peer.start()
        await peer.initialize()
        pid = peer.pid
        birth = psutil.Process(pid).create_time()
        path, = owner.root.rglob("*.json")
        data = json.loads(path.read_text())
        assert data["pid"] == pid and data["create_time"] == birth
        if not marker_only:
            # Force an unconfirmed close without helping the successor. EOF alone
            # is not sufficient: this fake peer deliberately stays alive after EOF.
            with monkeypatch.context() as m:
                m.setattr("modules.agents.acp.client.terminate_process_tree_by_pid", lambda *a, **kw: False)
                m.setattr("modules.agents.acp.client._reap_process_tree", lambda *a: False)
                with pytest.raises(AcpTransportError, match="unconfirmed"):
                    await peer.close(graceful_timeout=0.05)
            assert path.exists() and psutil.Process(pid).create_time() == birth
        else:
            # Durable state if the old owner died after exec but before bind.
            child_owner.write_atomic(path, json.dumps({k: data[k] for k in ("backend", "worker_fingerprint")}))
        with engine.begin() as conn:
            registry.remove(conn, backend)
        runtime.release_service_instance_lock(verify_owner=True)
        with monkeypatch.context() as m:
            copy = tmp_path / "copied-home"
            m.setenv("AVIBE_HOME", str(copy))
            runtime.acquire_service_instance_lock()
            try:
                copied_owner = child_owner.for_controller(SimpleNamespace())
                shutil.copytree(owner.root, copied_owner.root)
                await asyncio.to_thread(copied_owner.sweep)
                assert not list(copied_owner.root.rglob("*.json"))
                assert path.exists() and psutil.Process(pid).create_time() == birth
            finally:
                runtime.release_service_instance_lock(verify_owner=True)
        next_owner = child_owner.for_controller(SimpleNamespace())
        next_owner.sweep()  # No exclusive ownership yet; cannot signal.
        assert path.exists() and psutil.Process(pid).create_time() == birth
        runtime.acquire_service_instance_lock()
        with pytest.raises(RuntimeError, match="assistant_recovery_pending"):
            next_owner.prepare(backend, fingerprint_process_marker(new_process_identity_marker()))
        other = next_owner.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
        with monkeypatch.context() as m:
            original = child_owner._private

            def inaccessible(target, **kwargs):
                if target == path:
                    raise PermissionError("fixture receipt inaccessible")
                original(target, **kwargs)

            m.setattr(child_owner, "_private", inaccessible)
            with pytest.raises((PermissionError, RuntimeError)):
                next_owner.prepare(backend, fingerprint_process_marker(new_process_identity_marker()))
            await asyncio.to_thread(next_owner.sweep)
            assert path.exists() and psutil.Process(pid).create_time() == birth
        for _ in range(6):
            await asyncio.to_thread(next_owner.sweep)
            if not path.exists():
                break
        assert not path.exists() and not psutil.pid_exists(pid)
        assert other.path.exists() and control.returncode is None and psutil.pid_exists(control.pid)
    finally:
        if control.returncode is None:
            control.terminate()
        await control.wait()
        await peer.close(graceful_timeout=0.1, terminate_timeout=0.1)


@pytest.mark.parametrize("payload", [b"{", b"x" * 1025, b"extra-key"])
def test_invalid_records_neither_authorize_nor_hold_admission(tmp_path, monkeypatch, caplog, payload):
    previous = child_owner.ConfiguredChildOwner(tmp_path / "receipts")
    receipt = previous.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
    if payload == b"extra-key":
        data = json.loads(receipt.path.read_text())
        payload = json.dumps({**data, "command": "private-fixture-canary"}).encode()
    child_owner.write_atomic(receipt.path, payload)
    (receipt.path.parent / "private-fixture-canary.json").write_bytes(b"unrelated")
    monkeypatch.setattr(child_owner, "reap_marked_processes", lambda *a, **kw: pytest.fail("invalid record used"))
    monkeypatch.setattr(child_owner, "reap_orphaned_process_tree", lambda *a, **kw: pytest.fail("invalid identity used"))
    successor = child_owner.ConfiguredChildOwner(previous.root)
    successor.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
    for _ in range(3):
        successor.sweep()
    assert sum(r.getMessage() == "Ignoring malformed configured ACP receipt" for r in caplog.records) == 1
    assert "private-fixture-canary" not in caplog.text


def test_unconfirmed_receipt_does_not_starve_other_backends_or_exceed_scan_budget(tmp_path, monkeypatch):
    previous = child_owner.ConfiguredChildOwner(tmp_path / "receipts")
    stuck = previous.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
    for i in range(75):
        (stuck.path.parent / f"unrelated-{i}").touch()
    other = previous.prepare("assistant-1111111111111111", fingerprint_process_marker(new_process_identity_marker()))
    successor = child_owner.ConfiguredChildOwner(previous.root)
    visits, attempts = [], []
    orig_scan = os.scandir

    @contextmanager
    def counted_scan(path):
        with orig_scan(path) as entries:
            def counted():
                for entry in entries:
                    visits.append(1)
                    yield entry
            yield counted()

    def reap(*args, worker_fingerprint):
        attempts.append(worker_fingerprint)
        return "unconfirmed" if worker_fingerprint == stuck.fingerprint else "gone"

    monkeypatch.setattr(child_owner, "reap_marked_processes", reap)
    with monkeypatch.context() as m:
        m.setattr(os, "scandir", counted_scan)
        for _ in range(12):
            v, a = len(visits), len(attempts)
            successor.sweep()
            assert len(visits) - v <= 32 and len(attempts) - a <= 1
            assert stuck.path.exists()
        assert len(visits) >= 75 and attempts.count(stuck.fingerprint) >= 2
        assert not other.path.exists()
    with pytest.raises(RuntimeError, match="pending"):
        successor.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))


@pytest.mark.parametrize("case", ["prior-boot", "near-boot", "windows-later", "windows-rounded", "missing-leader", "readable", "marker-unconfirmed"])
def test_unreadable_occupant_only_releases_on_independent_negative_evidence(tmp_path, monkeypatch, case):
    if case.startswith("windows") and os.name != "nt":
        pytest.skip("native Windows birth-time proof")
    previous = child_owner.ConfiguredChildOwner(tmp_path / "receipts")
    receipt = previous.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
    receipt.bind(child_owner.PersistedProcessIdentity(48210, 1000.0, receipt.fingerprint))
    boot = 100 if case.startswith("windows") else 1001 if case == "near-boot" else 1100
    monkeypatch.setattr(child_owner, "psutil", SimpleNamespace(boot_time=lambda: boot, Error=psutil.Error))
    calls = []

    def unreadable(*args, **kwargs):
        calls.append("group")
        return "unconfirmed"

    def inspect(pid):
        assert pid == 48210
        calls.append("inspect")
        if case == "missing-leader":
            return None  # No proof the group left behind is empty.
        return SimpleNamespace(marker_readable=case == "readable", create_time=1010 if case == "windows-later" else 1000.1)

    def scan(*args, worker_fingerprint):
        assert worker_fingerprint == receipt.fingerprint
        calls.append("scan")
        return "unconfirmed" if case == "marker-unconfirmed" else "gone"

    monkeypatch.setattr(child_owner, "reap_orphaned_process_tree", unreadable)
    monkeypatch.setattr(child_owner, "inspect_process_identity", inspect)
    monkeypatch.setattr(child_owner, "reap_marked_processes", scan)
    child_owner.ConfiguredChildOwner(previous.root).sweep()
    assert calls == ["group", "inspect", "scan"]
    assert receipt.path.exists() == (case not in {"prior-boot", "windows-later"})


@pytest.mark.skipif(os.name == "nt", reason="POSIX isolated group identity")
@pytest.mark.asyncio
async def test_verified_group_reap_precedes_shifted_boot_clock(tmp_path, monkeypatch):
    previous = child_owner.ConfiguredChildOwner(tmp_path / "receipts")
    marker = new_process_identity_marker()
    receipt = previous.prepare(BACKEND, fingerprint_process_marker(marker))
    # Only the group signal reaches the unmarked child. Its parent waits for
    # it and reaps it, so a zombie cannot masquerade as a successful cleanup.
    script = """import signal, subprocess, sys
signal.signal(signal.SIGTERM, lambda *_: None)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env={})
print(child.pid, flush=True)
child.wait()
"""
    control = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
    leader = child = None
    try:
        leader = await asyncio.create_subprocess_exec(sys.executable, "-c", script, start_new_session=True,
            env={**os.environ, PROCESS_IDENTITY_ENV: marker}, stdout=asyncio.subprocess.PIPE)
        child = psutil.Process(int(await asyncio.wait_for(leader.stdout.readline(), 10)))
        assert os.getpgid(child.pid) == leader.pid and PROCESS_IDENTITY_ENV not in child.environ()
        identity = capture_spawned_process_identity(leader.pid, marker)
        assert identity is not None
        receipt.bind(identity)
        monkeypatch.setattr(child_owner, "psutil", SimpleNamespace(boot_time=lambda: identity.create_time + 3600, Error=psutil.Error))
        unlink = type(receipt.path).unlink
        def checked_unlink(path, *args, **kwargs):
            if path == receipt.path:
                assert not psutil.pid_exists(leader.pid) and not child.is_running()
                assert psutil.pid_exists(control.pid)
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(type(receipt.path), "unlink", checked_unlink)
            await asyncio.to_thread(child_owner.ConfiguredChildOwner(previous.root).sweep)
        assert not receipt.path.exists()
    finally:
        if child is not None:
            with suppress(psutil.NoSuchProcess):
                child.kill()
        if leader is not None:
            if leader.returncode is None:
                with suppress(ProcessLookupError):
                    leader.kill()
            await leader.wait()
        if control.returncode is None:
            control.terminate()
        await control.wait()


@pytest.mark.asyncio
async def test_recycled_pid_is_not_authority(tmp_path):
    owner = child_owner.ConfiguredChildOwner(tmp_path / "receipts")
    receipt = owner.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
    control = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
    try:
        # The old birth differs and the new occupant lacks the marker. A naive
        # numeric-PID recovery kills this real unrelated process on either OS.
        receipt.bind(child_owner.PersistedProcessIdentity(control.pid, psutil.Process(control.pid).create_time() - 10, receipt.fingerprint))
        await asyncio.to_thread(child_owner.ConfiguredChildOwner(owner.root).sweep)
        assert not receipt.path.exists() and psutil.pid_exists(control.pid)
    finally:
        if control.returncode is None:
            control.terminate()
        await control.wait()
