"""Local process acceptance for Harbor's outer cancel fence; no Docker/Harbor."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from scripts.terminal_bench.launch import run, stop


def test_late_start_is_fenced_and_untrusted_identity_not_signalled(tmp_path):
    root = tmp_path / "launch"
    root.mkdir()
    assert stop(root, "nonce", tmp_path / "execution.json", .1) == {"quiescent": True, "started": False}
    assert run(root, "nonce", ["must-not-start"]) == 125
    (root / "starting").touch()
    with pytest.raises(RuntimeError, match="identity_not_recorded"):
        stop(root, "nonce", tmp_path / "execution.json", .1)
    (root / "wrapper-process.json").write_text(json.dumps({"nonce": "other", "pid": os.getpid(), "created": 0}))
    with pytest.raises(RuntimeError, match="identity_mismatch"):
        stop(root, "nonce", tmp_path / "execution.json", .1)


@pytest.mark.reap_processes
def test_stop_joins_exact_wrapper_and_demands_inner_cleanup_receipt(tmp_path, monkeypatch):
    import psutil
    root = tmp_path / "launch"
    root.mkdir()
    receipt = tmp_path / "execution.json"
    ready = tmp_path / "ready"
    entered = tmp_path / "term-entered"
    code = """
import json, signal, sys, time
from pathlib import Path

def cleanup(*_):
    stamp = time.monotonic_ns()
    try:
        Path(sys.argv[3]).write_text(str(stamp))
    except OSError:
        pass  # Diagnostics must not prevent the cleanup being tested.
    Path(sys.argv[1]).write_text(json.dumps({'cleanup': {'owned_processes_stopped': True}}))
    sys.exit(0)

signal.signal(signal.SIGTERM, cleanup)
Path(sys.argv[2]).touch()
time.sleep(60)
"""
    process = subprocess.Popen([sys.executable, "-c", code, str(receipt), str(ready), str(entered)],
                                env={"PATH": os.defpath, "AVIBE_BENCHMARK_LAUNCH_ID": "nonce"}, start_new_session=True)
    try:
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists()
        wrapper = psutil.Process(process.pid)
        (root / "wrapper-process.json").write_text(json.dumps({
            "nonce": "nonce", "pid": process.pid, "created": wrapper.create_time(),
        }))
        pre_kill = "not reached"
        kill = psutil.Process.kill

        def record_then_kill(target):
            nonlocal pre_kill
            # After stop raises, SIGKILL may already have changed the status.
            stamp = time.monotonic_ns()
            try:
                current = psutil.Process(target.pid)
                pre_kill = f"{stamp} status={current.status()} same_identity={current == wrapper}"
            except psutil.Error as error:
                pre_kill = f"{stamp} unavailable={type(error).__name__}"
            return kill(target)

        with monkeypatch.context() as patch:
            patch.setattr(psutil.Process, "kill", record_then_kill)
            try:
                assert stop(root, "nonce", receipt, 2)["quiescent"] is True
            except RuntimeError as error:
                try:
                    handler_stamp = str(int(entered.read_text()))
                except (OSError, ValueError) as observation:
                    handler_stamp = f"not observed ({type(observation).__name__})"
                try:
                    published = json.loads(receipt.read_bytes()) == {"cleanup": {"owned_processes_stopped": True}}
                    receipt_state = "complete" if published else "unexpected contents"
                except (OSError, ValueError) as observation:
                    receipt_state = type(observation).__name__
                raise RuntimeError(
                    f"{error}; handler_entry_monotonic_ns={handler_stamp}; "
                    f"receipt_at_failure={receipt_state}; pre_kill_monotonic_ns={pre_kill}"
                ) from error
        process.wait(timeout=3)
        receipt.unlink()
        with pytest.raises(RuntimeError, match="receipt_missing"):
            stop(root, "nonce", receipt, .1)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
