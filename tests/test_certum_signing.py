from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
import zipfile

import pytest

from scripts import certum_signing


def unsigned_pe(*, x64: bool = False) -> bytes:
    data = bytearray(0x400)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    optional = 0x80 + 24
    optional_size = 240 if x64 else 224
    struct.pack_into("<HHIIIHH", data, 0x84, 0x8664 if x64 else 0x14C, 1, 0, 0, 0, optional_size, 2)
    struct.pack_into("<H", data, optional, 0x20B if x64 else 0x10B)
    struct.pack_into("<I", data, optional + 16, 0x1000)  # entry point in .text
    struct.pack_into("<I", data, optional + 60, 0x200)  # SizeOfHeaders
    struct.pack_into("<H", data, optional + 68, 3)  # Windows console application
    struct.pack_into("<I", data, optional + (108 if x64 else 92), 16)
    section = optional + optional_size
    data[section : section + 5] = b".text"
    struct.pack_into("<IIII", data, section + 8, 512, 0x1000, 512, 0x200)
    struct.pack_into("<I", data, section + 36, 0x60000020)
    return bytes(data)


def signed_pe(unsigned: bytes) -> bytes:
    data = bytearray(unsigned + b"\0" * ((-len(unsigned)) % 8))
    optional = 0x80 + 24
    checksum = optional + 64
    security = optional + (112 if data[optional + 1] == 2 else 96) + 32
    payload = b"pkcs7 fixture"
    table = struct.pack("<IHH", 8 + len(payload), 0x0200, 0x0002) + payload
    struct.pack_into("<I", data, checksum, 0x5A5A)
    table += bytes(-len(table) % 8)
    struct.pack_into("<II", data, security, len(data), len(table))
    return bytes(data) + table


def test_payload_verification_accepts_only_authenticode_append(tmp_path: Path):
    original = tmp_path / "unsigned.exe"
    signed = tmp_path / "signed.exe"
    original.write_bytes(unsigned_pe())
    signed.write_bytes(signed_pe(original.read_bytes()))
    certum_signing.verify_payload_unchanged(original, signed)


def test_payload_verification_rejects_payload_mutation(tmp_path: Path):
    original = tmp_path / "unsigned.exe"
    signed = tmp_path / "signed.exe"
    original.write_bytes(unsigned_pe())
    data = bytearray(signed_pe(original.read_bytes()))
    data[0x100] ^= 1
    signed.write_bytes(data)
    with pytest.raises(certum_signing.SigningError, match="payload bytes"):
        certum_signing.verify_payload_unchanged(original, signed)


def test_signer_failure_is_classified_without_returning_raw_output(tmp_path: Path, monkeypatch):
    installer = tmp_path / "installer.exe"
    signer = tmp_path / "ssign.exe"
    installer.write_bytes(unsigned_pe())
    signer.write_bytes(b"fixture")
    monkeypatch.setenv("CERTUM_EMAIL", "person@example.invalid")
    monkeypatch.setenv("CERTUM_OTP", "otpauth://totp/example?secret=not-for-output")

    def failed_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0], returncode=1, stdout=b"access_token=do-not-leak", stderr=b"oauth failure"
        )

    monkeypatch.setattr(certum_signing.subprocess, "run", failed_run)
    with pytest.raises(certum_signing.SigningError, match="rejected the signing request") as error:
        certum_signing.sign(installer, signer, tmp_path / "output")
    assert "access_token" not in str(error.value)
    assert "oauth" not in str(error.value)


def test_signer_environment_uses_file_cache_block(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CERTUM_EMAIL", "person@example.invalid")
    monkeypatch.setenv("CERTUM_OTP", "otpauth://totp/example?secret=not-for-output")
    sentinel = tmp_path / "cache-sentinel"
    sentinel.write_bytes(b"not-a-directory")
    environment = certum_signing._signer_environment(sentinel)
    assert environment["XDG_RUNTIME_DIR"] == str(sentinel)
    assert environment["CERTUM_EMAIL"] == "person@example.invalid"
    assert environment["CERTUM_OTP"].startswith("otpauth://")
    assert "HOME" not in environment
    assert "USERPROFILE" not in environment


NAMES = ("avibe-desktop.exe", "cua-driver.exe")
HEAD = "1234" * 10


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    directory = tmp_path / "producer"
    directory.mkdir()
    payloads = [unsigned_pe(x64=True) + name.encode() for name in NAMES]
    for name, data in zip(NAMES, payloads):
        (directory / name).write_bytes(data)
    signer = tmp_path / "ssign.exe"
    signer.write_bytes(b"fixture; never executed")
    monkeypatch.setenv("CERTUM_EMAIL", "person@example.invalid")
    monkeypatch.setenv("CERTUM_OTP", "otpauth://fixture")
    monkeypatch.setenv("UNRELATED_CI_SECRET", "not inherited")
    return dict(
        directory=directory,
        source_sha=HEAD,
        target="x86_64-pc-windows-msvc",
        shell_sha256=hashlib.sha256(payloads[0]).hexdigest(),
        driver_sha256=hashlib.sha256(payloads[1]).hexdigest(),
        signer=signer,
        output_dir=tmp_path / "result",
    )


def child_boundary(monkeypatch, signer, on_sign):
    def run(command, **kw):
        env = kw["env"]
        assert "UNRELATED_CI_SECRET" not in env
        if command[0] == "git":
            assert "CERTUM_OTP" not in env and "CERTUM_EMAIL" not in env
            assert command[1:] == ["rev-parse", "--verify", "HEAD"]
            assert kw["cwd"] == Path(certum_signing.__file__).resolve().parents[1]
            return subprocess.CompletedProcess(command, 0, stdout=HEAD.encode() + b"\n")
        assert command[0] == str(signer) and command[1] == "-o"
        assert kw["timeout"] == 300 and kw["capture_output"] and kw["stdin"] == subprocess.DEVNULL
        sentinel = Path(env["XDG_RUNTIME_DIR"])
        assert sentinel.is_file() and not sentinel.is_symlink()
        return on_sign(command, kw)

    monkeypatch.setattr(certum_signing.subprocess, "run", run)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", "exactly"),
        ("extra", "exactly"),
        ("directory", "exactly"),
        ("symlink", "exactly"),
        ("hardlink", "exactly"),
        ("duplicate", "distinct"),
        ("swapped", "digest mismatch"),
        ("source", "admitted source SHA"),
        ("target", "target"),
        ("short-sha", "source SHA"),
        ("signed", "already carries"),
        ("not-pe", "not a PE"),
        ("x86", "AMD64"),
        ("arm64", "AMD64"),
        ("dll", "AMD64"),
        ("efi", "AMD64"),
        ("short-sections", "section headers"),
        ("short-section-data", "section contents"),
        ("no-entry", "entry point"),
        ("no-certificate-directory", "data directories"),
    ],
)
def test_inner_rejects_unadmitted_pair_before_signer(handoff, monkeypatch, case, reason):
    directory = handoff["directory"]
    first, second = (directory / n for n in NAMES)
    if case == "missing":
        second.unlink()
    elif case == "extra":
        (directory / "receipt.json").write_text("{}")
    elif case == "directory":
        second.unlink()
        second.mkdir()
    elif case == "symlink":
        backup = second.rename(directory.parent / "real.exe")
        second.symlink_to(backup)
    elif case == "hardlink":
        os.link(second, directory.parent / "also-driver.exe")
    elif case == "duplicate":
        second.write_bytes(first.read_bytes())
        handoff["driver_sha256"] = handoff["shell_sha256"]
    elif case == "swapped":
        handoff["driver_sha256"], handoff["shell_sha256"] = handoff["shell_sha256"], handoff["driver_sha256"]
    elif case in ("source", "short-sha"):
        handoff["source_sha"] = "e" * (40 if case == "source" else 7)
    elif case == "target":
        handoff["target"] = "aarch64-pc-windows-msvc"
    else:
        data = bytearray(second.read_bytes())
        if case == "signed":
            data = signed_pe(data)
        elif case == "not-pe":
            data = b"MZ"
        elif case == "x86":
            data = unsigned_pe()
        elif case == "arm64":
            struct.pack_into("<H", data, 0x84, 0xAA64)
        elif case == "dll":
            struct.pack_into("<H", data, 0x96, 0x2002)
        elif case == "efi":
            struct.pack_into("<H", data, 0x98 + 68, 10)
        elif case == "short-sections":
            del data[0x190:]
        elif case == "short-section-data":
            del data[0x350:]
        elif case == "no-entry":
            struct.pack_into("<I", data, 0x98 + 16, 0)
        elif case == "no-certificate-directory":
            struct.pack_into("<I", data, 0x98 + 108, 4)
        second.write_bytes(data)
        handoff["driver_sha256"] = hashlib.sha256(data).hexdigest()
    child_boundary(monkeypatch, handoff["signer"], lambda *_: pytest.fail("signer reached"))
    with pytest.raises(certum_signing.SigningError, match=reason):
        certum_signing.sign_inner(**handoff)
    assert not list(handoff["output_dir"].glob("*"))


@pytest.mark.parametrize("outcome", ["complete", "partial", "extra", "changed", "rejected", "timeout", "cache"])
def test_sign_inner_cli_exposes_only_a_complete_verified_batch(handoff, monkeypatch, outcome, capsys):
    output = handoff["output_dir"]
    calls = []

    def sign_pair(command, kw):
        calls.append(command)
        staged = Path(command[2])
        assert staged != output
        paths = tuple(map(Path, command[5:]))
        assert tuple(p.name for p in paths) == NAMES
        for path in paths:
            assert path.parent != handoff["directory"]
            signed = bytearray(signed_pe(path.read_bytes()))
            if outcome == "changed" and path.name == NAMES[1]:
                signed[0x250] ^= 1
            (staged / path.name).write_bytes(signed)
            if outcome == "partial":
                break
        if outcome == "extra":
            (staged / "diagnostic.txt").touch()
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 300, stderr=b"private-child-detail")
        if outcome == "cache":
            Path(kw["env"]["XDG_RUNTIME_DIR"]).unlink()
        return subprocess.CompletedProcess(command, int(outcome == "rejected"), stderr=b"private-child-detail")

    child_boundary(monkeypatch, handoff["signer"], sign_pair)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "certum_signing.py",
            "sign-inner",
            "--directory",
            str(handoff["directory"]),
            "--source-sha",
            HEAD,
            "--target",
            handoff["target"],
            "--shell-sha256",
            handoff["shell_sha256"],
            "--driver-sha256",
            handoff["driver_sha256"],
            "--signer",
            str(handoff["signer"]),
            "--output-directory",
            str(output),
        ],
    )
    assert certum_signing.main() == (0 if outcome == "complete" else 1)
    assert len(calls) == 1
    assert "private-child-detail" not in capsys.readouterr().out
    assert {p.name for p in output.iterdir()} == (set(NAMES) if outcome == "complete" else set())
    if outcome == "complete":
        for name in NAMES:
            assert (output / name).read_bytes() == signed_pe((handoff["directory"] / name).read_bytes())


@pytest.mark.parametrize("command,legacy", [("sign", True), ("sign-outer", False)])
def test_outer_cli_uses_policy_specific_paths_and_payload_acceptance(handoff, monkeypatch, command, legacy):
    installer = handoff["directory"] / "setup.exe"
    installer.write_bytes(unsigned_pe())
    output = handoff["output_dir"]

    def run(argv, **kw):
        source = Path(argv[-1])
        destination = Path(argv[2])
        assert (source == installer and destination == output) is legacy
        # A synthetic legacy WIN_CERTIFICATE uses its unpadded record length.
        # The original outer checker accepts it; the new strict checker must not.
        signed = bytearray(signed_pe(source.read_bytes()))
        length = struct.unpack_from("<I", signed, len(unsigned_pe()))[0]
        del signed[len(unsigned_pe()) + length :]
        struct.pack_into("<I", signed, 0x98 + 96 + 36, length)
        (destination / source.name).write_bytes(signed)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(certum_signing.subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "certum_signing.py",
            command,
            "--installer",
            str(installer),
            "--signer",
            str(handoff["signer"]),
            "--output-directory",
            str(output),
        ],
    )
    assert certum_signing.main() == (0 if legacy else 1)
    assert (output / installer.name).exists() is legacy


def inner_zip(entries, *, streamed=False, compression=zipfile.ZIP_DEFLATED):
    class NonSeekable(io.BytesIO):
        def seek(self, *args):
            raise io.UnsupportedOperation("stream")

    output = NonSeekable() if streamed else io.BytesIO()
    with zipfile.ZipFile(output, "w") as bundle:
        for name, data in entries:
            bundle.writestr(name, data, compress_type=compression)
    return output.getvalue()


@pytest.mark.parametrize("streamed,compression", [(True, zipfile.ZIP_DEFLATED), (False, zipfile.ZIP_STORED)])
def test_unpack_cli_authenticates_and_restores_flat_pair(tmp_path, monkeypatch, streamed, compression):
    entries = [(name, b"fixture:" + name.encode()) for name in reversed(NAMES)]
    raw = inner_zip(entries, streamed=streamed, compression=compression)
    archive, output = tmp_path / "artifact.zip", tmp_path / "inner"
    archive.write_bytes(raw)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "certum_signing.py",
            "unpack-inner",
            "--archive",
            str(archive),
            "--directory",
            str(output),
            "--archive-sha256",
            hashlib.sha256(raw).hexdigest(),
        ],
    )
    assert certum_signing.main() == 0
    assert {p.name: p.read_bytes() for p in output.iterdir()} == dict(entries)


@pytest.mark.parametrize(
    "case,reason",
    [
        ("replacement", "digest mismatch"),
        ("duplicate", "exactly two"),
        ("case-alias", "canonical"),
        ("subpath", "canonical"),
        ("link", "unsupported"),
        ("encrypted", "unsupported"),
        ("directory", "unsupported"),
        ("reparse", "unsupported"),
        ("bad-crc", "CRC"),
        ("same-bytes", "duplicate file"),
        ("member-limit", "unsupported"),
        ("archive-limit", "archive size bound"),
        ("not-empty", "empty directory"),
    ],
)
def test_unpack_rejects_ambiguous_or_replaced_artifact_without_writes(tmp_path, monkeypatch, case, reason):
    archive, output = tmp_path / "artifact.zip", tmp_path / "out"
    output.mkdir()
    entries = [(NAMES[0], b"shell fixture"), (NAMES[1], b"driver fixture")]
    expected = None
    if case == "replacement":
        expected = hashlib.sha256(inner_zip(entries, compression=zipfile.ZIP_STORED)).hexdigest()
        entries[1] = (NAMES[1], b"other attempt")
    if case == "duplicate":
        entries.append((NAMES[1], b"replacement"))
    elif case in ("case-alias", "subpath"):
        entries[1] = (NAMES[1].upper() if case == "case-alias" else "payload/" + NAMES[1], entries[1][1])
    elif case in ("link", "directory", "reparse"):
        info = zipfile.ZipInfo(NAMES[1])
        info.external_attr = {"link": 0o120777 << 16, "directory": 0x10, "reparse": 0x400}[case]
        entries[1] = (info, entries[1][1])
    elif case == "same-bytes":
        entries[1] = (NAMES[1], entries[0][1])
    elif case == "member-limit":
        monkeypatch.setattr(certum_signing, "MAX_INNER_FILE", 3)
    elif case == "archive-limit":
        monkeypatch.setattr(certum_signing, "MAX_INNER_ARCHIVE", 50)
    elif case == "not-empty":
        (output / "sentinel").write_bytes(b"keep me")
    if case == "duplicate":
        with pytest.warns(UserWarning, match="Duplicate name"):
            raw = inner_zip(entries)
    else:
        raw = inner_zip(entries, compression=zipfile.ZIP_STORED)
    if case == "bad-crc":
        raw = raw.replace(b"driver fixture", b"broken fixture")
    if case == "encrypted":
        raw = bytearray(raw)
        raw[raw.index(b"PK\x01\x02") + 8] |= 1
    archive.write_bytes(raw)
    before = {p.name: p.read_bytes() for p in output.iterdir()}
    with pytest.raises(certum_signing.SigningError, match=reason):
        certum_signing.unpack_inner(archive, output, expected or hashlib.sha256(raw).hexdigest())
    assert {p.name: p.read_bytes() for p in output.iterdir()} == before


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("bad-target", "target or checkout SHA"),
        ("bad-checkout", "admitted checkout SHA"),
        ("short-checkout", "target or checkout SHA"),
        ("bad-digest-format", "64-character"),
        ("digest-mismatch", "digest mismatch"),
        ("non-exe", "missing, oversized, or invalid"),
        ("symlink", "missing, oversized, or invalid"),
        ("hardlink", "missing, oversized, or invalid"),
        ("oversized", "missing, oversized, or invalid"),
        ("already-signed", "already carries"),
        ("x86", "AMD64"),
        ("dll", "AMD64"),
    ],
)
def test_sign_binary_rejects_unadmitted_input_before_signer(handoff, monkeypatch, tmp_path, case, reason):
    binary = tmp_path / ("cloudflared-win32-x64.bin" if case == "non-exe" else "cloudflared-win32-x64.exe")
    data = bytearray(unsigned_pe(x64=True) + b"connector-fixture")
    if case == "already-signed":
        data = bytearray(signed_pe(bytes(data)))
    elif case == "x86":
        data = bytearray(unsigned_pe(x64=False))
    elif case == "dll":
        struct.pack_into("<H", data, 0x96, 0x2002)
    binary.write_bytes(bytes(data))
    expected_sha = hashlib.sha256(bytes(data)).hexdigest()
    if case == "symlink":
        real = binary.rename(tmp_path / "real.exe")
        binary.symlink_to(real)
    elif case == "hardlink":
        os.link(binary, tmp_path / "link.exe")
    elif case == "oversized":
        monkeypatch.setattr(certum_signing, "MAX_INNER_FILE", 16)
    elif case == "digest-mismatch":
        expected_sha = "0" * 64
    elif case == "bad-digest-format":
        expected_sha = "not-hex"
    checkout_sha = "e" * 40 if case == "bad-checkout" else ("e" * 7 if case == "short-checkout" else HEAD)
    target = "aarch64-pc-windows-msvc" if case == "bad-target" else "x86_64-pc-windows-msvc"
    child_boundary(monkeypatch, handoff["signer"], lambda *_: pytest.fail("signer reached"))
    with pytest.raises(certum_signing.SigningError, match=reason):
        certum_signing.sign_binary(binary, checkout_sha, target, expected_sha, handoff["signer"], handoff["output_dir"])


def test_sign_binary_cli_signs_admitted_pe_and_verifies_payload_unchanged(handoff, monkeypatch, tmp_path, capsys):
    binary = tmp_path / "cloudflared-win32-x64.exe"
    raw = unsigned_pe(x64=True) + b"connector-payload"
    binary.write_bytes(raw)
    expected_sha = hashlib.sha256(raw).hexdigest()
    output = handoff["output_dir"]

    def on_sign(command, _kw):
        assert command[3:5] == ["-n", "Avibe connector"]
        staged = Path(command[2])
        source = Path(command[5])
        assert source != binary and source.read_bytes() == raw
        (staged / source.name).write_bytes(signed_pe(source.read_bytes()))
        return subprocess.CompletedProcess(command, 0)

    child_boundary(monkeypatch, handoff["signer"], on_sign)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "certum_signing.py",
            "sign-binary",
            "--input",
            str(binary),
            "--checkout-sha",
            HEAD,
            "--target",
            "x86_64-pc-windows-msvc",
            "--expected-sha256",
            expected_sha,
            "--signer",
            str(handoff["signer"]),
            "--output-directory",
            str(output),
        ],
    )
    assert certum_signing.main() == 0
    signed_path = output / binary.name
    assert signed_path.read_bytes() == signed_pe(raw)
    import json
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "signed",
        "sha256": hashlib.sha256(signed_pe(raw)).hexdigest(),
        "signer": certum_signing.SIGNER_VERSION,
    }

