"""Current-page admission: model install layout; use a real birth, publisher and storage move."""
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from config import paths
from tests.fake_pid_helpers import fake_pid
from tests.fixtures.device_handoff_entry import fixture_birth
from tests.fixtures.device_test_helpers import reap_child
from tests.test_device_storage_situation_04_interrupted_move import _init_precut_home
from tests.test_device_storage_situation_05_moved_home_bad_device_side import (
    _cold_start,
    _cold_start_until_ready,
    _phase_record,
)
from vibe import device_cutover_handoff as handoff, device_cutover_processes as inventory, runtime


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['base-posix', 'base-win', 'desktop-mac', 'desktop-win'])
def test_current_installed_page_permits_first_move(tmp_path, monkeypatch, released_device_data, layout):
    cfg, registry, _ = _init_precut_home(tmp_path, monkeypatch, released_device_data)
    prefix = tmp_path / ('slot/python' if layout.startswith('desktop') else 'base')
    windows = layout.endswith('win')
    binary = prefix / ('python.exe' if windows else 'bin/python3')
    binary.parent.mkdir(parents=True)
    binary.touch()
    pkg = prefix / ('Lib/site-packages/vibe' if windows else 'lib/python3.12/site-packages/vibe')
    pkg.mkdir(parents=True)
    assert not (prefix/'pyvenv.cfg').exists()
    root = Path(handoff.__file__).resolve().parents[1]
    code = ('import sys;sys.path.insert(0,sys.argv[1]);from vibe.device_cutover_handoff import publish_page_entry;'
            'publish_page_entry();print("published",flush=True);sys.stdin.readline()')
    env = {k: os.environ[k] for k in ('PATH','SYSTEMROOT','TMPDIR','AVIBE_HOME') if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    with subprocess.Popen([sys.executable,'-IB','-c',code,str(root)],cwd=pkg,env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'published'
            observed = psutil.Process(child.pid)
            birth = runtime.process_start_token(child.pid)
            assert handoff._current_page(inventory.Generation(child.pid,birth,'ui'))
            argv = runtime.ui_server_argv(str(binary),'127.0.0.1',5123)
            # Only launcher/OS observations are modeled; the real child published its own live birth.
            proc = SimpleNamespace(pid=child.pid,cmdline=lambda:argv,cwd=lambda:str(pkg),environ=lambda:env,
                                   create_time=observed.create_time,status=observed.status,username=observed.username,
                                   uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()))
            assert inventory._role(proc,argv,image=(binary,binary.name)) == 'unknown'
            process = psutil.Process
            reached = []
            def observe(pid=None):
                if pid == child.pid:
                    reached.append(pid)
                    return proc
                return process(pid)
            monkeypatch.setattr(psutil,'Process',observe)
            monkeypatch.setattr(psutil,'pids',lambda:[os.getpid(),child.pid])
            # Keep birth observation native and independent of the modeled image/cwd.
            token = runtime.process_start_token
            monkeypatch.setattr(runtime,'process_start_token',lambda pid: birth if pid==child.pid and child.poll() is None else token(pid))
            prep, _ = _cold_start_until_ready(cfg, label=f'page_admission[{layout}]', reg=registry)
            assert reached and prep.device_storage.state == 'ready' and _phase_record(registry)['phase'] == 'paired'
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            reap_child(child)


@pytest.mark.parametrize('changed', ['birth','build','home','capability'])
def test_stale_or_incompatible_publication_cannot_vouch_for_page(tmp_path,monkeypatch,changed):
    monkeypatch.setenv('AVIBE_HOME',str(tmp_path/'instance'))
    paths.ensure_data_dirs()
    pid=os.getpid()
    birth=runtime.process_start_token(pid)
    page=inventory.Generation(pid,birth,'ui')
    handoff.publish_page_entry()
    assert handoff._current_page(page)
    path=paths.get_runtime_dir()/'device-page.json'
    record=runtime.read_json(path)
    record[changed]={'birth':'1.0','build':['other',{}],'home':[0,0],'capability':'other'}[changed]
    runtime.write_json(path,record)
    assert not handoff._current_page(page)


@pytest.mark.parametrize('publishes',[False,True])
def test_publication_race_uses_remaining_budget(monkeypatch,publishes):
    page=inventory.Generation(fake_pid(),'1234.5','ui')
    start=time.monotonic(); deadline=start+.35
    # Published after the ordinary predecessor drain's half-budget has already elapsed.
    monkeypatch.setattr(handoff,'_current_page',lambda g: publishes and g==page and time.monotonic()>=start+.22)
    monkeypatch.setattr(inventory.Generation,'exited',lambda g:False)
    def scan(*,current_page,**kw):
        if current_page(page):
            return set()
        raise inventory.PagePublicationPending(page)
    monkeypatch.setattr(inventory,'discover',scan)
    assert handoff._drained((),deadline) is publishes
    assert time.monotonic() >= (start+.22 if publishes else deadline)


@pytest.mark.parametrize('publishes', [False, True])
def test_denied_listener_gets_exit_settle_not_the_publication_window(monkeypatch, publishes):
    page = inventory.Generation(fake_pid(), '1234.5', 'ui')
    clock = [0.0]
    attempts = []
    def denied(**_):
        attempts.append(clock[0])
        raise psutil.AccessDenied(page.pid)

    proc = SimpleNamespace(status=lambda: psutil.STATUS_RUNNING, net_connections=denied)
    monkeypatch.setattr(psutil, 'Process', lambda _: proc)
    monkeypatch.setattr(runtime, 'process_start_token', lambda _: page.start)
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda dt: clock.__setitem__(0, clock[0] + dt)))
    monkeypatch.setattr(handoff, '_current_page', lambda g: bool(publishes and attempts))
    monkeypatch.setattr(inventory, 'recorded_pids', set)
    monkeypatch.setattr(inventory, 'discover', lambda **_: set() if handoff._current_page(page) else {page})
    assert handoff._drained((), 10.) is publishes
    if publishes:
        assert len(attempts) == 1 and clock[0] < handoff._EXIT_SETTLE
    else:
        assert len(attempts) > 1 and clock[0] == handoff._EXIT_SETTLE


@pytest.mark.no_sqlite_template
def test_never_published_page_returns_quiet_with_time_to_spare(tmp_path, monkeypatch, released_device_data):
    cfg, registry, private = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=False)
    page = inventory.Generation(os.getpid(), runtime.process_start_token(os.getpid()), 'ui')
    scans = []

    def pending(**_):
        scans.append(page)
        raise inventory.PagePublicationPending(page)

    monkeypatch.setattr(inventory, 'discover', pending)
    try:
        prep, timing = _cold_start(cfg, label='page_admission[never-published]', record=False)
        assert scans
        timing.assert_within_budget(context='page_admission[never-published]')
        assert prep.device_storage.state == 'waiting' and prep.device_storage.quiet
        assert _phase_record(registry)['phase'] == 'uninspected'
        assert not private.exists()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('placement', ['bare-shadow', 'other-home', 'this-home', 'unreadable'])
def test_unrecorded_page_home_evidence(tmp_path, monkeypatch, released_device_data, placement):
    """A readable shadow is not a predecessor. A failed home read is not a negative."""
    cfg, registry, _ = _init_precut_home(tmp_path, monkeypatch, released_device_data)
    other = tmp_path / 'other-program'
    pkg = other / 'vibe'
    pkg.mkdir(parents=True)
    (pkg / '__init__.py').touch()
    (pkg / 'ui_server.py').write_text(
        'def run_ui_server(*args):\n import sys\n print("unrelated", flush=True)\n sys.stdin.readline()\n'
    )
    env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
    env.update(HOME=str(other), USERPROFILE=str(other))
    if placement != 'bare-shadow':
        env['AVIBE_HOME'] = str(other if placement == 'other-home' else paths.get_vibe_remote_dir())
    argv = runtime.ui_server_argv(sys.executable, '127.0.0.1', 5123)
    with subprocess.Popen(argv, cwd=other, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'unrelated'
            assert child.pid not in inventory.recorded_pids()
            monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), child.pid])
            if placement == 'other-home':
                # Model an established install without sleeping for filesystem timestamp granularity.
                real_birth, staged_birth = psutil.Process.create_time, fixture_birth()
                monkeypatch.setattr(psutil.Process, 'create_time', lambda p: staged_birth if p.pid == child.pid else real_birth(p))
                assert inventory._same_home(psutil.Process(child.pid), paths.get_vibe_remote_dir().stat()) is False
            denied_reads = []
            if placement == 'unreadable':
                environ = psutil.Process.environ
                def read_environ(proc):
                    if proc.pid == child.pid:
                        denied_reads.append(time.monotonic())
                        raise psutil.AccessDenied(proc.pid)
                    return environ(proc)
                monkeypatch.setattr(psutil.Process, 'environ', read_environ)
            prep, timing = _cold_start(cfg, label=f'page_admission[{placement}]')
            timing.assert_within_budget()
            blocked = placement in ('this-home', 'unreadable')
            assert prep.device_storage.state == ('waiting' if blocked else 'ready')
            assert _phase_record(registry)['phase'] == ('uninspected' if blocked else 'paired')
            if placement == 'unreadable':
                assert len(denied_reads) > 2
                assert handoff._EXIT_SETTLE <= time.monotonic() - denied_reads[0] < 2 * handoff._EXIT_SETTLE
            assert child.poll() is None
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            reap_child(child)
