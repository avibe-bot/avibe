from contextlib import closing
import hashlib
import sqlite3

import pytest

from storage import device_verified_image as images


def image(path, value):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE witness(value)')
        db.execute('INSERT INTO witness VALUES (?)', (value,))
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_reader_reuses_only_the_verified_role_digest_and_identity(tmp_path, monkeypatch):
    path = tmp_path / 'quoted #1%.sqlite3'
    expected = image(path, 'original')
    calls = []
    hash_image = images._sha256

    def counted(stream):
        calls.append(1)
        return hash_image(stream)

    monkeypatch.setattr(images, '_sha256', counted)
    for role in ('main', 'main', 'private'):
        with images.open_verified_image(role=role, expected_sha256=expected, path=path) as db:
            assert db.in_transaction
            assert db.execute('SELECT * FROM witness').fetchone()['value'] == 'original'
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                db.execute('DELETE FROM witness')
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute('SELECT 1')
    assert len(calls) == 2
    with pytest.raises(images.CutoverNotReady), images.open_verified_image(role='main', expected_sha256='0' * 64, path=path):
        pytest.fail('reused another expected digest')
    assert len(calls) == 3
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE witness SET value='modified'")
    with pytest.raises(images.CutoverNotReady), images.open_verified_image(role='main', expected_sha256=expected, path=path):
        pytest.fail('used changed evidence')
    assert len(calls) == 4


def test_image_replaced_between_verification_and_physical_open_is_not_yielded(tmp_path, monkeypatch):
    selected, foreign = tmp_path / 'main.sqlite3', tmp_path / 'other.sqlite3'
    expected = image(selected, 'original')
    image(foreign, 'other')
    connect = sqlite3.connect

    def replace_before_open(*args, **kwargs):
        foreign.replace(selected)
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', replace_before_open)
    with pytest.raises(images.CutoverNotReady), images.open_verified_image(role='main', expected_sha256=expected, path=selected):
        pytest.fail('exposed a different reader from the verified image')
