"""Source assembly must reach Cargo for the current native fixture contract.

Collection never enters build_native_probe.main(). Exercise its exact archive
adaptations, but stop at the build boundary: no native binary is built or run.
"""

import hashlib
import io
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from unittest import mock

import build_native_probe

MODES = ("updater", "shell", "account", "update-consumers", "app-windows")


def assert_mode_assembles_before_cargo(tmp_path: Path, mode: str) -> None:
    root = Path(__file__).resolve().parents[4]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    bundle = tmp_path / "bundle.tar.gz"
    with tarfile.open(bundle, "w:gz") as archive:
        content = b'<meta name="avibe-desktop-client-version" content="1">'
        entry = tarfile.TarInfo("account/index.html")
        entry.size = len(content)
        archive.addfile(entry, io.BytesIO(content))
    arguments = [
        "build_native_probe.py", "--source", str(root), "--head", head,
        "--bundle", str(bundle), "--bundle-sha256", hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "--output", str(tmp_path / "assembly"), "--target-dir", str(tmp_path / "target"),
    ]
    if mode in ("shell", "update-consumers", "app-windows"):
        arguments.append("--shell-consumers")
    if mode in ("account", "update-consumers", "app-windows"):
        arguments.append("--account-feedback")
    if mode == "update-consumers":
        arguments.append("--update-consumers")
    if mode == "app-windows":
        arguments.append("--app-windows")
    run = subprocess.run

    class CargoReached(Exception):
        pass

    def before_build(command, **kwargs):
        if command[0] == "cargo":
            assert command[:2] == ["cargo", "build"]
            assert Path(kwargs["cwd"]).is_relative_to(tmp_path)
            raise CargoReached
        assert command[:2] in (["git", "rev-parse"], ["git", "archive"])
        return run(command, **kwargs)

    with mock.patch.object(sys, "argv", arguments), mock.patch.object(subprocess, "run", before_build):
        try:
            build_native_probe.main()
        except CargoReached:
            return
        raise AssertionError(f"build_native_probe.main() did not reach cargo build for mode {mode!r}")


try:
    import pytest
except ModuleNotFoundError:
    pytest = None

if pytest is not None:
    @pytest.mark.parametrize("mode", MODES)
    def test_current_native_probe_source_assembles_before_cargo(tmp_path, mode):
        assert_mode_assembles_before_cargo(tmp_path, mode)


def main() -> None:
    for mode in MODES:
        with tempfile.TemporaryDirectory(prefix=f"probe-assembly-{mode}-") as raw:
            assert_mode_assembles_before_cargo(Path(raw), mode)
            print(f"native probe assembly ok: {mode}")


if __name__ == "__main__":
    main()
