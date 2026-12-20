"""Read-only proof of the two public installers. Never execute downloaded bytes."""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import time

RAW = "https://raw.githubusercontent.com/avibe-bot/avibe"
PUBLIC = "https://avibe.bot"
POINTER = "refs/tags/install-stable"
STABLE = re.compile(r"refs/tags/v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def download(url: str) -> bytes:
    result = subprocess.check_output([
        "curl", "-qfsSL", "--proto", "=https", "--max-time", "15", "--max-filesize", "1048576",
        "--write-out", "%{http_code}", url,
    ], timeout=20)
    if result[-3:] != b"200" or not result[:-3]:
        raise ValueError(f"No complete installer at {url}")
    return result[:-3]


def live_refs(latest: bool) -> dict[str, str]:
    # An annotated stable tag has a peeled ^{} row. install-stable itself
    # must be lightweight: compare its direct object ID to the source commit.
    rows = subprocess.check_output([
        "git", "ls-remote", "--tags", "https://github.com/avibe-bot/avibe.git", POINTER,
        *(["refs/tags/v*"] if latest else []),
    ], timeout=20)
    return {ref: sha for sha, ref in (line.split("\t") for line in rows.decode().splitlines())}


def verify(source: str | None, *, rehearse: bool) -> bool:
    refs = {} if rehearse else live_refs(source is None)
    if source is None:
        versions = {tuple(map(int, m.groups())): ref for ref in refs if (m := STABLE.fullmatch(ref))}
        tag = versions[max(versions)]
        source = refs.get(tag + "^{}", refs[tag])
        print(f"Latest stable: {tag}")
    if not re.fullmatch("[0-9a-f]{40}", source):
        raise ValueError("Expected a full source commit SHA")

    if rehearse:
        print(f"RC rehearsal: git blobs vs raw candidate at {source}")
        matches = True
    else:
        print(f"Expected {source}; install-stable={refs.get(POINTER, 'missing')}")
        matches = refs.get(POINTER) == source
    for name in ("install.sh", "install.ps1"):
        raw = download(f"{RAW}/{source}/{name}")
        if rehearse:
            expected = subprocess.check_output(["git", "show", f"{source}:{name}"], timeout=20)
            served = raw
        else:
            expected = raw
            served = download(f"{PUBLIC}/{name}")
        print(f"{name} SHA-256 expected={hashlib.sha256(expected).hexdigest()} "
              f"served={hashlib.sha256(served).hexdigest()}", flush=True)
        matches &= expected == served
    return matches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--latest", action="store_true")
    mode.add_argument("--stable", metavar="SOURCE_SHA")
    mode.add_argument("--rehearse", metavar="SOURCE_SHA")
    parser.add_argument("--wait", action="store_true", help="Allow 30 minutes for the admin move and CDN propagation")
    args = parser.parse_args(argv)
    if args.wait and not args.stable:
        parser.error("--wait requires --stable")
    source = args.stable if args.stable is not None else args.rehearse
    deadline = time.monotonic() + 1800
    while True:
        try:
            if verify(source, rehearse=args.rehearse is not None):
                return 0
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Could not verify installers: {exc}", flush=True)
        if not args.wait or time.monotonic() + 60 >= deadline:
            print("::error::Installer proof failed. Check install-stable and both public script hashes.")
            return 1
        print("Waiting for install-stable and public installer bytes; retrying in 60 seconds.", flush=True)
        time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())
