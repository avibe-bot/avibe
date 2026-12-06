"""A failed proof read is not evidence that a person's store needs erasure."""
import errno
import sqlite3
import sys

import pytest

from storage import device_cutover as cut, device_verified_image as image
from vibe import device_cutover_handoff as handoff


@pytest.mark.parametrize('error', [ValueError('unclassified'), KeyError('unclassified'),
                                   TypeError('unclassified'), FileNotFoundError('changed'),
                                   cut.CutoverNotReady('verification incomplete')])
def test_uncertain_attempt_retains_storage_without_unusable_marker(tmp_path, monkeypatch, capsys, error):
    from config import paths

    path = tmp_path / 'main.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value_json TEXT,updated_at TEXT)')
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: path)
    monkeypatch.setattr(sys, 'argv', ['worker', '1', '0', 'graph'])
    def attempt(*args, **kwargs):
        with cut._not_ready():
            raise error
    def persist(binding, deadline, key, value):
        with sqlite3.connect(binding.path) as db:
            db.execute('INSERT INTO state_meta(key,value_json) VALUES(?,?)', (key, str(value)))
    monkeypatch.setattr(handoff, '_attempt', attempt)
    monkeypatch.setattr(handoff, '_meta', persist)
    handoff._worker_result(1, lambda: False)
    expected = 'transient_io' if isinstance(error, OSError) else 'handoff_unavailable'
    assert capsys.readouterr().out.strip() == 'waiting ' + expected
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT key FROM state_meta').fetchall() == []


@pytest.mark.parametrize('reader', ['completed-store', 'proof-image', 'worker'])
@pytest.mark.parametrize('kind', ['filesystem-io', 'sqlite-io', 'corrupt', 'uncoded-corrupt', 'uncoded-notadb', 'uncoded-io'])
def test_failed_verification_read_is_not_a_permanent_diagnosis(tmp_path, monkeypatch, capsys, reader, kind):
    path = tmp_path / 'proof.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE sample(id)')
    path.chmod(0o600)
    error = OSError(errno.EIO, 'fixture read failure')
    if kind.startswith('uncoded-'):
        # Model Python 3.10's SQLite API: neither error codes on exceptions
        # nor the result-code constants introduced in 3.11 are available.
        for name in ('SQLITE_IOERR_READ', 'SQLITE_CORRUPT', 'SQLITE_NOTADB', 'SQLITE_ERROR'):
            monkeypatch.delattr(sqlite3, name, raising=False)
        error = sqlite3.DatabaseError({'uncoded-corrupt': 'database disk image is malformed',
                                       'uncoded-notadb': 'file is not a database',
                                       'uncoded-io': 'disk I/O error'}[kind])
    elif kind != 'filesystem-io':
        error = sqlite3.DatabaseError('fixture database error')
        error.sqlite_errorcode = 266 if kind == 'sqlite-io' else 11  # SQLITE_IOERR_READ / SQLITE_CORRUPT

    def fault(*args):
        raise error

    from config import paths

    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: path)
    def attempt(*args, binding, census, note):
        assert binding.path == path
        if reader == 'worker':
            fault()
        if reader == 'completed-store':
            with cut._not_ready():
                fault()
        with image.open_verified_image(role='main', expected_sha256='0' * 64, path=path):
            pytest.fail('unverified image admitted')

    writes = []
    monkeypatch.setattr(image, '_sha256', fault)
    monkeypatch.setattr(handoff, '_attempt', attempt)
    monkeypatch.setattr(handoff, '_parent', lambda deadline: None)
    monkeypatch.setattr(handoff, '_meta', lambda binding, deadline, key, value: writes.append((key, value)))
    monkeypatch.setattr(sys, 'argv', ['worker', '1', '0', 'graph'])
    handoff._worker_result(1, lambda: pytest.fail('unexpected census'))
    damaged = kind in ('corrupt', 'uncoded-corrupt', 'uncoded-notadb')
    expected = 'unusable' if damaged else 'waiting transient_io'
    assert capsys.readouterr().out.strip() == expected
    assert writes == ([(handoff.UNUSABLE_KEY, True)] if damaged else [])


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('fault', ['missing-table', 'missing-column', 'locked'])
def test_paired_private_seal_damage_is_distinct_from_a_busy_store(tmp_path, moved_device_source, fault):
    from contextlib import closing
    from tests.fixtures.device_test_helpers import BoundaryMeasurement, start_until_ready
    from tests.test_device_storage_situation_03_health_folder_missing_or_partial import _run_real_start

    source = moved_device_source
    assert source.private is not None and source.private.is_relative_to(tmp_path)
    home = source.main.parent.parent
    with closing(sqlite3.connect(source.private)) as private:
        assert private.execute('SELECT cut FROM device_private_seal').fetchall() == [(source.cut,)]
        if fault == 'locked':
            private.execute('BEGIN EXCLUSIVE')
        elif fault == 'missing-column':
            private.execute('ALTER TABLE device_private_seal RENAME COLUMN cut TO wrong_column')
        else:
            private.execute('DROP TABLE device_private_seal')
        if fault != 'locked':
            private.commit()
        result = _run_real_start(home, tmp_path, label=f'error_classification[{fault}]:start1')
    assert not result['staged']
    assert result['state'] == ('waiting' if fault == 'locked' else 'unusable')
    with closing(sqlite3.connect(source.main)) as db:
        assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (handoff.UNUSABLE_KEY,)).fetchall() == (
            [] if fault == 'locked' else [('true',)])
    if fault == 'locked':
        def _attempt_ready(attempt: int):
            payload = _run_real_start(home, tmp_path, label=f'error_classification[locked]:ready[{attempt}]')
            return payload, BoundaryMeasurement(
                budget=payload['budget'],
                boundary_elapsed=payload['boundary_elapsed'],
                whole_elapsed=payload['whole_elapsed'],
                state=payload['state'],
            )

        resumed, _ = start_until_ready(
            _attempt_ready,
            label='error_classification[locked]:ready',
            registry=source.main,
            private_path=source.private,
        )
        assert resumed['state'] == 'ready'


@pytest.mark.parametrize('change', ['fingerprint', 'absent', 'stable-mismatch', 'stable-empty', 'growing-empty'])
def test_only_a_stable_digest_mismatch_marks_registry_unusable(tmp_path, monkeypatch, capsys, change):
    import os
    import time
    from config import paths

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    reg = paths.get_sqlite_state_path()
    reg.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(reg) as db:
        db.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value_json TEXT,updated_at TEXT)')
    proof = reg.with_name('historical.sqlite')
    with sqlite3.connect(proof) as db:
        db.execute('CREATE TABLE sample(id)')
    if change in ('stable-empty', 'growing-empty'):
        proof.write_bytes(b'')
    proof.chmod(0o600)
    calls = []
    sha256 = image._sha256

    def hash_and_change(stream):
        digest = sha256(stream)
        calls.append(digest)
        if change == 'growing-empty':
            proof.write_bytes(b'not finished')
        if change == 'fingerprint':
            info = proof.stat()
            os.utime(proof, ns=(info.st_atime_ns, info.st_mtime_ns - 2_000_000_000))
        return digest

    def attempt(*args, **kwargs):
        if change == 'absent':
            proof.rename(proof.with_suffix('.held'))
        with image.open_verified_image(role='main', expected_sha256='0' * 64, path=proof):
            pytest.fail('unverified proof admitted')

    monkeypatch.setattr(image, '_sha256', hash_and_change)
    monkeypatch.setattr(handoff, '_attempt', attempt)
    monkeypatch.setattr(handoff, '_parent', lambda deadline: None)
    monkeypatch.setattr(sys, 'argv', ['worker', '1', '0', 'graph'])
    handoff._worker_result(time.monotonic() + 5, lambda: False)
    damaged = change in ('stable-mismatch', 'stable-empty')
    assert bool(calls) == (change != 'absent')
    assert capsys.readouterr().out.strip().split()[0] == ('unusable' if damaged else 'waiting')
    with sqlite3.connect(reg) as db:
        assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (handoff.UNUSABLE_KEY,)).fetchall() == (
            [('true',)] if damaged else [])
