"""Hosted-only release acceptance. Invoke as a module inside the isolated Linux job.

Pass the host's pid, mount and network namespace IDs as three arguments. Never
invoke on the working machine. This is intentionally not a default pytest item.
"""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import httpx
import psutil

from tests.test_device_health_release_compat import ROOT, RELEASES, phone_env, run_phone, source


def isolated(host):
    if sys.platform != 'linux' or os.getuid() == 0 or len(host) != 3:
        raise RuntimeError('requires the dedicated non-root hosted Linux container')
    for ns, outer in zip(('pid', 'mnt', 'net'), host, strict=True):
        inner = os.readlink(f'/proc/self/ns/{ns}')
        if not outer.startswith(ns + ':[') or inner == outer or inner != os.readlink(f'/proc/1/ns/{ns}'):
            raise RuntimeError('host namespace or mismounted proc; refusing live discovery')
    if set(psutil.net_if_addrs()) != {'lo'} or Path('/var/run/docker.sock').exists():
        raise RuntimeError('requires only loopback, no host control socket')


def until(fn, label, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(.05)
    raise AssertionError('timed out: ' + label)


def owned_child(stack, argv, **kw):
    child = subprocess.Popen(argv, **kw)
    def reap():
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)
    stack.callback(reap)
    return child


def candidate(home, work, fault):
    from config import paths
    from storage import migrations
    from tests.fixtures.device_handoff_graph import cut_graph
    from vibe import device_cutover_handoff as handoff, runtime

    assert Path.home() == home and paths.get_sqlite_state_path() == home/'instance/state/vibe.sqlite'
    trace = work/'storage-events'
    def audit(event, args):
        if event == 'sqlite3.connect' and '/state/mobile/' in str(args[0]):
            with trace.open('a') as log:
                log.write('private-connection\n')
    sys.addaudithook(audit)
    backup = migrations.create_sqlite_migration_backup
    def traced_copy(*args, **kwargs):
        with trace.open('a') as log:
            log.write('registry-backup\n')
        return backup(*args, **kwargs)
    migrations.create_sqlite_migration_backup = traced_copy
    if fault == 'die-before-proof':
        census = handoff.processes.discover
        def after_census(**kw):
            observed = census(**kw)
            assert any(g.role == 'ui' and g.pid == int((work/'serving-pid').read_text()) for g in observed)
            os._exit(72)  # Before any authorization; P remains the real, serving generation.
        handoff.processes.discover = after_census
    try:
        with cut_graph(work) as revision:
            with handoff.storage_start() as outcome:  # No fallback to an unguarded migration.
                if not isinstance(outcome, handoff.GuardHeld):
                    blocker = getattr(outcome, 'last_observed_blocker', None)
                    print(json.dumps({'outcome': type(outcome).__name__, 'reason': getattr(outcome, 'reason', None),
                                      'last_observed_blocker': blocker.fields() if blocker else None}), flush=True)
                    raise AssertionError('candidate did not acquire the storage guard')
                if fault != 'resume':
                    migrations.run_migrations(revision=revision)
                    assert handoff.cut_state() == 'main'
                if fault == 'die-after-main':
                    (work/'main-committed').touch()
                    until((work/'release-holder').exists, 'queued launch before injected exit')
                    os._exit(73)  # outer Alembic transaction and stamp have actually committed
            assert handoff.cut_state() == 'paired'
    finally:
        runtime.release_service_instance_lock()


def snapshot(path, sealed=False):
    prefix = 'device_private_' if sealed else ''
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        return (db.execute(f'SELECT day,item,received_at FROM {prefix}health_days ORDER BY day').fetchall(),
                db.execute(f'SELECT device_seq FROM {prefix}devices ORDER BY id').fetchall(),
                db.execute(f'SELECT metric,synced_at FROM {prefix}metric_sync ORDER BY metric').fetchall())


def _main_only_retry(stack, work, holder, tree, home, released, port, private, phase_epoch, start_candidate):
    # Never try to make a tagged writer survive the main commit. Queue a
    # launcher on the actual released gate after the commit, while it is still
    # held. No PID record or receipt is planted to steer recovery.
    retry = work.parent/'resume'
    retry.mkdir()
    launch = '''from pathlib import Path
import os,sys
from vibe import runtime
from storage.lock import MigrationLockTimeout
w, tree = map(Path, sys.argv[1:])
assert Path(runtime.__file__).resolve().is_relative_to(tree)
try:
    with runtime.ui_start_exclusion(timeout_seconds=0):
        raise AssertionError('first candidate released admission early')
except MigrationLockTimeout:
    (w/'queued').touch()
with runtime.ui_start_exclusion(timeout_seconds=45):
    (w/'entered').touch()
# -i with an empty, test-owned pipe keeps this same process at its exit
# boundary after main's real finally. No statements are sent to the pipe.
os.execv(sys.executable, [sys.executable, '-i', str(tree/'main.py')])
'''
    output = retry/'released-service.log'
    log = stack.enter_context(output.open('wb'))
    old = owned_child(stack, [sys.executable,'-c',launch,str(retry),str(tree)], cwd=home, env=released,
                      stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
    stack.callback(old.stdin.close)
    until((retry/'queued').exists, 'released launch observed closed admission')
    assert not (retry/'entered').exists() and holder.poll() is None
    (work/'release-holder').touch()
    assert holder.wait(timeout=15) == 73
    def refused():
        assert old.poll() is None
        evidence = output.read_text(errors='replace')
        return ('Refusing SQLite migration' in evidence and 'handoff_local_cut' in evidence
                and 'SystemExit: 1' in evidence and '>>> ' in evidence)
    until(refused, 'released service refused committed stamp and finished teardown', timeout=60)
    assert (retry/'entered').exists()
    assert (tree/'main.py').as_posix() in psutil.Process(old.pid).cmdline()
    rt = home/'instance/runtime'
    assert not (rt/'vibe.pid').exists() or (rt/'vibe.pid').read_text().strip() != str(old.pid)
    # Separately keep the actual released listener refusal from the first run:
    # an unavailable route is not by itself evidence of epoch rejection.
    ui = '''from vibe.ui_server import run_ui_server
from storage.migrations import IncompatibleDatabaseRevisionError
import sys
try:
    run_ui_server('127.0.0.1', int(sys.argv[1]))
except IncompatibleDatabaseRevisionError as exc:
    assert 'handoff_local_cut' in str(exc)
else:
    raise AssertionError('released listener served a stamped registry')
'''
    subprocess.run([sys.executable, '-c', ui, str(port)], cwd=home, env=released, check=True, timeout=60)
    with socket.socket() as sock:
        assert sock.connect_ex(('127.0.0.1',port)) != 0
    assert phase_epoch() == ('4','handoff_local_cut') and not list(private.parent.glob('baseline-*'))
    fresh = start_candidate(stack, retry, 'resume')
    def waiting():
        assert fresh.poll() is None and old.poll() is None
        record = json.loads((rt/'device-handoff.json').read_text())
        return (record.get('writer_pid'),record.get('reason'),record.get('pid')) == (
            fresh.pid,'waiting_for_previous_service',old.pid)
    until(waiting, 'fresh candidate rediscovered the refused released execution')
    assert not (retry/'storage-events').exists() and not list(private.parent.glob('baseline-*'))
    old.stdin.close()  # EOF only. The released execution must actually exit.
    assert old.wait(timeout=10) == 0
    assert fresh.wait(timeout=90) == 0 and (retry/'storage-events').is_file()
    print(f'{tree.name}: queued release refused stamp; recovery waited for OS exit', flush=True)


def run_case(home, tree, root, crash, host):
    home.mkdir(mode=0o700)
    run_phone(tree, home, 'pair')  # tagged pairing/manifest/upload and committed ACK 20
    main = home/'instance/state/vibe.sqlite'
    private = main.parent/'mobile/mobile.sqlite3'
    original = snapshot(private)
    assert len(original[0]) == 1 and original[1] == [(20,)] and original[2]
    env = phone_env(home)
    env.update(XDG_RUNTIME_DIR=str(home/'run'), TMPDIR=str(home/'tmp'), PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
    for key in ('XDG_RUNTIME_DIR','TMPDIR'):
        Path(env[key]).mkdir(mode=0o700)
    released = {**env, 'PYTHONPATH': str(tree)}
    def phase_epoch():
        with closing(sqlite3.connect(main.as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            return (db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone()[0],
                    db.execute('SELECT version_num FROM alembic_version').fetchone()[0])
    before = phase_epoch()
    assert before[0] == '3'
    def start_candidate(stack, work, fault):
        return owned_child(stack, [sys.executable,'-m','tests.fixtures.device_handoff_pq','candidate',*host,
                                   str(home),str(work),fault], cwd=home, env={**env,'PYTHONPATH':str(ROOT)})

    fault = 'die-after-main' if crash else 'ordinary'
    work = root/'initial'
    work.mkdir()
    with ExitStack() as stack:
        def port():
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                return sock.getsockname()[1]
        first, second = port(), port()
        assert first != second and 5123 not in (first,second)
        # Use actual tagged config/route/CSRF. No auth, gate or discovery patches.
        subprocess.run([sys.executable, '-c',
            "from config.v2_config import V2Config; import sys; c=V2Config.load(); "
            "c.remote_access.vibe_cloud.enabled=False; c.ui.setup_host='127.0.0.1'; "
            "c.ui.setup_port=int(sys.argv[1]); c.save()", str(first)],
            cwd=home, env=released, check=True, timeout=15)
        # The only extension is P's exit barrier AFTER the released UI has
        # returned. The released reload itself launches Q and publishes both records.
        code = ("from vibe.ui_server import run_ui_server; import sys,time; from pathlib import Path; "
                "assert Path(sys.modules['vibe.ui_server'].__file__).resolve().is_relative_to(Path(sys.argv[3])); "
                "run_ui_server('127.0.0.1',int(sys.argv[1])); w=Path(sys.argv[2]); (w/'draining').touch(); "
                "\nwhile not (w/'finish').exists(): time.sleep(.05)\n")
        p = owned_child(stack, [sys.executable,'-c',code,str(first),str(work),str(tree)], cwd=home, env=released)
        def request_ready(client):
            try:
                r = client.get('/api/csrf-token')
                return r.json()['csrf_token'] if r.status_code == 200 else None
            except httpx.TransportError:
                return None
        origin = f'http://127.0.0.1:{first}'
        with httpx.Client(base_url=origin, trust_env=False, timeout=3) as client:
            csrf = until(lambda: request_ready(client), 'released P CSRF')
            if crash:
                first_try = root/'before-proof'
                first_try.mkdir()
                (first_try/'serving-pid').write_text(str(p.pid))
                assert start_candidate(stack, first_try, 'die-before-proof').wait(timeout=40) == 72
                assert p.poll() is None and request_ready(client)
                assert phase_epoch() == before and not (first_try/'storage-events').exists()
                assert not list(private.parent.glob('baseline-*'))
                print(f'{tree.name}: serving P spanned candidate death before proof', flush=True)
            response = client.post('/api/ui/reload', headers={'Origin':origin,'X-Vibe-CSRF-Token':csrf},
                                   json={'host':'127.0.0.1','port':second})
            assert response.status_code == 200 and response.json()['ok']
        until((work/'draining').exists, 'P retired sockets')
        rt = home/'instance/runtime'
        qid = int((rt/'vibe-ui.pid').read_text())
        assert qid != p.pid and json.loads((rt/'status.json').read_text())['ui_pid'] == qid
        q = psutil.Process(qid)
        assert q.ppid() == p.pid and q.environ().get('AVIBE_HOME') == str(home/'instance')
        assert q.environ().get('PYTHONPATH') == str(tree) and 'run_ui_server' in q.cmdline()[2]
        with httpx.Client(base_url=f'http://127.0.0.1:{second}', trust_env=False, timeout=3) as client:
            until(lambda: request_ready(client), 'released Q serving')
        q.terminate()  # only the verified child execution of this test's P
        until(lambda: not q.is_running() or q.status() == psutil.STATUS_ZOMBIE, 'exact Q exit')
        for endpoint in (first,second):
            with socket.socket() as sock:
                assert sock.connect_ex(('127.0.0.1', endpoint)) != 0
        c = start_candidate(stack, work, fault)
        def waiting():
            assert c.poll() is None and p.poll() is None
            try:
                record = json.loads((rt/'device-handoff.json').read_text())
            except FileNotFoundError:
                return False
            return (record.get('writer_pid'),record.get('reason'),record.get('pid')) == (
                c.pid,'waiting_for_previous_ui',p.pid)
        until(waiting, 'same candidate waiting for unrecorded P')
        from storage.lock import MigrationFileLock, MigrationLockTimeout
        try:
            with MigrationFileLock(rt/'ui-start.lock',timeout_seconds=0):
                raise AssertionError('UI admission is open')
        except MigrationLockTimeout:
            pass
        assert not (work/'storage-events').exists() and not list(private.parent.glob('baseline-*'))
        assert phase_epoch() == before
        (work/'finish').touch()
        assert p.wait(timeout=15) == 0
        if crash:
            until((work/'main-committed').exists, 'guarded durable main commit')
            assert phase_epoch() == ('4','handoff_local_cut') and not list(private.parent.glob('baseline-*'))
            _main_only_retry(stack, work, c, tree, home, released, first, private, phase_epoch, start_candidate)
        else:
            assert c.wait(timeout=90) == 0
        assert (work/'storage-events').is_file()
    baseline, = private.parent.glob('baseline-*/private.sqlite3')
    assert snapshot(private, True) == original
    with closing(sqlite3.connect(baseline.as_uri()+'?mode=ro', uri=True)) as db:
        assert db.execute('SELECT count(*) FROM devices').fetchone() == (1,)
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='device_private_health_days'").fetchone()


if __name__ == '__main__':
    mode, *args = sys.argv[1:]
    host = args[:3]
    isolated(host)
    if mode == 'candidate':
        candidate(Path(args[3]), Path(args[4]), args[5])
    elif mode == 'suite':
        with tempfile.TemporaryDirectory(dir='/tmp',prefix='handoff-pq-') as scratch:
            for release in RELEASES:
                # No missing-tag skips in the explicit release gate.
                subprocess.run(['git','cat-file','-e',release+'^{commit}'],cwd=ROOT,check=True)
                tree = Path(scratch)/release
                tree.mkdir()
                source(release,tree)
                for crash in (False,True):
                    case = Path(scratch)/(release+('-recovery' if crash else '-normal'))
                    case.mkdir()
                    run_case(case/'home',tree,case,crash,host)
                    print(f'{case.name}: exact P/Q exit, state and ACK retained', flush=True)
    else:
        raise SystemExit('expected suite or candidate')
