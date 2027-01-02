"""Run the CLI and a one-shot custody stand-in as real, test-owned processes."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from storage import vault_service
from storage.models import vault_grants
from tests.test_vault_cli import _secret_meta, _set_always_ask_standard_grant
from vibe import cli

pytestmark = [pytest.mark.skipif(os.name == "nt", reason="POSIX process signals"), pytest.mark.reap_processes]

# One-shot avault reads its request to EOF, spawns (not execs), passes output
# through and waits. Neither it nor the command leads a group. The request comes
# on stdin and the command has none; from 0.1.24 on it has a pipe of its own and
# the command has stdin.
_REQUEST = """
import json, os, signal, subprocess, sys, time
pipe = sys.argv[1] == '--request-pipe'
request = os.fdopen(int(sys.argv[2])) if pipe else sys.stdin
command, stdin = sys.argv[sys.argv.index('--') + 1:], None if pipe else subprocess.DEVNULL
"""
_STAND_IN = _REQUEST + """
signal.signal(signal.SIGINT, signal.SIG_DFL)
assert json.load(request)[0]['env'] == 'ASK_KEY'
child = subprocess.Popen(command, stdin=stdin)
raise SystemExit(child.wait())
"""
_CLI = """
import signal, subprocess, sys
from argparse import Namespace
from types import SimpleNamespace
from vibe import api, cli
api.macos_login_session_state = lambda: None
api._prepare_verified_avault_launch = lambda **kw: SimpleNamespace(
    exec_path=sys.executable, resolved_source_path=sys.executable, version=AVAULT_VERSION)
api._avault_args = lambda args: [sys.argv[1]]
if sys.argv[2] == 'stuck':
    api._envelope_payload = lambda sealed: {'ciphertext': 'x' * 400_000}
if sys.argv[2] == 'late':
    api._deliver_run_needed_authorization = lambda path: True
    api._avault_authorization_required = lambda **kw: api.AvaultAuthorizationRequiredError('refused')
    cli._print_task_error = lambda *args, **kw: signal.raise_signal(signal.SIGTERM)
if sys.argv[2] == 'spawn':
    start = subprocess.Popen
    def interrupted(*args, **kwargs):
        proc = start(*args, **kwargs)
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGTERM)
        return proc
    subprocess.Popen = interrupted
args = Namespace(env=['ASK_KEY'], session_id='ses_cli', command_argv=sys.argv[3:])
if sys.argv[2] == 'term':
    sibling = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        result = cli.cmd_vault_run(args)
        assert sibling.poll() is None
    finally:
        sibling.kill()
        sibling.wait()
    raise SystemExit(result)
raise SystemExit(cli.cmd_vault_run(args))
"""
_COMMAND = """
import os, signal, subprocess, sys, time
from pathlib import Path
ready = Path(sys.argv[1])
if len(sys.argv) == 2:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    subprocess.Popen([sys.executable, __file__, str(ready), 'leaf'])
else:
    def note(sig, frame):
        if sig == signal.SIGTERM:
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
            ready.with_suffix('.late').write_text(str(child.pid))
        ready.with_suffix('.signal').write_text(str(sig))
    signal.signal(signal.SIGINT, note)
    signal.signal(signal.SIGTERM, note)
    ready.write_text(f'{os.getppid()} {os.getpid()}')
time.sleep(30)
"""


@pytest.fixture(params=['0.1.23', '0.1.24'])
def cli_code(request):
    return _CLI.replace('AVAULT_VERSION', repr(request.param))


def _alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _assert_settled(grant, expected):
    assert _secret_meta('ASK_KEY')['use_count'] == expected
    with cli._open_vault_engine().connect() as conn:
        status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant['id'])).mappings().one()['status']
        assert status == 'expired'
        audit = vault_service.list_audit(conn, secret_name='ASK_KEY')
        assert [row['event'] for row in audit].count('delivered') == expected


@pytest.mark.parametrize('action', ['term', 'int', 'kill_group', 'spawn', 'late', 'helper_signal'])
def test_standalone_job_lifetime(tmp_path: Path, action: str, cli_code: str):
    grant = _set_always_ask_standard_grant('ASK_KEY', session_id='ses_cli')
    helper, command, ready = (tmp_path / name for name in ('helper.py', 'command.py', 'ready'))
    if action == 'late':
        helper.write_text(_REQUEST + 'request.read(); raise SystemExit(77)')
    elif action == 'helper_signal':
        helper.write_text(_REQUEST + 'request.read(); signal.raise_signal(signal.SIGTERM)')
    else:
        helper.write_text(_STAND_IN)
    command.write_text(_COMMAND)
    outer = subprocess.Popen(
        [sys.executable, '-c', cli_code, helper, action, sys.executable, command, ready], start_new_session=True,
    )
    workers = []
    if action in ('term', 'int', 'kill_group'):
        deadline = time.monotonic() + 20
        while not ready.exists() or not ready.read_text():
            assert outer.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        workers = [psutil.Process(int(pid)) for pid in ready.read_text().split()]
    if action == 'kill_group':
        os.killpg(outer.pid, signal.SIGKILL)
        assert outer.wait(timeout=5) == -signal.SIGKILL
        deadline = time.monotonic() + 2
        while any(map(_alive, workers)) and time.monotonic() < deadline:
            time.sleep(0.02)
    else:
        if not workers:
            assert outer.wait(timeout=20) == (130 if action == 'spawn' else 143)
            assert not ready.exists()
        else:
            sig = signal.SIGTERM if action == 'term' else signal.SIGINT
            outer.send_signal(sig)
            assert outer.wait(timeout=3) == 128 + sig
            assert ready.with_suffix('.signal').read_text() == str(int(sig))
        if action == 'term':
            late_pid = int(ready.with_suffix('.late').read_text())
            try:
                late_child = psutil.Process(late_pid)
            except psutil.NoSuchProcess:
                pass
            else:
                assert not _alive(late_child)
        _assert_settled(grant, 0 if action == 'late' else 1)
    assert not any(map(_alive, workers))


@pytest.mark.parametrize('sig', [signal.SIGINT, signal.SIGTERM])
def test_stopped_while_the_request_is_still_being_written(tmp_path, cli_code, sig):
    """A request longer than a pipe holds, and an avault that does not read it: a stop ends both."""
    _set_always_ask_standard_grant('ASK_KEY', session_id='ses_cli')
    helper, ready = tmp_path / 'helper.py', tmp_path / 'ready'
    helper.write_text(_REQUEST + "open(command[-1], 'w').write(str(os.getpid())); time.sleep(30)")
    outer = subprocess.Popen(
        [sys.executable, '-c', cli_code, helper, 'stuck', sys.executable, '-c', 'pass', ready], start_new_session=True,
    )
    deadline = time.monotonic() + 20
    while not ready.exists() or not ready.read_text():
        assert outer.poll() is None and time.monotonic() < deadline
        time.sleep(0.02)
    avault = psutil.Process(int(ready.read_text()))
    time.sleep(0.3)
    outer.send_signal(sig)
    assert outer.wait(timeout=5) == 128 + sig
    assert not _alive(avault)


@pytest.mark.parametrize('mode', ['immediate', 'slow', 'direct_int_then_term'])
def test_foreground_interrupt(tmp_path, mode, cli_code):
    import pty
    import termios

    grant = _set_always_ask_standard_grant("ASK_KEY", session_id="ses_cli")
    helper, command, events = (tmp_path / name for name in ("helper.py", "command.py", "events"))
    helper.write_text(_STAND_IN.replace("signal.SIG_DFL", "lambda *_: None") if mode == 'slow' else _STAND_IN)
    command.write_text('''
import os, signal, subprocess, sys, time
from pathlib import Path
requested = False
events = Path(sys.argv[1])
if len(sys.argv) > 2:
    if sys.argv[2] == 'resistant':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    events.with_suffix('.' + sys.argv[2]).write_text(str(os.getpid()))
    time.sleep(20)
    raise SystemExit(0)
fd = os.open(events, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
try:
    def record(line):
        os.write(fd, line)
    def interrupted(*args):
        global requested
        record(b'INT\\n')
        requested = True
    def terminated(*args):
        record(b'TERM\\n')
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminated)
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    record(b'ready\\n')
    deadline = time.monotonic() + 20
    while not requested:
        assert time.monotonic() < deadline
        if events.with_suffix('.start').exists():
            for kind in ('ordinary', 'resistant'):
                subprocess.Popen([sys.executable, __file__, str(events), kind])
            wait_deadline = time.monotonic() + 12
            while not requested:
                assert time.monotonic() < wait_deadline
                time.sleep(0.02)
            break
        time.sleep(0.02)
    time.sleep(4)
    record(b'finished\\n')
finally:
    os.close(fd)
''')
    # Acquire the test PTY in a fresh session. A real terminal interrupt
    # reaches the entire foreground job, unlike sending a signal to the CLI.
    setup = 'import fcntl, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n'
    master, slave = pty.openpty()
    attrs = termios.tcgetattr(slave)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    try:
        outer = subprocess.Popen(
            [sys.executable, '-c', setup + cli_code, helper, 'tty', sys.executable, command, events],
            start_new_session=True, stdin=slave,
        )
        deadline = time.monotonic() + 20
        while not events.exists() or 'ready\n' not in events.read_text():
            assert outer.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        if mode == 'direct_int_then_term':
            outer.send_signal(signal.SIGINT)
            with pytest.raises(subprocess.TimeoutExpired):
                outer.wait(timeout=0.3)
            # Both children are born during the foreground wait. Their
            # parent exits on TERM, so finding them only at KILL is too late.
            events.with_suffix('.start').touch()
            children = []
            for kind in ('ordinary', 'resistant'):
                marker = events.with_suffix('.' + kind)
                while not marker.exists() or not marker.read_text():
                    assert outer.poll() is None and time.monotonic() < deadline
                    time.sleep(0.02)
                children.append(psutil.Process(int(marker.read_text())))
            outer.terminate()
            assert outer.wait(timeout=3) == 130
            assert events.read_text().splitlines() == ['ready', 'TERM']
            assert not _alive(children[0])
            assert not _alive(children[1])
            _assert_settled(grant, 1)
            return
        os.write(master, b'\x03')
        assert outer.wait(timeout=10) == 130
        if mode == 'slow':
            assert 'finished' in events.read_text()
        while 'finished' not in events.read_text() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert events.read_text().splitlines() == ['ready', 'INT', 'finished']
    finally:
        os.close(slave)
        os.close(master)
