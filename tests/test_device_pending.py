"""Crash and downgrade evidence for the optional CoreS3 recovery window.

Use the existing receipt fixture's real Store and Delivery writers. Its peer
is a double. No device, service, listener or Agent is started here.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from storage import device_pending as pending, message_deliveries as deliveries, voice_hardware_setting as setting
from storage import messages_service, surface_text
from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
from storage.models import device_surface_requests, messages, session_turns, state_meta
from tests.test_device_session_receipts import receipt_owner  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == 'nt', reason='POSIX pairing Store')
PLUGIN = Path(__file__).parents[1] / 'packaging' / 'avibe-device'


@pytest.fixture(autouse=True)
def plugin(monkeypatch):
    monkeypatch.syspath_prepend(str(PLUGIN))


@contextmanager
def transaction(h):
    with h.engine.connect() as conn, h.store._locked(), conn.begin():
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        yield conn


def reserve(h, rid=None, *, protected=None):
    rid = rid or str(uuid4())
    with transaction(h) as conn:
        state, created = pending.reserve(conn, h.store, h.conversation.binding, rid,
                                         'Original question', protected=protected)
    h.states[rid] = state
    return rid, created


def projector(h):
    return lambda outputs: h.owner._project(outputs, 'Vibey', h.conversation.binding.bot)


def recover(h):
    with transaction(h) as conn:
        return pending.awaiting_wake(conn, h.store, h.conversation.binding, projector(h))


def reopen(h):
    from avibe_device.v2 import Store

    dispose_cached_sqlite_engines()
    h.engine = get_cached_sqlite_engine(synchronous_full=True)
    h.store = Store(h.store.root)
    binding = h.conversation.binding
    h.conversation.binding = replace(binding, launch=replace(binding.launch, launch_id=str(uuid4())))



def admit(h):
    counter, signature = h.board.sign('ws', h.board.public)
    return h.store.admit(fingerprint=h.board.fingerprint, public_key=h.board.public,
                         counter=counter, signature=signature)


def crash(h, program, *args):
    # A real process exit drops all Python cleanup and notification callbacks.
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(PLUGIN), str(PLUGIN.parents[1])))}
    process = subprocess.run([sys.executable, '-c', program, str(h.store.root), *args],
                             env=env, cwd=h.store.root, timeout=30, check=False)
    assert process.returncode == 73
    reopen(h)


def test_lost_tick_after_terminal_commit_survives_offline_and_morning(receipt_owner, monkeypatch):
    from avibe_device.v2 import Identity

    h = receipt_owner
    rid, _ = reserve(h)
    assert not recover(h)
    crash(h, '''
import json, os, sys
from types import SimpleNamespace
from storage.db import get_cached_sqlite_engine
from tests.test_device_session_receipts import ReceiptHarness
from storage import message_deliveries
message_deliveries.turn_now_iso = lambda: '2026-12-29T22:30:00.000000Z'
rid, state = sys.argv[2:]
h = SimpleNamespace(engine=get_cached_sqlite_engine(synchronous_full=True), states={rid: json.loads(state)})
ReceiptHarness.complete(h, rid, 'The count is 42.')
os._exit(73)
''', rid, json.dumps(h.states[rid]))
    h.states.clear()
    before = h.counts()
    for day, hour in ((29, 23), (30, 8), (30, 12)):
        # Recovery has no live completion event. Even a fresh daytime launch
        # must derive only the wake set, with no time-based promotion.
        now = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
        monkeypatch.setattr(pending, 'utc_now', lambda: now)
        assert h.store.initialize(Identity(h.store.root)) == h.board.fingerprint
        h.store.reset_requests()
        h.board.claim(h.store, {})
        admit(h)
        reopen(h)
        assert [item.request_id for item in recover(h)] == [rid]
    assert h.counts() == before
    with h.engine.connect() as conn:
        data = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
        # Words no timestamp can contain: '42.' also matches a record written in second 42.
        assert 'The count is' not in data and 'Original question' not in data


def test_expiry_uses_terminal_time_across_reopen_and_reconnect(receipt_owner, monkeypatch):
    h = receipt_owner
    rid, _ = reserve(h)
    completed = datetime(2026, 12, 29, 21, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(deliveries, 'turn_now_iso', lambda: '2026-12-29T21:59:00.000000Z')
    h.complete(rid, 'Still in Web.')
    original = h.counts()
    for elapsed in (timedelta(0), timedelta(hours=10, minutes=1), timedelta(days=1, microseconds=-1)):
        monkeypatch.setattr(pending, 'utc_now', lambda: completed + elapsed)
        admit(h)
        reopen(h)
        result, = recover(h)
        assert result.request_id == rid
    active = pending.Envelope(result, 'epoch', 'notify', 'play', 'capture', ('s1',))
    monkeypatch.setattr(pending, 'utc_now', lambda: completed + timedelta(days=1))
    assert not recover(h)
    with transaction(h) as conn:
        assert not pending.settle(conn, h.store, h.conversation.binding, active, active,
                                  phase='drained')
    reopen(h)
    assert not recover(h)
    assert h.counts() == original
    with transaction(h) as conn:
        assert conn.scalar(select(messages.c.content_text).where(messages.c.content_text == 'Still in Web.'))
        assert conn.scalar(select(session_turns.c.terminal_at)) == '2026-12-29T21:59:00.000000Z'


@pytest.mark.parametrize('stamp', [None, 'invalid', '2026-12-29T21:59:00', '2026-12-30T08:00:00.000001Z'])
def test_unproven_age_is_web_only_after_reopen(receipt_owner, monkeypatch, stamp):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'In Web.')
    result, = recover(h)
    active = pending.Envelope(result, 'epoch', 'notify', 'play', 'capture', ('s1',))
    monkeypatch.setattr(pending, 'utc_now', lambda: datetime(2026, 12, 30, 8, tzinfo=timezone.utc))
    if stamp is None:
        # The current schema forbids NULL on terminal rows. Exercise missing
        # evidence without bypassing that constraint or changing the Turn.
        assert not pending._eligible_until(None)
        return
    with transaction(h) as conn:
        conn.execute(session_turns.update().where(session_turns.c.state == 'terminal').values(terminal_at=stamp))
    reopen(h)
    assert not recover(h)
    with transaction(h) as conn:
        assert not pending.settle(conn, h.store, h.conversation.binding, active, active,
                                  phase='drained')
        assert conn.scalar(select(session_turns.c.terminal_at)) == stamp
    assert h.counts() == (1, 1, 2)


def append_output(h, rid, text):
    with transaction(h) as conn:
        state = surface_text._status(conn, h.conversation.binding, rid)
        return messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe',
            author='agent', source='agent', message_type='result', text=text, content={'kind': 'result'},
            metadata={'turn_id': state['turn_id']})


def test_only_prose_drains_and_an_edited_link_can_be_spoken(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    prose = h.complete(rid, 'The count is 42.')
    link = append_output(h, rid, 'https://example.org/report')
    reopen(h)
    result, = recover(h)
    assert result.parts == ('The count is 42.',)
    assert [key[0] for key in result.outputs] == [prose['id']]
    assert [key[0] for key in result.skipped] == [link['id']]
    envelope = pending.Envelope(result, 'epoch', 'notify', 'play', 'capture', ('s1',))
    with transaction(h) as conn:
        assert pending.settle(conn, h.store, h.conversation.binding, envelope, envelope,
                              phase='drained')
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
        assert list(json.loads(raw)['requests'][rid]['settled']) == [prose['id']]
    reopen(h)
    assert not recover(h)
    with transaction(h) as conn:
        conn.execute(messages.update().where(messages.c.id == link['id']).values(content_text='A new detail.'))
    reopen(h)
    revised, = recover(h)
    assert revised.parts == ('A new detail.',)
    assert [key[0] for key in revised.outputs] == [link['id']]


def test_incomplete_or_inconsistent_projection_is_withheld_whole(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'First.')
    append_output(h, rid, 'Second.')
    append_output(h, rid, 'https://example.org/report')
    project = projector(h)
    with transaction(h) as conn:
        def invalid(outputs):
            good = project(outputs)
            first, second = good.covered
            for change in ({'covered': (first,)}, {'covered': (second, first)},
                           {'covered': (first, first)}, {'covered': (first, (second[0], 'stale'))},
                           {'skipped': ()}, {'skipped': good.skipped * 2},
                           {'skipped': (*good.skipped, first)}):
                yield replace(good, **change)

        state = surface_text._status(conn, h.conversation.binding, rid)
        outputs = surface_text._output_page(conn, h.conversation.binding, state, 0)['outputs']
        for projection in invalid(outputs):
            assert not pending.awaiting_wake(conn, h.store, h.conversation.binding, lambda _: projection)
    append_output(h, rid, 'Third.')
    assert not recover(h)


def test_incomplete_page_withholds_even_a_playable_prefix(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'First.')
    for i in range(surface_text.OUTPUT_PAGE_ROWS - 1):
        append_output(h, rid, f'https://example.org/{i}')
    assert recover(h)[0].parts == ('First.',)
    append_output(h, rid, 'https://example.org/last')
    reopen(h)
    assert not recover(h)


def test_request_lost_before_drain_refuses_without_writing(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'Ready.')
    result, = recover(h)
    envelope = pending.Envelope(result, 'epoch', 'notify', 'play', 'capture', ('s1',))
    with transaction(h) as conn:
        # A missing durable link must fail at the real Surface status boundary.
        conn.execute(device_surface_requests.delete().where(device_surface_requests.c.request_id == rid))
        window = select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY)
        before = conn.scalar(window)
        assert not pending.settle(conn, h.store, h.conversation.binding, envelope, envelope,
                                  phase='drained')
        assert conn.scalar(window) == before
    reopen(h)
    assert not recover(h)


def test_only_matching_full_drain_settles_exact_committed_revision(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    row = h.complete(rid, 'One result.')
    second, _ = reserve(h)
    h.complete(second, 'Another result.')
    result, other = recover(h)
    active = pending.Envelope(result, 'socket-1', 'notify-1', 'play-1', 'capture-2', ('s1', 's2'))

    def settle(receipt, phase='drained'):
        with transaction(h) as conn:
            return pending.settle(conn, h.store, h.conversation.binding, active, receipt,
                                  phase=phase)

    for phase in ('shown', 'ready', 'started', 'cancelled'):
        assert not settle(active, phase)
    for change in ({'connection_epoch': 'socket-0'}, {'notify_id': 'earlier'}, {'playback_id': 'wrong'},
                   {'request_id': rid}, {'segments': ('s1',)}, {'result': other}):
        assert not settle(replace(active, **change))
    reopen(h)
    assert recover(h) == (result, other)
    old = active
    active = replace(active, connection_epoch='socket-2', notify_id='notify-2', playback_id='play-2')
    assert not settle(old)
    assert settle(active)
    reopen(h)
    assert recover(h) == (other,)
    assert not settle(active)
    with transaction(h) as conn:
        conn.execute(messages.update().where(messages.c.id == row['id']).values(content_text='Correction.'))
    assert not settle(active)
    assert [item.request_id for item in recover(h)] == [rid, second]


@pytest.mark.parametrize('change', ['retarget', 'unpair', 'off', 'missing', 'link_failure'])
def test_retired_target_never_reappears_after_new_write(receipt_owner, monkeypatch, change):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'Private result.')
    initial, = recover(h)
    active = pending.Envelope(initial, 'epoch', 'notify', 'play', 'capture', ('s1',))
    if change == 'retarget':
        from avibe_device.continuity import verified_revision

        h.store.set_bot('main', running=False)
        assert recover(h) == (initial,)
        h.store.set_bot('other', running=False)
        assert not recover(h)
        with h.store._locked():
            middle = verified_revision(h.store.path, h.store._read())
        h.store.set_bot('main', running=False)
        with h.store._locked():
            returned = verified_revision(h.store.path, h.store._read())
        assert middle and returned and len({initial.scope[2], middle, returned}) == 3
    elif change == 'unpair':
        h.store.unpair(h.bound['binding_id'])
        assert not recover(h)
        h.pair()
        h.conversation.binding = replace(h.conversation.binding, binding_id=h.bound['binding_id'],
                                         generation=h.bound['generation'])
    elif change == 'off':
        with transaction(h) as conn:
            setting.set_enabled(conn, False)
            assert not conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
        reopen(h)
        assert not recover(h)
        with transaction(h) as conn:
            setting.set_enabled(conn, True)
    elif change == 'missing':
        for slot in h.store.root.glob('v2.witness-*'):
            slot.unlink()
    else:
        with monkeypatch.context() as patch:
            def fail_link(*args):
                raise OSError('hard links unsupported')

            patch.setattr(os, 'link', fail_link)
            admitted = admit(h)
            assert {key: admitted[key] for key in ("binding_id", "generation", "bot")} == {
                key: h.bound[key] for key in ("binding_id", "generation", "bot")}
            assert admitted["counter"] > h.bound["counter"]
    # No notification tick or SQLite cleanup may be needed to fence the
    # previous target. The original window can still be physically present.
    with transaction(h) as conn:
        assert not pending.settle(conn, h.store, h.conversation.binding, active, active,
                                  phase='drained')
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
        if change in ('unpair', 'retarget'):
            assert rid in json.loads(raw)['requests']
    reopen(h)
    assert not recover(h)
    admit(h)
    assert not recover(h)
    fresh, _ = reserve(h)
    with transaction(h) as conn:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
        assert list(json.loads(raw)['requests']) == [fresh]
    h.complete(fresh, 'New result.')
    assert [item.request_id for item in recover(h)] == [fresh]


@pytest.mark.parametrize('cut', ['before', 'after'])
@pytest.mark.parametrize('operation', ['counter', 'target'])
def test_actual_exit_on_either_side_of_atomic_replace(receipt_owner, cut, operation):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'Still pending.')
    assert recover(h)
    crash(h, '''
import os, sys
from pathlib import Path
from avibe_device.v2 import Store
root, cut, operation, body = sys.argv[1:]
store = Store(Path(root))
replace = os.replace
def stop(source, destination):
    if destination == store.path:
        if cut == 'after':
            replace(source, destination)
        os._exit(73)
    return replace(source, destination)
os.replace = stop
if operation == 'counter':
    import json
    store.claim(**json.loads(body), codes={})
else:
    store.set_bot('other', running=False)
''', cut, operation, json.dumps(dict(h.board.claim_body(), fingerprint=h.board.fingerprint)))
    if operation == 'target' and cut == 'after':
        assert h.store.status()['binding']['bot'] == 'other'
        h.store.set_bot('main', running=False)
        assert not recover(h)
    else:
        assert [item.request_id for item in recover(h)] == [rid]
    admit(h)
    assert len(list(h.store.root.glob('v2.witness-*'))) == 1
    assert len(recover(h)) == (0 if operation == 'target' and cut == 'after' else 1)


def test_mixed_failed_and_unplayable_outputs_do_not_count(receipt_owner):
    h = receipt_owner
    for body, options in [('Private Web result.', {'mixed': True}), ('Stopped.', {'outcome': 'canceled'}),
                          ('A' * 121 + '.', {}), ('Addressed.', {'mixed': True, 'addressed': True})]:
        rid, _ = reserve(h)
        h.complete(rid, body, **options)
    reopen(h)
    assert [item.request_id for item in recover(h)] == [rid]


def test_failed_optional_savepoint_and_eviction_never_reject_work_or_restore_on_retry(receipt_owner):
    h = receipt_owner
    def fail(conn, cursor, sql, parameters, context, many):
        if sql.startswith('INSERT INTO state_meta') and setting.PENDING_KEY in parameters:
            raise OperationalError(sql, parameters, RuntimeError('optional window unavailable'))

    event.listen(h.engine, 'before_cursor_execute', fail)
    try:
        lost, created = reserve(h)
    finally:
        event.remove(h.engine, 'before_cursor_execute', fail)
    assert created
    h.complete(lost, 'Web only.')
    assert not reserve(h, lost)[1]
    protected, _ = reserve(h)
    h.complete(protected, 'Playing.')
    old, _ = reserve(h)
    h.complete(old, 'Evicted.')
    for _ in range(127):
        assert reserve(h, protected=protected)[1]
    assert not reserve(h, old)[1]
    reopen(h)
    assert [item.request_id for item in recover(h)] == [protected]
    assert h.counts()[0] == 130


def test_restore_boundary_only_post_cut_windows_are_eligible(receipt_owner):
    from storage.backups import _check_restore_boundaries
    from storage.migrations import IncompatibleDatabaseRevisionError

    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'Pending.')
    assert recover(h)
    candidate = Path(h.engine.url.database)
    dispose_cached_sqlite_engines()
    # Admission only. Do not create, copy, or install another database.
    with pytest.raises(IncompatibleDatabaseRevisionError, match='before its device update'):
        _check_restore_boundaries(candidate, candidate.with_name('missing.sqlite'))


def test_pre_cut_parent_cannot_authorize_recovery(tmp_path):
    from storage import migrations
    from storage.device_migration_target import device_boundary

    db = tmp_path / 'vibe.sqlite'
    graph = migrations._script_directory(migrations.alembic_config(db))
    migrations.run_migrations(db, revision=device_boundary(graph).down_revision)
    engine = get_cached_sqlite_engine(db, read_only=True, binding_read=True)
    try:
        with engine.begin() as conn:
            assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY)) is None
            assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == 'compatibility_epoch')) == '3'
            # A pre-cut image must never consult a pairing file or project outputs.
            assert pending.awaiting_wake(conn, SimpleNamespace(), SimpleNamespace(), None) == ()
    finally:
        dispose_cached_sqlite_engines(db)


def test_reservation_and_window_share_the_outer_rollback(receipt_owner):
    h = receipt_owner
    before = h.counts()
    rid = str(uuid4())
    with pytest.raises(RuntimeError, match='cancel before commit'):
        with transaction(h) as conn:
            pending.reserve(conn, h.store, h.conversation.binding, rid, 'Original question')
            assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
            raise RuntimeError('cancel before commit')
    reopen(h)
    assert h.counts() == before
    with transaction(h) as conn:
        assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY)) is None
    assert reserve(h, rid)[1]


def test_malformed_optional_window_withholds_recovery_but_keeps_new_work(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, 'First.')
    assert recover(h)
    with transaction(h) as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == setting.PENDING_KEY).values(value_json='{'))
    reopen(h)
    assert not recover(h)
    fresh, created = reserve(h)
    assert created
    h.complete(fresh, 'Second.')
    assert not recover(h)
    assert h.counts()[0] == 2


def test_audio_limit_witness_belongs_to_the_whole_prepared_rendering(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    h.complete(rid, '@<bot:main> delivered.')
    with transaction(h) as conn:
        state = surface_text._status(conn, h.conversation.binding, rid)
        second = messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe',
            author='agent', source='agent', message_type='result', text='Also done.', content={'kind': 'result'},
            metadata={'turn_id': state['turn_id']})

    binding = h.conversation.binding
    original, = recover(h)
    assert original.parts == ('Vibey delivered.', 'Also done.')

    def renamed(outputs):
        return h.owner._project(outputs, 'Named partner', binding.bot)

    with transaction(h) as conn:
        # The raw revisions still match, but the new presentation was not oversized.
        assert not pending.mark_audio_too_long(conn, h.store, binding, original, renamed)
        assert pending.mark_audio_too_long(conn, h.store, binding, original, projector(h))
    reopen(h)
    binding = h.conversation.binding
    assert not recover(h)
    assert not h.pending_entries[rid]['settled']
    with transaction(h) as conn:
        news, = pending.awaiting_wake(conn, h.store, binding, projector(h), include_news=True)
        assert news.over_budget and not news.parts and news.outputs == original.outputs
        changed, = pending.awaiting_wake(conn, h.store, binding, renamed)
        assert changed.parts == ('Named partner delivered.', 'Also done.')
        conn.execute(messages.update().where(messages.c.id == second['id']).values(content_text='https://example.org/report'))
    reduced, = recover(h)
    assert reduced.parts == ('Vibey delivered.',)
    assert reduced.outputs == original.outputs[:1] and not h.pending_entries[rid]['settled']
