"""Authorize first publication of Desktop release names from the producer's signed checksums."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from runpy import run_path
from typing import Callable, Mapping

_updater = run_path(str(Path(__file__).with_name("desktop_updater.py")))
_producer = _updater["release"]
_METADATA_LIMIT = 1024 * 1024
_SUMS_LIMIT = 16384


def desktop_name(name: str) -> bool:
    # Also withhold unknown installer/metadata names, not just the names the
    # current producer can authorize. Core avibe_os-* wheels are not Desktop.
    return (name.startswith("Avibe_") or name.lower().startswith("desktop-update-")
            or name.lower().endswith((".dmg", ".exe", ".msi", ".app.tar.gz")))


def _verified_digests(
    tag: str, commit: str, version: str, target: str, members: set[str], sums_name: str,
    read: Callable[[str, int], bytes], public_key: str,
) -> dict[str, str]:
    sig_name = sums_name + ".sig"
    sums = read(sums_name, _SUMS_LIMIT)
    sig = read(sig_name, _SUMS_LIMIT)
    comment = _updater["verify_minisign"](sums, sig.decode("ascii"), public_key)
    if not re.fullmatch(r"timestamp:[0-9]+\tfile:" + re.escape(sums_name), comment):
        raise ValueError("wrong checksum signature filename")

    allowed = {}
    for row in sums.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._+-]+)", row)
        if not match or match[2] not in members or match[2] in allowed:
            raise ValueError("invalid checksum entry")
        allowed[match[2]] = match[1]
    if allowed.keys() != members:
        raise ValueError("incomplete signed checksum set")

    source_name = f"Avibe_{version}_{target}.SOURCE.json"
    source = read(source_name, _METADATA_LIMIT)
    if hashlib.sha256(source).hexdigest() != allowed[source_name]:
        raise ValueError("unsigned source provenance")
    identity = json.loads(source)
    expected = {"tag": tag, "source_sha": commit, "version": version, "target": target}
    if not isinstance(identity, dict) or any(identity.get(k) != v for k, v in expected.items()):
        raise ValueError("wrong release provenance")
    # The evidence envelope cannot list its own digest: authenticate those two
    # exact byte strings by the detached signature and its trusted filename.
    allowed[sums_name] = hashlib.sha256(sums).hexdigest()
    allowed[sig_name] = hashlib.sha256(sig).hexdigest()
    return allowed


def admitted_names(
    tag: str, commit: str, digests: Mapping[str, str], pinned: set[str], read: Callable[[str, int], bytes],
    public_key_path: Path, *, signed_era: bool,
) -> tuple[set[str], bool]:
    """Withhold new unproven names without reserving them or blocking another target."""
    pending = {name for name in digests if name not in pinned and desktop_name(name)}
    admitted = digests.keys() - pending
    if not signed_era:
        for name in sorted(pending):
            print(f"warning: withholding Desktop asset: {tag}/{name}: no legacy mirror pin", file=sys.stderr)
        return admitted, False
    public = public_key_path.read_text(encoding="ascii") if pending else ""
    required = set()
    version = _producer["desktop_version_from_tag"](tag)
    for target in _producer["release_targets"](tag):
        sums_name = _producer["asset_names"](version, target)[4]
        members = _updater["checksum_entries"](version, target)
        evidence = {sums_name, sums_name + ".sig"}
        required.update(members | evidence)
        candidates = pending & (members | evidence)
        if not candidates:
            continue
        pending -= candidates
        try:
            if not evidence <= digests.keys():
                raise ValueError("missing signed checksums")
            allowed = _verified_digests(tag, commit, version, target, members, sums_name, read, public)
        except (ValueError, KeyError, RecursionError):
            print(f"warning: withholding new Desktop assets: {tag}/{target}: missing or invalid signed evidence",
                  file=sys.stderr)
            continue
        for name in sorted(candidates):
            if digests[name] == allowed[name]:
                admitted.add(name)
            else:
                print(f"warning: withholding Desktop asset: {tag}/{name}: digest not authorized", file=sys.stderr)
    for name in sorted(pending):
        print(f"warning: withholding Desktop asset: {tag}/{name}: unsupported name for release", file=sys.stderr)
    return admitted, tag.startswith("v") and not required <= admitted