"""The handoff reconciles OS generations, not a current process record."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from config import paths
from tests.fake_pid_helpers import fake_pid
from tests.fixtures.device_handoff_entry import after_fixture_birth, fixture_birth, prior_install, settle_launch_files
from tests.fixtures.device_test_helpers import reap_child
from vibe import device_cutover_processes as inventory
from vibe import runtime


@pytest.mark.parametrize('case,accepted', [('builder', True), ('docker', True), ('dual', True), ('missing-companion-listener', False),
                                          ('wrong-address', False), ('wrong-port', False), ('not-listening', False),
                                          ('extra-statement', False), ('trailing-arg', False), ('wrapper', False), ('unreadable', False)])
def test_numeric_ui_witness_requires_the_complete_launch_and_its_endpoints(case, accepted):
    import socket

    host = '127.0.0.2' if case in ('dual', 'missing-companion-listener') else '127.0.0.1'
    port = 40123
    argv = runtime.ui_server_argv(sys.executable, host, port)
    if case == 'docker':
        host = '0.0.0.0'
        argv = [sys.executable, '-c', f"\nfrom vibe.ui_server import run_ui_server\nrun_ui_server('0.0.0.0', {port})\n"]
    if case == 'extra-statement':
        argv[2] += '; pass'
    elif case == 'trailing-arg':
        argv.append('app-argument')
    elif case == 'wrapper':
        argv.insert(1, 'editor.py')
    def endpoint(host, port):
        return SimpleNamespace(family=socket.AF_INET, type=socket.SOCK_STREAM, laddr=SimpleNamespace(ip=host, port=port),
                               status=psutil.CONN_ESTABLISHED if case == 'not-listening' else psutil.CONN_LISTEN)
    def connections(*, kind):
        assert kind == 'tcp'
        if case == 'unreadable':
            raise psutil.AccessDenied()
        return [endpoint('127.0.0.3' if case == 'wrong-address' else host, port + (case == 'wrong-port')),
                *([endpoint('127.0.0.1', port)] if case == 'dual' else [])]
    proc = SimpleNamespace(pid=os.getpid(), net_connections=connections)
    assert inventory.owns_released_ui_endpoint(proc, argv) is accepted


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
    settle_launch_files()
    with ExitStack() as stack:
        def child(args, directory):
            env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT') if key in os.environ}
            proc = stack.enter_context(subprocess.Popen(
                [sys.executable, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                cwd=tmp_path, env={**env, 'HOME': str(tmp_path), 'AVIBE_HOME': str(directory)}, text=True,
            ))
            stack.callback(reap_child, proc)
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
def test_renamed_entry_without_a_released_token_is_outside_first_discovery(tmp_path, suffix):

    pkg = prior_install(tmp_path/'prior')
    root = pkg.parent
    main = root/'main.py'
    main.write_text('pass\n')
    alias = root/('launcher'+suffix)
    alias.hardlink_to(main)
    assert alias.samefile(main)
    proc = SimpleNamespace(pid=os.getpid(), create_time=fixture_birth)
    assert inventory._role(proc, [str(main)]) == 'service'
    assert inventory._role(proc, ['python', str(alias)]) is None  # L7, even at the same inode.
    visible = tmp_path/'main.py'
    visible.hardlink_to(main)
    assert inventory._role(proc, ['python', str(visible)]) == 'unknown'  # Outside recognizable layout.


@pytest.mark.parametrize('failure', ['cwd', 'replaced', 'unresolved-module', 'unresolved-ui'])
def test_plausible_live_execution_with_unproved_origin_never_becomes_a_stop_target(tmp_path, monkeypatch, failure):
    home = paths.get_vibe_remote_dir()
    home.mkdir(parents=True, exist_ok=True)
    pkg = prior_install(tmp_path)
    file = pkg/'service_main.py'
    file.touch()
    monkeypatch.chdir(pkg)
    born = fixture_birth()
    if failure == 'replaced':
        after_fixture_birth(born)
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
                           username=lambda: 'test-user', uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()))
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
            reap_child(child)


def test_neutral_interpreter_alias_runs_checkout_entry(tmp_path, monkeypatch):
    home = paths.get_vibe_remote_dir()
    home.mkdir(parents=True, exist_ok=True)
    base = Path(sys._base_executable).resolve(strict=True)
    neutral = tmp_path / ('engine.exe' if os.name == 'nt' else 'engine')
    if os.name == 'nt':
        # CreateProcess can supply argv[0] separately, keeping DLL lookup at the base interpreter.
        executable = base
    else:
        # Keep the original image and its loader-relative libraries in place.
        neutral.symlink_to(base)
        executable = neutral
    pkg = prior_install(tmp_path/'checkout')
    script = pkg.parent/'main.py'
    script.write_text('import sys; print("live", flush=True); sys.stdin.readline()')
    env = {key: os.environ[key] for key in (
        'SYSTEMROOT', 'HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME',
        'XDG_STATE_HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR',
    ) if key in os.environ}
    env.update(AVIBE_HOME=str(home), USERPROFILE=env['HOME'])
    settle_launch_files()
    with subprocess.Popen(
        [str(neutral), '-ISB', str(script)], executable=executable, cwd=pkg.parent, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as child:
        try:
            assert child.stdout.readline().strip() == 'live'
            monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), child.pid])
            # A framework launcher can report its final Python image instead of the launch alias.
            assert {(g.pid, g.role) for g in inventory.discover(retained=set(), recorded=set())} == {(child.pid, 'service')}
        finally:
            reap_child(child)


@pytest.mark.parametrize('matching', [True, False], ids=['configured-base', 'unrelated-base'])
def test_windows_redirector_ui_uses_only_its_configured_base(tmp_path, monkeypatch, matching):
    prefix = tmp_path / 'tool'
    binary = prefix / 'Scripts' / 'python.exe'
    binary.parent.mkdir(parents=True)
    binary.touch()
    base = tmp_path / 'Python 基础' / 'python.exe'
    base.parent.mkdir()
    base.touch()
    (prefix / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    other = tmp_path / 'other' / 'python.exe'
    other.parent.mkdir()
    other.touch()
    pkg = prior_install(prefix / 'Lib' / 'site-packages')
    (pkg / '__init__.py').touch()
    (pkg / 'ui_server.py').touch()
    image = base if matching else other
    proc = SimpleNamespace(pid=fake_pid(), _proc=SimpleNamespace(exe=lambda: str(image)), environ=lambda: {},
                           cwd=lambda: str(pkg), create_time=fixture_birth)
    monkeypatch.setattr(inventory, 'sys', SimpleNamespace(platform='win32'))
    if os.name != 'nt':
        # Stand in only for the Win32 attribute-handle ABI on portable hosts.
        from core.agent_core.tools import windows_files
        monkeypatch.setattr(windows_files, 'open_attributes', lambda path: os.open(path, os.O_RDONLY))
        monkeypatch.setattr(windows_files, 'change_time_ns', lambda fd: os.fstat(fd).st_ctime_ns)
    monkeypatch.setattr(inventory, 'os', SimpleNamespace(**{**vars(os), 'name': 'nt'}))
    argv = runtime.ui_server_argv(str(binary), '127.0.0.1', 5123)
    assert not binary.samefile(image)
    assert inventory._role(proc, argv, image=inventory._native_image(proc)) == ('ui' if matching else 'unknown')


def test_clustered_isolated_module_resolves_in_observed_install(tmp_path, monkeypatch):
    prefix = tmp_path/'private-runtime'
    binary = prefix/('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    binary.parent.mkdir(parents=True)
    binary.symlink_to(sys.executable)
    (prefix/'pyvenv.cfg').touch()
    site = prefix/('Lib/site-packages' if os.name == 'nt' else 'lib/python3.12/site-packages')
    pkg = prior_install(site)
    (pkg/'__init__.py').touch()
    (pkg/'service_main.py').touch()
    proc = SimpleNamespace(pid=os.getpid(), _proc=SimpleNamespace(exe=lambda: sys.executable), environ=lambda: {},
                           cwd=lambda: pytest.fail('isolated module used cwd'), create_time=fixture_birth)
    assert inventory._role(proc, [str(binary), '-Im', 'vibe.service_main'], image=inventory._native_image(proc)) == 'service'


@pytest.mark.parametrize('name,entry,identity', [
    ('editor', 'service', 'unknown'), ('editor', 'ui', 'unknown'), ('python-editor', 'service', 'unknown'),
    (None, 'service', 'unknown'), ('', 'ui', 'unknown'), ('python3.12', 'service', 'name'), ('PyPy3', 'ui', 'name'),
    pytest.param('engine', 'service', 'unknown', id='unrelated-neutral-image'),
    pytest.param('engine', 'service', 'same-file', id='known-neutral-image'),
])
def test_role_needs_native_interpreter_evidence(tmp_path, monkeypatch, name, entry, identity):
    # Synthetic observations only. Neither an editor nor a page server is run or signalled.
    pid = os.getpid()
    home = tmp_path/paths.AVIBE_HOME_DIRNAME
    home.mkdir()
    pkg = prior_install(tmp_path/'checkout')
    (pkg/'__init__.py').touch()
    (pkg/'ui_server.py').touch()
    script = pkg.parent/'main.py'
    script.touch()
    monkeypatch.chdir(pkg.parent)
    args = [str(script)] if entry == 'service' else ['-c', 'from vibe.ui_server import run_ui_server; run_ui_server()']
    image = tmp_path/(name or 'unknown-image')
    argv0 = sys.executable
    if identity != 'same-file':
        image.touch()
    if name == 'engine':
        # Identical neutral spelling in both cases. Only the file identity differs.
        argv0 = str(image)
        known = tmp_path / 'python'
        known.touch()
        monkeypatch.setattr(sys, '_base_executable', str(known))
        if identity == 'same-file':
            image.hardlink_to(known)
    def native():
        if name is None:
            raise psutil.AccessDenied(pid)
        return str(image) if name else ''
    proc = SimpleNamespace(pid=pid, _proc=SimpleNamespace(exe=native),
                           exe=lambda: pytest.fail('public exe can guess from argv[0]'),
                           cmdline=lambda: [argv0, *args], environ=lambda: {'HOME': str(tmp_path),
                           'USERPROFILE': str(tmp_path)}, cwd=lambda: str(pkg.parent), create_time=fixture_birth,
                           uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()), username=lambda: 'user',
                           status=lambda: psutil.STATUS_SLEEPING)
    if sys.platform.startswith('linux'):
        # Model the live exe object independently from the name the native lookup returned.
        stat_path = Path.stat
        obj = Path('/proc')/str(pid)/'exe'
        monkeypatch.setattr(Path, 'stat', lambda p, *a, **kw: stat_path(image if p == obj else p, *a, **kw))
    monkeypatch.setattr(psutil, 'Process', lambda _: proc)
    monkeypatch.setattr(runtime, 'process_start_token', lambda _: '1234.5')
    if identity != 'unknown':
        g = inventory._observe(pid, {pid}, home.stat(), 'user')
        assert (g.pid, g.role, g.start) == (pid, entry, '1234.5')
    else:
        with pytest.raises(inventory.CoverageUnknown) as refused:
            inventory._observe(pid, {pid}, home.stat(), 'user')
        label = 'process main.py' if entry == 'service' else 'process page server'
        assert refused.value.blocker == inventory.Blocker(pid, '1234.5', label, 'identity_unverified')


def test_inaccessible_argv_is_unknown_without_a_name_exemption(monkeypatch, tmp_path):
    home = paths.get_vibe_remote_dir()
    home.mkdir(exist_ok=True, parents=True)
    user = psutil.Process().username()
    target_pid = fake_pid()
    class Process:
        pid = target_pid

        def username(self):
            return user

        def uids(self):
            return SimpleNamespace(real=os.getuid(), effective=os.getuid())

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

    monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid(), target_pid])
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: Process())
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: '1234.5')
    with pytest.raises(inventory.CoverageUnknown) as refused:
        inventory.discover(retained=set(), recorded=set())
    assert refused.value.blocker.fields() == dict(pid=target_pid, start='1234.5', label='process command unreadable',
                                                  reason='argv_unavailable')
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded={target_pid})
    monkeypatch.setattr(Process, 'cmdline', lambda self: [])
    with pytest.raises(inventory.CoverageUnknown):
        inventory.discover(retained=set(), recorded=set())
    # It is not our inaccessible process when independently known to be another UID.
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: Process() if pid is None else Foreign())
    class Foreign(Process):
        def username(self):
            return 'other-user'

        def uids(self):
            return SimpleNamespace(real=os.getuid(), effective=os.getuid()+1)

        def cmdline(self):
            pytest.fail('different effective UID must be excluded before argv')
    assert not inventory.discover(retained=set(), recorded={target_pid})
    if os.name == 'posix':
        def unreadable(_):
            raise psutil.AccessDenied(target_pid)
        monkeypatch.setattr(Foreign, 'uids', unreadable)
        monkeypatch.setattr(Foreign, 'cmdline', unreadable)
        with pytest.raises(inventory.CoverageUnknown) as refused:
            inventory.discover(retained=set(), recorded=set())
        assert refused.value.blocker.reason == 'argv_unavailable'


@pytest.mark.parametrize('argv', [
    ['private-python', '-I', '-B', '-m', 'vibe', 'start'], ['sleep', '30'], ['tool', '--config', 'settings'],
    ['maturin', 'develop', '-i', '/abs/python'], ['python', '/abs/other.py'],
])
def test_unrelated_complete_argv_does_not_inspect_the_filesystem(monkeypatch, argv):
    proc = SimpleNamespace(cmdline=lambda: argv, uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()),
                           username=lambda: 'user')
    monkeypatch.setattr(psutil, 'Process', lambda _: proc)
    def forbidden(*_):
        pytest.fail('tokenless command reached path, birth, or interpreter lookup')
    for name in ('_target_path', '_observed_path', '_same_home', '_python_entry', '_role'):
        monkeypatch.setattr(inventory, name, forbidden)
    monkeypatch.setattr(runtime, 'process_start_token', forbidden)
    pid = fake_pid()
    assert inventory._observe(pid, {pid}, None, 'user') is None


@pytest.mark.parametrize('age, recent', [(1, True), (10, False)])
def test_windows_entry_uses_pinned_change_time_not_path_creation(tmp_path, monkeypatch, age, recent):
    from core.agent_core.tools import windows_files
    entry = tmp_path / 'main.py'
    entry.touch()
    born = entry.stat().st_ctime + 100
    proc = SimpleNamespace(create_time=lambda: born)
    monkeypatch.setattr(inventory, 'os', SimpleNamespace(name='nt', fstat=os.fstat,
                                                         path=os.path, close=os.close))
    monkeypatch.setattr(windows_files, 'open_attributes', lambda path: os.open(path, os.O_RDONLY))
    monkeypatch.setattr(windows_files, 'change_time_ns', lambda fd: int((born - age) * 1e9))
    if recent:
        with pytest.raises(inventory._RecentFile):
            inventory._entry_file(proc, entry)
    else:
        assert inventory._entry_file(proc, entry) == entry


@pytest.mark.parametrize('age, older', [(-.1, False), (.001, False), (4.0, False), (4.01, True)])
def test_path_order_at_birth_clock_boundary(tmp_path, age, older):
    # Independent clocks: a later mutation can be stamped just BEFORE the
    # reported birth. Only the last row may support a role or path negative.
    root = tmp_path.resolve()
    entry = root/'main.py'
    entry.touch()
    home = root/'home'
    home.mkdir()
    alias = root/'alias'
    alias.symlink_to(entry)
    proc = SimpleNamespace(pid=os.getpid(), environ=lambda: {'AVIBE_HOME': str(home)})
    for obj, check in ((entry, lambda born: inventory._entry_file(proc, entry)),
                       (alias, lambda born: inventory._observed_path(alias, born))):
        born = obj.lstat().st_ctime + age
        proc.create_time = lambda: born
        if older:
            assert check(born) == entry
        else:
            with pytest.raises(inventory.CoverageUnknown):
                check(born)
    info = home.stat()
    created = inventory._home_creation_time(home, info)
    proc.create_time = lambda: (info.st_ctime if created is None else created) + age
    assert inventory._same_home(proc, root.stat()) is (False if older else None)
    if os.name == 'posix':
        assert inventory._stable_missing(root, ('runtime.py',), root.stat().st_ctime + age) is older


@pytest.mark.parametrize('created,changed,old', [(None, 90, True), (None, 99, False), (96, 90, False),
                                                   (97, 90, False), (95, 101, True)])
def test_home_directory_age_prefers_reported_creation_time(monkeypatch, created, changed, old):
    monkeypatch.setattr(inventory, '_home_creation_time', lambda *_: created)
    assert inventory._home_predates_birth(None, SimpleNamespace(st_ctime=changed), 100) is old


@pytest.mark.parametrize('shape', ['legacy-is-ours', 'modern-after-birth', 'relative', 'dangling-legacy'])
def test_modern_home_precedence_does_not_guess_past_uncertainty(tmp_path, monkeypatch, shape):
    root = tmp_path.resolve()
    modern, legacy = (root/n for n in (paths.AVIBE_HOME_DIRNAME, paths.LEGACY_HOME_DIRNAME))
    modern.mkdir()
    if shape == 'legacy-is-ours':
        legacy.mkdir()
    if shape == 'dangling-legacy':
        legacy.symlink_to(root/'never-present', target_is_directory=True)
    monkeypatch.chdir(root)
    env = {'HOME': str(root), 'USERPROFILE': str(root)}
    if shape == 'relative':
        env['AVIBE_HOME'] = modern.name
    proc = SimpleNamespace(pid=os.getpid(), environ=lambda: env, cwd=lambda: str(root), create_time=fixture_birth)
    monkeypatch.setattr(inventory, '_home_predates_birth', lambda *args: shape != 'modern-after-birth')
    result = inventory._same_home(proc, legacy.stat() if shape == 'legacy-is-ours' else root.stat())
    assert result is (True if shape == 'legacy-is-ours' else None)


@pytest.mark.parametrize('defaults', [(False, True), (True, True), (False, False)], ids=['explicit-default', 'defaults', 'explicit'])
@pytest.mark.parametrize('legacy_alias', [False, True], ids=['no-legacy', 'legacy-alias'])
def test_two_live_homes_after_directory_churn(tmp_path, monkeypatch, defaults, legacy_alias):
    """Observe test-owned contemporaries in BOTH directions; no live installation or global scan."""
    root = tmp_path.resolve()
    tree = root/'install'
    package = prior_install(tree)
    (package/'__init__.py').touch()
    wait = 'import sys; print("ready", flush=True); sys.stdin.readline()'
    service = tree/'main.py'
    service.write_text(wait)
    (package/'ui_server.py').write_text('def run_ui_server(*args):\n    ' + wait + '\n')
    homes = [root/name/paths.AVIBE_HOME_DIRNAME for name in ('left', 'right')]
    for home in homes:
        home.mkdir(parents=True)
        if legacy_alias:
            (home.parent/paths.LEGACY_HOME_DIRNAME).symlink_to(home, target_is_directory=True)
    settle_launch_files()
    with ExitStack() as stack:
        processes = []
        roles = ['service', 'ui']
        for index, (default, home) in enumerate(zip(defaults, homes, strict=True)):
            env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
            env.update(HOME=str(home.parent), USERPROFILE=str(home.parent), PYTHONDONTWRITEBYTECODE='1')
            if not default:
                env['AVIBE_HOME'] = str(home.parent/paths.LEGACY_HOME_DIRNAME if legacy_alias else home)
            argv = [sys.executable, str(service)] if index == 0 else runtime.ui_server_argv(sys.executable, '127.0.0.1', 1)
            child = stack.enter_context(subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.PIPE,
                                                        stdout=subprocess.PIPE, text=True))
            stack.callback(reap_child, child)
            assert child.stdout.readline().strip() == 'ready'
            processes.append(psutil.Process(child.pid))
        user = os.path.normcase(psutil.Process().username())
        for index, (process, home) in enumerate(zip(processes, homes, strict=True)):
            marker = home/'ordinary-entry'
            marker.touch(); marker.unlink()
            info = home.stat()
            created = inventory._home_creation_time(home, info)
            if os.name == 'posix':
                assert not inventory._predates_birth(info, process.create_time())  # churn erased ctime evidence
            observed = inventory._observe(process.pid, set(), info, user)
            assert (observed.pid, observed.role) == (process.pid, roles[index])
            other = homes[1-index]
            monkeypatch.setenv('AVIBE_HOME', str(other))
            reports_birth = created is not None
            if reports_birth or inventory._predates_birth(info, process.create_time()):
                assert inventory._observe(process.pid, set(), other.stat(), user) is None
                classification = 'another_home_excluded'
                path = paths.get_runtime_pid_path() if index == 0 else paths.get_runtime_ui_pid_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(str(process.pid))
                with pytest.raises(inventory.CoverageUnknown) as conflict:
                    inventory._observe(process.pid, inventory.recorded_pids(), other.stat(), user)
                assert conflict.value.blocker.reason == 'record_conflict'
            else:
                with pytest.raises(inventory.CoverageUnknown) as unplaced:
                    inventory._observe(process.pid, set(), other.stat(), user)
                assert unplaced.value.blocker.reason == 'home_unplaced'
                classification = 'unknown'
            print(f'home probe: platform={sys.platform} birthtime_reported={reports_birth} '
                  f'role={roles[index]} default={defaults[index]} legacy_alias={legacy_alias} classification={classification}')


@pytest.mark.parametrize('shape', ['relative', 'changed', 'unlink-runtime', 'wheel-link', 'recorded',
                                   'wrapper-project', 'wrapper-avibe', 'mixed', 'dangling', 'second-script'])
def test_structural_negative_requires_stable_absence_for_every_script(tmp_path, monkeypatch, shape):
    home = tmp_path/'home'
    home.mkdir()
    project = tmp_path/'project'
    project.mkdir()
    script = project/'main.py'
    script.touch()
    package = prior_install(tmp_path/'install')
    wheel = package/'service_main.py'
    wheel.touch()
    checkout = package.parent/'main.py'
    checkout.touch()
    if shape == 'wheel-link':
        script.unlink()
        script.symlink_to(wheel)
    if shape == 'dangling':
        (project/'vibe').symlink_to(tmp_path/'missing')
    argv = ['python', 'main.py']
    if shape == 'unlink-runtime':
        argv = ['python', str(checkout)]
    if shape.startswith('wrapper-'):
        argv = [*runtime.SYSTEMD_SCOPE_PREFIX, '/abs/python', str(checkout if shape == 'wrapper-avibe' else script)]
    if shape == 'mixed':
        argv += ['-m', 'main']
    if shape == 'second-script':
        argv += [str(wheel)]
    monkeypatch.chdir(project)  # Match the test-owned process cwd/root on Linux.
    born = fixture_birth()
    if shape in ('changed', 'unlink-runtime'):
        after_fixture_birth(born)
    if shape == 'changed':
        (project/'post-birth').touch()
        assert project.stat().st_ctime > born
    if shape == 'unlink-runtime':
        (package/'runtime.py').unlink()
        assert package.stat().st_ctime > born
    pid = os.getpid()
    proc = SimpleNamespace(pid=pid, _proc=SimpleNamespace(exe=lambda: sys.executable),
                           uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()),
                           username=lambda: 'user', cmdline=lambda: argv, create_time=lambda: born,
                           status=lambda: psutil.STATUS_SLEEPING, cwd=lambda: str(project),
                           environ=lambda: {'AVIBE_HOME': str(home)})
    monkeypatch.setattr(psutil, 'Process', lambda _: proc)
    monkeypatch.setattr(runtime, 'process_start_token', lambda _: '1234.5')
    def observe():
        return inventory._observe(pid, {pid} if shape == 'recorded' else set(), home.stat(), 'user')
    if shape == 'wheel-link':
        assert observe().role == 'service'
    elif shape in ('relative', 'wrapper-project') and os.name == 'posix':
        assert observe() is None
    else:
        with pytest.raises(inventory.CoverageUnknown) as refused:
            observe()
        assert refused.value.blocker.pid == pid
        if shape == 'wrapper-avibe':
            assert refused.value.blocker.label == 'process main.py'
        if shape == 'recorded' and os.name == 'posix':
            assert refused.value.blocker.reason == 'record_conflict'
