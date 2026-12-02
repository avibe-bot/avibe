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
@pytest.mark.parametrize('edge', ['interrupted-main', 'interrupted-sealed', 'late-health'])
def test_empty_move_after_writer_commit(tmp_path, monkeypatch, edge):
    import main
    from storage import device_cutover as cut
    from storage.device_cutover_admission import CutoverNotReady
    from storage.importer import ensure_sqlite_state
    from storage.mobile_store import MobileStore

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    config = V2Config.default()
    config.save()
    registry = paths.get_sqlite_state_path()
    ensure_sqlite_state()
    # Arrange the late input with the released opener before enabling the switch.
    staged = tmp_path / 'prior' / 'mobile.sqlite3'
    MobileStore(staged)
    before = staged.read_bytes(), staged.stat().st_ino
    old = registry.parent / 'mobile' / 'mobile.sqlite3'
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
        finish = device_empty_move.finish_empty
        def late(binding, sealed):
            assert handoff.cut_state() == 'main' and not old.exists()
            staged.rename(old)
            return finish(binding, sealed)
        monkeypatch.setattr(device_empty_move, 'finish_empty', late)
        start()
        assert (old.read_bytes(), old.stat().st_ino) == before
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
def test_unsupported_empty_publication_starts_at_parent_and_retries(tmp_path, monkeypatch):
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
        raise mobile_store_file.UnsupportedPublication('no exclusive publication')
    with monkeypatch.context() as unavailable:
        unavailable.setattr(mobile_store_file, 'require_directory_publication', unsupported)
        for attempt in (1, 2):
            try:
                with main._shipping_preparation() as prepare:
                    prepare(config)
                ensure_sqlite_state()
                assert len(probes) == attempt
                with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                    assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
                    assert read_compatibility_epoch(db) == 3
                    assert not db.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
                assert not handoff._status_path().exists() and device_update_hold.update_hold() is None
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
    try:
        with main._shipping_preparation() as prepare:
            prepare(config)
        assert handoff.cut_state() == 'paired'
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['same-dir', 'cross-dir', 'selected-health', 'physical-health'])
def test_service_empty_move_checks_registry_alias_and_both_health_siblings(tmp_path, monkeypatch, layout):
    import main
    from storage import device_cutover as cut
    from storage.mobile_store import MobileStore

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
        MobileStore(private)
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
@pytest.mark.parametrize('layout', ['pending-blocker', 'pending-ui', 'protected-ui', 'protected-blocker', 'pending-clean'])
def test_guarded_health_store_visibility_and_first_start(tmp_path, monkeypatch, layout):
    import main
    from vibe import device_start_messages, restart_supervisor
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_cleanup import pair_health_install, phone
    from tests.test_device_health_consent import Phone
    from vibe.authorization import AuthorizationContext

    protected = layout.startswith('protected')
    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair' if protected else 'pending-connect')
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    inode = private.stat().st_ino
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        if not protected:
            assert [db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in
                    ('devices', 'health_days', 'requests', 'pairings')] == [0, 0, 1, 1]
    config = V2Config.load()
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
