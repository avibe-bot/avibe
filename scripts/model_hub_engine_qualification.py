#!/usr/bin/env python3
"""Run an untrusted Model Hub engine rehearsal and prepare it for review.

A candidate is a reviewed record, separate from the engine Avibe packages:
``patches/model-hub-engine-candidates/<asset_release_tag>/`` holds the exact
manifest to publish and a ``candidate.json`` naming the minimum Avibe version.
Running the candidate produces only the informational ``untrusted_rehearsal``
result. It never authorizes publication or promotion.

The candidate jobs run on disposable hosted runners without repository-write,
OIDC or business secrets. Their reports and any candidate-built assets are
untrusted source data. A separate workflow checks the exact run, candidate,
manifest and archive digests from a fixed trusted checkout without executing
candidate or uploaded code, then the existing protected owner approval remains
the authority for publication or promotion.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.model_hub_failure_signature import digest, failure_components, failure_signature  # noqa: E402
from core import model_hub_engine_channel as channel  # noqa: E402
from core.model_hub_engine_manifest import (  # noqa: E402
    EXPECTED_PLATFORMS,
    OWNED_RELEASE_ROOT,
    SHA256_RE,
    EngineManifestError,
    ReleaseSpec,
    parse_release_manifest,
)

REPOSITORY = channel.CHANNEL_REPOSITORY
DEFAULT_BRANCH = "master"
CANDIDATES_DIR = REPO_ROOT / "patches" / "model-hub-engine-candidates"
CANDIDATE_FILE = "candidate.json"
MANIFEST_FILE = "model-hub-engine-manifest.json"
PACKAGED_MANIFEST = "vibe/model_hub_runtime/cliproxyapi_manifest.json"
WHEEL_SERVICE_ENTRY = "vibe/service_main.py"
QUALIFICATION_WORKFLOW_PATH = ".github/workflows/model-hub-engine-qualification.yml"
BUNDLED_QUALIFICATION_WORKFLOW_PATH = ".github/workflows/model-hub-engine-bundled-qualification.yml"
MIRROR_RELEASE_ROOT = "https://dl.avibe.bot/releases"
UNTRUSTED_REHEARSAL_ARTIFACT = "model-hub-engine-untrusted-rehearsal"
UNTRUSTED_ASSETS_ARTIFACT = "model-hub-engine-untrusted-assets"
TRUSTED_ASSETS_ARTIFACT = "model-hub-engine-trusted-assets"
BUNDLED_REHEARSAL_ARTIFACT = "model-hub-engine-bundled-rehearsal"
BUNDLED_ASSETS_ARTIFACT = "model-hub-engine-bundled-assets"
AVIBE_ROLES = ("minimum", "current_stable")
E2E_SELECTION = ["-m", "e2e_model_hub", "tests/e2e"]
#: What a released-Avibe run records about itself.
E2E_PROVENANCE_FIELDS = ("tests_commit", "tests_sha256", "dependencies_sha256", "python", "node", "agent_clis")
RELEASED_E2E_ACTION = ".github/actions/model-hub-released-e2e/action.yml"
ORIGINS_MODULE = "scripts/model_hub_engine_qualification_origins.py"
EVIDENCE_ARTIFACT_PREFIX = "untrusted-rehearsal-evidence-"
BUNDLED_EVIDENCE_ARTIFACT_PREFIX = "bundled-evidence-"
MAX_EVIDENCE_ARTIFACTS = 64
MAX_EVIDENCE_REPORTS = 256
MAX_EVIDENCE_REPORT_BYTES = 512 * 1024
RESULT_NAME = "untrusted_rehearsal"
BUNDLED_RESULT_NAME = "bundled_pin_rehearsal"
EVIDENCE_CLASSES = frozenset({"build", "platform_smoke", "hosted_wire", "released_avibe_e2e", "backward_state", "lifecycle"})
BUNDLED_EVIDENCE_CLASSES = frozenset({"build", "platform_smoke", "hosted_wire", "native_responses"})


HARNESS_FILES = (
    QUALIFICATION_WORKFLOW_PATH,
    RELEASED_E2E_ACTION,
    "core/avault_verification.py",
    "core/data/avault_verified_binaries.json",
    "core/model_hub_engine_channel.py",
    "core/model_hub_engine_manifest.py",
    "core/private_fs.py",
    "scripts/build_model_hub_engine.py",
    "scripts/ci_avault_verifier.py",
    "scripts/ci_loopback_only.sh",
    "scripts/model_hub_engine_channel.py",
    "scripts/model_hub_engine_qualification.py",
    "scripts/model_hub_engine_qualification_origins.py",
    "scripts/model_hub_failure_signature.py",
    "scripts/model_hub_minimum_diagnostic.json",
    "scripts/model_hub_minimum_diagnostic_v4/observations.json",
    "scripts/model_hub_minimum_diagnostic_v4/provenance.json",
    "scripts/model_hub_engine_scenario_inventory.py",
    "scripts/model_hub_engine_release_guard.py",
    "scripts/model_hub_hosted_wire_gate.py",
    "scripts/release_asset_download.py",
    "tests/e2e/test_model_hub_engine_hosted_passthrough.py",
    "tests/e2e/qualification_native_responses_e2e.py",
)

# Frozen harness file lists for reviewed producer revisions pinned before later
# trust inputs landed. Rehearsal verification uses the revision-specific list for
# pinned legacy producers while new producers hash HARNESS_FILES in full.
FROZEN_HARNESS_FILES: dict[str, tuple[str, ...]] = {
    "275e150316765a3b5f1e467b249ccdca08327832": (
        QUALIFICATION_WORKFLOW_PATH,
        RELEASED_E2E_ACTION,
        "core/model_hub_engine_channel.py",
        "core/model_hub_engine_manifest.py",
        "scripts/build_model_hub_engine.py",
        "scripts/ci_avault_verifier.py",
        "scripts/ci_loopback_only.sh",
        "scripts/model_hub_engine_channel.py",
        "scripts/model_hub_engine_qualification.py",
        "scripts/model_hub_engine_qualification_origins.py",
        "scripts/model_hub_engine_release_guard.py",
        "scripts/model_hub_hosted_wire_gate.py",
        "scripts/release_asset_download.py",
        "tests/e2e/test_model_hub_engine_hosted_passthrough.py",
    ),
}


def harness_files_for_revision(revision: str | None = None) -> tuple[str, ...]:
    """Return the trusted harness file list for ``revision`` (or current ``HARNESS_FILES``)."""
    if revision and revision in FROZEN_HARNESS_FILES:
        return FROZEN_HARNESS_FILES[revision]
    return HARNESS_FILES
#: Packages a released wheel provides. A harness directory must hold none of
#: them, so a test that imports one gets the wheel's, not a checkout's.
PRODUCT_PACKAGES = ("vibe", "core", "config", "modules", "storage")

_STABLE_TAG_RE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


class QualificationError(RuntimeError):
    """Raised when a candidate or untrusted rehearsal cannot be read safely."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> Any:
    try:
        return channel.strict_json(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise QualificationError(f"{path.name} cannot be read: {exc}") from exc


# ----- the reviewed candidate record -----------------------------------------


@dataclass(frozen=True)
class Candidate:
    asset_release_tag: str
    min_avibe_version: str
    manifest_bytes: bytes
    manifest_sha256: str
    spec: ReleaseSpec
    #: Owner-reviewed reasons for a hosted passthrough that differs, by baseline tag.
    hosted_wire_changes: Mapping[str, str]

    def identity(self) -> dict[str, Any]:
        manifest = channel.strict_json(self.manifest_bytes)
        return {
            "asset_release_tag": self.asset_release_tag,
            "min_avibe_version": self.min_avibe_version,
            "source": {
                "repository": manifest["source"],
                "release_tag": manifest["release_tag"],
                "source_url": manifest["source_url"],
                "source_sha": manifest["source_sha"],
            },
            "manifest_sha256": self.manifest_sha256,
            "assets": [
                {
                    "platform": archive.platform,
                    "sha256": archive.sha256,
                    "size_bytes": archive.size,
                    "binary_sha256": archive.binary_sha256,
                }
                for archive in self.spec.archives
            ],
        }


def load_candidate(directory: Path) -> Candidate:
    """Read one reviewed candidate record; reject anything that is not exactly one."""

    if directory.is_symlink() or not directory.is_dir():
        raise QualificationError("the candidate record is not a directory")
    entries = sorted(directory.iterdir())
    if any(path.is_symlink() or not path.is_file() for path in entries) or {path.name for path in entries} != {
        CANDIDATE_FILE,
        MANIFEST_FILE,
    }:
        raise QualificationError(f"a candidate record holds exactly {CANDIDATE_FILE} and {MANIFEST_FILE}")
    record = _read_json(directory / CANDIDATE_FILE)
    fields = {"schema_version", "asset_release_tag", "min_avibe_version", "manifest_sha256"}
    if not isinstance(record, dict) or not fields <= set(record) <= fields | {"hosted_wire_changes"}:
        raise QualificationError(f"{CANDIDATE_FILE} has the wrong fields")
    if type(record["schema_version"]) is not int or record["schema_version"] != 1:
        raise QualificationError(f"{CANDIDATE_FILE} schema_version must be 1")
    try:
        minimum = channel.stable_version(record["min_avibe_version"], "min_avibe_version")
    except ValueError as exc:
        raise QualificationError(str(exc)) from exc
    if minimum < channel.FIRST_CHANNEL_AVIBE_VERSION:
        first = ".".join(str(part) for part in channel.FIRST_CHANNEL_AVIBE_VERSION)
        raise QualificationError(f"no Avibe before {first} reads the channel; the minimum cannot be lower")

    manifest_bytes = (directory / MANIFEST_FILE).read_bytes()
    if len(manifest_bytes) > channel.MAX_MANIFEST_BYTES:
        raise QualificationError("the candidate manifest is larger than the channel carries")
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    if record["manifest_sha256"] != digest:
        raise QualificationError("manifest_sha256 does not match the candidate manifest bytes")
    try:
        spec = parse_release_manifest(manifest_bytes)
    except EngineManifestError as exc:
        raise QualificationError(f"the candidate manifest is invalid: {exc}") from exc
    if not (spec.asset_release_tag == record["asset_release_tag"] == directory.name):
        raise QualificationError("the record's directory, tag and manifest name different releases")

    changes = record.get("hosted_wire_changes", {})
    if not isinstance(changes, dict) or any(
        not isinstance(tag, str) or not isinstance(reason, str) or not reason.strip() for tag, reason in changes.items()
    ):
        raise QualificationError("hosted_wire_changes maps a baseline release to its reviewed reason")
    return Candidate(
        asset_release_tag=spec.asset_release_tag,
        min_avibe_version=record["min_avibe_version"],
        manifest_bytes=manifest_bytes,
        manifest_sha256=digest,
        spec=spec,
        hosted_wire_changes=dict(changes),
    )


def harness_digest(root: Path = REPO_ROOT, *, files: Sequence[str] | None = None) -> str:
    """One digest over the files that decide whether a candidate qualifies."""

    digest = hashlib.sha256()
    for name in sorted(HARNESS_FILES if files is None else files):
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise QualificationError(f"the qualification harness is missing {name}")
        digest.update(f"{name}\0{_sha256(path)}\n".encode())
    return digest.hexdigest()


# ----- released Avibe artifacts ----------------------------------------------


@dataclass(frozen=True)
class ReleasedAvibe:
    version: str
    tag: str
    wheel_name: str
    wheel_url: str
    wheel_sha256: str
    wheel_size: int

    def identity(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "tag": self.tag,
            "wheel": {"name": self.wheel_name, "sha256": self.wheel_sha256, "size_bytes": self.wheel_size},
        }


def current_stable_avibe(api: Callable[[str], Any]) -> str:
    """The highest published stable ``vX.Y.Z`` Avibe release."""

    releases = api(f"/repos/{REPOSITORY}/releases?per_page=100")
    versions = []
    for release in releases if isinstance(releases, list) else []:
        if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
            continue
        match = _STABLE_TAG_RE.fullmatch(str(release.get("tag_name")))
        if match is not None:
            versions.append(tuple(int(part) for part in match.groups()))
    if not versions:
        raise QualificationError("GitHub lists no published stable Avibe release")
    return ".".join(str(part) for part in max(versions))


def resolve_released_avibe(version: str, api: Callable[[str], Any]) -> ReleasedAvibe:
    """Name the immutable wheel of a published stable Avibe release.

    A draft, a pre-release, a missing wheel, or a wheel GitHub gives no digest
    for is not a released artifact, and nothing else stands in for one.
    """

    try:
        channel.stable_version(version)
    except ValueError as exc:
        raise QualificationError(str(exc)) from exc
    tag = f"v{version}"
    release = api(f"/repos/{REPOSITORY}/releases/tags/{tag}")
    if not isinstance(release, dict) or release.get("tag_name") != tag:
        raise QualificationError(f"Avibe {version} has no published release")
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise QualificationError(f"Avibe {version} is not a published stable release")
    name = f"avibe_os-{version}-py3-none-any.whl"
    assets = [asset for asset in release.get("assets") or [] if isinstance(asset, dict) and asset.get("name") == name]
    if len(assets) != 1:
        raise QualificationError(f"the Avibe {version} release has no single {name}")
    asset = assets[0]
    digest, size, url = str(asset.get("digest") or ""), asset.get("size"), asset.get("browser_download_url")
    if not digest.startswith("sha256:") or SHA256_RE.fullmatch(digest.removeprefix("sha256:")) is None:
        raise QualificationError(f"GitHub records no SHA-256 for {name}")
    if type(size) is not int or size <= 0 or url != f"{OWNED_RELEASE_ROOT}/{tag}/{name}":
        raise QualificationError(f"{name} is not an asset of the Avibe-owned release")
    return ReleasedAvibe(
        version=version, tag=tag, wheel_name=name, wheel_url=url,
        wheel_sha256=digest.removeprefix("sha256:"), wheel_size=size,
    )


def bundled_engine_manifest(wheel: Path) -> bytes:
    """The engine manifest a released wheel packages: one qualification baseline."""

    try:
        with zipfile.ZipFile(wheel) as archive:
            return archive.read(PACKAGED_MANIFEST)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise QualificationError(f"{wheel.name} packages no engine manifest") from exc


def prepare_harness(source: Path, wheel: Path, output: Path) -> None:
    """Lay out a released tag's tests where no product package can be imported from.

    Only the tests, the scripts they call and the pytest configuration are
    copied from the tag. The E2E harness starts the service as ``main.py`` in
    its working directory; that file is taken from the wheel, where it ships as
    ``vibe/service_main.py``. With no product package beside the tests,
    ``import vibe`` resolves to the installed wheel or fails.
    """

    import shutil

    if output.exists():
        raise QualificationError("the harness directory already exists")
    output.mkdir(parents=True)
    for name in ("tests", "scripts"):
        if not (source / name).is_dir():
            raise QualificationError(f"the released source has no {name} directory")
        shutil.copytree(source / name, output / name, symlinks=False)
    shutil.copy2(source / "pyproject.toml", output / "pyproject.toml")
    try:
        with zipfile.ZipFile(wheel) as archive:
            (output / "main.py").write_bytes(archive.read(WHEEL_SERVICE_ENTRY))
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise QualificationError(f"{wheel.name} ships no service entry script") from exc
    present = [name for name in PRODUCT_PACKAGES if (output / name).exists()]
    if present:
        raise QualificationError(f"the harness directory shadows product packages: {present}")


def tree_digest(root: Path) -> str:
    """One digest over every file under ``root``, by relative path and content."""

    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file() and "__pycache__" not in item.parts):
        digest.update(f"{path.relative_to(root).as_posix()}\0{_sha256(path)}\n".encode())
    return digest.hexdigest()


def install_origin_recorder(environment: Path, directory: Path) -> None:
    """Make every Python process in ``environment`` log where it imports Avibe from."""

    try:
        from scripts import model_hub_engine_qualification_origins as recorder
    except ModuleNotFoundError as exc:
        if exc.name != "scripts":
            raise
        import model_hub_engine_qualification_origins as recorder

    site_packages = sorted(environment.glob("lib/python*/site-packages"))
    if len(site_packages) != 1:
        raise QualificationError("the environment has no single site-packages directory")
    target = site_packages[0]
    (target / f"{recorder.MODULE_NAME}.py").write_bytes((REPO_ROOT / ORIGINS_MODULE).read_bytes())
    (target / recorder.CONFIG_NAME).write_text(json.dumps({"directory": str(directory.resolve())}), encoding="utf-8")
    (target / f"{recorder.MODULE_NAME}.pth").write_text(f"import {recorder.MODULE_NAME}\n", encoding="utf-8")
    directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class ProcessOrigins:
    """What one Python process reported: how it was started and what it imported."""

    command: tuple[str, ...]
    cwd: str
    prefix: str
    distribution_version: str | None
    #: Every origin recorded for each product module; more than one when it was found again elsewhere.
    modules: Mapping[str, tuple[Any, ...]]

    @property
    def script(self) -> Path | None:
        """The script this interpreter was started on, if it was started on one."""

        for argument in self.command[1:]:
            if argument in {"-c", "-m"}:
                return None
            if not argument.startswith("-"):
                return (Path(self.cwd) / argument).resolve()
        return None

    @property
    def is_test_runner(self) -> bool:
        if self.script is not None:
            return self.script.name == "pytest"
        return any(
            flag == "-m" and module == "pytest" for flag, module in zip(self.command[1:], self.command[2:])
        )

    @property
    def label(self) -> str:
        return " ".join(self.command[1:4]) or "a process"


def read_origin_logs(directory: Path) -> list[ProcessOrigins]:
    """Parse the per-process logs the origin recorder wrote.

    An unreadable log is an error. So is a log its process marked incomplete:
    what such a log holds is a prefix of what the process imported, not all of it.
    """

    incomplete = sorted(path.name for path in directory.glob("*.incomplete"))
    if incomplete:
        raise QualificationError(
            f"an import log is incomplete: {len(incomplete)} processes could not record every import, "
            f"such as {incomplete[0]}"
        )
    processes: list[ProcessOrigins] = []
    for log in sorted(directory.glob("*.jsonl")):
        header: dict[str, Any] | None = None
        modules: dict[str, tuple[Any, ...]] = {}
        try:
            for line in log.read_text(encoding="utf-8").splitlines():
                record = json.loads(line)
                if "process" in record:
                    # One log is one process. A second record would have its
                    # imports judged by the first one's environment.
                    if header is not None:
                        raise ValueError("more than one process record")
                    header = record["process"]
                elif header is None:
                    raise ValueError("no process record ahead of the imports")
                elif record["origin"] not in modules.setdefault(record["module"], ()):
                    modules[record["module"]] += (record["origin"],)
            if header is None:
                raise ValueError("no process record")
            processes.append(
                ProcessOrigins(
                    command=tuple(str(item) for item in header["command"]),
                    cwd=str(header["cwd"]),
                    prefix=str(header["prefix"]),
                    distribution_version=header["distribution_version"],
                    modules=modules,
                )
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise QualificationError(f"an import log cannot be read: {log.name}: {exc}") from exc
    return processes


def origin_problems(
    processes: Sequence[ProcessOrigins], *, environment: Path, version: str, harness: Path
) -> list[str]:
    """Why a run did not test the released wheel.

    Every product module any process imported must have been loaded from the
    wheel's environment. The test runner and the spawned service must each
    have reported, and the service must be the entry script in the harness,
    which is the wheel's own.
    """

    roots = {environment.absolute(), environment.resolve()}

    def inside(origin: Any) -> bool:
        origins = origin if isinstance(origin, list) else [origin]
        return bool(origins) and all(
            isinstance(item, str) and not roots.isdisjoint(Path(item).resolve().parents) for item in origins
        )

    problems: list[str] = []
    for process in processes:
        outside = sorted(
            ((name, origin) for name, origins in process.modules.items() for origin in origins if not inside(origin)),
            key=lambda found: found[0],
        )
        if outside:
            problems.append(
                f"{process.label} imported {len({name for name, _origin in outside})} product modules from outside "
                f"the released wheel's environment, such as {outside[0][0]} from {outside[0][1]!r}"
            )
        if process.modules and process.distribution_version != version:
            problems.append(f"{process.label} ran Avibe {process.distribution_version!r}, not {version}")
        # ``sys.prefix`` names the environment; the interpreter in it is a link to a base one elsewhere.
        if process.modules and Path(process.prefix).resolve() not in roots and Path(process.prefix) not in roots:
            problems.append(f"{process.label} ran in {process.prefix}, not the released wheel's environment")

    def covered(selected: list[ProcessOrigins], packages: Sequence[str]) -> bool:
        return any(all(name in process.modules for name in packages) for process in selected)

    if not covered([process for process in processes if process.is_test_runner], ("vibe",)):
        problems.append("the test runner reported no import of Avibe")
    entry = (harness / "main.py").resolve()
    if not covered([process for process in processes if process.script == entry], ("core", "vibe")):
        problems.append("no spawned service reported importing Avibe from the wheel's entry script")
    return problems


def origin_summary(processes: Sequence[ProcessOrigins], harness: Path) -> dict[str, int]:
    entry = (harness / "main.py").resolve()
    return {
        "processes": len(processes),
        "services": sum(1 for process in processes if process.script == entry),
        "product_modules": sum(len(process.modules) for process in processes),
    }


def junit_summary(report: Path) -> dict[str, int]:
    """Count a JUnit report. Strict ``xfail`` cases count as run, not as failures."""

    try:
        cases = list(ElementTree.parse(report).getroot().iter("testcase"))
    except (OSError, ElementTree.ParseError) as exc:
        raise QualificationError("the test run left no readable report") from exc
    failed = sum(1 for case in cases if case.find("failure") is not None or case.find("error") is not None)
    skipped = sum(
        1 for case in cases if (node := case.find("skipped")) is not None and node.get("type") != "pytest.xfail"
    )
    return {"tests": len(cases), "failed": failed, "skipped": skipped}


def require_junit_all_passed(report: Path, *, min_tests: int = 1) -> dict[str, int]:
    """Require at least ``min_tests`` executed cases in ``report``, all passing with zero skips.

    Unlike ``junit_summary``, every ``<skipped>`` element (including ``pytest.xfail``) counts as
    skipped so ``xfail(run=False)`` cannot satisfy this gate.
    """

    if min_tests < 1:
        raise QualificationError("min_tests must be at least 1")
    try:
        cases = list(ElementTree.parse(report).getroot().iter("testcase"))
    except (OSError, ElementTree.ParseError) as exc:
        raise QualificationError("the test run left no readable report") from exc
    failed = sum(1 for case in cases if case.find("failure") is not None or case.find("error") is not None)
    skipped = sum(1 for case in cases if case.find("skipped") is not None)
    summary = {"tests": len(cases), "failed": failed, "skipped": skipped}
    if summary["tests"] < min_tests:
        raise QualificationError(
            f"expected at least {min_tests} executed cases, recorded {summary['tests']}"
        )
    if summary["failed"] or summary["skipped"]:
        raise QualificationError(
            f"cases did not all pass without skips: "
            f"tests={summary['tests']} failed={summary['failed']} skipped={summary['skipped']}"
        )
    return summary


def _diagnosed_cases(identity):
    """The reviewed record is source, never a workflow input or report supplied by a test."""
    if not identity or identity[0] != 'minimum':
        return {}
    record = _read_json(Path(__file__).with_name('model_hub_minimum_diagnostic.json'))
    fields = ('role', 'wheel_version', 'wheel_sha256', 'baseline_manifest_sha256', 'candidate_manifest_sha256')
    if identity != tuple(record.get(k) for k in fields):
        return {}
    if not (re.fullmatch(r'https://github\.com/avibe-bot/avibe/actions/runs/[1-9]\d*/job/[1-9]\d*', record.get('log', ''))
            and record.get('step') and re.fullmatch(r'[a-f0-9]{40}', record.get('reviewed_head', ''))
            and re.fullmatch(r'\d{4}-\d{2}-\d{2}', record.get('date', ''))
            and set(record.get('negative_controls_rejected', [])) == {'changed_listing', 'dropped_content', 'absent_vs_null'}):
        return {}
    return record['cases']


# Independent evidence for the published fork -2 / candidate -4 pair only.
# These are the exact redacted artifact members from Actions run 48522354516.
_V4_DIAGNOSTIC_IDENTITY = (
    'minimum', '3.2.8', '71f37919f62ad76d4355ce6f226d288811a278a0b83250a9b7f9e0f3cb199d66',
    'a86dbc79f277bd9a8edfe6390f7a4709c7414dea92015f28e287136a5ac31f92',
    '5b388825b55926cc8b6e4f3790d4d8392377f021b58e4643d8fce2a4ed9d2645',
)
_V4_DIAGNOSTIC_FILES = {
    'observations.json': '04cf792764a2f535f529e0a276531179cac426e37f4e85129808ba08ada1011d',
    'provenance.json': 'ef588fa6051fbaf539a05af1d7c988ba5cec2f5653d3fdb528c95e876d290178',
}


def _v4_diagnostic_cases(identity, provenance):
    if identity != _V4_DIAGNOSTIC_IDENTITY or not isinstance(provenance, dict):
        return {}
    artifacts = {}
    directory = Path(__file__).with_name('model_hub_minimum_diagnostic_v4')
    for name, expected in _V4_DIAGNOSTIC_FILES.items():
        try:
            raw = (directory / name).read_bytes()
        except OSError:
            return {}
        if hashlib.sha256(raw).hexdigest() != expected:
            return {}
        artifacts[name] = channel.strict_json(raw)
    origin = artifacts['provenance.json']
    if (origin['github_run_id'] != '48522354516' or origin['github_run_attempt'] != '1'
            or (origin['wheel']['sha256'], origin['base']['manifest_sha256'], origin['candidate']['manifest_sha256']) != identity[2:]
            or (provenance.get('tests_commit'), provenance.get('tests_sha256'))
            != (origin['tests_sha'], origin['test_tree_sha256'])):
        return {}

    chat_file = 'tests/e2e/test_model_hub_google_chat.py::test_chat_google_text_finish_reason_and_usage'
    cases = {
        'refresh': ('tests/e2e/test_model_hub_engine_contract.py::test_antigravity_source_refresh_right_after_engine_start',
                    'AssertionError: engine never reached: entitlement narrowing applied', 62,
                    ['refresh_at_start', 'narrowing_state', 'listing_membership', 'trace_structure'],
                    {'outcome': 'failed', 'symptom': 'narrowing_timeout', 'fixture_lines': [
                        ['test_antigravity_source_refresh_right_after_engine_start', 630], ['_await', 62]]}),
        **{finish: (f'{chat_file}[{finish}-{reason}-{reason}-True]', "KeyError: 'content'", 179,
                    ['stream_order', 'content', 'finish', 'usage', 'trace_structure'],
                    {'outcome': 'failed', 'symptom': 'missing_terminal_content',
                     'fixture_lines': [['test_chat_google_text_finish_reason_and_usage', 179]]})
           for finish, reason in (('MAX_TOKENS', 'length'), ('SAFETY', 'content_filter'), ('STOP', 'stop'))},
    }
    observed = artifacts['observations.json']
    if (observed['negatives_rejected'] != dict.fromkeys(('changed-list', 'dropped-content', 'missing-vs-null'), True)
            or observed['controls'] != {
                'refresh': [{'changed-list': True}] * 2, 'MAX_TOKENS': [{'dropped-content': True}] * 2,
                'SAFETY': [{}, {}], 'STOP': [{'dropped-content': True}] * 2,
            }
            or set(observed['cases']) != set(cases)):
        return {}
    result = {}
    for name, (case_id, message, line, equal, symptom) in cases.items():
        row = observed['cases'][name]
        if (row['first_event_difference'] is not None or row['first_contract_difference'] is not None
                or row['display_normalized_digest_equal'] is not True or row['outcomes'] != [symptom, symptom]):
            return {}
        result[case_id] = {'message': message, 'line': line, 'equal': equal}
    return result


def _original_symptom(cases, group, name, node):
    if not cases or '/' in group:
        return False
    module = group.replace('.', '/') + '.py'
    entry = cases.get(f'{module}::{name}')
    if not entry or node.get('type') is not None or node.get('message') != entry['message']:
        return False
    kind = entry['message'].partition(':')[0]
    measures = {'AssertionError': {'refresh_at_start', 'narrowing_state', 'listing_membership', 'trace_structure'},
                'KeyError': {'stream_order', 'content', 'finish', 'usage', 'trace_structure'}}
    lines = (node.text or '').rstrip().splitlines()
    return (kind in measures and set(entry.get('equal', [])) == measures[kind] and bool(lines)
            and lines[-1] == f"{module}:{entry['line']}: {kind}"
            and [line.split(None, 1)[1] for line in lines if re.fullmatch(r'E\s+\S.*', line)] == [entry['message']])


def compare_released_cases(baseline: Path, candidate: Path, *, diagnostics: Path | None = None,
                           components: Path | None = None, identity: tuple[str, ...] = (),
                           provenance: dict | None = None) -> dict[str, list[str]]:
    """Compare the complete case inventories; a missing test is not a fix."""
    component_rows = {}
    v4_cases = _v4_diagnostic_cases(identity, provenance)
    listed = v4_cases or _diagnosed_cases(identity)
    matched = {'baseline': set(), 'candidate': set()}

    def observations(report: Path, side: str) -> dict[str, tuple[str, ...]]:
        cases = {}
        try:
            root = ElementTree.parse(report).getroot()
        except (OSError, ElementTree.ParseError) as exc:
            raise QualificationError('unreadable comparison JUnit') from exc
        for case in root.iter('testcase'):
            group, name = case.get('classname'), case.get('name')
            if not group or not name:
                raise QualificationError('unnamed comparison case')
            key = f'{group}::{name}'
            nodes = [n for n in case if n.tag in {'failure', 'error', 'skipped'}]
            if key in cases or len(nodes) > 1:
                raise QualificationError('ambiguous comparison case: ' + key)
            if nodes:
                node = nodes[0]
                if node.tag == 'error':
                    raise QualificationError('collection/setup/teardown error: ' + key)
                if node.tag == 'failure':
                    cases[key] = ('failure', *failure_signature(node))
                    if cases[key][1] == 'exact' and _original_symptom(listed, group, name, node):
                        matched[side].add(key)
                    if components is not None:
                        component_rows.setdefault(digest(key), {})[side] = failure_components(node, group)
                else:
                    cases[key] = ('skipped', digest([node.get('type'), node.get('message')]))
            else:
                cases[key] = ('pass',)
        if not cases:
            raise QualificationError('empty comparison JUnit')
        return cases

    before, after = observations(baseline, 'baseline'), observations(candidate, 'candidate')
    if components is not None:
        components.write_text(json.dumps(component_rows, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    if diagnostics is not None:
        diagnostics.write_text(json.dumps([
            {'case': name, 'baseline': before.get(name), 'candidate': after.get(name)}
            for name in sorted(before.keys() | after.keys())
            if before.get(name) != ('pass',) or after.get(name) != ('pass',)
        ], indent=2) + '\n', encoding='utf-8')
    if before.keys() != after.keys():
        raise QualificationError('different comparison case inventories')
    if v4_cases and any(len(matching) != len(v4_cases) for matching in matched.values()):
        # All four original failures have to be present on both sides; partial
        # matches fall back to the ordinary strict comparison, not this record.
        matched = {'baseline': set(), 'candidate': set()}
    ignored, fixed, regressions, diagnosed = [], [], [], []
    for name in sorted(before):
        if before[name] == after[name]:
            if after[name][0] == 'failure':
                ignored.append(name)
        elif after[name][0] == 'pass':
            if before[name][0] == 'failure':
                fixed.append(name)
        elif name in matched['baseline'] and name in matched['candidate']:
            ignored.append(name)  # All accepted failures, as counted by evidence_problems.
            diagnosed.append(name)
        else:
            regressions.append(name)
    if regressions:
        raise QualificationError('new or changed test outcome: ' + ', '.join(regressions))
    return {'ignored': ignored, 'fixed': fixed, **({'diagnosed': diagnosed} if diagnosed else {})}


# ----- evidence and untrusted rehearsal results ------------------------------


def evidence_problems(
    candidate: Candidate,
    evidence: Sequence[Any],
    *,
    baselines: Mapping[str, str],
    avibe: Mapping[str, ReleasedAvibe],
) -> list[str]:
    """Describe concrete rehearsal observations without granting authority.

    This is reporting data, not a qualification gate. Missing, failed and
    future lifecycle observations stay visible to the owner; only the trusted
    finalizer independently checks the candidate record and exact bytes.
    """

    by_class: dict[str, list[dict[str, Any]]] = {}
    problems: list[str] = []
    for item in evidence:
        if not isinstance(item, dict):
            problems.append("evidence: a document is not an object")
            continue
        kind = item.get("class")
        if not isinstance(kind, str) or kind not in EVIDENCE_CLASSES:
            problems.append("evidence: an unrecognized document class was reported")
            continue
        by_class.setdefault(kind, []).append(item)

    def bound(item: Mapping[str, Any]) -> bool:
        return item.get("manifest_sha256") == candidate.manifest_sha256

    builds = by_class.get("build", [])
    if len(builds) != 1 or not bound(builds[0]) or builds[0].get("reproduced") is not True or (
        builds[0].get("assets") != candidate.identity()["assets"]
    ):
        problems.append("build: no report reproduced the reviewed manifest and its six assets")

    smokes = {item.get("platform"): item for item in by_class.get("platform_smoke", [])}
    for archive in candidate.spec.archives:
        item = smokes.get(archive.platform)
        if (
            item is None
            or not bound(item)
            or item.get("archive_sha256") != archive.sha256
            or item.get("binary_sha256") != archive.binary_sha256
            or item.get("reported_version") != candidate.spec.version
            or item.get("health") != "ok"
        ):
            problems.append(f"platform_smoke: {archive.platform} did not report a passing health check from the reviewed archive")

    compared = {tag: digest for tag, digest in baselines.items() if tag != candidate.asset_release_tag}
    wires = {item.get("baseline_tag"): item for item in by_class.get("hosted_wire", [])}
    for tag, digest in sorted(compared.items()):
        wire = wires.get(tag)
        if wire is None or not bound(wire) or wire.get("baseline_manifest_sha256") != digest or not wire.get("cases"):
            problems.append(f"hosted_wire: no comparison report for {tag}")
        elif wire.get("differences") and tag not in candidate.hosted_wire_changes:
            problems.append(f"hosted_wire: the passthrough differs from {tag} and the record gives no reviewed reason")

    runs = {item.get("role"): item for item in by_class.get("released_avibe_e2e", [])}
    for role in AVIBE_ROLES:
        released, item = avibe.get(role), runs.get(role)
        if released is None:
            problems.append(f"released_avibe_e2e: the {role} Avibe release is unknown")
            continue
        junit = item.get("junit") if item is not None else None
        provenance = item.get("provenance") if item is not None else None
        if (
            item is None
            or not bound(item)
            or not isinstance(provenance, dict)
            or any(not isinstance(provenance.get(field), str) or not provenance[field] for field in E2E_PROVENANCE_FIELDS)
            or item.get("avibe") != released.identity()
            or item.get("imports_from_wheel") is not True
            or item.get("selection") != E2E_SELECTION
            or item.get("scenario_evidence") != "pass"
            or not isinstance(junit, dict)
            or not junit.get("tests")
            or junit.get("failed") != len((item.get('comparison') or {}).get('ignored', []))
        ):
            problems.append(f"released_avibe_e2e: the Model Hub E2E did not report a clean run through the released Avibe {released.version} wheel")
    if role_versions := {role: avibe[role].version for role in AVIBE_ROLES if role in avibe}:
        if role_versions.get("minimum") != candidate.min_avibe_version:
            problems.append("released_avibe_e2e: the minimum role is not the candidate's minimum Avibe")

    # These are intentionally observations only. Their producers arrive with
    # later lifecycle work; their absence cannot make the whole rehearsal an
    # authoritative refusal, and their reported assertions remain untrusted.
    for kind in ("backward_state", "lifecycle"):
        for item in by_class.get(kind, []):
            if not bound(item):
                problems.append(f"{kind}: the report names different candidate bytes")
            elif item.get("result") != "pass":
                problems.append(f"{kind}: the report did not pass")
    return problems


def bundled_evidence_problems(
    candidate: Candidate,
    evidence: Sequence[Any],
    *,
    baselines: Mapping[str, str],
    min_native_responses_tests: int = 9,
) -> list[str]:
    """Validate bundled-pin rehearsal evidence; never eligible for dynamic-channel promotion."""

    by_class: dict[str, list[dict[str, Any]]] = {}
    problems: list[str] = []
    for item in evidence:
        if not isinstance(item, dict):
            problems.append("evidence: a document is not an object")
            continue
        kind = item.get("class")
        if not isinstance(kind, str) or kind not in BUNDLED_EVIDENCE_CLASSES:
            problems.append("evidence: an unrecognized document class was reported")
            continue
        by_class.setdefault(kind, []).append(item)

    def bound(item: Mapping[str, Any]) -> bool:
        return item.get("manifest_sha256") == candidate.manifest_sha256

    builds = by_class.get("build", [])
    if len(builds) != 1 or not bound(builds[0]) or builds[0].get("reproduced") is not True or (
        builds[0].get("assets") != candidate.identity()["assets"]
    ):
        problems.append("build: no report reproduced the reviewed manifest and its six assets")

    smoke_items = by_class.get("platform_smoke", [])
    smokes = {item.get("platform"): item for item in smoke_items}
    if len(smoke_items) != len(smokes):
        problems.append("platform_smoke: duplicate platform reports were recorded")
    for archive in candidate.spec.archives:
        item = smokes.get(archive.platform)
        if (
            item is None
            or not bound(item)
            or item.get("archive_sha256") != archive.sha256
            or item.get("binary_sha256") != archive.binary_sha256
            or item.get("reported_version") != candidate.spec.version
            or item.get("health") != "ok"
        ):
            problems.append(
                f"platform_smoke: {archive.platform} did not report a passing health check from the reviewed archive"
            )

    compared: dict[str, str] = {}
    for tag, digest in baselines.items():
        if tag == candidate.asset_release_tag:
            if digest != candidate.manifest_sha256:
                problems.append(
                    f"hosted_wire: baseline {tag} has different manifest bytes than candidate "
                    f"({digest} != {candidate.manifest_sha256})"
                )
            continue
        compared[tag] = digest
    wire_items = by_class.get("hosted_wire", [])
    wires = {item.get("baseline_tag"): item for item in wire_items}
    if len(wire_items) != len(wires):
        problems.append("hosted_wire: duplicate baseline reports were recorded")
    for tag, digest in sorted(compared.items()):
        wire = wires.get(tag)
        if wire is None or not bound(wire) or wire.get("baseline_manifest_sha256") != digest or not wire.get("cases"):
            problems.append(f"hosted_wire: no comparison report for {tag}")
        elif wire.get("differences") and tag not in candidate.hosted_wire_changes:
            problems.append(f"hosted_wire: the passthrough differs from {tag} and the record gives no reviewed reason")

    native_reports = by_class.get("native_responses", [])
    native = native_reports[0] if len(native_reports) == 1 else None
    junit = native.get("junit") if isinstance(native, dict) else None
    if (
        native is None
        or not bound(native)
        or not isinstance(junit, dict)
        or type(junit.get("tests")) is not int
        or junit["tests"] < min_native_responses_tests
        or junit.get("failed") != 0
        or junit.get("skipped") != 0
    ):
        problems.append(
            f"native_responses: no clean loopback report with at least {min_native_responses_tests} passing cases"
        )
    return problems


def build_bundled_rehearsal(
    candidate: Candidate,
    evidence: Sequence[Any],
    *,
    baselines: Mapping[str, str],
    run_id: int,
    run_attempt: int,
    head_sha: str,
    min_native_responses_tests: int = 9,
) -> dict[str, Any]:
    """Assemble a bundled-pin rehearsal record; structurally ineligible for dynamic-channel promotion."""

    observations = bundled_evidence_problems(
        candidate,
        evidence,
        baselines=baselines,
        min_native_responses_tests=min_native_responses_tests,
    )
    return {
        "schema_version": 1,
        "result": BUNDLED_RESULT_NAME,
        "scope": "bundled_pin",
        "channel_eligible": False,
        "repository": REPOSITORY,
        "workflow_path": BUNDLED_QUALIFICATION_WORKFLOW_PATH,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head_sha": head_sha,
        "candidate": candidate.identity(),
        "baselines": dict(sorted(baselines.items())),
        "evidence": list(evidence),
        "observations": observations,
    }


def required_rehearsal_job_names(
    *,
    avibe_roles: Sequence[str] = AVIBE_ROLES,
    include_resolve_context: bool = True,
    include_build_targets: bool = True,
) -> frozenset[str]:
    """Exact GitHub Actions job names that must succeed for a channel-eligible rehearsal."""

    names = {
        "build",
        *(f"platform-smoke ({platform})" for platform in EXPECTED_PLATFORMS),
        "hosted-wire",
        *(f"released-avibe-e2e ({role})" for role in avibe_roles),
        RESULT_NAME,
    }
    if include_resolve_context:
        names.add("resolve-context")
    if include_build_targets:
        names.update(f"build-target ({platform})" for platform in EXPECTED_PLATFORMS)
    return frozenset(names)


def build_untrusted_rehearsal(
    candidate: Candidate,
    evidence: Sequence[Any],
    *,
    baselines: Mapping[str, str],
    avibe: Mapping[str, ReleasedAvibe],
    run_id: int,
    run_attempt: int,
    head_sha: str,
    harness_sha256: str,
    jobs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build the owner-facing informational result without qualifying anything."""

    observations = evidence_problems(candidate, evidence, baselines=baselines, avibe=avibe)
    return {
        "schema_version": 2,
        "result": RESULT_NAME,
        "repository": REPOSITORY,
        "workflow_path": QUALIFICATION_WORKFLOW_PATH,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head_sha": head_sha,
        "harness_sha256": harness_sha256,
        "candidate": candidate.identity(),
        "baselines": dict(sorted(baselines.items())),
        "avibe": {role: avibe[role].identity() for role in AVIBE_ROLES if role in avibe},
        "evidence": list(evidence),
        "observations": observations,
        "jobs": [dict(job) for job in jobs],
    }

def run_identity_problems(result: Mapping[str, Any], *, api: Callable[[str], Any],
                          reviewed_revision: str | None = None,
                          avibe_roles: Sequence[str] = AVIBE_ROLES) -> list[str]:
    """Check the rehearsal's run identity without treating job output as proof."""

    run_id, attempt = result.get("run_id"), result.get("run_attempt")
    if type(run_id) is not int or type(attempt) is not int:
        return ["the rehearsal names no run"]
    path = f"/repos/{REPOSITORY}/actions/runs/{run_id}"
    run = api(f"{path}/attempts/{attempt}" if reviewed_revision else path)
    if not isinstance(run, dict):
        return ["GitHub has no such rehearsal run"]
    expected = {
        "id": run_id,
        "run_attempt": attempt,
        "path": QUALIFICATION_WORKFLOW_PATH,
        "event": "workflow_dispatch",
        "head_sha": reviewed_revision or result.get("head_sha"),
    }
    if reviewed_revision is None:
        expected['head_branch'] = DEFAULT_BRANCH
    elif result.get('head_sha') != reviewed_revision:
        return ['the rehearsal artifact is not from the reviewed revision']
    problems = [
        f"the run's {field} is {run.get(field)!r}, not {value!r}"
        for field, value in expected.items()
        if run.get(field) != value
    ]
    if run.get("status") != "completed":
        problems.append(f"the rehearsal run is not complete: {run.get('status')!r}")
    if run.get("conclusion") not in {"success", "failure"}:
        problems.append(f"the rehearsal run has no usable conclusion: {run.get('conclusion')!r}")
    for field in ("repository", "head_repository"):
        if (run.get(field) or {}).get("full_name") != REPOSITORY:
            problems.append(f"the run's {field} is not {REPOSITORY}")
    head_sha = run.get("head_sha")
    if not isinstance(head_sha, str) or _COMMIT_RE.fullmatch(head_sha) is None:
        return problems + ["the run names no commit"]
    if reviewed_revision is None:
        comparison = api(f"/repos/{REPOSITORY}/compare/{head_sha}...{DEFAULT_BRANCH}")
        if not isinstance(comparison, dict) or comparison.get("status") not in {"ahead", "identical"}:
            problems.append(f"the run's commit is not on {DEFAULT_BRANCH}")
    elif run.get('conclusion') != 'success':
        problems.append('the designated rehearsal attempt did not succeed')
    listing = api(f"/repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = listing.get("jobs") if isinstance(listing, dict) else None
    if not isinstance(jobs, list) or not isinstance(listing.get("total_count"), int) or listing["total_count"] != len(jobs):
        problems.append("the rehearsal's jobs cannot be read completely")
    else:
        seen_jobs: dict[str, list[Any]] = {}
        for job in jobs:
            if not isinstance(job, dict) or not isinstance(job.get("name"), str):
                problems.append("the rehearsal has an unreadable job result")
                continue
            name = job["name"]
            if job.get("status") != "completed":
                problems.append(f"job {name!r} is not complete")
            conclusion = job.get("conclusion")
            seen_jobs.setdefault(name, []).append(conclusion)
            if reviewed_revision is not None and conclusion != "success":
                problems.append(f"job {name!r} did not succeed: {conclusion!r}")
        if reviewed_revision is not None:
            is_legacy_frozen = reviewed_revision in FROZEN_HARNESS_FILES
            expected_jobs = required_rehearsal_job_names(
                avibe_roles=avibe_roles,
                include_resolve_context=not is_legacy_frozen,
                include_build_targets=not is_legacy_frozen,
            )
            for required in sorted(expected_jobs):
                conclusions = seen_jobs.get(required)
                if not conclusions:
                    problems.append(f"mandatory job {required!r} is missing from the rehearsal attempt")
                elif len(conclusions) != 1:
                    problems.append(f"mandatory job {required!r} appeared more than once")
    return problems


def verify_untrusted_rehearsal(
    result: Any,
    *,
    candidate: Candidate,
    api: Callable[[str], Any],
    harness_sha256: str,
    baselines: Mapping[str, str],
    avibe: Mapping[str, ReleasedAvibe] | None = None,
    reviewed_revision: str | None = None,
) -> None:
    """Validate trusted context and bytes; never authorize from rehearsal claims."""

    if not isinstance(result, dict) or result.get("schema_version") != 2 or result.get("result") != RESULT_NAME:
        raise QualificationError("the result is not an untrusted_rehearsal")
    problems = run_identity_problems(result, api=api, reviewed_revision=reviewed_revision)
    if result.get("repository") != REPOSITORY or result.get("workflow_path") != QUALIFICATION_WORKFLOW_PATH:
        problems.append("the rehearsal is for another repository or workflow")
    if result.get("candidate") != candidate.identity():
        problems.append("the rehearsal is for other candidate bytes than the reviewed record")
    if result.get("harness_sha256") != harness_sha256:
        problems.append("the rehearsal used a different harness than the trusted checkout")
    if result.get("baselines") != dict(sorted(baselines.items())):
        problems.append("the rehearsal baseline context is stale or incomplete")
    if avibe is None:
        avibe = {
            "minimum": resolve_released_avibe(candidate.min_avibe_version, api),
            "current_stable": resolve_released_avibe(current_stable_avibe(api), api),
        }
    expected_avibe = {role: avibe[role].identity() for role in AVIBE_ROLES if role in avibe}
    if result.get("avibe") != expected_avibe:
        problems.append("the rehearsal Avibe role context is stale or incomplete")
    evidence = result.get("evidence")
    if not isinstance(evidence, list):
        problems.append("the rehearsal evidence is not a list")
    else:
        for item in evidence:
            if not isinstance(item, dict):
                problems.append("the rehearsal contains a non-object report")
            elif "manifest_sha256" in item and item.get("manifest_sha256") != candidate.manifest_sha256:
                problems.append("the rehearsal contains a report for different candidate bytes")
    if reviewed_revision is not None:
        if result.get("observations") != []:
            problems.append("the rehearsal recorded unresolved observations")
        if isinstance(evidence, list):
            ev_problems = evidence_problems(candidate, evidence, baselines=baselines, avibe=avibe)
            if ev_problems:
                problems.append("the rehearsal evidence is incomplete or failing: " + "; ".join(ev_problems))
    if problems:
        raise QualificationError("the untrusted rehearsal cannot be used: " + "; ".join(problems))

# ----- evidence producers ----------------------------------------------------


def _guard():
    try:
        from scripts import model_hub_engine_release_guard as guard
    except ModuleNotFoundError as exc:
        if exc.name != "scripts":
            raise
        import model_hub_engine_release_guard as guard
    return guard


def verified_assets(candidate_dir: Path, asset_dir: Path) -> Candidate:
    """Require ``asset_dir`` to be exactly the candidate's publishable asset set."""

    candidate = load_candidate(candidate_dir)
    guard = _guard()
    try:
        guard.verify_release_assets(candidate_dir / MANIFEST_FILE, asset_dir)
    except guard.ReleaseGuardError as exc:
        raise QualificationError(f"the assets are not the reviewed candidate: {exc}") from exc
    return candidate


def require_published(candidate_dir: Path, work: Path) -> None:
    """Require the release and its mirror to serve exactly the candidate's asset set.

    Clients try the mirror first and fall back to the release, checking the
    same pinned digests either way, so both must hold every byte before an
    index may name the release.
    """

    candidate = load_candidate(candidate_dir)
    guard = _guard()
    manifest = candidate_dir / MANIFEST_FILE
    sizes = {archive.name: archive.size for archive in candidate.spec.archives}
    try:
        guard.fetch_release_assets(manifest, work / "release")
        mirror = work / "mirror"
        mirror.mkdir(parents=True)
        for name in sorted(candidate.spec.expected_asset_names):
            guard._download(
                f"{MIRROR_RELEASE_ROOT}/{candidate.asset_release_tag}/{name}",
                mirror / name,
                max_bytes=sizes.get(name, channel.MAX_MANIFEST_BYTES),
            )
        guard.verify_release_assets(manifest, mirror)
    except guard.ReleaseGuardError as exc:
        raise QualificationError(f"the release is not fully published and mirrored: {exc}") from exc


def build_evidence(candidate_dir: Path, asset_dir: Path) -> dict[str, Any]:
    candidate = verified_assets(candidate_dir, asset_dir)
    return {
        "class": "build",
        "manifest_sha256": candidate.manifest_sha256,
        "assets": candidate.identity()["assets"],
        "reproduced": True,
    }


def native_responses_evidence(candidate: Candidate, junit: Path, *, min_tests: int = 9) -> dict[str, Any]:
    summary = require_junit_all_passed(junit, min_tests=min_tests)
    return {
        "class": "native_responses",
        "manifest_sha256": candidate.manifest_sha256,
        "junit": summary,
        "min_tests": min_tests,
    }


def write_local_manifest(manifest_path: Path, asset_dir: Path, platform: str, output: Path) -> ReleaseSpec:
    """Write a copy of a manifest whose ``platform`` asset is read from ``asset_dir``.

    The directory must be exactly the manifest's publishable asset set, so the
    local file is the pinned archive. Only the URL changes; the size and
    digests the installer checks stay the manifest's.
    """

    guard = _guard()
    try:
        spec = guard.verify_release_assets(manifest_path, asset_dir)
    except guard.ReleaseGuardError as exc:
        raise QualificationError(f"the assets are not the manifest's: {exc}") from exc
    archive = spec.archive_for(platform)
    if archive is None:
        raise QualificationError(f"the manifest has no {platform} asset")
    manifest = json.loads(spec.manifest_bytes)
    for asset in manifest["assets"]:
        if asset["platform"] == platform:
            asset["url"] = (asset_dir.resolve() / archive.name).as_uri()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest), encoding="utf-8")
    return spec


def platform_smoke_evidence(candidate_dir: Path, asset_dir: Path, work: Path) -> dict[str, Any]:
    """Install this host's archive from disk, start it, and require Avibe's health check.

    The engine runs from an isolated runtime and state directory on loopback,
    with no source configured and no credential. Installing verifies the
    archive and binary digests and that the binary reports the manifest's
    version; the supervisor's start is the health check Avibe applies.
    """

    candidate = verified_assets(candidate_dir, asset_dir)
    from vibe.model_hub_runtime.installer import EngineRuntimeManager
    from vibe.model_hub_runtime.state import EngineStateStore
    from vibe.model_hub_runtime.supervisor import EngineSupervisor

    work.mkdir(parents=True, exist_ok=True)
    probe = EngineRuntimeManager(runtime_dir=work / "probe", offline=True)
    archive = candidate.spec.archive_for(probe.host_platform())
    if archive is None:
        raise QualificationError("the candidate has no asset for this host")
    # The one archive this host installs, read from the verified directory.
    local_manifest = work / "local-manifest.json"
    write_local_manifest(candidate_dir / MANIFEST_FILE, asset_dir, archive.platform, local_manifest)

    manager = EngineRuntimeManager(runtime_dir=work / "engine", manifest_path=local_manifest, offline=False)
    installed = manager.ensure()
    if not installed.get("ok") or installed.get("platform") != archive.platform:
        raise QualificationError(f"the candidate did not install: {installed.get('reason')}")
    supervisor = EngineSupervisor(installer=manager, state_store=EngineStateStore(work / "state"))
    try:
        supervisor.ensure_running()
    except Exception as exc:  # noqa: BLE001 - any start failure is a failed smoke
        raise QualificationError(f"the candidate did not start and pass health: {exc}") from exc
    finally:
        supervisor.stop()
    return {
        "class": "platform_smoke",
        "manifest_sha256": candidate.manifest_sha256,
        "platform": archive.platform,
        "archive_sha256": archive.sha256,
        "binary_sha256": archive.binary_sha256,
        "reported_version": installed.get("version"),
        "health": "ok",
    }


def _require_provenance(provenance: Any) -> dict[str, str]:
    if not isinstance(provenance, dict) or any(
        not isinstance(provenance.get(field), str) or not provenance[field] for field in E2E_PROVENANCE_FIELDS
    ):
        raise QualificationError(f"the run must record {', '.join(E2E_PROVENANCE_FIELDS)}")
    return {field: provenance[field] for field in E2E_PROVENANCE_FIELDS}


def _run_facts(
    *, version: str, wheel: Path, wheel_sha256: str, environment: Path, harness: Path, origins_dir: Path,
    provenance: Any,
) -> tuple[dict[str, str], list[ProcessOrigins], list[str]]:
    """What a released-wheel run was made of, and why it does not count if it does not."""

    recorded = _require_provenance(provenance)
    problems = []
    if not wheel.is_file() or _sha256(wheel) != wheel_sha256:
        problems.append(f"{wheel.name} is not the published wheel")
    try:
        with zipfile.ZipFile(wheel) as archive:
            entry = archive.read(WHEEL_SERVICE_ENTRY)
    except (OSError, KeyError, zipfile.BadZipFile):
        entry = None
    if entry is None or not (harness / "main.py").is_file() or (harness / "main.py").read_bytes() != entry:
        problems.append("the harness does not start the service from the wheel's own entry script")
    if recorded["tests_sha256"] != tree_digest(harness / "tests"):
        problems.append("the tests that ran are not the tests that were recorded")
    processes = read_origin_logs(origins_dir)
    problems += origin_problems(processes, environment=environment, version=version, harness=harness)
    return recorded, processes, problems


def released_e2e_evidence(
    candidate: Candidate,
    *,
    role: str,
    released: ReleasedAvibe,
    wheel: Path,
    environment: Path,
    harness: Path,
    origins_dir: Path,
    junit: Path,
    scenario_evidence_passed: bool,
    provenance: Any,
) -> dict[str, Any]:
    if role not in AVIBE_ROLES:
        raise QualificationError(f"unknown Avibe role {role}")
    if not wheel.is_file() or wheel.stat().st_size != released.wheel_size:
        raise QualificationError(f"{wheel.name} is not the wheel GitHub published for Avibe {released.version}")
    recorded, processes, problems = _run_facts(
        version=released.version, wheel=wheel, wheel_sha256=released.wheel_sha256, environment=environment,
        harness=harness, origins_dir=origins_dir, provenance=provenance,
    )
    if problems:
        raise QualificationError("the run did not test the released wheel: " + "; ".join(problems))
    return {
        "class": "released_avibe_e2e",
        "manifest_sha256": candidate.manifest_sha256,
        "role": role,
        "avibe": released.identity(),
        "imports_from_wheel": True,
        "origins": origin_summary(processes, harness),
        "provenance": recorded,
        "selection": E2E_SELECTION,
        "junit": junit_summary(junit),
        "scenario_evidence": "pass" if scenario_evidence_passed else "fail",
    }


def rehearsal_record(
    *,
    tag: str,
    tag_commit: str,
    version: str,
    wheel: Path,
    wheel_sha256: str,
    environment: Path,
    harness: Path,
    origins_dir: Path,
    junit: Path,
    provenance: Any,
) -> tuple[dict[str, Any], list[str]]:
    """Describe a rehearsal of the released-wheel harness, and what is wrong with it.

    A rehearsal exercises the harness against some published wheel, a release
    candidate included. Its record is not evidence: it has its own class, which
    an untrusted rehearsal result, so nothing rehearsed can authorize an engine.
    """

    recorded, processes, problems = _run_facts(
        version=version, wheel=wheel, wheel_sha256=wheel_sha256, environment=environment, harness=harness,
        origins_dir=origins_dir, provenance=provenance,
    )
    summary = junit_summary(junit)
    record = {
        "class": "rehearsal",
        "tag": tag,
        "tag_commit": tag_commit,
        "wheel": {"name": wheel.name, "sha256": wheel_sha256},
        "harness_sha256": harness_digest(),
        "provenance": recorded,
        "origins": origin_summary(processes, harness),
        "selection": E2E_SELECTION,
        "junit": summary,
        "failing": junit_failures(junit),
        "harness_problems": problems,
    }
    return record, problems


def junit_failures(report: Path) -> list[str]:
    """The cases a JUnit report records as failed or errored."""

    try:
        cases = list(ElementTree.parse(report).getroot().iter("testcase"))
    except (OSError, ElementTree.ParseError) as exc:
        raise QualificationError("the test run left no readable report") from exc
    return sorted(
        f"{case.get('classname')}::{case.get('name')}"
        for case in cases
        if case.find("failure") is not None or case.find("error") is not None
    )


# ----- command line ----------------------------------------------------------


def _api(token: str | None) -> Callable[[str], Any]:
    try:
        from scripts.model_hub_engine_channel import ProducerError, github_api
    except ModuleNotFoundError as exc:
        if exc.name != "scripts":
            raise
        from model_hub_engine_channel import ProducerError, github_api

    def call(path: str) -> Any:
        try:
            return github_api(path, token=token)
        except ProducerError as exc:
            raise QualificationError(str(exc)) from exc

    return call


def _load_released(path: Path) -> ReleasedAvibe:
    record = _read_json(path)
    try:
        return ReleasedAvibe(**record)
    except TypeError as exc:
        raise QualificationError(f"{path.name} is not a released Avibe record") from exc


def collect_evidence(directory: Path, *, prefix: str = EVIDENCE_ARTIFACT_PREFIX) -> list[dict[str, Any]]:
    """Read bounded JSON reports as untrusted data, never as executable input.

    Artifact and producer names are not authentication. The trusted workflow
    supplies the run identity and independently verifies candidate bytes; this
    function only rejects unsafe paths, malformed JSON and oversized report
    sets. Missing reports remain missing in the resulting rehearsal.
    """

    if not directory.is_dir():
        return []
    entries = sorted(directory.iterdir())
    if len(entries) > MAX_EVIDENCE_ARTIFACTS:
        raise QualificationError("the rehearsal contains too many evidence artifacts")
    evidence: list[dict[str, Any]] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir() or not entry.name.startswith(prefix):
            raise QualificationError(f"{entry.name} is not an untrusted rehearsal evidence artifact")
        files = sorted(entry.iterdir())
        if len(files) > MAX_EVIDENCE_REPORTS:
            raise QualificationError(f"{entry.name} contains too many reports")
        for path in files:
            if path.is_symlink() or not path.is_file() or path.suffix != ".json":
                raise QualificationError(f"{entry.name} contains a non-JSON report")
            if path.stat().st_size > MAX_EVIDENCE_REPORT_BYTES:
                raise QualificationError(f"{path.name} is too large to parse safely")
            document = _read_json(path)
            if not isinstance(document, dict):
                raise QualificationError(f"{path.name} is not a JSON report object")
            # Keep the source location as diagnostic metadata. Never trust a
            # candidate-provided producer/job field for authorization.
            evidence.append({**document, "source_artifact": entry.name, "source_file": path.name})
    return evidence


def trusted_released_context(
    candidate: Candidate,
    *,
    api: Callable[[str], Any],
    output_dir: Path,
) -> dict[str, ReleasedAvibe]:
    """Resolve and inspect current released wheels without executing them.

    This is the trusted prepare boundary's source for role identities and
    bundled engine manifests. It reads only immutable GitHub release metadata
    and wheel bytes, verifies the recorded size and SHA-256, and reads the
    packaged manifest as ZIP data. It never installs, imports or runs a wheel.
    """

    from scripts.release_asset_download import download_to_path

    output_dir.mkdir(parents=True, exist_ok=True)
    versions = {
        "minimum": candidate.min_avibe_version,
        "current_stable": current_stable_avibe(api),
    }
    resolved: dict[str, ReleasedAvibe] = {}
    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        wheel_dir = Path(temporary)
        for role, version in versions.items():
            released = resolve_released_avibe(version, api)
            wheel = wheel_dir / released.wheel_name
            download_to_path(released.wheel_url, wheel, max_bytes=released.wheel_size)
            if not wheel.is_file() or wheel.stat().st_size != released.wheel_size:
                raise QualificationError(f"{wheel.name} changed size after GitHub resolution")
            if _sha256(wheel) != released.wheel_sha256:
                raise QualificationError(f"{wheel.name} changed bytes after GitHub resolution")
            manifest = bundled_engine_manifest(wheel)
            try:
                parse_release_manifest(manifest)
            except EngineManifestError as exc:
                raise QualificationError(f"{wheel.name} packages an invalid engine manifest") from exc
            (output_dir / f"{role}.json").write_text(
                json.dumps(released.__dict__, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            (output_dir / f"bundled-manifest-{role}.json").write_bytes(manifest)
            resolved[role] = released
    return resolved


def _load_released_directory(directory: Path) -> dict[str, ReleasedAvibe]:
    if not directory.is_dir():
        return {}
    result: dict[str, ReleasedAvibe] = {}
    for path in sorted(directory.glob("*.json")):
        role = path.stem
        if role not in AVIBE_ROLES:
            continue
        if path.is_symlink() or not path.is_file():
            raise QualificationError(f"{path.name} is not a released Avibe record")
        record = _load_released(path)
        result[role] = record
    return result


def build_untrusted_from_directory(
    candidate: Candidate,
    *,
    evidence_dir: Path,
    released_dir: Path,
    baselines: Mapping[str, str],
    run_id: int,
    run_attempt: int,
    head_sha: str,
    harness_sha256: str,
) -> dict[str, Any]:
    return build_untrusted_rehearsal(
        candidate,
        collect_evidence(evidence_dir),
        baselines=baselines,
        avibe=_load_released_directory(released_dir),
        run_id=run_id,
        run_attempt=run_attempt,
        head_sha=head_sha,
        harness_sha256=harness_sha256,
    )

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str, *, candidate: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        if candidate:
            sub.add_argument("--candidate-dir", type=Path, required=True)
        return sub

    command("candidate", "Validate a reviewed candidate record.")
    command("harness-digest", "Print the digest of the qualification harness.", candidate=False)

    build = command("evidence-build", "Record that a rebuild reproduced the reviewed assets.")
    build.add_argument("--asset-dir", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)

    smoke = command("evidence-smoke", "Start this host's archive and record its health.")
    smoke.add_argument("--asset-dir", type=Path, required=True)
    smoke.add_argument("--work-dir", type=Path, required=True)
    smoke.add_argument("--output", type=Path, required=True)

    released = command("released-avibe", "Resolve a released Avibe wheel for one role.")
    released.add_argument("--role", required=True, choices=AVIBE_ROLES)
    released.add_argument("--output", type=Path, required=True)

    bundled = command("bundled-manifest", "Extract the engine manifest a released wheel packages.", candidate=False)
    bundled.add_argument("--wheel", type=Path, required=True)
    bundled.add_argument("--output", type=Path, required=True)

    harness = command("prepare-harness", "Lay out a released tag's tests without product packages.", candidate=False)
    harness.add_argument("--source", type=Path, required=True)
    harness.add_argument("--wheel", type=Path, required=True)
    harness.add_argument("--output", type=Path, required=True)

    e2e = command("evidence-released-e2e", "Record an E2E run driven through a released wheel.")
    e2e.add_argument("--role", required=True, choices=AVIBE_ROLES)
    e2e.add_argument("--released", type=Path, required=True)
    e2e.add_argument("--wheel", type=Path, required=True)
    e2e.add_argument("--environment", type=Path, required=True)
    e2e.add_argument("--harness", type=Path, required=True)
    e2e.add_argument("--origins-dir", type=Path, required=True)
    e2e.add_argument("--junit", type=Path, required=True)
    e2e.add_argument("--comparison", type=Path)
    e2e.add_argument("--provenance", type=Path, required=True)
    e2e.add_argument("--scenario-evidence", required=True, choices=["pass", "fail"])
    e2e.add_argument("--output", type=Path, required=True)

    recorder = command("install-origin-recorder", "Log every process's Avibe imports in an environment.", candidate=False)
    recorder.add_argument("--environment", type=Path, required=True)
    recorder.add_argument("--output-dir", type=Path, required=True)

    local = command("local-manifest", "Point one platform's asset of a manifest at a verified local file.", candidate=False)
    local.add_argument("--manifest", type=Path, required=True)
    local.add_argument("--asset-dir", type=Path, required=True)
    local.add_argument("--platform", default="linux-amd64")
    local.add_argument("--output", type=Path, required=True)

    check_junit = command("check-junit", "Require every recorded JUnit case to pass with zero skips.", candidate=False)
    check_junit.add_argument("--junit", type=Path, required=True)
    check_junit.add_argument("--min-tests", type=int, default=1)

    compare = command("compare-released", "Require no new released-wheel case failures.", candidate=False)
    for side in ("baseline", "candidate"):
        compare.add_argument(f"--{side}", type=Path, required=True)
        compare.add_argument(f"--{side}-exit", type=int, choices=(0, 1), required=True)
    compare.add_argument('--role', choices=AVIBE_ROLES)
    compare.add_argument('--released', type=Path)
    compare.add_argument('--wheel', type=Path)
    compare.add_argument('--candidate-manifest', type=Path)
    compare.add_argument('--provenance', type=Path, help='Matched baseline and candidate released-test provenance.')
    compare.add_argument("--components", type=Path)
    compare.add_argument("--diagnostics", type=Path)
    compare.add_argument("--output", type=Path, required=True)

    digest = command("tree-digest", "Print the digest of a directory tree.", candidate=False)
    digest.add_argument("--root", type=Path, required=True)

    rehearsal = command("rehearsal-record", "Describe a harness rehearsal. It is not evidence.", candidate=False)
    rehearsal.add_argument("--tag", required=True)
    rehearsal.add_argument("--tag-commit", required=True)
    rehearsal.add_argument("--version", required=True)
    rehearsal.add_argument("--wheel", type=Path, required=True)
    rehearsal.add_argument("--wheel-sha256", required=True)
    rehearsal.add_argument("--environment", type=Path, required=True)
    rehearsal.add_argument("--harness", type=Path, required=True)
    rehearsal.add_argument("--origins-dir", type=Path, required=True)
    rehearsal.add_argument("--junit", type=Path, required=True)
    rehearsal.add_argument("--provenance", type=Path, required=True)
    rehearsal.add_argument("--require-pass", action="store_true", help="also fail when a test failed")
    rehearsal.add_argument("--output", type=Path, required=True)

    trusted_context = command(
        "trusted-released-context", "Resolve current released Avibe wheels and inspect their bundled manifests."
    )
    trusted_context.add_argument("--output-dir", type=Path, required=True)

    available = command("availability", "Require the release and its mirror to serve the candidate.")
    available.add_argument("--work-dir", type=Path, required=True)

    rehearsal_result = command("untrusted-rehearsal", "Assemble an informational untrusted_rehearsal result.")
    rehearsal_result.add_argument("--evidence-dir", type=Path, required=True)
    rehearsal_result.add_argument("--released-dir", type=Path, required=True)
    rehearsal_result.add_argument("--baselines", type=Path, required=True)
    rehearsal_result.add_argument("--run-id", type=int, required=True)
    rehearsal_result.add_argument("--run-attempt", type=int, required=True)
    rehearsal_result.add_argument("--head-sha", required=True)
    rehearsal_result.add_argument("--output", type=Path, required=True)

    native_resp = command(
        "evidence-native-responses",
        "Require every native Responses loopback case to pass and record candidate-bound evidence.",
    )
    native_resp.add_argument("--junit", type=Path, required=True)
    native_resp.add_argument("--min-tests", type=int, default=9)
    native_resp.add_argument("--output", type=Path, required=True)

    bundled_result = command(
        "assemble-bundled-rehearsal",
        "Assemble and verify a bundled-pin rehearsal record (not eligible for dynamic-channel promotion).",
    )
    bundled_result.add_argument("--evidence-dir", type=Path, required=True)
    bundled_result.add_argument("--baselines", type=Path, required=True)
    bundled_result.add_argument("--run-id", type=int, required=True)
    bundled_result.add_argument("--run-attempt", type=int, required=True)
    bundled_result.add_argument("--head-sha", required=True)
    bundled_result.add_argument("--min-native-responses-tests", type=int, default=9)
    bundled_result.add_argument("--output", type=Path, required=True)

    verify = command("verify-untrusted-rehearsal", "Check trusted run identity and bytes without authorizing promotion.")
    verify.add_argument("--baselines", type=Path, required=True, help="JSON object: release tag to manifest SHA-256")
    verify.add_argument("--rehearsal", type=Path, required=True)
    verify.add_argument("--released-dir", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    try:
        if args.command == "harness-digest":
            print(harness_digest())
            return 0
        if args.command == "bundled-manifest":
            args.output.write_bytes(bundled_engine_manifest(args.wheel))
            return 0
        if args.command == "prepare-harness":
            prepare_harness(args.source, args.wheel, args.output)
            return 0
        if args.command == "install-origin-recorder":
            install_origin_recorder(args.environment, args.output_dir)
            return 0
        if args.command == "tree-digest":
            print(tree_digest(args.root))
            return 0
        if args.command == "compare-released":
            for report, code in ((args.baseline, args.baseline_exit), (args.candidate, args.candidate_exit)):
                if code != int(junit_summary(report)['failed'] > 0):
                    raise QualificationError('pytest exit code disagrees with recorded test outcomes')
            identity = ()
            context = (args.role, args.released, args.wheel, args.candidate_manifest)
            if any(context):
                if not all(context):
                    raise QualificationError('incomplete comparison identity')
                released = _load_released(args.released)
                if args.wheel.name != released.wheel_name or _sha256(args.wheel) != released.wheel_sha256:
                    raise QualificationError('comparison wheel differs from release record')
                identity = (args.role, released.version, released.wheel_sha256,
                            _sha256(REPO_ROOT / 'vibe/model_hub_runtime/cliproxyapi_manifest.json'),
                            _sha256(args.candidate_manifest))
            delta = compare_released_cases(args.baseline, args.candidate, diagnostics=args.diagnostics,
                                           components=args.components, identity=identity,
                                           provenance=_read_json(args.provenance) if args.provenance else None)
            args.output.write_text(json.dumps(delta, indent=2) + '\n', encoding='utf-8')
            summary = os.environ.get('GITHUB_STEP_SUMMARY')
            if summary:
                from html import escape
                with open(summary, 'a', encoding='utf-8') as out:
                    print('### Identical pinned-engine failures ignored', file=out)
                    diagnosed = delta.get('diagnosed', [])
                    exact = [name for name in delta['ignored'] if name not in diagnosed]
                    print('<pre>' + escape('\n'.join(exact) or '(none)') + '</pre>', file=out)
                    if diagnosed:
                        print('### Different failure text accepted by reviewed diagnostic', file=out)
                        print('<pre>' + escape('\n'.join(diagnosed)) + '</pre>', file=out)
            return 0
        if args.command == "local-manifest":
            write_local_manifest(args.manifest, args.asset_dir, args.platform, args.output)
            return 0
        if args.command == "check-junit":
            print(json.dumps(require_junit_all_passed(args.junit, min_tests=args.min_tests), sort_keys=True))
            return 0
        if args.command == "rehearsal-record":
            record, problems = rehearsal_record(
                tag=args.tag, tag_commit=args.tag_commit, version=args.version, wheel=args.wheel,
                wheel_sha256=args.wheel_sha256, environment=args.environment, harness=args.harness,
                origins_dir=args.origins_dir, junit=args.junit, provenance=_read_json(args.provenance),
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(json.dumps({key: record[key] for key in ("class", "tag", "junit", "origins", "harness_problems")}))
            if problems:
                raise QualificationError("the rehearsal did not test the released wheel: " + "; ".join(problems))
            if args.require_pass and (record["junit"]["failed"] or not record["junit"]["tests"]):
                raise QualificationError(f"{record['junit']['failed']} rehearsed cases failed: {record['failing'][:10]}")
            return 0

        candidate = load_candidate(args.candidate_dir)
        result: Any = candidate.identity()
        if args.command == "evidence-build":
            result = build_evidence(args.candidate_dir, args.asset_dir)
        elif args.command == "availability":
            require_published(args.candidate_dir, args.work_dir)
        elif args.command == "trusted-released-context":
            result = {
                role: released.identity()
                for role, released in trusted_released_context(
                    candidate, api=_api(token), output_dir=args.output_dir
                ).items()
            }
        elif args.command == "evidence-smoke":
            result = platform_smoke_evidence(args.candidate_dir, args.asset_dir, args.work_dir)
        elif args.command == "evidence-native-responses":
            result = native_responses_evidence(candidate, args.junit, min_tests=args.min_tests)
        elif args.command == "assemble-bundled-rehearsal":
            baselines = _read_json(args.baselines)
            if not isinstance(baselines, dict) or not all(
                isinstance(tag, str) and isinstance(digest, str) for tag, digest in baselines.items()
            ):
                raise QualificationError("baselines maps a release tag to a manifest SHA-256")
            result = build_bundled_rehearsal(
                candidate,
                collect_evidence(args.evidence_dir, prefix=BUNDLED_EVIDENCE_ARTIFACT_PREFIX),
                baselines=baselines,
                run_id=args.run_id,
                run_attempt=args.run_attempt,
                head_sha=args.head_sha,
                min_native_responses_tests=args.min_native_responses_tests,
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            if result["observations"]:
                raise QualificationError("bundled-pin rehearsal failed: " + "; ".join(result["observations"]))
            return 0
        elif args.command == "released-avibe":
            api = _api(token)
            version = candidate.min_avibe_version if args.role == "minimum" else current_stable_avibe(api)
            result = resolve_released_avibe(version, api).__dict__
        elif args.command == "evidence-released-e2e":
            result = released_e2e_evidence(
                candidate,
                role=args.role,
                released=_load_released(args.released),
                wheel=args.wheel,
                environment=args.environment,
                harness=args.harness,
                origins_dir=args.origins_dir,
                junit=args.junit,
                scenario_evidence_passed=args.scenario_evidence == "pass",
                provenance=_read_json(args.provenance),
            )
            if args.comparison:
                result['comparison'] = _read_json(args.comparison)
        elif args.command in {"untrusted-rehearsal", "verify-untrusted-rehearsal"}:
            baselines = _read_json(args.baselines)
            if not isinstance(baselines, dict) or not all(
                isinstance(tag, str) and isinstance(digest, str) for tag, digest in baselines.items()
            ):
                raise QualificationError("baselines maps a release tag to a manifest SHA-256")
            if args.command == "untrusted-rehearsal":
                result = build_untrusted_from_directory(
                    candidate,
                    evidence_dir=args.evidence_dir,
                    released_dir=args.released_dir,
                    baselines=baselines,
                    run_id=args.run_id,
                    run_attempt=args.run_attempt,
                    head_sha=args.head_sha,
                    harness_sha256=harness_digest(),
                )
            else:
                trusted_avibe = _load_released_directory(args.released_dir)
                if set(trusted_avibe) != set(AVIBE_ROLES):
                    raise QualificationError("trusted released Avibe context is missing a role")
                verify_untrusted_rehearsal(
                    _read_json(args.rehearsal),
                    candidate=candidate,
                    api=_api(token),
                    harness_sha256=harness_digest(),
                    baselines=baselines,
                    avibe=trusted_avibe,
                )
                result = {"ok": True, "result": RESULT_NAME, **candidate.identity()}
        if getattr(args, "output", None) is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        else:
            print(json.dumps(result, sort_keys=True))
        return 0
    except QualificationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
