"""Released callers remain in their own interpreter across independent service commits."""
from contextlib import contextmanager, closing, ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

from tests.fixtures.device_test_helpers import reap_child
from tests.fixtures.device_storage.released_health_days import dated_upload, health_days
from tests.test_device_health_release_compat import ROOT, RELEASES, phone_env, run_phone, source

PROBE = ROOT / 'tests/fixtures/released_cutover.py'


def args(tree, home, role):
    return [sys.executable, '-IB', str(PROBE), str(tree), str(home), role]


@contextmanager
def held(tree, home, role, *extra):
    with subprocess.Popen([*args(tree,home,role), *extra], cwd=home, env=phone_env(home), stdin=subprocess.PIPE,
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
        at.pid = child.pid
        try:
            yield at, resume
            assert child.wait(timeout=90) == 0
        finally:
            reap_child(child)  # only this fixture's exact child, no PID inspection


@pytest.mark.parametrize('instant,local_day', [
    ('2026-12-16T15:59:59+00:00', '2026-12-16'),  # Shanghai midnight
    ('2026-12-16T16:00:00+00:00', '2026-12-17'),
    ('2026-12-17T16:00:00+00:00', '2026-12-18'),
    ('2027-12-31T23:59:59+00:00', '2028-01-01'),  # UTC midnight
    ('2028-01-01T00:00:00+00:00', '2028-01-01'),
    ('2028-03-03T16:00:00+00:00', '2028-03-04'),  # first day is leap day
])
def test_released_health_days_survive_midnight(instant, local_day):
    now = datetime.fromisoformat(instant)
    days = health_days(now)
    today = date.fromisoformat(local_day)
    assert [(today - date.fromisoformat(day)).days for day in days] == [4, 3, 2]
    # The old writer may sample its own clock on the other side of midnight.
    producer_day = (now + timedelta(seconds=1)).astimezone(ZoneInfo('Asia/Shanghai')).date()
    assert producer_day - timedelta(days=29) < date.fromisoformat(days[0])
    payload = dated_upload(day=days[1])
    steps, sleep = payload['items']
    assert sleep['value']['start_at'] == f'{days[0]}T23:00:00+08:00'
    assert sleep['value']['end_at'] == f'{days[1]}T07:00:00+08:00'
    for item in (steps, sleep):
        assert item['day'] == days[1] and item['timezone'] == 'Asia/Shanghai'
        assert item['latest_sample_end_at'] == sleep['value']['end_at']
        assert item['queried_at'] == f'{days[1]}T08:30:00+08:00'
    assert payload['computed_at'] == f'{days[1]}T08:31:00+08:00'


@pytest.mark.parametrize('release', RELEASES)
def test_released_callers_across_the_two_seals(tmp_path, release, monkeypatch):
    home = tmp_path / 'isolated-home'
    home.mkdir(mode=0o700)
    tree = tmp_path / 'released'
    tree.mkdir()
    source(release, tree)
    run_phone(tree,home,'pair')
    first, second, third = json.loads((home/'phone.json').read_text())['days']
    def service(stage, *predecessors):
        subprocess.run([*args(ROOT,home,stage), *predecessors], check=True, timeout=90, cwd=home, env=phone_env(home))

    private_path = home/'instance/state/mobile/mobile.sqlite3'
    with closing(sqlite3.connect(private_path)) as db:
        original = db.execute('SELECT day,item,received_at FROM health_days ORDER BY day').fetchall()
    assert len(original) == 1 and json.loads(original[0][1])['value']['count'] == 987654321
    for role in ('sender-no-commit', 'sender-commit'):
        with held(tree,home,role) as (at, resume):
            at('claimed')
            service('busy')
            with closing(sqlite3.connect(private_path)) as db:
                row, = db.execute("SELECT callback_run FROM requests WHERE callback_state='claimed'").fetchall()
                assert row[0]
            resume('claimed')
        assert (home/'queue.sqlite3').exists() == (role == 'sender-commit')
    disposition = 'state,callback_state,waiter_id,waiter_until,ended_at'
    from vibe import runtime
    with held(tree,home,'waiter') as (parked, wake), ExitStack() as cli:
        parked('waiting')
        with closing(sqlite3.connect(private_path)) as db:
            waiting, = db.execute(f'SELECT {disposition} FROM requests WHERE waiter_id IS NOT NULL').fetchall()
        with held(tree,home,'listener') as (ui, finish_ui):
            ui('admitted-ui')
            at, resume = cli.enter_context(held(tree,home,'sequential'))
            at('budgeted')
            token = runtime.process_start_token(ui.pid)
            assert token
            # A real candidate start while the tagged UI still owns its listener.
            # Constrain only enumeration to fixture PIDs, not the move or its result.
            import os
            import main
            from config.v2_config import V2Config
            from vibe import device_cutover_handoff, device_cutover_processes
            with monkeypatch.context() as candidate, ExitStack() as lifetime:
                candidate.setenv('AVIBE_HOME', str(home / 'instance'))
                candidate.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid(), ui.pid])
                # This fixture runs the tagged ASGI handler from released_cutover.py,
                # not a published UI executable. Supply the independently observed
                # identity; discovery still verifies that exact old process is alive.
                candidate.setattr(device_cutover_handoff, 'previous_service', lambda: {
                    device_cutover_processes.Generation(ui.pid, token, 'ui')})
                lifetime.callback(runtime.release_service_instance_lock)
                with main._shipping_preparation() as prepare:
                    prepare(V2Config.load())
                assert prepare.device_storage.state == 'waiting' and not getattr(prepare, 'device_staged_generation', None)
                runtime.mark_service_instance_started()
                assert runtime.service_instance_started(os.getpid())
                service('open-gate')  # independent, nonblocking acquisition while the service is READY
            with closing(sqlite3.connect(home/'instance/state/vibe.sqlite')) as db:
                assert db.execute('SELECT count(*) FROM device_sealed_system_schedule_attempts').fetchone() == (1,)
                assert db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('4',)
                receipt, = db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
                assert json.loads(receipt)['phase'] == 'uninspected'
                attempts = db.execute('SELECT * FROM device_sealed_system_schedule_attempts').fetchall()
                sessions = db.execute('SELECT * FROM remote_device_sessions ORDER BY session_id').fetchall()
                operations = db.execute('SELECT * FROM device_sealed_system_schedule_operations').fetchall()
            with closing(sqlite3.connect(private_path)) as db:
                frozen = db.execute('SELECT day,item,received_at FROM health_days ORDER BY day').fetchall()
                budgets = db.execute('SELECT * FROM push_attempts').fetchall()
            ack21 = json.loads((home/'ui-ack.json').read_text())
            assert frozen[:1] == original and len(frozen) == 2 and frozen[1][2] == ack21['received_at']
            assert len(budgets) == 1
            finish_ui('admitted-ui')
        # held() waited for the exact old listener. A fresh process completes
        # the private side; the released CLI still spans both committed seals.
        resume('budgeted')
        at('private')
        service('private',str(ui.pid),token)
        service('resolve')
        resume('private')
        wake('waiting')
    with closing(sqlite3.connect(home/'instance/state/vibe.sqlite')) as db:
        assert db.execute('SELECT * FROM device_sealed_system_schedule_attempts').fetchall() == attempts
        assert db.execute('SELECT * FROM device_sealed_system_schedule_operations').fetchall() == operations
        assert db.execute('SELECT * FROM remote_device_sessions ORDER BY session_id').fetchall() == sessions
    # Not a success/notice projection. Prove exactly which immutable Run ID
    # is present for S1b to reconcile, without executing a turn.
    with closing(sqlite3.connect(home/'queue.sqlite3')) as queue:
        run, actor, destination = queue.execute('SELECT * FROM receipt').fetchone()
    with closing(sqlite3.connect(private_path)) as db:
        ack22 = json.loads((home/'candidate-ack.json').read_text())
        live = db.execute('SELECT day,item,received_at FROM device_private_health_days ORDER BY day').fetchall()
        assert live[:-1] == frozen and live[-1][2] == ack22['received_at']
        assert db.execute('SELECT synced_at FROM device_private_metric_sync').fetchall() == [(ack22['received_at'],)]
        assert db.execute('SELECT * FROM device_private_push_attempts').fetchall() == budgets
        assert db.execute(f'SELECT {disposition} FROM device_private_requests WHERE waiter_id=?',
                          (waiting[2],)).fetchall() == [waiting]
        days = db.execute('SELECT day,item FROM device_private_health_days ORDER BY day').fetchall()
        assert [(day,json.loads(item)['value']['count']) for day,item in days] == [
            (first,987654321), (second,987654321), (third,22)]
        assert db.execute("SELECT callback_run,callback_session FROM device_private_requests WHERE id=? AND callback_state='claimed'",
                          (actor.removeprefix('mobile:'),)).fetchone() == (run, destination)
        assert db.execute('SELECT device_seq FROM device_private_devices WHERE revoked_at IS NULL').fetchone() == (22,)
    baseline, = private_path.parent.glob('baseline-*/private.sqlite3')
    with closing(sqlite3.connect(baseline.as_uri()+'?mode=ro',uri=True)) as db:
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")} == {'devices','requests','pairings'}
        assert db.execute('SELECT callback_run,callback_session FROM requests WHERE id=?',
                          (actor.removeprefix('mobile:'),)).fetchone() == (run,destination)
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
        service('resolve')
        resume('empty')


@pytest.mark.parametrize('release', ('v3.2.8', 'gh-v3.2.9rc1'))
def test_original_private_v1_days_survive(tmp_path, release):
    home, tree = tmp_path/'home', tmp_path/'release'
    home.mkdir(mode=0o700)
    tree.mkdir()
    source(release, tree)
    for root, role in ((tree, 'v1-producer'), (ROOT, 'v1-upgrade')):
        subprocess.run(args(root,home,role), check=True, timeout=90, cwd=home, env=phone_env(home))


@pytest.mark.parametrize('after_main', [False, True], ids=['before-main','after-main'])
@pytest.mark.parametrize('mode', ['DELETE','WAL'])
def test_recover_interrupted_private_upload(tmp_path, after_main, mode):
    home, tree = tmp_path/'home', tmp_path/'released'
    home.mkdir(mode=0o700)
    tree.mkdir()
    run_phone(source('gh-v3.2.10rc4',tree), home, 'pair')
    def service(phase):
        subprocess.run(args(ROOT,home,phase), check=True, timeout=90, cwd=home, env=phone_env(home))
    with held(tree,home,'crash-'+mode) as (at, resume):
        at('writer-ready')
        if after_main:
            service('main')
        resume('writer-ready')
    # No SQLite open after death until the candidate's own cutover entry.
    root = home/'instance/state/mobile'
    if mode == 'DELETE':
        with (root/'mobile.sqlite3-journal').open('rb') as journal:
            assert journal.read(8) == bytes.fromhex('d9d505f920a163d7')
    else:
        assert (root/'mobile.sqlite3-wal').stat().st_size > 32 and (root/'mobile.sqlite3-shm').is_file()
    if not after_main:
        service('main')
    service('recover-upload')


def test_pair_staging_survives_process_death_without_duplicate_backups(tmp_path, tagged_device_seed):
    import shutil

    home = tmp_path/'home'
    home.mkdir(mode=0o700)
    seed = tagged_device_seed('empty-file')
    shutil.copytree(seed, home/'instance')
    private = home/'instance/state/mobile/mobile.sqlite3'
    assert private.is_file() and not private.samefile(seed/'state/mobile/mobile.sqlite3')
    def service(phase, status):
        assert subprocess.run(args(ROOT,home,'pair-copy-'+phase), timeout=60, cwd=home,
                              env=phone_env(home)).returncode == status
    service('prepare', 0)
    root = home/'instance/state/mobile'
    neighbor = root/'.pair-unrelated'
    neighbor.mkdir(mode=0o700)
    (neighbor/'keep').write_text('unrelated')
    service('interrupt', 73)
    with closing(sqlite3.connect(home/'instance/state/vibe.sqlite')) as db:
        def receipt():
            return json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])
        record = receipt()
        stage, baseline = root/record['stage'], root/('baseline-'+record['cut'])
        assert record['phase'] == 'sealed' and (stage/'private.sqlite3').is_file() and not baseline.exists()
        service('published', 74)
        import hashlib
        anchor = hashlib.sha256((baseline/'manifest').read_bytes()).hexdigest()
        assert receipt() == {**record,'manifest':anchor} and not stage.exists() and (baseline/'private.sqlite3').is_file()
        service('resume', 0)
        assert receipt()['phase'] == 'paired' and (neighbor/'keep').read_text() == 'unrelated'
        assert list(root.rglob('main.sqlite3')) == [baseline/'main.sqlite3']
        assert list(root.rglob('private.sqlite3')) == [baseline/'private.sqlite3']
