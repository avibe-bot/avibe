"""One private-safe service-log record; optional diagnostics have no authority."""
import os
import re
import subprocess
import sys

import pytest

from tests.fake_pid_helpers import fake_pid
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_handoff as handoff


def logged(caplog, state, fields=''):
    record, = [r for r in caplog.records if r.name == handoff.__name__ and r.getMessage().startswith('device_storage_start ')]
    assert record.levelname == 'INFO' and record.process == os.getpid()
    assert re.fullmatch(r'device_storage_start state=' + state + r' elapsed_s=\d+\.\d{3}' + re.escape(fields), record.getMessage())


def child_reply(monkeypatch, program):
    popen = subprocess.Popen
    monkeypatch.setattr(handoff.runtime, 'current_process_owns_service_instance', lambda: True)
    monkeypatch.setattr(handoff.subprocess, 'Popen', lambda cmd, **kw: popen([sys.executable, '-I', '-c', program], **kw))


@pytest.mark.parametrize(('program', 'state', 'why'), [
    ('print("quiet")', 'quiet', 'unknown'),  # Old or missing detail.
    ('print("quiet private@example.invalid")', 'waiting', 'unknown'),
    ('print("ready junk")', 'waiting', 'unknown'),
    ('print("waiting lock_held file 4294967296")', 'waiting', 'unknown'),
    ('print("waiting lock_held file 0007")', 'waiting', 'unknown'),
    ('print("waiting lock_held sqlite 12")', 'waiting', 'unknown'),
    ('print("waiting low_space file 12")', 'waiting', 'unknown'),
    ('print("waiting lock_held file 1 junk")', 'waiting', 'unknown'),
    ('print("waiting lock_held file -")', 'waiting', 'lock_held source=file holder_pid=unknown holder_role=unknown'),
    ('print("waiting lock_held sqlite")', 'waiting', 'lock_held source=sqlite'),
    ('print("waiting low_space")', 'waiting', 'low_space'),
    ('import sys;sys.stdout.buffer.write(b"quiet "+b"\\xff"*200000+b"\\n")', 'waiting', 'unknown'),
    ('print("not-a-state")', 'waiting', 'unknown'),
    ('pass', 'waiting', 'unknown'),
    ('import os;os._exit(12)', 'waiting', 'unknown'),
    ('import sys;sys.stdin.readline()', 'waiting', 'budget_exhausted'),
    ('print("ready")', 'ready', None), ('print("unusable")', 'unusable', None),
])
def test_untrusted_worker_reply(monkeypatch, caplog, program, state, why):
    caplog.set_level('INFO', logger=handoff.__name__)
    child_reply(monkeypatch, program)
    if 'stdin.readline' in program:
        monkeypatch.setattr(handoff, '_BUDGET', 1.)
    with measure_device_boundary() as timing:
        result = handoff.prepare_device_storage()
    timing.assert_within_budget()
    assert ('quiet' if result.quiet else result.state) == state
    logged(caplog, state, ' reason=' + why if why else '')


def test_longest_holder_frame_and_page_role(monkeypatch, caplog):
    pid = 4294967295
    frame = f'waiting lock_held file {pid}\n'
    assert len(frame.encode('ascii')) < 64
    child_reply(monkeypatch, f'print({frame!r}, end="")')
    caplog.set_level('INFO', logger=handoff.__name__)
    monkeypatch.setattr(handoff.runtime, 'process_start_token', lambda requested: 'birth' if requested == pid else None)
    monkeypatch.setattr(handoff.runtime, 'read_service_instance_lock_record', lambda: {})
    monkeypatch.setattr(handoff.runtime, 'read_json', lambda path: {'pid': pid, 'birth': 'birth'})
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: pytest.fail('no census for a diagnostic'))
    assert handoff.prepare_device_storage() == handoff.WAITING
    logged(caplog, 'waiting', f' reason=lock_held source=file holder_pid={pid} holder_role=page')


def test_broken_logger_cannot_change_the_result(monkeypatch):
    child_reply(monkeypatch, 'print("ready")')
    calls = []
    def broken(*_):
        calls.append(True)
        raise OSError('log unavailable')
    monkeypatch.setattr(handoff.logging.getLogger(handoff.__name__), 'info', broken)
    with measure_device_boundary() as timing:
        state = handoff.prepare_device_storage()
    timing.assert_within_budget()
    assert state == handoff.READY and calls == [True]


def test_without_preparing_owner(monkeypatch, caplog):
    caplog.set_level('INFO', logger=handoff.__name__)
    monkeypatch.setattr(handoff.runtime, 'current_process_owns_service_instance', lambda: False)
    assert handoff.prepare_device_storage() == handoff.WAITING
    logged(caplog, 'waiting', ' reason=owner_unavailable')


@pytest.mark.parametrize('reason', ['argv_unavailable', 'identity_unverified', 'origin_unresolved', 'home_unplaced',
                                    'record_conflict', 'incomplete_inventory', 'previous_service', 'previous_page',
                                    'page_publication_pending', 'census_deadline'])
def test_census_refusal_logs_the_parent_observation(monkeypatch, caplog, reason):
    caplog.set_level('INFO', logger=handoff.__name__)
    child_reply(monkeypatch, 'print("census", flush=True); assert input() == "wait"; print("quiet census")')
    inv = handoff.processes
    pid = fake_pid()
    role = 'service' if reason == 'previous_service' else 'ui'
    label = 'python module main' if role == 'service' else 'python page server'
    gen = inv.Generation(pid, '1234.5', role, label)
    def scan(**_):
        if reason == 'incomplete_inventory':
            raise inv.CoverageUnknown()
        if reason == 'page_publication_pending':
            raise inv.PagePublicationPending(gen)
        if reason.startswith('previous_'):
            return {gen}
        raise inv.CoverageUnknown(gen.blocker(reason))

    # Use the real deadline/refusal branches without waiting through full retirement windows.
    drained = handoff._drained
    now = handoff.time.monotonic
    monkeypatch.setattr(handoff, '_drained', lambda previous, deadline, **kw:
                        drained(previous, now() + (0. if reason == 'census_deadline' else .10), **kw))
    monkeypatch.setattr(inv, 'recorded_pids', set)
    monkeypatch.setattr(inv, 'discover', scan)
    monkeypatch.setattr(inv.Generation, 'exited', lambda self: False)
    monkeypatch.setattr(inv, 'has_listener', lambda _: True)
    monkeypatch.setattr(handoff, '_current_page', lambda _: False)
    expected_state = (
        handoff.QUIET_NO_RESTART
        if reason == 'argv_unavailable' and handoff.device_storage_state._is_windows()
        else handoff.QUIET
    )
    assert handoff.prepare_device_storage() == expected_state
    fields = ' reason=' + reason
    if reason not in ('incomplete_inventory', 'census_deadline'):
        fields += f' pid={pid} label="{label}"'
    logged(caplog, 'quiet', fields + (' settle=exhausted' if reason in ('argv_unavailable', 'identity_unverified') else ''))


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(('why', 'hook'), [
    ('low_space', 'from storage import device_move_space as s; s.move_has_space = lambda *_: False'),
    ('reset_pending', 'from vibe.binding_admission import reset_intent_path; reset_intent_path().touch()'),
    ('address_cutoff_pending source=sqlite', 'from storage import device_health_address as a; '
     'a.settle = lambda *_: (_ for _ in ()).throw(__import__("sqlite3").OperationalError("database is locked"))'),
    ('address_cutoff_pending', 'from storage import device_health_address as a; a.settle = fail'),
    ('transient_io', 'from storage import device_move_space as s; s.disk_usage = fail'),
    ('lock_held', 'pass'),
    ('handoff_unavailable', 'from storage import device_cutover_admission as a; '
                            'a.CutoverAdmissionGuard.require_live = lambda *_: refuse()'),
])
def test_storage_refusal_survives_real_worker_pipe(tmp_path, monkeypatch, released_device_data, caplog, why, hook):
    from contextlib import ExitStack
    import main
    from config import paths
    from storage.lock import MigrationFileLock, migration_lock_path_for
    from tests.test_device_cutover_handoff import _seed_predecessor
    from tests.test_device_move_storage import _install_worker_hook

    cfg = _seed_predecessor(tmp_path, released_device_data)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    caplog.set_level('INFO', logger=handoff.__name__)
    # Exercise the actual refusal/catch in the worker, never emit the exception text.
    _install_worker_hook(monkeypatch, '\ndef fail(*_): raise OSError("private@example.invalid")\n'
                         'def refuse(): raise a.CutoverNotReady("private@example.invalid")\n' + hook)
    try:
        with ExitStack() as locks, main._shipping_preparation() as prepare:
            if why == 'lock_held':
                repair = main.prepare_sqlite_state
                def lock_after_repair(config):
                    result = repair(config)
                    locks.enter_context(MigrationFileLock(migration_lock_path_for(paths.get_sqlite_state_path()), timeout_seconds=0))
                    return result
                monkeypatch.setattr(main, 'prepare_sqlite_state', lock_after_repair)
            prepare(cfg)
        expected_state = (
            handoff.LOW_SPACE if why == 'low_space'
            else handoff.WAITING_NO_RESTART
            if why == 'handoff_unavailable' and handoff.device_storage_state._is_windows()
            else handoff.WAITING
        )
        assert prepare.device_storage == expected_state
        if why == 'lock_held':
            holder = 'unknown holder_role=unknown' if os.name == 'nt' else f'{os.getpid()} holder_role=service'
            why += ' source=file holder_pid=' + holder
        logged(caplog, 'waiting', ' reason=' + why)
    finally:
        handoff.runtime.release_service_instance_lock()
