"""Tests for verified Android release APK publication and workflow custody boundaries."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from scripts import android_release_publish as pub
from scripts import release_mirror as mirror


ROOT = Path(__file__).resolve().parents[1]
SOURCE_SHA = "a" * 40
CERT_SHA = "a61b2607032c8ab95bb9c29c96f4dbc0db085002732c16e907edcf7e831cdd06"
VALID_BADGING = (
    "package: name='bot.avibe.android' versionCode='1' versionName='0.1.0' "
    "platformBuildVersionName='16' platformBuildVersionCode='36'\n"
    "sdkVersion:'26'\n"
    "targetSdkVersion:'36'\n"
)
VALID_APKSIGNER = (
    "Verifies\n"
    "Verified using v1 scheme (JAR signing): false\n"
    "Verified using v2 scheme (APK Signature Scheme v2): true\n"
    "Verified using v3 scheme (APK Signature Scheme v3): true\n"
    "Number of signers: 1\n"
    "Signer #1 certificate DN: CN=Avibe Release, O=Avibe\n"
    f"Signer #1 certificate SHA-256 digest: {CERT_SHA}\n"
)


def _write_fake_tools(
    tools_dir: Path,
    *,
    badging: str = VALID_BADGING,
    apksigner_rc: int = 0,
    apksigner_out: str = VALID_APKSIGNER,
    zipalign_rc: int = 0,
) -> None:
    tools_dir.mkdir(parents=True, exist_ok=True)
    aapt = tools_dir / "aapt"
    aapt.write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{badging}EOF\n", encoding="utf-8")
    aapt.chmod(0o755)
    zipalign = tools_dir / "zipalign"
    zipalign.write_text(f"#!/usr/bin/env bash\nexit {zipalign_rc}\n", encoding="utf-8")
    zipalign.chmod(0o755)
    apksigner = tools_dir / "apksigner"
    apksigner.write_text(
        f"#!/usr/bin/env bash\ncat <<'EOF'\n{apksigner_out}EOF\nexit {apksigner_rc}\n",
        encoding="utf-8",
    )
    apksigner.chmod(0o755)


def test_parse_badging_accepts_canonical_release_metadata_and_derives_names():
    meta = pub.parse_badging(VALID_BADGING)
    assert meta.package_id == "bot.avibe.android"
    assert meta.version_name == "0.1.0"
    assert meta.version_code == "1"
    assert meta.tag == "android-v0.1.0-1"
    assert meta.apk_name == "Avibe_0.1.0-1_android.apk"
    assert meta.sha256_name == "Avibe_0.1.0-1_android.apk.sha256"
    assert mirror.avibe_asset_tag(meta.tag)


@pytest.mark.parametrize(
    ("badging", "match"),
    [
        ("", "Cannot read Android release package metadata"),
        (VALID_BADGING + "application-debuggable\n", "debuggable"),
        (VALID_BADGING.replace("bot.avibe.android", "bot.avibe.android.debug"), "Unexpected Android release package ID"),
        (VALID_BADGING.replace("versionName='0.1.0'", "versionName='0.1.0-beta1'"), "canonical X.Y.Z"),
        (VALID_BADGING.replace("versionName='0.1.0'", "versionName='01.0.0'"), "canonical X.Y.Z"),
        (VALID_BADGING.replace("versionCode='1'", "versionCode='0'"), "positive integer"),
        (VALID_BADGING.replace("versionCode='1'", "versionCode='01'"), "positive integer"),
    ],
)
def test_parse_badging_rejects_invalid_metadata(badging, match):
    with pytest.raises(ValueError, match=match):
        pub.parse_badging(badging)


@pytest.mark.parametrize(
    ("report", "match"),
    [
        (VALID_APKSIGNER.replace("Number of signers: 1", "Number of signers: 2"), "exactly one signer"),
        (VALID_APKSIGNER.replace("v2): true", "v2): false"), "Scheme v2"),
        (VALID_APKSIGNER.replace(CERT_SHA, "not-a-digest"), "certificate fingerprint"),
        (VALID_APKSIGNER.replace("CN=Avibe Release", "CN=Android Debug"), "debug certificate"),
        (VALID_APKSIGNER.replace(CERT_SHA, pub.DEBUG_CERT_SHA256), "debug certificate"),
    ],
)
def test_parse_apksigner_report_rejects_untrusted_signatures(report, match):
    with pytest.raises(ValueError, match=match):
        pub.parse_apksigner_report(report)


def test_preflight_passes_for_new_tag_and_rejects_conflicts(tmp_path, monkeypatch):
    tools = tmp_path / "build-tools"
    _write_fake_tools(tools, apksigner_rc=1, apksigner_out="DOES NOT VERIFY\n")
    unsigned = tmp_path / "app-release-unsigned.apk"
    unsigned.write_bytes(b"unsigned-apk-bytes")

    monkeypatch.setattr(pub, "resolve_tag_commit", lambda repo, tag: None)
    monkeypatch.setattr(pub, "find_release", lambda repo, tag: None)
    info = pub.preflight(tools, unsigned, SOURCE_SHA)
    assert info == {
        "tag": "android-v0.1.0-1",
        "version_name": "0.1.0",
        "version_code": "1",
        "apk_name": "Avibe_0.1.0-1_android.apk",
        "sha256_name": "Avibe_0.1.0-1_android.apk.sha256",
    }

    # Existing tag on another commit must fail fast before signing approval.
    monkeypatch.setattr(pub, "resolve_tag_commit", lambda repo, tag: "b" * 40)
    with pytest.raises(ValueError, match="already points to"):
        pub.preflight(tools, unsigned, SOURCE_SHA)

    # Existing published release is immutable and must fail fast.
    monkeypatch.setattr(pub, "resolve_tag_commit", lambda repo, tag: SOURCE_SHA)
    monkeypatch.setattr(pub, "find_release", lambda repo, tag: {"tag_name": tag, "draft": False, "prerelease": True})
    with pytest.raises(ValueError, match="already exists and is immutable"):
        pub.preflight(tools, unsigned, SOURCE_SHA)

    # Already-signed APK fails unsigned check.
    _write_fake_tools(tools, apksigner_rc=0, apksigner_out=VALID_APKSIGNER)
    monkeypatch.setattr(pub, "find_release", lambda repo, tag: None)
    with pytest.raises(ValueError, match="unsigned APK"):
        pub.preflight(tools, unsigned, SOURCE_SHA)


class FakeGitHub:
    def __init__(self, *, latest_tag: str = "v3.2.15") -> None:
        self.tags: dict[str, str] = {}
        self.releases: dict[str, dict] = {}
        self.asset_blobs: dict[tuple[str, str], bytes] = {}
        self.latest_tag = latest_tag
        self.next_release_id = 100
        self.next_asset_id = 500
        self.patch_payloads: list[dict] = []

    def api(self, repo, path, payload=None, *, method=None, optional=False):
        assert repo == pub.REPO
        if path == "releases/latest":
            return {"id": 1, "tag_name": self.latest_tag, "draft": False, "prerelease": False}
        if path.startswith("git/matching-refs/tags/"):
            tag = path.removeprefix("git/matching-refs/tags/")
            if tag not in self.tags:
                return []
            return [{"ref": f"refs/tags/{tag}", "object": {"type": "commit", "sha": self.tags[tag]}}]
        if path == "git/refs" and payload is not None:
            tag = payload["ref"].removeprefix("refs/tags/")
            assert tag not in self.tags
            self.tags[tag] = payload["sha"]
            return {"ref": payload["ref"], "object": {"type": "commit", "sha": payload["sha"]}}
        if path.startswith("releases/tags/"):
            tag = path.removeprefix("releases/tags/")
            rel = self.releases.get(tag)
            if rel is None or rel["draft"]:
                if optional:
                    return None
                raise ValueError("HTTP 404")
            return rel
        if path.startswith("releases?per_page=100"):
            return list(self.releases.values())
        if path == "releases" and payload is not None:
            tag = payload["tag_name"]
            self.next_release_id += 1
            rel = {
                "id": self.next_release_id,
                "tag_name": tag,
                "name": payload["name"],
                "body": payload["body"],
                "draft": payload["draft"],
                "prerelease": payload["prerelease"],
                "assets": [],
            }
            self.releases[tag] = rel
            return rel
        if path.startswith("releases/") and path.endswith("/assets?per_page=100&page=1"):
            rel_id = int(path.split("/")[1])
            rel = next(r for r in self.releases.values() if r["id"] == rel_id)
            return list(rel["assets"])
        if path.startswith("releases/") and method == "PATCH":
            rel_id = int(path.split("/")[1])
            rel = next(r for r in self.releases.values() if r["id"] == rel_id)
            self.patch_payloads.append(dict(payload))
            rel["draft"] = payload["draft"]
            rel["prerelease"] = payload["prerelease"]
            return rel
        raise AssertionError(f"unexpected api call: {method} {path} {payload}")

    def upload(self, repo, tag, path: Path) -> None:
        assert repo == pub.REPO
        rel = self.releases[tag]
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        self.next_asset_id += 1
        self.asset_blobs[(tag, path.name)] = data
        rel["assets"].append({
            "id": self.next_asset_id,
            "name": path.name,
            "size": len(data),
            "digest": f"sha256:{sha}",
            "state": "uploaded",
            "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/{path.name}",
        })

    def public_download(self, url: str, destination: Path, size: int) -> None:
        prefix = f"https://github.com/{pub.REPO}/releases/download/"
        assert url.startswith(prefix)
        tag, name = url.removeprefix(prefix).split("/", 1)
        data = self.asset_blobs[(tag, name)]
        assert len(data) == size
        destination.write_bytes(data)


def test_publish_creates_immutable_silent_prerelease_and_reads_back_public_bytes(tmp_path, monkeypatch):
    tools = tmp_path / "build-tools"
    _write_fake_tools(tools)
    signed_apk = tmp_path / "avibe-android-release.apk"
    apk_bytes = b"PK\x03\x04signed-android-apk-bytes"
    signed_apk.write_bytes(apk_bytes)
    apk_sha = hashlib.sha256(apk_bytes).hexdigest()

    gh = FakeGitHub()
    monkeypatch.setattr(pub, "api", gh.api)
    monkeypatch.setattr(pub, "_upload_asset", gh.upload)
    monkeypatch.setattr(pub, "public_download", gh.public_download)

    summary_file = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    receipt = pub.publish(tools, signed_apk, SOURCE_SHA, repo=pub.REPO, ref="refs/heads/master")
    pub._write_step_summary(receipt)

    assert receipt["tag"] == "android-v0.1.0-1"
    assert receipt["draft"] is False
    assert receipt["prerelease"] is True
    assert receipt["latest_before"] == receipt["latest_after"] == {"id": 1, "tag_name": "v3.2.15"}
    assert gh.patch_payloads == [{"draft": False, "prerelease": True, "make_latest": "false"}]

    published = gh.releases["android-v0.1.0-1"]
    assert mirror.silent_release_notes(published["body"]) is True
    assert "<!-- avibe:update-notification=none -->" in published["body"]
    assert "<!-- vibe-remote:update-notification=none -->" in published["body"]
    assert CERT_SHA in published["body"]
    assert apk_sha in published["body"]

    apk_name = "Avibe_0.1.0-1_android.apk"
    sha_name = "Avibe_0.1.0-1_android.apk.sha256"
    assert set(receipt["assets"]) == {apk_name, sha_name}
    assert gh.asset_blobs[("android-v0.1.0-1", sha_name)].decode("utf-8") == f"{apk_sha}  {apk_name}\n"

    summary = summary_file.read_text(encoding="utf-8")
    assert f"https://dl.avibe.bot/releases/android-v0.1.0-1/{apk_name}" in summary
    assert "https://dl.avibe.bot/latest/Avibe_android.apk" in summary

    # Idempotent retry with identical commit and bytes succeeds without mutating GitHub.
    gh.patch_payloads.clear()
    retry = pub.publish(tools, signed_apk, SOURCE_SHA, repo=pub.REPO, ref="refs/heads/master")
    assert retry["release_id"] == receipt["release_id"]
    assert gh.patch_payloads == []

    # Retrying the same tag from a new commit or with different APK bytes fails closed.
    with pytest.raises(ValueError, match="does not match"):
        pub.publish(tools, signed_apk, "b" * 40, repo=pub.REPO, ref="refs/heads/master")

    other_apk = tmp_path / "different.apk"
    other_apk.write_bytes(b"PK\x03\x04different-bytes")
    with pytest.raises(ValueError, match="does not match"):
        pub.publish(tools, other_apk, SOURCE_SHA, repo=pub.REPO, ref="refs/heads/master")


def test_publish_refuses_non_master_and_clobbering_mismatched_draft(tmp_path, monkeypatch):
    tools = tmp_path / "build-tools"
    _write_fake_tools(tools)
    signed_apk = tmp_path / "avibe-android-release.apk"
    signed_apk.write_bytes(b"signed-apk")

    with pytest.raises(ValueError, match="master"):
        pub.publish(tools, signed_apk, SOURCE_SHA, repo=pub.REPO, ref="refs/heads/feature")
    with pytest.raises(ValueError, match="avibe-bot/avibe"):
        pub.publish(tools, signed_apk, SOURCE_SHA, repo="fork/avibe", ref="refs/heads/master")

    gh = FakeGitHub()
    monkeypatch.setattr(pub, "api", gh.api)
    monkeypatch.setattr(pub, "_upload_asset", gh.upload)
    monkeypatch.setattr(pub, "public_download", gh.public_download)

    meta = pub.parse_badging(VALID_BADGING)
    apk_sha = pub.file_hash(signed_apk)
    notes = pub.release_notes(meta, source_sha=SOURCE_SHA, apk_sha256=apk_sha, cert_sha256=CERT_SHA)
    gh.tags[meta.tag] = SOURCE_SHA
    gh.releases[meta.tag] = {
        "id": 99,
        "tag_name": meta.tag,
        "name": meta.release_title,
        "body": notes,
        "draft": True,
        "prerelease": True,
        "assets": [{
            "id": 1,
            "name": meta.apk_name,
            "size": 10,
            "digest": "sha256:" + "0" * 64,
            "state": "uploaded",
            "browser_download_url": f"https://github.com/{pub.REPO}/releases/download/{meta.tag}/{meta.apk_name}",
        }],
    }
    with pytest.raises(ValueError, match="refusing to clobber"):
        pub.publish(tools, signed_apk, SOURCE_SHA, repo=pub.REPO, ref="refs/heads/master")


def test_android_release_workflow_enforces_pinned_checkouts_and_job_isolation():
    wf = yaml.safe_load((ROOT / ".github/workflows/android-release.yml").read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    assert set(jobs) == {"build", "sign", "publish"}
    assert jobs["build"]["permissions"] == {"actions": "read", "contents": "read"}
    assert jobs["sign"]["permissions"] == {"contents": "read"}
    assert jobs["sign"]["environment"] == "android-release"
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    assert "environment" not in jobs["publish"]
    assert jobs["publish"]["needs"] == "sign"
    assert "inputs.publish == true" in jobs["publish"]["if"]
    assert "refs/heads/master" in jobs["publish"]["if"]
    assert "avibe-bot/avibe" in jobs["publish"]["if"]

    for job_name in ("sign", "publish"):
        checkout = next(
            step for step in jobs[job_name]["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        assert checkout["with"]["ref"] == "${{ github.sha }}"
        assert checkout["with"]["persist-credentials"] is False

    # Confirm sign_release_apk.sh syntax remains valid alongside workflow changes.
    check = subprocess.run(
        ["bash", "-n", str(ROOT / "android/scripts/sign_release_apk.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr
