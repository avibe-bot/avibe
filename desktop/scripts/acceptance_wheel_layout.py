#!/usr/bin/env python3
"""Check the Apple silicon acceptance wheel layout without running wheel code."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from macos_acceptance_signing import LAYOUT, SCRIPTS, TARGET, AdmissionError, macho_kind

NATIVE_SUFFIXES = {".so", ".dylib"}


def check_inventory(site_packages: Path, prefix: str, layout: dict[str, int]) -> None:
    expected = {rel: kind for rel, kind in layout.items()
                if rel.startswith(prefix) and Path(rel).suffix in NATIVE_SUFFIXES}
    found = {}
    for path in site_packages.rglob("*"):
        if path.suffix in NATIVE_SUFFIXES and path.is_file():
            with path.open("rb") as stream:
                kind = macho_kind(path, stream.read(512))
            if kind is not None:
                found[prefix + path.relative_to(site_packages).as_posix()] = kind
    if found != expected:
        changes = [f"{rel}: layout={expected.get(rel, 'absent')}, wheels={found.get(rel, 'absent')}"
                   for rel in sorted(found.keys() | expected.keys()) if found.get(rel) != expected.get(rel)]
        raise AdmissionError("Review pinned wheel layout changes in acceptance-runtime-layout.json:\n" + "\n".join(changes))


def main() -> None:
    sources = json.loads((SCRIPTS.parent / "runtime-sources.json").read_bytes())
    python_url = sources["targets"][TARGET]["python"]["url"]
    version = re.search(r"/cpython-((\d+\.\d+)\.\d+)%2B", python_url)
    if version is None:
        raise SystemExit("Cannot determine the bundled CPython version from runtime-sources.json")
    uv = ["uv", "--no-python-downloads"]
    # The unsigned builder forces these existing exceptions to sdists. Exclude
    # them, not their dependencies, rather than building or selecting a different wheel.
    exclusions = [flag for name in sources["sdist_build_allowlist"] for flag in ("--no-emit-package", name)]
    with tempfile.TemporaryDirectory(prefix="acceptance-wheels-") as work:
        requirements = Path(work) / "requirements.txt"
        site_packages = Path(work) / "site-packages"
        subprocess.run([*uv, "export", "--frozen", "--no-dev", "--no-emit-project", *exclusions,
                        "--output-file", str(requirements), "--quiet"], cwd=SCRIPTS.parents[1], check=True)
        # Match the unsigned acceptance job's macos-26 wheel compatibility on Linux.
        subprocess.run([*uv, "pip", "install", "--python-version", version[1], "--python-platform", TARGET,
                        "--require-hashes", "--only-binary=:all:", "--no-deps", "--no-cache",
                        "--target", str(site_packages), "-r", str(requirements)], cwd=SCRIPTS.parents[1],
                       env={**os.environ, "MACOSX_DEPLOYMENT_TARGET": "26.0"}, check=True)
        try:
            check_inventory(site_packages, f"python/lib/python{version[2]}/site-packages/", LAYOUT["macho_types"])
        except AdmissionError as exc:
            raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
