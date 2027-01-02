#!/usr/bin/env python3
"""Mirror published GitHub Release assets into the dl.avibe.bot R2 bucket.

GitHub stays the source of truth. For each mirrored repository the bucket holds
byte-identical copies under ``<root>releases/<tag>/<asset>`` and a release
index at ``<root>index/releases.json``. Avibe's root also holds version-less
``latest/`` copies of the newest stable desktop installers and signed Android
APK; see ``docs/plans/release-download-mirror.md`` for the contract.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from runpy import run_path
from typing import Any, Callable, Mapping, Sequence, TypeVar
from urllib.parse import quote


download_to_path = run_path(str(Path(__file__).with_name("release_asset_download.py")))["download_to_path"]

REPO_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_PUBLIC_KEY = REPO_ROOT / "desktop" / "updater" / "public-key.txt"
# gh-v3.2.12rc3 was the last legacy RC. The corresponding stable comes after all RCs.
FIRST_SIGNED_DESKTOP_RC = (3, 2, 12, 4)
# Bucket root of each mirrored repository. Avibe's own releases keep the bucket
# root, where their mirror URLs were first published.
NODE_REPOSITORY = "nodejs/node"
REPOSITORIES = {
    NODE_REPOSITORY: "node/",
    "avibe-bot/avibe": "",
    "avibe-bot/askill": "askill/",
    "avibe-bot/avault": "avault/",
    "tmux/tmux-builds": "tmux/",
    "BurntSushi/ripgrep": "ripgrep/",
    "cloudflare/cloudflared": "cloudflared/",
}
# Repositories mirrored only for the releases packaged managed-runtime
# manifests pin. The mirror is those releases' backup: a pinned archive GitHub
# no longer publishes with the manifest's bytes fails the run, and a release an
# earlier manifest pinned stays, since released Avibe versions still name it.
# ripgrep's older releases also carry no GitHub digest.
PINNED_BY_MANIFEST = {
    NODE_REPOSITORY: REPO_ROOT / "vibe" / "node_runtime_manifest.json",
    "BurntSushi/ripgrep": REPO_ROOT / "vibe" / "ripgrep_runtime_manifest.json",
    "cloudflare/cloudflared": REPO_ROOT / "vibe" / "cloudflared_runtime_manifest.json",
}
# Repositories mirrored without prereleases. tmux-builds rebuilds its
# ``preview`` prerelease in place, changing bytes under unchanged asset names,
# which the mirror must treat as published bytes changing.
FULL_RELEASES_ONLY = frozenset({"tmux/tmux-builds"})
RELEASE_PREFIX = "releases/"
INDEX_KEY = "index/releases.json"
# Digests (not payloads or listings) survive removal from the public index so
# deleting a release for one hourly run cannot reset its same-name protection.
RETIRED_KEY = "index/retired-asset-digests.json"
# The signed Model Hub engine channel index shares the bucket. Its one writer is
# scripts/model_hub_engine_channel.py; a copy made here, or a deletion, could
# replace a newer signed index or drop a withdrawal, so this job never touches it.
RESERVED_KEYS = frozenset({"index/model-hub-engine.json", "index/releases.signed.json"})
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
# The index and the ``latest/`` installers change bytes under one URL.
MUTABLE_CACHE_CONTROL = "public, max-age=60"
# ``latest/Avibe_<target>.<ext>`` copies ``Avibe_<version>_<target>.<ext>`` from
# the highest stable desktop release and ``Avibe_<versionName>-<versionCode>_android.apk``
# (+ ``.sha256``) from the highest Android release. Only Avibe's root has them.
LATEST_REPOSITORY = "avibe-bot/avibe"
LATEST_PREFIX = "latest/"
# Bucket response headers are mirror policy, never publisher input. Unknown
# suffixes (including active web formats) and opaque binaries are downloads.
_BINARY_TYPE = "application/octet-stream"
_ASSET_TYPES = {
    ".json": "application/json", ".txt": "text/plain", ".sha256": "text/plain",
    ".zip": "application/zip", ".whl": "application/zip",
    ".gz": "application/gzip", ".tgz": "application/gzip",  # includes .tar.gz
    ".xz": "application/x-xz", ".bz2": "application/x-bzip2", ".zst": "application/zstd",
    ".dmg": "application/x-apple-diskimage", ".deb": "application/vnd.debian.binary-package",
    ".apk": "application/vnd.android.package-archive",
    ".sig": _BINARY_TYPE, ".exe": _BINARY_TYPE, ".msi": _BINARY_TYPE,
}
DEFAULT_KEEP_PRERELEASES = 20
DEFAULT_WORKERS = 8
INDEX_SCHEMA_VERSION = 1

_T = TypeVar("_T")
_R = TypeVar("_R")
_PRINT_LOCK = threading.Lock()


def _print(*args: object, file: Any = None) -> None:
    with _PRINT_LOCK:
        print(*args, file=file or sys.stdout, flush=True)


def _slot(semaphore: threading.BoundedSemaphore | None):
    return semaphore if semaphore is not None else nullcontext()


def _run_parallel(
    items: Sequence[_T],
    fn: Callable[[_T], _R],
    *,
    workers: int,
    fail_fast: bool = True,
) -> list[_R]:
    """Run ``fn`` across ``items`` with bounded concurrency and deterministic ordering."""
    if not items:
        return []
    if workers <= 1 or len(items) == 1:
        return [fn(item) for item in items]
    results: list[Any] = [None] * len(items)
    errors: dict[int, BaseException] = {}
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as executor:
        futures = {executor.submit(fn, item): idx for idx, item in enumerate(items)}
        for future in as_completed(futures):
            if future.cancelled():
                continue
            idx = futures[future]
            exc = future.exception()
            if exc is not None:
                errors[idx] = exc
                if fail_fast:
                    for pending in futures:
                        pending.cancel()
            else:
                results[idx] = future.result()
    if errors:
        raise errors[min(errors)]
    return results


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed

_NAME_RE = re.compile(r"[A-Za-z0-9._+-]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# The desktop updater's stable channel: canonical ``vX.Y.Z`` full releases.
_VERSION = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
_STABLE_TAG_RE = re.compile(rf"v{_VERSION}")
_RC_TAG_RE = re.compile(rf"gh-v{_VERSION}rc(0|[1-9][0-9]*)")
_OBJECT_ONLY_TAG_RE = re.compile(rf"(?:model-hub-engine|git-runtime|direct-transport)-v{_VERSION}-[1-9][0-9]*")
_ANDROID_TAG_RE = re.compile(rf"android-v{_VERSION}-([1-9][0-9]*)")
_LATEST_INSTALLER_TARGETS = frozenset({
    "aarch64-apple-darwin.dmg",
    "x86_64-apple-darwin.dmg",
    "x86_64-pc-windows-msvc.exe",
})
_LATEST_ANDROID_TARGETS = frozenset({
    "android.apk",
    "android.apk.sha256",
})
# The release-notes marker asking clients not to announce a release, read as
# ``core/update_checker.py`` reads it: the first well-formed marker decides.
_UPDATE_NOTIFICATION_RE = re.compile(
    r"<!--\s*(?:avibe|vibe-remote):update-notification\s*=\s*(?P<policy>none|default)\s*-->",
    re.IGNORECASE,
)


class MirrorError(RuntimeError):
    """Raised when the mirror cannot be proven to match GitHub."""


class AssetIntegrityError(MirrorError):
    """An immutable asset failed verification; the message is safe to log verbatim."""

    def __init__(self, repository: str, *reasons: str) -> None:
        super().__init__("\n".join(f"{repository}: {reason}" for reason in reasons))


def release_prefix(repository: str) -> str:
    return f"{REPOSITORIES[repository]}{RELEASE_PREFIX}"


def index_key(repository: str) -> str:
    return f"{REPOSITORIES[repository]}{INDEX_KEY}"


@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    sha256: str
    url: str
    content_type: str
    api_id: int | None = None


@dataclass(frozen=True)
class Release:
    repository: str
    tag: str
    prerelease: bool
    published_at: str
    commit: str
    assets: tuple[Asset, ...]
    # The release notes ask clients not to announce it (docs/release.md).
    silent: bool = False
    incomplete_signed_stable: bool = False
    unverified_android: bool = False

    def key(self, asset: Asset) -> str:
        return f"{release_prefix(self.repository)}{self.tag}/{asset.name}"


@dataclass(frozen=True)
class Plan:
    # Candidates only: an existing unindexed object still needs its R2 metadata checked.
    uploads: tuple[tuple[str, Asset], ...]
    # ``(latest key, source key, asset)``, copied in the bucket after uploads.
    aliases: tuple[tuple[str, str, Asset], ...]
    deletions: tuple[str, ...]
    # Integrity errors in the read-only plan. None of the plan may be applied if nonempty.
    changed: tuple[str, ...]
    # Last observations to save before pruning. None means read object metadata.
    retire: Mapping[str, str | None]
    index: bytes


def asset_content_type(name: str) -> str:
    return _ASSET_TYPES.get(Path(name).suffix.lower(), _BINARY_TYPE)


def avibe_object_only_tag(tag: str) -> bool:
    return bool(_OBJECT_ONLY_TAG_RE.fullmatch(tag) or _ANDROID_TAG_RE.fullmatch(tag))


def avibe_asset_tag(tag: str) -> bool:
    return any(pattern.fullmatch(tag) for pattern in (_STABLE_TAG_RE, _RC_TAG_RE)) or avibe_object_only_tag(tag)


def parse_releases(
    repository: str, payload: Sequence[Mapping[str, Any]], commits: Mapping[str, str]
) -> list[Release]:
    """Return every published release, validated against the mirror contract."""
    releases = []
    for item in payload:
        if item["draft"]:
            continue
        tag = item["tag_name"]
        if repository == LATEST_REPOSITORY and not avibe_asset_tag(tag):
            _print(f"warning: ignoring unsupported Avibe release tag: {tag!a}", file=sys.stderr)
            continue
        if not _NAME_RE.fullmatch(tag):
            raise MirrorError(f"release tag is not mirrorable: {tag!r}")
        commit = commits.get(tag)
        if commit is None or not _COMMIT_RE.fullmatch(commit):
            raise MirrorError(f"published release has no tag commit: {tag}")
        assets = []
        for raw in item["assets"]:
            name = raw["name"]
            if not _NAME_RE.fullmatch(name):
                raise MirrorError(f"asset name is not mirrorable: {tag}/{name!r}")
            # Clients derive a mirror URL by replacing this exact prefix.
            expected = f"https://github.com/{repository}/releases/download/{quote(tag)}/{quote(name)}"
            if raw["browser_download_url"] != expected:
                raise MirrorError(f"unexpected download URL for {tag}/{name}: {raw['browser_download_url']}")
            algorithm, _, digest = str(raw.get("digest") or "").partition(":")
            if algorithm != "sha256" or not _SHA256_RE.fullmatch(digest):
                raise MirrorError(f"asset has no sha256 digest: {tag}/{name}")
            assets.append(
                Asset(
                    name=name,
                    size=int(raw["size"]),
                    sha256=digest,
                    url=expected,
                    content_type=asset_content_type(name),
                    api_id=raw.get("id"),
                )
            )
        releases.append(
            Release(
                repository=repository,
                tag=tag,
                prerelease=bool(item["prerelease"]),
                published_at=item["published_at"],
                commit=commit,
                assets=tuple(sorted(assets, key=lambda asset: asset.name)),
                silent=silent_release_notes(item.get("body")),
            )
        )
    return releases


def silent_release_notes(body: object) -> bool:
    match = _UPDATE_NOTIFICATION_RE.search(body) if isinstance(body, str) else None
    return match is not None and match.group("policy").lower() == "none"


def pinned_releases(
    repository: str, payload: Sequence[Mapping[str, Any]], manifest_path: Path
) -> list[Mapping[str, Any]]:
    """Return the release the manifest pins, once GitHub proves every pinned archive."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tag = manifest["release_tag"]
    pinned = [item for item in payload if item["tag_name"] == tag and not item["draft"]]
    if not pinned:
        raise MirrorError(f"pinned release is not published: {repository} {tag}")
    published = {raw["name"]: raw for raw in pinned[0]["assets"]}
    for archive in manifest["archives"].values():
        raw = published.get(archive["name"]) or {}
        if raw.get("size") != archive["size"] or raw.get("digest") != f"sha256:{archive['sha256']}":
            raise MirrorError(f"pinned archive differs from its manifest: {repository} {tag}/{archive['name']}")
    return pinned


def select(releases: Sequence[Release], keep_prereleases: int) -> list[Release]:
    """Keep every full release and the newest prereleases, newest first."""
    ordered = sorted(releases, key=lambda release: (release.published_at, release.tag), reverse=True)
    # Object-only runtime and Android tags must never consume the prerelease
    # retention slots used by installer discovery.
    def capped(release: Release) -> bool:
        return release.prerelease and not (release.repository == LATEST_REPOSITORY and avibe_object_only_tag(release.tag))

    prereleases = [release for release in ordered if capped(release)][:keep_prereleases]
    return [release for release in ordered if not capped(release) or release in prereleases]


def _latest_desktop_installers(releases: Sequence[Release]) -> dict[str, tuple[str, Asset]]:
    """Map desktop ``latest/`` keys to the highest stable release that ships all three installers."""
    stable = [
        (tuple(int(part) for part in match.groups()), release)
        for release in releases
        if not release.prerelease and index_visible(release) and (match := _STABLE_TAG_RE.fullmatch(release.tag))
    ]
    for _, release in sorted(stable, key=lambda item: item[0], reverse=True):
        prefix = f"Avibe_{release.tag.removeprefix('v')}_"
        installers = {
            f"{LATEST_PREFIX}Avibe_{asset.name.removeprefix(prefix)}": (release.key(asset), asset)
            for asset in release.assets
            if asset.name.startswith(prefix) and asset.name.removeprefix(prefix) in _LATEST_INSTALLER_TARGETS
        }
        if len(installers) == len(_LATEST_INSTALLER_TARGETS):
            return installers
    return {}


def _latest_android_installers(releases: Sequence[Release]) -> dict[str, tuple[str, Asset]]:
    """Map Android ``latest/`` keys to the highest Android release that ships APK + valid SHA-256.

    Orders by semantic versionName then integer versionCode; publication order never counts,
    and Android releases never mix with desktop ``vX.Y.Z`` releases.
    """
    android_releases = [
        (tuple(int(part) for part in match.groups()), release)
        for release in releases
        if not release.unverified_android and (match := _ANDROID_TAG_RE.fullmatch(release.tag))
    ]
    for _, release in sorted(android_releases, key=lambda item: item[0], reverse=True):
        prefix = f"Avibe_{release.tag.removeprefix('android-v')}_"
        assets = {
            f"{LATEST_PREFIX}Avibe_{asset.name.removeprefix(prefix)}": (release.key(asset), asset)
            for asset in release.assets
            if asset.name.startswith(prefix) and asset.name.removeprefix(prefix) in _LATEST_ANDROID_TARGETS
        }
        if len(assets) != len(_LATEST_ANDROID_TARGETS):
            continue
        _, apk_asset = assets[f"{LATEST_PREFIX}Avibe_android.apk"]
        _, sha_asset = assets[f"{LATEST_PREFIX}Avibe_android.apk.sha256"]
        expected_sidecar = f"{apk_asset.sha256}  {apk_asset.name}\n".encode("ascii")
        if (
            sha_asset.size != len(expected_sidecar)
            or sha_asset.sha256 != hashlib.sha256(expected_sidecar).hexdigest()
        ):
            continue
        return assets
    return {}


def latest_installers(releases: Sequence[Release]) -> dict[str, tuple[str, Asset]]:
    """Map each ``latest/`` key to its source in the highest eligible desktop and Android releases.

    SemVer orders desktop releases (and SemVer + versionCode orders Android releases);
    publication order never counts.
    """
    return {**_latest_desktop_installers(releases), **_latest_android_installers(releases)}


# Every stable release from 3.2.6 on ships this signed updater set for each
# desktop target: manifest, signature and payload. Earlier stables predate the
# full set, are already listed, and are not gated.
_GATED_STABLE_FLOOR = (3, 2, 6)
_DESKTOP_UPDATER_TARGETS = (
    ("aarch64-apple-darwin", ".app.tar.gz"),
    ("x86_64-apple-darwin", ".app.tar.gz"),
    ("x86_64-pc-windows-msvc", ".exe"),
)


def index_visible(release: Release) -> bool:
    """Whether the index may advertise a release yet.

    Desktop 3.2.5 selects the highest stable release before checking its updater
    assets, so a stable listed before its desktop set is attached surfaces as an
    update error there. A stable Avibe release is therefore listed only once every
    target's signed updater set exists. Object mirroring still includes it, so
    core downloads need not wait for desktop. Pre-releases are never gated.
    """
    if release.incomplete_signed_stable:
        return False
    if release.repository != LATEST_REPOSITORY:
        return True
    match = _STABLE_TAG_RE.fullmatch(release.tag)
    if match is None:
        return _RC_TAG_RE.fullmatch(release.tag) is not None
    if release.prerelease or tuple(int(part) for part in match.groups()) < _GATED_STABLE_FLOOR:
        return True
    version = release.tag.removeprefix("v")
    required = {
        name
        for target, suffix in _DESKTOP_UPDATER_TARGETS
        for name in (
            f"desktop-update-{target}.json",
            f"desktop-update-{target}.json.sig",
            f"Avibe_{version}_{target}{suffix}",
        )
    }
    return required <= {asset.name for asset in release.assets}


def render_index(repository: str, releases: Sequence[Release]) -> bytes:
    document = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "repository": repository,
        "releases": [
            {
                "tag": release.tag,
                "prerelease": release.prerelease,
                "published_at": release.published_at,
                "commit": release.commit,
                "assets": [
                    {"name": asset.name, "size": asset.size, "sha256": asset.sha256}
                    for asset in release.assets
                ],
                # Written only for a silent release, so other indexes keep their bytes.
                **({"update_notification": "none"} if release.silent else {}),
            }
            for release in releases
            if index_visible(release)
        ],
    }
    return (json.dumps(document, separators=(",", ":")) + "\n").encode()


def _indexed_digests(repository: str, index: bytes | None) -> dict[str, str | None]:
    if index is None:
        return {}
    try:
        document = json.loads(index)
        return {
            f"{release_prefix(repository)}{release['tag']}/{asset['name']}": asset.get("sha256")
            for release in document["releases"]
            for asset in release["assets"]
        }
    except (ValueError, KeyError, TypeError) as exc:
        if repository not in PINNED_BY_MANIFEST:
            raise MirrorError("unreadable release digest index") from exc
        # Historical manifest pins may lose discovery, but their objects are never
        # deleted. A selected object absent from the index must pass its R2 HEAD.
        _print(f"warning: ignoring unreadable mirror index: {exc}", file=sys.stderr)
        return {}


def with_earlier_pins(repository: str, releases: Sequence[Release], index: bytes | None) -> list[Release]:
    """Add the releases the previous index holds that the current pin no longer selects."""
    selected = {release.tag for release in releases}
    try:
        document = json.loads(index) if index is not None else {"releases": []}
        earlier = [
            Release(
                repository=repository,
                tag=item["tag"],
                prerelease=bool(item["prerelease"]),
                published_at=item["published_at"],
                commit=item["commit"],
                assets=tuple(
                    Asset(
                        name=asset["name"],
                        size=int(asset["size"]),
                        sha256=asset["sha256"],
                        url=f"https://github.com/{repository}/releases/download/{quote(item['tag'])}/{quote(asset['name'])}",
                        content_type=asset_content_type(asset["name"]),
                    )
                    for asset in item["assets"]
                ),
                silent=item.get("update_notification") == "none",
            )
            for item in document["releases"]
            if item["tag"] not in selected
        ]
    except (ValueError, KeyError, TypeError) as exc:
        # The objects stay either way (``plan`` never deletes a pinned root); only the index omits them.
        _print(f"warning: ignoring unreadable mirror index: {exc}", file=sys.stderr)
        earlier = []
    return sorted([*releases, *earlier], key=lambda release: (release.published_at, release.tag), reverse=True)


def pin_error(key: str, prior: object, published: str) -> str | None:
    label = "/".join(key.rsplit("/", 2)[-2:])
    if not isinstance(prior, str) or not _SHA256_RE.fullmatch(prior):
        return f"MissingOrInvalidMirrorDigest: {label}"
    if prior != published:
        return f"AssetDigestMismatch: {label} {prior} {published}"
    return None


def plan(
    repository: str,
    releases: Sequence[Release],
    objects: Mapping[str, int],
    previous_index: bytes | None,
    latest: Mapping[str, str | None] | None = None,
    retired: Mapping[str, str] | None = None,
    *, ignored_only: bool = False,
) -> Plan:
    """Compare the selected releases with the repository's ``releases/`` objects.

    A manifest-pinned repository's root only grows: its objects are the backup of
    every release a published manifest pinned. ``latest`` maps each existing
    ``latest/`` object to the sha256 it was copied with.
    """
    if not releases and not ignored_only:
        raise MirrorError(f"GitHub returned no published releases for {repository}; refusing to reconcile")
    prefix = release_prefix(repository)
    indexed = _indexed_digests(repository, previous_index)
    retired = retired or {}
    uploads, changed = [], []
    expected: dict[str, str] = {}
    for release in releases:
        for asset in release.assets:
            key = release.key(asset)
            if key in expected:
                if expected[key] != asset.sha256:
                    raise MirrorError(f"conflicting published assets: {release.tag}/{asset.name}")
                continue
            expected[key] = asset.sha256
            if key in retired and (error := pin_error(key, retired[key], asset.sha256)):
                changed.append(error)
            elif key in indexed and (error := pin_error(key, indexed[key], asset.sha256)):
                changed.append(error)
            elif key not in indexed or objects.get(key) != asset.size:
                uploads.append((key, asset))
    deletions = (
        []
        if repository in PINNED_BY_MANIFEST or ignored_only
        else sorted(
            key for key in objects if key.startswith(prefix) and key not in expected
            and (repository != LATEST_REPOSITORY or avibe_asset_tag(key[len(prefix):].partition("/")[0]))
        )
    )
    # Alias keys are mutable, so only the versioned deletions belong here.
    retiring = ((indexed.keys() - expected.keys()) | set(deletions)) - retired.keys()
    aliases = []
    if repository == LATEST_REPOSITORY and not ignored_only:
        current = latest or {}
        installers = latest_installers(releases)
        aliases = [
            (key, source, asset)
            for key, (source, asset) in sorted(installers.items())
            if current.get(key) != asset.sha256
        ]
        deletions += sorted(key for key in current if key not in installers)
    return Plan(
        uploads=tuple(uploads),
        aliases=tuple(aliases),
        deletions=tuple(deletions),
        changed=tuple(changed),
        retire={name: indexed.get(name) for name in retiring},
        index=render_index(repository, releases),
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def node_distribution(path: Path) -> Release:
    """Node publishes on its own host. Never take a URL or object key from the index."""
    try:
        manifest = json.loads(path.read_bytes())
        tag = manifest["release_tag"]
        if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag) or tag != f"v{manifest['node_version']}":
            raise ValueError("version")
        assets = []
        for system in ("darwin", "linux", "win32"):
            for arch in ("arm64", "x64"):
                archive = manifest["archives"][f"{system}-{arch}"]
                suffix = f"win-{arch}.zip" if system == "win32" else f"{system}-{arch}.tar.gz"
                name = f"node-{tag}-{suffix}"
                url = f"https://nodejs.org/dist/{tag}/{name}"
                size, digest = archive["size"], archive["sha256"]
                if (archive["url"] != url or archive["name"] != name or not _SHA256_RE.fullmatch(digest)
                        or type(size) is not int or not 0 < size <= 128 * 1024 * 1024):
                    raise ValueError("archive")
                assets.append(Asset(name, size, digest, url, asset_content_type(name)))
        return Release(NODE_REPOSITORY, tag, False, manifest["published_at"], manifest["commit"], tuple(assets))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise MirrorError("invalid Node.js distribution manifest") from exc


def download(asset: Asset, destination: Path) -> None:
    """Download an asset and prove its size and SHA-256 before upload."""
    request = urllib.request.Request(asset.url, headers={"User-Agent": "avibe-release-mirror/1"})
    metadata = None if asset.api_id is None else {
        "id": asset.api_id, "name": asset.name, "browser_download_url": asset.url,
    }
    try:
        if asset.url.startswith("https://nodejs.org/dist/"):
            opener = urllib.request.build_opener(_NoRedirect()).open
            download_to_path(request, destination, max_bytes=asset.size, opener=opener)
        else:
            download_to_path(request, destination, max_bytes=asset.size, release_asset=metadata)
    except ValueError as exc:
        raise MirrorError(f"downloaded bytes do not match GitHub's digest: {asset.url}") from exc
    except urllib.error.HTTPError as exc:
        raise MirrorError(f"download failed ({exc.code}): {asset.url}") from exc
    except (OSError, urllib.error.URLError) as exc:
        raise MirrorError(f"download failed: {asset.url}: {exc}") from exc
    digest = hashlib.sha256()
    with destination.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if destination.stat().st_size != asset.size or digest.hexdigest() != asset.sha256:
        raise MirrorError(f"downloaded bytes do not match GitHub's digest: {asset.url}")


def _run(command: Sequence[str]) -> str:
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown error"
        raise MirrorError(f"{command[0]} {command[1]} failed: {detail}")
    return completed.stdout


def github_releases(repository: str) -> list[dict[str, Any]]:
    pages = json.loads(_run(["gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"]))
    return [release for page in pages for release in page]


def tag_commits(repository: str) -> dict[str, str]:
    commits: dict[str, str] = {}
    listing = _run(["git", "ls-remote", "--tags", f"https://github.com/{repository}.git"])
    for line in listing.splitlines():
        sha, ref = line.split("\t")
        tag = ref.removeprefix("refs/tags/")
        if tag.endswith("^{}"):
            commits[tag[:-3]] = sha
        else:
            commits.setdefault(tag, sha)
    return commits


class Bucket:
    def __init__(self, name: str, endpoint_url: str) -> None:
        self.name = name
        self.endpoint_url = endpoint_url

    def _s3api(self, *arguments: str) -> str:
        return _run(["aws", "s3api", *arguments, "--bucket", self.name, "--endpoint-url", self.endpoint_url])

    @staticmethod
    def _writable(key: str) -> str:
        if key in RESERVED_KEYS:
            raise MirrorError(f"{key} belongs to another writer; the release mirror never changes it")
        return key

    def objects(self) -> dict[str, int]:
        output = self._s3api("list-objects-v2", "--output", "json")
        listing = json.loads(output) if output.strip() else {}
        return {item["Key"]: int(item["Size"]) for item in listing.get("Contents") or []}

    def read(self, key: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix="avibe-release-mirror-") as temporary:
            path = Path(temporary) / "object"
            self._s3api("get-object", "--key", key, str(path))
            return path.read_bytes()

    def put(self, key: str, path: Path, *, content_type: str, cache_control: str, sha256: str) -> None:
        self._s3api(
            "put-object", "--key", self._writable(key), "--body", str(path),
            "--content-type", content_type, "--cache-control", cache_control,
            "--metadata", f"sha256={sha256}",
            *(["--content-disposition", "attachment"] if cache_control == IMMUTABLE_CACHE_CONTROL else []),
        )

    def copy(
        self, source: str, key: str, *, content_type: str, cache_control: str, content_disposition: str, sha256: str
    ) -> None:
        # A server-side copy; REPLACE gives the copy its own headers.
        self._s3api(
            "copy-object", "--copy-source", f"{self.name}/{source}", "--key", self._writable(key),
            "--metadata-directive", "REPLACE", "--content-type", content_type,
            "--cache-control", cache_control, "--content-disposition", content_disposition,
            "--metadata", f"sha256={sha256}",
        )

    def sha256(self, key: str) -> str | None:
        """Return the sha256 this job recorded on ``key``."""
        head = json.loads(self._s3api("head-object", "--key", key, "--output", "json"))
        return (head.get("Metadata") or {}).get("sha256")

    def delete(self, key: str) -> None:
        # DeleteObjects requires a request checksum that R2 may not implement.
        self._s3api("delete-object", "--key", self._writable(key))


class _SharedListingBucket:
    """Share one initial bucket listing and optional I/O concurrency bound across disjoint roots."""

    def __init__(self, bucket: Bucket, *, io_semaphore: threading.BoundedSemaphore | None = None) -> None:
        self._bucket = bucket
        self._io_semaphore = io_semaphore
        self._lock = threading.Lock()
        self._objects: dict[str, int] | None = None
        self._objects_error: BaseException | None = None

    def objects(self) -> dict[str, int]:
        with self._lock:
            if self._objects_error is not None:
                if type(self._objects_error) is MirrorError:
                    raise MirrorError(str(self._objects_error))
                raise self._objects_error
            if self._objects is None:
                try:
                    with _slot(self._io_semaphore):
                        self._objects = dict(self._bucket.objects())
                except BaseException as exc:
                    self._objects_error = exc
                    raise
            return dict(self._objects)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._bucket, name)


def read_retired(bucket: Bucket, key: str) -> dict[str, str]:
    try:
        retired = json.loads(bucket.read(key))
    except ValueError as exc:
        raise MirrorError("invalid retired asset digests") from exc
    if not isinstance(retired, dict) or not all(
        isinstance(v, str) and _SHA256_RE.fullmatch(v) for v in retired.values()
    ):
        raise MirrorError("invalid retired asset digests")
    return retired


def requires_signed_desktop(tag: str) -> bool:
    stable = _STABLE_TAG_RE.fullmatch(tag)
    if stable:
        return tuple(map(int, stable.groups())) >= FIRST_SIGNED_DESKTOP_RC[:3]
    rc = _RC_TAG_RE.fullmatch(tag)
    return rc is not None and tuple(map(int, rc.groups())) >= FIRST_SIGNED_DESKTOP_RC


@cache
def _desktop_admission_policy():
    # Other release scripts load this file just to parse notes. Only the mirror
    # of a post-cutover release needs the producer/verifier dependencies.
    return run_path(str(Path(__file__).with_name("release_mirror_desktop.py")))["admitted_names"]


def admit_desktop(release: Release, pinned_keys: set[str]) -> Release:
    if not (_STABLE_TAG_RE.fullmatch(release.tag) or _RC_TAG_RE.fullmatch(release.tag)):
        return release
    assets = {a.name: a for a in release.assets}
    pinned = {a.name for a in release.assets if release.key(a) in pinned_keys}

    def read(name: str, limit: int) -> bytes:
        asset = assets[name]
        if not 0 < asset.size <= limit:
            raise ValueError("invalid Desktop evidence size")
        with tempfile.TemporaryDirectory(prefix="avibe-desktop-proof-") as temporary:
            path = Path(temporary) / "evidence"
            try:
                download(asset, path)  # Length and SHA-256 must also match this GitHub snapshot.
            except MirrorError as exc:
                raise ValueError("Desktop evidence download failed") from exc
            return path.read_bytes()

    admitted, incomplete = _desktop_admission_policy()(
        release.tag, release.commit, {n: a.sha256 for n, a in assets.items()}, pinned, read, DESKTOP_PUBLIC_KEY,
        signed_era=requires_signed_desktop(release.tag),
    )
    return replace(release, assets=tuple(a for a in release.assets if a.name in admitted), incomplete_signed_stable=incomplete)


def _admit_desktop_releases(
    releases: Sequence[Release],
    pinned_keys: set[str],
    *,
    workers: int,
    semaphore: threading.BoundedSemaphore | None,
) -> list[Release]:
    if any(_STABLE_TAG_RE.fullmatch(r.tag) or _RC_TAG_RE.fullmatch(r.tag) for r in releases):
        # Prime the cached policy module on the calling thread before spawning workers.
        _desktop_admission_policy()
    admitted = list(releases)
    unpinned_indices: list[int] = []
    for idx, release in enumerate(releases):
        canonical = bool(_STABLE_TAG_RE.fullmatch(release.tag) or _RC_TAG_RE.fullmatch(release.tag))
        if canonical and any(release.key(asset) not in pinned_keys for asset in release.assets):
            unpinned_indices.append(idx)
        else:
            # Non-canonical tags and fully pinned releases perform no network I/O.
            admitted[idx] = admit_desktop(release, pinned_keys)

    def _admit_one(idx: int) -> Release:
        with _slot(semaphore):
            return admit_desktop(releases[idx], pinned_keys)

    for idx, updated in zip(unpinned_indices, _run_parallel(unpinned_indices, _admit_one, workers=workers)):
        admitted[idx] = updated
    return admitted


@cache
def _android_admission_policy():
    return run_path(str(Path(__file__).with_name("release_mirror_android.py")))["admitted_android_names"]


def admit_android(release: Release, pinned_keys: set[str]) -> Release:
    if not _ANDROID_TAG_RE.fullmatch(release.tag):
        return release
    assets = {a.name: a for a in release.assets}
    pinned = {a.name for a in release.assets if release.key(a) in pinned_keys}

    def fetch_to_path(name: str, dest: Path, limit: int) -> None:
        asset = assets[name]
        if not 0 < asset.size <= limit:
            raise ValueError(f"invalid Android asset size for {name}")
        try:
            download(asset, dest)
        except MirrorError as exc:
            raise ValueError(f"Android asset download failed for {name}") from exc

    admitted, unverified = _android_admission_policy()(
        release.tag,
        {n: (a.size, a.sha256) for n, a in assets.items()},
        pinned,
        fetch_to_path,
    )
    return replace(
        release,
        assets=tuple(a for a in release.assets if a.name in admitted),
        unverified_android=unverified,
    )


def _admit_android_releases(
    releases: Sequence[Release],
    pinned_keys: set[str],
    *,
    workers: int,
    semaphore: threading.BoundedSemaphore | None,
) -> list[Release]:
    if any(_ANDROID_TAG_RE.fullmatch(r.tag) for r in releases):
        _android_admission_policy()
    admitted = list(releases)
    unpinned_indices: list[int] = []
    for idx, release in enumerate(releases):
        if _ANDROID_TAG_RE.fullmatch(release.tag):
            if any(release.key(asset) not in pinned_keys for asset in release.assets):
                unpinned_indices.append(idx)
            else:
                admitted[idx] = admit_android(release, pinned_keys)

    def _admit_one(idx: int) -> Release:
        with _slot(semaphore):
            return admit_android(releases[idx], pinned_keys)

    for idx, updated in zip(unpinned_indices, _run_parallel(unpinned_indices, _admit_one, workers=workers)):
        admitted[idx] = updated
    return admitted


def reconcile(
    repository: str,
    bucket: Bucket,
    *,
    keep_prereleases: int,
    dry_run: bool,
    objects: Mapping[str, int] | None = None,
    workers: int = DEFAULT_WORKERS,
) -> int:
    if workers < 1:
        raise ValueError("workers must be >= 1")
    semaphore: threading.BoundedSemaphore | None = getattr(bucket, "_io_semaphore", None)

    def _fetch_releases() -> list[dict[str, Any]]:
        with _slot(semaphore):
            return github_releases(repository)

    def _fetch_commits() -> dict[str, str]:
        with _slot(semaphore):
            return tag_commits(repository)

    def _fetch_objects() -> dict[str, int]:
        if isinstance(bucket, _SharedListingBucket):
            return bucket.objects()
        with _slot(semaphore):
            return bucket.objects()

    # Phase 1: Read-only preflight. Every GitHub fetch, bucket metadata read,
    # desktop admission check, digest comparison, and retirement lookup must
    # complete cleanly before any upload, copy, index write, or deletion starts.
    if repository == NODE_REPOSITORY:
        parsed = [node_distribution(PINNED_BY_MANIFEST[repository])]
        resolved_objects = dict(objects) if objects is not None else _fetch_objects()
    elif workers <= 1:
        payload = _fetch_releases()
        if repository in PINNED_BY_MANIFEST:
            payload = pinned_releases(repository, payload, PINNED_BY_MANIFEST[repository])
        commits = _fetch_commits()
        parsed = parse_releases(repository, payload, commits)
        resolved_objects = dict(objects) if objects is not None else _fetch_objects()
    else:
        with ThreadPoolExecutor(max_workers=min(workers, 3 if objects is None else 2)) as executor:
            payload_future = executor.submit(_fetch_releases)
            commits_future = executor.submit(_fetch_commits)
            objects_future = executor.submit(_fetch_objects) if objects is None else None
        payload = payload_future.result()
        if repository in PINNED_BY_MANIFEST:
            payload = pinned_releases(repository, payload, PINNED_BY_MANIFEST[repository])
        commits = commits_future.result()
        parsed = parse_releases(repository, payload, commits)
        resolved_objects = dict(objects) if objects is not None else objects_future.result()

    # A listing consisting entirely of ignored releases is not an API outage.
    # Publish no discovery candidates, but do not mass-delete prior objects.
    ignored_only = repository == LATEST_REPOSITORY and not parsed and any(not item["draft"] for item in payload)
    releases = select(parsed, keep_prereleases)

    key = index_key(repository)
    history_key = f"{REPOSITORIES[repository]}{RETIRED_KEY}"
    latest_keys = (
        sorted(name for name in resolved_objects if name.startswith(LATEST_PREFIX))
        if repository == LATEST_REPOSITORY
        else []
    )
    meta_tasks: list[tuple[str, str]] = []
    if key in resolved_objects:
        meta_tasks.append(("index", key))
    meta_tasks.extend(("latest", name) for name in latest_keys)
    if history_key in resolved_objects:
        meta_tasks.append(("retired", history_key))

    def _read_meta(task: tuple[str, str]) -> Any:
        kind, obj_key = task
        with _slot(semaphore):
            if kind == "index":
                return bucket.read(obj_key)
            if kind == "retired":
                return read_retired(bucket, obj_key)
            return bucket.sha256(obj_key)

    meta_results = _run_parallel(meta_tasks, _read_meta, workers=workers)
    previous_index: bytes | None = None
    latest: dict[str, str | None] | None = {} if repository == LATEST_REPOSITORY else None
    retired: dict[str, str] = {}
    for (kind, obj_key), value in zip(meta_tasks, meta_results):
        if kind == "index":
            previous_index = value
        elif kind == "retired":
            retired = value
        elif latest is not None:
            latest[obj_key] = value

    # Node's old objects stay pinned by plan(), but only the packaged manifest
    # can authorize a Node download. Never reconstruct its URLs from bucket data.
    if repository in PINNED_BY_MANIFEST and repository != NODE_REPOSITORY:
        releases = with_earlier_pins(repository, releases, previous_index)
    if repository == LATEST_REPOSITORY:
        # Pins bypass only first-publication admission, never the immutable digest
        # and metadata checks below. Rejected new names never reach any sink.
        pinned_keys = resolved_objects.keys() | retired.keys() | _indexed_digests(repository, previous_index).keys()
        releases = _admit_desktop_releases(releases, pinned_keys, workers=workers, semaphore=semaphore)
        releases = _admit_android_releases(releases, pinned_keys, workers=workers, semaphore=semaphore)
    result = plan(repository, releases, resolved_objects, previous_index, latest, retired, ignored_only=ignored_only)
    if result.changed:
        raise AssetIntegrityError(repository, *result.changed)

    # Preflight the whole root before ANY download, write, alias, index or prune.
    # The active index attests indexed objects; a gated stable or interrupted
    # run may have only the sha256 metadata written alongside the verified bytes.
    uploads: list[tuple[str, Asset]] = []
    existing_unindexed: list[tuple[str, Asset]] = []
    for name, asset in result.uploads:
        if name not in resolved_objects:
            uploads.append((name, asset))
        else:
            existing_unindexed.append((name, asset))

    retire_need_head = [name for name, prior in result.retire.items() if prior is None]
    head_keys = list(dict.fromkeys([*(name for name, _ in existing_unindexed), *retire_need_head]))

    def _head_safe(name: str) -> tuple[str | None, BaseException | None]:
        try:
            with _slot(semaphore):
                return bucket.sha256(name), None
        except BaseException as exc:
            return None, exc

    head_outcomes = dict(zip(head_keys, _run_parallel(head_keys, _head_safe, workers=workers, fail_fast=False)))

    for name, asset in existing_unindexed:
        digest, exc = head_outcomes[name]
        if exc is not None:
            raise exc
        if error := pin_error(name, digest, asset.sha256):
            raise AssetIntegrityError(repository, error)
        if resolved_objects[name] != asset.size:
            raise MirrorError(f"MirroredSizeMismatch: {name}")

    for name, prior in result.retire.items():
        if prior is None:
            digest, exc = head_outcomes[name]
            if exc is not None:
                raise exc
        else:
            digest = prior
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise MirrorError(f"MissingOrInvalidMirrorDigest: {name}")
        retired[name] = digest

    size = sum(asset.size for _, asset in uploads)
    _print(
        f"{repository}: {len(releases)} releases mirrored; "
        f"{len(uploads)} uploads ({size / 1e9:.2f} GB), {len(result.aliases)} latest copies, "
        f"{len(result.deletions)} deletions, index {'unchanged' if result.index == previous_index else 'changed'}"
    )
    if dry_run:
        if result.retire:
            _print(f"would write {history_key}")
        for upload, _ in uploads:
            _print(f"would upload {upload}")
        for alias, source, _ in result.aliases:
            _print(f"would copy {source} to {alias}")
        for deletion in result.deletions:
            _print(f"would delete {deletion}")
    else:
        with tempfile.TemporaryDirectory(prefix="avibe-release-mirror-") as temporary:
            temp_dir = Path(temporary)
            # Phase 2: Concurrent verified downloads and immutable uploads.
            # Schedule largest assets first when parallel to minimize makespan.
            scheduled_uploads = (
                sorted(uploads, key=lambda item: (-item[1].size, item[0])) if workers > 1 else uploads
            )

            def _upload_one(item: tuple[int, tuple[str, Asset]]) -> None:
                idx, (upload, asset) = item
                path = temp_dir / f"asset-{idx}"
                with _slot(semaphore):
                    try:
                        download(asset, path)
                        bucket.put(
                            upload,
                            path,
                            content_type=asset.content_type,
                            cache_control=IMMUTABLE_CACHE_CONTROL,
                            sha256=asset.sha256,
                        )
                    finally:
                        path.unlink(missing_ok=True)
                _print(f"uploaded {upload}")

            _run_parallel(list(enumerate(scheduled_uploads)), _upload_one, workers=workers)

            # Phase 3: Sources exist now: each was verified in Phase 1 or uploaded in Phase 2.
            def _copy_one(item: tuple[str, str, Asset]) -> None:
                alias, source, asset = item
                with _slot(semaphore):
                    bucket.copy(
                        source,
                        alias,
                        content_type=asset.content_type,
                        cache_control=MUTABLE_CACHE_CONTROL,
                        content_disposition=f'attachment; filename="{asset.name}"',
                        sha256=asset.sha256,
                    )
                _print(f"copied {source} to {alias}")

            _run_parallel(result.aliases, _copy_one, workers=workers)

            # Phase 4: Strict sequential order — persist retired digests first,
            # then publish the new release index, before any deletion runs.
            if result.retire:
                history = json.dumps(retired, separators=(",", ":"), sort_keys=True).encode()
                history_path = temp_dir / "retired.json"
                with _slot(semaphore):
                    try:
                        history_path.write_bytes(history)
                        bucket.put(
                            history_key,
                            history_path,
                            content_type="application/json",
                            cache_control=MUTABLE_CACHE_CONTROL,
                            sha256=hashlib.sha256(history).hexdigest(),
                        )
                    finally:
                        history_path.unlink(missing_ok=True)
            if result.index != previous_index:
                index_path = temp_dir / "index.json"
                with _slot(semaphore):
                    try:
                        index_path.write_bytes(result.index)
                        bucket.put(
                            key,
                            index_path,
                            content_type="application/json",
                            cache_control=MUTABLE_CACHE_CONTROL,
                            sha256=hashlib.sha256(result.index).hexdigest(),
                        )
                    finally:
                        index_path.unlink(missing_ok=True)
                _print(f"wrote {key}")

        # Phase 5: Delete only after the index stops listing these objects.
        def _delete_one(deletion: str) -> None:
            with _slot(semaphore):
                bucket.delete(deletion)
            _print(f"deleted {deletion}")

        _run_parallel(result.deletions, _delete_one, workers=workers)
    incomplete = [r.tag for r in releases if r.incomplete_signed_stable]
    for tag in incomplete:
        _print(f"error: {repository}: withheld stable {tag}: incomplete signed Desktop set", file=sys.stderr)
    unverified_android = [r.tag for r in releases if r.unverified_android]
    for tag in unverified_android:
        _print(f"error: {repository}: withheld Android release {tag}: missing or invalid signed APK/sidecar", file=sys.stderr)
    return int(bool(incomplete or unverified_android))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository", action="append", choices=sorted(REPOSITORIES),
        help="repository to reconcile (repeatable; default: every mirrored repository)",
    )
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--endpoint-url", required=True)
    parser.add_argument("--keep-prereleases", type=int, default=DEFAULT_KEEP_PRERELEASES)
    parser.add_argument("--workers", type=_positive_int, default=DEFAULT_WORKERS)
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args(argv)
    repositories = list(dict.fromkeys(arguments.repository or REPOSITORIES))
    raw_bucket = Bucket(arguments.bucket, arguments.endpoint_url)
    io_semaphore = (
        threading.BoundedSemaphore(arguments.workers)
        if len(repositories) > 1 and arguments.workers > 1
        else None
    )
    bucket: Any = (
        _SharedListingBucket(raw_bucket, io_semaphore=io_semaphore)
        if len(repositories) > 1
        else raw_bucket
    )

    # Repositories own disjoint roots, so one failing never blocks the others.
    def _reconcile_one(repository: str) -> int:
        try:
            keep_prereleases = 0 if repository in FULL_RELEASES_ONLY else arguments.keep_prereleases
            return reconcile(
                repository,
                bucket,
                keep_prereleases=keep_prereleases,
                dry_run=arguments.dry_run,
                workers=arguments.workers,
            )
        except AssetIntegrityError as exc:
            _print(exc, file=sys.stderr)
            return 1
        except MirrorError as exc:
            _print(f"error: {repository}: {exc}", file=sys.stderr)
            return 1

    statuses = _run_parallel(
        repositories,
        _reconcile_one,
        workers=min(arguments.workers, len(repositories)),
        fail_fast=False,
    )
    status = 0
    for code in statuses:
        status |= code
    return status


if __name__ == "__main__":
    sys.exit(main())
