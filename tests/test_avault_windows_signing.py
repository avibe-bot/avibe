"""A valid desktop pair alone proves neither release provenance nor the second PE target.

Drive the avault gate through the raw archive and across the one signer subprocess
boundary. A stale job, a mislabeled ARM64 file or partial output must never be admitted.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import subprocess

import pytest

from scripts import avault_windows_signing as gate
from scripts import certum_signing as certum
from scripts import release_workflow_artifacts as actions
from tests.test_certum_signing import child_boundary, inner_zip, signed_pe, unsigned_pe


def sha(data):
    return hashlib.sha256(data).hexdigest()


def images():
    x64 = unsigned_pe(x64=True)
    arm = bytearray(x64)
    struct.pack_into("<H", arm, 0x84, 0xAA64)
    return {"x64": x64, "arm64": bytes(arm) + b"overlay"}


def environment(batch="helper"):
    files = images()
    archive = inner_zip([(f"{batch}-{arch}.exe", data) for arch, data in files.items()], streamed=True)
    return {
        "GITHUB_REPOSITORY": "avibe-bot/avibe", "GITHUB_REF": "refs/heads/master", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": "avibe-bot/avibe/.github/workflows/avault-windows-signing.yml@refs/heads/master",
        "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
        "RELEASE_ID": "321", "RELEASE_SHA": "b" * 40, "ARTIFACT_ID": "77", "RELEASE_TAG": "v1.2.3", "BATCH": batch,
        "ARCHIVE_SHA256": sha(archive), "X64_SHA256": sha(files["x64"]), "ARM64_SHA256": sha(files["arm64"]),
    }, archive


@pytest.mark.parametrize("field, value", [
    ("GITHUB_REPOSITORY", "other/avibe"), ("GITHUB_REF", "refs/tags/master"), ("GITHUB_RUN_ATTEMPT", "2"),
    ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_WORKFLOW_REF", "other"), ("ARTIFACT_ID", "17/zip"),
    ("BATCH", "desktop"), ("RELEASE_SHA", "b" * 7), ("RELEASE_TAG", "v1.2.3\n"), ("X64_SHA256", "*" * 64),
])
def test_manual_dispatch_is_closed(field, value):
    env, _ = environment()
    with pytest.raises(certum.SigningError):
        gate.identity({**env, field: value})


def api(monkeypatch, request, size):
    batch = request["batch"]
    start, end = "2026-01-01T01:00:00Z", "2026-01-01T01:12:00Z"
    run = {
        "id": 321, "run_attempt": 1, "head_sha": "b" * 40, "path": ".github/workflows/release.yml",
        "repository": {"full_name": "avibe-bot/avault"}, "head_repository": {"full_name": "avibe-bot/avault"},
        "event": "push", "head_branch": "v1.2.3", "display_title": "Release refs/tags/v1.2.3", "pull_requests": [],
        "status": "in_progress", "conclusion": None, "run_started_at": start,
    }
    job = {
        "run_attempt": 1, "run_id": 321, "name": f"Prepare Windows {batch}", "status": "completed",
        "conclusion": "success", "started_at": start, "completed_at": end,
    }
    artifact = {
        "id": 77, "name": f"unsigned-windows-{batch}", "expired": False, "size_in_bytes": size,
        "workflow_run": {"id": 321, "head_sha": "b" * 40, "head_branch": "v1.2.3"},
        "digest": "sha256:" + request["producer"]["archive_sha256"], "created_at": start, "updated_at": end,
    }
    tag = {"sha": "b" * 40, "type": "commit"}
    base = {"sha": "b" * 40}
    responses = {
        "actions/runs/321": run,
        "git/ref/tags/v1.2.3": {"object": {"type": "tag", "sha": "c" * 40}},
        "git/tags/" + "c" * 40: {"object": tag},
        "compare/" + "b" * 40 + "...master": {"merge_base_commit": base},
        "actions/runs/321/attempts/1/jobs": {"jobs": [job]}, "actions/runs/321/artifacts": {"artifacts": [artifact]},
    }

    def get(repo, path):
        assert repo == "avibe-bot/avault"
        return responses[path.split("?")[0]]

    monkeypatch.setattr(actions, "gh_json", get)
    return {"run": run, "job": job, "artifact": artifact, "tag": tag, "master": base}


@pytest.mark.parametrize("obj,field,bad", [
    ("run", "event", "pull_request"), ("run", "head_repository", {"full_name": "other/avault"}),
    ("run", "run_attempt", 2), ("run", "path", ".github/workflows/other.yml"), ("run", "id", 99),
    ("run", "display_title", "Release refs/heads/v1.2.3"), ("run", "head_sha", "d" * 40),
    ("run", "status", "completed"), ("tag", "sha", "e" * 40), ("master", "sha", "e" * 40),
    ("job", "conclusion", "failure"), ("job", "name", "Prepare Windows cli"), ("job", "run_attempt", 2),
    ("artifact", "id", 8), ("artifact", "expired", True), ("artifact", "digest", "sha256:" + "a" * 64),
    ("artifact", "created_at", "2025-12-01T01:00:00Z"), ("artifact", "size_in_bytes", 2**31),
])
def test_checks_exact_tag_job_and_immutable_archive(monkeypatch, obj, field, bad):
    env, raw = environment()
    request = gate.identity(env)
    metadata = api(monkeypatch, request, len(raw))
    gate.check_producer(request)
    metadata[obj][field] = bad
    with pytest.raises((certum.SigningError, actions.ArtifactError)):
        gate.check_producer(request)


def download(monkeypatch, tmp_path, env, raw):
    request = gate.identity(env)
    api(monkeypatch, request, len(raw))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))

    def fetch(command, **kw):
        assert command == ["gh", "api", "repos/avibe-bot/avault/actions/artifacts/77/zip"]
        kw["stdout"].write(raw)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fetch)
    gate.admit(request, tmp_path)
    return request


@pytest.mark.parametrize("case, reason", [
    ("replaced", "Archive digest"), ("hash", "File digest"), ("swap", "AMD64"), ("x64-twice", "ARM64"),
    ("signed", "Already signed"), ("gap", "Non-contiguous"), ("path", "canonical"), ("extra", "two entries"),
])
def test_no_inputs_staged_on_invalid_archive(monkeypatch, tmp_path, case, reason):
    env, raw = environment()
    files = images()
    if case == "swap":
        files["x64"], files["arm64"] = files["arm64"], files["x64"]
    if case == "x64-twice":
        files["arm64"] = files["x64"] + b"other"
    if case == "signed":
        files["arm64"] = signed_pe(files["arm64"])
    if case == "gap":
        arm = bytearray(files["arm64"])
        struct.pack_into("<I", arm, 0x80 + 24 + 240 + 20, 513)
        files["arm64"] = bytes(arm)
    entries = [(f"helper-{arch}.exe", data) for arch, data in files.items()]
    if case == "extra":
        entries.append(("other.exe", b"other"))
    if case == "path":
        entries[0] = ("../helper-x64.exe", files["x64"])
    raw = inner_zip(entries, streamed=True)
    env.update(ARCHIVE_SHA256=sha(raw), X64_SHA256=sha(files["x64"]), ARM64_SHA256=sha(files["arm64"]))
    if case == "replaced":
        raw += b"tampered"
    if case == "hash":
        env["ARM64_SHA256"] = "9" * 64
    with pytest.raises(certum.SigningError, match=reason):
        download(monkeypatch, tmp_path, env, raw)
    assert not list(tmp_path.rglob("*.exe"))


@pytest.mark.parametrize("batch, outcome", [("helper", "ok"), ("cli", "ok"), ("cli", "timeout"), ("cli", "changed")])
def test_one_call_and_receipt_only_for_a_complete_unchanged_pair(monkeypatch, tmp_path, batch, outcome):
    env, raw = environment(batch)
    request = download(monkeypatch, tmp_path, env, raw)
    signer = tmp_path / "signer" / "ssign.exe"
    signer.parent.mkdir()
    signer.write_bytes(b"inert")
    monkeypatch.setenv("CERTUM_EMAIL", "test@example.invalid")
    monkeypatch.setenv("CERTUM_OTP", "otpauth://fixture")
    calls = []

    def fake(command, kw):
        calls.append(1)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 300)
        for arch, path in zip(("x64", "arm64"), command[5:], strict=True):
            source = Path(path)
            assert source.name == f"{batch}-{arch}.exe" and source.parent != tmp_path / "inputs"
            assert source.read_bytes() == images()[arch]
            (Path(command[2]) / source.name).write_bytes(signed_pe(source.read_bytes()))
        return subprocess.CompletedProcess(command, 0)

    child_boundary(monkeypatch, signer, fake)
    signed = tmp_path / "signed"
    receipt = signed / "receipt.json"
    if outcome == "timeout":
        with pytest.raises(certum.SigningError, match="unknown"):
            gate.sign(request, tmp_path)
        assert calls == [1] and not any(signed.iterdir())
        return
    gate.sign(request, tmp_path)
    assert calls == [1]
    if outcome == "changed":
        path = signed / "cli-arm64.exe"
        changed = bytearray(path.read_bytes())
        changed[0x300] ^= 1
        path.write_bytes(changed)
        with pytest.raises(certum.SigningError, match="payload bytes"):
            gate.receipt(request, tmp_path)
        assert not receipt.exists()
        return
    gate.receipt(request, tmp_path)
    result = json.loads(receipt.read_text())
    outputs = result.pop("outputs")
    assert result == request
    for arch, data in images().items():
        # Known PE32+ fixture offsets: only checksum and security directory are skipped.
        expected = sha(data[:216] + data[220:296] + data[304:] + bytes(-len(data) % 8))
        assert outputs[arch] == {"sha256": sha(signed_pe(data)), "pe_before": expected, "pe_after": expected}
    with pytest.raises(certum.SigningError, match="exactly"):
        gate.receipt(request, tmp_path)
