"""Who comes from a version that cannot open the moved form is moved after a week, so that going back works until then."""
from contextlib import contextmanager
from pathlib import Path
import threading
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


@contextmanager
def _desktop_asks_for_the_binding():
    """What the App does in its first seconds: a shared lease, held by another thread of control."""
    from vibe import binding_admission

    held, done = threading.Event(), threading.Event()

    def ask():
        with binding_admission.admitted("desktop"):
            held.set()
            done.wait(10)

    thread = threading.Thread(target=ask)
    thread.start()
    try:
        assert held.wait(5)
        yield
    finally:
        done.set()
        thread.join(5)


def _said(caplog):
    return [r.getMessage() for r in caplog.records if "reason=remote_" in r.getMessage()]


def test_a_move_that_finds_the_binding_in_use_is_tried_again_soon(ready, caplog):
    system._write_move_note(0)
    before = paths.get_config_path().read_bytes()
    with caplog.at_level("INFO", logger=system.logger.name):
        with _desktop_asks_for_the_binding():
            assert not system.maintain_config_credentials() and not system.maintain_config_credentials()
            assert paths.get_config_path().read_bytes() == before
        assert system.maintain_config_credentials() and _moved()
    assert _said(caplog) == [f"plaintext_deferred reason=remote_binding_busy try={n}" for n in (1, 2)]


def test_what_stays_in_the_way_is_looked_at_with_the_ordinary_pace_again(ready, monkeypatch, caplog):
    fetched = []
    from vibe import api

    monkeypatch.setattr(api, "avault_supports_system_secrets", lambda: False)
    monkeypatch.setattr(api, "ensure_avault_installed", lambda force: fetched.append(force))
    system._write_move_note(0)
    monkeypatch.setattr(system, "_automatic_sealing_allowed", lambda: True)
    ready.slack.bot_token = "xoxb-fixture"  # Another credential of this home needs avault just as much.
    ready.save()
    with caplog.at_level("INFO", logger=system.logger.name):
        soon = [not system.maintain_config_credentials() for _ in range(system._QUICK_MOVE_TRIES + 2)]
    assert soon == [True] * system._QUICK_MOVE_TRIES + [False, False]
    assert len(fetched) == 6  # Both credentials, at the first look and the two ordinary ones. A quick one only looks.
    assert _said(caplog) == [f"plaintext_deferred reason=remote_avault_missing try={n}" for n in range(1, 15)]


def test_a_quick_look_finds_the_avault_another_process_has_installed(ready, monkeypatch):
    from vibe import api

    system._write_move_note(0)
    with monkeypatch.context() as absent:
        absent.setattr(api, "avault_supports_system_secrets", lambda: False)
        absent.setattr(api, "ensure_avault_installed", lambda force: None)
        assert not system.maintain_config_credentials()
    assert system.maintain_config_credentials() and _moved()


def test_a_binding_that_changes_meanwhile_is_not_overwritten_and_moves_with_the_next_look(ready, monkeypatch, caplog):
    system._write_move_note(0)
    prepare, changed = system.SystemSecretStore.prepare, []

    def change(store, values):
        prepared = prepare(store, values)
        if not changed:
            config = V2Config.load()
            config.remote_access.vibe_cloud.public_url = "https://other.avibe.bot"
            config.save()
            changed.append(True)
        return prepared

    monkeypatch.setattr(system.SystemSecretStore, "prepare", change)
    with caplog.at_level("INFO", logger=system.logger.name):
        assert not system.maintain_config_credentials() and not _moved()
        assert system.maintain_config_credentials() and _moved()
    assert V2Config.load().remote_access.vibe_cloud.public_url == "https://other.avibe.bot"
    assert _said(caplog) == ["plaintext_deferred reason=remote_settings_changed try=1"]


@pytest.mark.parametrize("where, word", [("prepare", "not_sealed"), ("publishing", "group_not_committed")])
def test_custody_or_a_disk_that_refuses_is_not_asked_every_few_seconds(ready, monkeypatch, caplog, where, word):
    system._write_move_note(0)
    before = paths.get_config_path().read_bytes()

    def refuse(*_args, **_kwargs):
        raise OSError("fixture-tunnel_token")

    monkeypatch.setattr(system.SystemSecretStore, where, refuse)
    with caplog.at_level("INFO", logger=system.logger.name):
        assert system.maintain_config_credentials() and not _moved()
    assert paths.get_config_path().read_bytes() == before
    assert _said(caplog) == [f"plaintext_deferred reason=remote_{word} try=1"] and "fixture-" not in caplog.text
