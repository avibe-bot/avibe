"""A parse can be shared, not a mutable config or an authorization decision."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest

from config import paths, v2_config
from config.atomic_io import write_atomic
from config.v2_config import V2Config, update_config_fields
from vibe.network_position import BindingState, position_snapshot


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'one'))
    cfg = V2Config.default()
    cfg.remote_access.vibe_cloud.instance_kind = 'personal'
    cfg.ui.trusted_public_origins = ['https://example.test']
    cfg.save()
    return paths.get_config_path()


def test_one_parse_serves_detached_edits_and_immutable_network_readers(installed):
    with patch.object(v2_config, 'open_snapshot', wraps=v2_config.open_snapshot) as opened, patch.object(
        V2Config, '_recover_payload', wraps=V2Config._recover_payload,
    ) as parsed:
        first = V2Config.load()
        view, state = position_snapshot()
        assert state is BindingState.UNBOUND
        assert view is V2Config.read_network()
        first.ui.trusted_public_origins.append('unpublished')
        first.remote_access.vibe_cloud.instance_kind = 'organization'
        first.remote_access.vibe_cloud.session_secret = 'not-published'
        with patch.object(v2_config, 'write_atomic', side_effect=OSError('not saved')), pytest.raises(OSError):
            first.save()
        first.model_hub.agents.clear()
        second = V2Config.load()
        assert second.model_hub.agents and second.ui.trusted_public_origins == ['https://example.test']
        assert second.remote_access.vibe_cloud.instance_kind == 'personal'
        assert second.remote_access.vibe_cloud.session_secret == ''
        assert view.ui.trusted_public_origins == ('https://example.test',)
        with pytest.raises(AttributeError):
            view.remote_access.vibe_cloud.instance_kind = 'organization'
        with pytest.raises(TypeError):
            view.ui.trusted_public_origins[0] = 'other'
        paths.get_remote_binding_reset_path().touch()
        assert position_snapshot() == (view, BindingState.UNAVAILABLE)
        assert parsed.call_count == 1
        if os.name == 'posix':
            assert opened.call_count == 1


def test_secret_rotation_updates_only_caller_and_committed_revision(installed):
    from vibe.remote_access import rotate_session_secret

    caller = V2Config.load()
    previous = V2Config.read_network()
    with patch.object(v2_config, 'write_atomic', side_effect=OSError('not saved')), pytest.raises(OSError):
        rotate_session_secret(caller)
    assert not caller.remote_access.vibe_cloud.session_secret
    assert V2Config.read_network() is previous
    rotate_session_secret(caller)
    committed = V2Config.read_network()
    assert committed.remote_access.vibe_cloud.session_secret == caller.remote_access.vibe_cloud.session_secret
    assert committed.remote_access.vibe_cloud.session_secret and not previous.remote_access.vibe_cloud.session_secret


def test_other_home_external_replace_failure_and_repair(installed, tmp_path, monkeypatch):
    before = V2Config.read_network()
    stamp = installed.stat()
    replacement = installed.with_suffix('.new')
    replacement.write_bytes(installed.read_bytes().replace(b'https://example.test', b'https://changed.test'))
    assert replacement.stat().st_size == stamp.st_size
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    replacement.replace(installed)
    with patch.object(v2_config, 'open_snapshot', side_effect=PermissionError):
        assert position_snapshot() == (None, BindingState.UNAVAILABLE)
    assert V2Config.read_network().ui.trusted_public_origins == ('https://changed.test',)
    assert before.ui.trusted_public_origins == ('https://example.test',)
    with monkeypatch.context() as m:
        other = tmp_path / 'other'
        m.setenv('AVIBE_HOME', str(other))
        assert position_snapshot() == (None, BindingState.UNAVAILABLE)
        assert not other.exists()
        V2Config.default().save()
        assert V2Config.read_network().ui.trusted_public_origins == ()
    saved = installed.read_bytes()
    write_atomic(installed, b'{"unfinished":')
    broken = V2Config.read_network()
    assert broken.load_warnings and broken is not V2Config.read_network()
    assert position_snapshot()[1] is BindingState.UNAVAILABLE
    write_atomic(installed, saved)
    assert not V2Config.read_network().load_warnings
    assert position_snapshot()[1] is BindingState.UNBOUND


def test_late_reader_cannot_publish_old_config_under_new_stamp(installed):
    opened, release = Event(), Event()
    original = v2_config.open_snapshot

    def hold(path):
        handle = original(path)
        opened.set()
        assert release.wait(5)
        return handle

    with ThreadPoolExecutor(max_workers=1) as pool:
        with patch.object(v2_config, 'open_snapshot', hold):
            late = pool.submit(V2Config.load)
            assert opened.wait(5)
        try:
            update_config_fields(lambda cfg: setattr(cfg.ui, 'setup_port', 7654))
            assert V2Config.read_network().ui.setup_port == 7654
        finally:
            release.set()
        assert late.result().ui.setup_port == 5123
    assert V2Config.load().ui.setup_port == 7654


@pytest.mark.parametrize('degraded', [None, {'schema_version': 1, 'backends': {}}])
def test_uncached_missing_catalog_retries_before_edit(installed, monkeypatch, degraded):
    from vibe import backend_model_catalog

    legacy = json.loads(installed.read_bytes())
    del legacy['model_hub']['agents']['claude']['models']
    write_atomic(installed, json.dumps(legacy))
    with monkeypatch.context() as m:
        m.setattr(backend_model_catalog, '_read_catalog', lambda path: degraded)
        assert not V2Config.load().model_hub.agents['claude'].models
    update_config_fields(lambda cfg: setattr(cfg, 'language', 'zh'))
    assert json.loads(installed.read_bytes())['model_hub']['agents']['claude']['models']


@pytest.mark.parametrize(('section', 'field'), [('audio_asr', 'timeout_seconds'), ('ui', 'chat_message_font_size')])
def test_only_intact_network_with_recovery_evidence_is_reused(installed, section, field):
    original = json.loads(installed.read_bytes())
    original[section][field] = 'invalid'
    write_atomic(installed, json.dumps(original))
    with patch.object(v2_config, '_backup_config_file', return_value=None) as backup:
        assert V2Config.read_network() is not V2Config.read_network()
        assert backup.call_count == 2
    with patch.object(v2_config, '_backup_config_file', wraps=v2_config._backup_config_file) as backup:
        intact = V2Config.read_network()
        assert intact.load_warnings and intact is V2Config.read_network()
        assert backup.call_count == 1
        V2Config.load()  # A mutable read still retries recovery/evidence.
        assert backup.call_count == 2
    original['remote_access']['vibe_cloud']['backend_url'] = []
    write_atomic(installed, json.dumps(original))
    assert position_snapshot()[1] is BindingState.UNAVAILABLE
    assert V2Config.read_network() is not V2Config.read_network()


def test_read_cache_cannot_satisfy_startup_migration(installed):
    legacy = json.loads(installed.read_bytes())
    legacy['memory'] = {}
    write_atomic(installed, json.dumps(legacy))
    V2Config.read_network()
    V2Config.load()
    assert 'memory' in json.loads(installed.read_bytes())
    V2Config.load(persist_migrations=True)
    assert 'memory' not in json.loads(installed.read_bytes())


def test_warm_read_still_checks_symlinked_default_state(installed, tmp_path, monkeypatch):
    from storage import dev_state_guard, migrations

    monkeypatch.delenv(migrations.ALLOW_DEV_STATE_MIGRATION_ENV, raising=False)
    monkeypatch.setattr(migrations.Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(dev_state_guard, '_running_from_source_checkout', lambda: True)
    V2Config.read_network()
    (tmp_path / paths.AVIBE_HOME_DIRNAME).symlink_to(installed.parent.parent, target_is_directory=True)
    with pytest.raises(migrations.UnsafeDefaultStateMigrationError):
        V2Config.read_network()


def test_pickle_backed_load_returns_detached_copies_and_falls_back(installed, monkeypatch):
    first = V2Config.load()
    first.ui.chat_message_font_size = 99
    first.remote_access.vibe_cloud.backend_url = "https://mutated.invalid"

    second = V2Config.load()
    assert second.ui.chat_message_font_size != 99
    assert second.remote_access.vibe_cloud.backend_url != "https://mutated.invalid"

    v2_config._READ_REVISIONS.clear()
    monkeypatch.setattr(v2_config.pickle, "dumps", lambda *args, **kwargs: (_ for _ in ()).throw(TypeError("no pickle")))
    fallback = V2Config.load()
    fallback.ui.chat_message_font_size = 77
    assert V2Config.load().ui.chat_message_font_size != 77
