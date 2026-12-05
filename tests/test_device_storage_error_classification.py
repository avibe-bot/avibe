"""A failed proof read is not evidence that a person's store needs erasure."""
import errno
import sqlite3
import sys

import pytest

from storage import device_cutover as cut, device_verified_image as image
from vibe import device_cutover_handoff as handoff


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
    def attempt(*args, binding, census):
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
    assert capsys.readouterr().out.strip() == ('unusable' if damaged else 'waiting')
    assert writes == ([(handoff.UNUSABLE_KEY, True)] if damaged else [])
