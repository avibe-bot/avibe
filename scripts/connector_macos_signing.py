#!/usr/bin/env python3
"""Developer ID signing and notarization for standalone macOS connector binaries.

Reuses the pinned Team ID, codesign/notary retry logic, and strict signature
checks from desktop/scripts/macos_signing.py without reading provisioning
profiles or Tauri updater keys. Raw Mach-O executables cannot be stapled with
xcrun stapler, so notarization is proven by Accepted status, empty notary
issues, and an exact CDHash match in notarytool log ticketContents. This script
never executes the target binary.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "desktop" / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "desktop" / "scripts"))
import macos_signing  # noqa: E402


TEAM_ID = macos_signing.TEAM_ID
KEYCHAIN_NAME = macos_signing.KEYCHAIN_NAME
SigningError = macos_signing.SigningError

CONNECTOR_IDENTIFIER = "bot.avibe.connector"
MAX_BINARY = 128 * 1024 * 1024
MH_MAGIC_64_LE = b"\xcf\xfa\xed\xfe"
TARGET_MACH_ARCH = {
    "darwin-arm64": (0x0100000C, "arm64"),
    "darwin-x64": (0x01000007, "x86_64"),
}
BINARY_NAMES = {
    "darwin-arm64": "cloudflared-darwin-arm64",
    "darwin-x64": "cloudflared-darwin-x64",
}

# Only the seven Developer ID + App Store Connect Notary API secrets.
# Never read APPLE_PROVISIONING_PROFILE or TAURI_SIGNING_PRIVATE_KEY*.
APPLE_BINARY_SECRETS = (
    "APPLE_CERTIFICATE",
    "APPLE_CERTIFICATE_PASSWORD",
    "APPLE_SIGNING_IDENTITY",
    "APPLE_TEAM_ID",
    "APPLE_API_KEY",
    "APPLE_API_ISSUER",
    "APPLE_API_PRIVATE_KEY",
)


def _is_plain(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_BINARY


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_macho_target(path: Path, target: str) -> None:
    """Require a thin 64-bit little-endian Mach-O executable for the exact target arch."""
    if target not in TARGET_MACH_ARCH:
        raise SigningError(f"Unsupported macOS target: {target!r}")
    if not _is_plain(path):
        raise SigningError(f"{path.name}: missing, linked, or oversized binary")
    expected_cputype, _ = TARGET_MACH_ARCH[target]
    with path.open("rb") as stream:
        header = stream.read(16)
    if len(header) < 16 or header[:4] != MH_MAGIC_64_LE:
        raise SigningError(f"{path.name}: expected a thin 64-bit Mach-O binary")
    cputype, _cpusubtype, filetype = struct.unpack("<III", header[4:16])
    if filetype != macos_signing.MH_EXECUTE:
        raise SigningError(f"{path.name}: Mach-O file type {filetype} is not MH_EXECUTE")
    if cputype != expected_cputype:
        raise SigningError(f"{path.name}: Mach-O CPU type 0x{cputype:x} does not match {target}")


def validate_binary_credentials(environment: dict[str, str]) -> None:
    """Fail closed unless the exact seven Developer ID + Notary credentials are valid."""
    missing = [name for name in APPLE_BINARY_SECRETS if not environment.get(name)]
    if missing:
        raise SigningError(f"Missing required Apple signing credentials: {', '.join(missing)}")
    if environment["APPLE_TEAM_ID"] != TEAM_ID:
        raise SigningError(f"APPLE_TEAM_ID must be the pinned Team {TEAM_ID}")
    identity = environment["APPLE_SIGNING_IDENTITY"]
    if not identity.startswith("Developer ID Application: ") or not identity.endswith(f" ({TEAM_ID})"):
        raise SigningError(f"APPLE_SIGNING_IDENTITY must name the Developer ID Application identity of Team {TEAM_ID}")
    if "BEGIN PRIVATE KEY" not in environment["APPLE_API_PRIVATE_KEY"]:
        raise SigningError("APPLE_API_PRIVATE_KEY must be the raw .p8 App Store Connect key")
    if re.fullmatch(r"[A-Z0-9]{8,12}", environment["APPLE_API_KEY"]) is None:
        raise SigningError("APPLE_API_KEY must be the App Store Connect key ID")
    if re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", environment["APPLE_API_ISSUER"]) is None:
        raise SigningError("APPLE_API_ISSUER must be the App Store Connect issuer UUID")


def import_identity(environment: dict[str, str], *, env_file: Path, work_dir: Path) -> None:
    """Install the Developer ID identity in a temporary keychain and notary key in a private file."""
    validate_binary_credentials(environment)
    work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    keychain = work_dir / KEYCHAIN_NAME
    password = secrets.token_urlsafe(32)
    macos_signing.run(["security", "create-keychain", "-p", password, str(keychain)], redacted="security create-keychain")
    macos_signing.run(["security", "set-keychain-settings", "-lut", "21600", str(keychain)])
    macos_signing.run(["security", "unlock-keychain", "-p", password, str(keychain)], redacted="security unlock-keychain")
    certificate = work_dir / "certificate.p12"
    try:
        certificate_bytes = base64.b64decode(environment["APPLE_CERTIFICATE"], validate=False)
    except binascii.Error:
        raise SigningError("APPLE_CERTIFICATE must be a base64 .p12") from None
    descriptor = os.open(certificate, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(certificate_bytes)
    try:
        macos_signing.run(
            [
                "security",
                "import",
                str(certificate),
                "-k",
                str(keychain),
                "-P",
                environment["APPLE_CERTIFICATE_PASSWORD"],
                "-T",
                "/usr/bin/codesign",
            ],
            redacted="security import (check APPLE_CERTIFICATE and APPLE_CERTIFICATE_PASSWORD)",
        )
    finally:
        certificate.unlink(missing_ok=True)
    macos_signing.run(
        ["security", "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", password, str(keychain)],
        redacted="security set-key-partition-list",
        capture=True,
    )
    listed = macos_signing.run(["security", "list-keychains", "-d", "user"], capture=True).stdout
    search = [line.strip().strip('"') for line in listed.splitlines() if line.strip()]
    macos_signing.run(["security", "list-keychains", "-d", "user", "-s", str(keychain), *search])
    try:
        macos_signing.identity_fingerprint(environment["APPLE_SIGNING_IDENTITY"], str(keychain))
    except SigningError:
        raise SigningError("The imported certificate does not provide a valid APPLE_SIGNING_IDENTITY") from None
    key = work_dir / f"AuthKey_{environment['APPLE_API_KEY']}.p8"
    descriptor = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(environment["APPLE_API_PRIVATE_KEY"])
    macos_signing.append_env(
        env_file,
        {
            "AVIBE_CODESIGN_IDENTITY": environment["APPLE_SIGNING_IDENTITY"],
            "AVIBE_CODESIGN_KEYCHAIN": str(keychain),
            "AVIBE_NOTARY_KEY_PATH": str(key),
            "AVIBE_NOTARY_KEY_ID": environment["APPLE_API_KEY"],
            "AVIBE_NOTARY_ISSUER": environment["APPLE_API_ISSUER"],
        },
    )
    print(f"Developer ID identity of Team {TEAM_ID} is ready in a temporary keychain.", flush=True)


def _extract_cdhash(path: Path) -> str:
    details = macos_signing.signature_details(path)
    cdhash = details.get("CDHash", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", cdhash):
        raise SigningError(f"{path.name}: missing or invalid CDHash in code signature")
    return cdhash


def _notarize_binary(
    path: Path, *, target: str, cdhash: str, key_path: str, key_id: str, issuer: str
) -> dict[str, str]:
    """Submit a raw Mach-O inside a temporary zip, require Accepted + matching CDHash."""
    _, expected_arch = TARGET_MACH_ARCH[target]
    credentials = macos_signing.notary_credentials(key_path, key_id, issuer)
    with tempfile.TemporaryDirectory(prefix="avibe-connector-notary-") as temporary:
        submission = Path(temporary) / f"{path.name}.zip"
        macos_signing.run(["ditto", "-c", "-k", "--keepParent", str(path), str(submission)])
        submission_id = macos_signing.notarytool(
            ["submit", str(submission), *credentials], label=f"submit {path.name}"
        ).get("id")
    if not submission_id or not isinstance(submission_id, str):
        raise SigningError(f"notarytool submit returned no submission id for {path.name}")
    outcome = macos_signing.notarytool(
        ["wait", submission_id, *credentials, "--timeout", "2h"], label=f"wait {path.name} ({submission_id})"
    )
    status = outcome.get("status")
    print(f"notarization {path.name}: id={submission_id} status={status}", flush=True)
    log_proc = subprocess.run(
        ["xcrun", "notarytool", "log", submission_id, *credentials],
        check=False,
        capture_output=True,
        text=True,
    )
    if log_proc.returncode != 0:
        raise SigningError(f"notarytool log failed for {path.name} ({submission_id})")
    try:
        log_payload = json.loads(log_proc.stdout)
    except json.JSONDecodeError as exc:
        raise SigningError(f"notarytool log returned invalid JSON for {path.name}") from exc
    issues = log_payload.get("issues")
    print(f"notary issues for {path.name}: {json.dumps(issues, indent=2)}", flush=True)
    if status != "Accepted":
        raise SigningError(f"notarization of {path.name} ended {status!r}, not Accepted")
    if issues:
        raise SigningError(f"notarization of {path.name} reported issues")
    ticket_contents = log_payload.get("ticketContents")
    if not isinstance(ticket_contents, list) or not ticket_contents:
        raise SigningError(f"notarytool log missing ticketContents for {path.name}")
    matched = [
        entry
        for entry in ticket_contents
        if isinstance(entry, dict)
        and str(entry.get("cdhash", "")).strip().lower() == cdhash
        and (not entry.get("arch") or str(entry.get("arch")) == expected_arch)
    ]
    if not matched:
        raise SigningError(f"notarytool ticketContents does not contain CDHash {cdhash} for {path.name}")
    return {"notary_submission_id": submission_id, "notary_status": status}


def sign_and_notarize(
    input_path: Path,
    *,
    target: str,
    expected_sha256: str,
    output_path: Path,
    identity: str,
    keychain: str | None,
    key_path: str,
    key_id: str,
    issuer: str,
) -> dict[str, Any]:
    """Sign and notarize one standalone macOS connector Mach-O without executing it."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise SigningError("expected_sha256 must be 64 lowercase hex characters")
    expected_name = BINARY_NAMES.get(target)
    if expected_name is None or input_path.name != expected_name or output_path.name != expected_name:
        raise SigningError(f"Unexpected binary name for {target}")
    verify_macho_target(input_path, target)
    actual_unsigned = _sha256(input_path)
    if actual_unsigned != expected_sha256:
        raise SigningError(f"{input_path.name}: unsigned digest mismatch")
    if output_path.exists():
        raise SigningError(f"{output_path}: output already exists")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="avibe-connector-sign-", dir=output_path.parent) as temporary:
        staged = Path(temporary) / expected_name
        shutil.copyfile(input_path, staged)
        staged.chmod(0o755)
        base = macos_signing.codesign_command(identity, keychain)
        macos_signing.codesign(
            [*base, "--identifier", CONNECTOR_IDENTIFIER, str(staged)],
            label=expected_name,
        )
        macos_signing.verify_code(staged, identifier=CONNECTOR_IDENTIFIER)
        verify_macho_target(staged, target)
        cdhash = _extract_cdhash(staged)
        notary = _notarize_binary(
            staged, target=target, cdhash=cdhash, key_path=key_path, key_id=key_id, issuer=issuer
        )
        signed_sha256 = _sha256(staged)
        signed_bytes = staged.stat().st_size
        staged.rename(output_path)
    return {
        "target": target,
        "binary": expected_name,
        "unsigned_sha256": actual_unsigned,
        "signed_sha256": signed_sha256,
        "signed_bytes": signed_bytes,
        "identifier": CONNECTOR_IDENTIFIER,
        "team_id": TEAM_ID,
        "cdhash": cdhash,
        **notary,
    }


def verify_signed(binary: Path, *, target: str, expected_sha256: str) -> None:
    """Verify a signed standalone macOS binary before unprivileged smoke execution."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise SigningError("expected_sha256 must be 64 lowercase hex characters")
    if binary.name != BINARY_NAMES.get(target):
        raise SigningError(f"Unexpected signed binary name for {target}")
    verify_macho_target(binary, target)
    if _sha256(binary) != expected_sha256:
        raise SigningError(f"{binary.name}: signed digest mismatch")
    macos_signing.verify_code(binary, identifier=CONNECTOR_IDENTIFIER)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    importer = sub.add_parser("import-identity")
    importer.add_argument("--env-file", type=Path, required=True)
    importer.add_argument("--work-dir", type=Path, required=True)

    pair = sub.add_parser("sign-pair")
    pair.add_argument("--arm64-input", type=Path, required=True)
    pair.add_argument("--arm64-expected-sha256", required=True)
    pair.add_argument("--x64-input", type=Path, required=True)
    pair.add_argument("--x64-expected-sha256", required=True)
    pair.add_argument("--output-dir", type=Path, required=True)
    pair.add_argument("--github-output", type=Path, default=None)

    verify = sub.add_parser("verify-signed")
    verify.add_argument("--binary", type=Path, required=True)
    verify.add_argument("--target", choices=tuple(BINARY_NAMES), required=True)
    verify.add_argument("--expected-sha256", required=True)

    cleaner = sub.add_parser("cleanup")
    cleaner.add_argument("--work-dir", type=Path, required=True)

    args = parser.parse_args()
    try:
        if args.command == "import-identity":
            import_identity(dict(os.environ), env_file=args.env_file, work_dir=args.work_dir)
        elif args.command == "cleanup":
            macos_signing.cleanup(args.work_dir)
        elif args.command == "verify-signed":
            verify_signed(args.binary, target=args.target, expected_sha256=args.expected_sha256)
        else:
            identity = os.environ.get("AVIBE_CODESIGN_IDENTITY", "")
            keychain = os.environ.get("AVIBE_CODESIGN_KEYCHAIN") or None
            key_path = os.environ.get("AVIBE_NOTARY_KEY_PATH", "")
            key_id = os.environ.get("AVIBE_NOTARY_KEY_ID", "")
            issuer = os.environ.get("AVIBE_NOTARY_ISSUER", "")
            if not all((identity, key_path, key_id, issuer)):
                raise SigningError("Missing signing/notary environment: run import-identity first")
            if args.output_dir.exists() and any(args.output_dir.iterdir()):
                raise SigningError("Output directory must be empty")
            args.output_dir.mkdir(parents=True, exist_ok=True)
            receipts: dict[str, Any] = {"schema_version": 1, "targets": {}}
            for target, inp, exp in (
                ("darwin-arm64", args.arm64_input, args.arm64_expected_sha256),
                ("darwin-x64", args.x64_input, args.x64_expected_sha256),
            ):
                receipts["targets"][target] = sign_and_notarize(
                    inp,
                    target=target,
                    expected_sha256=exp,
                    output_path=args.output_dir / BINARY_NAMES[target],
                    identity=identity,
                    keychain=keychain,
                    key_path=key_path,
                    key_id=key_id,
                    issuer=issuer,
                )
            (args.output_dir / "macos-signing-receipt.json").write_text(
                json.dumps(receipts, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            if args.github_output is not None:
                macos_signing.append_env(
                    args.github_output,
                    {
                        "darwin_arm64_sha256": receipts["targets"]["darwin-arm64"]["signed_sha256"],
                        "darwin_x64_sha256": receipts["targets"]["darwin-x64"]["signed_sha256"],
                    },
                )
    except SigningError as error:
        print(f"::error::{error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
