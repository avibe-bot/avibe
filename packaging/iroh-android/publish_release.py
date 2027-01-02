#!/usr/bin/env python3
"""Create-only GitHub Release publisher for verified Android iroh artifacts.

Invoked only by the guarded publish job in .github/workflows/iroh-android-gate.yml
after release.py preflight succeeds. Never updates or adopts an existing tag or
draft release, and uploads only the exact verified asset set from the manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import release  # noqa: E402

API_ROOT = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")


class PublishError(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise PublishError(message)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class GitHubReleaseClient:
    """Minimal GitHub REST client for atomic ref creation and draft-then-finalize release."""

    def __init__(self, repository: str, token: str, *, api_root: str = API_ROOT) -> None:
        require(bool(repository) and "/" in repository, "invalid repository")
        require(bool(token), "GH_TOKEN is required for publication")
        self.repository = repository
        self.token = token
        self.api_root = api_root.rstrip("/")

    def _headers(self, content_type: str | None = "application/json") -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "avibe-iroh-android-publisher/1",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def request_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict | None = None,
        expected_status: int,
    ) -> dict | list:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=body, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            exc.close()
            raise PublishError(f"GitHub API {method} {url} failed (HTTP {exc.code}): {detail}") from None
        require(status == expected_status, f"GitHub API {method} {url} returned HTTP {status}, expected {expected_status}")
        return json.loads(raw)

    def list_releases(self) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            url = f"{self.api_root}/repos/{self.repository}/releases?per_page=100&page={page}"
            batch = self.request_json("GET", url, expected_status=200)
            require(isinstance(batch, list), "invalid releases list response")
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def compare_commits(self, base: str, head: str) -> dict:
        url = f"{self.api_root}/repos/{self.repository}/compare/{base}...{head}?per_page=1"
        data = self.request_json("GET", url, expected_status=200)
        require(isinstance(data, dict), "invalid compare response")
        return data

    def get_release(self, release_id: int) -> dict:
        url = f"{self.api_root}/repos/{self.repository}/releases/{release_id}"
        data = self.request_json("GET", url, expected_status=200)
        require(isinstance(data, dict), "invalid release lookup response")
        return data

    def get_tag_ref(self, tag: str) -> dict:
        quoted = urllib.parse.quote(tag, safe="")
        url = f"{self.api_root}/repos/{self.repository}/git/ref/tags/{quoted}"
        data = self.request_json("GET", url, expected_status=200)
        require(isinstance(data, dict), "invalid tag ref response")
        return data

    def create_tag_ref(self, tag: str, sha: str) -> dict:
        url = f"{self.api_root}/repos/{self.repository}/git/refs"
        data = self.request_json(
            "POST",
            url,
            payload={"ref": f"refs/tags/{tag}", "sha": sha},
            expected_status=201,
        )
        require(isinstance(data, dict), "invalid create ref response")
        return data

    def create_draft_release(self, tag: str, sha: str, name: str, body: str) -> dict:
        url = f"{self.api_root}/repos/{self.repository}/releases"
        data = self.request_json(
            "POST",
            url,
            payload={
                "tag_name": tag,
                "target_commitish": sha,
                "name": name,
                "body": body,
                "draft": True,
                "prerelease": False,
                "make_latest": "false",
            },
            expected_status=201,
        )
        require(isinstance(data, dict), "invalid create release response")
        return data

    def upload_asset(self, upload_url_template: str, path: Path) -> dict:
        base = upload_url_template.split("{", 1)[0]
        url = f"{base}?name={urllib.parse.quote(path.name, safe='')}"
        data = path.read_bytes()
        local_sha = hashlib.sha256(data).hexdigest()
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers("application/octet-stream"),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            exc.close()
            raise PublishError(f"asset upload failed for {path.name} (HTTP {exc.code}): {detail}") from None
        require(status == 201, f"asset upload for {path.name} returned HTTP {status}, expected 201")
        parsed = json.loads(raw)
        require(
            isinstance(parsed, dict)
            and type(parsed.get("id")) is int
            and parsed["id"] > 0
            and parsed.get("name") == path.name
            and parsed.get("state") == "uploaded"
            and parsed.get("size") == len(data),
            f"unexpected asset upload receipt for {path.name}",
        )
        digest_field = parsed.get("digest")
        if digest_field is not None:
            require(
                digest_field == f"sha256:{local_sha}",
                f"uploaded asset digest mismatch for {path.name}: {digest_field!r} != sha256:{local_sha}",
            )
        return parsed

    def finalize_release(self, release_id: int) -> dict:
        url = f"{self.api_root}/repos/{self.repository}/releases/{release_id}"
        data = self.request_json(
            "PATCH",
            url,
            payload={"draft": False, "make_latest": "false"},
            expected_status=200,
        )
        require(isinstance(data, dict), "invalid finalize release response")
        return data


def verified_upload_files(directory: Path, manifest: dict) -> list[Path]:
    assets = manifest.get("assets")
    require(isinstance(assets, dict) and bool(assets), "release manifest has no assets")
    manifest_path = directory / release.RELEASE_NAME
    require(manifest_path.is_file() and not manifest_path.is_symlink(), f"missing {release.RELEASE_NAME}")

    allowed_names = set(assets.keys()) | {release.RELEASE_NAME}
    actual_entries = list(directory.iterdir())
    unexpected = sorted(
        entry.name for entry in actual_entries
        if not entry.is_file() or entry.is_symlink() or entry.name not in allowed_names
    )
    require(not unexpected, f"refusing to publish directory with unvalidated files: {', '.join(unexpected)}")

    upload_paths: list[Path] = []
    for name in sorted(assets.keys()):
        require(Path(name).name == name and name not in {".", "..", release.RELEASE_NAME},
                f"unsafe asset filename: {name}")
        path = directory / name
        require(path.is_file() and not path.is_symlink(), f"missing verified asset: {name}")
        entry = assets[name]
        require(sha256(path) == entry["sha256"], f"asset SHA-256 changed before upload: {name}")
        require(path.stat().st_size == entry["size"], f"asset size changed before upload: {name}")
        upload_paths.append(path)
    upload_paths.append(manifest_path)
    return upload_paths


def _verify_remote_assets(remote_assets: object, receipts: dict[str, dict], *, context: str) -> None:
    require(isinstance(remote_assets, list), f"{context} has invalid assets list")
    by_name: dict[str, dict] = {}
    for item in remote_assets:
        require(isinstance(item, dict) and isinstance(item.get("name"), str),
                f"{context} contains invalid asset entry")
        name = item["name"]
        require(name not in by_name, f"{context} contains duplicate asset name: {name}")
        by_name[name] = item
    require(
        set(by_name.keys()) == set(receipts.keys()),
        f"{context} asset set differs: got {sorted(by_name.keys())}, expected {sorted(receipts.keys())}",
    )
    for name, expected in receipts.items():
        actual = by_name[name]
        require(
            type(actual.get("id")) is int and actual["id"] == expected["id"],
            f"{context} asset id mismatch for {name}: {actual.get('id')!r} != {expected['id']!r}",
        )
        require(
            actual.get("state") == "uploaded",
            f"{context} asset {name} is not in uploaded state: {actual.get('state')!r}",
        )
        require(
            actual.get("size") == expected["size"],
            f"{context} asset size mismatch for {name}: {actual.get('size')!r} != {expected['size']!r}",
        )
        actual_digest = actual.get("digest")
        if expected["digest"] is not None or actual_digest is not None:
            want_digest = f"sha256:{expected['sha256']}"
            require(
                actual_digest == want_digest,
                f"{context} asset digest mismatch for {name}: {actual_digest!r} != {want_digest!r}",
            )


def publish_release(
    client: GitHubReleaseClient,
    directory: Path,
    tag: str,
    env: dict[str, str],
    *,
    source_sha: str | None = None,
) -> dict:
    release.publication_context(env, tag)
    workflow_sha = env.get("GITHUB_SHA", "")
    require(len(workflow_sha) == 40 and all(ch in "0123456789abcdef" for ch in workflow_sha), "invalid GITHUB_SHA")
    target_sha = source_sha or workflow_sha
    require(len(target_sha) == 40 and all(ch in "0123456789abcdef" for ch in target_sha), "invalid source_sha")
    if target_sha != workflow_sha:
        comparison = client.compare_commits(target_sha, workflow_sha)
        merge_base = comparison.get("merge_base_commit")
        require(
            comparison.get("status") in {"ahead", "identical"}
            and isinstance(merge_base, dict)
            and merge_base.get("sha") == target_sha,
            f"source_sha {target_sha} is not an ancestor of master {workflow_sha}",
        )

    manifest_path = directory / release.RELEASE_NAME
    manifest = release.read_json(manifest_path)
    require(manifest.get("release_state") == "published", "preflight must mark manifest published before upload")
    require(manifest.get("release_tag") == tag, "manifest release_tag mismatch")
    require(manifest.get("source_commit") == target_sha, "manifest source_commit mismatch")

    upload_paths = verified_upload_files(directory, manifest)

    # Reject any pre-existing release (including drafts) before touching git refs.
    existing = [item for item in client.list_releases() if item.get("tag_name") == tag]
    require(not existing, f"release/draft already exists for tag: {tag}")

    # Atomically reserve refs/tags/<tag> at the exact proven commit; GitHub returns
    # HTTP 422 if another writer created the tag concurrently.
    created_ref = client.create_tag_ref(tag, target_sha)
    ref_obj = created_ref.get("object") or {}
    require(
        created_ref.get("ref") == f"refs/tags/{tag}" and ref_obj.get("sha") == target_sha,
        f"created ref does not match {tag} @ {target_sha}",
    )

    # Recheck no release/draft raced in between list and ref creation.
    existing_after_ref = [item for item in client.list_releases() if item.get("tag_name") == tag]
    require(not existing_after_ref, f"concurrent release/draft appeared for tag: {tag}")

    body = (
        "<!-- avibe:update-notification=none -->\n"
        "Qualified iroh Android AAR (no portmapper, 16 KB aligned, API 26), not an Avibe product release.\n"
        "See iroh-android-release.json for the upstream/core versions, NDK/Rust toolchain,\n"
        "emulator runtime proof, provenance, URLs and SHA-256 checksums.\n"
        "Consume iroh-android-support.zip with the AAR for redistribution license/NOTICE texts.\n"
    )
    draft = client.create_draft_release(
        tag=tag,
        sha=target_sha,
        name=f"Avibe iroh Android binary {tag}",
        body=body,
    )
    release_id = draft.get("id")
    upload_url = draft.get("upload_url")
    require(type(release_id) is int and release_id > 0, "invalid draft release id")
    require(isinstance(upload_url, str) and upload_url.startswith("https://"), "invalid draft upload_url")
    require(draft.get("draft") is True and draft.get("tag_name") == tag, "created release is not a matching draft")
    require(not draft.get("assets"), "fresh draft release unexpectedly already has assets")

    receipts: dict[str, dict] = {}
    for path in upload_paths:
        local_bytes = path.read_bytes()
        local_sha = hashlib.sha256(local_bytes).hexdigest()
        receipt = client.upload_asset(upload_url, path)
        require(
            isinstance(receipt, dict)
            and type(receipt.get("id")) is int
            and receipt["id"] > 0
            and receipt.get("name") == path.name
            and receipt.get("state") == "uploaded"
            and receipt.get("size") == len(local_bytes),
            f"invalid upload receipt for {path.name}",
        )
        receipt_digest = receipt.get("digest")
        if receipt_digest is not None:
            require(
                receipt_digest == f"sha256:{local_sha}",
                f"upload receipt digest mismatch for {path.name}: {receipt_digest!r} != sha256:{local_sha}",
            )
        receipts[path.name] = {
            "id": receipt["id"],
            "size": len(local_bytes),
            "sha256": local_sha,
            "digest": receipt_digest,
        }

    # Recheck ref immutability, single-release uniqueness, draft status, and exact
    # remote draft asset inventory before making this release public.
    live_ref = client.get_tag_ref(tag)
    live_obj = live_ref.get("object") or {}
    require(live_obj.get("sha") == target_sha, f"tag ref {tag} moved before finalization")
    matching = [item for item in client.list_releases() if item.get("tag_name") == tag]
    require(
        len(matching) == 1
        and matching[0].get("id") == release_id
        and matching[0].get("draft") is True,
        f"unexpected concurrent or non-draft release for tag {tag} before finalization",
    )
    live_draft = client.get_release(release_id)
    require(
        live_draft.get("id") == release_id
        and live_draft.get("draft") is True
        and live_draft.get("tag_name") == tag,
        f"live release {release_id} is no longer a matching draft before finalization",
    )
    _verify_remote_assets(live_draft.get("assets"), receipts, context="pre-finalize draft")

    finalized = client.finalize_release(release_id)
    require(
        finalized.get("id") == release_id
        and finalized.get("draft") is False
        and finalized.get("tag_name") == tag,
        "finalized release identity mismatch",
    )
    _verify_remote_assets(finalized.get("assets"), receipts, context="finalized release")
    return finalized


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--source-sha", default="")
    args = parser.parse_args(argv)
    env = dict(os.environ)
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    client = GitHubReleaseClient(release.REPOSITORY, token)
    try:
        finalized = publish_release(
            client, args.directory, args.tag, env, source_sha=args.source_sha or None,
        )
    except (PublishError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Published create-only release {args.tag} (id={finalized['id']}, assets={len(finalized.get('assets', []))}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
