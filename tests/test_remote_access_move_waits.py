"""Who comes from a version that cannot open the moved form is moved after a week, so that going back works until then."""
from pathlib import Path
import time

import pytest

import main
from config import paths
from config.v2_config import V2Config
from tests.test_remote_system_credentials import paired  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from tests.test_system_secrets_migration import owner  # noqa: F401
from vibe import runtime, system_secrets as system

pytestmark = pytest.mark.waits_to_move
WEEK = 7 * 24 * 3600


@pytest.fixture
def ready(owner, paired, monkeypatch):
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", True)
    runtime.mark_service_instance_started()
    return paired


def _moved():
    return V2Config.load().remote_access.vibe_cloud.has_sealed_credentials()


def _later(monkeypatch, seconds):
    now = time.time()
    monkeypatch.setattr(system.time, "time", lambda: now + seconds)


def test_an_upgraded_home_moves_a_week_after_its_first_start(ready, monkeypatch):
    before = paths.get_config_path().read_bytes()
    assert system.maintain_config_credentials() and system.maintain_config_credentials()
    assert paths.get_config_path().read_bytes() == before and not paths.get_remote_access_key_dir().exists()

    _later(monkeypatch, WEEK - 60)
    assert system.maintain_config_credentials() and not _moved()

    _later(monkeypatch, 120)
    assert system.maintain_config_credentials() and _moved()


def _run_once(*, older=False, killed=False):
    """A service of this home starts and ends: of this version, or of one that knows nothing of the move."""
    runtime.release_service_instance_lock()
    lock = runtime.get_service_lock_path()
    if older:
        lock.write_text('{"pid": 1, "avibe_version": "3.2.14", "phase": "running"}' if killed else "")
        return
    runtime.acquire_service_instance_lock()
    runtime.mark_service_instance_started()
    if killed:
        record = lock.read_text()
        runtime.release_service_instance_lock()
        lock.write_text(record)
        runtime.acquire_service_instance_lock()
        runtime.mark_service_instance_started()


@pytest.mark.parametrize("killed", [True, False])
@pytest.mark.parametrize("older", [True, False])
def test_the_week_begins_anew_after_a_version_that_cannot_read_it(ready, monkeypatch, older, killed):
    assert system.maintain_config_credentials()
    _later(monkeypatch, 5 * 24 * 3600)
    _run_once(older=older, killed=killed)
    if older:
        _run_once()

    assert system.maintain_config_credentials() and not _moved()
    left = system._move_from() - system.time.time()
    assert abs(left - (WEEK if older else 2 * 24 * 3600)) < 60


def test_a_date_that_cannot_be_taken_back_does_not_stop_the_start(ready, monkeypatch):
    assert system.maintain_config_credentials()
    _run_once(older=True)
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path == paths.get_remote_access_move_path():
            raise PermissionError(1, "refused", str(path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    runtime.acquire_service_instance_lock()
    assert runtime.current_process_owns_service_instance()


def test_a_secret_renewed_in_that_week_moves_with_the_others(ready, monkeypatch):
    from vibe import remote_access

    assert system.maintain_config_credentials()
    remote_access.rotate_session_secret(V2Config.load())
    assert not _moved() and V2Config.load().remote_access.vibe_cloud.session_secret

    _later(monkeypatch, WEEK + 60)
    assert system.maintain_config_credentials() and _moved()


def test_a_clock_set_back_does_not_make_a_moved_binding_wait_again(ready, monkeypatch):
    from vibe import remote_access

    assert system.maintain_config_credentials()
    with monkeypatch.context() as later:
        _later(later, WEEK + 60)
        assert system.maintain_config_credentials() and _moved()
        assert system.maintain_config_credentials()

    assert system._move_is_due()
    remote_access.rotate_session_secret(V2Config.load())
    assert not V2Config.load().remote_access.vibe_cloud.session_secret


def test_going_back_does_not_undo_a_move(ready):
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {item.key: getattr(ready.remote_access.vibe_cloud, item.field) for item in system.REMOTE_FIELDS})
    assert system.maintain_config_credentials()
    _run_once(older=True)
    _run_once()
    assert system.maintain_config_credentials() and _moved() and system._move_is_due()


def test_a_binding_made_in_that_week_can_still_be_opened_by_the_version_before(ready):
    assert system.maintain_config_credentials()
    assert system.SystemSecretStore().prepare_live({item.key: "new" for item in system.REMOTE_FIELDS}) == {}


def test_what_has_moved_already_does_not_wait(ready):
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {item.key: getattr(ready.remote_access.vibe_cloud, item.field) for item in system.REMOTE_FIELDS})
    assert system.maintain_config_credentials() and system._move_is_due()


@pytest.mark.parametrize("note", ["", "[]", '{"from": "0"}', '{"from": true}', '{"from": 99999999999}'])
def test_a_note_that_says_nothing_begins_the_week_anew(ready, note):
    paths.get_remote_access_move_path().write_text(note)
    assert not system._move_is_due()
    assert system.maintain_config_credentials() and not _moved()
    assert 0 < system._move_from() - time.time() <= WEEK


def test_without_the_switch_nothing_is_noted(ready, monkeypatch):
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", False)
    assert system.maintain_config_credentials() and not paths.get_remote_access_move_path().exists()


def _make_the_database():
    """Every test home has a copied one from the start; here it is made as in a new home."""
    from storage.migrations import run_migrations

    for path in paths.get_state_dir().glob("vibe.sqlite*"):
        path.unlink()
    run_migrations()
    assert paths.get_sqlite_state_path().exists()


@pytest.mark.parametrize("older", [True, False])
@pytest.mark.parametrize("by", ["service", "command"])
def test_a_home_that_this_version_made_moves_at_once(by, older):
    """`command`: the installer with a pairing key, or `vibe remote login` on a fresh server, before any start."""
    try:
        if by == "command":
            _make_the_database()
            assert system._move_is_due()
        runtime.acquire_service_instance_lock()
        if by != "command":
            _make_the_database()
        assert system._move_is_due()

        _run_once(older=older)
        if older:
            runtime.acquire_service_instance_lock()
        assert system._move_is_due() is not older
    finally:
        runtime.release_service_instance_lock()


def test_a_home_that_was_there_before_waits():
    try:
        with main._shipping_preparation():
            assert not system._move_is_due()
    finally:
        runtime.release_service_instance_lock()
