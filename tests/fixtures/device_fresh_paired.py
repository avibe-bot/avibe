"""Function-scoped fresh home paired by the installed service migration graph."""
from contextlib import closing, contextmanager
import os
import sqlite3

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.device_cutover import open_paired_source, require_completed_main
from storage.device_cutover_admission import CutoverBusy
from tests.fixtures.device_test_helpers import (
    format_private_lock_diagnostics,
    is_sqlite_locked_error,
    measure_device_boundary,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff, runtime


@pytest.fixture
def fresh_paired_home(tmp_path, monkeypatch):
    """Start storage, not a listener or controller. Never clone a paired database."""
    home = tmp_path / 'fresh-paired-instance'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    registry = paths.get_sqlite_state_path()
    assert registry.is_relative_to(home) and not os.path.lexists(registry)
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path) as source:
        assert source.existing_store() is None  # witnessed empty; no private creation
    return home


@contextmanager
def started_pair(monkeypatch, config, *, test_root):
    """Run installed startup on the selected test home, then prove its committed pair."""
    import main as service

    assert device_channel_release.SHIPS_V1
    registry = paths.get_sqlite_state_path()
    private_path = registry.parent / 'mobile' / 'mobile.sqlite3'
    assert registry.resolve().is_relative_to(test_root.resolve())
    assert not runtime.current_process_owns_service_instance()

    def _run_attempt(attempt: int):
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
        # As in test_service_issues_on_real_exclusion_through_alembic_commit_and_pair:
        # no other process owns this new home. Do not enumerate the live host.
        with monkeypatch.context() as census, measure_device_boundary(label=f'started_pair[{attempt}]') as timing:
            census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
            with service._shipping_preparation() as prepare:
                prepare(config)
        return prepare, timing

    def _check_waiting(prepare, _timing, _attempt):
        assert runtime.current_process_owns_service_instance()
        assert not getattr(prepare, 'device_staged_generation', None)
        runtime.release_service_instance_lock()

    try:
        from vibe.binding_admission import reset_in_progress

        if reset_in_progress():
            prepare, timing = _run_attempt(1)
            timing.assert_within_budget(context='started_pair (reset_in_progress)')
            assert prepare.device_storage.state == 'waiting'
        else:
            prepare, timing = start_until_ready(
                _run_attempt,
                label='started_pair',
                registry=registry,
                private_path=private_path,
                on_budget_exhausted=_check_waiting,
            )
            assert getattr(prepare, 'device_staged_generation', None)
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            require_completed_main(conn)
            try:
                source = open_paired_source(conn)
            except Exception as exc:
                if isinstance(exc, CutoverBusy) or is_sqlite_locked_error(exc):
                    diag = format_private_lock_diagnostics(
                        private_path,
                        worker_pids=timing.worker_pids,
                        measurement=timing,
                        extra=f'open_paired_source raised {type(exc).__name__}: {exc}',
                    )
                    print(diag, flush=True)
                    raise CutoverBusy(f'{exc}\n{diag}') from exc
                raise
        yield source
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
