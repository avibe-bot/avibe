"""A visible predecessor matters only if this home has device state to protect."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_empty_move, migrations, system_schedule_service
from tests.test_device_legacy_cut import released_home
from vibe import device_cutover_handoff as handoff, device_update_hold, runtime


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
    if layout == 'lost-health':
        directory.rename(tmp_path / 'preserved-health')
        with closing(sqlite3.connect(registry)) as db:
            assert db.execute('SELECT 1 FROM device_health_links').fetchone()
    if layout == 'appeared':
        # The competing first Health file comes from a real released writer. The
        # destination is a separate released, signed-in home with no association.
        import os
        kept = directory.rename(tmp_path / 'prior-private')
        other = tmp_path / 'other'
        other.mkdir()
        released_home(other, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
        registry = paths.get_sqlite_state_path()
        directory = registry.parent / 'mobile'
        original = device_empty_move.seal_empty
        def appearance(conn, *args):
            assert conn.connection.driver_connection.in_transaction
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.rename(kept / 'mobile.sqlite3', directory / 'mobile.sqlite3')
            return original(conn, *args)
        monkeypatch.setattr(device_empty_move, 'seal_empty', appearance)
    if layout == 'alarm':
        system_schedule_service.create_operation(session_id='source', instance_id='instance', operation_id='alarm-one',
            kind='alarm', title='One', time_zone='UTC', fire_at=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())
    if layout not in ('health', 'lost-health'):
        V2Config.default().save()
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute('SELECT count(*) FROM system_schedule_operations').fetchone()[0] == int(layout == 'alarm')
        assert db.execute('SELECT 1 FROM remote_device_sessions').fetchone()
    visible = handoff.processes.Generation(700000, '1234.5', 'service')
    scans = []
    def inventory(**_):
        scans.append(visible)
        return {visible}
    monkeypatch.setattr(handoff.processes, 'discover', inventory)
    monkeypatch.setattr(handoff, '_DRAIN_SECONDS', 0)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    try:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.load())
        if layout == 'empty':
            assert not scans and handoff.cut_state() == 'paired'
            assert not handoff._status_path().exists() and device_update_hold.update_hold() is None
            assert (directory / 'mobile.sqlite3').is_dir() and not (directory / 'device-v1.sqlite3').exists()
        else:
            assert scans and handoff.cut_state() == 'predecessor'
            assert handoff.local_status()['reason'] == 'waiting_for_previous_service'
            assert device_update_hold.update_hold() is not None
            with closing(sqlite3.connect(registry)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
                assert not db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
def test_start_resumes_sealed_empty_move_after_image_refusal(tmp_path, monkeypatch):
    import main
    from storage import device_cutover as cut

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()

    def start():
        try:
            with main._shipping_preparation() as prepare:
                prepare(config)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

    def refuse(**_):
        raise cut.CutoverNotReady('Historical device evidence could not be verified.')

    with monkeypatch.context() as broken:
        broken.setattr(cut, 'open_verified_image', refuse)
        with pytest.raises(cut.CutoverNotReady):
            start()
    with closing(sqlite3.connect(registry)) as db:
        record = cut._phase(db)
    assert record['phase'] == 'sealed' and record['empty_move'] and record['file'] is None
    assert 'manifest' not in record and record['stage'].startswith('.pair-' + record['cut'] + '-')
    mobile = registry.parent / 'mobile'
    assert {p.name for p in (mobile / record['stage']).iterdir()} == {'main.sqlite3', 'manifest'}
    assert (mobile / 'mobile.sqlite3' / record['cut']).is_file()
    start()
    assert handoff.cut_state() == 'paired'
    with closing(sqlite3.connect(registry)) as db:
        assert cut._phase(db)['cut'] == record['cut']


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('edge', ['interrupted-main', 'interrupted-sealed', 'late-health'])
@pytest.mark.parametrize('retained', [False, True], ids=['exclusive', 'retained'])
def test_empty_move_after_writer_commit(tmp_path, monkeypatch, edge, retained, tagged_device_seed):
    import main
    from storage import device_cutover as cut
    from storage.device_cutover_admission import CutoverNotReady
    from storage.importer import ensure_sqlite_state
    from tests.fixtures.device_moved_home import copy_released_empty_file

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    ensure_sqlite_state()
    # The late file was initialized by the tagged writer, never by the candidate.
    staged = tmp_path / 'prior' / 'mobile.sqlite3'
    copy_released_empty_file(tagged_device_seed, staged, tmp_path)
    before = staged.read_bytes(), staged.stat().st_ino
    old = registry.parent / 'mobile' / 'mobile.sqlite3'
    if retained:
        from storage import mobile_store_file
        def unsupported(*_):
            raise mobile_store_file.UnsupportedPublication('no no-replace rename')
        monkeypatch.setattr(mobile_store_file, 'rename_exclusive', unsupported)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unexpected census'))
    def start():
        try:
            with main._shipping_preparation() as prepare:
                prepare(config)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    if edge == 'late-health':
        from pathlib import Path
        sidecars = {old.with_name(old.name + suffix): suffix.encode() for suffix in ('-wal', '-shm', '-journal')}
        def appear():
            staged.rename(old)
            for path, data in sidecars.items():
                path.write_bytes(data)
        if retained:
            rename = Path.rename
            def racing(src, dest):
                if dest == old and src.is_dir():
                    assert src.name == 'empty' and not old.exists()
                    appear()
                return rename(src, dest)
            monkeypatch.setattr(Path, 'rename', racing)
        else:
            finish = device_empty_move.finish_empty
            def late(binding, sealed):
                assert handoff.cut_state() == 'main' and not old.exists()
                appear()
                return finish(binding, sealed)
            monkeypatch.setattr(device_empty_move, 'finish_empty', late)
        start()
        assert (old.read_bytes(), old.stat().st_ino) == before
        assert {path: path.read_bytes() for path in sidecars} == sidecars
        with closing(sqlite3.connect(registry)) as db:
            db.execute('BEGIN')
            assert not cut.completed_start_private_available(db)
            with pytest.raises(CutoverNotReady):
                cut.open_paired_source(db)
    else:
        class Interrupted(BaseException):
            pass
        def stop(*_):
            raise Interrupted()
        with monkeypatch.context() as stopped:
            if edge == 'interrupted-main':
                stopped.setattr(device_empty_move, 'finish_empty', stop)
            else:
                stopped.setattr(cut, '_publish_pair', stop)
            with pytest.raises(Interrupted):
                start()
        assert handoff.cut_state() == edge.split('-')[1]
        start()
        assert not handoff._status_path().exists()
    assert handoff.cut_state() == 'paired' and device_update_hold.update_hold() is None


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('boundary', ['sentinel-staged', 'sentinel-installed', 'before-registration', 'registered',
                                      'image-written', 'manifest-written', 'anchored', 'before-paired', 'paired'])
def test_retained_publication_survives_process_exit(tmp_path, monkeypatch, boundary):
    import os
    import subprocess
    import sys
    from pathlib import Path
    from storage import device_cutover as cut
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
from pathlib import Path
import main
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as c, mobile_store_file as f
from vibe import device_cutover_handoff as h, runtime
edge = sys.argv[1]
def point(name):
    if edge == name: os._exit(73)
def unsupported(*_): raise f.UnsupportedPublication('no exclusive rename')
def unexpected(**_): raise AssertionError('empty recovery entered census')
f.rename_exclusive = unsupported
h.processes.discover = unexpected
device_channel_release.SHIPS_V1 = True
record, file_sync, directory_sync = c._record, c._fsync_file, c._fsync_directory
rename, capture = Path.rename, c._capture
def tracked_record(db, value):
    if value['phase'] == 'paired': point('before-paired')
    if value.get('stage') and 'manifest' not in value: point('before-registration')
    return record(db, value)
def tracked_file(path):
    file_sync(path)
    if path.parent.name.startswith('baseline-'):
        point({'main.sqlite3':'image-written', 'manifest':'manifest-written'}[path.name])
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
try:
    with main._shipping_preparation() as prepare: prepare(V2Config.load())
    point('paired')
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
    from storage import mobile_store_file
    from storage.compatibility import read_compatibility_epoch
    from storage.importer import ensure_sqlite_state

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    ensure_sqlite_state()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unexpected census'))
    probes = []
    def unsupported(directory):
        probes.append(directory)
        if unavailable:
            raise mobile_store_file.UnsupportedPublication('no exclusive publication')
        raise PermissionError('directory probe denied')
    with monkeypatch.context() as patched:
        patched.setattr(mobile_store_file, 'rename_exclusive', lambda src, dst: unsupported(dst.parent))
        for attempt in (1, 2):
            if unavailable and attempt == 2:
                # Model a later installation, not a synthesized paired database: keep the
                # installed cut and its actual receipt; append one real additive operation.
                import shutil
                graph = tmp_path / 'successor-graph'
                shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns('__pycache__'))
                (graph / 'versions' / 'successor.py').write_text(
                    "from alembic import op\nrevision = '20991231_9999'\ndown_revision = '20261201_0107'\n"
                    "MIGRATION_COMPATIBILITY = 'additive'\ndef upgrade():\n"
                    "    op.execute('CREATE TABLE fallback_successor(value INTEGER)')\n", encoding='utf-8')
                patched.setattr(migrations, 'alembic_dir', lambda: graph)
            try:
                with main._shipping_preparation() as prepare:
                    prepare(config)
                ensure_sqlite_state()
                assert len(probes) == (1 if unavailable else attempt)
                with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                    if unavailable:
                        from storage import device_cutover as cut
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
                        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
                        assert read_compatibility_epoch(db) == 3
                        assert not db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
                assert not handoff._status_path().exists() and device_update_hold.update_hold() is None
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
        assert handoff.cut_state() == 'paired' and backups._startup_sqlite_limit(registry) == 0
        assert registry.read_bytes() == before
        return
    try:
        with main._shipping_preparation() as prepare:
            prepare(config)
        assert handoff.cut_state() == 'paired'
        with closing(sqlite3.connect(registry)) as db:
            from storage import device_cutover as cut
            db.execute('BEGIN')
            record = cut._phase(db)
            source = cut.open_paired_source(db)
            assert 'publication' not in record and record['stage'].startswith('.pair-' + record['cut'] + '-')
            assert source.baseline.name == 'baseline-' + record['cut']
            assert not (source.baseline.parent / record['stage']).exists()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('populated', [False, True], ids=['empty-released-store', 'alarm-and-days'])
def test_guarded_move_retains_baseline_without_exclusive_rename(tmp_path, monkeypatch, populated):
    from storage import backups, device_cutover as cut, mobile_store_file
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
        with get_cached_sqlite_engine().begin() as conn:
            session = create_agent_session_row(conn, scope_id=None, session_anchor=None, agent_backend='fixture', workdir=str(tmp_path))
        system_schedule_service.create_operation(session_id=session, instance_id='instance', operation_id='retained-alarm',
            kind='alarm', title='One', time_zone='UTC', fire_at=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())
    def unsupported(*_):
        raise mobile_store_file.UnsupportedPublication('no exclusive publication')
    monkeypatch.setattr(mobile_store_file, 'rename_exclusive', unsupported)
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
    from storage import device_cutover as cut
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
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('alias reached census'))
    if protected:
        migrations.run_migrations(selected, move_empty=True)
        assert private.read_bytes() == contents and handoff.cut_state() == 'predecessor'
    else:
        try:
            with main._shipping_preparation() as prepare:
                prepare(V2Config.load())
            assert handoff.cut_state() == 'paired'
            assert not handoff._status_path().exists() and device_update_hold.update_hold() is None
            with closing(sqlite3.connect(selected)) as db:
                db.execute('BEGIN')
                assert cut.open_paired_source(db).existing_store() is None
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    assert selected.is_symlink() and selected.stat().st_ino == physical.stat().st_ino == before


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['pending-blocker', 'pending-ui', 'protected-ui', 'protected-blocker', 'protected-local-blocker', 'pending-clean'])
def test_guarded_health_store_visibility_and_first_start(tmp_path, monkeypatch, layout):
    import main
    from vibe import device_start_messages, restart_supervisor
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
        assert (instance_address._health_connected(), instance_address._health_held()) == expected_health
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
    from tests.fake_pid_helpers import fake_pid
    visible = handoff.processes.Generation(fake_pid(), '1234.5', role)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {visible})
    monkeypatch.setattr(handoff, '_role_pids', lambda: {'ui': visible.pid if role == 'ui' else None, 'service': None})
    monkeypatch.setattr(handoff, '_DRAIN_SECONDS', 0)
    if not protected:
        monkeypatch.setattr(handoff, '_publish_status', lambda *a, **kw: pytest.fail('transient handoff status'))
    try:
        with main._shipping_preparation() as prepare:
            prepare(config)
        assert handoff.cut_state() == 'predecessor' and private.stat().st_ino == inode
        if layout.endswith('-blocker'):
            assert (instance_address._health_connected(), instance_address._health_held()) == expected_health
        with closing(sqlite3.connect(registry)) as db:
            from storage.compatibility import read_compatibility_epoch
            assert read_compatibility_epoch(db) == 3
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
        assert len(restarts) == int(protected and role == 'ui')
        assert handoff._status_path().exists() == protected
        assert bool(device_start_messages.format_handoff_message(handoff.local_status())) == protected
        assert bool(device_update_hold.update_hold()) == protected
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('seed_phase', ['empty-file', 'pair-local'])
def test_retained_service_waits_only_for_populated_home(tmp_path, monkeypatch, tagged_device_seed, seed_phase):
    import shutil
    from types import SimpleNamespace
    import main
    from tests.fake_pid_helpers import fake_pid
    from vibe import device_start_messages

    home = tmp_path / 'retained-home'
    shutil.copytree(tagged_device_seed(seed_phase), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile/mobile.sqlite3'
    before = private.stat().st_ino, private.read_bytes()
    retained = handoff.processes.Generation(fake_pid(), '1234.5', 'service')
    monkeypatch.setattr(handoff, 'previous_service', lambda: {retained})
    monkeypatch.setattr(handoff.processes, 'discover', lambda *, retained, **_: set(retained))
    monkeypatch.setattr(handoff.processes.Generation, 'exited', lambda _: False)
    clock = [100.0]
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda t: clock.__setitem__(0, clock[0] + t)))
    populated = seed_phase == 'pair-local'
    if not populated:
        V2Config.default().save()
    try:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.load())
        assert (clock[0] >= 100 + handoff._DRAIN_SECONDS) if populated else clock[0] == 100
        assert (private.stat().st_ino, private.read_bytes()) == before
        assert handoff.cut_state() == 'predecessor'
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
        assert handoff._status_path().exists() == populated
        assert bool(device_start_messages.format_handoff_message(handoff.local_status())) == populated
        assert bool(device_update_hold.update_hold()) == populated
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('kind,edge', [('empty','paired'), ('populated','paired'),
                                       ('populated','before-seal'), ('populated','in-seal'), ('populated','after-seal')])
def test_copied_home_resumes_its_cut(tmp_path, monkeypatch, tagged_device_seed, kind, edge):
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    from tests.test_device_health_release_compat import phone_env

    original, restored = tmp_path / 'original', tmp_path / 'restored'
    original.mkdir(mode=0o700)
    home = original / 'instance'
    if kind == 'populated':
        shutil.copytree(tagged_device_seed('pair'), home)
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
from vibe import device_cutover_handoff as handoff, device_update_hold
edge, kind, operation = sys.argv[1:]
handoff.processes.psutil.pids = lambda: [os.getpid()]
if operation == 'move' and edge != 'paired':
    commit = cut._commit_private
    def boundary(db, generation, guard):
        if edge == 'after-seal': commit(db, generation, guard)
        if edge == 'in-seal':
            db.execute('PRAGMA cache_size=2')
            for _ in range(20):  # spill dirty pages: the file itself changes under a hot journal
                db.execute("INSERT INTO accesses(at,caller,operation,metrics) VALUES('0','spill','test',zeroblob(8192))")
            cut._seal_private(db, generation)
        os._exit(73)
    cut._commit_private = boundary
if operation == 'restore':
    if edge == 'after-seal':
        cut._seal_private = lambda *_: sys.exit('already committed seal was rewritten')
    # Simulate the new mount number consistently in pathname and opened-handle pins.
    def moved(fn):
        def inspect(*args, **kw):
            st = fn(*args, **kw)
            fields = list(st)
            fields[2] += 10000
            return os.stat_result(fields, {k: getattr(st,k) for k in ('st_atime_ns','st_mtime_ns','st_ctime_ns')})
        return inspect
    os.stat, os.lstat, os.fstat = (moved(f) for f in (os.stat, os.lstat, os.fstat))
    # Python 3.10's Path retains the original os.stat on its accessor. Use
    # the simulated mount for Path.stat/lstat as well as the current fd.
    if hasattr(Path(), '_accessor'):
        Path()._accessor.stat = os.stat
    with paths.get_sqlite_state_path().open('rb') as fp:
        assert Path(fp.name).lstat().st_dev == os.fstat(fp.fileno()).st_dev
with main._shipping_preparation() as prepare: prepare(V2Config.load())
ensure_sqlite_state()
assert handoff.cut_state() == 'paired'
if operation == 'restore' and edge == 'paired':
    assert not handoff._status_path().exists() and device_update_hold.update_hold() is None
with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri()+'?mode=ro', uri=True)) as reg:
    reg.execute('BEGIN')
    src = cut.open_paired_source(reg)
    if kind == 'empty': assert src.existing_store() is None
    else:
        with src.mobile_store().transaction(read_only=True) as db:
            assert db.execute("SELECT item FROM health_days WHERE day='2026-11-17' AND metric='steps'").fetchone()
'''
    def start(root, operation):
        return subprocess.run([sys.executable, '-B', '-c', code, edge, kind, operation],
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
def test_lazy_ensure_stays_at_parent_until_service_moves_empty_home(tmp_path, monkeypatch):
    from storage import db as factory
    from storage.compatibility import read_compatibility_epoch
    from storage.device_cutover import require_completed_main
    from storage.importer import ensure_sqlite_state
    from tests.fixtures.device_fresh_paired import started_pair

    home = tmp_path / 'ordinary-instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    ensure_sqlite_state()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    ensure_sqlite_state()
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
            assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() == '20261201_0107'
        with factory.try_admitted_sqlite_writer() as conn:
            assert conn.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == 0
    finally:
        factory.dispose_cached_sqlite_engines(alias)
