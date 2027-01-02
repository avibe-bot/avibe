"""Terminal-only decisions: a live login, an Avibe command, and what remains after its launcher exits."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from types import SimpleNamespace

import psutil
import pytest

from config import paths
from core.caller_context import AVIBE_SESSION_ID_ENV
from vibe import local_caller as caller, remote_allow, runtime

pytestmark = pytest.mark.asks_who_runs_it
ROOT = Path(__file__).resolve().parents[1]
POSIX = pytest.mark.skipif(os.name != 'posix', reason='terminal sessions')
WINDOWS = pytest.mark.skipif(os.name != 'nt', reason='Windows console launchers')


def process(pid, name, *parents, env=None, exe='', status=psutil.STATUS_RUNNING):
    return SimpleNamespace(pid=pid, name=lambda: name, exe=lambda: exe, environ=lambda: env or {},
                           parents=lambda: list(parents), parent=lambda: parents[0] if parents else None,
                           status=lambda: status)


def tree(monkeypatch, platform, parents, leader, root, *, pages=False, keeper=None, verified=True):
    """An unmarked CLI. The runtime record names the service, or the pages for their own terminal."""
    path = paths.get_runtime_ui_pid_path() if pages else paths.get_runtime_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(root.pid))
    command = process(os.getpid(), 'vibe', *parents)
    table = {p.pid: p for p in [*parents, root, command]}
    if keeper:
        table[keeper.pid] = keeper
    if not isinstance(leader, int):
        table[leader.pid] = leader
        leader = leader.pid

    def lookup(pid=None):
        if pid is None:
            return command
        if pid not in table:
            raise psutil.NoSuchProcess(pid)
        return table[pid]

    monkeypatch.delenv('TMUX', raising=False)
    monkeypatch.setattr(runtime, 'recorded_pid_matches', lambda file, pid, **kw: verified and file == path and pid == root.pid)
    monkeypatch.setattr(caller, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(caller.psutil, 'Process', lookup)
    monkeypatch.setattr(caller.os, 'getsid', lambda _: leader)
    monkeypatch.setattr(caller, '_responsible', lambda pid: keeper.pid if keeper else None)


@POSIX
@pytest.mark.parametrize('chain, sid, exe', [
    (['zsh', 'login', 'Terminal'], 1, '/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal'),
    (['zsh', 'iTermServer', 'iTerm2'], 0, '/Applications/iTerm.app/Contents/MacOS/iTerm2'),
    (['bash', 'Code Helper', 'Code'], 0, '/Applications/Visual Studio Code.app/Contents/MacOS/Electron'),
    (['bash', 'sshd-session', 'sshd'], 0, '/usr/sbin/sshd'),
])
@pytest.mark.parametrize('tool', [False, True])
def test_sharing_the_app_that_started_avibe_is_not_descent(monkeypatch, chain, sid, exe, tool):
    line = [process(50 + i, name, exe=exe if name == chain[-1] else '') for i, name in enumerate(chain)]
    root = process(60, 'service', *line)
    above = [process(61, 'tool'), root, *line] if tool else line
    tree(monkeypatch, 'darwin', above, line[sid], root, keeper=line[-1])
    assert caller.agent_at_terminal() is tool


@POSIX
@pytest.mark.parametrize('keeper, leader, pages, ours', [
    ('app', 'self', False, True), ('app', 'shell', True, True), ('app', 'separate', False, True),
    ('launchd', 'self', True, False), ('root', 'self', False, True), ('terminal', 'self', False, False),
    ('gone', 'self', False, False),
    ('unavailable', 'self', False, False), ('different', 'shell', False, False), ('reused', 'self', False, False),
])
def test_mac_detached_terminal(monkeypatch, keeper, leader, pages, ours):
    launchd = process(1, 'launchd')
    root = process(60, 'pages' if pages else 'service', launchd)
    app = process(70, 'avibe-desktop', exe='/Applications/Avibe.app/Contents/MacOS/avibe-desktop')
    terminal = process(71, 'Terminal', exe='/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal')
    responsible = {'root': root, 'launchd': launchd, 'terminal': terminal, 'unavailable': None}.get(keeper, app)
    shell = process(80, 'sh', launchd)
    tree(monkeypatch, 'darwin', [shell, launchd] if leader == 'shell' else [launchd],
         os.getpid() if leader == 'self' else shell, root, pages=pages, keeper=responsible, verified=keeper != 'reused')
    if keeper == 'different':
        monkeypatch.setattr(caller, '_responsible', lambda pid: app.pid if pid == root.pid else terminal.pid)
    elif keeper == 'gone':
        monkeypatch.setattr(caller, '_responsible', lambda pid: 72)  # No such process in the table.
    assert caller.agent_at_terminal() is ours
    assert not caller.an_agent_runs_this()


@POSIX
@pytest.mark.parametrize('fault', ['locked', 'damaged', 'zombie', 'exited'])
def test_shared_terminal_never_needs_the_service_record(monkeypatch, fault):
    """The numeric PID is readable; only the separate identity check would fail during a restart."""
    import fcntl
    from unittest.mock import Mock

    matches = Mock(wraps=runtime.recorded_pid_matches)
    terminal = process(70, 'Terminal', exe='/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal')
    shell = process(80, 'zsh', terminal)
    root = process(60, 'service', status=psutil.STATUS_ZOMBIE if fault == 'zombie' else psutil.STATUS_RUNNING)
    tree(monkeypatch, 'darwin', [shell, terminal], shell, root, keeper=terminal)
    monkeypatch.setattr(runtime, 'recorded_pid_matches', matches)
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: 'original')
    path = paths.get_runtime_pid_path()
    runtime._write_runtime_pid(path, root.pid)
    with path.with_suffix('.pid.lock').open('a') as lock:
        if fault == 'locked':
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif fault == 'damaged':
            path.with_suffix('.pid.json').write_text('{')
        elif fault == 'zombie':
            monkeypatch.setattr(runtime, 'process_start_token', lambda pid: None)
        else:
            def responsible(pid):
                if pid == root.pid:
                    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: None)
                return terminal.pid
            monkeypatch.setattr(caller, '_responsible', responsible)
        assert not caller.agent_at_terminal()
        matches.assert_not_called()


@POSIX
@pytest.mark.parametrize('platform', ['darwin', 'linux'])
def test_an_unverifiable_keeper_is_no_evidence(monkeypatch, platform):
    from storage.lock import MigrationLockTimeout

    manager = process(1, 'systemd')
    root = process(60, 'service', manager, env={'SYSTEMD_EXEC_PID': '60'})
    tree(monkeypatch, platform, [], os.getpid(), root, keeper=root)
    monkeypatch.setattr(caller, '_unit', lambda pid: '/system.slice/example.service')

    def locked(*args, **kwargs):
        raise MigrationLockTimeout('busy')

    monkeypatch.setattr(runtime, 'recorded_pid_matches', locked)
    assert not caller.agent_at_terminal()


@POSIX
@pytest.mark.parametrize('parent, started, same, ours', [
    ('systemd', '60', True, True), ('systemd --user', '60', True, True),
    ('systemd', '60', False, False), ('systemd', '40', True, False),  # Adopted after the launcher exited.
    ('systemd', None, True, False), ('editor', '40', True, False), ('sshd', '40', True, False),
    ('bash', '60', True, False), ('scope', None, True, False),
])
def test_linux_service_not_a_shared_login(monkeypatch, parent, started, same, ours):
    manager = process(1 if parent == 'systemd' else 40, parent.split()[0])
    root = process(60, 'service', manager, env={'SYSTEMD_EXEC_PID': started})
    shell = process(80, 'sh', manager)
    tree(monkeypatch, 'linux', [shell, manager], shell, root)
    unit = None if parent == 'scope' else '/user.slice/example.service'
    monkeypatch.setattr(caller, '_unit', lambda pid: unit if same or pid == root.pid else '/system.slice/other.service')
    assert caller.agent_at_terminal() is ours
    assert not caller.an_agent_runs_this()


@POSIX
@pytest.mark.parametrize('zombie', [False, True])
def test_lost_leader_is_uncertain_not_an_agent(monkeypatch, capsys, zombie):
    init = process(1, 'init')
    leader = process(50, 'sh', init, status=psutil.STATUS_ZOMBIE) if zombie else 50
    tree(monkeypatch, 'darwin', [init], leader, process(60, 'service'))
    assert not caller.an_agent_runs_this()
    with pytest.raises(caller.CallerGone):
        caller.agent_at_terminal()
    monkeypatch.setattr('vibe.remote_rebind._interactive', lambda: True)
    assert remote_allow.run() == 1
    assert capsys.readouterr().err == 'Open a new terminal window and run it there.\n'


# A real process asks the public predicate. The harness running pytest may itself be an Agent;
# only the ancestry of the isolated test shell should count in these tests.
PROBE = '''
import os, sys, time
from pathlib import Path
from vibe import local_caller as caller
out = Path(os.environ['PROBE_OUT'])
if os.name == 'posix':
    assert sys.stdin.isatty() and sys.stdout.isatty()
    if os.environ.get('PANE'):
        # The server itself can lead the session (BSD screen), not necessarily the shell.
        assert os.getsid(0) in [p.pid for p in caller.psutil.Process().parents()]
    if os.environ.get('PANE') == 'sh':
        # Do not inherit the Session of the test runner above this shell.
        session = caller._session
        caller._session = lambda p: session(p) if p.pid in (os.getpid(), os.getppid()) else None
    # The test runner's own keeper is not evidence about the simulated service.
    if os.environ.get('KEEPER') == 'root':
        from types import SimpleNamespace
        caller.sys = SimpleNamespace(platform='darwin')
        caller._responsible = lambda pid: int(os.environ['SERVICE'])
    elif os.environ.get('KEEPER') == 'none':
        caller._responsible = caller._unit = lambda pid: None
if os.environ.get('WAIT_FOR_EXIT'):
    for _ in range(500):
        if out.with_suffix('.go').exists():
            break
        time.sleep(.02)
    else:
        raise AssertionError('launcher still running')
try:
    result = 'program' if caller.agent_at_terminal() else 'person'
except caller.CallerGone:
    result = 'unknown'
out.with_suffix('.part').write_text(result)
out.with_suffix('.part').replace(out)
'''


def probe_env(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith('AVIBE_') and k not in ('TMUX', 'STY', 'TMUX_PANE')}
    return dict(env, AVIBE_HOME=os.environ['AVIBE_HOME'], PROBE_OUT=str(tmp_path / 'answer'), PYTHONPATH=str(ROOT))


def result(tmp_path):
    for _ in range(500):
        if (tmp_path / 'answer').exists():
            return (tmp_path / 'answer').read_text()
        time.sleep(.02)
    pytest.fail('no answer from terminal')


@POSIX
@pytest.mark.parametrize('host', ['sh', 'tmux', 'screen'])
@pytest.mark.parametrize('program', [False, True])
def test_pane_keeps_its_own_shell_after_launch_window_exits(tmp_path, host, program, request):
    import pty

    binary = shutil.which(host)
    if not binary:
        pytest.skip(f'{host} not installed')
    env = dict(probe_env(tmp_path), SHELL='/bin/sh', TERM='xterm', PANE=host)
    if program:
        env[AVIBE_SESSION_ID_ENV] = 'ses_test'
    script = tmp_path / 'ask.py'
    script.write_text(PROBE)
    command = ['/bin/sh', '-c', shlex.join([sys.executable, str(script)]) + '; :']
    if host != 'sh':
        env['WAIT_FOR_EXIT'] = '1'
        sockets = tempfile.TemporaryDirectory()  # Short enough for a Unix socket.
        request.addfinalizer(sockets.cleanup)
    if host == 'tmux':
        command = [binary, '-S', str(Path(sockets.name) / 'socket'), '-f', '/dev/null', 'new-session', '-d', *command]
    if host == 'screen':
        env['SCREENDIR'] = sockets.name
        command = [binary, '-c', '/dev/null', '-dmS', 'probe', *command]
    master, slave = pty.openpty()
    try:
        subprocess.run(command, env=env, start_new_session=True, stdin=slave, stdout=slave, check=True, timeout=30)
    finally:
        os.close(master)
        os.close(slave)
    (tmp_path / 'answer.go').touch()
    assert result(tmp_path) == ('program' if program else 'person')


@WINDOWS
@pytest.mark.parametrize('shell', ['powershell.exe', 'cmd.exe'])
@pytest.mark.parametrize('entry', ['installed', 'npm', 'module'])
@pytest.mark.parametrize('program', [False, True])
def test_windows_foreground_launchers_keep_a_live_parent(tmp_path, shell, entry, program):
    launcher = Path(sysconfig.get_path('scripts')) / 'vibe.exe'
    if entry != 'module' and not launcher.exists() and not os.environ.get('CI'):
        pytest.skip('install the wheel for console entry points')
    args = {'installed': [str(launcher)], 'npm': ['node', str(ROOT / 'npm/avibe/bin/avibe.js')],
            'module': [sys.executable, '-m', 'vibe']}[entry] + ['remote', 'allow', '--help']
    # Look inside the actual foreground Python interpreter. Never answer a device request.
    (tmp_path / 'sitecustomize.py').write_text('import psutil\nassert psutil.Process().parent() is not None\n' + PROBE)
    env = dict(probe_env(tmp_path), AVIBE_VIBE_BIN=str(launcher), PYTHONPATH=os.pathsep.join(map(str, (tmp_path, ROOT))))
    if program:
        runtime._write_runtime_pid(paths.get_runtime_pid_path(), os.getpid())
    if shell == 'cmd.exe':
        batch = tmp_path / 'run.cmd'
        batch.write_text('@' + subprocess.list2cmdline(args) + '\n')
        command = [shell, '/d', '/c', str(batch)]
    else:
        invocation = '& ' + ' '.join("'" + arg.replace("'", "''") + "'" for arg in args)
        command = [shell, '-NoProfile', '-NonInteractive', '-Command', invocation]
    subprocess.run(command, env=env, check=True, timeout=45)
    assert (tmp_path / 'answer').read_text() == ('program' if program else 'person')


@pytest.mark.parametrize('source', ['pages', 'tool', 'task'])
@pytest.mark.parametrize('keeper, expected', [('none', 'unknown'), pytest.param('root', 'program', marks=POSIX)])
def test_real_child_without_its_launcher(tmp_path, source, keeper, expected):
    """Real child and launcher exit; the POSIX keeper is stubbed as absent or the recorded root itself."""
    env = dict(probe_env(tmp_path), WAIT_FOR_EXIT='1', KEEPER=keeper, SERVICE=str(os.getpid()))
    if source == 'tool':
        env[AVIBE_SESSION_ID_ENV] = 'ses_test'
    path = paths.get_runtime_ui_pid_path() if source == 'pages' else paths.get_runtime_pid_path()
    runtime._write_runtime_pid(path, os.getpid())
    script = tmp_path / 'ask.py'
    script.write_text(PROBE)
    launch = '''
import os, subprocess, sys
os.environ.pop('AVIBE_SESSION_ID', None)
subprocess.Popen([sys.executable, sys.argv[1]], start_new_session=os.environ['KEEPER'] == 'root')
'''
    master = slave = None
    if os.name == 'posix':
        import pty
        master, slave = pty.openpty()
    try:
        subprocess.run([sys.executable, '-c', launch, script], env=env, start_new_session=os.name == 'posix',
                       stdin=slave, stdout=slave, check=True, timeout=30)
        (tmp_path / 'answer.go').touch()
        assert result(tmp_path) == expected
    finally:
        if master is not None:
            os.close(master)
            os.close(slave)
