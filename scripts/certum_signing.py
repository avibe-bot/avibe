#!/usr/bin/env python3
"""Run the pinned Certum SimplySign Authenticode signer without leaking credentials.

The workflow supplies CERTUM_EMAIL and CERTUM_OTP only to this short-lived
process.  Signer output is captured in memory because the upstream CLI may
include OAuth details in an error.  On Windows XDG_RUNTIME_DIR points at a
regular file, so ssign-core's Windows temp-directory fallback cannot create
its bearer-token cache.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from runpy import run_path
import stat
import struct
import subprocess
import tempfile
import zipfile

download_to_path = run_path(str(Path(__file__).with_name("release_asset_download.py")))["download_to_path"]

SIGNER_VERSION = "0.1.9"
SIGNER_ARCHIVE_URL = f"https://github.com/Le-Syl21/ssign/releases/download/v{SIGNER_VERSION}/ssign-windows-x86_64.zip"
SIGNER_ARCHIVE_SHA256 = "c5406a993d4a952aa76bea494c173708103d1ac33817151b1d5dfd0faa16252a"
SIGNER_ARCHIVE_NAME = "ssign-windows-x86_64.zip"
SIGNER_BINARY_NAME = "ssign.exe"
INNER_NAMES = ("avibe-desktop.exe", "cua-driver.exe")
WINDOWS_TARGET = "x86_64-pc-windows-msvc"


class SigningError(RuntimeError):
    """A fixed, non-secret signing failure classification."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download_signer(destination: Path) -> Path:
    """Download and extract exactly the pinned upstream Windows binary."""
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / SIGNER_ARCHIVE_NAME
    download_to_path(SIGNER_ARCHIVE_URL, archive)
    if sha256(archive) != SIGNER_ARCHIVE_SHA256:
        raise SigningError("pinned Certum signer archive digest mismatch")

    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        if names != [SIGNER_BINARY_NAME]:
            raise SigningError("pinned Certum signer archive contents changed")
        info = bundle.getinfo(SIGNER_BINARY_NAME)
        if info.is_dir() or info.filename != SIGNER_BINARY_NAME:
            raise SigningError("invalid pinned Certum signer archive entry")
        signer = destination / SIGNER_BINARY_NAME
        signer.write_bytes(bundle.read(info))
    if not signer.is_file() or signer.is_symlink() or signer.stat().st_size == 0:
        raise SigningError("pinned Certum signer was not extracted")
    return signer


def _runtime_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if os.environ.get(key)}


def _signer_environment(cache_sentinel: Path) -> dict[str, str]:
    # Do not inherit HOME or unrelated CI credentials.
    environment = _runtime_environment()
    email = os.environ.get("CERTUM_EMAIL", "").strip()
    otp = os.environ.get("CERTUM_OTP", "").strip()
    if not email or not otp.startswith("otpauth://"):
        raise SigningError("Certum signing credentials are missing or malformed")
    environment.update(
        {
            "CERTUM_EMAIL": email,
            "CERTUM_OTP": otp,
            # ssign-core resolves Windows cache_path from XDG_RUNTIME_DIR
            # before falling back to %TEMP%. A regular file makes the cache
            # path uncreatable; verify this invariant after the child exits.
            "XDG_RUNTIME_DIR": str(cache_sentinel),
        }
    )
    return environment


def _is_plain(path: Path, *, directory: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if directory:
        return stat.S_ISDIR(info.st_mode)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0


def _exact_files(directory: Path, names: tuple[str, ...]) -> None:
    if (
        not _is_plain(directory, directory=True)
        or {p.name for p in directory.iterdir()} != set(names)
        or not all(_is_plain(directory / name) for name in names)
    ):
        raise SigningError("Certum handoff does not contain exactly the required regular files")


def _sign_batch(
    inputs: tuple[Path, ...],
    signer: Path,
    output_dir: Path,
    description: str,
    expected_hashes: tuple[str, ...] | None = None,
) -> None:
    if not _is_plain(signer):
        raise SigningError("Certum signer is missing or invalid")
    output_dir.mkdir(parents=True, exist_ok=True)
    if not _is_plain(output_dir, directory=True) or any(output_dir.iterdir()):
        raise SigningError("Certum signing output directory must be empty")

    # A partial batch must never become visible to the next step. Validate
    # private copies and pass those same bytes to ssign, not handoff paths.
    with tempfile.TemporaryDirectory(prefix="certum-", dir=output_dir.absolute().parent) as temporary:
        work = Path(temporary)
        files = work / "inputs"
        files.mkdir()
        staged = work / "signed"
        staged.mkdir()
        for index, source in enumerate(inputs):
            if not _is_plain(source):
                raise SigningError("Certum signing input is missing or invalid")
            data = source.read_bytes()
            if expected_hashes and hashlib.sha256(data).hexdigest() != expected_hashes[index]:
                raise SigningError("Certum signing input digest mismatch")
            _, _, offset, size = _pe_security_layout(data, require_x64=expected_hashes is not None)
            if offset or size:
                raise SigningError("Certum signing input already carries an Authenticode signature")
            (files / source.name).write_bytes(data)
            del data

        cache_sentinel = work / "runtime-file"
        cache_sentinel.write_bytes(b"cache-disabled")
        names = tuple(path.name for path in inputs)
        try:
            result = subprocess.run(
                [str(signer.absolute()), "-o", str(staged), "-n", description, *(str(files / n) for n in names)],
                cwd=work,
                env=_signer_environment(cache_sentinel),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=300,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SigningError("Certum signer timed out; remote outcome is unknown") from None
        if result.returncode != 0:
            # Never include stdout/stderr or retry: ssign may report OAuth details.
            raise SigningError("Certum signer rejected the signing request")
        if not _is_plain(cache_sentinel) or (cache_sentinel / "ssign" / "session.json").exists():
            raise SigningError("Certum signer did not preserve the cache block")

        _exact_files(staged, names)
        for index, source in enumerate(inputs):
            verify_payload_unchanged(
                source, staged / source.name, expected_sha256=expected_hashes[index] if expected_hashes else None
            )
        output_dir.rmdir()  # Windows rename requires a nonexistent destination.
        staged.rename(output_dir)


def sign(installer: Path, signer: Path, output_dir: Path) -> Path:
    """Sign one outer installer once, preserving the existing CLI."""
    _sign_batch((installer,), signer, output_dir, "Avibe Windows installer")
    return output_dir / installer.name


def sign_inner(
    directory: Path, source_sha: str, target: str, shell_sha256: str, driver_sha256: str, signer: Path, output_dir: Path
) -> None:
    hashes = (shell_sha256, driver_sha256)
    if target != WINDOWS_TARGET or not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise SigningError("Certum signing target or source SHA is invalid")
    if any(not re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes) or hashes[0] == hashes[1]:
        raise SigningError("Certum signing requires two distinct SHA-256 digests")
    checkout = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=Path(__file__).resolve().parents[1],
        env=_runtime_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if checkout.returncode or checkout.stdout.strip() != source_sha.encode("ascii"):
        raise SigningError("Certum signing checkout does not match admitted source SHA")
    _exact_files(directory, INNER_NAMES)
    _sign_batch(tuple(directory / n for n in INNER_NAMES), signer, output_dir, "Avibe Windows application", hashes)


def _pe_security_layout(data: bytes, *, require_x64: bool = False) -> tuple[int, int, int, int]:
    if len(data) < 64 or data[:2] != b"MZ":
        raise SigningError("input is not a PE image")
    nt = struct.unpack_from("<I", data, 0x3C)[0]
    optional = nt + 24
    if nt < 64 or optional + 2 > len(data) or data[nt : nt + 4] != b"PE\0\0":
        raise SigningError("input has an invalid PE header")
    machine, sections, _, _, _, optional_size, flags = struct.unpack_from("<HHIIIHH", data, nt + 4)
    magic = struct.unpack_from("<H", data, optional)[0]
    if magic not in (0x10B, 0x20B):
        raise SigningError("input has an unsupported PE format")
    directories = 96 if magic == 0x10B else 112
    table = optional + optional_size
    if table > len(data) or optional_size < directories + 5 * 8:
        raise SigningError("input lacks a complete PE security directory")
    count = struct.unpack_from("<I", data, optional + directories - 4)[0]
    if not 5 <= count <= (optional_size - directories) // 8:
        raise SigningError("input declares invalid PE data directories")
    if require_x64:
        subsystem = struct.unpack_from("<H", data, optional + 68)[0]
        # Only desktop/console executables: not a 32-bit image, system driver, DLL, or EFI binary.
        if machine != 0x8664 or magic != 0x20B or not flags & 2 or flags & 0x3100 or subsystem not in (2, 3):
            raise SigningError("inner input must be an AMD64 PE32+ Windows application")
        headers_size = struct.unpack_from("<I", data, optional + 60)[0]
        if not 1 <= sections <= 96 or not table + sections * 40 <= headers_size <= len(data):
            raise SigningError("inner input has invalid PE section headers")
        entry = struct.unpack_from("<I", data, optional + 16)[0]
        executable_entry = False
        for section in range(table, table + sections * 40, 40):
            rva, raw_size, raw_offset = struct.unpack_from("<III", data, section + 12)
            if raw_size and (raw_offset < headers_size or raw_offset + raw_size > len(data)):
                raise SigningError("inner input has invalid PE section contents")
            characteristics = struct.unpack_from("<I", data, section + 36)[0]
            if characteristics & 0x20000000 and rva <= entry < rva + raw_size:
                executable_entry = True
        if not entry or not executable_entry:
            raise SigningError("inner input lacks an executable PE entry point")
    security_directory = optional + directories + 32
    certificate_offset, certificate_size = struct.unpack_from("<II", data, security_directory)
    return optional + 64, security_directory, certificate_offset, certificate_size


def verify_payload_unchanged(original: Path, signed: Path, *, expected_sha256: str | None = None) -> None:
    """Require the admitted bytes plus one Authenticode record and its PE fields."""
    before = original.read_bytes()
    if expected_sha256 and hashlib.sha256(before).hexdigest() != expected_sha256:
        raise SigningError("Certum signing input digest mismatch")
    after = signed.read_bytes()
    checksum, security, offset, size = _pe_security_layout(after)
    before_checksum, before_security, before_offset, before_size = _pe_security_layout(before)
    if (checksum, security) != (before_checksum, before_security):
        raise SigningError("Certum signer changed PE headers")
    if before_offset or before_size:
        raise SigningError("Certum signing input already carries an Authenticode signature")
    if offset != ((len(before) + 7) & ~7) or any(after[len(before) : offset]):
        raise SigningError("Certum signer moved the PE certificate table unexpectedly")
    if offset + size != len(after) or size <= 8:
        raise SigningError("Certum signer produced an invalid PE certificate table")
    before_view, after_view = memoryview(before), memoryview(after)
    for start, end in ((0, checksum), (checksum + 4, security), (security + 8, len(before))):
        if before_view[start:end] != after_view[start:end]:
            raise SigningError("Certum signer changed installer payload bytes")
    length, revision, kind = struct.unpack_from("<IHH", after, offset)
    if revision != 0x200 or kind != 2 or length <= 8 or size != ((length + 7) & ~7) or any(after[offset + length :]):
        raise SigningError("Certum signer produced an invalid Authenticode record")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    download = sub.add_parser("download")
    download.add_argument("--directory", type=Path, required=True)
    signing = sub.add_parser("sign")
    signing.add_argument("--installer", type=Path, required=True)
    signing.add_argument("--signer", type=Path, required=True)
    signing.add_argument("--output-directory", type=Path, required=True)
    inner = sub.add_parser("sign-inner")
    inner.add_argument("--directory", type=Path, required=True)
    inner.add_argument("--source-sha", required=True)
    inner.add_argument("--target", required=True)
    inner.add_argument("--shell-sha256", required=True)
    inner.add_argument("--driver-sha256", required=True)
    inner.add_argument("--signer", type=Path, required=True)
    inner.add_argument("--output-directory", type=Path, required=True)
    payload = sub.add_parser("check-payload")
    payload.add_argument("--original", type=Path, required=True)
    payload.add_argument("--signed", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "download":
            signer = download_signer(args.directory)
            print(json.dumps({"status": "downloaded", "signer": signer.name, "version": SIGNER_VERSION}))
        elif args.command == "sign":
            signed = sign(args.installer, args.signer, args.output_directory)
            print(json.dumps({"status": "signed", "sha256": sha256(signed), "signer": SIGNER_VERSION}))
        elif args.command == "sign-inner":
            sign_inner(
                args.directory,
                args.source_sha,
                args.target,
                args.shell_sha256,
                args.driver_sha256,
                args.signer,
                args.output_directory,
            )
            print(json.dumps({"status": "signed", "signer": SIGNER_VERSION}))
        else:
            verify_payload_unchanged(args.original, args.signed)
            print(json.dumps({"status": "payload-unchanged"}))
        return 0
    except SigningError as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
