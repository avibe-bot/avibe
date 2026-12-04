#!/usr/bin/env python3
"""Seed a home of the quiet kind for the container evidence: the last released home (v3.2.10) whose Health file
exists but holds no phone and no Health day. The seed is written by the released code itself.

Usage: python scripts/docker_quiet_home_seed.py OUT_DIR   (needs the release tag in the local history)
OUT_DIR/instance is the AVIBE_HOME to mount into the container.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
RELEASE = "v3.2.10"
# What the released producer imports besides the product: the released tree's own test helpers.
RELEASED_PATHS = (
    "config", "core", "vibe", "storage", "modules", "main.py", "pyproject.toml", "tests/__init__.py",
    "tests/ui_server_test_helpers.py", "tests/test_mobile_health.py", "tests/test_instance_device_registry.py",
    "tests/test_remote_access_vibe_cloud.py",
)


def main(out: Path) -> None:
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    home, tree = out / "phone", out / "tree"
    home.mkdir(mode=0o700)
    tree.mkdir()
    archive = out / "source.zip"
    subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), RELEASE, *RELEASED_PATHS], cwd=ROOT, check=True)
    with ZipFile(archive) as bundle:
        bundle.extractall(tree)
    env = {
        "PATH": os.environ["PATH"], "TMPDIR": os.environ.get("TMPDIR", str(home)), "HOME": str(home),
        "USERPROFILE": str(home), "AVIBE_HOME": str(home / "instance"),
        **{f"XDG_{k}_HOME": str(home / k.lower()) for k in ("CACHE", "CONFIG", "STATE", "DATA")},
    }
    subprocess.run([sys.executable, "-IB", str(ROOT / "tests/fixtures/released_health_phone.py"), str(tree), str(home),
                    "empty-file"], env=env, cwd=home, check=True, timeout=180)
    print(home / "instance")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
