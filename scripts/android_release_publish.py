#!/usr/bin/env python3
"""Verify and publish a signed Avibe Android release APK to GitHub Releases.

Signing runs in the protected ``android-release`` environment with keystore
secrets and read-only repository permissions. This script runs in a separate
downstream job with ``contents: write`` (and ``actions: read`` for the exact
master CI backstop) and no signing or R2 credentials: it independently verifies
the signed APK against the pinned production release certificate and the exact
digest emitted by ``sign``, publishes an immutable GitHub Release
(``android-v<versionName>-<versionCode>``, marked prerelease, non-latest, and
update-notification silent) by exact release ID, and reads back the public
bytes. ``release-mirror`` independently verifies first publication against the
same pinned certificate before mirroring onto ``dl.avibe.bot`` and updating
``latest/Avibe_android.apk`` (+ ``.sha256``).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.android_apk_verify import (  # noqa: E402
    ANDROID_DEBUG_CERT_SHA256,
    ANDROID_PACKAGE_ID,
    ANDROID_RELEASE_CERT_SHA256,
    AndroidPackageMetadata,
    canonical_sha256_sidecar,
    file_hash,
    inspect_unsigned_apk,
    parse_apksigner_report,
    parse_badging,
    require,
    verify_signed_apk,
)
from scripts.release_asset_download import retry_urlopen  # noqa: E402

REPO = "avibe-bot/avibe"
PACKAGE_ID = ANDROID_PACKAGE_ID
RELEASE_CERT_SHA256 = ANDROID_RELEASE_CERT_SHA256
DEBUG_CERT_SHA256 = ANDROID_DEBUG_CERT_SHA256
MIRROR_BASE_URL = "https://dl.avibe.bot"

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_STABLE_TAG_RE = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


def release_notes(
    meta: AndroidPackageMetadata,
    *,
    source_sha: str,
    apk_sha256: str,
    cert_sha256: str,
) -> str:
    return (
        "<!-- avibe:update-notification=none -->\n"
        "<!-- vibe-remote:update-notification=none -->\n\n"
        f"Signed Avibe Android release APK (`{PACKAGE_ID}`).\n\n"
        f"- Version: `{meta.version_name}` (`versionCode` `{meta.version_code}`)\n"
        f"- Source: `{source_sha}`\n"
        f"- APK SHA-256: `{apk_sha256}`\n"
        f"- Signing certificate SHA-256: `{cert_sha256}`\n"
    )


def api(
    repo: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    method: str | None = None,
    optional: bool = False,
) -> Any:
    command = ["gh", "api", f"repos/{repo}/{path}"]
    resolved_method = method or ("POST" if payload is not None else None)
    if resolved_method is not None:
        command += ["--method", resolved_method]
    if payload is not None:
        command += ["--input", "-"]
    result = subprocess.run(
        command,
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if optional and result.returncode and "HTTP 404" in result.stderr:
        return None
    require(result.returncode == 0, "GitHub API request failed.")
    return json.loads(result.stdout) if result.stdout.strip() else None


def find_release(repo: str, tag: str) -> dict[str, Any] | None:
    found = api(repo, f"releases/tags/{urllib.parse.quote(tag, safe='')}", optional=True)
    if found is not None:
        return found
    for page in range(1, 101):
        rows = api(repo, f"releases?per_page=100&page={page}")
        require(isinstance(rows, list), "GitHub returned an invalid release list.")
        matches = [row for row in rows if isinstance(row, dict) and row.get("tag_name") == tag]
        if matches:
            require(len(matches) == 1, f"Ambiguous GitHub Releases for tag {tag}.")
            return matches[0]
        if len(rows) < 100:
            return None
    raise ValueError("GitHub release pagination exceeded 100 pages.")


def _list_release_assets(repo: str, release_id: int) -> list[dict[str, Any]]:
    assets: list[dict[str, Any]] = []
    for page in range(1, 101):
        rows = api(repo, f"releases/{release_id}/assets?per_page=100&page={page}")
        require(isinstance(rows, list), "Invalid release asset listing.")
        assets.extend(rows)
        if len(rows) < 100:
            break
    else:
        raise ValueError("Release asset listing exceeded 100 pages.")
    return assets


def resolve_tag_commit(repo: str, tag: str) -> str | None:
    refs = api(repo, f"git/matching-refs/tags/{urllib.parse.quote(tag, safe='')}")
    require(isinstance(refs, list), "GitHub returned an invalid tag ref listing.")
    matches = [ref for ref in refs if isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}"]
    if not matches:
        return None
    require(len(matches) == 1, f"Ambiguous git tag refs for {tag}.")
    obj = matches[0].get("object")
    require(
        isinstance(obj, dict)
        and obj.get("type") == "commit"
        and _COMMIT_RE.fullmatch(str(obj.get("sha") or "")) is not None,
        f"Existing tag {tag} is not a lightweight commit ref.",
    )
    return str(obj["sha"])


def latest_official(repo: str) -> dict[str, Any]:
    value = api(repo, "releases/latest")
    require(
        isinstance(value, dict)
        and value.get("draft") is False
        and value.get("prerelease") is False
        and _STABLE_TAG_RE.fullmatch(str(value.get("tag_name") or "")) is not None,
        "Repository Latest must remain a readable official stable release.",
    )
    return {"id": value["id"], "tag_name": value["tag_name"]}


def public_download(url: str, destination: Path, size: int) -> None:
    parsed = urllib.parse.urlsplit(url)
    require(parsed.scheme == "https", "Public asset readback requires HTTPS.")
    request = urllib.request.Request(url, headers={"User-Agent": "avibe-android-release-readback/1"})

    def write_stream(incoming: Any) -> int:
        final_url = incoming.geturl() if hasattr(incoming, "geturl") else url
        require(urllib.parse.urlsplit(final_url).scheme == "https", "Public asset readback redirected away from HTTPS.")
        total = 0
        try:
            with destination.open("wb") as outgoing:
                while chunk := incoming.read(1024 * 1024):
                    total += len(chunk)
                    require(total <= size, "Public asset exceeded expected size.")
                    outgoing.write(chunk)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return total

    total = retry_urlopen(request, write_stream, timeout=120)
    require(total == size, "Public asset size mismatch.")


def _asset_upload_content_type(name: str) -> str:
    if name.endswith(".apk"):
        return "application/vnd.android.package-archive"
    if name.endswith(".sha256"):
        return "text/plain"
    return "application/octet-stream"


def _upload_asset(repo: str, release_id: int, path: Path) -> dict[str, Any]:
    """Upload one release asset to the exact release ID via GitHub's uploads API."""
    query_name = urllib.parse.quote(path.name, safe="")
    url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={query_name}"
    result = subprocess.run(
        [
            "gh",
            "api",
            "--method",
            "POST",
            url,
            "--header",
            f"Content-Type: {_asset_upload_content_type(path.name)}",
            "--input",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    require(result.returncode == 0, f"Failed to upload release asset {path.name} to release {release_id}.")
    uploaded = json.loads(result.stdout) if result.stdout.strip() else None
    require(
        isinstance(uploaded, dict)
        and uploaded.get("name") == path.name
        and uploaded.get("size") == path.stat().st_size
        and uploaded.get("state") == "uploaded"
        and uploaded.get("digest") == f"sha256:{file_hash(path)}",
        f"Uploaded asset metadata mismatch for {path.name}.",
    )
    return uploaded


def _validate_draft(
    repo: str,
    draft: Any,
    *,
    meta: AndroidPackageMetadata,
    source_sha: str,
    notes: str,
    staged: dict[str, Path],
    expected_release_id: int | None = None,
    require_complete: bool = False,
) -> dict[str, dict[str, Any]]:
    require(isinstance(draft, dict) and isinstance(draft.get("id"), int), f"Invalid draft release payload for {meta.tag}.")
    release_id = draft["id"]
    if expected_release_id is not None:
        require(release_id == expected_release_id, f"Draft release ID changed unexpectedly for {meta.tag}.")
    require(
        draft.get("draft") is True
        and draft.get("tag_name") == meta.tag
        and draft.get("target_commitish") == source_sha
        and draft.get("prerelease") is True
        and draft.get("body") == notes,
        f"Draft release {meta.tag} does not match the verified Android build.",
    )
    assets = _list_release_assets(repo, release_id)
    by_name: dict[str, dict[str, Any]] = {}
    for asset in assets:
        require(isinstance(asset, dict) and isinstance(asset.get("name"), str), f"Invalid asset entry on draft {meta.tag}.")
        name = asset["name"]
        require(name not in by_name, f"Duplicate asset {name} on draft {meta.tag}.")
        by_name[name] = asset
    require(by_name.keys() <= staged.keys(), f"Draft release {meta.tag} contains unexpected assets.")
    if require_complete:
        require(by_name.keys() == staged.keys(), f"Draft release {meta.tag} is missing required assets before finalization.")
    for name, asset in by_name.items():
        local = staged[name]
        require(
            asset.get("state") == "uploaded"
            and asset.get("size") == local.stat().st_size
            and asset.get("digest") == f"sha256:{file_hash(local)}",
            f"Draft release asset {meta.tag}/{name} differs from verified bytes; refusing to clobber.",
        )
    return by_name


def verify_published(
    repo: str,
    meta: AndroidPackageMetadata,
    source_sha: str,
    notes: str,
    staged: dict[str, Path],
    before_latest: dict[str, Any],
    *,
    expected_release_id: int | None = None,
) -> dict[str, Any]:
    state = find_release(repo, meta.tag)
    require(
        state is not None
        and isinstance(state.get("id"), int)
        and (expected_release_id is None or state["id"] == expected_release_id)
        and state.get("tag_name") == meta.tag
        and state.get("target_commitish") == source_sha
        and state.get("draft") is False
        and state.get("prerelease") is True
        and state.get("body") == notes,
        f"Published release {meta.tag} does not match the verified Android build.",
    )
    require(resolve_tag_commit(repo, meta.tag) == source_sha, f"Published tag {meta.tag} points to another commit.")
    assets = _list_release_assets(repo, state["id"])
    require(
        len(assets) == len(staged) and {asset.get("name") for asset in assets} == staged.keys(),
        f"Published release {meta.tag} asset set mismatch.",
    )
    receipts: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="avibe-android-readback-") as temporary:
        for asset in assets:
            name = str(asset["name"])
            local = staged[name]
            size = local.stat().st_size
            sha = file_hash(local)
            url = f"https://github.com/{repo}/releases/download/{meta.tag}/{name}"
            require(
                asset.get("browser_download_url") == url
                and asset.get("size") == size
                and asset.get("digest") == f"sha256:{sha}"
                and asset.get("state") == "uploaded",
                f"Published asset metadata mismatch for {meta.tag}/{name}.",
            )
            downloaded = Path(temporary) / name
            public_download(url, downloaded, size)
            require(file_hash(downloaded) == sha, f"Public readback digest mismatch for {meta.tag}/{name}.")
            receipts[name] = {
                "url": url,
                "mirror_url": f"{MIRROR_BASE_URL}/releases/{meta.tag}/{name}",
                "size": size,
                "sha256": sha,
                "asset_id": asset["id"],
            }
    after_latest = latest_official(repo)
    require(after_latest == before_latest, "Repository Latest changed unexpectedly; inspect before retrying.")
    return {
        "repository": repo,
        "release_id": state["id"],
        "tag": meta.tag,
        "version_name": meta.version_name,
        "version_code": meta.version_code,
        "source_sha": source_sha,
        "draft": False,
        "prerelease": True,
        "latest_before": before_latest,
        "latest_after": after_latest,
        "release_url": f"https://github.com/{repo}/releases/tag/{meta.tag}",
        "latest_mirror_apk_url": f"{MIRROR_BASE_URL}/latest/Avibe_android.apk",
        "latest_mirror_sha256_url": f"{MIRROR_BASE_URL}/latest/Avibe_android.apk.sha256",
        "assets": receipts,
    }


def preflight(
    build_tools: Path,
    unsigned_apk: Path,
    source_sha: str,
    *,
    repo: str = REPO,
) -> dict[str, str]:
    require(repo == REPO, f"Refusing Android release preflight outside {REPO}.")
    require(_COMMIT_RE.fullmatch(source_sha) is not None, "source_sha must be a 40-hex lowercase commit SHA.")
    meta = inspect_unsigned_apk(build_tools, unsigned_apk)
    existing_commit = resolve_tag_commit(repo, meta.tag)
    if existing_commit is not None and existing_commit != source_sha:
        raise ValueError(
            f"Tag {meta.tag} already points to {existing_commit}; bump versionCode/versionName "
            "in android/app/build.gradle.kts or dispatch with publish=false."
        )
    existing_release = find_release(repo, meta.tag)
    if existing_release is not None:
        if existing_release.get("draft") is False:
            raise ValueError(
                f"Published release {meta.tag} already exists and is immutable; bump versionCode/versionName "
                "in android/app/build.gradle.kts or dispatch with publish=false."
            )
        require(
            existing_release.get("prerelease") is True and existing_release.get("target_commitish") == source_sha,
            f"Existing draft {meta.tag} does not match this commit; inspect or delete it before retrying.",
        )
    return {
        "tag": meta.tag,
        "version_name": meta.version_name,
        "version_code": meta.version_code,
        "apk_name": meta.apk_name,
        "sha256_name": meta.sha256_name,
    }


def publish(
    build_tools: Path,
    signed_apk: Path,
    source_sha: str,
    *,
    expected_apk_sha256: str,
    repo: str = REPO,
    ref: str = "refs/heads/master",
    expected_cert_sha256: str = RELEASE_CERT_SHA256,
) -> dict[str, Any]:
    require(repo == REPO and ref == "refs/heads/master", f"Publish Android releases only from {REPO} master.")
    require(_COMMIT_RE.fullmatch(source_sha) is not None, "source_sha must be a 40-hex lowercase commit SHA.")
    require(
        _SHA256_RE.fullmatch(expected_apk_sha256) is not None,
        "expected_apk_sha256 must be a 64-hex lowercase SHA-256 digest from the sign job.",
    )
    meta, apk_sha256, cert_sha256 = verify_signed_apk(
        signed_apk,
        build_tools=build_tools,
        expected_cert_sha256=expected_cert_sha256,
        expected_apk_sha256=expected_apk_sha256,
    )
    notes = release_notes(meta, source_sha=source_sha, apk_sha256=apk_sha256, cert_sha256=cert_sha256)
    before_latest = latest_official(repo)

    with tempfile.TemporaryDirectory(prefix="avibe-android-stage-") as temporary:
        stage_dir = Path(temporary)
        apk_path = stage_dir / meta.apk_name
        sha_path = stage_dir / meta.sha256_name
        shutil.copyfile(signed_apk, apk_path)
        sha_path.write_bytes(canonical_sha256_sidecar(apk_sha256, meta.apk_name))
        staged = {meta.apk_name: apk_path, meta.sha256_name: sha_path}

        state = find_release(repo, meta.tag)
        if state is not None and state.get("draft") is False:
            # Published releases are strictly immutable; only an identical retry passes.
            return verify_published(repo, meta, source_sha, notes, staged, before_latest)

        # Validate any pre-existing draft BEFORE creating or mutating any Git ref/tag.
        existing_assets: dict[str, dict[str, Any]] = {}
        if state is not None:
            require(isinstance(state.get("id"), int), f"Existing draft {meta.tag} has no numeric release ID.")
            state = api(repo, f"releases/{state['id']}")
            existing_assets = _validate_draft(
                repo,
                state,
                meta=meta,
                source_sha=source_sha,
                notes=notes,
                staged=staged,
                require_complete=False,
            )

        existing_commit = resolve_tag_commit(repo, meta.tag)
        if existing_commit is not None:
            require(
                existing_commit == source_sha,
                f"Existing tag {meta.tag} points to {existing_commit}, not {source_sha}; "
                "bump versionCode/versionName before publishing.",
            )
        else:
            api(repo, "git/refs", {"ref": f"refs/tags/{meta.tag}", "sha": source_sha})

        if state is None:
            state = api(
                repo,
                "releases",
                {
                    "tag_name": meta.tag,
                    "target_commitish": source_sha,
                    "name": meta.release_title,
                    "body": notes,
                    "draft": True,
                    "prerelease": True,
                    "make_latest": "false",
                },
            )
            existing_assets = _validate_draft(
                repo,
                state,
                meta=meta,
                source_sha=source_sha,
                notes=notes,
                staged=staged,
                require_complete=False,
            )

        release_id = int(state["id"])
        for name, path in sorted(staged.items()):
            if name not in existing_assets:
                _upload_asset(repo, release_id, path)

        # Re-fetch the exact draft by ID and prove its metadata + complete asset set
        # immediately before finalizing (guards against concurrent edits or stray assets).
        fresh_draft = api(repo, f"releases/{release_id}")
        _validate_draft(
            repo,
            fresh_draft,
            meta=meta,
            source_sha=source_sha,
            notes=notes,
            staged=staged,
            expected_release_id=release_id,
            require_complete=True,
        )
        require(resolve_tag_commit(repo, meta.tag) == source_sha, f"Tag {meta.tag} moved during upload.")
        api(
            repo,
            f"releases/{release_id}",
            {"draft": False, "prerelease": True, "make_latest": "false"},
            method="PATCH",
        )
        for attempt in range(10):
            published_state = api(repo, f"releases/tags/{urllib.parse.quote(meta.tag, safe='')}", optional=True)
            if isinstance(published_state, dict) and published_state.get("draft") is False:
                break
            if attempt < 9:
                time.sleep(1)
        return verify_published(
            repo,
            meta,
            source_sha,
            notes,
            staged,
            before_latest,
            expected_release_id=release_id,
        )


def _write_step_summary(receipt: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    apk_name = next(name for name in sorted(receipt["assets"]) if name.endswith(".apk"))
    sha_name = f"{apk_name}.sha256"
    lines = [
        f"### Android release `{receipt['tag']}`",
        "",
        f"- GitHub Release: {receipt['release_url']}",
        f"- Mirror APK (immutable): {receipt['assets'][apk_name]['mirror_url']}",
        f"- Mirror SHA-256 (immutable): {receipt['assets'][sha_name]['mirror_url']}",
        f"- Mirror APK (latest, updated by `release-mirror`): {receipt['latest_mirror_apk_url']}",
        f"- Mirror SHA-256 (latest, updated by `release-mirror`): {receipt['latest_mirror_sha256_url']}",
        f"- APK SHA-256: `{receipt['assets'][apk_name]['sha256']}`",
        "",
    ]
    with Path(summary_path).open("a", encoding="utf-8") as stream:
        stream.write("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    pre = subparsers.add_parser("preflight")
    pre.add_argument("--build-tools", type=Path, required=True)
    pre.add_argument("--unsigned-apk", type=Path, required=True)
    pre.add_argument("--source-sha", required=True)
    pre.add_argument("--repo", default=REPO)

    pub = subparsers.add_parser("publish")
    pub.add_argument("--build-tools", type=Path, required=True)
    pub.add_argument("--signed-apk", type=Path, required=True)
    pub.add_argument("--source-sha", required=True)
    pub.add_argument("--expected-apk-sha256", required=True)
    pub.add_argument("--repo", default=REPO)
    pub.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))

    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            info = preflight(args.build_tools, args.unsigned_apk, args.source_sha, repo=args.repo)
            print(json.dumps(info, sort_keys=True))
        else:
            receipt = publish(
                args.build_tools,
                args.signed_apk,
                args.source_sha,
                expected_apk_sha256=args.expected_apk_sha256,
                repo=args.repo,
                ref=args.ref,
            )
            _write_step_summary(receipt)
            print(json.dumps(receipt, sort_keys=True))
    except Exception as exc:
        print(f"::error::Android release {args.command} failed ({type(exc).__name__}).", file=sys.stderr)
        if isinstance(exc, ValueError):
            print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "ANDROID_DEBUG_CERT_SHA256",
    "ANDROID_PACKAGE_ID",
    "ANDROID_RELEASE_CERT_SHA256",
    "AndroidPackageMetadata",
    "DEBUG_CERT_SHA256",
    "PACKAGE_ID",
    "RELEASE_CERT_SHA256",
    "REPO",
    "api",
    "file_hash",
    "find_release",
    "inspect_unsigned_apk",
    "latest_official",
    "main",
    "parse_apksigner_report",
    "parse_badging",
    "preflight",
    "public_download",
    "publish",
    "release_notes",
    "require",
    "resolve_tag_commit",
    "verify_published",
    "verify_signed_apk",
]


if __name__ == "__main__":
    raise SystemExit(main())
