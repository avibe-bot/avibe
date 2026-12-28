"""Properties every caller of ``write_atomic`` relies on.

Stated as properties rather than as a list of call sites: the whole point of
folding nineteen modules onto one function is that the next caller inherits
these guarantees without anybody remembering to extend a list here.
"""

from __future__ import annotations

import json
import os
import threading

import pytest

from config import atomic_io
from config.atomic_io import read_snapshot, write_atomic


def test_write_atomic_creates_missing_parent_directories(tmp_path) -> None:
    target = tmp_path / "deep" / "nested" / "state.json"

    write_atomic(target, json.dumps({"ok": True}))

    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


@pytest.mark.parametrize("payload", ["héllo\n", b"h\xc3\xa9llo\n"])
def test_write_atomic_round_trips_text_and_bytes(tmp_path, payload) -> None:
    target = tmp_path / "payload.bin"

    write_atomic(target, payload)

    assert target.read_bytes() == b"h\xc3\xa9llo\n"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_write_atomic_result_is_owner_private_even_over_a_loose_file(tmp_path) -> None:
    """No window in which a file holding agent credentials is world-readable."""

    target = tmp_path / "auth.json"
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o644)

    write_atomic(target, "{}\n")

    assert target.stat().st_mode & 0o777 == 0o600


def test_write_atomic_leaves_the_destination_intact_when_the_swap_fails(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "state.json"
    write_atomic(target, "original")

    monkeypatch.setattr(
        atomic_io,
        "replace_snapshot",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("replace failed")),
    )
    with pytest.raises(OSError):
        write_atomic(target, "replacement")

    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.glob(f".{target.name}.*")) == []


def test_write_atomic_leaves_no_temp_file_when_the_payload_cannot_be_persisted(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "state.json"

    monkeypatch.setattr(
        atomic_io.os,
        "fsync",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError):
        write_atomic(target, "never lands")

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows write-through replacement")
def test_required_directory_sync_replaces_only_after_windows_confirms_the_move(
    tmp_path,
) -> None:
    target = tmp_path / "publication.json"
    target.write_text("before", encoding="utf-8")

    write_atomic(target, "after", require_directory_sync=True)

    assert target.read_text(encoding="utf-8") == "after"
    assert list(tmp_path.glob(f".{target.name}.*")) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows write-through replacement")
def test_required_directory_sync_uses_write_through_replacement(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "publication.json"
    target.write_text("before", encoding="utf-8")
    calls = []

    def replace(source, destination, flags):
        calls.append((source, destination, flags))
        os.replace(source, destination)

    monkeypatch.setattr(atomic_io, "_move_file_ex_windows", replace)

    write_atomic(target, "after", require_directory_sync=True)

    assert [(destination, flags) for _source, destination, flags in calls] == [
        (
            target,
            atomic_io._WINDOWS_MOVEFILE_REPLACE_EXISTING
            | atomic_io._WINDOWS_MOVEFILE_WRITE_THROUGH,
        )
    ]
    assert target.read_text(encoding="utf-8") == "after"
    assert list(tmp_path.glob(f".{target.name}.*")) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows write-through replacement")
def test_required_directory_sync_retries_transient_windows_refusal(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "publication.json"
    target.write_text("before", encoding="utf-8")
    calls = []
    pauses = []

    def replace(source, destination, flags):
        calls.append(flags)
        if len(calls) < 3:
            raise OSError(None, "sharing violation", destination, 32)
        os.replace(source, destination)

    monkeypatch.setattr(atomic_io, "_move_file_ex_windows", replace)
    monkeypatch.setattr(atomic_io.time, "sleep", pauses.append)

    write_atomic(target, "after", require_directory_sync=True)

    assert calls == [
        atomic_io._WINDOWS_MOVEFILE_REPLACE_EXISTING
        | atomic_io._WINDOWS_MOVEFILE_WRITE_THROUGH
    ] * 3
    assert pauses == list(atomic_io._WINDOWS_REPLACE_RETRY_PAUSES[:2])
    assert target.read_text(encoding="utf-8") == "after"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Windows write-through replacement")
async def test_required_directory_sync_does_not_retry_on_an_event_loop(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "publication.json"
    target.write_text("before", encoding="utf-8")
    calls = []

    def refuse(_source, destination, _flags):
        calls.append(destination)
        raise OSError(None, "sharing violation", destination, 32)

    def unexpected_sleep(_seconds):
        pytest.fail("strict Windows replacement slept on the event loop")

    monkeypatch.setattr(atomic_io, "_move_file_ex_windows", refuse)
    monkeypatch.setattr(atomic_io.time, "sleep", unexpected_sleep)

    with pytest.raises(OSError):
        write_atomic(target, "after", require_directory_sync=True)

    assert calls == [target]
    assert target.read_text(encoding="utf-8") == "before"


@pytest.mark.skipif(os.name != "nt", reason="Windows write-through replacement")
def test_required_directory_sync_propagates_real_windows_refusal(tmp_path) -> None:
    target = tmp_path / "publication.json"
    target.write_text("before", encoding="utf-8")

    with target.open("rb"):
        with pytest.raises(OSError) as raised:
            write_atomic(target, "after", require_directory_sync=True)

    assert raised.value.winerror in atomic_io._WINDOWS_REPLACE_TRANSIENT_ERRORS
    assert target.read_text(encoding="utf-8") == "before"
    assert list(tmp_path.glob(f".{target.name}.*")) == []


def test_concurrent_writers_publish_whole_payloads_never_fragments(tmp_path) -> None:
    """A per-call unique temp name is what keeps overlapping writers honest.

    A shared ``<name>.tmp`` would let one writer's ``os.replace`` publish another
    writer's half-flushed bytes; readers would see a payload nobody wrote.
    """

    target = tmp_path / "status.json"
    payloads = [json.dumps({"writer": index, "filler": "x" * 40_000}) for index in range(8)]
    whole = set(payloads)
    # A set, not a list: no assertion below reads how *many* times the reader got
    # through, only which distinct payloads it saw. Keeping every read instead
    # ties this test's memory to how slow the disk is -- the reader spins until
    # the writers finish, so a slower filesystem buys more 40KB strings, and the
    # resulting paging slows the writers it is waiting on. That feedback loop
    # measured 3.5GB RSS and 216s on an IO-constrained container against the 1s
    # this file records on CI. Deduplicating keeps it bounded by the payload set
    # and loses nothing: a torn read is a value outside ``whole`` either way.
    observed: set[str] = set()
    errors: list[BaseException] = []
    stop = threading.Event()

    def _write(payload: str) -> None:
        try:
            for _ in range(20):
                write_atomic(target, payload)
        except BaseException as exc:
            errors.append(exc)

    def _read() -> None:
        while not stop.is_set():
            try:
                observed.add(read_snapshot(target, encoding="utf-8"))
            except FileNotFoundError:
                continue

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    writers = [threading.Thread(target=_write, args=(payload,)) for payload in payloads]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    stop.set()
    reader.join(timeout=5)

    assert not errors
    assert target.read_text(encoding="utf-8") in whole
    assert observed, "reader never managed to observe the file"
    assert observed <= whole
    assert list(tmp_path.glob(f".{target.name}.*")) == []


def test_write_atomic_replaces_a_symlink_by_default(tmp_path) -> None:
    """State this process owns: resolving a planted symlink is the wrong answer."""

    real = tmp_path / "elsewhere.json"
    real.write_text("untouched", encoding="utf-8")
    link = tmp_path / "state.json"
    link.symlink_to(real)

    write_atomic(link, "mine")

    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "mine"
    assert real.read_text(encoding="utf-8") == "untouched"


def test_write_atomic_follows_a_symlink_when_asked(tmp_path) -> None:
    """A user's dotfiles link must survive an edit to the file it stands for."""

    real = tmp_path / "dotfiles" / "CLAUDE.md"
    real.parent.mkdir()
    real.write_text("old", encoding="utf-8")
    link = tmp_path / "CLAUDE.md"
    link.symlink_to(real)

    write_atomic(link, "new", follow_symlinks=True)

    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("missing", ["fchmod", "O_DIRECTORY"])
def test_write_atomic_does_not_require_optional_os_attributes(
    tmp_path, monkeypatch, missing
) -> None:
    """Neither is available everywhere Avibe runs; both are only ever nice to have."""

    monkeypatch.delattr(atomic_io.os, missing, raising=False)
    target = tmp_path / "state.json"

    write_atomic(target, "portable")

    assert target.read_text(encoding="utf-8") == "portable"


@pytest.mark.parametrize("mode", [0o400, 0o600, 0o640, 0o644, 0o755])
def test_explicit_mode_is_durable_before_guard_and_publication(tmp_path, monkeypatch, mode):
    target = tmp_path / "profile"
    target.write_bytes(b"before")
    target.chmod(0o600)
    flushed = []
    fsync = os.fsync

    def record_sync(descriptor):
        info = os.fstat(descriptor)
        flushed.append((info.st_ino, info.st_mode & 0o777))
        fsync(descriptor)

    def guard():
        assert target.read_bytes() == b"before"
        [temporary] = tmp_path.glob(".profile.*")
        assert temporary.read_bytes() == b"after"
        info = temporary.stat()
        assert info.st_mode & 0o777 == mode
        assert (info.st_ino, mode) in flushed

    monkeypatch.setattr(atomic_io.os, "fsync", record_sync)
    write_atomic(target, b"after", mode=mode, before_replace=guard)
    assert target.read_bytes() == b"after"
    assert target.stat().st_mode & 0o777 == mode
    assert list(tmp_path.glob(".profile.*")) == []


def test_failed_before_replace_guard_preserves_external_state_and_cleans_temporary(tmp_path):
    target = tmp_path / "profile"
    target.write_bytes(b"before")

    def guard():
        target.write_bytes(b"external state")
        target.chmod(0o600)
        raise RuntimeError("fixture consent changed")

    with pytest.raises(RuntimeError, match="fixture consent changed"):
        write_atomic(target, b"after", mode=0o644, before_replace=guard)
    assert target.read_bytes() == b"external state"
    assert target.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.glob(".profile.*")) == []


@pytest.mark.parametrize("mode", [-1, 0o1000, True, "0644", None])
def test_invalid_explicit_mode_cannot_create_or_replace_state(tmp_path, mode):
    target = tmp_path / "uncreated" / "state"
    with pytest.raises(ValueError):
        write_atomic(target, b"no write", mode=mode)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("failure", ["fchmod", "fsync", "replace"])
def test_explicit_mode_failure_cleans_temporary_without_changing_target(tmp_path, monkeypatch, failure):
    target = tmp_path / "profile"
    target.write_bytes(b"before")
    target.chmod(0o600)

    def fail(*args, **kwargs):
        raise OSError("fixture publication failed")

    if failure == "replace":
        monkeypatch.setattr(atomic_io, "replace_snapshot", fail)
    else:
        monkeypatch.setattr(atomic_io.os, failure, fail)
    with pytest.raises(OSError):
        write_atomic(target, b"after", mode=0o644)
    assert target.read_bytes() == b"before"
    assert target.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.glob(".profile.*")) == []


def test_explicit_mode_fallback_changes_only_the_unpublished_inode(tmp_path, monkeypatch):
    target = tmp_path / "profile"
    calls = []
    chmod = os.chmod
    monkeypatch.delattr(atomic_io.os, "fchmod")

    def record_chmod(path, mode):
        assert path != target
        calls.append(mode)
        chmod(path, mode)

    monkeypatch.setattr(atomic_io.os, "chmod", record_chmod)
    write_atomic(target, b"after", mode=0o640)
    assert calls == [0o640]
    assert target.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("mask", [0o200, 0o400, 0o777])
@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_captured_publication_mode_is_not_narrowed_by_umask(tmp_path, mask, mode):
    target = tmp_path / "profile"
    target.write_bytes(b"before")
    previous_mask = os.umask(mask)
    try:
        write_atomic(target, b"after", mode=mode)
    finally:
        os.umask(previous_mask)
    assert target.read_bytes() == b"after"
    assert target.stat().st_mode & 0o777 == mode


def test_default_publication_mode_is_exact_under_restrictive_umask(tmp_path):
    target = tmp_path / "state"
    previous_mask = os.umask(0o777)
    try:
        write_atomic(target, b"state")
    finally:
        os.umask(previous_mask)
    assert target.read_bytes() == b"state"
    assert target.stat().st_mode & 0o777 == 0o600
