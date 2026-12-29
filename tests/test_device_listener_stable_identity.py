"""A managed listener's identity is its start token, never a wall-clock creation time.

Real child processes hold the real lease through the production lifecycle helpers.
Assertions are positive identity or defensive refusals of records that do not prove
the same process; nothing here exercises a way around a check.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import psutil
import pytest

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="Managed listeners are POSIX lease holders"),
    pytest.mark.reap_processes,
]

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "packaging" / "avibe-device"

# A child that holds the lease and publishes readiness through the production helpers.
_HOLDER = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from avibe_device import lifecycle, v2_server
root = Path(sys.argv[1])
fd = lifecycle.claim(SimpleNamespace(root=root))
owner = lifecycle.register(fd)
if sys.argv[2] == "legacy":
    # The shape a released listener wrote: no start token anywhere.
    owner = {key: owner[key] for key in ("pid", "created", "nonce")}
    import os
    os.ftruncate(fd, 0); os.lseek(fd, 0, 0); os.write(fd, json.dumps(owner).encode()); os.fsync(fd)
v2_server._write_listener(root, "127.0.0.1", 9999, owner)
print("ready", flush=True)
sys.stdin.readline()
"""


@pytest.fixture
def root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="avst-", dir="/tmp") as directory:
        monkeypatch.setenv("AVIBE_HOME", directory)
        monkeypatch.syspath_prepend(str(PLUGIN))
        state = Path(directory).resolve() / "voicebox"
        state.mkdir(mode=0o700)
        yield state


@pytest.fixture
def holder(root):
    children = []

    def start(shape: str = "current") -> subprocess.Popen:
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(PLUGIN), os.environ.get("PYTHONPATH", "")])}
        child = subprocess.Popen([sys.executable, "-c", _HOLDER, str(root), shape], cwd=REPO, env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        children.append(child)
        line = child.stdout.readline().strip()
        assert line == "ready", child.stderr.read()[-2000:]
        return child

    yield start
    for child in children:
        if child.poll() is None:
            child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=10)


@pytest.fixture
def clock_corrected(monkeypatch):
    """The system moved its boot time by one second after the lease was written."""
    original = psutil.Process.create_time

    def shifted(self, *args, **kwargs):
        return original(self, *args, **kwargs) + 1.0

    def apply():
        monkeypatch.setattr(psutil.Process, "create_time", shifted)

    return apply


def _owner(root: Path) -> dict:
    return json.loads((root / "serve.lock").read_text())


def _rewrite(path: Path, **changes) -> None:
    record = json.loads(path.read_text())
    for key, value in changes.items():
        if value is ...:
            record.pop(key, None)
        else:
            record[key] = value
    path.write_text(json.dumps(record))


# -- The current lease format ---------------------------------------------------------------

def test_the_lease_names_the_holder_by_its_start_token_and_keeps_released_fields(root, holder):
    from vibe.runtime import process_start_token

    child = holder()
    owner = _owner(root)
    assert owner["pid"] == child.pid and owner["start_token"] == process_start_token(child.pid)
    assert isinstance(owner["created"], float) and isinstance(owner["nonce"], str)  # Released readers keep working.
    record = json.loads((root / "listener.json").read_text())
    assert record["start_token"] == owner["start_token"] and record["created"] == owner["created"]


def test_a_live_ready_lease_is_verified(root, holder):
    from avibe_device.v2_server import listener, verified_listener

    child = holder()
    owner = verified_listener(root)
    assert owner is not None and owner["pid"] == child.pid and owner["start_token"] == _owner(root)["start_token"]
    assert listener(root) == {"host": "127.0.0.1", "port": 9999}


def test_a_clock_correction_keeps_a_healthy_listener_verified(root, holder, clock_corrected):
    from avibe_device import v2_server
    from vibe.runtime import process_start_token

    child = holder()
    token = process_start_token(child.pid)
    clock_corrected()
    assert psutil.Process(child.pid).create_time() != _owner(root)["created"]  # The wall clock moved...
    assert process_start_token(child.pid) == token                            # ...the identity did not.
    assert v2_server.verified_listener(root)["pid"] == child.pid
    assert v2_server.listener(root) == {"host": "127.0.0.1", "port": 9999}
    assert v2_server._alive(_owner(root)) is True


@pytest.mark.parametrize("change", [
    {"start_token": "0" * 8},       # Names some other execution.
    {"start_token": ""},
    {"start_token": 12345},
    {"start_token": None},
])
def test_a_lease_whose_token_is_not_the_holders_is_not_verified(root, holder, change):
    from avibe_device.v2_server import verified_listener

    holder()
    _rewrite(root / "serve.lock", **change)
    _rewrite(root / "listener.json", **change)
    assert verified_listener(root) is None


@pytest.mark.parametrize("side", ["serve.lock", "listener.json"])
def test_mixed_old_and_new_records_are_not_verified(root, holder, side):
    from avibe_device.v2_server import verified_listener

    holder()
    _rewrite(root / side, start_token=...)
    assert verified_listener(root) is None


def test_an_unreadable_token_fails_closed_everywhere(root, holder, monkeypatch):
    """A record with the field is never judged by its wall-clock time, also for display."""
    from avibe_device import lifecycle, v2_server

    holder()
    monkeypatch.setattr(lifecycle, "start_token", lambda _pid: None)
    assert v2_server.verified_listener(root) is None
    assert v2_server.listener(root) is None
    assert v2_server._alive(_owner(root)) is False


def test_an_exited_or_unleased_holder_is_not_verified(root, holder):
    from avibe_device.v2_server import verified_listener

    child = holder()
    child.stdin.close()
    child.wait(timeout=10)
    # Both records still name it; its lease and its process are gone.
    assert verified_listener(root) is None


# -- Released (legacy) leases: conservative evidence only -----------------------------------

def test_managed_verification_never_accepts_a_legacy_lease(root, holder):
    from avibe_device.v2_server import verified_listener

    holder("legacy")
    assert "start_token" not in _owner(root)
    assert verified_listener(root) is None


def test_cooperative_replacement_accepts_a_legacy_lease_only_by_exact_creation_time(root, holder):
    from avibe_device.v2_server import listener, verified_listener

    child = holder("legacy")
    owner = verified_listener(root, allow_legacy=True)
    assert owner is not None and owner["pid"] == child.pid and "start_token" not in owner
    assert listener(root) == {"host": "127.0.0.1", "port": 9999}  # Released readers unchanged.


def test_a_clock_correction_never_loosens_legacy_takeover_evidence(root, holder, clock_corrected):
    from avibe_device.v2_server import verified_listener

    holder("legacy")
    clock_corrected()
    assert verified_listener(root, allow_legacy=True) is None


def test_the_legacy_entry_still_judges_a_current_lease_by_its_token(root, holder, clock_corrected):
    from avibe_device.v2_server import verified_listener

    child = holder()
    clock_corrected()
    assert verified_listener(root, allow_legacy=True)["pid"] == child.pid
    _rewrite(root / "serve.lock", start_token="0" * 8)
    _rewrite(root / "listener.json", start_token="0" * 8)
    assert verified_listener(root, allow_legacy=True) is None


# -- Signalling a recorded holder -----------------------------------------------------------

def test_stop_escalation_follows_the_token_across_a_clock_correction(root, holder, clock_corrected):
    from types import SimpleNamespace

    from avibe_device import lifecycle

    child = holder()
    owner = _owner(root)
    clock_corrected()
    lifecycle._terminate(SimpleNamespace(root=root), owner)
    assert child.wait(timeout=10) is not None


def test_stop_escalation_never_signals_a_process_with_another_token(root, holder):
    from types import SimpleNamespace

    from avibe_device import lifecycle

    child = holder()
    owner = {**_owner(root), "start_token": "0" * 8}
    with pytest.raises(ValueError, match="listener_identity_changed"):
        lifecycle._terminate(SimpleNamespace(root=root), owner)
    assert child.poll() is None


# -- Controller registration (core/device_listener.py, integrated by the lifecycle owner) -----

def _launch(root: Path, child: subprocess.Popen, **changes):
    from core.device_listener import ManagedLaunch

    owner = _owner(root)
    values = {"model": "m5stack-cores3", "root": root, "pid": child.pid,
              "start_token": owner.get("start_token"), "lease_nonce": owner["nonce"], "launch_id": "test"}
    return ManagedLaunch(**{**values, **changes})


def test_a_registered_child_stays_live_across_a_clock_correction(root, holder, clock_corrected):
    from core.device_listener import ManagedListeners

    child = holder()
    launch = _launch(root, child)
    assert ManagedListeners._live(launch, child) is True
    clock_corrected()
    assert ManagedListeners._live(launch, child) is True


def test_registration_identity_must_match_token_and_lease(root, holder):
    from core.device_listener import ManagedListeners

    child = holder()
    assert ManagedListeners._live(_launch(root, child, start_token="0" * 8), child) is False
    assert ManagedListeners._live(_launch(root, child, lease_nonce="other"), child) is False


def test_a_legacy_lease_is_never_a_live_managed_child(root, holder):
    from core.device_listener import ManagedListeners

    child = holder("legacy")
    assert ManagedListeners._live(_launch(root, child, start_token="unused"), child) is False
