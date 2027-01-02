"""Tests for offline local CLI commands `vibe data archive restore` and `vibe data archive rehydrate-all`."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from storage import archive_maintenance, archive_restore, session_archive
from tests.test_archive_reads import SID, freeze, history  # noqa: F401
from vibe import authorization, cli, cli_archive


def _bind_home(tmp_path: Path, db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = db_path.parent.parent
    monkeypatch.setenv("AVIBE_HOME", str(home))
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: home)
    monkeypatch.setattr(paths, "get_state_dir", lambda: db_path.parent)
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)
    monkeypatch.setattr(paths, "get_state_backups_dir", lambda: db_path.parent / "backups")
    return home


def test_archive_cli_parser_and_local_admission() -> None:
    parser = cli.build_parser()
    a1 = parser.parse_args(["data", "archive", "restore", "/tmp/bak.archive.sqlite", "--json"])
    assert (a1.command, a1.data_command, a1.archive_command, a1.source, a1.json) == (
        "data",
        "archive",
        "restore",
        "/tmp/bak.archive.sqlite",
        True,
    )
    a2 = parser.parse_args(["data", "archive", "rehydrate-all"])
    assert (a2.command, a2.data_command, a2.archive_command, a2.json) == ("data", "archive", "rehydrate-all", False)

    assert cli._CLI_COMMAND_FLOORS[("data", "archive", "restore")] == "member"
    assert cli._CLI_COMMAND_FLOORS[("data", "archive", "rehydrate-all")] == "member"

    # Represented remote invocations (even Owner) must still be refused (local terminal only),
    # and Viewers must be refused by the member floor.
    remote_owner = authorization.instance_owner_context()
    with authorization.invocation_authority(remote_owner):
        with pytest.raises(cli.TaskCliError) as exc_info:
            cli._require_command_path_admission(("data", "archive", "restore"))
        assert exc_info.value.code == "forbidden"
        with pytest.raises(cli.TaskCliError) as exc_info2:
            cli._require_command_path_admission(("data", "archive", "rehydrate-all"))
        assert exc_info2.value.code == "forbidden"

    viewer_ctx = authorization.context_from_session_payload({"role": "viewer"})
    with authorization.invocation_authority(viewer_ctx):
        with pytest.raises(cli.TaskCliError) as exc_info3:
            cli._require_command_path_admission(("data", "archive", "restore"))
        assert exc_info3.value.code == "instance_access_forbidden"


def test_archive_cli_never_creates_missing_home_or_runs_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_home = tmp_path / "does-not-exist"
    monkeypatch.setenv("AVIBE_HOME", str(missing_home))
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: missing_home)
    monkeypatch.setattr(paths, "get_state_dir", lambda: missing_home / "state")
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: missing_home / "state" / "vibe.sqlite")

    def _boom(*_a, **_kw):
        raise AssertionError("CLI archive commands must never call migrations or engine setup")

    monkeypatch.setattr("storage.importer.ensure_sqlite_state", _boom)

    assert cli_archive.cmd_archive_restore(SimpleNamespace(source=str(tmp_path / "no.sqlite"), json=True)) == 1
    assert not missing_home.exists()
    out = json.loads(capsys.readouterr().err)
    assert out["code"] == "archive_restore_refused"
    assert "Archive restore refused" in out["error"]

    assert cli_archive.cmd_archive_rehydrate_all(SimpleNamespace(json=True)) == 1
    assert not missing_home.exists()
    out2 = json.loads(capsys.readouterr().err)
    assert out2["code"] == "archive_restore_refused"
    assert "Could not open this Avibe home or its database safely" in out2["error"]
    assert "AVIBE_HOME" in out2["hint"]
    assert "Archive restore refused" not in out2["error"]
    assert "Pass the matching" not in out2["hint"]


def test_archive_cli_restore_and_rehydrate_all_end_to_end(
    history: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from vibe import runtime

    # Place history DB at <home>/state/vibe.sqlite as offline_pair requires.
    home = tmp_path / "real_home"
    state = home / "state"
    state.mkdir(parents=True)
    db_path = state / "vibe.sqlite"
    shutil.copyfile(history, db_path)
    cold = freeze(db_path)
    backup_copy = tmp_path / "2027-01-03.archive.sqlite"
    shutil.copyfile(cold, backup_copy)

    _bind_home(tmp_path, db_path, monkeypatch)
    monkeypatch.setattr(runtime, "offline_maintenance", lambda: closing(SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(archive_restore.shutil, "disk_usage", lambda _p: SimpleNamespace(free=100 << 30))

    # Break archive.sqlite and verify vibe.sqlite bytes stay identical across CLI restore.
    hot_before = db_path.read_bytes()
    cold.write_bytes(b"corrupt-archive-bytes")

    assert cli_archive.cmd_archive_restore(SimpleNamespace(source=str(backup_copy), json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["kind"] == "archive_restore"
    assert payload["verified_sessions"] == 1
    assert payload["displaced_path"] and Path(payload["displaced_path"]).is_file()
    assert payload["uncleaned_purges"] == []
    assert db_path.read_bytes() == hot_before

    # Now run `vibe data archive rehydrate-all` in human text mode and verify conversation returns to vibe.sqlite.
    assert cli_archive.cmd_archive_rehydrate_all(SimpleNamespace(json=False)) == 0
    text_out = capsys.readouterr().out
    assert "Returned 1 archived conversation" in text_out
    assert "archive.sqlite was kept in place" in text_out
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM state_meta WHERE key GLOB 'archive.live:*'").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM messages WHERE session_id = ?", (SID,)).fetchone()[0] >= 1

    # Second rehydrate-all is a clean no-op.
    assert cli_archive.cmd_archive_rehydrate_all(SimpleNamespace(json=False)) == 0
    assert "No archived conversations needed returning" in capsys.readouterr().out


def test_archive_cli_surfaces_uncleaned_purges_and_error_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        archive_restore,
        "restore",
        lambda src: {
            "restored_path": "/h/state/archive.sqlite",
            "displaced_path": "/h/state/replaced-archive/archive.sqlite",
            "source_path": str(src),
            "verified_sessions": 2,
            "generations": ["gen1", "gen2"],
            "uncleaned_purges": ["gen_deleted_1", "gen_deleted_2"],
        },
    )
    # Plain text mode surfaces uncleaned_purges in plain language.
    assert cli_archive.cmd_archive_restore(SimpleNamespace(source="/tmp/old.archive.sqlite", json=False)) == 0
    out = capsys.readouterr().out
    assert "Restored archive.sqlite for 2 archived conversations" in out
    assert "Live vibe.sqlite and device state were not modified." in out
    assert "Previous archive file preserved at /h/state/replaced-archive/archive.sqlite." in out
    assert "2 permanently deleted conversation(s) are not in this older backup" in out
    assert "gen_deleted_1, gen_deleted_2" in out

    # JSON mode also includes non-empty uncleaned_purges verbatim.
    assert cli_archive.cmd_archive_restore(SimpleNamespace(source="/tmp/old.archive.sqlite", json=True)) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["uncleaned_purges"] == ["gen_deleted_1", "gen_deleted_2"]

    all_codes = (
        "service_running",
        "archive_busy",
        "insufficient_space",
        "archive_unavailable",
        "archive_restore_refused",
        "archive_schema_mismatch",
        "archive_cleanup_pending",
        "rowid_occupied",
        "key_conflict",
    )
    for code in all_codes:
        monkeypatch.setattr(
            archive_restore,
            "restore",
            lambda _src, c=code: (_ for _ in ()).throw(archive_restore.ArchiveMaintenanceError(c)),
        )
        assert cli_archive.cmd_archive_restore(SimpleNamespace(source="/tmp/x.sqlite", json=True)) == 1
        err_r = json.loads(capsys.readouterr().err)
        assert err_r["code"] == code
        assert "strict-slot mode" not in (err_r.get("hint") or "")

        monkeypatch.setattr(
            archive_maintenance,
            "rehydrate_all",
            lambda c=code: (_ for _ in ()).throw(archive_restore.ArchiveMaintenanceError(c)),
        )
        assert cli_archive.cmd_archive_rehydrate_all(SimpleNamespace(json=True)) == 1
        err_h = json.loads(capsys.readouterr().err)
        assert err_h["code"] == code
        # rehydrate-all must never falsely claim "Nothing was changed" or print restore-source copy.
        assert "Nothing was changed" not in err_h["error"]
        assert "Archive restore refused" not in err_h["error"]
        assert "strict-slot mode" not in (err_h.get("hint") or "")
        if code == "archive_schema_mismatch":
            assert "start it once" in err_h["hint"] and "newer Avibe" in err_h["hint"]
        if code == "archive_unavailable":
            assert "vibe data archive restore <backup>" in err_h["hint"]
            assert "conversations already returned stay" in err_h["error"]
        if code == "insufficient_space":
            assert "conversations already returned stay" in err_h["error"]
            assert "vibe data archive rehydrate-all" in err_h["hint"]


def test_archive_cli_rehydrate_all_partial_failure_does_not_claim_nothing_changed(
    history: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from vibe import runtime

    home = tmp_path / "partial_home"
    state = home / "state"
    state.mkdir(parents=True)
    db_path = state / "vibe.sqlite"
    shutil.copyfile(history, db_path)
    freeze(db_path)
    _bind_home(tmp_path, db_path, monkeypatch)
    monkeypatch.setattr(runtime, "offline_maintenance", lambda: closing(SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(archive_restore.shutil, "disk_usage", lambda _p: SimpleNamespace(free=100 << 30))

    # Wrap _replay so conversation 1 commits to vibe.sqlite, then insufficient_space fires right after.
    real_replay = archive_maintenance._replay

    def replay_then_fail(*args, **kwargs):
        real_replay(*args, **kwargs)
        raise archive_restore.ArchiveMaintenanceError("insufficient_space")

    monkeypatch.setattr(archive_maintenance, "_replay", replay_then_fail)
    assert cli_archive.cmd_archive_rehydrate_all(SimpleNamespace(json=True)) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "insufficient_space"
    assert "Nothing was changed" not in err["error"]
    assert "already returned stay" in err["error"]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM state_meta WHERE key GLOB 'archive.live:*'").fetchone() == (0,)
