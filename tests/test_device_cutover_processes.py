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
from tests.fixtures.device_handoff_entry import prior_install
from vibe import device_cutover_processes as inventory
from vibe import runtime


def test_unrecorded_process_of_aliased_home_remains_until_os_exit(tmp_path, monkeypatch):
    # Only inert Python children of this test, never a service, listener or host census.
    home = paths.get_vibe_remote_dir()
    home.mkdir(exist_ok=True, parents=True)
    alias = tmp_path / 'alias'
    via = tmp_path / 'instance-location'
    via.symlink_to(home, target_is_directory=True)
    alias.symlink_to(via, target_is_directory=True)
    pkg = prior_install(tmp_path)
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
        # A PID hint cannot turn a reused occupant into a stop target, or a
        # conflicting current home into proof that its predecessor is gone.
        pids = [os.getpid(), p.pid, q.pid, prior.pid, foreign.pid]
        monkeypatch.setattr(psutil, 'pids', lambda: pids.copy())
        paths.get_runtime_ui_pid_path().parent.mkdir(exist_ok=True, parents=True)
        paths.get_runtime_ui_pid_path().write_text(str(q.pid))
        runtime.write_status('starting', service_pid=foreign.pid, ui_pid=q.pid)
        q.stdin.close()
        q.wait(timeout=5)
        with pytest.raises(inventory.CoverageUnknown):
            inventory.discover(retained=set(), recorded=inventory.recorded_pids())
        live = inventory.discover(retained=set(), recorded={q.pid})
        assert {(item.pid, item.role) for item in live} == {(p.pid, 'ui'), (prior.pid, 'service')}
        # On *first* discovery after a retarget, today's different home cannot
        # rule out the live P. The outer argv/env spelling did not change.
        replacement = tmp_path/'replacement'
        replacement.symlink_to(other, target_is_directory=True)
        replacement.replace(via)
        assert alias.samefile(other)
        with pytest.raises(inventory.CoverageUnknown):
            inventory.discover(retained=set(), recorded=set())
        # Publication disappeared and the next enumeration omitted P. Still
        # wait for its exact retained execution, not merely its lock or port.
        pids.remove(p.pid)
        # Its entry can cease to be recognizable after the original witness.
        with monkeypatch.context() as m:
            m.setattr(psutil.Process, 'cmdline', lambda self: ['python', '-m', 'unrelated'])
            assert p.pid in {g.pid for g in inventory.discover(retained=live, recorded=set())}
        prior.stdin.close()
        prior.wait(timeout=5)
        assert {item.pid for item in inventory.discover(retained=live, recorded=set())} == {p.pid}
        p.stdin.close()
        p.wait(timeout=5)
        assert not inventory.discover(retained=live, recorded=set())


@pytest.mark.parametrize('suffix', ['.zip', '.pyz'])
def test_script_identity_precedes_archive_extension(tmp_path, monkeypatch, suffix):
    from types import SimpleNamespace

    pkg = prior_install(tmp_path/'prior')
    root = pkg.parent
    main = root/'main.py'
    main.write_text('pass\n')
    alias = root/('launcher'+suffix)
    alias.hardlink_to(main)
    assert alias.samefile(main)
    proc = SimpleNamespace(pid=os.getpid(), create_time=lambda: float('inf'), username=lambda: 'test-user',
                           status=lambda: psutil.STATUS_SLEEPING, cmdline=lambda: ['python', str(archive)])
    stable = runtime.process_start_token(os.getpid())
    assert stable
    assert inventory._role(proc, [str(main)]) == 'service'  # A direct script remains an entry.
    assert inventory._role(proc, ['python', str(alias)]) == 'service'
    # Outside a recognizable install the same multi-link inode is still not
    # a user zipapp by suffix; no positive match means no stop or cut.
    remote_alias = tmp_path/('outside'+suffix)
    remote_alias.hardlink_to(main)
    assert inventory._role(proc, ['python', str(remote_alias)]) == 'unknown'
    import zipfile
    archive = tmp_path/('tool'+suffix)
    with zipfile.ZipFile(archive, 'w') as output:
        output.writestr('__main__.py', 'pass\n')
    assert inventory._role(proc, ['python', str(archive)]) == 'different_script'
    monkeypatch.setattr(psutil, 'Process', lambda pid: proc)
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: stable)
    assert inventory._observe(proc.pid, set(), root.stat(), 'test-user') is None
    with pytest.raises(inventory.CoverageUnknown):
        inventory._observe(proc.pid, {proc.pid}, root.stat(), 'test-user')


@pytest.mark.parametrize('failure', ['cwd', 'replaced', 'unresolved-module', 'unresolved-ui'])
def test_plausible_live_execution_with_unproved_origin_never_becomes_a_stop_target(tmp_path, monkeypatch, failure):
    import time
    from types import SimpleNamespace

    home = paths.get_vibe_remote_dir()
    home.mkdir(parents=True, exist_ok=True)
    pkg = prior_install(tmp_path)
    file = pkg/'service_main.py'
    file.touch()
    monkeypatch.chdir(pkg)
    born = time.time()
    if failure == 'replaced':
        new = pkg/'new'
        new.write_text('# different program')
        new.replace(file)
        assert file.stat().st_ctime > born
    argv = ['python', 'service_main.py']
    if failure.startswith('unresolved-'):
        argv = (['python', '-Im', 'vibe.service_main'] if failure == 'unresolved-module' else
                ['python', '-Ic', 'from vibe.ui_server import run_ui_server; run_ui_server()'])
    def cwd():
        if failure == 'cwd':
            raise psutil.AccessDenied(os.getpid())
        return str(pkg)
    proc = SimpleNamespace(pid=os.getpid(), create_time=lambda: born, cmdline=lambda: argv, cwd=cwd,
                           status=lambda: psutil.STATUS_SLEEPING, environ=lambda: {'AVIBE_HOME': str(home)},
                           username=lambda: 'test-user')
    monkeypatch.setattr(psutil, 'Process', lambda _: proc)
    monkeypatch.setattr(runtime, 'process_start_token', lambda _: 'stable-birth')
    # Use an actual test-owned cwd/root, no host census. Even a published PID
    # cannot upgrade incomplete entry evidence into an affirmative stop role.
    with pytest.raises(inventory.CoverageUnknown):
        inventory._observe(proc.pid, {proc.pid}, home.stat(), 'test-user')


@pytest.mark.parametrize('shape', ['checkout', 'wheel', 'ui'])
def test_desktop_slot_swap_never_excludes_first_unrecorded_released_entry(tmp_path, monkeypatch, shape):
    # The released launcher actually passes [launcher.python, launcher.main],
    # or ui_server_argv(python,host,port). Only the entry implementations are
    # inert: no Desktop, service, UI, installer, signal or host census.
    home = paths.get_vibe_remote_dir()
    home.mkdir(parents=True, exist_ok=True)
    primary, staging = tmp_path/'primary', tmp_path/'staging'
    wait = 'import sys; print("live", flush=True); sys.stdin.readline()'
    for tree in (primary, staging):
        pkg = prior_install(tree)
        (pkg/'__init__.py').touch()
        (tree/'main.py').write_text(wait)
        (pkg/'service_main.py').write_text(wait)
        (pkg/'ui_server.py').write_text('def run_ui_server(*args):\n    '+wait+'\n')
    script = primary/('main.py' if shape == 'checkout' else 'vibe/service_main.py')
    argv = runtime.ui_server_argv(sys.executable, '127.0.0.1', 1) if shape == 'ui' else [sys.executable, str(script)]
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'SYSTEMROOT') if key in os.environ}
    env.update(AVIBE_HOME=str(home), PYTHONPATH=str(primary), PYTHONDONTWRITEBYTECODE='1')
    with subprocess.Popen(argv, cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'live'
            monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), child.pid])
            primary.rename(tmp_path/'displaced')
            for gap in (True, False):
                if not gap:
                    staging.rename(primary)
                try:
                    live = inventory.discover(retained=set(), recorded=set())
                except inventory.CoverageUnknown:
                    pass  # A fresh attempt must defer rather than discard it.
                else:
                    assert {(g.pid, g.role) for g in live} == {(child.pid, 'ui' if shape == 'ui' else 'service')}
                assert child.poll() is None
        finally:
            child.stdin.close()
            child.wait(timeout=5)


def test_neutral_interpreter_alias_runs_checkout_entry(tmp_path, monkeypatch):
    import shutil

    home = paths.get_vibe_remote_dir()
    home.mkdir(parents=True, exist_ok=True)
    # Hard-link only the private copy; never change the installed executable's inode.
    original = tmp_path/('python'+Path(sys.executable).suffix)
    shutil.copy2(Path(sys.executable).resolve(), original)
    neutral = original.with_name('engine'+original.suffix)
    neutral.hardlink_to(original)
    assert neutral.samefile(original)
    pkg = prior_install(tmp_path/'checkout')
    script = pkg.parent/'main.py'
    script.write_text('import sys; print("live", flush=True); sys.stdin.readline()')
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'SYSTEMROOT') if key in os.environ}
    env.update(AVIBE_HOME=str(home), PYTHONHOME=sys.base_prefix)
    with subprocess.Popen([str(neutral), str(script)], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'live'
            monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), child.pid])
            assert {(g.pid, g.role) for g in inventory.discover(retained=set(), recorded=set())} == {(child.pid, 'service')}
        finally:
            child.stdin.close()
            child.wait(timeout=5)


def test_inaccessible_argv_is_unknown_without_a_name_exemption(monkeypatch, tmp_path):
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

        def exe(self):
            return '/test-owned/bin/unrelated-helper'

        def environ(self):
            raise psutil.AccessDenied(self.pid)

        def status(self):
            return psutil.STATUS_SLEEPING

    monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), 37])
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: Process())
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: 'this-boot:1')
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded=set())
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded={37})
    monkeypatch.setattr(Process, 'cmdline', lambda self: [])
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded=set())
    # It is not our inaccessible process when independently known to be another UID.
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: Process() if pid is None else Foreign())
    class Foreign(Process):
        def username(self):
            return 'other-user'
    assert not inventory.discover(retained=set(), recorded={37})
