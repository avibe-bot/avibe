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
import tempfile
import zipfile


TARGET = "x86_64-pc-windows-msvc"
SHELL = "avibe-desktop.exe"
DRIVER = "computer-use/cua-driver.exe"
ARCHIVE = "runtime/runtime.zip"
MANIFEST = "runtime/runtime-manifest.json"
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


def staged_paths(resources: Path) -> dict[str, Path]:
    binary = resources / "binaries" / f"cua-driver-{TARGET}.exe"
    return {
        SHELL: resources.parent / "target/release" / SHELL,
        DRIVER: binary,
        "computer-use/driver-provenance.json": binary.with_suffix(".exe.provenance.json"),
        **{f"computer-use/{name}": resources.parent / "cua-driver" / name for name in (
            "policy.yaml", "tools-windows-v0.31.0.json", "LICENSE.md", "sources.json",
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


def produce(installer: Path, source_sha: str, target: str, shell_sha256: str, driver_sha256: str,
            resources: Path, output_directory: Path) -> None:
    if (target != TARGET or not re.fullmatch("[0-9a-f]{40}", source_sha)
            or not all(re.fullmatch("[0-9a-f]{64}", h) for h in (shell_sha256, driver_sha256))):
        raise ValueError("invalid release source, target, or signed job digests")
    if os.path.lexists(output_directory):
        raise ValueError("receipt output directory must be new")
    staged = staged_paths(resources)
    expected = {name: digest(path) for name, path in staged.items()}
    if (expected[SHELL], expected[DRIVER]) != (shell_sha256, driver_sha256):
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
        receipt = {"source_sha": source_sha, "target": target,
                   "installed_sha256": {name: installed[name] for name in (SHELL, DRIVER)}}
        evidence = root / "evidence"
        evidence.mkdir()
        (extracted / DRIVER).rename(evidence / "cua-driver.exe")
        (evidence / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        evidence.rename(output_directory)
    print(f"Verified {len(expected)} installed files and {len(vendors)} unchanged runtime PEs "
          f"({len(VENDOR_EXES)} executable launchers).")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("installer", "resources", "output-directory"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("source-sha", "target", "shell-sha256", "driver-sha256"):
        parser.add_argument(f"--{name}", required=True)
    produce(**vars(parser.parse_args()))


if __name__ == "__main__":
    main()
