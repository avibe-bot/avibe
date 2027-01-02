#!/usr/bin/env python3
"""Sign the list of releases that an installed Avibe updates from.

`.github/workflows/release-mirror.yml` runs it once the mirror is reconciled:

- ``sign``     reads the releases from GitHub, downloads from our mirror every
               wheel that the last signed list does not name, and signs the
               list. Only this step holds the key. It runs nothing it signs.
- ``publish``  writes the signed list to the mirror. It holds no signing key.

The list has the shape of ``index/releases.json``, with the core wheels alone.
That one stays beside it, unsigned, for Avibes that read no other. The key is
the program layers' (docs/plans/program-layer.md); the kind of document is part
of what is signed, so neither passes as the other.

Standard library only: it runs as ``python3 -I`` before anything is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from scripts import program_layer, release_mirror  # noqa: E402
from scripts.release_package_version import package_version_from_release_tag  # noqa: E402
from vibe.release_dependencies import MAX_WHEEL_BYTES, _public_version, signed_releases  # noqa: E402

REPOSITORY = program_layer.REPOSITORY
MIRROR = "https://dl.avibe.bot"
NAME = "releases.signed.json"
#: Every release's files are attached by our release workflows, never by a person.
UPLOADER = "github-actions[bot]"
_LIMIT = 8 * 1024 * 1024


class ListError(RuntimeError):
    pass


def listed(payload: Sequence[Mapping[str, Any]], commits: Mapping[str, str]) -> list[dict[str, Any]]:
    """What the mirror's own index would list now, with each release's core wheel alone."""

    uploaders = {(item["tag_name"], asset["name"]): (asset.get("uploader") or {}).get("login") for item in payload for asset in item["assets"]}
    releases = release_mirror.select(
        release_mirror.parse_releases(REPOSITORY, payload, commits), release_mirror.DEFAULT_KEEP_PRERELEASES
    )
    entries = []
    for entry in json.loads(release_mirror.render_index(REPOSITORY, releases))["releases"]:
        wheel = f"avibe_os-{package_version_from_release_tag(entry['tag'])}-py3-none-any.whl"
        assets = [asset for asset in entry["assets"] if asset["name"] == wheel]
        if assets and uploaders[entry["tag"], wheel] != UPLOADER:
            raise ListError(f"{entry['tag']}: {wheel} was not attached by our release workflow")
        if assets:
            entries.append({**entry, "assets": assets})
    return entries


def on_master(commit: str) -> bool:
    found = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], cwd=ROOT, capture_output=True)
    if found.returncode not in (0, 1):
        raise ListError(f"Git cannot say whether {commit} is on master")
    return not found.returncode


def mirrored_digest(tag: str, name: str) -> str | None:
    """The digest of the wheel a computer would get, computed here from its bytes, or none while it is not there."""

    url = f"{MIRROR}/releases/{quote(tag)}/{quote(name)}"
    digest, size = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "avibe-release-list"}), timeout=60) as response:  # noqa: S310
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_WHEEL_BYTES:
                    raise ListError(f"{name} is too large")
                digest.update(chunk)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise ListError(f"{name} cannot be read from the mirror (HTTP {exc.code})") from None
    return digest.hexdigest()


def last_signed(raw: bytes | None) -> dict[str, Any]:
    """The last list, or none to hold the new one against: then every wheel is looked at again.

    A list whose key the root threw out vouches for nothing. What it took back
    stays taken back, for the worst a false name can do is to hide a release.
    """

    begin: dict[str, Any] = {"sequence": 0, "releases": [], "withdrawn": []}
    if raw is None:
        return begin
    try:
        return signed_releases(raw)
    except ValueError as exc:
        print(f"::warning title=Last release list not accepted::{exc}")
        return {**begin, "withdrawn": program_layer.claimed(raw)}


def next_list(
    entries: Sequence[Mapping[str, Any]], last: Mapping[str, Any], *, withdraw: str = "",
    digest: Callable[[str, str], str | None] = mirrored_digest, ours: Callable[[str], bool] = on_master, now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """The list to sign. A wheel that was signed once never changes; a new one is looked at here."""

    before = {entry["tag"]: entry for entry in last["releases"]}
    withdrawn = list(last["withdrawn"])
    if withdraw:
        if withdraw not in before:
            raise ListError(f"{withdraw} is not in the signed list, so there is nothing to take back")
        withdrawn.append(withdraw)
    kept, new = [], []
    for entry in entries:
        tag = entry["tag"]
        if tag in withdrawn:
            continue
        if tag in before:
            if (before[tag]["commit"], before[tag]["assets"]) != (entry["commit"], entry["assets"]):
                raise ListError(f"{tag} changed since it was signed")
        elif not ours(entry["commit"]):
            print(f"::warning title=Not on master::{tag} is left out of the signed list")
            continue
        else:
            new.append(entry)
        kept.append(entry)
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(lambda entry: digest(entry["tag"], entry["assets"][0]["name"]), new))
    for entry, sha256 in zip(new, found):
        if sha256 is None:
            print(f"::warning title=Not on the mirror yet::{entry['tag']} is left out of the signed list")
            kept.remove(entry)
        elif sha256 != entry["assets"][0]["sha256"]:
            raise ListError(f"{entry['tag']}: the mirror's wheel is not the one GitHub published")
    if not kept:
        raise ListError("no release is left to list")
    return {
        "repository": REPOSITORY, "sequence": max(int(now()), last["sequence"] + 1), "after": last["sequence"],
        "by": "person" if withdraw else "run", "withdrawn": withdrawn, "releases": kept,
    }


def publish(envelope: bytes, *, mirror: Any, public: Callable[[], bytes | None], sleep: Callable[[float], None] = time.sleep) -> None:
    """Write the list, unless it would forget one signed meanwhile, then read it as an installed Avibe does."""

    new = signed_releases(envelope)
    stored = mirror.read(NAME)
    if stored is not None and stored[0] != envelope:
        try:
            program_layer.may_replace(new, signed_releases(stored[0]))
        except ValueError:
            pass  # No key that counts signed the stored one.
    if stored is None or stored[0] != envelope:
        mirror.write(NAME, envelope, etag=stored[1] if stored else None, cache=release_mirror.MUTABLE_CACHE_CONTROL)
    for _attempt in range(24):
        if public() == envelope:
            return
        sleep(5)
    raise ListError("the list is written, but clients do not read it yet")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    step = commands.add_parser("sign")
    step.add_argument("--withdraw", default="", help="a release to take back, as in gh-v3.3.1rc8")
    step.add_argument("--avault", required=True)
    step.add_argument("--output", type=Path, required=True)
    commands.add_parser("publish").add_argument("--signed", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY or os.environ.get("GITHUB_REF") != "refs/heads/master":
        raise ListError("the release list is signed by the workflow of master only")

    def public() -> bytes | None:
        return program_layer.fetch_public(NAME, limit=_LIMIT, base=f"{MIRROR}/index")

    if args.command == "publish":
        account = os.environ["R2_ACCOUNT_ID"]
        if not re.fullmatch("[0-9a-f]{32}", account):
            raise ListError("invalid mirror endpoint")
        mirror = program_layer.Mirror("avibe", f"https://{account}.r2.cloudflarestorage.com", "index/")
        publish(args.signed.read_bytes(), mirror=mirror, public=public)
        return 0

    bundle = json.loads(os.environ.pop("PROGRAM_LAYER_SIGNING_BUNDLE"))
    keys_raw = (program_layer.SEAL / "keys.json").read_bytes()
    _statement, keys = program_layer.layer_keys(keys_raw)
    if bundle["key_id"] not in keys:
        raise ListError("the root key does not name this signer's key")
    raw = public()
    last = last_signed(raw)
    entries = listed(release_mirror.github_releases(REPOSITORY), release_mirror.tag_commits(REPOSITORY))
    new = next_list(entries, last, withdraw=args.withdraw)
    same = raw is not None and json.loads(raw).get("keys") == json.loads(keys_raw)
    if same and (new["releases"], new["withdrawn"]) == (last["releases"], last["withdrawn"]):
        print("::notice title=Release list::nothing changed")
        return 0
    with program_layer.signer(args.avault, bundle) as sign:
        envelope = json.loads(program_layer.seal("releases", new, key_id=bundle["key_id"], keys=keys, sign=sign))
    made = json.dumps({**envelope, "keys": json.loads(keys_raw)}, separators=(",", ":")).encode()
    signed_releases(made)
    args.output.write_bytes(made)
    newest = max(new["releases"], key=lambda entry: _public_version(package_version_from_release_tag(entry["tag"]))[1])
    print(f"::notice title=Release list::{len(new['releases'])} releases, newest {newest['tag']}, sequence {new['sequence']}")
    program_layer._output(changed="true")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ListError, program_layer.LayerError, release_mirror.MirrorError) as exc:
        sys.exit(f"::error::{exc}")
