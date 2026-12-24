"""Read back Tauri's actual NSIS file table and payloads on the no-secrets bundler.

This verifies the output of our source-pinned bundler, not the behavior of an
arbitrary installer program. Neither setup, the generated uninstaller, plugins
nor any staged or extracted executable is run. Authenticode verification is the
signer's job; its two signed-output digests arrive separately as job outputs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile


TARGET = "x86_64-pc-windows-msvc"
SHELL = "avibe-desktop.exe"
DRIVER = "computer-use/cua-driver.exe"
ARCHIVE = "runtime/runtime.zip"
MANIFEST = "runtime/runtime-manifest.json"
PROVENANCE = "computer-use/driver-provenance.json"
CONFIG_INPUT = "tauri.release.conf.json"
# Producer paths are fixed by trusted code, never taken from an artifact.
INSTALLED_INPUTS = {
    ARCHIVE: f"src-tauri/resources/{ARCHIVE}",
    MANIFEST: f"src-tauri/resources/{MANIFEST}",
    PROVENANCE: f"src-tauri/binaries/cua-driver-{TARGET}.exe.provenance.json",
}
# These are NSIS-generated/helper members, not our installed payloads. Don't
# extract them. An unfamiliar member (even outside the resource dirs) requires review.
AUXILIARY = {"uninstall.exe"} | {
    f"$PLUGINSDIR/{name}" for name in (
        "System.dll", "modern-wizard.bmp", "nsDialogs.dll", "nsis_tauri_utils.dll", "StartMenu.dll", "NSISdl.dll",
    )
}
# New executable launchers must be classified, never silently promoted into a
# signing job. DLLs and Python extensions are vendor libraries inside python/.
VENDOR_EXES = {
    "tools/bin/node.exe", "python/python.exe", "python/pythonw.exe",
    "python/Lib/venv/scripts/nt/python.exe", "python/Lib/venv/scripts/nt/pythonw.exe",
    "python/Lib/site-packages/pythonwin/Pythonwin.exe", "python/Lib/site-packages/win32/pythonservice.exe",
} | {
    f"python/Lib/site-packages/pip/_vendor/distlib/{launcher}.exe"
    for launcher in ("t32", "t64", "t64-arm", "w32", "w64", "w64-arm")
}
LICENSES = {f"licenses/{name}-LICENSE" for name in ("avibe", "node", "npm")}


def regular(path: Path) -> Path:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"not a regular file: {path}")
    return path


def digest(path: Path) -> str:
    with regular(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def input_hashes(directory: Path, source_sha: str, target: str, driver_sha256: str) -> dict[str, str]:
    if (target != TARGET or not re.fullmatch("[0-9a-f]{40}", source_sha)
            or not re.fullmatch("[0-9a-f]{64}", driver_sha256)):
        raise ValueError("invalid bundle input source, target, or prepared driver hash")
    hashes = {name: digest(directory / name) for name in (CONFIG_INPUT, INSTALLED_INPUTS[ARCHIVE])}

    def metadata(name: str) -> dict:
        relative = INSTALLED_INPUTS[name]
        data = regular(directory / relative).read_bytes()
        hashes[relative] = hashlib.sha256(data).hexdigest()
        return json.loads(data)

    provenance = metadata(PROVENANCE)
    if provenance.get("target") != target or provenance.get("prepared_binary_sha256") != driver_sha256:
        raise ValueError("bundle input provenance does not bind the prepared driver and target")
    manifest = metadata(MANIFEST)
    if manifest.get("archive") != "runtime.zip" or manifest.get("archive_sha256") != hashes[INSTALLED_INPUTS[ARCHIVE]]:
        raise ValueError("bundle input manifest does not bind the runtime ZIP")
    return hashes


def receipt_bytes(source_sha: str, target: str, driver_sha256: str, hashes: dict[str, str]) -> bytes:
    record = {"source_sha": source_sha, "target": target, "prepared_driver_sha256": driver_sha256, "inputs_sha256": hashes}
    return (json.dumps(record, sort_keys=True, indent=2) + "\n").encode("utf-8")


def seal_inputs(directory: Path, source_sha: str, target: str, driver_sha256: str, output: Path) -> None:
    hashes = input_hashes(directory, source_sha, target, driver_sha256)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as stream:
        stream.write(receipt_bytes(source_sha, target, driver_sha256, hashes))


def pinned_receipt(receipt: Path, receipt_sha256: str) -> bytes:
    with regular(receipt).open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192 or hashlib.sha256(raw).hexdigest() != receipt_sha256:
        raise ValueError("receipt does not match producer digest")
    return raw


def check_inputs(directory: Path, source_sha: str, target: str, driver_sha256: str,
                 receipt: Path, receipt_sha256: str) -> dict[str, str]:
    # Pin the bytes against a separate producer job output, not a checksum
    # transported alongside the download. Reconstruct the exact receipt from
    # these fixed paths and the admitted identities; no untrusted JSON paths.
    raw = pinned_receipt(receipt, receipt_sha256)
    hashes = input_hashes(directory, source_sha, target, driver_sha256)
    if raw != receipt_bytes(source_sha, target, driver_sha256, hashes):
        raise ValueError("bundle inputs do not match the sealed producer receipt")
    return hashes


def staged_paths(resources: Path) -> dict[str, Path]:
    binary = resources / "binaries" / f"cua-driver-{TARGET}.exe"
    return {
        SHELL: resources.parent / "target/release" / SHELL,
        DRIVER: binary,
        "computer-use/desktop-control/policy.yaml": resources.parent / "cua-driver/desktop-control/policy-windows.yaml",
        PROVENANCE: binary.with_suffix(".exe.provenance.json"),
        **{f"computer-use/{name}": resources.parent / "cua-driver" / name for name in (
            "policy.yaml", "tools-windows-v0.31.0.json", "LICENSE.md", "sources.json",
            "legacy/policy.yaml", "legacy/tools-windows-v0.31.0.json",
            "desktop-control/tools-windows-v0.31.0.json",
        )},
        **{name: resources / "resources" / name for name in (ARCHIVE, MANIFEST, "runtime/.keep")},
    }


def vendor_hashes(archive: Path) -> dict[str, str]:
    """Hash the complete PE bytes (including upstream signature tables, if any)."""
    result: dict[str, str] = {}
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as runtime:
        entries = runtime.infolist()
        if len(entries) > 200_000 or sum(entry.file_size for entry in entries) > 2 * 1024**3:
            raise ValueError("runtime exceeds the runtime-host ZIP limits")
        for entry in entries:
            name = entry.filename
            key = name.casefold()
            parts = name.split("/")
            if (key in seen or entry.orig_filename != name or "\\" in name or ":" in name
                    or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in parts)):
                raise ValueError(f"ambiguous runtime ZIP path: {name!r}")
            seen.add(key)
            # Look at bytes too: a newly embedded executable with an unfamiliar
            # extension isn't automatically classified as an ordinary resource.
            with runtime.open(entry) as stream:
                magic = stream.read(2)
                is_vendor = name in VENDOR_EXES or (name.startswith("python/") and key.endswith((".dll", ".pyd")))
                if (magic == b"MZ") != is_vendor or (key.endswith(".exe") and name not in VENDOR_EXES):
                    raise ValueError(f"unclassified or invalid runtime PE: {name!r}")
                if is_vendor:
                    h = hashlib.sha256(magic)
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        h.update(block)
                    result[name] = h.hexdigest()
        if not VENDOR_EXES <= result.keys() or not LICENSES <= set(runtime.namelist()):
            raise ValueError("missing classified runtime executables or licenses")
    return result


def seven_zip() -> str:
    if os.name == "nt":
        # Don't look for tools in the workspace or a handed-off artifact.
        return str(regular(Path(os.environ["ProgramFiles"]) / "7-Zip/7z.exe"))
    tool = shutil.which("7zz") or shutil.which("7z")
    if not tool:
        raise ValueError("the 7-Zip CLI with the NSIS reader is required")
    return tool


def read_nsis(installer: Path, dest: Path, expected: dict[str, Path]) -> None:
    # Force NSIS: otherwise 7-Zip will also accept a ZIP renamed to .exe.
    # 7-Zip reports $INSTDIR files relative to install root, and plugin files
    # under literal $PLUGINSDIR. Never search for a basename/suffix instead.
    tool = seven_zip()
    args = ["-tNsis", "-sccUTF-8", "--", str(regular(installer).resolve())]
    listing = subprocess.run([tool, "l", "-ba", "-slt", *args], check=True, capture_output=True,
                             encoding="utf-8", cwd=dest.parent, timeout=120).stdout
    found = set()
    for record in listing.strip("\r\n").split("\n\n"):
        lines = record.splitlines()
        if not lines or not lines[0].startswith("Path = ") or any(line.startswith("Path = ") for line in lines[1:]):
            raise ValueError("invalid NSIS member listing")
        name = lines[0][7:].replace("\\", "/")
        if name in found or (name not in expected and name not in AUXILIARY):
            raise ValueError(f"duplicate or unexpected NSIS path: {name!r}")
        found.add(name)
        if name in expected:
            sizes = [line[7:] for line in lines if line.startswith("Size = ")]
            if sizes != [str(regular(expected[name]).stat().st_size)]:
                raise ValueError(f"NSIS member size mismatch: {name}")
    if not expected.keys() <= found:
        raise ValueError(f"missing installed NSIS paths: {sorted(expected.keys() - found)}")
    # One pass over solid LZMA. Only fixed, already-admitted names can reach
    # the extractor; -spd disables wildcard matching. No overwrites/reuse.
    subprocess.run([tool, "x", "-bd", "-spd", f"-o{dest}", *args, *(str(Path(name)) for name in sorted(expected))], check=True,
                   cwd=dest.parent, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)


def installed_receipt(source_sha: str, target: str, shell_sha256: str, driver_sha256: str) -> dict:
    if (target != TARGET or not re.fullmatch("[0-9a-f]{40}", source_sha)
            or not all(re.fullmatch("[0-9a-f]{64}", h) for h in (shell_sha256, driver_sha256))):
        raise ValueError("invalid release source, target, or signed job digests")
    return {"source_sha": source_sha, "target": target, "installed_sha256": {SHELL: shell_sha256, DRIVER: driver_sha256}}


def check_final(installer: Path, installer_sha256: str, receipt: Path, receipt_sha256: str,
                shell_sha256: str, driver_sha256: str, source_sha: str, target: str) -> None:
    expected = installed_receipt(source_sha, target, shell_sha256, driver_sha256)
    if digest(installer) != installer_sha256:
        raise ValueError("installer does not match outer signer digest")
    raw = pinned_receipt(receipt, receipt_sha256)

    def unique_keys(pairs: list) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate installed receipt key")
        return result

    if json.loads(raw, object_pairs_hook=unique_keys) != expected:
        raise ValueError("installed receipt does not match release identity and signed outputs")


def produce(installer: Path, source_sha: str, target: str, shell_sha256: str, driver_sha256: str,
            resources: Path, output_directory: Path, input_receipt: Path | None = None,
            input_receipt_sha256: str | None = None, prepared_driver_sha256: str | None = None) -> None:
    approved = installed_receipt(source_sha, target, shell_sha256, driver_sha256)
    if os.path.lexists(output_directory):
        raise ValueError("receipt output directory must be new")
    staged = staged_paths(resources)
    pinned = {}
    if any(v is not None for v in (input_receipt, input_receipt_sha256, prepared_driver_sha256)):
        if input_receipt is None or input_receipt_sha256 is None or prepared_driver_sha256 is None:
            raise ValueError("supply all three compiler input receipt arguments together")
        sealed = check_inputs(resources.parent, source_sha, target, prepared_driver_sha256,
                              input_receipt, input_receipt_sha256)
        pinned = {name: sealed[producer_path] for name, producer_path in INSTALLED_INPUTS.items()}
    # Compare the NSIS copies of generated resources directly to the producer
    # evidence, not merely to a second measurement on the bundling runner.
    expected = {name: pinned[name] if name in pinned else digest(path) for name, path in staged.items()}
    if any(expected[name] != sha for name, sha in approved["installed_sha256"].items()):
        raise ValueError("staged PEs do not match trusted signed outputs")
    output_directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_directory.parent) as scratch:
        root = Path(scratch).resolve()
        extracted = root / "nsis"
        read_nsis(installer, extracted, staged)
        installed = {name: digest(extracted / name) for name in expected}
        for name in expected:
            if installed[name] != expected[name]:
                raise ValueError(f"installed hash mismatch: {name}")
        manifest = json.loads((extracted / MANIFEST).read_bytes())
        if manifest.get("archive_sha256") != installed[ARCHIVE] or manifest.get("archive") != "runtime.zip":
            raise ValueError("runtime manifest does not bind the installed runtime ZIP")
        vendors = vendor_hashes(extracted / ARCHIVE)
        if vendors != vendor_hashes(staged[ARCHIVE]):
            raise ValueError("installed runtime vendor PE hashes changed")
        receipt = installed_receipt(source_sha, target, installed[SHELL], installed[DRIVER])
        evidence = root / "evidence"
        evidence.mkdir()
        (extracted / DRIVER).rename(evidence / "cua-driver.exe")
        (evidence / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        evidence.rename(output_directory)
    print(f"Verified {len(expected)} installed files and {len(vendors)} unchanged runtime PEs "
          f"({len(VENDOR_EXES)} executable launchers).")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seal, check = (commands.add_parser(name) for name in ("seal-inputs", "check-inputs"))
    for command in (seal, check):
        command.add_argument("--directory", type=Path, required=True)
        for name in ("source-sha", "target", "driver-sha256"):
            command.add_argument(f"--{name}", required=True)
    seal.add_argument("--output", type=Path, required=True)
    check.add_argument("--receipt", type=Path, required=True)
    check.add_argument("--receipt-sha256", required=True)
    final = commands.add_parser("check-final")
    for name in ("installer", "receipt"):
        final.add_argument(f"--{name}", type=Path, required=True)
    for name in ("installer-sha256", "receipt-sha256", "source-sha", "target", "shell-sha256", "driver-sha256"):
        final.add_argument(f"--{name}", required=True)
    readback = commands.add_parser("readback")
    readback.add_argument("--input-receipt", type=Path)
    readback.add_argument("--input-receipt-sha256")
    readback.add_argument("--prepared-driver-sha256")
    for name in ("installer", "resources", "output-directory"):
        readback.add_argument(f"--{name}", type=Path, required=True)
    for name in ("source-sha", "target", "shell-sha256", "driver-sha256"):
        readback.add_argument(f"--{name}", required=True)
    argv = sys.argv[1:]
    if argv and argv[0].startswith("--") and argv[0] != "--help":
        argv = ["readback", *argv]  # Keep the existing flag-only invocation.
    options = vars(parser.parse_args(argv))
    handlers = {"seal-inputs": seal_inputs, "check-inputs": check_inputs, "readback": produce, "check-final": check_final}
    handler = handlers[options.pop("command")]
    handler(**options)


if __name__ == "__main__":
    main()
