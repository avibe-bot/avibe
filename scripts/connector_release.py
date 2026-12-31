#!/usr/bin/env python3
"""Prepare, verify, and publish the five-platform Avibe connector release.

Preparation is read-only and cannot sign or publish. Publication requires a
master workflow_dispatch with an exact confirmation string, verified signed and
unprivileged-smoked artifacts, an unused immutable tag, independent public byte
readback, and never edits the repository consumer manifest.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from typing import Any
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import certum_signing  # noqa: E402
from scripts import release_mirror as mirror  # noqa: E402
from scripts import release_workflow_artifacts as artifacts  # noqa: E402
from scripts.release_asset_download import retry_urlopen  # noqa: E402

# Lazy-loaded so sparse-checkout signing/smoke jobs need only scripts/ (not ios/scripts).
backstop: Any = None


def _backstop() -> Any:
    global backstop
    if backstop is None:
        from scripts import ci_release_backstop as module

        backstop = module
    return backstop

ROOT = Path(__file__).resolve().parents[1]
REPO = "avibe-bot/avibe"
BUILD_WORKFLOW = ".github/workflows/connector-build.yml"
SOURCE_CONFIG_RELPATH = "packaging/connector/source.json"
NOTICES_NAME = "connector-notices.txt"
RECORD_NAME = "connector-release.json"
PREPARE_RECORD_NAME = "connector-prepare.json"
MANIFEST_PROPOSAL_NAME = "connector_runtime_manifest.proposal.json"
MACOS_RECEIPT_NAME = "macos-signing-receipt.json"
MACOS_IDENTIFIER = "bot.avibe.connector"


def _macos_team_id() -> str:
    from scripts import connector_macos_signing

    return connector_macos_signing.TEAM_ID

TARGETS = ("linux-arm64", "linux-x64", "darwin-arm64", "darwin-x64", "win32-x64")
BINARY_NAMES = {
    "linux-arm64": "cloudflared-linux-arm64",
    "linux-x64": "cloudflared-linux-x64",
    "darwin-arm64": "cloudflared-darwin-arm64",
    "darwin-x64": "cloudflared-darwin-x64",
    "win32-x64": "cloudflared-win32-x64.exe",
}
BIN_PATHS = {
    "linux-arm64": "cloudflared",
    "linux-x64": "cloudflared",
    "darwin-arm64": "cloudflared",
    "darwin-x64": "cloudflared",
    "win32-x64": "cloudflared.exe",
}
NOTES = (
    "<!-- avibe:update-notification=none -->\n"
    "<!-- vibe-remote:update-notification=none -->\n\n"
    "A smaller connector of our own, built from the same source.\n"
)
MAX_BINARY = 128 * 1024 * 1024
MAX_NOTICES = 8 * 1024 * 1024
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_GO_VERSION_RE = re.compile(r"[1-9][0-9]*\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?")
_POSITIVE_INT_RE = re.compile(r"[1-9][0-9]*")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_SHA64_RE = re.compile(r"[0-9a-f]{64}")


def artifact_name(target: str, source_sha: str, attempt: int) -> str:
    return f"avibe-connector-{target}-{source_sha}-attempt-{attempt}"


def parse_positive_int(raw: str, label: str) -> int:
    require(isinstance(raw, str) and bool(_POSITIVE_INT_RE.fullmatch(raw)), f"invalid {label}")
    return int(raw)
_KNOWN_METADATA_KEYS = frozenset(
    {
        "schema_version",
        "version",
        "upstream_version",
        "upstream_ref",
        "upstream_tree",
        "target",
        "binary",
        "binary_sha256",
        "binary_bytes",
        "notices",
        "notices_sha256",
        "source_sha",
        "workflow_run_id",
        "workflow_run_attempt",
        "go_version",
        "tests_passed",
    }
)


def require(value: object, message: str) -> None:
    if not value:
        raise ValueError(message)


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _is_plain_file(path: Path, *, max_bytes: int) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= max_bytes


def _is_plain_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return False
    return stat.S_ISDIR(info.st_mode)


def load_source_config(path: Path | None = None) -> dict[str, str]:
    target = path or (ROOT / SOURCE_CONFIG_RELPATH)
    require(_is_plain_file(target, max_bytes=65536), "missing or invalid packaging/connector/source.json")
    data = json.loads(target.read_text(encoding="utf-8"))
    require(isinstance(data, dict), "source.json must be a JSON object")
    required = ("version", "upstream_version", "upstream_ref", "upstream_tree", "go_version")
    require(all(isinstance(data.get(key), str) for key in required), "source.json missing required string fields")
    upstream = data["upstream_version"]
    require(bool(_VERSION_RE.fullmatch(upstream)), "source.json upstream_version is invalid")
    require(
        bool(re.fullmatch(re.escape(upstream) + r"-avibe\.[1-9][0-9]*", data["version"])),
        "source.json version must match <upstream_version>-avibe.<positive-revision>",
    )
    require(bool(_SHA40_RE.fullmatch(data["upstream_ref"])), "source.json upstream_ref must be 40 lowercase hex")
    require(bool(_SHA40_RE.fullmatch(data["upstream_tree"])), "source.json upstream_tree must be 40 lowercase hex")
    require(bool(_GO_VERSION_RE.fullmatch(data["go_version"])), "source.json go_version is invalid")
    return {key: data[key] for key in required}


def validate_tag(tag: str, source_cfg: dict[str, str]) -> tuple[str, str]:
    """Enforce exact 1:1 binding between release tag and source.json version."""
    version = source_cfg["version"]
    upstream = source_cfg["upstream_version"]
    revision = version.rsplit("-avibe.", 1)[1]
    expected_tag = f"connector-runtime-v{upstream}-{revision}"
    require(tag == expected_tag, f"release tag must be {expected_tag} to match source.json version {version}")
    require(bool(mirror._OBJECT_ONLY_TAG_RE.fullmatch(tag)), "release tag is not accepted by release_mirror")
    return version, upstream


def verify_binary_format(path: Path, target: str, *, require_unsigned: bool) -> None:
    """Validate binary format and target architecture without executing the file."""
    require(target in TARGETS, f"unsupported target: {target!r}")
    require(_is_plain_file(path, max_bytes=MAX_BINARY), f"invalid binary file for {target}")
    if target.startswith("linux-"):
        with path.open("rb") as stream:
            header = stream.read(20)
        require(len(header) >= 20 and header[:4] == b"\x7fELF", f"{target}: not an ELF binary")
        require(header[4] == 2 and header[5] == 1 and header[6] == 1, f"{target}: expected ELF64 little-endian")
        e_type, e_machine = struct.unpack_from("<HH", header, 16)
        expected_machine = 62 if target == "linux-x64" else 183
        require(e_type in (2, 3) and e_machine == expected_machine, f"{target}: unexpected ELF type or architecture")
    elif target.startswith("darwin-"):
        with path.open("rb") as stream:
            header = stream.read(16)
        require(len(header) >= 16 and header[:4] == b"\xcf\xfa\xed\xfe", f"{target}: expected thin 64-bit Mach-O")
        cputype, _cpusubtype, filetype = struct.unpack("<III", header[4:16])
        expected_cpu = 0x0100000C if target == "darwin-arm64" else 0x01000007
        require(filetype == 2 and cputype == expected_cpu, f"{target}: unexpected Mach-O type or architecture")
    else:
        try:
            _, _, offset, size = certum_signing._pe_security_layout(path.read_bytes(), require_x64=True)
        except certum_signing.SigningError as exc:
            raise ValueError(f"{target}: {exc}") from exc
        if require_unsigned:
            require(offset == 0 and size == 0, f"{target}: unsigned Windows binary already carries a signature")
        else:
            require(offset > 0 and size > 8, f"{target}: signed Windows binary is missing an Authenticode table")


def verify_artifact_dir(
    directory: Path,
    target: str,
    source_cfg: dict[str, str],
    source_sha: str,
    run_id: str,
    attempt: int,
) -> dict[str, Any]:
    """Validate one producer artifact directory strictly against the invocation contract."""
    require(target in TARGETS, f"unsupported target: {target!r}")
    require(_is_plain_dir(directory), f"missing artifact directory for {target}")
    binary_name = BINARY_NAMES[target]
    sha_name = binary_name + ".sha256"
    expected_names = {binary_name, sha_name, NOTICES_NAME, "metadata.json"}
    actual_entries = list(directory.iterdir())
    require({p.name for p in actual_entries} == expected_names, f"unexpected artifact layout for {target}")

    binary_path = directory / binary_name
    sha_path = directory / sha_name
    notices_path = directory / NOTICES_NAME
    metadata_path = directory / "metadata.json"

    verify_binary_format(binary_path, target, require_unsigned=True)
    require(_is_plain_file(sha_path, max_bytes=1024), f"invalid checksum sidecar for {target}")
    require(_is_plain_file(notices_path, max_bytes=MAX_NOTICES), f"invalid notices file for {target}")
    require(_is_plain_file(metadata_path, max_bytes=65536), f"invalid metadata file for {target}")

    actual_sha = file_hash(binary_path)
    actual_size = binary_path.stat().st_size
    require(
        sha_path.read_text(encoding="ascii") == f"{actual_sha}  {binary_name}\n",
        f"checksum sidecar mismatch for {target}",
    )

    notices_bytes = notices_path.read_bytes()
    expected_header = (
        f"Avibe connector {source_cfg['version']}\n"
        f"Modified by Avibe from cloudflared {source_cfg['upstream_version']}\n"
    ).encode("utf-8")
    require(notices_bytes.startswith(expected_header), f"notices header mismatch for {target}")
    notices_sha = hashlib.sha256(notices_bytes).hexdigest()

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    require(isinstance(metadata, dict), f"metadata.json must be an object for {target}")
    require(set(metadata) == _KNOWN_METADATA_KEYS, f"metadata.json keys mismatch for {target}")
    require(
        metadata.get("schema_version") == 1
        and metadata.get("version") == source_cfg["version"]
        and metadata.get("upstream_version") == source_cfg["upstream_version"]
        and metadata.get("upstream_ref") == source_cfg["upstream_ref"]
        and metadata.get("upstream_tree") == source_cfg["upstream_tree"]
        and metadata.get("target") == target
        and metadata.get("binary") == binary_name
        and metadata.get("binary_sha256") == actual_sha
        and metadata.get("binary_bytes") == actual_size
        and metadata.get("notices") == NOTICES_NAME
        and metadata.get("notices_sha256") == notices_sha
        and metadata.get("source_sha") == source_sha
        and metadata.get("workflow_run_id") == str(run_id)
        and metadata.get("workflow_run_attempt") == attempt
        and metadata.get("go_version") == source_cfg["go_version"]
        and metadata.get("tests_passed") is True,
        f"metadata contract mismatch for {target}",
    )
    return metadata


def api(path: str, payload: object = None, *, optional: bool = False) -> Any:
    command = ["gh", "api", f"repos/{REPO}/{path}"]
    if payload is not None:
        command += ["--method", "POST", "--input", "-"]
    result = subprocess.run(
        command,
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if optional and result.returncode and "HTTP 404" in result.stderr:
        return None
    require(result.returncode == 0, "GitHub request failed (no credential-bearing diagnostics logged)")
    return json.loads(result.stdout) if result.stdout.strip() else None


def release(tag: str) -> dict[str, Any] | None:
    found = api(f"releases/tags/{tag}", optional=True)
    if found is not None:
        return found
    for page in range(1, 101):
        rows = api(f"releases?per_page=100&page={page}")
        require(isinstance(rows, list), "invalid release list")
        matches = [row for row in rows if row.get("tag_name") == tag]
        if matches:
            require(len(matches) == 1, "ambiguous release")
            return matches[0]
        if len(rows) < 100:
            return None
    raise ValueError("release pagination exceeded bound")


def require_tag_absent(tag: str) -> None:
    """Immutable tag guard: refuse if the tag or any release (including draft) exists."""
    refs = api(f"git/matching-refs/tags/{tag}")
    require(isinstance(refs, list), "invalid tag reference response")
    existing = [ref for ref in refs if ref.get("ref") == f"refs/tags/{tag}"]
    require(not existing, f"immutable tag already exists: {tag}")
    require(release(tag) is None, f"release already exists for immutable tag: {tag}")


def latest() -> dict[str, Any]:
    value = api("releases/latest")
    require(
        isinstance(value, dict)
        and value.get("draft") is False
        and value.get("prerelease") is False
        and bool(re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value.get("tag_name", ""))),
        "repository Latest must be a readable official stable release",
    )
    return {key: value[key] for key in ("id", "tag_name")}


def qualified_run(source: str, run_id: str, attempt: int) -> dict[str, Any]:
    run = artifacts.check_run(REPO, run_id, attempt, source, BUILD_WORKFLOW, completed=True)
    require(
        run.get("event") in {"push", "workflow_dispatch"}
        and run.get("head_branch") == "master"
        and run.get("head_repository", {}).get("full_name") == REPO,
        "producer must be a successful same-repository master run, never a PR artifact",
    )
    return run


def require_master_dispatch() -> None:
    require(
        os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.environ.get("GITHUB_REPOSITORY") == REPO
        and os.environ.get("GITHUB_REF") == "refs/heads/master",
        "connector release requires a master workflow_dispatch in avibe-bot/avibe",
    )


def checkout_source_inputs(gh: Any, source: str) -> None:
    require_master_dispatch()
    revision = os.environ.get("GITHUB_SHA", "")
    require(bool(_SHA40_RE.fullmatch(source)), "source must be a full lowercase commit SHA")
    require(
        bool(_SHA40_RE.fullmatch(revision))
        and subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip() == revision,
        "trusted checkout must match the master dispatch revision",
    )
    if source != revision:
        comparison = gh.get(f"compare/{source}...{revision}", query={"per_page": 1})
        require(
            comparison.get("status") == "ahead" and (comparison.get("merge_base_commit") or {}).get("sha") == source,
            "source must be an ancestor of the master dispatch revision",
        )
    _backstop()._require_on_master(gh, source)
    if source == revision:
        return
    # Keep HEAD and every executable at the trusted dispatch revision; restore
    # only the immutable source pin data file from source_sha.
    if subprocess.run(["git", "cat-file", "-e", f"{source}^{{commit}}"], cwd=ROOT, capture_output=True).returncode:
        subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", source], cwd=ROOT, check=True)
    subprocess.run(
        ["git", "restore", "--source", source, "--worktree", "--", SOURCE_CONFIG_RELPATH],
        cwd=ROOT,
        check=True,
    )
    target = ROOT / SOURCE_CONFIG_RELPATH
    require(target.is_file() and target.resolve() == target, "missing or linked source.json input")


def _write_github_output(path: Path, values: dict[str, str]) -> None:
    for key, value in values.items():
        require("\n" not in value and "\r" not in value, f"multiline output rejected for {key}")
    with path.open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def prepare(
    tag: str,
    source: str,
    run_id: str,
    attempt: int,
    output: Path,
    *,
    publish_requested: bool = False,
    confirmation: str = "",
    github_output: Path | None = None,
) -> dict[str, Any]:
    require(
        isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0
        and isinstance(run_id, str) and bool(_POSITIVE_INT_RE.fullmatch(run_id)),
        "invalid run/attempt",
    )
    bs = _backstop()
    gh = bs.GitHubApi(REPO, os.environ.get("GH_TOKEN", ""))
    checkout_source_inputs(gh, source)
    source_cfg = load_source_config()
    version, upstream_version = validate_tag(tag, source_cfg)
    if publish_requested:
        expected_confirmation = f"publish {tag} {source} {run_id}/{attempt}"
        require(confirmation == expected_confirmation, "exact publication confirmation required before signing")
    full = bs.prove_backstop_sha(gh, source_sha=source)
    require_tag_absent(tag)
    run = qualified_run(source, run_id, attempt)
    require(not output.exists(), "output directory must not already exist")
    output.mkdir(parents=True)

    record: dict[str, Any] = {
        "schema_version": 1,
        "tag": tag,
        "version": version,
        "upstream_version": upstream_version,
        "upstream_ref": source_cfg["upstream_ref"],
        "upstream_tree": source_cfg["upstream_tree"],
        "go_version": source_cfg["go_version"],
        "source_sha": source,
        "build_run_id": str(run_id),
        "build_attempt": attempt,
        "artifacts": {},
    }
    outputs: dict[str, str] = {
        "version": version,
        "upstream_version": upstream_version,
        "upstream_ref": source_cfg["upstream_ref"],
        "upstream_tree": source_cfg["upstream_tree"],
    }
    canonical_notices: bytes | None = None

    with tempfile.TemporaryDirectory(prefix="connector-qualified-") as temp:
        for target in TARGETS:
            job = artifacts.successful_job(REPO, run_id, attempt, target, run_started_at=run["run_started_at"])
            require(job is not None, f"missing qualified target job: {target}")
            artifact = artifacts.artifact_for_job(REPO, run_id, source, artifact_name(target, source, attempt), job)
            directory = Path(temp) / target
            artifacts.download_verified(REPO, artifact, directory)
            metadata = verify_artifact_dir(directory, target, source_cfg, source, run_id, attempt)
            notices_bytes = (directory / NOTICES_NAME).read_bytes()
            if canonical_notices is None:
                canonical_notices = notices_bytes
            else:
                require(notices_bytes == canonical_notices, f"notices differ across target builds ({target})")
            binary_name = BINARY_NAMES[target]
            shutil.copyfile(directory / binary_name, output / binary_name)
            shutil.copyfile(directory / (binary_name + ".sha256"), output / (binary_name + ".sha256"))
            record["artifacts"][target] = {
                "id": artifact["id"],
                "digest": artifact["digest"],
                "job_id": job["id"],
                "metadata": metadata,
            }
            key_prefix = target.replace("-", "_")
            outputs[f"{key_prefix}_artifact_id"] = str(artifact["id"])
            outputs[f"{key_prefix}_sha256"] = metadata["binary_sha256"]

    require(canonical_notices is not None, "missing connector notices")
    notices_sha = hashlib.sha256(canonical_notices).hexdigest()
    (output / NOTICES_NAME).write_bytes(canonical_notices)
    (output / (NOTICES_NAME + ".sha256")).write_bytes(f"{notices_sha}  {NOTICES_NAME}\n".encode("ascii"))
    record["notices_sha256"] = notices_sha
    outputs["notices_sha256"] = notices_sha

    qualified_run(source, run_id, attempt)  # Fail if producer was rerun during transfer.
    write_json(output / PREPARE_RECORD_NAME, record)
    write_json(output.parent / "backstop-proof.json", asdict(full))
    if github_output is not None:
        _write_github_output(github_output, outputs)
    return record


def fetch_unsigned(
    *,
    source: str,
    run_id: str,
    attempt: int,
    artifact_id: int,
    target: str,
    expected_sha256: str,
    expected_upstream_ref: str,
    expected_upstream_tree: str,
    output_path: Path,
) -> None:
    """Download one exact unsigned binary by immutable artifact ID and attempt before signing."""
    require_master_dispatch()
    require(target in TARGETS, f"unsupported target: {target!r}")
    require(bool(_SHA40_RE.fullmatch(source)), "invalid source SHA")
    require(isinstance(run_id, str) and bool(_POSITIVE_INT_RE.fullmatch(run_id)), "invalid build run ID")
    require(isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0, "invalid build attempt")
    require(isinstance(artifact_id, int) and not isinstance(artifact_id, bool) and artifact_id > 0, "invalid artifact ID")
    require(bool(_SHA64_RE.fullmatch(expected_sha256)), "invalid expected SHA-256")
    require(bool(_SHA40_RE.fullmatch(expected_upstream_ref)), "invalid expected upstream_ref")
    require(bool(_SHA40_RE.fullmatch(expected_upstream_tree)), "invalid expected upstream_tree")
    require(output_path.name == BINARY_NAMES[target], f"output filename must be {BINARY_NAMES[target]}")
    require(not output_path.exists(), "unsigned output destination already exists")

    run = qualified_run(source, run_id, attempt)
    job = artifacts.successful_job(REPO, run_id, attempt, target, run_started_at=run["run_started_at"])
    require(job is not None, f"missing qualified target job: {target}")
    artifact = artifacts.artifact_for_job(REPO, run_id, source, artifact_name(target, source, attempt), job)
    require(artifact.get("id") == artifact_id, "artifact ID does not match admitted producer attempt job")

    with tempfile.TemporaryDirectory(prefix="connector-unsigned-") as temp:
        unpacked = Path(temp) / "artifact"
        artifacts.download_verified(REPO, artifact, unpacked)
        binary_name = BINARY_NAMES[target]
        expected_files = {binary_name, binary_name + ".sha256", NOTICES_NAME, "metadata.json"}
        require({p.name for p in unpacked.iterdir()} == expected_files, "unexpected unsigned artifact layout")
        binary_path = unpacked / binary_name
        verify_binary_format(binary_path, target, require_unsigned=True)
        actual_sha = file_hash(binary_path)
        require(actual_sha == expected_sha256, "unsigned binary digest does not match prepared SHA-256")
        require(
            (unpacked / (binary_name + ".sha256")).read_text(encoding="ascii") == f"{actual_sha}  {binary_name}\n",
            "unsigned checksum sidecar mismatch",
        )
        metadata = json.loads((unpacked / "metadata.json").read_text(encoding="utf-8"))
        require(
            isinstance(metadata, dict)
            and set(metadata) == _KNOWN_METADATA_KEYS
            and metadata.get("target") == target
            and metadata.get("binary") == binary_name
            and metadata.get("binary_sha256") == actual_sha
            and metadata.get("upstream_ref") == expected_upstream_ref
            and metadata.get("upstream_tree") == expected_upstream_tree
            and metadata.get("source_sha") == source
            and metadata.get("workflow_run_id") == str(run_id)
            and metadata.get("workflow_run_attempt") == attempt
            and metadata.get("tests_passed") is True,
            "unsigned artifact metadata mismatch",
        )
        qualified_run(source, run_id, attempt)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(binary_path, output_path)
        require(file_hash(output_path) == expected_sha256, "copied unsigned binary digest mismatch")


def verify_smoke(
    *,
    binary: Path,
    target: str,
    expected_sha256: str,
    expected_version: str,
    github_output: Path | None = None,
) -> None:
    """Unprivileged native smoke test on a signed binary; never run inside signer jobs."""
    require(target in {"darwin-arm64", "darwin-x64", "win32-x64"}, f"unexpected smoke target: {target!r}")
    require(bool(_SHA64_RE.fullmatch(expected_sha256)), "invalid expected SHA-256")
    require(binary.name == BINARY_NAMES[target], f"smoke binary name must be {BINARY_NAMES[target]}")
    verify_binary_format(binary, target, require_unsigned=False)
    require(file_hash(binary) == expected_sha256, "signed binary digest mismatch before smoke")
    if not target.startswith("win32-"):
        binary.chmod(0o755)
    minimal_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
        if os.environ.get(key)
    }
    proc = subprocess.run(
        [str(binary.resolve()), "--version"],
        env=minimal_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    require(proc.returncode == 0, f"signed binary smoke exited {proc.returncode}")
    expected_output = f"cloudflared version {expected_version} (Avibe)"
    require(proc.stdout.strip() == expected_output, "signed binary --version output mismatch")
    require(file_hash(binary) == expected_sha256, "signed binary changed during smoke execution")
    if github_output is not None:
        _write_github_output(github_output, {"smoked_sha256": expected_sha256})


def public_download(url: str, destination: Path, size: int) -> None:
    """Public unauthenticated availability proof."""
    request = urllib.request.Request(url, headers={"User-Agent": "avibe-connector-public-readback/1"})

    def write_stream(incoming: Any) -> int:
        total = 0
        try:
            with destination.open("wb") as outgoing:
                while chunk := incoming.read(1024 * 1024):
                    total += len(chunk)
                    require(total <= size, "public asset exceeds pinned size")
                    outgoing.write(chunk)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return total

    total = retry_urlopen(request, write_stream, timeout=120)
    require(total == size, "public asset size mismatch")


def _validate_macos_signed(
    macos_signed_dir: Path,
    unsigned_record: dict[str, Any],
    *,
    arm64_signed_sha256: str,
    x64_signed_sha256: str,
) -> dict[str, Any]:
    require(_is_plain_dir(macos_signed_dir), "missing macOS signed artifact directory")
    expected_files = {BINARY_NAMES["darwin-arm64"], BINARY_NAMES["darwin-x64"], MACOS_RECEIPT_NAME}
    require({p.name for p in macos_signed_dir.iterdir()} == expected_files, "unexpected macOS signed artifact layout")
    receipt_path = macos_signed_dir / MACOS_RECEIPT_NAME
    require(_is_plain_file(receipt_path, max_bytes=65536), "invalid macOS signing receipt file")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    require(
        isinstance(receipt, dict)
        and receipt.get("schema_version") == 1
        and isinstance(receipt.get("targets"), dict)
        and set(receipt["targets"]) == {"darwin-arm64", "darwin-x64"},
        "invalid macOS signing receipt structure",
    )
    expected_by_target = {"darwin-arm64": arm64_signed_sha256, "darwin-x64": x64_signed_sha256}
    for target, expected_sha in expected_by_target.items():
        path = macos_signed_dir / BINARY_NAMES[target]
        verify_binary_format(path, target, require_unsigned=False)
        actual_sha = file_hash(path)
        require(actual_sha == expected_sha, f"{target}: signed bytes do not match signer/smoke SHA-256")
        entry = receipt["targets"][target]
        unsigned_sha = unsigned_record["artifacts"][target]["metadata"]["binary_sha256"]
        require(
            isinstance(entry, dict)
            and entry.get("target") == target
            and entry.get("binary") == BINARY_NAMES[target]
            and entry.get("unsigned_sha256") == unsigned_sha
            and entry.get("signed_sha256") == actual_sha
            and entry.get("signed_bytes") == path.stat().st_size
            and entry.get("identifier") == MACOS_IDENTIFIER
            and entry.get("team_id") == _macos_team_id()
            and entry.get("notary_status") == "Accepted"
            and isinstance(entry.get("notary_submission_id"), str)
            and bool(entry["notary_submission_id"])
            and isinstance(entry.get("cdhash"), str)
            and bool(_SHA40_RE.fullmatch(entry["cdhash"])),
            f"{target}: macOS signing receipt verification failed",
        )
    return receipt


def _validate_windows_signed(
    windows_signed_dir: Path,
    unsigned_win_path: Path,
    unsigned_win_sha256: str,
    *,
    win_signed_sha256: str,
) -> Path:
    require(_is_plain_dir(windows_signed_dir), "missing Windows signed artifact directory")
    expected_name = BINARY_NAMES["win32-x64"]
    require({p.name for p in windows_signed_dir.iterdir()} == {expected_name}, "unexpected Windows signed artifact layout")
    signed_path = windows_signed_dir / expected_name
    verify_binary_format(signed_path, "win32-x64", require_unsigned=False)
    require(file_hash(signed_path) == win_signed_sha256, "win32-x64: signed bytes do not match signer/smoke SHA-256")
    try:
        certum_signing.verify_payload_unchanged(unsigned_win_path, signed_path, expected_sha256=unsigned_win_sha256)
    except certum_signing.SigningError as exc:
        raise ValueError(f"win32-x64 payload verification failed: {exc}") from exc
    return signed_path


def verify_public(
    tag: str,
    source: str,
    directory: Path,
    before: dict[str, Any],
    *,
    unsigned_win_path: Path,
    unsigned_win_sha256: str,
) -> dict[str, Any]:
    record = json.loads((directory / RECORD_NAME).read_text(encoding="utf-8"))
    state = release(tag)
    expected_body = NOTES + f"\nSource: `{source}`\n"
    require(
        state is not None
        and state.get("tag_name") == tag
        and state.get("draft") is False
        and state.get("prerelease") is False
        and state.get("body") == expected_body,
        "published release flags or notes mismatch",
    )
    bs = _backstop()
    gh = bs.GitHubApi(REPO, os.environ.get("GH_TOKEN", ""))
    require(bs.resolve_tag_sha(gh, tag) == source, "public tag points to another source")
    assets: list[dict[str, Any]] = []
    for page in range(1, 101):
        rows = api(f"releases/{state['id']}/assets?per_page=100&page={page}")
        require(isinstance(rows, list), "invalid release assets")
        assets.extend(rows)
        if len(rows) < 100:
            break
    else:
        raise ValueError("too many release assets")
    expected = {p.name: p for p in directory.iterdir()}
    require(len(assets) == len(expected) and {a["name"] for a in assets} == expected.keys(), "public asset set mismatch")

    receipts: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="connector-public-") as temp:
        for asset in assets:
            name = asset["name"]
            local = expected[name]
            size, sha = local.stat().st_size, file_hash(local)
            url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
            require(
                asset.get("browser_download_url") == url
                and asset.get("size") == size
                and asset.get("digest") == "sha256:" + sha
                and asset.get("state") == "uploaded",
                f"public asset metadata mismatch: {name}",
            )
            downloaded = Path(temp) / name
            public_download(url, downloaded, size)
            require(file_hash(downloaded) == sha, f"public downloaded bytes differ: {name}")
            receipts[name] = {"url": url, "size": size, "sha256": sha, "asset_id": asset["id"]}
        for target in TARGETS:
            downloaded_bin = Path(temp) / BINARY_NAMES[target]
            verify_binary_format(downloaded_bin, target, require_unsigned=target.startswith("linux-"))
        try:
            certum_signing.verify_payload_unchanged(
                unsigned_win_path, Path(temp) / BINARY_NAMES["win32-x64"], expected_sha256=unsigned_win_sha256
            )
        except certum_signing.SigningError as exc:
            raise ValueError(f"public Windows binary payload verification failed: {exc}") from exc

    require(latest() == before, "repository Latest changed; no pin emitted (inspect before retry)")
    pin = dict(record["candidate_manifest"])
    pin["release_state"] = "published"
    pin["provenance"] = {
        "source_sha": source,
        "upstream_ref": record["upstream_ref"],
        "upstream_tree": record["upstream_tree"],
        "build_run_id": record["build_run_id"],
        "build_attempt": record["build_attempt"],
        "release_record_sha256": file_hash(directory / RECORD_NAME),
        "notices_sha256": record["notices_sha256"],
    }
    return {
        "release_id": state["id"],
        "draft": False,
        "prerelease": False,
        "immutable": state.get("immutable"),
        "source_sha": source,
        "latest_before": before,
        "latest_after": before,
        "assets": receipts,
        "manifest_proposal": pin,
    }


def publish(
    *,
    tag: str,
    source: str,
    run_id: str,
    attempt: int,
    confirmation: str,
    output: Path,
    macos_signed_dir: Path,
    windows_signed_dir: Path,
    darwin_arm64_signed_sha256: str,
    darwin_x64_signed_sha256: str,
    win32_x64_signed_sha256: str,
    darwin_arm64_smoked_sha256: str,
    darwin_x64_smoked_sha256: str,
    win32_x64_smoked_sha256: str,
) -> dict[str, Any]:
    require_master_dispatch()
    for label, value in (
        ("darwin_arm64_signed_sha256", darwin_arm64_signed_sha256),
        ("darwin_x64_signed_sha256", darwin_x64_signed_sha256),
        ("win32_x64_signed_sha256", win32_x64_signed_sha256),
        ("darwin_arm64_smoked_sha256", darwin_arm64_smoked_sha256),
        ("darwin_x64_smoked_sha256", darwin_x64_smoked_sha256),
        ("win32_x64_smoked_sha256", win32_x64_smoked_sha256),
    ):
        require(bool(_SHA64_RE.fullmatch(value)), f"invalid {label}")
    require(darwin_arm64_signed_sha256 == darwin_arm64_smoked_sha256, "darwin-arm64 signed/smoked SHA-256 mismatch")
    require(darwin_x64_signed_sha256 == darwin_x64_smoked_sha256, "darwin-x64 signed/smoked SHA-256 mismatch")
    require(win32_x64_signed_sha256 == win32_x64_smoked_sha256, "win32-x64 signed/smoked SHA-256 mismatch")
    require(not output.exists(), "publish output directory must not already exist")

    with tempfile.TemporaryDirectory(prefix="connector-reprove-") as temp:
        reproven_dir = Path(temp) / "assets"
        unsigned_record = prepare(
            tag,
            source,
            run_id,
            attempt,
            reproven_dir,
            publish_requested=True,
            confirmation=confirmation,
        )
        current_backstop = json.loads((reproven_dir.parent / "backstop-proof.json").read_text(encoding="utf-8"))
        macos_receipt = _validate_macos_signed(
            macos_signed_dir,
            unsigned_record,
            arm64_signed_sha256=darwin_arm64_signed_sha256,
            x64_signed_sha256=darwin_x64_signed_sha256,
        )
        unsigned_win_path = reproven_dir / BINARY_NAMES["win32-x64"]
        unsigned_win_sha = unsigned_record["artifacts"]["win32-x64"]["metadata"]["binary_sha256"]
        signed_win_path = _validate_windows_signed(
            windows_signed_dir,
            unsigned_win_path,
            unsigned_win_sha,
            win_signed_sha256=win32_x64_signed_sha256,
        )

        output.mkdir(parents=True)
        final_binaries: dict[str, Path] = {
            "linux-arm64": reproven_dir / BINARY_NAMES["linux-arm64"],
            "linux-x64": reproven_dir / BINARY_NAMES["linux-x64"],
            "darwin-arm64": macos_signed_dir / BINARY_NAMES["darwin-arm64"],
            "darwin-x64": macos_signed_dir / BINARY_NAMES["darwin-x64"],
            "win32-x64": signed_win_path,
        }
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "cloudflared_version": unsigned_record["version"],
            "upstream_version": unsigned_record["upstream_version"],
            "release_state": "pending",
            "source": REPO,
            "source_url": f"https://github.com/{REPO}/releases/tag/{tag}",
            "release_tag": tag,
            "archives": {},
        }
        for target in TARGETS:
            name = BINARY_NAMES[target]
            dest = output / name
            shutil.copyfile(final_binaries[target], dest)
            sha = file_hash(dest)
            size = dest.stat().st_size
            (output / (name + ".sha256")).write_bytes(f"{sha}  {name}\n".encode("ascii"))
            manifest["archives"][target] = {
                "name": name,
                "url": f"https://github.com/{REPO}/releases/download/{tag}/{name}",
                "format": "binary",
                "sha256": sha,
                "binary_sha256": sha,
                "size": size,
                "bin_path": BIN_PATHS[target],
            }
        shutil.copyfile(reproven_dir / NOTICES_NAME, output / NOTICES_NAME)
        shutil.copyfile(reproven_dir / (NOTICES_NAME + ".sha256"), output / (NOTICES_NAME + ".sha256"))

        release_record = {
            "schema_version": 1,
            "tag": tag,
            "version": unsigned_record["version"],
            "upstream_version": unsigned_record["upstream_version"],
            "upstream_ref": unsigned_record["upstream_ref"],
            "upstream_tree": unsigned_record["upstream_tree"],
            "go_version": unsigned_record["go_version"],
            "source_sha": source,
            "build_run_id": str(run_id),
            "build_attempt": attempt,
            "notices_sha256": unsigned_record["notices_sha256"],
            "unsigned_artifacts": unsigned_record["artifacts"],
            "signing": {
                "linux-arm64": {"mode": "digest-only"},
                "linux-x64": {"mode": "digest-only"},
                "darwin-arm64": macos_receipt["targets"]["darwin-arm64"],
                "darwin-x64": macos_receipt["targets"]["darwin-x64"],
                "win32-x64": {
                    "mode": "certum-authenticode",
                    "unsigned_sha256": unsigned_win_sha,
                    "signed_sha256": win32_x64_signed_sha256,
                },
            },
            "candidate_manifest": manifest,
        }
        write_json(output / RECORD_NAME, release_record)

        before = latest()
        require_tag_absent(tag)
        api("git/refs", {"ref": f"refs/tags/{tag}", "sha": source})
        body = NOTES + f"\nSource: `{source}`\n"
        state = api(
            "releases",
            {
                "tag_name": tag,
                "target_commitish": source,
                "name": f"Avibe connector {tag}",
                "body": body,
                "draft": True,
                "prerelease": False,
                "make_latest": "false",
            },
        )
        require(isinstance(state, dict) and state.get("draft") is True, "failed to create draft release")
        for path in sorted(output.iterdir()):
            subprocess.run(
                ["gh", "release", "upload", tag, "--repo", REPO, str(path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=180,
            )
        bs = _backstop()
        gh = bs.GitHubApi(REPO, os.environ.get("GH_TOKEN", ""))
        require(bs.resolve_tag_sha(gh, tag) == source, "tag moved during upload; refusing publication")
        qualified_run(source, run_id, attempt)
        finalize = subprocess.run(
            ["gh", "api", f"repos/{REPO}/releases/{state['id']}", "--method", "PATCH", "--input", "-"],
            input=json.dumps({"draft": False, "prerelease": False, "make_latest": "false"}),
            text=True,
            capture_output=True,
            timeout=120,
        )
        require(finalize.returncode == 0, "release finalization failed; inspect state before retry")
        receipt = verify_public(
            tag,
            source,
            output,
            before,
            unsigned_win_path=unsigned_win_path,
            unsigned_win_sha256=unsigned_win_sha,
        )
        receipt["backstop"] = current_backstop
        return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check-output")
    check.add_argument("--directory", type=Path, required=True)
    check.add_argument("--target", choices=TARGETS, required=True)
    check.add_argument("--source-sha", required=True)
    check.add_argument("--run-id", required=True)
    check.add_argument("--attempt", required=True)

    prep = sub.add_parser("prepare")
    prep.add_argument("--tag", required=True)
    prep.add_argument("--source", required=True)
    prep.add_argument("--run-id", required=True)
    prep.add_argument("--attempt", required=True)
    prep.add_argument("--output", type=Path, required=True)
    prep.add_argument("--publish", default="false")
    prep.add_argument("--confirmation", default="")
    prep.add_argument("--github-output", type=Path, default=None)

    fetch = sub.add_parser("fetch-unsigned")
    fetch.add_argument("--source", required=True)
    fetch.add_argument("--run-id", required=True)
    fetch.add_argument("--attempt", required=True)
    fetch.add_argument("--artifact-id", required=True)
    fetch.add_argument("--target", choices=TARGETS, required=True)
    fetch.add_argument("--expected-sha256", required=True)
    fetch.add_argument("--expected-upstream-ref", required=True)
    fetch.add_argument("--expected-upstream-tree", required=True)
    fetch.add_argument("--output", type=Path, required=True)

    smoke = sub.add_parser("verify-smoke")
    smoke.add_argument("--binary", type=Path, required=True)
    smoke.add_argument("--target", choices=("darwin-arm64", "darwin-x64", "win32-x64"), required=True)
    smoke.add_argument("--expected-sha256", required=True)
    smoke.add_argument("--expected-version", required=True)
    smoke.add_argument("--github-output", type=Path, default=None)

    pub = sub.add_parser("publish")
    pub.add_argument("--tag", required=True)
    pub.add_argument("--source", required=True)
    pub.add_argument("--run-id", required=True)
    pub.add_argument("--attempt", required=True)
    pub.add_argument("--confirmation", required=True)
    pub.add_argument("--output", type=Path, required=True)
    pub.add_argument("--macos-signed-dir", type=Path, required=True)
    pub.add_argument("--windows-signed-dir", type=Path, required=True)
    pub.add_argument("--darwin-arm64-signed-sha256", required=True)
    pub.add_argument("--darwin-x64-signed-sha256", required=True)
    pub.add_argument("--win32-x64-signed-sha256", required=True)
    pub.add_argument("--darwin-arm64-smoked-sha256", required=True)
    pub.add_argument("--darwin-x64-smoked-sha256", required=True)
    pub.add_argument("--win32-x64-smoked-sha256", required=True)

    args = parser.parse_args()
    try:
        if args.command == "check-output":
            source_cfg = load_source_config()
            parse_positive_int(args.run_id, "run-id")
            attempt = parse_positive_int(args.attempt, "attempt")
            verify_artifact_dir(args.directory, args.target, source_cfg, args.source_sha, args.run_id, attempt)
        elif args.command == "prepare":
            require(args.publish in {"true", "false"}, "--publish must be 'true' or 'false'")
            parse_positive_int(args.run_id, "run-id")
            attempt = parse_positive_int(args.attempt, "attempt")
            prepare(
                args.tag,
                args.source,
                args.run_id,
                attempt,
                args.output,
                publish_requested=(args.publish == "true"),
                confirmation=args.confirmation,
                github_output=args.github_output,
            )
        elif args.command == "fetch-unsigned":
            parse_positive_int(args.run_id, "run-id")
            attempt = parse_positive_int(args.attempt, "attempt")
            artifact_id = parse_positive_int(args.artifact_id, "artifact-id")
            fetch_unsigned(
                source=args.source,
                run_id=args.run_id,
                attempt=attempt,
                artifact_id=artifact_id,
                target=args.target,
                expected_sha256=args.expected_sha256,
                expected_upstream_ref=args.expected_upstream_ref,
                expected_upstream_tree=args.expected_upstream_tree,
                output_path=args.output,
            )
        elif args.command == "verify-smoke":
            verify_smoke(
                binary=args.binary,
                target=args.target,
                expected_sha256=args.expected_sha256,
                expected_version=args.expected_version,
                github_output=args.github_output,
            )
        else:
            parse_positive_int(args.run_id, "run-id")
            attempt = parse_positive_int(args.attempt, "attempt")
            receipt = publish(
                tag=args.tag,
                source=args.source,
                run_id=args.run_id,
                attempt=attempt,
                confirmation=args.confirmation,
                output=args.output,
                macos_signed_dir=args.macos_signed_dir,
                windows_signed_dir=args.windows_signed_dir,
                darwin_arm64_signed_sha256=args.darwin_arm64_signed_sha256,
                darwin_x64_signed_sha256=args.darwin_x64_signed_sha256,
                win32_x64_signed_sha256=args.win32_x64_signed_sha256,
                darwin_arm64_smoked_sha256=args.darwin_arm64_smoked_sha256,
                darwin_x64_smoked_sha256=args.darwin_x64_smoked_sha256,
                win32_x64_smoked_sha256=args.win32_x64_smoked_sha256,
            )
            write_json(args.output.parent / "public-readback.json", receipt)
            write_json(
                args.output.parent / MANIFEST_PROPOSAL_NAME,
                receipt["manifest_proposal"],
            )
    except Exception as exc:
        # Network errors may contain signed URLs; do not echo raw exceptions.
        print(f"Connector release proof failed ({type(exc).__name__}); no published pin emitted.", file=sys.stderr)
        if isinstance(exc, (ValueError, certum_signing.SigningError)):
            print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
