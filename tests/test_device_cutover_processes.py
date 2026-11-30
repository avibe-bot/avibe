"""The handoff reconciles OS generations, not a current process record."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys

import psutil
import pytest

from config import paths
from vibe import device_cutover_processes as inventory
from vibe import runtime


def test_unrecorded_process_of_aliased_home_remains_until_os_exit(tmp_path, monkeypatch):
    # Only inert Python children of this test, never a service, listener or host census.
    home = paths.get_vibe_remote_dir()
    home.mkdir(exist_ok=True, parents=True)
    alias = tmp_path / 'alias'
    alias.symlink_to(home, target_is_directory=True)
    pkg = tmp_path / 'vibe'
    pkg.mkdir()
    (pkg / '__init__.py').touch()
    wait = 'import sys; print("ready", flush=True); sys.stdin.readline()'
    (pkg / 'ui_server.py').write_text('def run_ui_server(*args):\n    ' + wait + '\n')
    service = pkg / 'service_main.py'
    service.write_text(wait)
    other = tmp_path / 'elsewhere'
    other.mkdir()
    with ExitStack() as stack:
        def child(args, directory):
            env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT') if key in os.environ}
            proc = stack.enter_context(subprocess.Popen(
                [sys.executable, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                cwd=tmp_path, env={**env, 'HOME': str(tmp_path), 'AVIBE_HOME': str(directory)}, text=True,
            ))
            stack.callback(proc.stdin.close)
            assert proc.stdout.readline().strip() == 'ready'
            return proc

        p = child(['-c', '\nfrom vibe.ui_server import run_ui_server\nrun_ui_server()'], alias)
        q = child(runtime.ui_server_argv(sys.executable, '127.0.0.1', 1)[1:], home)
        prior = child([str(service)], home)
        foreign = child([str(service)], other)
        # A PID reused before discovery is a fresh observation. Its record does
        # not give our home a claim on the other home's live service.
        pids = [os.getpid(), p.pid, q.pid, prior.pid, foreign.pid]
        monkeypatch.setattr(psutil, 'pids', lambda: pids.copy())
        paths.get_runtime_ui_pid_path().parent.mkdir(exist_ok=True, parents=True)
        paths.get_runtime_ui_pid_path().write_text(str(q.pid))
        runtime.write_status('starting', service_pid=foreign.pid, ui_pid=q.pid)
        q.stdin.close()
        q.wait(timeout=5)
        live = inventory.discover(retained=set(), recorded=inventory.recorded_pids())
        assert {(item.pid, item.role) for item in live} == {(p.pid, 'ui'), (prior.pid, 'service')}
        # Publication disappeared and the next enumeration omitted P. Still
        # wait for its exact retained execution, not merely its lock or port.
        pids.remove(p.pid)
        prior.stdin.close()
        prior.wait(timeout=5)
        assert {item.pid for item in inventory.discover(retained=live, recorded=set())} == {p.pid}
        p.stdin.close()
        p.wait(timeout=5)
        assert not inventory.discover(retained=live, recorded=set())


def test_only_plausible_unresolvable_process_blocks(monkeypatch, tmp_path):
    home = paths.get_vibe_remote_dir()
    home.mkdir(exist_ok=True, parents=True)
    user = psutil.Process().username()
    class Process:
        pid = 37

        def username(self):
            return user

        def cmdline(self):
            raise psutil.AccessDenied(self.pid)

        def name(self):
            return 'unrelated-helper'

        def environ(self):
            raise psutil.AccessDenied(self.pid)

        def status(self):
            return psutil.STATUS_SLEEPING

    monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), 37])
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: Process())
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: 'this-boot:1')
    assert not inventory.discover(retained=set(), recorded=set())
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded={37})
    monkeypatch.setattr(Process, 'name', lambda self: 'python3')
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded=set())
    # It is not our inaccessible process when independently known to be another UID.
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: Process() if pid is None else Foreign())
    class Foreign(Process):
        def username(self):
            return 'other-user'
    assert not inventory.discover(retained=set(), recorded={37})
