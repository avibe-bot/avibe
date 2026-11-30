"""Released callers remain in their own interpreter across independent service commits."""
from contextlib import contextmanager, closing
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import subprocess
import sys

import pytest

from tests.test_device_health_release_compat import ROOT, RELEASES, phone_env, run_phone, source

PROBE = ROOT / 'tests/fixtures/released_cutover.py'


def args(tree, home, role):
    return [sys.executable, '-IB', str(PROBE), str(tree), str(home), role]


@contextmanager
def held(tree, home, role):
    with subprocess.Popen(args(tree,home,role), cwd=home, env=phone_env(home), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child, ThreadPoolExecutor(max_workers=1) as io:
        def at(stage):
            def read():
                for line in child.stdout:
                    if line.startswith('fixture:'):
                        return line.strip()
            assert io.submit(read).result(timeout=90) == 'fixture:'+stage
        def resume(stage):
            child.stdin.write(stage+'\n')
            child.stdin.flush()
        try:
            yield at, resume
            assert child.wait(timeout=90) == 0
        finally:
            if child.poll() is None:
                child.kill()  # only this fixture's exact child, no PID inspection
            child.wait(timeout=10)


@pytest.mark.parametrize('release', (*RELEASES, 'gh-v3.2.10rc4'))
def test_released_callers_across_the_two_seals(tmp_path, release):
    home = tmp_path / 'isolated-home'
    home.mkdir(mode=0o700)
    tree = tmp_path / 'released'
    tree.mkdir()
    source(release, tree)
    run_phone(tree,home,'pair')
    def service(stage):
        subprocess.run(args(ROOT,home,stage), check=True, timeout=90, cwd=home, env=phone_env(home))

    for role in ('sender-no-commit', 'sender-commit'):
        with held(tree,home,role) as (at, resume):
            at('claimed')
            service('busy')
            resume('claimed')
        assert (home/'queue.sqlite3').exists() == (role == 'sender-commit')
    with held(tree,home,'listener') as (at, resume):
        at('main')
        service('main')
        resume('main')
        at('private')
        service('private')
        resume('private')
    # Not a success/notice projection. Prove exactly which immutable Run ID
    # is present for S1b to reconcile, without executing a turn.
    with closing(sqlite3.connect(home/'queue.sqlite3')) as queue:
        run, actor, destination = queue.execute('SELECT * FROM receipt').fetchone()
    with closing(sqlite3.connect(home/'instance/state/mobile/mobile.sqlite3')) as db:
        assert db.execute('SELECT callback_run,callback_session FROM device_private_requests WHERE id=?',
                          (actor.removeprefix('mobile:'),)).fetchone() == (run, destination)
        assert db.execute('SELECT device_seq FROM device_private_devices WHERE revoked_at IS NULL').fetchone() == (22,)
    # A constructor already trying to create the old file must own the same
    # exclusion as the candidate. After an absent-root seal it cannot recreate it.
    home = tmp_path / 'empty-home'
    home.mkdir(mode=0o700)
    with held(tree, home, 'constructor') as (at, resume):
        at('constructor')
        service('constructor-busy')
        resume('constructor')
        at('empty')
        service('main')
        service('empty')
        resume('empty')
