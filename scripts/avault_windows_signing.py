"""Admit a single avault release batch. Never run anything supplied by the producer."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import certum_signing as certum
    import release_workflow_artifacts as actions
else:
    from scripts import certum_signing as certum
    from scripts import release_workflow_artifacts as actions


PRODUCER = "avibe-bot/avault"
SIGNER = "avibe-bot/avibe"
RELEASE = ".github/workflows/release.yml"
WORKFLOW = ".github/workflows/avault-windows-signing.yml"
ARCHES = ("x64", "arm64")


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise certum.SigningError(reason)


def identity(env: dict[str, str]) -> dict[str, Any]:
    """Only canonical IDs, hashes and the two fixed batches can enter URLs, filenames or summaries."""
    require(env["GITHUB_REPOSITORY"] == SIGNER and env["GITHUB_REF"] == "refs/heads/master"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_RUN_ATTEMPT"] == "1"
            and env["GITHUB_WORKFLOW_REF"] == f"{SIGNER}/{WORKFLOW}@refs/heads/master", "Unexpected signing run")
    for key in ("RELEASE_ID", "ARTIFACT_ID", "GITHUB_RUN_ID"):
        require(bool(re.fullmatch(r"[1-9][0-9]{0,18}", env[key])), "Invalid run or artifact ID")
    for key in ("RELEASE_SHA", "GITHUB_SHA"):
        require(bool(re.fullmatch("[0-9a-f]{40}", env[key])), "Invalid source revision")
    for key in ("ARCHIVE_SHA256", "X64_SHA256", "ARM64_SHA256"):
        require(bool(re.fullmatch("[0-9a-f]{64}", env[key])), "Invalid SHA-256")
    require(env["X64_SHA256"] != env["ARM64_SHA256"], "Duplicate payload")
    require(env["BATCH"] in ("helper", "cli") and bool(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", env["RELEASE_TAG"])),
            "Invalid release tag or batch")
    return {
        "version": 1, "batch": env["BATCH"], "tag": env["RELEASE_TAG"],
        "producer": {"repository": PRODUCER, "run": int(env["RELEASE_ID"]), "sha": env["RELEASE_SHA"],
                     "artifact": int(env["ARTIFACT_ID"]), "archive_sha256": env["ARCHIVE_SHA256"]},
        "signer": {"repository": SIGNER, "run": int(env["GITHUB_RUN_ID"]), "sha": env["GITHUB_SHA"]},
        "input_sha256": {arch: env[f"{arch.upper()}_SHA256"] for arch in ARCHES},
    }


def check_producer(request: dict[str, Any]) -> None:
    source, batch, tag = request["producer"], request["batch"], request["tag"]
    sha, run_id = source["sha"], str(source["run"])
    run = actions.check_run(PRODUCER, run_id, 1, sha, RELEASE, completed=False)
    # head_branch alone does not distinguish a same-named branch. The tag-only
    # producer renders the full github.ref (not an input) in its run name.
    require(run["repository"]["full_name"] == run["head_repository"]["full_name"] == PRODUCER
            and run["event"] == "push" and run["head_branch"] == tag
            and run["display_title"] == f"Release refs/tags/{tag}" and not run["pull_requests"]
            and run["status"] in ("in_progress", "waiting") and run["conclusion"] is None,
            "Not an active release tag push")
    ref = actions.gh_json(PRODUCER, f"git/ref/tags/{tag}")["object"]
    if ref["type"] == "tag":
        require(bool(re.fullmatch("[0-9a-f]{40}", ref["sha"])), "Invalid annotated tag")
        ref = actions.gh_json(PRODUCER, f"git/tags/{ref['sha']}")["object"]
    require(ref["type"] == "commit" and ref["sha"] == sha, "Tag does not identify the admitted commit")
    compare = actions.gh_json(PRODUCER, f"compare/{sha}...master")
    require(compare["merge_base_commit"]["sha"] == sha, "Source is not on master")
    job = actions.successful_job(PRODUCER, run_id, 1, f"Prepare Windows {batch}", run_started_at=run["run_started_at"])
    require(job is not None, "Missing successful producer")
    artifact = actions.artifact_for_job(PRODUCER, run_id, sha, f"unsigned-windows-{batch}", job)
    require(artifact["id"] == source["artifact"] and artifact["digest"] == "sha256:" + source["archive_sha256"]
            and artifact["workflow_run"]["head_branch"] == tag
            and 0 < artifact["size_in_bytes"] <= certum.MAX_INNER_ARCHIVE, "Wrong producer artifact")


def content_digest(data: bytes, arch: str, *, signed: bool) -> str:
    """PE image digest for these toolchains' contiguous PE32+ layouts, including overlay and padding."""
    require(arch in ARCHES, "Unknown architecture")
    checksum, security, offset, size = certum._pe_security_layout(
        data, require_x64=arch == "x64", require_arm64=arch == "arm64",
    )
    if signed:
        require(offset > 0 and not offset % 8 and size > 8 and offset + size == len(data), "Bad signature extent")
    else:
        require(not offset and not size, "Already signed input")
    end = offset if signed else len(data)
    nt = struct.unpack_from("<I", data, 60)[0]
    sections = struct.unpack_from("<H", data, nt + 6)[0]
    table = nt + 24 + struct.unpack_from("<H", data, nt + 20)[0]
    cursor = struct.unpack_from("<I", data, nt + 24 + 60)[0]
    extents = []
    for header in range(table, table + 40 * sections, 40):
        length, start = struct.unpack_from("<II", data, header + 16)
        if length:
            extents.append((start, length))
    for start, length in sorted(extents):
        require(start == cursor, "Non-contiguous PE sections")
        cursor += length
    require(cursor <= end, "Signature overlaps PE contents")
    view = memoryview(data)
    digest = hashlib.sha256(view[:checksum])
    digest.update(view[checksum + 4:security])
    digest.update(view[security + 8:end])
    digest.update(bytes(-end % 8))
    return digest.hexdigest()


def filenames(batch: str) -> tuple[str, str]:
    return f"{batch}-x64.exe", f"{batch}-arm64.exe"


def admit(request: dict[str, Any], root: Path) -> None:
    check_producer(request)
    producer = request["producer"]
    archive = root / "handoff.zip"
    with archive.open("xb") as output:
        subprocess.run(["gh", "api", f"repos/{PRODUCER}/actions/artifacts/{producer['artifact']}/zip"],
                       check=True, stdout=output, stderr=subprocess.PIPE, timeout=180)
    require(0 < archive.stat().st_size <= certum.MAX_INNER_ARCHIVE, "Invalid archive size")
    raw = archive.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == producer["archive_sha256"], "Archive digest mismatch")
    names = filenames(request["batch"])
    members = certum._inner_zip_members(raw, names=names)
    inputs = root / "inputs"
    inputs.mkdir()
    for arch, name in zip(ARCHES, names, strict=True):
        data = members[name]
        require(hashlib.sha256(data).hexdigest() == request["input_sha256"][arch], "File digest mismatch")
        content_digest(data, arch, signed=False)
    check_producer(request)
    for name in names:
        with (inputs / name).open("xb") as target:
            target.write(members[name])
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write("Verified Windows signing inputs\n\n```json\n" + json.dumps(request, indent=2) + "\n```\n")


def sign(request: dict[str, Any], root: Path) -> None:
    names = filenames(request["batch"])
    inputs = root / "inputs"
    certum._exact_files(inputs, names)
    signer = root / "signer" / certum.SIGNER_BINARY_NAME
    certum._sign_batch(tuple(inputs / n for n in names), signer, root / "signed", "Avault",
                       tuple(request["input_sha256"][arch] for arch in ARCHES), avault_pair=True)


def receipt(request: dict[str, Any], root: Path) -> None:
    names = filenames(request["batch"])
    signed = root / "signed"
    certum._exact_files(signed, names)
    outputs = {}
    for arch, name in zip(ARCHES, names, strict=True):
        original, result = root / "inputs" / name, signed / name
        certum.verify_payload_unchanged(original, result, expected_sha256=request["input_sha256"][arch])
        before = content_digest(original.read_bytes(), arch, signed=False)
        after = content_digest(result.read_bytes(), arch, signed=True)
        require(before == after, "PE content digest mismatch")
        outputs[arch] = {"sha256": certum.sha256(result), "pe_before": before, "pe_after": after}
    with (signed / "receipt.json").open("x", encoding="ascii") as output:
        json.dump({**request, "outputs": outputs}, output, sort_keys=True)


if __name__ == "__main__":
    try:
        action = {"admit": admit, "sign": sign, "receipt": receipt}[sys.argv[1]]
        action(identity(dict(os.environ)), Path(os.environ["RUNNER_TEMP"]))
    except Exception:
        # Never log the provider's output, a download URL or peer data. No automatic retry.
        sys.exit("Windows signing gate failed; do not repeat the signing call")
