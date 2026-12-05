"""A failed proof read is not evidence that a person's store needs erasure."""
import errno
import sqlite3
import sys

import pytest

from storage import device_cutover as cut, device_verified_image as image
from vibe import device_cutover_handoff as handoff


@pytest.mark.parametrize('reader', ['completed-store', 'proof-image'])
@pytest.mark.parametrize('kind', ['filesystem-io', 'sqlite-io', 'corrupt'])
def test_failed_verification_read_is_not_a_permanent_diagnosis(tmp_path, monkeypatch, capsys, reader, kind):
    path = tmp_path / 'proof.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE sample(id)')
    path.chmod(0o600)
    error = OSError(errno.EIO, 'fixture read failure')
    if kind != 'filesystem-io':
        error = sqlite3.DatabaseError('fixture database error')
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ if kind == 'sqlite-io' else sqlite3.SQLITE_CORRUPT

    def fault(*args):
        raise error

    from config import paths

    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: path)
    def attempt(*args, binding):
        assert binding.path == path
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
    handoff._worker()
    assert capsys.readouterr().out.strip() == ('unusable' if kind == 'corrupt' else 'waiting')
    assert writes == ([(handoff.UNUSABLE_KEY, True)] if kind == 'corrupt' else [])
