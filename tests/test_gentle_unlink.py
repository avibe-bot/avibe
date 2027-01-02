"""Tests for incremental background-priority file deletion (storage/gentle_unlink.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from storage import gentle_unlink as gu


def test_gentle_unlink_small_file_unlinks_directly_without_truncate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "small.sqlite"
    target.write_bytes(b"x" * 1024)
    truncates: list[int] = []
    monkeypatch.setattr(gu.os, "ftruncate", lambda fd, size: truncates.append(size))

    assert gu.gentle_unlink(target, threshold_bytes=4096, chunk_bytes=512, pause_seconds=0) is True
    assert not target.exists()
    assert truncates == []


def test_gentle_unlink_large_file_renames_first_then_truncates_in_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "2027-01-01.sqlite"
    target.write_bytes(b"A" * 5000)

    events: list[tuple[str, object]] = []
    real_replace = os.replace
    real_ftruncate = os.ftruncate

    def tracked_replace(src, dst):
        events.append(("replace", (Path(src).name, Path(dst).name)))
        return real_replace(src, dst)

    def tracked_ftruncate(fd, size):
        # The original backup name must already be gone before any truncation starts.
        assert not target.exists()
        events.append(("ftruncate", size))
        return real_ftruncate(fd, size)

    monkeypatch.setattr(gu.os, "replace", tracked_replace)
    monkeypatch.setattr(gu.os, "ftruncate", tracked_ftruncate)
    monkeypatch.setattr(gu.time, "sleep", lambda s: events.append(("sleep", s)))

    assert gu.gentle_unlink(target, threshold_bytes=2048, chunk_bytes=1500, pause_seconds=0.01) is True
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []

    assert events[0][0] == "replace"
    src_name, dst_name = events[0][1]
    assert src_name == "2027-01-01.sqlite"
    assert dst_name.startswith(gu.DELETING_PREFIX)
    trunc_sizes = [val for kind, val in events if kind == "ftruncate"]
    assert trunc_sizes == [3500, 2000, 500, 0]
    sleeps = [val for kind, val in events if kind == "sleep"]
    assert sleeps == [0.01, 0.01, 0.01]


def test_gentle_unlink_never_truncates_symlink_target(tmp_path: Path) -> None:
    real = tmp_path / "real.sqlite"
    real.write_bytes(b"important" * 1000)
    link = tmp_path / "link.sqlite"
    link.symlink_to(real)

    assert gu.gentle_unlink(link, threshold_bytes=10, chunk_bytes=10, pause_seconds=0) is True
    assert not link.exists() and not link.is_symlink()
    assert real.read_bytes() == b"important" * 1000


def test_gentle_unlink_and_dir_fd_unlink_multiply_hardlinked_files_without_truncating(tmp_path: Path) -> None:
    payload = b"retained-snapshot-bytes" * 400
    a = tmp_path / "backup_a.sqlite"
    b = tmp_path / "retained_link.sqlite"
    a.write_bytes(payload)
    os.link(a, b)
    assert a.stat().st_nlink == 2

    assert gu.gentle_unlink(a, threshold_bytes=100, chunk_bytes=128, pause_seconds=0) is True
    assert not a.exists()
    assert b.read_bytes() == payload
    assert b.stat().st_nlink == 1

    # Also test gentle_unlink_at (dir_fd variant) on a multiply-linked file.
    c = tmp_path / "backup_c.sqlite"
    os.link(b, c)
    assert c.stat().st_nlink == 2
    dir_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        assert gu.gentle_unlink_at(dir_fd, "backup_c.sqlite", threshold_bytes=100, chunk_bytes=128, pause_seconds=0) is True
    finally:
        os.close(dir_fd)
    assert not c.exists()
    assert b.read_bytes() == payload


def test_sweep_deleting_files_finishes_interrupted_truncation_and_ignores_other_files(tmp_path: Path) -> None:
    keep = tmp_path / "2027-01-03.sqlite"
    keep.write_bytes(b"live-copy")
    half = tmp_path / f"{gu.DELETING_PREFIX}2027-01-01.sqlite.999.12345"
    half.write_bytes(b"half-truncated" * 500)
    unrelated_dir = tmp_path / f"{gu.DELETING_PREFIX}subdir"
    unrelated_dir.mkdir()

    removed = gu.sweep_deleting_files(tmp_path, threshold_bytes=100, chunk_bytes=512, pause_seconds=0)
    assert removed == 1
    assert not half.exists()
    assert keep.read_bytes() == b"live-copy"
    assert unrelated_dir.is_dir()
