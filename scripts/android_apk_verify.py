#!/usr/bin/env python3
"""Shared Android release APK identity, signature, and sidecar verification.

Single source of truth for the public Android release signing certificate
fingerprint (#5778 / assetlinks.json), package ID, and canonical APK/sidecar
checks shared by publication (``scripts/android_release_publish.py``) and
first-publication mirror admission (``scripts/release_mirror_android.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import subprocess


ANDROID_PACKAGE_ID = "bot.avibe.android"
# Public production Android release signing certificate SHA-256 (#5778).
ANDROID_RELEASE_CERT_SHA256 = "a61b2607032c8ab95bb9c29c96f4dbc0db085002732c16e907edcf7e831cdd06"
ANDROID_DEBUG_CERT_SHA256 = "9bbfdcf530c500d2c3043415c67b025371d8bb102f1cc1ae79fb355efe26cc6c"
ANDROID_BUILD_TOOLS_VERSION = "35.0.0"
MAX_APK_BYTES = 256 * 1024 * 1024
MAX_SIDECAR_BYTES = 4096

_VERSION_NAME_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_VERSION_CODE_RE = re.compile(r"[1-9][0-9]*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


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


def canonical_sha256_sidecar(apk_sha256: str, apk_name: str) -> bytes:
    """Return the exact canonical ``.apk.sha256`` sidecar bytes."""
    require(_SHA256_RE.fullmatch(apk_sha256) is not None, "Invalid APK SHA-256 digest.")
    require(bool(apk_name) and "/" not in apk_name and "\n" not in apk_name, "Invalid APK asset name.")
    return f"{apk_sha256}  {apk_name}\n".encode("ascii")


def verify_sidecar_metadata(
    apk_name: str,
    apk_sha256: str,
    sidecar_size: int,
    sidecar_sha256: str,
) -> bytes:
    """Prove a sidecar's size and SHA-256 match the canonical checksum line for ``apk_name``."""
    expected = canonical_sha256_sidecar(apk_sha256, apk_name)
    expected_sha256 = hashlib.sha256(expected).hexdigest()
    require(
        sidecar_size == len(expected) and sidecar_sha256 == expected_sha256,
        f"Android checksum sidecar does not match canonical SHA-256 for {apk_name}.",
    )
    return expected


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
    require(package_id == ANDROID_PACKAGE_ID, f"Unexpected Android release package ID: {package_id!r}.")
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


def parse_apksigner_report(
    output: str,
    *,
    expected_cert_sha256: str = ANDROID_RELEASE_CERT_SHA256,
) -> str:
    """Validate ``apksigner verify --verbose --print-certs`` output against the pinned signer."""
    require(_SHA256_RE.fullmatch(expected_cert_sha256) is not None, "Invalid expected certificate SHA-256.")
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
        and fingerprint != ANDROID_DEBUG_CERT_SHA256,
        "An Android debug certificate cannot sign this release.",
    )
    require(
        fingerprint == expected_cert_sha256,
        f"Android APK signer {fingerprint} does not match pinned release certificate {expected_cert_sha256}.",
    )
    return fingerprint


def _has_build_tools(directory: Path) -> bool:
    return all(os.access(directory / tool, os.X_OK) for tool in ("aapt", "apksigner", "zipalign"))


def _version_sort_key(name: str) -> tuple[int, ...]:
    parts = re.findall(r"[0-9]+", name)
    return tuple(int(part) for part in parts) if parts else (0,)


def find_android_build_tools(build_tools: Path | None = None) -> Path:
    """Locate Android build-tools (aapt, apksigner, zipalign) or fail closed."""
    if build_tools is not None:
        require(_has_build_tools(build_tools), f"Android build-tools missing in {build_tools}.")
        return build_tools
    configured = os.environ.get("ANDROID_BUILD_TOOLS_DIR")
    if configured:
        candidate = Path(configured)
        require(_has_build_tools(candidate), f"Android build-tools missing in {candidate}.")
        return candidate
    android_home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if android_home:
        root = Path(android_home) / "build-tools"
        preferred = root / ANDROID_BUILD_TOOLS_VERSION
        if _has_build_tools(preferred):
            return preferred
        if root.is_dir():
            candidates = sorted(
                (entry for entry in root.iterdir() if entry.is_dir() and _has_build_tools(entry)),
                key=lambda entry: (_version_sort_key(entry.name), entry.name),
                reverse=True,
            )
            if candidates:
                return candidates[0]
    raise ValueError("Android build-tools (aapt, apksigner, zipalign) are required for APK verification.")


def _run_tool(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{Path(command[0]).name} timed out after {exc.timeout}s.") from exc
    except OSError as exc:
        raise ValueError(f"Failed to execute {Path(command[0]).name}.") from exc
    if check and result.returncode != 0:
        raise ValueError(f"{Path(command[0]).name} failed with exit code {result.returncode}.")
    return result


def inspect_unsigned_apk(build_tools: Path, apk: Path) -> AndroidPackageMetadata:
    tools = find_android_build_tools(build_tools)
    require(apk.is_file() and not apk.is_symlink() and 0 < apk.stat().st_size <= MAX_APK_BYTES, "Invalid unsigned APK.")
    badging = _run_tool([str(tools / "aapt"), "dump", "badging", str(apk)])
    meta = parse_badging(badging.stdout)
    verify = _run_tool([str(tools / "apksigner"), "verify", str(apk)], check=False)
    require(verify.returncode != 0, "Expected an unsigned APK during preflight.")
    return meta


def verify_signed_apk(
    apk: Path,
    *,
    build_tools: Path | None = None,
    expected_version_name: str | None = None,
    expected_version_code: str | None = None,
    expected_cert_sha256: str = ANDROID_RELEASE_CERT_SHA256,
    expected_apk_sha256: str | None = None,
) -> tuple[AndroidPackageMetadata, str, str]:
    """Independently verify package identity, alignment, v2 signature, signer pin, and digest."""
    tools = find_android_build_tools(build_tools)
    require(apk.is_file() and not apk.is_symlink() and 0 < apk.stat().st_size <= MAX_APK_BYTES, "Invalid signed APK.")
    apk_sha256 = file_hash(apk)
    if expected_apk_sha256 is not None:
        require(
            _SHA256_RE.fullmatch(expected_apk_sha256) is not None and apk_sha256 == expected_apk_sha256,
            "Signed APK SHA-256 does not match the expected digest.",
        )
    badging = _run_tool([str(tools / "aapt"), "dump", "badging", str(apk)])
    meta = parse_badging(badging.stdout)
    if expected_version_name is not None:
        require(
            meta.version_name == expected_version_name,
            f"Android APK versionName {meta.version_name!r} does not match expected {expected_version_name!r}.",
        )
    if expected_version_code is not None:
        require(
            meta.version_code == expected_version_code,
            f"Android APK versionCode {meta.version_code!r} does not match expected {expected_version_code!r}.",
        )
    _run_tool([str(tools / "zipalign"), "-c", "-P", "16", "4", str(apk)])
    report = _run_tool([str(tools / "apksigner"), "verify", "--verbose", "--print-certs", str(apk)])
    cert_sha256 = parse_apksigner_report(report.stdout, expected_cert_sha256=expected_cert_sha256)
    return meta, apk_sha256, cert_sha256
