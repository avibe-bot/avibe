"""Tests for verified Android release APK publication and workflow custody boundaries."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from runpy import run_path
import subprocess

import pytest
import yaml

from scripts import android_apk_verify as apk_verify
from scripts import android_release_publish as pub
from scripts import release_mirror as mirror


ROOT = Path(__file__).resolve().parents[1]
SOURCE_SHA = "a" * 40
CERT_SHA = apk_verify.ANDROID_RELEASE_CERT_SHA256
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


def test_production_signer_pin_is_single_source_of_truth():
    mirror_android = run_path(str(ROOT / "scripts/release_mirror_android.py"))
    assert CERT_SHA == "a61b2607032c8ab95bb9c29c96f4dbc0db085002732c16e907edcf7e831cdd06"
    assert pub.RELEASE_CERT_SHA256 == CERT_SHA
    assert mirror_android["ANDROID_RELEASE_CERT_SHA256"] == CERT_SHA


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
        # Any other non-debug keystore must also be rejected against the pinned production signer.
        (VALID_APKSIGNER.replace(CERT_SHA, "f" * 64), "pinned release certificate"),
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

    # Existing draft targeting another commit must fail fast.
    monkeypatch.setattr(
        pub,
        "find_release",
        lambda repo, tag: {"tag_name": tag, "draft": True, "prerelease": True, "target_commitish": "c" * 40},
    )
    with pytest.raises(ValueError, match="does not match this commit"):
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
        self.uploaded_to_release_ids: list[tuple[int, str]] = []
        self.on_before_finalize_refetch = None

    def _by_id(self, rel_id: int) -> dict:
        return next(r for r in self.releases.values() if r["id"] == rel_id)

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
                "target_commitish": payload["target_commitish"],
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
            return list(self._by_id(rel_id)["assets"])
        if path.startswith("releases/") and method is None and path.count("/") == 1:
            rel_id = int(path.split("/")[1])
            rel = self._by_id(rel_id)
            if self.on_before_finalize_refetch is not None and len(rel["assets"]) == 2:
                self.on_before_finalize_refetch(rel)
            return rel
        if path.startswith("releases/") and method == "PATCH":
            rel_id = int(path.split("/")[1])
            rel = self._by_id(rel_id)
            self.patch_payloads.append(dict(payload))
            rel["draft"] = payload["draft"]
            rel["prerelease"] = payload["prerelease"]
            return rel
        raise AssertionError(f"unexpected api call: {method} {path} {payload}")

    def upload(self, repo, release_id: int, path: Path) -> dict:
        assert repo == pub.REPO
        assert isinstance(release_id, int)
        rel = self._by_id(release_id)
        tag = rel["tag_name"]
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        self.next_asset_id += 1
        self.asset_blobs[(tag, path.name)] = data
        self.uploaded_to_release_ids.append((release_id, path.name))
        entry = {
            "id": self.next_asset_id,
            "name": path.name,
            "size": len(data),
            "digest": f"sha256:{sha}",
            "state": "uploaded",
            "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/{path.name}",
        }
        rel["assets"].append(entry)
        return entry

    def public_download(self, url: str, destination: Path, size: int) -> None:
        prefix = f"https://github.com/{pub.REPO}/releases/download/"
        assert url.startswith(prefix)
        tag, name = url.removeprefix(prefix).split("/", 1)
        data = self.asset_blobs[(tag, name)]
        assert len(data) == size
        destination.write_bytes(data)


def test_publish_creates_immutable_silent_prerelease_by_id_and_reads_back_public_bytes(tmp_path, monkeypatch):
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

    receipt = pub.publish(
        tools,
        signed_apk,
        SOURCE_SHA,
        expected_apk_sha256=apk_sha,
        repo=pub.REPO,
        ref="refs/heads/master",
    )
    pub._write_step_summary(receipt)

    assert receipt["tag"] == "android-v0.1.0-1"
    assert receipt["draft"] is False
    assert receipt["prerelease"] is True
    assert receipt["latest_before"] == receipt["latest_after"] == {"id": 1, "tag_name": "v3.2.15"}
    assert gh.patch_payloads == [{"draft": False, "prerelease": True, "make_latest": "false"}]
    # Assets were uploaded by exact numeric release ID, never by tag.
    assert gh.uploaded_to_release_ids == [
        (receipt["release_id"], "Avibe_0.1.0-1_android.apk"),
        (receipt["release_id"], "Avibe_0.1.0-1_android.apk.sha256"),
    ]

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
    retry = pub.publish(
        tools,
        signed_apk,
        SOURCE_SHA,
        expected_apk_sha256=apk_sha,
        repo=pub.REPO,
        ref="refs/heads/master",
    )
    assert retry["release_id"] == receipt["release_id"]
    assert gh.patch_payloads == []

    # Retrying the same tag from a new commit or with different APK bytes fails closed.
    with pytest.raises(ValueError, match="does not match"):
        pub.publish(
            tools,
            signed_apk,
            "b" * 40,
            expected_apk_sha256=apk_sha,
            repo=pub.REPO,
            ref="refs/heads/master",
        )

    other_apk = tmp_path / "different.apk"
    other_apk.write_bytes(b"PK\x03\x04different-bytes")
    other_sha = hashlib.sha256(b"PK\x03\x04different-bytes").hexdigest()
    with pytest.raises(ValueError, match="does not match"):
        pub.publish(
            tools,
            other_apk,
            SOURCE_SHA,
            expected_apk_sha256=other_sha,
            repo=pub.REPO,
            ref="refs/heads/master",
        )


def test_publish_enforces_sign_digest_continuity_and_pinned_signer_before_any_api_call(tmp_path, monkeypatch):
    tools = tmp_path / "build-tools"
    signed_apk = tmp_path / "avibe-android-release.apk"
    signed_apk.write_bytes(b"signed-apk")
    apk_sha = pub.file_hash(signed_apk)

    def fail_api(*args, **kwargs):
        raise AssertionError("GitHub API must not be called when APK verification fails")

    monkeypatch.setattr(pub, "api", fail_api)

    # Digest continuity mismatch from sign job fails before touching GitHub.
    _write_fake_tools(tools)
    with pytest.raises(ValueError, match="expected digest"):
        pub.publish(
            tools,
            signed_apk,
            SOURCE_SHA,
            expected_apk_sha256="0" * 64,
            repo=pub.REPO,
            ref="refs/heads/master",
        )

    # Unauthorized non-debug signer fails against the pinned production certificate before touching GitHub.
    _write_fake_tools(tools, apksigner_out=VALID_APKSIGNER.replace(CERT_SHA, "e" * 64))
    with pytest.raises(ValueError, match="pinned release certificate"):
        pub.publish(
            tools,
            signed_apk,
            SOURCE_SHA,
            expected_apk_sha256=apk_sha,
            repo=pub.REPO,
            ref="refs/heads/master",
        )


def test_publish_validates_preexisting_draft_before_creating_tag_and_rechecks_before_patch(tmp_path, monkeypatch):
    tools = tmp_path / "build-tools"
    _write_fake_tools(tools)
    signed_apk = tmp_path / "avibe-android-release.apk"
    signed_apk.write_bytes(b"signed-apk")
    apk_sha = pub.file_hash(signed_apk)

    with pytest.raises(ValueError, match="master"):
        pub.publish(tools, signed_apk, SOURCE_SHA, expected_apk_sha256=apk_sha, repo=pub.REPO, ref="refs/heads/feature")
    with pytest.raises(ValueError, match="avibe-bot/avibe"):
        pub.publish(tools, signed_apk, SOURCE_SHA, expected_apk_sha256=apk_sha, repo="fork/avibe", ref="refs/heads/master")

    # 1. Pre-existing incompatible draft (no tag exists yet): must fail BEFORE creating refs/tags/<tag>.
    gh = FakeGitHub()
    monkeypatch.setattr(pub, "api", gh.api)
    monkeypatch.setattr(pub, "_upload_asset", gh.upload)
    monkeypatch.setattr(pub, "public_download", gh.public_download)

    meta = pub.parse_badging(VALID_BADGING)
    notes = pub.release_notes(meta, source_sha=SOURCE_SHA, apk_sha256=apk_sha, cert_sha256=CERT_SHA)
    gh.releases[meta.tag] = {
        "id": 99,
        "tag_name": meta.tag,
        "target_commitish": "d" * 40,  # Wrong commit!
        "name": meta.release_title,
        "body": notes,
        "draft": True,
        "prerelease": True,
        "assets": [],
    }
    with pytest.raises(ValueError, match="does not match"):
        pub.publish(tools, signed_apk, SOURCE_SHA, expected_apk_sha256=apk_sha, repo=pub.REPO, ref="refs/heads/master")
    assert gh.tags == {}  # Tag was NOT created.

    # 2. Pre-existing draft with mismatched asset must refuse to clobber before creating tag.
    gh.releases[meta.tag]["target_commitish"] = SOURCE_SHA
    gh.releases[meta.tag]["assets"] = [{
        "id": 1,
        "name": meta.apk_name,
        "size": 10,
        "digest": "sha256:" + "0" * 64,
        "state": "uploaded",
        "browser_download_url": f"https://github.com/{pub.REPO}/releases/download/{meta.tag}/{meta.apk_name}",
    }]
    with pytest.raises(ValueError, match="refusing to clobber"):
        pub.publish(tools, signed_apk, SOURCE_SHA, expected_apk_sha256=apk_sha, repo=pub.REPO, ref="refs/heads/master")
    assert gh.tags == {}  # Tag still NOT created.

    # 3. Concurrent stray asset added before final PATCH must abort finalization.
    gh2 = FakeGitHub()
    monkeypatch.setattr(pub, "api", gh2.api)
    monkeypatch.setattr(pub, "_upload_asset", gh2.upload)
    monkeypatch.setattr(pub, "public_download", gh2.public_download)

    def inject_stray_asset(rel):
        rel["assets"].append({
            "id": 999,
            "name": "stray.apk",
            "size": 5,
            "digest": "sha256:" + "1" * 64,
            "state": "uploaded",
            "browser_download_url": f"https://github.com/{pub.REPO}/releases/download/{meta.tag}/stray.apk",
        })

    gh2.on_before_finalize_refetch = inject_stray_asset
    with pytest.raises(ValueError, match="unexpected assets"):
        pub.publish(tools, signed_apk, SOURCE_SHA, expected_apk_sha256=apk_sha, repo=pub.REPO, ref="refs/heads/master")
    assert gh2.patch_payloads == []
    assert gh2.releases[meta.tag]["draft"] is True


def test_android_release_workflow_enforces_backstop_digest_pinning_serialization_and_isolation():
    wf = yaml.safe_load((ROOT / ".github/workflows/android-release.yml").read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    assert set(jobs) == {"build", "sign", "publish"}
    assert jobs["build"]["permissions"] == {"actions": "read", "contents": "read"}
    assert jobs["sign"]["permissions"] == {"contents": "read"}
    assert jobs["sign"]["environment"] == "android-release"
    assert jobs["sign"]["outputs"] == {
        "signed_apk_sha256": "${{ steps.sign.outputs.signed_apk_sha256 }}",
        "source_sha": "${{ needs.build.outputs.source_sha }}",
    }
    assert jobs["publish"]["permissions"] == {"actions": "read", "contents": "write"}
    assert jobs["publish"]["concurrency"] == {"group": "android-release-publish", "cancel-in-progress": False}
    assert "environment" not in jobs["publish"]
    assert jobs["publish"]["needs"] == "sign"
    assert "inputs.publish == true" in jobs["publish"]["if"]
    assert "refs/heads/master" in jobs["publish"]["if"]
    assert "avibe-bot/avibe" in jobs["publish"]["if"]

    # Both build (pre-approval) and publish (pre-mutation) run the exact-SHA master backstop without --allow-ancestor.
    for job_name in ("build", "publish"):
        backstop_steps = [
            step for step in jobs[job_name]["steps"] if "scripts/ci_release_backstop.py" in str(step.get("run", ""))
        ]
        assert len(backstop_steps) == 1, job_name
        run_text = backstop_steps[0]["run"]
        assert '--source-sha "$RELEASE_SHA"' in run_text
        assert "--allow-ancestor" not in run_text

    # publish passes the sign job's APK digest via env (never interpolated into run:).
    publish_step = next(
        step for step in jobs["publish"]["steps"] if "scripts/android_release_publish.py publish" in str(step.get("run", ""))
    )
    assert publish_step["env"]["EXPECTED_APK_SHA256"] == "${{ needs.sign.outputs.signed_apk_sha256 }}"
    assert '--expected-apk-sha256 "$EXPECTED_APK_SHA256"' in publish_step["run"]

    for job_name in ("sign", "publish"):
        checkout = next(
            step for step in jobs[job_name]["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        assert checkout["with"]["ref"] == "${{ github.sha }}"
        assert checkout["with"]["persist-credentials"] is False

    publish_checkout = next(
        step for step in jobs["publish"]["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert set(publish_checkout["with"]["sparse-checkout"].split()) == {"scripts", "ios/scripts"}

    # Confirm sign_release_apk.sh syntax remains valid alongside workflow changes.
    check = subprocess.run(
        ["bash", "-n", str(ROOT / "android/scripts/sign_release_apk.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def _android_release_jobs() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/android-release.yml").read_text(encoding="utf-8"))["jobs"]


@pytest.fixture
def source_repo(tmp_path):
    """Master with two Android packages (-9, then -10) and one commit that never reached it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
    }

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(name: str, workflow: str = "") -> str:
        if workflow:
            (repo / ".github/workflows").mkdir(parents=True, exist_ok=True)
            (repo / ".github/workflows/any.yml").write_text(workflow, encoding="utf-8")
            git("add", ".github")
        git("commit", "-q", "--allow-empty", "-m", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "master")
    shas = {"old": commit("old")}
    git("tag", "android-v0.1.0-9")
    shas["released"] = commit("released")
    git("tag", "android-v0.1.0-10")
    git("tag", "android-vnext")
    shas["proven"] = commit("proven", workflow="old")
    shas["current"] = commit("current", workflow="new")
    git("checkout", "-q", "-b", "side")
    shas["side"] = commit("side")
    git("checkout", "-q", "master")
    shas["head"] = commit("head")
    step = next(step for step in _android_release_jobs()["build"]["steps"] if step.get("id") == "source")

    def resolve(source: str, publish: str = "false"):
        output = tmp_path / "output"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            cwd=repo, capture_output=True, text=True,
            env={**env, "INPUT_SOURCE_SHA": source, "WORKFLOW_SHA": shas["head"], "PUBLISH": publish,
                 "GITHUB_OUTPUT": str(output)},
        )
        built = git("-C", "source", "rev-parse", "HEAD") if (repo / "source").exists() else None
        return result, output.read_text(encoding="utf-8"), built

    return shas, resolve


@pytest.mark.parametrize(("source", "expected"), [("", "head"), ("proven", "proven"), ("released", "released")])
def test_android_release_builds_exactly_the_resolved_source(source_repo, source, expected):
    shas, resolve = source_repo
    result, output, built = resolve(shas.get(source, source))
    assert result.returncode == 0, result.stderr
    assert output == f"source_sha={shas[expected]}\n"
    assert built == shas[expected]


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("master", "40-character"),
        ("abbreviated", "40-character"),
        ("uppercase", "40-character"),
        ("padded", "40-character"),
        ("f" * 40, "not on master"),
        ("side", "not on master"),
        ("old", "older than refs/tags/android-v0.1.0-10"),
    ],
)
def test_android_release_refuses_an_inadmissible_source(source_repo, source, reason):
    shas, resolve = source_repo
    proven = shas["proven"]
    forms = {"abbreviated": proven[:12], "uppercase": "A" * 40, "padded": f"{proven} "}
    result, output, built = resolve(forms.get(source) or shas.get(source, source))
    assert result.returncode == 1
    assert reason in result.stdout
    assert output == "" and built is None


@pytest.mark.parametrize(
    ("source", "publish", "accepted"),
    [("proven", "true", False), ("proven", "false", True), ("current", "true", True), ("", "true", True)],
)
def test_android_release_signs_nothing_it_cannot_publish(source_repo, source, publish, accepted):
    """GITHUB_TOKEN may not release a commit whose workflow files differ from the default branch's."""
    shas, resolve = source_repo
    result, output, built = resolve(shas.get(source, source), publish)
    assert (result.returncode == 0) is accepted, result.stdout
    if not accepted:
        assert "Use publish=false" in result.stdout
        assert output == "" and built is None


@pytest.mark.parametrize(
    ("event", "publish", "source", "required"),
    [
        ("workflow_dispatch", True, "", True),
        ("workflow_dispatch", True, SOURCE_SHA, True),
        ("workflow_dispatch", False, SOURCE_SHA, True),
        ("workflow_dispatch", False, "", False),
        ("pull_request", None, "", False),
    ],
)
def test_android_release_requires_the_exact_proof_of_a_named_source(event, publish, source, required):
    """The full run and the iPhone gate of that SHA; tests/test_ci_release_backstop.py holds their refusals."""
    from tests.test_release_verification import _workflow_value

    steps = _android_release_jobs()["build"]["steps"]
    proof = next(step for step in steps if "scripts/ci_release_backstop.py" in str(step.get("run", "")))
    values = {"github.event_name": event, "inputs.publish": publish, "inputs.source_sha": source}
    assert _workflow_value(proof["if"], values, {"true": True}) is required
    order = [step.get("id") or step.get("name") for step in steps]
    assert order.index("source") < order.index(proof["name"]) < order.index("Build release APK without secrets")


def test_android_release_uses_the_workflow_commit_only_for_its_tools():
    """Everything that is built, proven, named or published follows the source commit."""
    def uses(value, path=()):
        if isinstance(value, dict):
            return [hit for key, item in value.items() for hit in uses(item, (*path, key))]
        if isinstance(value, list):
            return [hit for index, item in enumerate(value) for hit in uses(item, (*path, index))]
        return [path] if "github.sha" in str(value).lower() or "GITHUB_SHA" in str(value) else []

    jobs = _android_release_jobs()
    found = set()
    for job, *_rest, index, _block, key in uses(jobs):
        step = jobs[job]["steps"][index]
        found.add((job, step.get("id") or step["uses"].split("@")[0], key))
    assert found == {
        ("build", "source", "WORKFLOW_SHA"),
        ("sign", "actions/checkout", "ref"),
        ("publish", "actions/checkout", "ref"),
    }
    assert jobs["build"]["outputs"] == {"source_sha": "${{ steps.source.outputs.source_sha }}"}
    expected = {"build": "steps.source", "sign": "needs.build", "publish": "needs.sign"}
    for job, origin in expected.items():
        for step in jobs[job]["steps"]:
            for value in (step.get("env", {}).get("RELEASE_SHA"), str(step.get("with", {}).get("name", ""))):
                if value and "${{" in value:
                    assert f"{origin}.outputs.source_sha" in value, (job, step.get("name"))
    for step in jobs["build"]["steps"]:
        for text in (str(step.get("run", "")), str(step.get("with", {}).get("path", ""))):
            for line in text.splitlines():
                if "android/app/" in line or "gradlew" in line or "npm ci" in line:
                    assert "source/" in line, line
