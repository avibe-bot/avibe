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

from tests.fixtures.control_files import complete, publish
from tests.fixtures.device_test_helpers import reap_child, reap_psutil_process
from tests.process_helpers import process_exited
from tests.fixtures.device_storage.released_health_days import seed_day
from tests.test_device_health_release_compat import ROOT, RELEASES, phone_env, run_phone, source

_PQ_POLL_TIMEOUT_SECONDS = 40.0


def isolated(host):
    if sys.platform != 'linux' or os.getuid() == 0 or len(host) != 3:
        raise RuntimeError('requires the dedicated non-root hosted Linux container')
    for ns, outer in zip(('pid', 'mnt', 'net'), host, strict=True):
        inner = os.readlink(f'/proc/self/ns/{ns}')
        if not outer.startswith(ns + ':[') or inner == outer or inner != os.readlink(f'/proc/1/ns/{ns}'):
            raise RuntimeError('host namespace or mismounted proc; refusing live discovery')
    if set(psutil.net_if_addrs()) != {'lo'} or Path('/var/run/docker.sock').exists():
        raise RuntimeError('requires only loopback, no host control socket')


def until(fn, label, timeout=_PQ_POLL_TIMEOUT_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(.05)
    raise AssertionError('timed out: ' + label)


def owned_child(stack, argv, **kw):
    child = subprocess.Popen(argv, **kw)
    stack.callback(reap_child, child)
    return child


def candidate(home, work, fault):
    from config import paths
    from config.v2_config import V2Config
    import main as service
    from vibe import device_cutover_handoff as handoff, runtime

    assert Path.home() == home and paths.get_sqlite_state_path() == home/'instance/state/vibe.sqlite'
    registry = paths.get_sqlite_state_path()
    def phase():
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            return json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])['phase']
    if fault in ('die-before-proof', 'waiting'):
        # Discovery belongs to the preparing service, not the private worker.
        # Do not let its fail-closed handling hide a missed injection or let an
        # unrelated WAITING satisfy the proof that *this* generation blocked it.
        raw_target = complete(work/'earlier-generation')
        assert raw_target is not None, 'earlier-generation control file incomplete'
        expected_role, target = raw_target.split()
        census = handoff.processes.discover
        def after_census(**kw):
            try:
                observed = census(**kw)
            except handoff.processes.CoverageUnknown as exc:
                blocker = exc.blocker.fields() if exc.blocker else None
                publish(work/'census-error', f'coverage unknown: {blocker}')
                raise
            if any(g.role == expected_role and g.pid == int(target) for g in observed):
                (work/'observed-earlier').touch()
                if fault == 'die-before-proof':
                    os._exit(72)  # Worker asked; no private-move authorization was sent.
            else:
                publish(work/'census-error', f'{expected_role} {target} absent from real census')
            return observed
        handoff.processes.discover = after_census
    if fault == 'die-after-main':
        prepare_main = service.prepare_sqlite_state
        def stop_after_main(config):
            prepare_main(config)
            assert phase() == 'uninspected'
            (work/'main-committed').touch()
            until((work/'release-holder').exists, 'independent tagged launcher acquired page gate')
            os._exit(73)
        service.prepare_sqlite_state = stop_after_main
    try:
        with service._shipping_preparation() as prepare:
            prepare(V2Config.load())
        if fault in ('die-before-proof', 'waiting') and not (work/'observed-earlier').exists():
            evidence = complete(work/'census-error')
            raise AssertionError((fault, evidence.strip() if evidence is not None else 'census not reached',
                                  prepare.device_storage.state))
        assert fault in ('ready', 'waiting'), f'fault did not terminate the candidate: {fault}'
        expected = fault
        assert prepare.device_storage.state == expected, (fault, prepare.device_storage)
        assert bool(getattr(prepare, 'device_staged_generation', None)) == (expected == 'ready')
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        assert phase() == ('paired' if expected == 'ready' else 'uninspected')
        (work/expected).touch()
        if expected == 'waiting':
            until((work/'checked').exists, 'parent verified waiting service and open gate')
    finally:
        runtime.release_service_instance_lock()


def snapshot(path, sealed=False):
    prefix = 'device_private_' if sealed else ''
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        return (db.execute(f'SELECT day,item,received_at FROM {prefix}health_days ORDER BY day').fetchall(),
                db.execute(f'SELECT device_seq FROM {prefix}devices ORDER BY id').fetchall(),
                db.execute(f'SELECT metric,synced_at FROM {prefix}metric_sync ORDER BY metric').fetchall())


def private_bytes(path):
    # Compare the released DB and durable journals without opening the store.
    return {p.name: p.read_bytes() for p in (path, Path(str(path)+'-wal'), Path(str(path)+'-journal')) if p.exists()}


def _main_only_retry(stack, work, holder, tree, home, released, port, private, phase_epoch, start_candidate):
    # Keep the exact tagged executable through its own teardown; never plant a PID.
    retry = work.parent/'resume'
    retry.mkdir()
    launch = '''from pathlib import Path
import os,sys,time
from vibe import runtime
w, tree = map(Path, sys.argv[1:])
assert Path(runtime.__file__).resolve().is_relative_to(tree)
with runtime.ui_start_exclusion(timeout_seconds=0):
    (w/'entered').touch()
while not (w/'exec').exists(): time.sleep(.05)
# -i with an empty, test-owned pipe keeps this same process at its exit
# boundary after main's real finally. No statements are sent to the pipe.
os.execv(sys.executable, [sys.executable, '-i', str(tree/'main.py')])
'''
    output = retry/'released-service.log'
    log = stack.enter_context(output.open('wb'))
    old = owned_child(stack, [sys.executable,'-c',launch,str(retry),str(tree)], cwd=home, env=released,
                      stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
    stack.callback(old.stdin.close)
    until((retry/'entered').exists, 'released launcher acquired admission without waiting')
    assert holder.poll() is None
    unchanged = private_bytes(private)
    (work/'release-holder').touch()
    assert holder.wait(timeout=15) == 73
    (retry/'exec').touch()
    stamp = phase_epoch()[1]
    def refused():
        assert old.poll() is None
        evidence = output.read_text(errors='replace')
        return ('Refusing SQLite migration' in evidence and stamp in evidence
                and 'SystemExit: 1' in evidence and '>>> ' in evidence)
    until(refused, 'released service refused committed stamp and finished teardown', timeout=60)
    assert (retry/'entered').exists()
    assert (tree/'main.py').as_posix() in psutil.Process(old.pid).cmdline()
    rt = home/'instance/runtime'
    assert not (rt/'vibe.pid').exists() or (rt/'vibe.pid').read_text().strip() != str(old.pid)
    # Separately keep the actual released listener refusal from the first run:
    # an unavailable route is not by itself evidence of epoch rejection.
    ui = '''from storage.migrations import IncompatibleDatabaseRevisionError
import sys
try:
    from vibe.ui_server import run_ui_server
    run_ui_server('127.0.0.1', int(sys.argv[1]))
except IncompatibleDatabaseRevisionError as exc:
    assert sys.argv[2] in str(exc), exc
    print('tagged cold page refused database revision:', sys.argv[2], flush=True)
else:
    raise AssertionError('released listener served a stamped registry')
'''
    subprocess.run([sys.executable, '-c', ui, str(port), stamp], cwd=home, env=released, check=True, timeout=60)
    with socket.socket() as sock:
        assert sock.connect_ex(('127.0.0.1',port)) != 0
    assert phase_epoch() == ('4',stamp) and not list(private.parent.glob('baseline-*'))
    publish(retry/'earlier-generation', f'service {old.pid}')
    fresh = start_candidate(stack, retry, 'waiting')
    until((retry/'waiting').exists, 'ordinary service started while released execution remains')
    assert old.poll() is None and fresh.poll() is None and private_bytes(private) == unchanged
    assert not list(private.parent.glob('baseline-*'))
    (retry/'checked').touch()
    assert fresh.wait(timeout=15) == 0
    old.stdin.close()  # EOF only. The released execution must actually exit.
    assert old.wait(timeout=10) == 0
    assert start_candidate(stack, retry, 'ready').wait(timeout=90) == 0
    print(f'{tree.name}: tagged admission open; cold database open refused {stamp}; ready after exit', flush=True)


def run_case(home, tree, root, crash, host, *, before_proof=False):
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
    released = {**env, 'PYTHONPATH': str(tree), 'VIBE_STARTUP_DEPENDENCY_RECONCILE': '0'}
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
                "\nwhile not (w/'finish').exists():\n"
                " if (w/'exercise').exists() and not (w/'exercised').exists():\n"
                "  from storage.mobile_store import MobileStore\n"
                "  store=MobileStore(existing_only=True); day=sys.argv[4]\n"
                "  item=store.read(['steps'],day,day,caller='released-P')['metrics']['steps']['items'][0]\n"
                "  assert item['day']==day and item['received_at']; dev=store.active_device()['id']\n"
                "  store.set_polling(dev,60); assert store.active_device()['polling_until']; store.clear_polling(dev)\n"
                "  (w/'exercised').touch()\n"
                " time.sleep(.05)\n")
        # A just-extracted checkout is not an established installed release:
        # discovery intentionally refuses to identify an entry changed within
        # the process-birth uncertainty window. Age setup BEFORE starting P;
        # no running launcher, service call or page lock is made to wait.
        from vibe.device_cutover_processes import _PATH_BIRTH_MARGIN
        entry = tree/'vibe/ui_server.py'
        until(lambda: time.time() - entry.stat().st_ctime > _PATH_BIRTH_MARGIN + 2, 'tagged install predates P')
        day = seed_day(home/'instance')
        p = owned_child(stack, [sys.executable,'-c',code,str(first),str(work),str(tree),day], cwd=home, env=released)
        assert psutil.Process(p.pid).create_time() - entry.stat().st_ctime > _PATH_BIRTH_MARGIN
        def request_ready(client):
            try:
                r = client.get('/api/csrf-token')
                return r.json()['csrf_token'] if r.status_code == 200 else None
            except httpx.TransportError:
                return None
        origin = f'http://127.0.0.1:{first}'
        with httpx.Client(base_url=origin, trust_env=False, timeout=3) as client:
            csrf = until(lambda: request_ready(client), 'released P CSRF')
            if before_proof:
                # A separate tagged home: a cold Q after the real main commit
                # is not a valid control for a serving Q from the old revision.
                unchanged = private_bytes(private)
                first_try = root/'before-proof'
                first_try.mkdir()
                publish(first_try/'earlier-generation', f'ui {p.pid}')
                assert start_candidate(stack, first_try, 'die-before-proof').wait(timeout=40) == 72
                assert (first_try/'observed-earlier').is_file()
                assert p.poll() is None and request_ready(client)
                assert phase_epoch()[0] == '4' and phase_epoch()[1] != before[1]
                assert private_bytes(private) == unchanged and snapshot(private) == original
                assert not list(private.parent.glob('baseline-*'))
                print(f'{tree.name}: serving P spanned candidate death before proof', flush=True)
                return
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
        reap_psutil_process(q, allow_zombie=True)  # only the verified child execution of this test's P; P is held alive so Q may remain zombie until P finishes
        until(lambda: process_exited(q), 'exact Q exit')
        for endpoint in (first,second):
            with socket.socket() as sock:
                assert sock.connect_ex(('127.0.0.1', endpoint)) != 0
        if crash:
            # Inject on the first upgrade of this tagged registry, not on a
            # second visit to an already committed main revision.
            (work/'finish').touch()
            assert p.wait(timeout=15) == 0 and phase_epoch() == before
            unchanged = private_bytes(private)
            holder = start_candidate(stack, work, 'die-after-main')
            until((work/'main-committed').exists, 'durable committed main before private admission')
            assert phase_epoch()[0] == '4' and phase_epoch()[1] != before[1]
            assert private_bytes(private) == unchanged and not list(private.parent.glob('baseline-*'))
            _main_only_retry(stack, work, holder, tree, home, released, first, private, phase_epoch, start_candidate)
        else:
            unchanged = private_bytes(private)
            publish(work/'earlier-generation', f'ui {p.pid}')
            c = start_candidate(stack, work, 'waiting')
            until((work/'waiting').exists, 'ordinary service started with unrecorded P still alive')
            assert c.poll() is None and p.poll() is None
            gate = ('from vibe import runtime; import sys; from pathlib import Path; '
                    'assert Path(runtime.__file__).resolve().is_relative_to(Path(sys.argv[1])); '
                    '\nwith runtime.ui_start_exclusion(timeout_seconds=0): pass')
            subprocess.run([sys.executable, '-c', gate, str(tree)], cwd=home, env=released, check=True, timeout=15)
            assert phase_epoch()[0] == '4' and phase_epoch()[1] != before[1]
            assert private_bytes(private) == unchanged and not list(private.parent.glob('baseline-*'))
            (work/'exercise').touch()
            until((work/'exercised').exists, 'tagged P read the original day and wrote polling state')
            assert snapshot(private) == original
            (work/'checked').touch()
            assert c.wait(timeout=15) == 0
            (work/'finish').touch()
            assert p.wait(timeout=15) == 0
            assert start_candidate(stack, work, 'ready').wait(timeout=90) == 0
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
                before = Path(scratch)/(release+'-before-proof')
                before.mkdir()
                run_case(before/'home',tree,before,False,host,before_proof=True)
                for crash in (False,True):
                    case = Path(scratch)/(release+('-recovery' if crash else '-normal'))
                    case.mkdir()
                    run_case(case/'home',tree,case,crash,host)
                    print(f'{case.name}: exact P/Q exit, state and ACK retained', flush=True)
    else:
        raise SystemExit('expected suite or candidate')
