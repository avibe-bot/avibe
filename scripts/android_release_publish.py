#!/usr/bin/env python3
"""Verify and publish a signed Avibe Android release APK to GitHub Releases.

Signing runs in the protected ``android-release`` environment with keystore
secrets and read-only repository permissions. This script runs in a separate
downstream job with ``contents: write`` and no signing or R2 credentials: it
independently verifies the signed APK, publishes an immutable GitHub Release
(``android-v<versionName>-<versionCode>``, marked prerelease, non-latest, and
update-notification silent), and reads back the public bytes. ``release-mirror``
then mirrors those immutable bytes onto ``dl.avibe.bot`` and updates
``latest/Avibe_android.apk`` (+ ``.sha256``).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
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
from scripts.release_asset_download import retry_urlopen  # noqa: E402

REPO = "avibe-bot/avibe"
PACKAGE_ID = "bot.avibe.android"
MIRROR_BASE_URL = "https://dl.avibe.bot"
DEBUG_CERT_SHA256 = "9bbfdcf530c500d2c3043415c67b025371d8bb102f1cc1ae79fb355efe26cc6c"
MAX_APK_BYTES = 256 * 1024 * 1024

_VERSION_NAME_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_VERSION_CODE_RE = re.compile(r"[1-9][0-9]*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_STABLE_TAG_RE = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


@dataclass(frozen=True)
class AndroidPackageMetadata:
    package_id: str
    version_name: str
    version_code: str

    @property
    def tag(self) -> str:
        return f"android-v{self.version_name}-{self.version_code}"

    @property
    def apk_name(self) -> str:
        return f"Avibe_{self.version_name}-{self.version_code}_android.apk"

    @property
    def sha256_name(self) -> str:
        return f"{self.apk_name}.sha256"

    @property
    def release_title(self) -> str:
        return f"Avibe Android {self.version_name} ({self.version_code})"


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def parse_badging(output: str) -> AndroidPackageMetadata:
    """Parse and validate ``aapt dump badging`` output for a release APK."""
    lines = output.splitlines()
    require(lines and lines[0].startswith("package: "), "Cannot read Android release package metadata.")
    require("application-debuggable" not in lines, "The release APK is debuggable.")
    header = lines[0]

    def attr(name: str) -> str:
        matches = re.findall(rf"(?:^|\s){name}='([^']*)'", header)
        require(len(matches) == 1, f"Android APK metadata is missing unique {name}.")
        return matches[0]

    package_id = attr("name")
    version_code = attr("versionCode")
    version_name = attr("versionName")
    require(package_id == PACKAGE_ID, f"Unexpected Android release package ID: {package_id!r}.")
    require(
        _VERSION_NAME_RE.fullmatch(version_name) is not None,
        f"Android versionName must be canonical X.Y.Z SemVer: {version_name!r}.",
    )
    require(
        _VERSION_CODE_RE.fullmatch(version_code) is not None,
        f"Android versionCode must be a positive integer without leading zeros: {version_code!r}.",
    )
    return AndroidPackageMetadata(
        package_id=package_id,
        version_name=version_name,
        version_code=version_code,
    )


def parse_apksigner_report(output: str) -> str:
    """Validate ``apksigner verify --verbose --print-certs`` output and return cert SHA-256."""
    lines = output.splitlines()
    require("Number of signers: 1" in lines, "The release APK must have exactly one signer.")
    require(
        "Verified using v2 scheme (APK Signature Scheme v2): true" in lines,
        "The release APK did not verify with APK Signature Scheme v2.",
    )
    fingerprints = [
        match.group(1)
        for line in lines
        if (match := re.fullmatch(r"Signer #1 certificate SHA-256 digest: ([0-9a-f]{64})", line))
    ]
    require(len(fingerprints) == 1, "Could not read one Android release certificate fingerprint.")
    fingerprint = fingerprints[0]
    require(
        not re.search(r"(?im)^Signer #[0-9]+ certificate DN:.*CN=Android Debug(?:,|$)", output)
        and fingerprint != DEBUG_CERT_SHA256,
        "An Android debug certificate cannot sign this release.",
    )
    return fingerprint


def _run_tool(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if check and result.returncode != 0:
        raise ValueError(f"{Path(command[0]).name} failed with exit code {result.returncode}.")
    return result


def inspect_unsigned_apk(build_tools: Path, apk: Path) -> AndroidPackageMetadata:
    require(apk.is_file() and not apk.is_symlink() and 0 < apk.stat().st_size <= MAX_APK_BYTES, "Invalid unsigned APK.")
    badging = _run_tool([str(build_tools / "aapt"), "dump", "badging", str(apk)])
    meta = parse_badging(badging.stdout)
    verify = _run_tool([str(build_tools / "apksigner"), "verify", str(apk)], check=False)
    require(verify.returncode != 0, "Expected an unsigned APK during preflight.")
    return meta


def verify_signed_apk(build_tools: Path, apk: Path) -> tuple[AndroidPackageMetadata, str, str]:
    require(apk.is_file() and not apk.is_symlink() and 0 < apk.stat().st_size <= MAX_APK_BYTES, "Invalid signed APK.")
    badging = _run_tool([str(build_tools / "aapt"), "dump", "badging", str(apk)])
    meta = parse_badging(badging.stdout)
    _run_tool([str(build_tools / "zipalign"), "-c", "-P", "16", "4", str(apk)])
    report = _run_tool([str(build_tools / "apksigner"), "verify", "--verbose", "--print-certs", str(apk)])
    cert_sha256 = parse_apksigner_report(report.stdout)
    apk_sha256 = file_hash(apk)
    return meta, apk_sha256, cert_sha256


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


def _upload_asset(repo: str, tag: str, path: Path) -> None:
    result = subprocess.run(
        ["gh", "release", "upload", tag, "--repo", repo, str(path)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    require(result.returncode == 0, f"Failed to upload release asset {path.name}.")


def verify_published(
    repo: str,
    meta: AndroidPackageMetadata,
    source_sha: str,
    notes: str,
    staged: dict[str, Path],
    before_latest: dict[str, Any],
) -> dict[str, Any]:
    state = find_release(repo, meta.tag)
    require(
        state is not None
        and state.get("tag_name") == meta.tag
        and state.get("draft") is False
        and state.get("prerelease") is True
        and state.get("body") == notes,
        f"Published release {meta.tag} does not match the verified Android build.",
    )
    require(resolve_tag_commit(repo, meta.tag) == source_sha, f"Published tag {meta.tag} points to another commit.")
    assets: list[dict[str, Any]] = []
    for page in range(1, 101):
        rows = api(repo, f"releases/{state['id']}/assets?per_page=100&page={page}")
        require(isinstance(rows, list), "Invalid release asset listing.")
        assets.extend(rows)
        if len(rows) < 100:
            break
    else:
        raise ValueError("Release asset listing exceeded 100 pages.")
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
        require(existing_release.get("prerelease") is True, f"Existing draft {meta.tag} must be marked prerelease.")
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
    repo: str = REPO,
    ref: str = "refs/heads/master",
) -> dict[str, Any]:
    require(repo == REPO and ref == "refs/heads/master", f"Publish Android releases only from {REPO} master.")
    require(_COMMIT_RE.fullmatch(source_sha) is not None, "source_sha must be a 40-hex lowercase commit SHA.")
    meta, apk_sha256, cert_sha256 = verify_signed_apk(build_tools, signed_apk)
    notes = release_notes(meta, source_sha=source_sha, apk_sha256=apk_sha256, cert_sha256=cert_sha256)
    before_latest = latest_official(repo)

    with tempfile.TemporaryDirectory(prefix="avibe-android-stage-") as temporary:
        stage_dir = Path(temporary)
        apk_path = stage_dir / meta.apk_name
        sha_path = stage_dir / meta.sha256_name
        shutil.copyfile(signed_apk, apk_path)
        sha_path.write_text(f"{apk_sha256}  {meta.apk_name}\n", encoding="utf-8")
        staged = {meta.apk_name: apk_path, meta.sha256_name: sha_path}

        state = find_release(repo, meta.tag)
        if state is not None and state.get("draft") is False:
            # Published releases are strictly immutable; only an identical retry passes.
            return verify_published(repo, meta, source_sha, notes, staged, before_latest)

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
        require(
            isinstance(state, dict)
            and state.get("draft") is True
            and state.get("tag_name") == meta.tag
            and state.get("prerelease") is True
            and state.get("body") == notes,
            f"Existing draft release {meta.tag} does not match the verified Android build.",
        )

        existing_assets = {
            str(asset["name"]): asset
            for asset in (state.get("assets") or [])
            if isinstance(asset, dict) and asset.get("name")
        }
        require(existing_assets.keys() <= staged.keys(), f"Draft release {meta.tag} contains unexpected assets.")
        for name, path in sorted(staged.items()):
            if name in existing_assets:
                asset = existing_assets[name]
                require(
                    asset.get("digest") == f"sha256:{file_hash(path)}" and asset.get("size") == path.stat().st_size,
                    f"Draft release asset {meta.tag}/{name} differs from verified bytes; refusing to clobber.",
                )
            else:
                _upload_asset(repo, meta.tag, path)

        require(resolve_tag_commit(repo, meta.tag) == source_sha, f"Tag {meta.tag} moved during upload.")
        api(
            repo,
            f"releases/{state['id']}",
            {"draft": False, "prerelease": True, "make_latest": "false"},
            method="PATCH",
        )
        for attempt in range(10):
            published_state = api(repo, f"releases/tags/{urllib.parse.quote(meta.tag, safe='')}", optional=True)
            if isinstance(published_state, dict) and published_state.get("draft") is False:
                break
            if attempt < 9:
                time.sleep(1)
        return verify_published(repo, meta, source_sha, notes, staged, before_latest)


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


if __name__ == "__main__":
    raise SystemExit(main())
