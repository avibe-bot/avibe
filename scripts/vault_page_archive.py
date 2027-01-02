#!/usr/bin/env python3
"""Packs the pinned Vault sandbox release for the Mac app, which serves it itself.

    python scripts/vault_page_archive.py /path/to/vault-sandbox/dist

Reads `vibe/data/vault_sandbox_release.json`, takes that release's files from the sandbox
repository's reviewed build, refuses any whose sum is not the pinned one, and writes
`desktop/src-tauri/vault-pages/<build hash>.tar.gz`. The same files give the same bytes.
Then name the archive in `CARRIED` in `desktop/src-tauri/src/vault_page.rs`. The release it
replaces moves down the list, with a copy of its pin as `<build hash>.json`, if a stable Avibe
asks for it.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / "vibe" / "data" / "vault_sandbox_release.json"
PAGES = ROOT / "desktop" / "src-tauri" / "vault-pages"


def wanted(pin: dict) -> dict[str, str]:
    """Every file of a release by its path below the release, with the sum the pin names."""
    base = f"/v/{pin['buildHash']}/"
    sums = {**pin["resources"], f"{base}build-manifest.json": pin["manifestHash"]}
    return {path.removeprefix(base): expected for path, expected in sums.items()}


def sum_of(body: bytes) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(body).digest()).decode()


def pack(files: dict[str, bytes]) -> bytes:
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, body in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(body), 0o644
            archive.addfile(entry, io.BytesIO(body))
    return gzip.compress(plain.getvalue(), 9, mtime=0)


def unpack(packed: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:gz") as archive:
        return {entry.name: archive.extractfile(entry).read() for entry in archive.getmembers()}


def main(dist: Path) -> int:
    pin = json.loads(PIN.read_text(encoding="utf-8"))
    files = {}
    for name, expected in wanted(pin).items():
        files[name] = (dist / "v" / pin["buildHash"] / name).read_bytes()
        if sum_of(files[name]) != expected:
            print(f"not the pinned file: {name}", file=sys.stderr)
            return 1
    target = PAGES / f"{pin['buildHash']}.tar.gz"
    target.write_bytes(pack(files))
    print(target.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(Path(sys.argv[1])))
