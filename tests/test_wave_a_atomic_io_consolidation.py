"""Regression tests for Wave A PR-1 atomic I/O consolidation onto ``config.atomic_io``.

Verifies each migrated writer preserves its exact persisted bytes and format,
enforces owner-private POSIX ``0o600`` permissions (plus ``0o700`` parent
directories where required), and leaves existing destinations intact with zero
orphan temporary files when atomic publication fails.
"""

from __future__ import annotations

import base64
import errno
import io
import json
import os
import stat
import time
from pathlib import Path

import pytest

from config import atomic_io, paths
from core import control_ipc, show_git, show_pages, voice_codec_runtime, workbench_media
from core.git_binary import ResolvedGit
from modules.agents.acp import runtime_base as acp_runtime_base
from modules.agents.vibey.media import MediaSnapshots
from modules.agents.vibey.prompt_snapshot import SnapshotStore
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.sessions_service import SQLiteSessionsService
from vibe import desktop_backends

_PNG_SAMPLE = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"wave-a-atomic-io"


def _assert_mode_0600(path: Path) -> None:
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _assert_no_tmp_files(directory: Path) -> None:
    assert [p.name for p in directory.iterdir() if p.name.endswith(".tmp")] == []


def test_control_ipc_posix_writer_preserves_bytes_mode_and_cleans_up_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "runtime" / "control-ipc.json"
    first = control_ipc.ControlIpcDescriptor(
        schema_version=1,
        transport="tcp",
        host="127.0.0.1",
        port=45678,
        instance_id="a" * 32,
        bearer_token="A" * 43,
    )
    second = control_ipc.ControlIpcDescriptor(
        schema_version=1,
        transport="tcp",
        host="127.0.0.1",
        port=45679,
        instance_id="b" * 32,
        bearer_token="B" * 43,
    )

    control_ipc.write_descriptor_atomic(target, first)
    expected_bytes = (
        json.dumps(first.to_dict(), ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode("utf-8")
    assert target.read_bytes() == expected_bytes
    _assert_mode_0600(target)
    _assert_no_tmp_files(target.parent)

    def _boom(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.EIO, "injected replace failure")

    if os.name == "nt":
        monkeypatch.setattr(control_ipc.os, "replace", _boom)
    else:
        monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)

    with pytest.raises(OSError, match="injected replace failure"):
        control_ipc.write_descriptor_atomic(target, second)

    assert target.read_bytes() == expected_bytes
    _assert_no_tmp_files(target.parent)


def test_show_git_status_and_pointer_use_atomic_io_with_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(show_git, "_checkpoint_service_active", None)

    show_git._record_checkpoint_service_state(True)
    status_path = paths.get_show_git_runtime_status_path()
    initial_raw = status_path.read_bytes()
    assert initial_raw.endswith(b"\n")
    parsed = json.loads(initial_raw.decode("utf-8"))
    assert parsed["version"] == show_git._CHECKPOINT_STATUS_VERSION
    assert parsed["active"] is True
    assert parsed["service_pid"] == os.getpid()
    _assert_mode_0600(status_path)
    _assert_no_tmp_files(status_path.parent)

    workspace = tmp_path / "show-pages" / "ses_wavea"
    gitdir = tmp_path / "show-git" / "ses_wavea.git"
    workspace.mkdir(parents=True)
    gitdir.mkdir(parents=True)
    repo = show_git.ShowGitRepository(
        "ses_wavea",
        ResolvedGit(path=Path("/usr/bin/git"), source="system"),
        workspace=workspace,
        gitdir=gitdir,
    )
    repo._ensure_pointer(rewrite=True)
    pointer = workspace / ".git"
    expected_pointer = f"gitdir: {gitdir.resolve(strict=False)}\n".encode("utf-8")
    assert pointer.read_bytes() == expected_pointer
    _assert_mode_0600(pointer)
    _assert_no_tmp_files(workspace)

    def _boom(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)
    # _record_checkpoint_service_state logs and absorbs OSError while preserving old status.
    show_git._record_checkpoint_service_state(False)
    assert status_path.read_bytes() == initial_raw
    _assert_no_tmp_files(status_path.parent)

    # _ensure_pointer propagates OSError while preserving old pointer and cleaning temp.
    with pytest.raises(OSError, match="disk full"):
        repo._ensure_pointer(rewrite=True)
    assert pointer.read_bytes() == expected_pointer
    _assert_no_tmp_files(workspace)


def test_show_pages_favicon_write_preserves_bytes_mode_and_cleans_up_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    page_dir = tmp_path / "page"
    page_dir.mkdir(parents=True)
    (page_dir / "favicon.png").write_bytes(b"old-png")

    show_pages._write_root_favicon_atomically(page_dir, "svg", b"<svg>v1</svg>")
    svg_path = page_dir / "favicon.svg"
    assert svg_path.read_bytes() == b"<svg>v1</svg>"
    assert not (page_dir / "favicon.png").exists()
    _assert_mode_0600(svg_path)
    _assert_no_tmp_files(page_dir)

    def _boom(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)
    with pytest.raises(OSError, match="disk full"):
        show_pages._write_root_favicon_atomically(page_dir, "ico", b"new-ico")

    assert svg_path.read_bytes() == b"<svg>v1</svg>"
    assert not (page_dir / "favicon.ico").exists()
    _assert_no_tmp_files(page_dir)


def test_voice_codec_shipped_marker_uses_atomic_io_and_maps_enospc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(voice_codec_runtime, "bundled_signature_valid", lambda _lib: True)
    monkeypatch.setattr(voice_codec_runtime, "_probe_version", lambda _lib: "1.5.2")
    monkeypatch.setattr(voice_codec_runtime, "status", lambda: {"state": "installed"})

    result = voice_codec_runtime._enable_shipped(tmp_path / "libopus.dylib", lambda _step: None)
    assert result == {"ok": True, "state": "installed"}

    marker = voice_codec_runtime._enabled_marker()
    assert marker.read_bytes() == b'{"enabled": true}\n'
    _assert_mode_0600(marker)
    _assert_no_tmp_files(marker.parent)

    def _disk_full(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr(atomic_io, "replace_snapshot", _disk_full)
    failed = voice_codec_runtime._enable_shipped(tmp_path / "libopus.dylib", lambda _step: None)
    assert failed == {"ok": False, "error": "disk_full"}
    assert marker.read_bytes() == b'{"enabled": true}\n'
    _assert_no_tmp_files(marker.parent)


def test_workbench_media_staged_swap_uses_replace_snapshot_and_cleans_up_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    sessions = SQLiteSessionsService(paths.get_sqlite_state_path())
    try:
        sid = sessions.reserve_standalone_agent_session(agent_backend="vibey", session_anchor="wavea")
        swaps: list[tuple[Path, Path]] = []
        original_replace = workbench_media.replace_snapshot

        def _spy_replace(src: str | Path, dst: Path) -> None:
            swaps.append((Path(src), Path(dst)))
            original_replace(src, dst)

        monkeypatch.setattr(workbench_media, "replace_snapshot", _spy_replace)
        with sessions.engine.begin() as conn:
            materialized = workbench_media.materialize_workbench_attachment(
                conn,
                scope_id=None,
                session_id=sid,
                file_name="sample.png",
                content_type="image/png",
                source=io.BytesIO(_PNG_SAMPLE),
            )
        dest = Path(materialized.path)
        assert len(swaps) == 1
        assert swaps[0][1] == dest
        assert dest.read_bytes() == _PNG_SAMPLE
        _assert_no_tmp_files(dest.parent)

        def _boom(_src: str | Path, _dst: Path) -> None:
            raise OSError(errno.EIO, "swap failed")

        monkeypatch.setattr(workbench_media, "replace_snapshot", _boom)
        with sessions.engine.begin() as conn:
            with pytest.raises(OSError, match="swap failed"):
                workbench_media.materialize_workbench_attachment(
                    conn,
                    scope_id=None,
                    session_id=sid,
                    file_name="broken.png",
                    content_type="image/png",
                    source=io.BytesIO(_PNG_SAMPLE),
                )
        _assert_no_tmp_files(dest.parent)
    finally:
        sessions.close()


def test_desktop_backends_descriptor_preserves_bytes_0700_dir_0600_file_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "backends" / "current.json"
    first = {"backend": "codex", "version": "1.0.0"}
    second = {"backend": "codex", "version": "2.0.0"}

    desktop_backends._write_current_descriptor(target, first)
    expected = (json.dumps(first, sort_keys=True) + "\n").encode("utf-8")
    assert target.read_bytes() == expected
    if os.name != "nt":
        assert stat.S_IMODE(target.parent.stat().st_mode) & 0o077 == 0
    _assert_mode_0600(target)
    _assert_no_tmp_files(target.parent)

    def _boom(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.EIO, "replace failed")

    monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)
    with pytest.raises(OSError, match="replace failed"):
        desktop_backends._write_current_descriptor(target, second)

    assert target.read_bytes() == expected
    _assert_no_tmp_files(target.parent)


def test_acp_reply_image_preserves_bytes_modes_and_cleans_up_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    encoded = base64.b64encode(_PNG_SAMPLE).decode("ascii")

    written = acp_runtime_base._write_reply_image_bytes("rt-key-1", encoded, "image/png", "acp-test")
    assert written is not None
    assert written.read_bytes() == _PNG_SAMPLE
    if os.name != "nt":
        assert stat.S_IMODE(written.parent.stat().st_mode) & 0o077 == 0
    _assert_mode_0600(written)
    _assert_no_tmp_files(written.parent)

    other_bytes = b"\x89PNG\r\n\x1a\n" + b"second-image-payload"
    other_encoded = base64.b64encode(other_bytes).decode("ascii")

    def _boom(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)
    failed = acp_runtime_base._write_reply_image_bytes("rt-key-1", other_encoded, "image/png", "acp-test")
    assert failed is None
    _assert_no_tmp_files(written.parent)


def test_vibey_media_store_atomic_io_and_sweep_cleans_both_temp_formats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    root = tmp_path / "media"
    try:
        media = MediaSnapshots(engine, root)
        stored = media._store(_PNG_SAMPLE, "image/png")
        assert stored.read_bytes() == _PNG_SAMPLE
        _assert_mode_0600(stored)
        _assert_no_tmp_files(root)

        def _boom(_src: str | Path, _dst: Path) -> None:
            raise OSError(errno.EIO, "replace failed")

        monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)
        with pytest.raises(OSError, match="replace failed"):
            media._store(b"\x89PNG\r\n\x1a\n" + b"other-image", "image/png")
        _assert_no_tmp_files(root)

        # Sweep recognizes both legacy temp files and write_atomic's .<sha256>.<ext>.<rand>.tmp.
        old = time.time() - 48 * 3600
        legacy_tmp = root / f".{'a' * 64}.0123abcd.tmp"
        atomic_tmp = root / f".{'b' * 64}.png.ab12_cd3.tmp"
        foreign = root / "keep-me.tmp"
        legacy_tmp.write_bytes(b"legacy")
        atomic_tmp.write_bytes(b"atomic")
        foreign.write_bytes(b"foreign")
        for candidate in (legacy_tmp, atomic_tmp, foreign):
            os.utime(candidate, (old, old))

        removed, freed = media.sweep()
        assert removed == 2
        assert freed == len(b"legacy") + len(b"atomic")
        assert not legacy_tmp.exists()
        assert not atomic_tmp.exists()
        assert foreign.exists()
    finally:
        engine.dispose()


def test_vibey_prompt_snapshot_write_bytes_uses_atomic_io_and_cleans_up_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "prompts" / "ses_wavea" / "snapshot.json"
    first = b'{"version":1,"text":"hello"}\n'
    second = b'{"version":2,"text":"updated"}\n'

    SnapshotStore._write_bytes(target, first)
    assert target.read_bytes() == first
    _assert_mode_0600(target)
    _assert_no_tmp_files(target.parent)

    def _boom(_src: str | Path, _dst: Path) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(atomic_io, "replace_snapshot", _boom)
    with pytest.raises(OSError, match="disk full"):
        SnapshotStore._write_bytes(target, second)

    assert target.read_bytes() == first
    _assert_no_tmp_files(target.parent)
