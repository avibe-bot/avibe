"""Device storage moves, retained publication, path aliases, and copied-home recovery."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
import sqlite3
import time

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as cut, device_empty_move, migrations, system_schedule_service
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.registry_positions import installed_head, seed_empty_predecessor
from tests.fake_pid_helpers import fake_pid
from tests.fixtures.device_test_helpers import measure_device_boundary, start_until_ready
from tests.test_device_legacy_cut import released_home
from vibe import device_cutover_handoff as handoff, runtime
from vibe.device_storage_state import UNUSABLE_KEY


def _install_worker_hook(monkeypatch, snippet: str) -> None:
    real_popen = handoff.subprocess.Popen
    marker = 'from vibe.device_cutover_handoff import _worker;_worker()'

    def hooked(cmd, *args, **kwargs):
        args_list = list(cmd)
        idx = args_list.index('-c') + 1
        assert marker in args_list[idx], args_list[idx]
        args_list[idx] = args_list[idx].replace(marker, snippet + '\n' + marker, 1)
        return real_popen(args_list, *args, **kwargs)

    monkeypatch.setattr(handoff.subprocess, 'Popen', hooked)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['empty', 'alarm', 'health', 'appeared', 'lost-health'])
def test_empty_move_or_guarded_start(tmp_path, monkeypatch, layout):
    import main
    if layout in ('health', 'lost-health', 'appeared'):
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair')
    else:
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
    registry = paths.get_sqlite_state_path()
    directory = registry.parent / 'mobile'
    private_before = None
    if layout == 'lost-health':
        directory.rename(tmp_path / 'preserved-health')
        with closing(sqlite3.connect(registry)) as db:
            assert db.execute('SELECT 1 FROM device_health_links').fetchone()
    if layout == 'appeared':
        # The competing first Health file comes from a real released writer. The
        # destination is a separate released, signed-in home with no association.
        kept = directory.rename(tmp_path / 'prior-private')
        private_before = ((kept / 'mobile.sqlite3').stat().st_ino, (kept / 'mobile.sqlite3').read_bytes())
        other = tmp_path / 'other'
        other.mkdir()
        released_home(other, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
        registry = paths.get_sqlite_state_path()
        directory = registry.parent / 'mobile'
        real_prepare_sqlite = main.prepare_sqlite_state
        appeared_once = []

        def appearance(cfg):
            report = real_prepare_sqlite(cfg)
            if not appeared_once:
                appeared_once.append(True)
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.rename(kept / 'mobile.sqlite3', directory / 'mobile.sqlite3')
            return report

        monkeypatch.setattr(main, 'prepare_sqlite_state', appearance)
    elif layout == 'health':
        private_before = ((directory / 'mobile.sqlite3').stat().st_ino, (directory / 'mobile.sqlite3').read_bytes())
    if layout == 'alarm':
        from tests.fixtures.registry_positions import parent_writer_context
        with parent_writer_context(monkeypatch, tmp_path):
            system_schedule_service.create_operation(session_id='source', instance_id='instance', operation_id='alarm-one',
                kind='alarm', title='One', time_zone='UTC', fire_at=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())
    if layout not in ('health', 'lost-health'):
        V2Config.default().save()
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute('SELECT count(*) FROM system_schedule_operations').fetchone()[0] == int(layout == 'alarm')
        assert db.execute('SELECT 1 FROM remote_device_sessions').fetchone()
    visible = handoff.processes.Generation(fake_pid(), '1234.5', 'ui')
    # Inventory models a persistent serving predecessor. Answer the listener
    # question for that generation only; never resolve the invented PID on the host.
    real_listener = handoff.processes.has_listener
    monkeypatch.setattr(handoff.processes, 'has_listener',
                        lambda generation: True if generation == visible else real_listener(generation))
    scans = []
    def inventory(**_):
        scans.append(visible)
        return {visible}
    monkeypatch.setattr(handoff.processes, 'discover', inventory)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    try:
        with measure_device_boundary(label=f'empty_move[{layout}]:blocked') as timing:
            with main._shipping_preparation() as prepare:
                prepare(V2Config.load())
        timing.assert_within_budget(context=f'empty_move[{layout}]:blocked')
        assert scans
        assert prepare.device_storage.state == 'waiting'
        assert prepare.device_storage.quiet is (layout == 'empty')
        assert not getattr(prepare, 'device_staged_generation', None)
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
            assert cut._phase(db)['phase'] == 'uninspected'
            assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
        if layout == 'empty':
            assert not (directory / 'mobile.sqlite3').exists()
        elif private_before is not None:
            private = directory / 'mobile.sqlite3'
            assert (private.stat().st_ino, private.read_bytes()) == private_before
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()

    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: set())
    try:
        if layout == 'lost-health':
            with measure_device_boundary(label=f'empty_move[{layout}]:unusable') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(V2Config.load())
            timing.assert_within_budget(context=f'empty_move[{layout}]:unusable')
            assert prepare.device_storage.state == 'unusable'
            assert not getattr(prepare, 'device_staged_generation', None)
            assert not (directory / 'mobile.sqlite3').exists()
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone()
                assert db.execute('SELECT 1 FROM device_health_links').fetchone()
        else:
            def _run_ready(attempt: int):
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
                with measure_device_boundary(label=f'empty_move[{layout}]:ready[{attempt}]') as retry_timing:
                    with main._shipping_preparation() as retry_prepare:
                        retry_prepare(V2Config.load())
                return retry_prepare, retry_timing

            prepare, _ = start_until_ready(
                _run_ready,
                label=f'empty_move[{layout}]:ready',
                registry=registry,
                private_path=directory / 'mobile.sqlite3',
                on_budget_exhausted=lambda _p, _t, _a: runtime.release_service_instance_lock(),
            )
            assert prepare.device_storage.state == 'ready'
            assert getattr(prepare, 'device_staged_generation', None)
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('BEGIN')
                assert cut._phase(db)['phase'] == 'paired'
                source = cut.open_paired_source(db)
                if layout == 'empty':
                    assert (directory / 'mobile.sqlite3').is_dir() and not (directory / 'device-v1.sqlite3').exists()
                    assert source.existing_store() is None
                elif layout == 'alarm':
                    assert source.private is None
                else:
                    assert source.private == directory / 'mobile.sqlite3'
                    assert source.file_identity[1] == private_before[0]
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('failure', ['busy', 'not-ready'])
def test_start_resumes_sealed_empty_move_after_image_refusal(tmp_path, monkeypatch, failure):
    import main

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()

    def start(*, expect_ready: bool = False):
        def _once(attempt: int):
            try:
                with measure_device_boundary(label=f'empty_move[{failure}]:attempt{attempt}') as timing:
                    with main._shipping_preparation() as prepare:
                        prepare(config)
                return prepare, timing
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()

        if expect_ready:
            prepare, _ = start_until_ready(_once, label=f'empty_move[{failure}]:ready', registry=registry)
            return prepare
        prepare, timing = _once(1)
        timing.assert_within_budget(context=f'empty_move[{failure}]:waiting')
        return prepare

    exc_snippet = (
        "raise _c.CutoverBusy('Historical device evidence is busy.')"
        if failure == 'busy'
        else "raise _c.CutoverNotReady('Historical device evidence could not be verified.')"
    )
    with monkeypatch.context() as broken:
        _install_worker_hook(
            broken,
            'from storage import device_cutover as _c\n'
            f'def _refuse(**_): {exc_snippet}\n'
            '_c.open_verified_image = _refuse',
        )
        first = start()
    assert first.device_storage.state == 'waiting'
    assert not getattr(first, 'device_staged_generation', None)
    with closing(SQLiteSessionsService(registry)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    with closing(sqlite3.connect(registry)) as db:
        record = cut._phase(db)
        unusable = db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is not None
    assert not unusable
    assert record['phase'] == 'sealed' and record['file'] is None
    assert 'manifest' not in record and record['stage'].startswith('.pair-' + record['cut'] + '-')
    mobile = registry.parent / 'mobile'
    assert {p.name for p in (mobile / record['stage']).iterdir()} == {'main.sqlite3', 'manifest'}
    assert (mobile / 'mobile.sqlite3' / record['cut']).is_file()
    second = start(expect_ready=True)
    assert second.device_storage.state == 'ready'
    assert getattr(second, 'device_staged_generation', None)
    with closing(sqlite3.connect(registry)) as db:
        after = cut._phase(db)
        assert after['phase'] == 'paired' and after['cut'] == record['cut']


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('edge', ['interrupted-main', 'interrupted-sealed', 'late-health'])
@pytest.mark.parametrize('retained', [False, True], ids=['exclusive', 'retained'])
def test_empty_move_after_writer_commit(tmp_path, monkeypatch, edge, retained, tagged_device_seed):
    import main
    from storage import mobile_store_file
    from storage.db import create_sqlite_engine
    from storage.device_cutover_admission import CutoverNotReady
    from storage.importer import ensure_sqlite_state
    from storage.registry_binding import RegistryBinding
    from tests.fixtures.device_moved_home import copy_released_empty_file

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    seed_empty_predecessor(registry, test_root=tmp_path)
    # The late file was initialized by the tagged writer, never by the candidate.
    staged = tmp_path / 'prior' / 'mobile.sqlite3'
    copy_released_empty_file(tagged_device_seed, staged, tmp_path)
    before = staged.read_bytes(), staged.stat().st_ino
    old = registry.parent / 'mobile' / 'mobile.sqlite3'
    if retained:
        def unsupported(*_):
            raise mobile_store_file.UnsupportedPublication('no no-replace rename')
        monkeypatch.setattr(mobile_store_file, 'rename_exclusive', unsupported)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)

    # Seed a committed rc1-style empty_move cut at phase='main' (or 'sealed').
    from tests.fixtures.registry_positions import parent_writer_context
    with parent_writer_context(monkeypatch, tmp_path, through_cut=True):
        alembic_cfg = migrations.alembic_config(registry)
        binding = RegistryBinding(registry)
        alembic_cfg.attributes['empty_move_binding'] = binding
        engine = create_sqlite_engine(registry)
        try:
            with engine.begin() as conn:
                if not conn.connection.driver_connection.in_transaction:
                    conn.exec_driver_sql('BEGIN IMMEDIATE')
                device_empty_move.seal_empty(conn, alembic_cfg, '20261201_0107', '20261201_0106')
                conn.exec_driver_sql("UPDATE alembic_version SET version_num='20261201_0107'")
        finally:
            engine.dispose()
    sealed_args = alembic_cfg.attributes['empty_move_record']
    if edge == 'interrupted-sealed':
        class Interrupted(BaseException):
            pass

        def stop(*_):
            raise Interrupted()

        with monkeypatch.context() as stopped:
            stopped.setattr(cut, '_publish_pair', stop)
            with pytest.raises(Interrupted):
                device_empty_move.finish_empty(binding, sealed_args)
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        expected_phase = 'sealed' if edge == 'interrupted-sealed' else 'main'
        seeded = cut._phase(db)
        assert seeded['phase'] == expected_phase and seeded.get('empty_move') is True
        assert ('publication' in seeded) is retained

    def start():
        try:
            with measure_device_boundary(label=f'empty_move[{edge}]:start') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(config)
            timing.assert_within_budget(context=f'empty_move[{edge}]:start')
            return prepare
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

    worker_lines = []
    if retained:
        worker_lines.extend([
            'from storage import mobile_store_file as _msf',
            "def _unsupported(*_): raise _msf.UnsupportedPublication('no no-replace rename')",
            '_msf.rename_exclusive = _unsupported',
        ])
    if edge == 'late-health':
        sidecars = {old.with_name(old.name + suffix): suffix.encode() for suffix in ('-wal', '-shm', '-journal')}
        worker_lines.extend([
            'from pathlib import Path',
            'from storage import device_cutover as _c, device_empty_move as _e',
            f'_staged = Path({str(staged)!r})',
            f'_old = Path({str(old)!r})',
            "def _appear():",
            '    _staged.rename(_old)',
            "    for _sfx in ('-wal', '-shm', '-journal'):",
            "        _old.with_name(_old.name + _sfx).write_bytes(_sfx.encode())",
        ])
        if retained:
            worker_lines.extend([
                '_orig_rename = Path.rename',
                'def _racing(src, dest):',
                "    if dest == _old and src.is_dir():",
                "        assert src.name == 'empty' and not _old.exists()",
                '        _appear()',
                '    return _orig_rename(src, dest)',
                'Path.rename = _racing',
            ])
        else:
            worker_lines.extend([
                '_orig_finish = _e.finish_empty',
                'def _late(binding, sealed):',
                "    assert not _old.exists()",
                '    _appear()',
                '    return _orig_finish(binding, sealed)',
                '_e.finish_empty = _late',
            ])
        _install_worker_hook(monkeypatch, '\n'.join(worker_lines))
        prepare = start()
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)
        assert (old.read_bytes(), old.stat().st_ino) == before
        assert {path: path.read_bytes() for path in sidecars} == sidecars
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        with closing(sqlite3.connect(registry)) as db:
            db.execute('BEGIN')
            assert cut._phase(db)['phase'] == 'paired'
            with pytest.raises(cut.StoredDeviceDefect):
                cut.completed_start_private_available(db)
            with pytest.raises(CutoverNotReady):
                cut.open_paired_source(db)
        return

    if worker_lines:
        _install_worker_hook(monkeypatch, '\n'.join(worker_lines))
    prepare = start()
    assert prepare.device_storage.state == 'ready'
    assert getattr(prepare, 'device_staged_generation', None)
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        record = cut._phase(db)
        assert record['phase'] == 'paired' and record['cut'] == seeded['cut']
        assert ('publication' in record) is retained
        assert cut.open_paired_source(db).existing_store() is None


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('boundary', ['sentinel-staged', 'sentinel-installed', 'before-registration', 'registered',
                                      'image-written', 'manifest-written', 'anchored', 'before-paired', 'paired'])
def test_retained_publication_survives_process_exit(tmp_path, monkeypatch, boundary):
    import subprocess
    import sys
    from pathlib import Path
    from storage.importer import ensure_sqlite_state
    from tests.test_device_health_release_compat import phone_env

    # Each invocation owns a new home. os._exit prevents Python context managers
    # from turning this into an orderly rollback/TemporaryDirectory cleanup.
    home = tmp_path / 'process-home'
    home.mkdir(mode=0o700)
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    V2Config.default().save()
    ensure_sqlite_state()
    code = '''
import os, sys
import main
from config.v2_config import V2Config
from core import device_channel_release
from vibe import device_cutover_handoff as h, runtime
edge = sys.argv[1]
h.processes.psutil.pids = lambda: [os.getpid()]
device_channel_release.SHIPS_V1 = True
worker_snippet = f"""
import os
from pathlib import Path
from storage import device_cutover as c, mobile_store_file as f
edge = {edge!r}
def point(name):
    if edge == name: os._exit(73)
def unsupported(*_): raise f.UnsupportedPublication('no exclusive rename')
f.rename_exclusive = unsupported
record, file_sync, directory_sync = c._record, c._fsync_file, c._fsync_directory
rename, capture = Path.rename, c._capture
def tracked_record(db, value):
    if value['phase'] == 'paired': point('before-paired')
    if value.get('stage') and 'manifest' not in value: point('before-registration')
    return record(db, value)
def tracked_file(path):
    file_sync(path)
    if path.parent.name.startswith('baseline-'):
        point({{'main.sqlite3':'image-written', 'manifest':'manifest-written'}}[path.name])
def tracked_dir(path):
    directory_sync(path)
    if path.name == 'empty' and path.parent.name.startswith('.device-seal-'): point('sentinel-staged')
def tracked_rename(src, dst):
    out = rename(src, dst)
    if dst.name == 'mobile.sqlite3' and src.name == 'empty': point('sentinel-installed')
    return out
def tracked_capture(*args):
    point('registered')
    return capture(*args)
c._record, c._fsync_file, c._fsync_directory = tracked_record, tracked_file, tracked_dir
Path.rename, c._capture = tracked_rename, tracked_capture
verify = c._verify_pair
def tracked_verify(*args, **kw):
    result = verify(*args, **kw)
    if kw.get('expected_manifest') and args[0].name.startswith('baseline-'): point('anchored')
    return result
c._verify_pair = tracked_verify
orig_verify_sealed = c.verify_sealed_source
def tracked_sealed(*args, **kw):
    out = orig_verify_sealed(*args, **kw)
    point('paired')
    return out
c.verify_sealed_source = tracked_sealed
"""
real_popen = h.subprocess.Popen
marker = 'from vibe.device_cutover_handoff import _worker;_worker()'
procs = []
def hooked(cmd, *args, **kwargs):
    args_list = list(cmd)
    idx = args_list.index('-c') + 1
    assert marker in args_list[idx]
    args_list[idx] = args_list[idx].replace(marker, worker_snippet + '\\n' + marker, 1)
    p = real_popen(args_list, *args, **kwargs)
    procs.append(p)
    return p
h.subprocess.Popen = hooked
try:
    with main._shipping_preparation() as prepare:
        prepare(V2Config.load())
    if edge == 'restart':
        assert prepare.device_storage.state == 'ready', prepare.device_storage
    else:
        assert prepare.device_storage.state == 'waiting', prepare.device_storage
        assert procs and procs[-1].returncode == 73, [p.returncode for p in procs]
        sys.exit(73)
finally:
    if runtime.current_process_owns_service_instance(): runtime.release_service_instance_lock()
'''
    root = Path(__file__).resolve().parents[1]
    def run(edge):
        return subprocess.run([sys.executable, '-B', '-c', code, edge], cwd=root, env=env,
                              timeout=60, check=False).returncode
    assert run(boundary) == 73
    registry = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(registry)) as db:
        before = cut._phase(db)
        assert before['publication'] == 'retained-baseline'
    assert run('restart') == 0
    with closing(sqlite3.connect(registry)) as db:
        db.execute('BEGIN')
        after = cut._phase(db)
        assert after['phase'] == 'paired' and after['cut'] == before['cut']
        for key in ('stage', 'manifest'):
            if key in before:
                assert after[key] == before[key]
        marker = registry.parent / 'mobile' / 'mobile.sqlite3' / after['cut']
        assert marker.is_file() and marker.read_bytes() == b''
        baseline = marker.parent.parent / after['stage']
        assert cut._digest(baseline / 'manifest') == after['manifest']
        assert not os.path.samefile(baseline, marker.parent)


@pytest.mark.no_sqlite_template
def test_ambiguous_empty_sentinel_rename_accepts_only_the_committed_marker(tmp_path, monkeypatch):
    import errno
    from pathlib import Path
    from storage import device_cutover as cut

    old = tmp_path / 'mobile.sqlite3'
    token = '1' * 32
    rename = Path.rename
    seen = []
    def ambiguous(stage, destination):
        assert destination == old and (stage / token).is_file()
        seen.append(stage.stat().st_ino)
        rename(stage, destination)
        raise OSError(errno.EIO, 'rename reply lost')
    monkeypatch.setattr(Path, 'rename', ambiguous)
    assert cut._absent(old, token, retained=True) is None
    assert seen == [old.stat().st_ino] and (old / token).read_bytes() == b''
    with pytest.raises((FileNotFoundError, cut.CutoverNotReady)):
        cut._absent(old, '2' * 32, retained=True)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('unavailable', [True, False], ids=['no-replace-unsupported', 'ordinary-io-error'])
def test_empty_publication_capability_at_service_start(tmp_path, monkeypatch, unavailable):
    import main
    from storage.compatibility import read_compatibility_epoch
    from storage.importer import ensure_sqlite_state

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    seed_empty_predecessor(registry, test_root=tmp_path)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    probe_log = tmp_path / 'probe-log'
    raise_line = (
        "raise _msf.UnsupportedPublication('no exclusive publication')"
        if unavailable
        else "raise PermissionError('directory probe denied')"
    )
    with monkeypatch.context() as patched:
        _install_worker_hook(
            patched,
            '\n'.join([
                'from pathlib import Path',
                'from storage import mobile_store_file as _msf',
                f'_log = Path({str(probe_log)!r})',
                'def _unsupported(src, dst):',
                "    with _log.open('a', encoding='utf-8') as _f: _f.write(str(dst.parent) + '\\n')",
                f'    {raise_line}',
                '_msf.rename_exclusive = _unsupported',
            ]),
        )
        for attempt in (1, 2):
            if unavailable and attempt == 2:
                # Model a later installation, not a synthesized paired database: keep the
                # installed cut and its actual receipt; append one real additive operation.
                import shutil
                graph = tmp_path / 'successor-graph'
                shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns('__pycache__'))
                (graph / 'versions' / 'successor.py').write_text(
                    f"from alembic import op\nrevision = '20991231_9999'\ndown_revision = {installed_head()!r}\n"
                    "MIGRATION_COMPATIBILITY = 'additive'\ndef upgrade():\n"
                    "    op.execute('CREATE TABLE fallback_successor(value INTEGER)')\n", encoding='utf-8')
                patched.setattr(migrations, 'alembic_dir', lambda: graph)
            try:
                if unavailable:
                    def _run_unavailable(n: int):
                        if runtime.current_process_owns_service_instance():
                            runtime.release_service_instance_lock()
                        with measure_device_boundary(label=f'empty_move:retained[{attempt}.{n}]') as t:
                            with main._shipping_preparation() as p:
                                p(config)
                        return p, t

                    prepare, _ = start_until_ready(
                        _run_unavailable,
                        label=f'empty_move:retained[{attempt}]',
                        registry=registry,
                        on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
                    )
                else:
                    with measure_device_boundary(label=f'empty_move:retry-rename[{attempt}]') as timing:
                        with main._shipping_preparation() as prepare:
                            prepare(config)
                    timing.assert_within_budget(context=f'empty_move:retry-rename[{attempt}]')
                ensure_sqlite_state()
                probes = probe_log.read_text(encoding='utf-8').splitlines() if probe_log.exists() else []
                assert len(probes) == (1 if unavailable else attempt)
                with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                    if unavailable:
                        assert prepare.device_storage.state == 'ready'
                        db.execute('BEGIN')
                        source = cut.open_paired_source(db)
                        record = cut._phase(db)
                        assert record['publication'] == 'retained-baseline' and record['phase'] == 'paired'
                        assert source.baseline.name == record['stage'] and source.existing_store() is None
                        assert cut._digest(source.baseline / 'manifest') == record['manifest']
                        assert read_compatibility_epoch(db) == 4
                        if attempt == 2:
                            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20991231_9999',)]
                            assert db.execute("SELECT name FROM sqlite_schema WHERE name='fallback_successor'").fetchone()
                    else:
                        assert prepare.device_storage.state == 'waiting'
                        assert not getattr(prepare, 'device_staged_generation', None)
                        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
                        assert read_compatibility_epoch(db) == 4
                        assert cut._phase(db)['phase'] == 'uninspected'
                        assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
    if unavailable:
        # The later build installed an additive revision; the installed reader now sees
        # an unknown stamp. Opening this pair must not restamp, migrate or read Health.
        from storage import backups
        from storage.device_migration_target import check_connection_cut
        before = registry.read_bytes()
        decision = migrations.preflight_for_write(registry)
        assert decision.compatible_open and decision.stored_revisions == frozenset({'20991231_9999'})
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            assert check_connection_cut(db, registry)
            cut.require_completed_main(db, path=registry)
            assert cut._phase(db)['phase'] == 'paired'
        assert backups._startup_sqlite_limit(registry) == 0
        assert registry.read_bytes() == before
        return
    try:
        def _run_final(n: int):
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            with measure_device_boundary(label=f'empty_move:final[{n}]') as t:
                with main._shipping_preparation() as p:
                    p(config)
            return p, t

        prepare, _ = start_until_ready(
            _run_final,
            label='empty_move:final',
            registry=registry,
            on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
        )
        assert prepare.device_storage.state == 'ready'
        with closing(sqlite3.connect(registry)) as db:
            db.execute('BEGIN')
            record = cut._phase(db)
            source = cut.open_paired_source(db)
            assert record['phase'] == 'paired'
            assert 'publication' not in record and record['stage'].startswith('.pair-' + record['cut'] + '-')
            assert source.baseline.name == 'baseline-' + record['cut']
            assert not (source.baseline.parent / record['stage']).exists()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('populated', [False, True], ids=['empty-released-store', 'alarm-and-days'])
def test_guarded_move_retains_baseline_without_exclusive_rename(tmp_path, monkeypatch, populated):
    from storage import backups, mobile_store_file
    from tests.fixtures.device_fresh_paired import started_pair

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair' if populated else 'pending-connect')
    main = paths.get_sqlite_state_path()
    old = main.parent / 'mobile' / 'mobile.sqlite3'
    inode = old.stat().st_ino
    with closing(sqlite3.connect(old.as_uri() + '?mode=ro', uri=True)) as db:
        days = db.execute('SELECT * FROM health_days').fetchall()
    assert bool(days) == populated
    if populated:
        from storage.agent_session_rows import create_agent_session_row
        from storage.db import get_cached_sqlite_engine
        from tests.fixtures.registry_positions import parent_writer_context
        with parent_writer_context(monkeypatch, tmp_path):
            with get_cached_sqlite_engine().begin() as conn:
                session = create_agent_session_row(conn, scope_id=None, session_anchor=None, agent_backend='fixture', workdir=str(tmp_path))
            system_schedule_service.create_operation(session_id=session, instance_id='instance', operation_id='retained-alarm',
                kind='alarm', title='One', time_zone='UTC', fire_at=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())
    def unsupported(*_):
        raise mobile_store_file.UnsupportedPublication('no exclusive publication')
    monkeypatch.setattr(mobile_store_file, 'rename_exclusive', unsupported)
    _install_worker_hook(
        monkeypatch,
        'from storage import mobile_store_file as _msf\n'
        "def _unsupported(*_): raise _msf.UnsupportedPublication('no exclusive publication')\n"
        '_msf.rename_exclusive = _unsupported',
    )
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as source:
        assert source.private == old and source.file_identity[1] == inode
        with source.mobile_store().transaction(read_only=True) as private:
            assert [tuple(r) for r in private.execute('SELECT * FROM health_days')] == days
        with closing(sqlite3.connect(main)) as db:
            record = cut._phase(db)
            assert 'empty_move' not in record and record['phase'] == 'paired'
            assert record['publication'] == 'retained-baseline' and source.baseline.name == record['stage']
            assert bool(db.execute(f'SELECT 1 FROM {cut.PREFIX}system_schedule_operations LIMIT 1').fetchone()) == populated
        before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in source.baseline.iterdir()}
    # Exercise the real pruning and temporary-probe cleanup entry points after releasing the service lock.
    stale = old.parent / '.publication-check-abcdefgh'
    stale.mkdir()
    (stale / 'src').mkdir()
    with pytest.raises(mobile_store_file.UnsupportedPublication):
        mobile_store_file.require_directory_publication(old.parent)
    assert not stale.exists()
    backups.prune_sqlite_startup_backups(main)
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as reopened:
        assert reopened == source
        assert {p.name: (p.stat().st_ino, p.read_bytes()) for p in reopened.baseline.iterdir()} == before


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['same-dir', 'cross-dir', 'selected-health', 'physical-health'])
def test_service_empty_move_checks_registry_alias_and_both_health_siblings(tmp_path, monkeypatch, layout, tagged_device_seed):
    import main
    from tests.fixtures.device_moved_home import copy_released_empty_file

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
    V2Config.default().save()
    selected = paths.get_sqlite_state_path()
    physical = ((selected.parent if layout == 'same-dir' else tmp_path / 'volume') / 'registry.sqlite')
    physical.parent.mkdir(exist_ok=True)
    selected.rename(physical)
    selected.symlink_to(physical)
    before = physical.stat().st_ino
    protected = layout.endswith('-health')
    if protected:
        private = (selected if layout == 'selected-health' else physical).parent / 'mobile' / 'mobile.sqlite3'
        copy_released_empty_file(tagged_device_seed, private, tmp_path)
        contents = private.read_bytes()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    if protected:
        from tests.fixtures.registry_positions import ordinary_parent_open, sqlite_file_snapshot
        private_before = sqlite_file_snapshot(private)
        # released_home already migrated and validated the tagged DB at its parent.
        # Renaming only the main file can leave that reader's empty sidecars at selected.
        with ordinary_parent_open(selected, unchanged=(selected, physical)):
            migrations.run_migrations(selected, move_empty=True)
        assert sqlite_file_snapshot(private) == private_before  # not opened, even for inspection
        assert private.read_bytes() == contents
        with closing(sqlite3.connect(selected.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
            assert not db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
    if layout != 'same-dir':
        # A cross-directory registry symlink has a second private sibling and is rejected before census.
        monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('cross-dir alias reached census'))
    try:
        if layout == 'same-dir':
            def _run_alias(n: int):
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
                with measure_device_boundary(label=f'empty_move[same-dir][{n}]') as t:
                    with main._shipping_preparation() as p:
                        p(V2Config.load())
                return p, t

            prepare, _ = start_until_ready(
                _run_alias,
                label='empty_move[same-dir]',
                registry=selected,
                on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
            )
        else:
            with measure_device_boundary(label=f'empty_move[{layout}]') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(V2Config.load())
            timing.assert_within_budget(context=f'empty_move[{layout}]')
        with closing(SQLiteSessionsService(selected)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        if layout == 'same-dir':
            assert prepare.device_storage.state == 'ready'
            with closing(sqlite3.connect(selected)) as db:
                db.execute('BEGIN')
                assert cut._phase(db)['phase'] == 'paired'
                assert cut.open_paired_source(db).existing_store() is None
        else:
            assert prepare.device_storage.state == 'unusable'
            assert not getattr(prepare, 'device_staged_generation', None)
            with closing(sqlite3.connect(selected.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
                assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
            if protected:
                assert private.read_bytes() == contents
            else:
                assert not (selected.parent / 'mobile').exists() and not (physical.parent / 'mobile').exists()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
    assert selected.is_symlink() and selected.stat().st_ino == physical.stat().st_ino == before


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['pending-blocker', 'pending-ui', 'protected-ui', 'protected-blocker', 'protected-local-blocker', 'pending-clean'])
def test_guarded_health_store_visibility_and_first_start(tmp_path, monkeypatch, layout):
    import main
    from vibe import restart_supervisor
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_cleanup import pair_health_install, phone
    from tests.test_device_health_consent import Phone
    from vibe.authorization import AuthorizationContext

    protected = layout.startswith('protected')
    phase = 'pair-local' if layout == 'protected-local-blocker' else 'pair' if protected else 'pending-connect'
    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', phase)
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    inode = private.stat().st_ino
    before_private = private.read_bytes()
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        if not protected:
            assert [db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in
                    ('devices', 'health_days', 'requests', 'pairings')] == [0, 0, 1, 1]
    config = V2Config.load()
    if layout.endswith('-blocker'):
        from vibe import instance_address
        # The installed reader never opens a released private file to decide
        # whether an unassociated installation has Health data.
        expected_health = (True, True) if layout == 'protected-blocker' else (None, True)
        from tests.fixtures.registry_positions import ordinary_parent_open
        for probe, expected in zip((instance_address._health_connected, instance_address._health_held), expected_health):
            with ordinary_parent_open(registry):
                assert probe() == expected
    restarts = []
    monkeypatch.setattr(restart_supervisor, 'schedule_restart', lambda **kw: restarts.append(kw))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    if layout == 'pending-clean':
        with started_pair(monkeypatch, config, test_root=tmp_path) as source:
            assert source.private == private and source.file_identity[1] == inode
        pair_health_install(config, monkeypatch)
        _, viewer, device = phone(config, 'new-phone')
        ctx = AuthorizationContext(is_remote=True, subject='owner', instance_id=config.remote_access.vibe_cloud.instance_id,
                                   instance_role='owner', instance_kind='personal')
        linked = Phone(viewer, device, ctx, paired=True).enroll()
        from core.handlers import devices
        from tests.test_device_health_service import connect
        grant = connect(linked, devices.invocation(), ['steps'])
        assert grant and not restarts
        return
    role = 'ui' if layout.endswith('-ui') else 'service'
    visible = handoff.processes.Generation(fake_pid(), '1234.5', role)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {visible})
    monkeypatch.setattr(handoff, '_BUDGET', 3.0)
    try:
        with measure_device_boundary(label=f'empty_move[{layout}]') as timing:
            with main._shipping_preparation() as prepare:
                prepare(config)
        timing.assert_within_budget(context=f'empty_move[{layout}]')
        assert prepare.device_storage.state == 'waiting'
        assert prepare.device_storage.quiet is (not protected)
        assert not getattr(prepare, 'device_staged_generation', None)
        assert private.stat().st_ino == inode and private.read_bytes() == before_private
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        with closing(sqlite3.connect(registry)) as db:
            from storage.compatibility import read_compatibility_epoch
            assert read_compatibility_epoch(db) == 4
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
            assert cut._phase(db)['phase'] == 'uninspected'
            assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
        assert not restarts
        if layout.endswith('-blocker'):
            assert (instance_address._health_connected(), instance_address._health_held()) == expected_health
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('kind,edge', [('empty','paired'), ('populated','paired'),
                                       ('populated','before-seal'), ('populated','in-seal'), ('populated','after-seal')])
def test_copied_home_resumes_its_cut(tmp_path, monkeypatch, tagged_device_seed, kind, edge):
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    from tests.fixtures.device_storage.released_health_days import seed_day
    from tests.test_device_health_release_compat import phone_env

    original, restored = tmp_path / 'original', tmp_path / 'restored'
    original.mkdir(mode=0o700)
    home = original / 'instance'
    day = ''
    if kind == 'populated':
        seed = tagged_device_seed('pair')
        day = seed_day(seed)
        shutil.copytree(seed, home)
    else:
        monkeypatch.setenv('AVIBE_HOME', str(home))
        V2Config.default().save()
    code = '''
import os, sqlite3, sys
from contextlib import closing
from pathlib import Path
import main
from config import paths
from config.v2_config import V2Config
from storage import device_cutover as cut
from storage.importer import ensure_sqlite_state
from vibe import device_cutover_handoff as handoff, runtime
edge, kind, operation, day = sys.argv[1:]
handoff.processes.psutil.pids = lambda: [os.getpid()]
worker_lines = []
if operation == 'move' and edge != 'paired':
    worker_lines.append(f"""
import os
from storage import device_cutover as cut
_commit = cut._commit_private
def _boundary(db, generation, guard):
    if {edge!r} == 'after-seal': _commit(db, generation, guard)
    if {edge!r} == 'in-seal':
        db.execute('PRAGMA cache_size=2')
        for _ in range(20):
            db.execute("INSERT INTO accesses(at,caller,operation,metrics) VALUES('0','spill','test',zeroblob(8192))")
        cut._seal_private(db, generation)
    os._exit(73)
cut._commit_private = _boundary
""")
if operation == 'restore':
    if edge == 'after-seal':
        worker_lines.append("""
import sys
from storage import device_cutover as cut
cut._seal_private = lambda *_: sys.exit('already committed seal was rewritten')
""")
    mount_shift = """
import os
from pathlib import Path
def _moved(fn):
    def _inspect(*args, **kw):
        st = fn(*args, **kw)
        fields = list(st)
        fields[2] += 10000
        return os.stat_result(fields, {k: getattr(st,k) for k in ('st_atime_ns','st_mtime_ns','st_ctime_ns')})
    return _inspect
os.stat, os.lstat, os.fstat = (_moved(f) for f in (os.stat, os.lstat, os.fstat))
if hasattr(Path(), '_accessor'):
    Path()._accessor.stat = os.stat
"""
    worker_lines.append(mount_shift)
    exec(mount_shift, globals())
    with paths.get_sqlite_state_path().open('rb') as fp:
        assert Path(fp.name).lstat().st_dev == os.fstat(fp.fileno()).st_dev
procs = []
if worker_lines:
    snippet = '\\n'.join(worker_lines)
    real_popen = handoff.subprocess.Popen
    marker = 'from vibe.device_cutover_handoff import _worker;_worker()'
    def hooked(cmd, *args, **kwargs):
        args_list = list(cmd)
        idx = args_list.index('-c') + 1
        assert marker in args_list[idx]
        args_list[idx] = args_list[idx].replace(marker, snippet + '\\n' + marker, 1)
        p = real_popen(args_list, *args, **kwargs)
        procs.append(p)
        return p
    handoff.subprocess.Popen = hooked
try:
    with main._shipping_preparation() as prepare:
        prepare(V2Config.load())
    if operation == 'move' and edge != 'paired':
        assert prepare.device_storage.state == 'waiting', prepare.device_storage
        assert procs and procs[-1].returncode == 73, [p.returncode for p in procs]
        sys.exit(73)
    assert prepare.device_storage.state == 'ready', prepare.device_storage
    ensure_sqlite_state()
    with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri()+'?mode=ro', uri=True)) as reg:
        reg.execute('BEGIN')
        assert cut._phase(reg)['phase'] == 'paired'
        src = cut.open_paired_source(reg)
        if kind == 'empty': assert src.existing_store() is None
        else:
            with src.mobile_store().transaction(read_only=True) as db:
                assert db.execute("SELECT item FROM health_days WHERE day=? AND metric='steps'", (day,)).fetchone()
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()
'''
    def start(root, operation):
        return subprocess.run([sys.executable, '-B', '-c', code, edge, kind, operation, day],
                              env=phone_env(root), cwd=Path(__file__).resolve().parents[1], timeout=90).returncode
    assert start(original, 'move') == (0 if edge == 'paired' else 73)
    if edge == 'in-seal':  # power loss inside the seal's own transaction: SQLite must settle the leftover
        with (home / 'state/mobile/mobile.sqlite3-journal').open('rb') as journal:
            assert journal.read(8) == bytes.fromhex('d9d505f920a163d7')
    subprocess.run(['cp','-a',str(original),str(restored)], check=True)
    assert not os.path.samefile(home / 'state/vibe.sqlite', restored / 'instance/state/vibe.sqlite')
    assert start(restored, 'restore') == 0
    if edge == 'in-seal':
        assert start(original, 'restart') == 0


@pytest.mark.no_sqlite_template
def test_lazy_ensure_on_existing_parent_stays_until_service_moves_empty_home(tmp_path, monkeypatch):
    from storage import db as factory
    from storage.compatibility import read_compatibility_epoch
    from storage.device_cutover import require_completed_main
    from storage.importer import ensure_sqlite_state
    from tests.fixtures.device_fresh_paired import started_pair

    home = tmp_path / 'ordinary-instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    migrations.run_migrations(registry, revision='20261201_0106')
    from tests.fixtures.registry_positions import ordinary_parent_open
    with ordinary_parent_open(registry, unchanged=(registry,), first_open=True):
        ensure_sqlite_state()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with ordinary_parent_open(registry, unchanged=(registry,)):
        ensure_sqlite_state()
    with ordinary_parent_open(registry, unchanged=(registry,)):
        migrations.run_migrations(registry)  # an explicit path alone does not opt in
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
        assert read_compatibility_epoch(db) == 3
        assert not db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
    assert not (registry.parent / 'mobile').exists()
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path) as source:
        assert source.existing_store() is None
    with closing(sqlite3.connect(registry)) as db:
        db.execute('BEGIN')
        require_completed_main(db, path=registry)
    assert (registry.parent / 'mobile' / 'mobile.sqlite3').is_dir()
    # A cold factory and then its optional writer must admit this exact moved file.
    alias = registry.with_name('selected.sqlite')
    alias.symlink_to(registry)
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: alias)
    try:
        with factory.get_cached_sqlite_engine().connect() as conn:
            assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() == installed_head()
        with factory.try_admitted_sqlite_writer() as conn:
            assert conn.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == 0
    finally:
        factory.dispose_cached_sqlite_engines(alias)
