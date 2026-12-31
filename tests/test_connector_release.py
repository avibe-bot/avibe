"""Connector build/release contract, signing isolation, and workflow security tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import zipfile

import pytest
import yaml

from scripts import certum_signing
from scripts import connector_macos_signing as macos_sign
from scripts import connector_release as release
from scripts import release_mirror as mirror
from tests.test_certum_signing import signed_pe, unsigned_pe


ROOT = Path(__file__).resolve().parents[1]
SOURCE = "a" * 40
DISPATCH_SHA = "b" * 40
RUN = "98765"
TAG = "connector-runtime-v2026.10.3-1"
VERSION = "2026.10.3-avibe.1"
UPSTREAM_VERSION = "2026.10.3"
BEFORE_LATEST = {"id": 321, "tag_name": "v3.3.0"}

SOURCE_CFG = {
    "version": VERSION,
    "upstream_version": UPSTREAM_VERSION,
    "upstream_ref": "de6376c5af4a67cbc65258682e5a01781827643d",
    "upstream_tree": "9abfeaf1da3a8fa672dd924ee2a26ebe0b6bce2f",
    "go_version": "1.27.3",
}


def fake_elf(machine: int, payload: bytes = b"elf-fixture") -> bytes:
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2  # ELFCLASS64
    header[5] = 1  # ELFDATA2LSB
    header[6] = 1  # EV_CURRENT
    struct.pack_into("<HH", header, 16, 2, machine)  # ET_EXEC
    return bytes(header) + payload


def fake_macho(cputype: int, *, filetype: int = 2, payload: bytes = b"macho-fixture") -> bytes:
    header = bytearray(32)
    header[0:4] = b"\xcf\xfa\xed\xfe"  # MH_MAGIC_64 little-endian
    struct.pack_into("<III", header, 4, cputype, 0, filetype)
    return bytes(header) + payload


def fake_binary_bytes(target: str, *, signed: bool = False) -> bytes:
    if target == "linux-x64":
        return fake_elf(62, b"linux-x64")
    if target == "linux-arm64":
        return fake_elf(183, b"linux-arm64")
    if target == "darwin-arm64":
        return fake_macho(0x0100000C, payload=b"darwin-arm64-signed" if signed else b"darwin-arm64")
    if target == "darwin-x64":
        return fake_macho(0x01000007, payload=b"darwin-x64-signed" if signed else b"darwin-x64")
    if target == "win32-x64":
        raw = unsigned_pe(x64=True) + b"win32-x64-connector"
        return signed_pe(raw) if signed else raw
    raise AssertionError(target)


def fake_notices() -> bytes:
    return (
        f"Avibe connector {VERSION}\n"
        f"Modified by Avibe from cloudflared {UPSTREAM_VERSION}\n"
        f"https://github.com/cloudflare/cloudflared.git at {SOURCE_CFG['upstream_ref']}\n\n"
        "Apache License 2.0\n"
    ).encode("utf-8")


def write_artifact_dir(
    directory: Path,
    target: str,
    *,
    source_sha: str = SOURCE,
    run_id: str = RUN,
    attempt: int = 1,
    notices: bytes | None = None,
    binary_bytes: bytes | None = None,
    metadata_overrides: dict | None = None,
) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    name = release.BINARY_NAMES[target]
    raw = fake_binary_bytes(target) if binary_bytes is None else binary_bytes
    (directory / name).write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    (directory / (name + ".sha256")).write_bytes(f"{sha}  {name}\n".encode("ascii"))
    notice_bytes = fake_notices() if notices is None else notices
    (directory / release.NOTICES_NAME).write_bytes(notice_bytes)
    meta = {
        "schema_version": 1,
        "version": VERSION,
        "upstream_version": UPSTREAM_VERSION,
        "target": target,
        "binary": name,
        "binary_sha256": sha,
        "binary_bytes": len(raw),
        "notices": release.NOTICES_NAME,
        "notices_sha256": hashlib.sha256(notice_bytes).hexdigest(),
        "source_sha": source_sha,
        "workflow_run_id": run_id,
        "workflow_run_attempt": attempt,
        "go_version": SOURCE_CFG["go_version"],
        "tests_passed": True,
    }
    if metadata_overrides:
        meta.update(metadata_overrides)
    (directory / "metadata.json").write_text(json.dumps(meta, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def test_source_config_and_one_to_one_tag_mapping(tmp_path):
    cfg_path = tmp_path / "source.json"
    cfg_path.write_text(json.dumps(SOURCE_CFG), encoding="utf-8")
    loaded = release.load_source_config(cfg_path)
    assert loaded == SOURCE_CFG
    assert release.validate_tag(TAG, loaded) == (VERSION, UPSTREAM_VERSION)
    assert mirror._OBJECT_ONLY_TAG_RE.fullmatch(TAG)

    for bad_tag in (
        "connector-runtime-2026.10.3-avibe.1",
        "connector-runtime-v2026.10.3-2",
        "connector-runtime-v2026.10.3-0",
        "connector-runtime-v2026.10.4-1",
    ):
        with pytest.raises(ValueError):
            release.validate_tag(bad_tag, loaded)


@pytest.mark.parametrize("target", release.TARGETS)
def test_verify_artifact_dir_accepts_valid_and_rejects_mismatched_arch(tmp_path, target):
    good = tmp_path / f"good-{target}"
    meta = write_artifact_dir(good, target)
    assert release.verify_artifact_dir(good, target, SOURCE_CFG, SOURCE, RUN, 1) == meta

    wrong_target = "linux-x64" if target != "linux-x64" else "linux-arm64"
    bad = tmp_path / f"bad-{target}"
    write_artifact_dir(bad, target, binary_bytes=fake_binary_bytes(wrong_target))
    with pytest.raises(ValueError):
        release.verify_artifact_dir(bad, target, SOURCE_CFG, SOURCE, RUN, 1)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_sha", "c" * 40),
        ("workflow_run_id", "12345"),
        ("workflow_run_attempt", 2),
        ("tests_passed", False),
        ("version", "2026.10.3-avibe.2"),
        ("go_version", "1.26.0"),
        ("unexpected_key", "nope"),
    ],
)
def test_verify_artifact_dir_rejects_tampered_metadata(tmp_path, field, value):
    directory = tmp_path / "artifact"
    write_artifact_dir(directory, "linux-x64", metadata_overrides={field: value})
    with pytest.raises(ValueError):
        release.verify_artifact_dir(directory, "linux-x64", SOURCE_CFG, SOURCE, RUN, 1)


def test_verify_artifact_dir_rejects_already_signed_windows_input(tmp_path):
    directory = tmp_path / "win"
    write_artifact_dir(directory, "win32-x64", binary_bytes=fake_binary_bytes("win32-x64", signed=True))
    with pytest.raises(ValueError, match="already carries a signature"):
        release.verify_artifact_dir(directory, "win32-x64", SOURCE_CFG, SOURCE, RUN, 1)


def _wire_prepare_stubs(
    monkeypatch,
    tmp_path,
    *,
    tag_exists: bool = False,
    release_exists: bool = False,
    notices_override_target: str | None = None,
):
    from scripts import ci_release_backstop as real_backstop

    source_dir = tmp_path / "repo"
    (source_dir / "packaging" / "connector").mkdir(parents=True)
    (source_dir / "packaging" / "connector" / "source.json").write_text(json.dumps(SOURCE_CFG), encoding="utf-8")
    monkeypatch.setattr(release, "ROOT", source_dir)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REPOSITORY", release.REPO)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/master")
    monkeypatch.setenv("GITHUB_SHA", SOURCE)
    monkeypatch.setenv("GH_TOKEN", "fixture-token")

    monkeypatch.setattr(release, "checkout_source_inputs", lambda _gh, _src: None)

    class FakeBackstop:
        GitHubApi = staticmethod(lambda repo, token: object())
        prove_backstop_sha = staticmethod(
            lambda _gh, source_sha: real_backstop.BackstopProof(
                run_id=555, source_sha=source_sha, event="push", run_attempt=1
            )
        )
        resolve_tag_sha = staticmethod(lambda _gh, _tag: SOURCE)

    monkeypatch.setattr(release, "backstop", FakeBackstop)

    staged_artifacts: dict[int, Path] = {}
    for index, target in enumerate(release.TARGETS, start=100):
        art_dir = tmp_path / "producer" / target
        notices = fake_notices() + b"drift" if target == notices_override_target else fake_notices()
        write_artifact_dir(art_dir, target, notices=notices)
        staged_artifacts[index] = art_dir

    run_obj = {
        "id": int(RUN),
        "run_attempt": 1,
        "head_sha": SOURCE,
        "path": release.BUILD_WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        "event": "push",
        "head_branch": "master",
        "head_repository": {"full_name": release.REPO},
        "run_started_at": "2026-12-31T00:00:00Z",
    }
    monkeypatch.setattr(release.artifacts, "check_run", lambda *args, **kw: run_obj)
    monkeypatch.setattr(
        release.artifacts,
        "successful_job",
        lambda _repo, _run_id, _attempt, name, **_kw: {
            "id": 1000 + release.TARGETS.index(name),
            "name": name,
            "started_at": "2026-12-31T00:01:00Z",
            "completed_at": "2026-12-31T00:10:00Z",
        },
    )

    def fake_artifact_for_job(_repo, _run_id, _sha, name, _job):
        target = next(t for t in release.TARGETS if name == f"avibe-connector-{t}-{SOURCE}")
        art_id = 100 + release.TARGETS.index(target)
        return {
            "id": art_id,
            "name": name,
            "expired": False,
            "digest": "sha256:" + ("1" * 64),
            "workflow_run": {"id": int(RUN), "head_sha": SOURCE},
        }

    def fake_download_verified(_repo, artifact, destination: Path):
        shutil.copytree(staged_artifacts[artifact["id"]], destination)

    monkeypatch.setattr(release.artifacts, "artifact_for_job", fake_artifact_for_job)
    monkeypatch.setattr(release.artifacts, "download_verified", fake_download_verified)

    def fake_api(path: str, payload=None, *, optional: bool = False):
        if path.startswith("git/matching-refs/tags/"):
            return [{"ref": f"refs/tags/{TAG}"}] if tag_exists else []
        if path == f"releases/tags/{TAG}":
            return {"id": 999, "tag_name": TAG, "draft": False} if release_exists else None
        if path.startswith("releases?"):
            return [{"id": 999, "tag_name": TAG, "draft": True}] if release_exists else []
        raise AssertionError(f"unexpected api call: {path}")

    monkeypatch.setattr(release, "api", fake_api)
    return staged_artifacts


def test_prepare_emits_pinned_outputs_and_enforces_tag_and_confirmation_guards(monkeypatch, tmp_path):
    _wire_prepare_stubs(monkeypatch, tmp_path)
    out = tmp_path / "prepared" / "assets"
    gh_out = tmp_path / "github_output"
    record = release.prepare(TAG, SOURCE, RUN, 1, out, publish_requested=False, github_output=gh_out)
    assert record["version"] == VERSION
    assert set(record["artifacts"]) == set(release.TARGETS)
    assert (out / release.NOTICES_NAME).read_bytes() == fake_notices()
    lines = dict(line.split("=", 1) for line in gh_out.read_text().splitlines())
    assert lines["version"] == VERSION
    assert lines["darwin_arm64_artifact_id"] == str(100 + release.TARGETS.index("darwin-arm64"))
    assert lines["win32_x64_sha256"] == hashlib.sha256(fake_binary_bytes("win32-x64")).hexdigest()

    # Confirmation is required before signing when publish=true.
    with pytest.raises(ValueError, match="confirmation"):
        release.prepare(TAG, SOURCE, RUN, 1, tmp_path / "p2" / "assets", publish_requested=True, confirmation="wrong")

    # Immutable tag guard fails before any signing job starts.
    _wire_prepare_stubs(monkeypatch, tmp_path / "t2", tag_exists=True)
    with pytest.raises(ValueError, match="immutable tag already exists"):
        release.prepare(TAG, SOURCE, RUN, 1, tmp_path / "t2" / "out" / "assets")

    _wire_prepare_stubs(monkeypatch, tmp_path / "t3", release_exists=True)
    with pytest.raises(ValueError, match="release already exists"):
        release.prepare(TAG, SOURCE, RUN, 1, tmp_path / "t3" / "out" / "assets")

    # Divergent notices across targets fail closed.
    _wire_prepare_stubs(monkeypatch, tmp_path / "t4", notices_override_target="win32-x64")
    with pytest.raises(ValueError, match="notices differ"):
        release.prepare(TAG, SOURCE, RUN, 1, tmp_path / "t4" / "out" / "assets")


def test_fetch_unsigned_verifies_artifact_identity_and_digest(monkeypatch, tmp_path):
    staged = _wire_prepare_stubs(monkeypatch, tmp_path)
    win_id = 100 + release.TARGETS.index("win32-x64")
    expected_sha = hashlib.sha256(fake_binary_bytes("win32-x64")).hexdigest()

    monkeypatch.setattr(
        release,
        "api",
        lambda path, **_kw: {
            "id": win_id,
            "name": f"avibe-connector-win32-x64-{SOURCE}",
            "expired": False,
            "digest": "sha256:" + ("2" * 64),
            "workflow_run": {"id": int(RUN), "head_sha": SOURCE},
        },
    )
    dest = tmp_path / "unsigned" / "cloudflared-win32-x64.exe"
    release.fetch_unsigned(
        source=SOURCE, run_id=RUN, artifact_id=win_id, target="win32-x64", expected_sha256=expected_sha, output_path=dest
    )
    assert dest.read_bytes() == (staged[win_id] / "cloudflared-win32-x64.exe").read_bytes()

    with pytest.raises(ValueError, match="prepared SHA-256"):
        release.fetch_unsigned(
            source=SOURCE,
            run_id=RUN,
            artifact_id=win_id,
            target="win32-x64",
            expected_sha256="0" * 64,
            output_path=tmp_path / "unsigned2" / "cloudflared-win32-x64.exe",
        )


def test_verify_smoke_checks_digest_format_and_exact_version_output(monkeypatch, tmp_path):
    binary = tmp_path / "cloudflared-darwin-arm64"
    raw = fake_binary_bytes("darwin-arm64", signed=True)
    binary.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    gh_out = tmp_path / "gh_out"

    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=f"cloudflared version {VERSION} (Avibe)\n", stderr=""),
    )
    release.verify_smoke(
        binary=binary, target="darwin-arm64", expected_sha256=sha, expected_version=VERSION, github_output=gh_out
    )
    assert gh_out.read_text().strip() == f"smoked_sha256={sha}"

    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="cloudflared version 2026.10.3\n", stderr=""),
    )
    with pytest.raises(ValueError, match="output mismatch"):
        release.verify_smoke(binary=binary, target="darwin-arm64", expected_sha256=sha, expected_version=VERSION)


def test_publish_binds_signed_and_smoked_digests_verifies_payload_and_reads_back_public_bytes(monkeypatch, tmp_path):
    _wire_prepare_stubs(monkeypatch, tmp_path)

    signed_arm64 = fake_binary_bytes("darwin-arm64", signed=True)
    signed_x64 = fake_binary_bytes("darwin-x64", signed=True)
    signed_win = fake_binary_bytes("win32-x64", signed=True)
    arm64_sha = hashlib.sha256(signed_arm64).hexdigest()
    x64_sha = hashlib.sha256(signed_x64).hexdigest()
    win_sha = hashlib.sha256(signed_win).hexdigest()

    macos_dir = tmp_path / "signed-macos"
    macos_dir.mkdir()
    (macos_dir / "cloudflared-darwin-arm64").write_bytes(signed_arm64)
    (macos_dir / "cloudflared-darwin-x64").write_bytes(signed_x64)
    (macos_dir / release.MACOS_RECEIPT_NAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {
                    "darwin-arm64": {
                        "target": "darwin-arm64",
                        "binary": "cloudflared-darwin-arm64",
                        "unsigned_sha256": hashlib.sha256(fake_binary_bytes("darwin-arm64")).hexdigest(),
                        "signed_sha256": arm64_sha,
                        "signed_bytes": len(signed_arm64),
                        "identifier": release.MACOS_IDENTIFIER,
                        "team_id": macos_sign.TEAM_ID,
                        "cdhash": "d" * 40,
                        "notary_submission_id": "sub-arm64",
                        "notary_status": "Accepted",
                    },
                    "darwin-x64": {
                        "target": "darwin-x64",
                        "binary": "cloudflared-darwin-x64",
                        "unsigned_sha256": hashlib.sha256(fake_binary_bytes("darwin-x64")).hexdigest(),
                        "signed_sha256": x64_sha,
                        "signed_bytes": len(signed_x64),
                        "identifier": release.MACOS_IDENTIFIER,
                        "team_id": macos_sign.TEAM_ID,
                        "cdhash": "e" * 40,
                        "notary_submission_id": "sub-x64",
                        "notary_status": "Accepted",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    win_dir = tmp_path / "signed-windows"
    win_dir.mkdir()
    (win_dir / "cloudflared-win32-x64.exe").write_bytes(signed_win)

    confirmation = f"publish {TAG} {SOURCE} {RUN}/1"

    # Mismatched signed vs smoked digest is refused immediately.
    with pytest.raises(ValueError, match="signed/smoked SHA-256 mismatch"):
        release.publish(
            tag=TAG,
            source=SOURCE,
            run_id=RUN,
            attempt=1,
            confirmation=confirmation,
            output=tmp_path / "bad-out",
            macos_signed_dir=macos_dir,
            windows_signed_dir=win_dir,
            darwin_arm64_signed_sha256=arm64_sha,
            darwin_x64_signed_sha256=x64_sha,
            win32_x64_signed_sha256=win_sha,
            darwin_arm64_smoked_sha256="0" * 64,
            darwin_x64_smoked_sha256=x64_sha,
            win32_x64_smoked_sha256=win_sha,
        )

    # Full happy path with fake GitHub release API & unauthenticated public download.
    state: dict = {"tag_created": False, "release": None, "assets": {}}

    def fake_api(path: str, payload=None, *, optional: bool = False):
        if path == "releases/latest":
            return {"id": BEFORE_LATEST["id"], "tag_name": BEFORE_LATEST["tag_name"], "draft": False, "prerelease": False}
        if path.startswith("git/matching-refs/tags/"):
            return [{"ref": f"refs/tags/{TAG}"}] if state["tag_created"] else []
        if path == "git/refs":
            assert payload == {"ref": f"refs/tags/{TAG}", "sha": SOURCE}
            state["tag_created"] = True
            return payload
        if path == "releases" and payload is not None:
            assert payload["draft"] is True and payload["prerelease"] is False and payload["make_latest"] == "false"
            assert "A smaller connector of our own, built from the same source." in payload["body"]
            state["release"] = {**payload, "id": 777, "immutable": True}
            return state["release"]
        if path == f"releases/tags/{TAG}":
            rel = state["release"]
            return rel if rel and not rel["draft"] else None
        if path.startswith("releases?"):
            return [state["release"]] if state["release"] else []
        if path.startswith("releases/777/assets?"):
            return [
                {
                    "id": idx,
                    "name": name,
                    "size": len(blob),
                    "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
                    "browser_download_url": f"https://github.com/{release.REPO}/releases/download/{TAG}/{name}",
                    "state": "uploaded",
                }
                for idx, (name, blob) in enumerate(sorted(state["assets"].items()), start=1)
            ]
        raise AssertionError(f"unexpected api: {path}")

    def fake_subproc(cmd, **kw):
        if cmd[:3] == ["gh", "release", "upload"]:
            assert "--clobber" not in cmd
            path = Path(cmd[-1])
            state["assets"][path.name] = path.read_bytes()
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"] and "--method" in cmd and "PATCH" in cmd:
            patch = json.loads(kw["input"])
            assert patch == {"draft": False, "prerelease": False, "make_latest": "false"}
            state["release"].update(patch)
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        raise AssertionError(cmd)

    def fake_public_download(url: str, destination: Path, size: int):
        name = url.rsplit("/", 1)[1]
        blob = state["assets"][name]
        assert len(blob) == size
        destination.write_bytes(blob)

    monkeypatch.setattr(release, "api", fake_api)
    monkeypatch.setattr(release.subprocess, "run", fake_subproc)
    monkeypatch.setattr(release, "public_download", fake_public_download)

    out_dir = tmp_path / "published" / "assets"
    receipt = release.publish(
        tag=TAG,
        source=SOURCE,
        run_id=RUN,
        attempt=1,
        confirmation=confirmation,
        output=out_dir,
        macos_signed_dir=macos_dir,
        windows_signed_dir=win_dir,
        darwin_arm64_signed_sha256=arm64_sha,
        darwin_x64_signed_sha256=x64_sha,
        win32_x64_signed_sha256=win_sha,
        darwin_arm64_smoked_sha256=arm64_sha,
        darwin_x64_smoked_sha256=x64_sha,
        win32_x64_smoked_sha256=win_sha,
    )
    assert receipt["latest_before"] == BEFORE_LATEST == receipt["latest_after"]
    assert receipt["manifest_proposal"]["release_state"] == "published"
    assert receipt["manifest_proposal"]["release_tag"] == TAG
    assert receipt["manifest_proposal"]["cloudflared_version"] == VERSION
    assert set(receipt["assets"]) == {
        "cloudflared-linux-arm64",
        "cloudflared-linux-arm64.sha256",
        "cloudflared-linux-x64",
        "cloudflared-linux-x64.sha256",
        "cloudflared-darwin-arm64",
        "cloudflared-darwin-arm64.sha256",
        "cloudflared-darwin-x64",
        "cloudflared-darwin-x64.sha256",
        "cloudflared-win32-x64.exe",
        "cloudflared-win32-x64.exe.sha256",
        "connector-notices.txt",
        "connector-notices.txt.sha256",
        "connector-release.json",
    }
    for target in release.TARGETS:
        entry = receipt["manifest_proposal"]["archives"][target]
        assert entry["format"] == "binary"
        assert entry["sha256"] == entry["binary_sha256"]
        assert entry["bin_path"] == release.BIN_PATHS[target]


def test_publish_rejects_windows_payload_tampering(monkeypatch, tmp_path):
    _wire_prepare_stubs(monkeypatch, tmp_path)
    signed_arm64 = fake_binary_bytes("darwin-arm64", signed=True)
    signed_x64 = fake_binary_bytes("darwin-x64", signed=True)
    tampered_win = signed_pe(unsigned_pe(x64=True) + b"DIFFERENT-PAYLOAD!!")
    arm64_sha = hashlib.sha256(signed_arm64).hexdigest()
    x64_sha = hashlib.sha256(signed_x64).hexdigest()
    win_sha = hashlib.sha256(tampered_win).hexdigest()

    macos_dir = tmp_path / "m"
    macos_dir.mkdir()
    (macos_dir / "cloudflared-darwin-arm64").write_bytes(signed_arm64)
    (macos_dir / "cloudflared-darwin-x64").write_bytes(signed_x64)
    (macos_dir / release.MACOS_RECEIPT_NAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {
                    "darwin-arm64": {
                        "target": "darwin-arm64",
                        "binary": "cloudflared-darwin-arm64",
                        "unsigned_sha256": hashlib.sha256(fake_binary_bytes("darwin-arm64")).hexdigest(),
                        "signed_sha256": arm64_sha,
                        "signed_bytes": len(signed_arm64),
                        "identifier": release.MACOS_IDENTIFIER,
                        "team_id": macos_sign.TEAM_ID,
                        "cdhash": "d" * 40,
                        "notary_submission_id": "sub-1",
                        "notary_status": "Accepted",
                    },
                    "darwin-x64": {
                        "target": "darwin-x64",
                        "binary": "cloudflared-darwin-x64",
                        "unsigned_sha256": hashlib.sha256(fake_binary_bytes("darwin-x64")).hexdigest(),
                        "signed_sha256": x64_sha,
                        "signed_bytes": len(signed_x64),
                        "identifier": release.MACOS_IDENTIFIER,
                        "team_id": macos_sign.TEAM_ID,
                        "cdhash": "e" * 40,
                        "notary_submission_id": "sub-2",
                        "notary_status": "Accepted",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    win_dir = tmp_path / "w"
    win_dir.mkdir()
    (win_dir / "cloudflared-win32-x64.exe").write_bytes(tampered_win)

    with pytest.raises(ValueError, match="payload verification failed"):
        release.publish(
            tag=TAG,
            source=SOURCE,
            run_id=RUN,
            attempt=1,
            confirmation=f"publish {TAG} {SOURCE} {RUN}/1",
            output=tmp_path / "out",
            macos_signed_dir=macos_dir,
            windows_signed_dir=win_dir,
            darwin_arm64_signed_sha256=arm64_sha,
            darwin_x64_signed_sha256=x64_sha,
            win32_x64_signed_sha256=win_sha,
            darwin_arm64_smoked_sha256=arm64_sha,
            darwin_x64_smoked_sha256=x64_sha,
            win32_x64_smoked_sha256=win_sha,
        )


def test_macos_binary_signing_uses_seven_secrets_checks_cdhash_and_never_staples_or_executes(monkeypatch, tmp_path):
    creds = {
        "APPLE_CERTIFICATE": "Y2VydA==",
        "APPLE_CERTIFICATE_PASSWORD": "pw",
        "APPLE_SIGNING_IDENTITY": f"Developer ID Application: Test ({macos_sign.TEAM_ID})",
        "APPLE_TEAM_ID": macos_sign.TEAM_ID,
        "APPLE_API_KEY": "ABC1234567",
        "APPLE_API_ISSUER": "12345678-1234-1234-1234-1234567890ab",
        "APPLE_API_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n",
    }
    assert "APPLE_PROVISIONING_PROFILE" not in macos_sign.APPLE_BINARY_SECRETS
    macos_sign.validate_binary_credentials(creds)
    bad = dict(creds)
    bad["APPLE_TEAM_ID"] = "WRONGTEAM1"
    with pytest.raises(macos_sign.SigningError, match="Team"):
        macos_sign.validate_binary_credentials(bad)

    inp = tmp_path / "cloudflared-darwin-arm64"
    inp.write_bytes(fake_binary_bytes("darwin-arm64"))
    out = tmp_path / "out" / "cloudflared-darwin-arm64"
    cdhash = "f" * 40
    commands: list[list[str]] = []

    def fake_codesign(cmd, *, label):
        commands.append(cmd)
        assert "--identifier" in cmd and macos_sign.CONNECTOR_IDENTIFIER in cmd
        Path(cmd[-1]).write_bytes(Path(cmd[-1]).read_bytes() + b"-signed")

    monkeypatch.setattr(macos_sign.macos_signing, "codesign", fake_codesign)
    monkeypatch.setattr(macos_sign.macos_signing, "verify_code", lambda path, *, identifier: None)
    monkeypatch.setattr(macos_sign.macos_signing, "signature_details", lambda _path: {"CDHash": cdhash})
    monkeypatch.setattr(
        macos_sign.macos_signing,
        "run",
        lambda cmd, **_kw: commands.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    def fake_notarytool(args, *, label):
        commands.append(["notarytool", *args])
        if args[0] == "submit":
            return {"id": "sub-123"}
        assert args[0] == "wait"
        return {"status": "Accepted"}

    monkeypatch.setattr(macos_sign.macos_signing, "notarytool", fake_notarytool)
    monkeypatch.setattr(
        macos_sign.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {"status": "Accepted", "issues": None, "ticketContents": [{"cdhash": cdhash, "arch": "arm64"}]}
            ),
            stderr="",
        ),
    )

    receipt = macos_sign.sign_and_notarize(
        inp,
        target="darwin-arm64",
        expected_sha256=hashlib.sha256(inp.read_bytes()).hexdigest(),
        output_path=out,
        identity=creds["APPLE_SIGNING_IDENTITY"],
        keychain="/tmp/kc",
        key_path="/tmp/key.p8",
        key_id=creds["APPLE_API_KEY"],
        issuer=creds["APPLE_API_ISSUER"],
    )
    assert receipt["cdhash"] == cdhash and receipt["notary_status"] == "Accepted"
    assert out.is_file() and not any("stapler" in " ".join(c) for c in commands)
    assert not any(c[0] == str(inp) or c[0] == str(out) for c in commands)

    # Reject mismatched CDHash in ticketContents.
    monkeypatch.setattr(
        macos_sign.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {"status": "Accepted", "issues": None, "ticketContents": [{"cdhash": "0" * 40, "arch": "arm64"}]}
            ),
            stderr="",
        ),
    )
    with pytest.raises(macos_sign.SigningError, match="CDHash"):
        macos_sign.sign_and_notarize(
            inp,
            target="darwin-arm64",
            expected_sha256=hashlib.sha256(inp.read_bytes()).hexdigest(),
            output_path=tmp_path / "out2" / "cloudflared-darwin-arm64",
            identity=creds["APPLE_SIGNING_IDENTITY"],
            keychain="/tmp/kc",
            key_path="/tmp/key.p8",
            key_id=creds["APPLE_API_KEY"],
            issuer=creds["APPLE_API_ISSUER"],
        )


def _load_yaml(relpath: str) -> dict:
    return yaml.safe_load((ROOT / relpath).read_text(encoding="utf-8"))


def _secret_refs(node: object) -> set[str]:
    return set(re.findall(r"\bsecrets\.([A-Za-z0-9_]+)\b", json.dumps(node)))


def test_connector_build_workflow_is_secret_free_hosted_and_pinned():
    wf = _load_yaml(".github/workflows/connector-build.yml")
    raw = (ROOT / ".github/workflows/connector-build.yml").read_text(encoding="utf-8")
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch", "push", "pull_request"}
    assert triggers["workflow_dispatch"] is None  # No manual branch/ref injection input.
    assert wf["permissions"] == {"contents": "read"}
    assert "secrets" not in raw.lower()
    assert "environment:" not in raw
    assert wf["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "github.event.pull_request.number" in wf["concurrency"]["group"]

    job = wf["jobs"]["build-test"]
    matrix_rows = job["strategy"]["matrix"]["include"]
    assert {(row["target"], row["os"]) for row in matrix_rows} == {
        ("linux-arm64", "ubuntu-24.04-arm"),
        ("linux-x64", "ubuntu-24.04"),
        ("darwin-arm64", "macos-26"),
        ("darwin-x64", "macos-26-intel"),
        ("win32-x64", "windows-latest"),
    }
    for step in job["steps"]:
        uses = step.get("uses", "")
        if uses:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), uses
        if uses.startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False
        if "run" in step:
            command = re.sub(r"\$\{\{.*?\}\}", "fixture", step["run"])
            res = subprocess.run(["bash", "-n"], input=command, text=True, capture_output=True)
            assert res.returncode == 0, (step.get("name"), res.stderr)


def test_connector_release_workflow_enforces_release_security_boundaries():
    raw = (ROOT / ".github/workflows/connector-release.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on", wf.get(True))

    # workflow_dispatch only; no PR or push trigger; no --allow-ancestor; no mirror dispatch/actions:write.
    assert set(triggers) == {"workflow_dispatch"}
    assert triggers["workflow_dispatch"]["inputs"]["publish"]["default"] is False
    assert "--allow-ancestor" not in raw
    assert "release-mirror.yml" not in raw
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["cancel-in-progress"] is False

    jobs = wf["jobs"]
    assert set(jobs) == {
        "prepare",
        "sign-macos",
        "sign-windows",
        "smoke-signed-darwin-arm64",
        "smoke-signed-darwin-x64",
        "smoke-signed-win32-x64",
        "publish",
    }

    # Every job is master-only workflow_dispatch in avibe-bot/avibe, never writes actions, pins every Action SHA and checkout.
    for job_id, job in jobs.items():
        cond = str(job.get("if", ""))
        assert "github.event_name == 'workflow_dispatch'" in cond, job_id
        assert "github.ref == 'refs/heads/master'" in cond, job_id
        assert "github.repository == 'avibe-bot/avibe'" in cond, job_id
        assert job.get("permissions", {}).get("actions") != "write", job_id
        if job_id != "prepare":
            assert "inputs.publish == true" in cond, job_id
        for step in job["steps"]:
            uses = step.get("uses", "")
            if uses and not uses.startswith("./"):
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), (job_id, uses)
            if uses.startswith("actions/checkout@"):
                assert step["with"]["ref"] == "${{ github.sha }}", (job_id, step)
                assert step["with"]["persist-credentials"] is False, (job_id, step)
            if "run" in step and step.get("shell") == "bash":
                command = re.sub(r"\$\{\{.*?\}\}", "fixture", step["run"])
                res = subprocess.run(["bash", "-n"], input=command, text=True, capture_output=True)
                assert res.returncode == 0, (job_id, step.get("name"), res.stderr)

    # Prepare and all three unprivileged smoke jobs have zero secrets and no environment.
    for unprivileged in ("prepare", "smoke-signed-darwin-arm64", "smoke-signed-darwin-x64", "smoke-signed-win32-x64"):
        assert "environment" not in jobs[unprivileged], unprivileged
        assert _secret_refs(jobs[unprivileged]) == set(), unprivileged
        assert jobs[unprivileged]["permissions"] == {"contents": "read", "actions": "read"}, unprivileged

    # Mac signer: existing desktop-updater, ONLY the 7 Apple secrets, no Tauri/profile secrets, never executes binary.
    mac = jobs["sign-macos"]
    assert mac["environment"] == "desktop-updater"
    assert mac["runs-on"] == "macos-26"
    assert mac["permissions"] == {"contents": "read", "actions": "read"}
    assert _secret_refs(mac) == set(macos_sign.APPLE_BINARY_SECRETS)
    assert "TAURI_" not in json.dumps(mac) and "APPLE_PROVISIONING_PROFILE" not in json.dumps(mac)
    assert "verify-smoke" not in json.dumps(mac) and "--version" not in json.dumps(mac)

    # Windows signer: existing windows-signing, calls shared ./.github/actions/certum-sign, never executes binary.
    win = jobs["sign-windows"]
    assert win["environment"] == "windows-signing"
    assert win["runs-on"] == "windows-latest"
    assert win["permissions"] == {"contents": "read", "actions": "read"}
    assert _secret_refs(win) == {"CERTUM_USERNAME", "CERTUM_TOTP_SEED"}
    assert any(s.get("uses") == "./.github/actions/certum-sign" for s in win["steps"])
    assert "verify-smoke" not in json.dumps(win) and "--version" not in json.dumps(win)

    # publish uses connector-release, needs BOTH signing jobs and EVERY smoke job, and has no always()/cancelled()/failure() bypass.
    pub = jobs["publish"]
    assert pub["environment"] == "connector-release"
    assert pub["permissions"] == {"contents": "write", "actions": "read"}
    assert _secret_refs(pub) == set()
    assert set(pub["needs"]) == {
        "prepare",
        "sign-macos",
        "sign-windows",
        "smoke-signed-darwin-arm64",
        "smoke-signed-darwin-x64",
        "smoke-signed-win32-x64",
    }
    assert not re.search(r"\b(always|cancelled|failure)\s*\(", str(pub.get("if", "")))
    # Publish downloads signed artifacts by exact artifact-ids and compares signed + smoked SHA-256s.
    downloads = [s["with"] for s in pub["steps"] if s.get("uses", "").startswith("actions/download-artifact@")]
    assert len(downloads) == 2
    assert {d["artifact-ids"] for d in downloads} == {
        "${{ needs.sign-macos.outputs.artifact_id || 'missing-id' }}",
        "${{ needs.sign-windows.outputs.artifact_id || 'missing-id' }}",
    }
    pub_step = next(s for s in pub["steps"] if "scripts/connector_release.py publish" in s.get("run", ""))
    assert pub_step["env"]["DARWIN_ARM64_SIGNED_SHA256"] == "${{ needs.sign-macos.outputs.darwin_arm64_sha256 }}"
    assert pub_step["env"]["DARWIN_X64_SIGNED_SHA256"] == "${{ needs.sign-macos.outputs.darwin_x64_sha256 }}"
    assert pub_step["env"]["WIN32_X64_SIGNED_SHA256"] == "${{ needs.sign-windows.outputs.win32_x64_sha256 }}"
    assert pub_step["env"]["DARWIN_ARM64_SMOKED_SHA256"] == "${{ needs.smoke-signed-darwin-arm64.outputs.smoked_sha256 }}"
    assert pub_step["env"]["DARWIN_X64_SMOKED_SHA256"] == "${{ needs.smoke-signed-darwin-x64.outputs.smoked_sha256 }}"
    assert pub_step["env"]["WIN32_X64_SMOKED_SHA256"] == "${{ needs.smoke-signed-win32-x64.outputs.smoked_sha256 }}"


def test_shared_certum_action_has_no_shell_interpolated_inputs_and_is_restricted_to_connector_release():
    action_path = ROOT / ".github/actions/certum-sign/action.yml"
    action = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    assert action["runs"]["using"] == "composite"
    steps = action["runs"]["steps"]
    assert len(steps) == 3
    for step in steps:
        assert step["shell"] == "pwsh"
        assert "${{ inputs." not in step["run"], f"Shell-interpolated input in {step.get('name')}"
        assert "Invoke-Expression" not in step["run"] and "iex " not in step["run"].lower()
    # Secrets reach only the sign step; token reaches only download; verify has neither.
    assert set(steps[0].get("env", {})) == {"GITHUB_TOKEN"}
    assert {"CERTUM_EMAIL", "CERTUM_OTP"} <= set(steps[1].get("env", {}))
    assert not ({"CERTUM_EMAIL", "CERTUM_OTP", "GITHUB_TOKEN"} & set(steps[2].get("env", {})))

    # Only connector-release.yml (sign-windows on master with windows-signing) may call ./.github/actions/certum-sign.
    callers = []
    for wf_path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        for job_id, job in (wf.get("jobs") or {}).items():
            if any(s.get("uses") == "./.github/actions/certum-sign" for s in job.get("steps") or []):
                callers.append((wf_path.name, job_id, job.get("environment"), job.get("if", "")))
    assert len(callers) == 1
    wf_name, job_id, env_name, cond = callers[0]
    assert (wf_name, job_id, env_name) == ("connector-release.yml", "sign-windows", "windows-signing")
    assert "github.ref == 'refs/heads/master'" in cond

    # If PowerShell is present, also run the same AST command allowlist as test_release_verification.py.
    pwsh = shutil.which("pwsh")
    if pwsh:
        scripts = [step["run"] for step in steps]
        parser = r"""
        $errors = $null
        $ast = [System.Management.Automation.Language.Parser]::ParseInput([Console]::In.ReadToEnd(), [ref]$null, [ref]$errors)
        if ($errors.Count) { throw $errors[0].Message }
        foreach ($call in $ast.FindAll({ param($node) $node -is [System.Management.Automation.Language.CommandAst] }, $true)) {
            $name = $call.GetCommandName()
            if (!$name) { throw 'dynamic call inside shared Certum action' }
            if ($name -eq 'python') { $name = "$name $($call.CommandElements[1].Value) $($call.CommandElements[2].Value)" }
            $name
        }
        """
        observed = subprocess.check_output(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", parser],
            input="\n".join(scripts),
            text=True,
            timeout=30,
        )
        allowed = {
            "python scripts/certum_signing.py download",
            "python scripts/certum_signing.py sign-binary",
            "Split-Path",
            "Get-ChildItem",
            "./scripts/verify-certum.ps1",
            "Get-FileHash",
        }
        assert set(observed.splitlines()) == allowed


def test_connector_scripts_support_isolated_python_mode():
    for script in ("scripts/connector_release.py", "scripts/connector_macos_signing.py", "scripts/certum_signing.py"):
        res = subprocess.run(
            [sys.executable, "-I", str(ROOT / script), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, (script, res.stderr)
