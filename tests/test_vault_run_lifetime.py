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

# One-shot avault reads stdin to EOF, spawns (not execs) with null stdin,
# passes output through and waits. Neither it nor the command leads a group.
_STAND_IN = """
import json, signal, subprocess, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
assert json.load(sys.stdin)[0]['env'] == 'ASK_KEY'
child = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL)
raise SystemExit(child.wait())
"""
_CLI = """
import signal, subprocess, sys
from argparse import Namespace
from types import SimpleNamespace
from vibe import api, cli
api.macos_login_session_state = lambda: None
api._prepare_verified_avault_launch = lambda **kw: SimpleNamespace(exec_path=sys.executable, resolved_source_path=sys.executable)
api._avault_args = lambda args: [sys.argv[1]]
if sys.argv[2] == 'spawn':
    start = subprocess.Popen
    def interrupted(*args, **kwargs):
        proc = start(*args, **kwargs)
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGTERM)
        return proc
    subprocess.Popen = interrupted
args = Namespace(env=['ASK_KEY'], session_id='ses_cli', command_argv=sys.argv[3:])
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
        ready.with_suffix('.signal').write_text(str(sig))
    signal.signal(signal.SIGINT, note)
    signal.signal(signal.SIGTERM, note)
    ready.write_text(f'{os.getppid()} {os.getpid()}')
time.sleep(30)
"""


def _alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize('action', ['term', 'int', 'kill_group', 'spawn'])
def test_standalone_job_lifetime(tmp_path: Path, action: str):
    grant = _set_always_ask_standard_grant('ASK_KEY', session_id='ses_cli')
    helper, command, ready = (tmp_path / name for name in ('helper.py', 'command.py', 'ready'))
    helper.write_text(_STAND_IN)
    command.write_text(_COMMAND)
    outer = subprocess.Popen(
        [sys.executable, '-c', _CLI, helper, action, sys.executable, command, ready], start_new_session=True,
    )
    workers = []
    if action != 'spawn':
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
        if action == 'spawn':
            assert outer.wait(timeout=20) == 130
            assert not ready.exists()
        else:
            sig = signal.SIGTERM if action == 'term' else signal.SIGINT
            outer.send_signal(sig)
            assert outer.wait(timeout=3) == 128 + sig
            assert ready.with_suffix('.signal').read_text() == str(int(sig))
        assert _secret_meta('ASK_KEY')['use_count'] == 1
        with cli._open_vault_engine().connect() as conn:
            status = conn.execute(vault_grants.select().where(vault_grants.c.id == grant['id'])).mappings().one()['status']
            assert status == 'expired'
            audit = vault_service.list_audit(conn, secret_name='ASK_KEY')
            assert [row['event'] for row in audit].count('delivered') == 1
    assert not any(map(_alive, workers))
