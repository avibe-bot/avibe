"""Tests for default/legacy Avibe home resolution and startup when ~/.avibe is deleted."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from config import paths


def _use_isolated_home(monkeypatch: pytest.MonkeyPatch, fake_home: Path) -> None:
    monkeypatch.delenv(paths.AVIBE_HOME_ENV, raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AVIBE_ALLOW_DEV_STATE_MIGRATION", "1")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(paths, "_service_home", None)


def _make_dir_symlink(link: Path, target: Path | str) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"Windows symlink privilege unavailable: {exc}")
        raise


@pytest.mark.parametrize("relative_link", [False, True])
def test_dangling_legacy_link_to_default_home_recreates_avibe_and_starts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    relative_link: bool,
) -> None:
    """Deleting ~/.avibe leaves ~/.vibe_remote -> ~/.avibe dangling; startup must recreate ~/.avibe cleanly."""
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    _use_isolated_home(monkeypatch, fake_home)

    avibe_dir = fake_home / paths.AVIBE_HOME_DIRNAME
    legacy_dir = fake_home / paths.LEGACY_HOME_DIRNAME
    _make_dir_symlink(legacy_dir, paths.AVIBE_HOME_DIRNAME if relative_link else avibe_dir)
    assert not avibe_dir.exists()
    assert legacy_dir.is_symlink()

    assert paths.get_vibe_remote_dir() == avibe_dir
    assert paths.migrate_default_home() == avibe_dir

    # Startup directory creation and service-lock home pinning succeed without FileExistsError.
    paths.ensure_data_dirs()
    assert avibe_dir.is_dir()
    assert (avibe_dir / "config").is_dir()
    assert (avibe_dir / "state").is_dir()
    assert (avibe_dir / "runtime").is_dir()
    assert legacy_dir.is_symlink() and legacy_dir.resolve() == avibe_dir.resolve()
    assert paths._safe_symlink_legacy_home(avibe_dir, legacy_dir) is True

    # Pinned service home (as set by vibe.runtime.acquire_service_instance_lock) points to ~/.avibe.
    lock_path = paths.get_runtime_dir() / "service.lock"
    paths.pin_service_home(lock_path.parent.parent)
    try:
        assert paths.get_vibe_remote_dir() == avibe_dir
    finally:
        paths.pin_service_home(None)


def test_real_legacy_folder_still_resolves_and_migrates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    _use_isolated_home(monkeypatch, fake_home)

    avibe_dir = fake_home / paths.AVIBE_HOME_DIRNAME
    legacy_dir = fake_home / paths.LEGACY_HOME_DIRNAME
    (legacy_dir / "config").mkdir(parents=True)
    (legacy_dir / "config" / "marker.txt").write_text("legacy", encoding="utf-8")

    assert paths.get_vibe_remote_dir() == legacy_dir
    paths.ensure_data_dirs()
    assert avibe_dir.is_dir()
    assert (avibe_dir / "config" / "marker.txt").read_text(encoding="utf-8") == "legacy"
    assert paths.get_vibe_remote_dir() == avibe_dir


def test_user_symlink_to_existing_custom_dir_stays_as_today(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    custom_target = tmp_path / "external-mounted" / "avibe-data"
    custom_target.mkdir(parents=True)
    _use_isolated_home(monkeypatch, fake_home)

    legacy_dir = fake_home / paths.LEGACY_HOME_DIRNAME
    _make_dir_symlink(legacy_dir, custom_target)

    assert paths.get_vibe_remote_dir() == legacy_dir
    assert paths.migrate_default_home() == custom_target.resolve()
    paths.ensure_data_dirs()
    assert (custom_target / "config").is_dir()
    assert not (fake_home / paths.AVIBE_HOME_DIRNAME).exists()


def test_explicit_avibe_home_env_stays_as_today(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    explicit = tmp_path / "custom-home"
    _use_isolated_home(monkeypatch, fake_home)
    # Even if ~/.vibe_remote is a dangling symlink to a missing external disk, AVIBE_HOME wins.
    _make_dir_symlink(fake_home / paths.LEGACY_HOME_DIRNAME, tmp_path / "unmounted-disk" / "avibe")
    monkeypatch.setenv(paths.AVIBE_HOME_ENV, str(explicit))

    assert paths.get_vibe_remote_dir() == explicit.resolve()
    assert paths.migrate_default_home() == explicit.resolve()
    paths.ensure_data_dirs()
    assert (explicit / "config").is_dir()


def test_user_dangling_symlink_to_missing_external_target_fails_clearly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A user-created symlink to an unmounted/missing external path must fail clearly, never create an empty home."""
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    missing_external = tmp_path / "unmounted-disk" / "avibe-data"
    _use_isolated_home(monkeypatch, fake_home)

    legacy_dir = fake_home / paths.LEGACY_HOME_DIRNAME
    _make_dir_symlink(legacy_dir, missing_external)

    with pytest.raises(FileNotFoundError, match="missing target"):
        paths.get_vibe_remote_dir()
    with pytest.raises(FileNotFoundError, match="missing target"):
        paths.migrate_default_home()
    with pytest.raises(FileNotFoundError, match="missing target"):
        paths.ensure_data_dirs()

    assert not (fake_home / paths.AVIBE_HOME_DIRNAME).exists()
    assert not missing_external.exists()
