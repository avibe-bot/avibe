"""Which files go along with a letter, and that what is sealed is what was summed."""
import contextlib
import os
import sqlite3
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from core import mail_sources
from core.mail import MailError
from core.mail_enclosed import sum43
from vibe.mail_pieces import PIECE

HERE = pytest.mark.skipif(sys.platform == "win32", reason="POSIX files")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "me")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "me/.avibe"))
    for name in ("AVAULT_HOME", "AVAULT_STORE_DIR"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "me/work").mkdir(parents=True)
    return tmp_path / "me"


def _put(path: Path, data=b"hello"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _why(path, **kwargs):
    with pytest.raises(MailError) as refused:
        mail_sources.take(str(path), **kwargs)
    return refused.value.code


@pytest.mark.parametrize("size", [0, 5, PIECE - 1, PIECE, PIECE + 1, 2 * PIECE])
def test_each_piece_has_its_sum_and_comes_back_as_it_was(home, size):
    data = os.urandom(1024) * (size // 1024 + 1)
    data = data[:size]
    source = mail_sources.take(str(_put(home / "work/a.bin", data)))
    pieces = [data[at:at + PIECE] for at in range(0, size, PIECE)] or [b""]
    assert (source.size, source.sha256, list(source.sums)) == (size, sum43(sha256(data).digest()), [sum43(sha256(each).digest()) for each in pieces])
    assert [mail_sources.read(source, n) for n in range(len(pieces))] == pieces


@pytest.mark.parametrize("where", ["state/vibe.sqlite", "config/config.json", "custody/x", "logs/a.log", "memory/a.md", "x", "state/vault/machine.key", "state/vault/remote-access/machine.key", "state/vault/remote-access/binding.json", "state/mail/other", "state/agent_core/jobs/out.log", "backups/a.zip",
                                   "added-next-year/a.txt"])
def test_nothing_of_avibes_own_goes(home, where):
    assert _why(_put(home / ".avibe" / where)) == "file_is_ours"


@pytest.mark.parametrize("where", ["bots/coo/report.pdf", "bots/coo/work/deep/a.md", "show/ses1/public/a.png", "attachments/avibe/ses1/a.png", "state/mail/files/letter_01/a.pdf", "tmp/a.txt"])
def test_what_a_partner_works_with_goes(home, where):
    assert mail_sources.take(str(_put(home / ".avibe" / where))).size == 5


def test_the_vault_lies_where_it_was_put(home, monkeypatch, tmp_path):
    monkeypatch.setenv("AVAULT_HOME", str(tmp_path / "keys"))
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "elsewhere"))
    assert [_why(_put(path)) for path in (tmp_path / "keys/machine.key", home / ".avibe/state/vault/machine.key", tmp_path / "elsewhere/state/a", home / ".avault/a")] == ["file_is_ours"] * 4


def test_an_old_installation_beside_the_new_one_stays_shut(home):
    (home / ".avibe").mkdir()
    assert [_why(_put(home / ".vibe_remote" / where)) for where in ("state/vault/machine.key", "bots/coo/a.txt")] == ["file_is_ours"] * 2


def test_the_folder_of_an_old_installation_is_avibes_too(home, monkeypatch):
    monkeypatch.delenv("AVIBE_HOME")
    monkeypatch.setattr(mail_sources.paths, "get_vibe_remote_dir", lambda: home / ".vibe_remote")
    assert _why(_put(home / ".vibe_remote/state/a.txt")) == "file_is_ours" and mail_sources.take(str(_put(home / ".vibe_remote/bots/coo/a.txt"))).size == 5


@pytest.mark.parametrize("database, settings, wanted", [
    ("vibe.sqlite", "creds/config/config.json", ["creds/config/config.json", "vibe.sqlite", "launcher.json", "creds/runtime/deep/a.json"]),  # What is put aside before an update.
    ("state/vibe.sqlite", "config/config.json", ["config/config.json", "state/vault/machine.key", "bots/coo/a.txt"]),  # A home that somebody has copied or moved.
])
def test_a_copy_of_avibes_data_stays_too_wherever_it_lies(home, tmp_path, database, settings, wanted):
    for copy in (tmp_path / "disk/backups/before-1", home / ".avibe/bots/coo/old"):
        _put(copy / database), _put(copy / settings)
        assert [_why(_put(copy / each)) for each in wanted] == ["file_is_ours"] * len(wanted)
        assert mail_sources.take(str(_put(copy.parent / "beside.txt"))).size == 5


def test_a_folder_that_only_looks_a_little_like_it_is_none(home):
    """Somebody works on a program that has a config.json of its own, or on one that has a database."""
    _put(home / "work/app/config/config.json"), _put(home / "work/other/state/app.sqlite")
    assert [mail_sources.take(str(_put(home / "work" / each))).size for each in ("app/config/config.json", "app/a.txt", "other/state/app.sqlite")] == [5] * 3
    assert _why(_put(home / "work/vibe.sqlite")) == _why(_put(home / "work/vibe.sqlite-wal")) == "file_is_ours"  # The database alone, by its name.


@HERE
def test_no_other_way_leads_there(home):
    ours = _put(home / ".avibe/state/secret.txt")
    (home / "work/link.txt").symlink_to(ours)
    (home / "work/folder").symlink_to(ours.parent)
    (home / ".avibe/bots/coo").mkdir(parents=True)
    (home / ".avibe/bots/coo/link").symlink_to(ours)
    ways = [home / "work/link.txt", home / "work/folder/secret.txt", home / ".avibe/bots/coo/link", home / ".avibe/bots/../state/secret.txt"]
    if os.path.exists(home / ".AVIBE"):  # A disk on which both spellings are one folder.
        ways.append(home / ".AVIBE/State/secret.txt")
    assert [_why(way) for way in ways] == ["file_is_ours"] * len(ways)


@HERE
def test_only_an_ordinary_file_is_read(home):
    os.mkfifo(home / "work/pipe")
    assert [_why(path) for path in (home / "work/pipe", home / "work", home / "work/none", "/dev/zero")] == ["no_such_file"] * 4


def test_what_is_too_large_is_not_even_read(home, monkeypatch):
    path = _put(home / "work/a.bin", b"123456")
    assert _why(path, room=5) == "files_too_large" and mail_sources.take(str(path), room=6).size == 6


def test_a_file_that_somebody_still_writes_does_not_go(home, monkeypatch):
    path = _put(home / "work/a.bin", b"x" * (PIECE + 100))
    real = mail_sources._piece

    def grows(*args):
        try:
            return real(*args)
        finally:
            with open(path, "ab") as file:
                file.write(b"y")

    monkeypatch.setattr(mail_sources, "_piece", grows)
    assert _why(path) == "file_changed"


def test_a_disk_that_stops_in_the_middle_holds_nobody_up(home, monkeypatch):
    import threading
    import time

    path, goes_on, real = _put(home / "work/a.bin", b"x" * (PIECE + 100)), threading.Event(), mail_sources._piece
    monkeypatch.setattr(mail_sources, "_SECONDS", 0.3)
    monkeypatch.setattr(mail_sources, "_piece", lambda path, place: goes_on.wait(20) and None if place else real(path, place))
    began = time.monotonic()
    assert _why(path) == "no_such_file" and time.monotonic() - began < 5
    goes_on.set()


@pytest.mark.parametrize("change", ["other bytes", "longer", "shorter", "gone", "another file"])
def test_what_changed_meanwhile_is_never_sealed(home, change):
    data = b"a" * PIECE + b"b" * 10
    path = _put(home / "work/a.bin", data)
    source = mail_sources.take(str(path))
    if change == "gone":
        path.unlink()
    elif change == "another file":
        path.unlink()
        _put(path, b"c" * len(data))
    else:
        path.write_bytes(data[:-1] + b"c" if change == "other bytes" else data + b"b" if change == "longer" else data[:-1])
    with pytest.raises(MailError) as refused:
        mail_sources.read(source, 1)
    assert refused.value.code == ("no_such_file" if change == "gone" else "file_changed")
    if change in ("longer", "shorter"):  # Though the first piece is still what it was.
        with pytest.raises(MailError):
            mail_sources.read(source, 0)


def test_a_large_file_takes_no_room_in_memory(home):
    import tracemalloc

    path = home / "work/large.bin"
    with open(path, "wb") as file:
        file.truncate(5 * PIECE)
    tracemalloc.start()
    mail_sources.take(str(path))
    assert tracemalloc.get_traced_memory()[1] < 3 * PIECE
    tracemalloc.stop()


def test_a_copy_of_our_database_goes_nowhere_under_any_name(tmp_path, monkeypatch):
    """A partner makes one to look something up: every chat and the Vault's entries are in it."""
    from storage import models
    from storage.db import create_sqlite_engine

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    engine = create_sqlite_engine(tmp_path / "notes.txt")
    models.metadata.create_all(engine)
    engine.dispose()
    with pytest.raises(MailError) as refused:
        mail_sources.take(str(tmp_path / "notes.txt"))
    assert refused.value.code == "file_is_ours"
    from storage import session_archive
    renamed = tmp_path / 'unused.dat'
    with contextlib.closing(sqlite3.connect(renamed)) as archive:
        archive.executescript(session_archive.SCHEMA)
    assert _why(renamed) == 'file_is_ours'
    with contextlib.closing(sqlite3.connect(tmp_path / "his.db")) as own:
        own.execute("create table t(x)")
    assert mail_sources.take(str(tmp_path / "his.db")).size
    (tmp_path / "broken.db").write_bytes(b"SQLite format 3\0" + b"\xff" * 9000)  # Nothing that we could name.
    assert mail_sources.take(str(tmp_path / "broken.db")).size == 9016
