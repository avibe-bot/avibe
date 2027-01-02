#!/usr/bin/env python3
"""Verify Android libiroh_ffi.so ELF alignment, API level, JNI exports and AAR/APK layout."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import sys
import zipfile

PAGE_ALIGN_16KB = 0x4000
ET_DYN = 3
PT_LOAD = 1
PT_NOTE = 4
SHT_STRTAB = 3
SHT_DYNSYM = 11
SHN_UNDEF = 0
STB_GLOBAL = 1
STB_WEAK = 2
STT_FUNC = 2
STV_DEFAULT = 0
NT_ANDROID_IDENT = 1
NT_GNU_BUILD_ID = 3
JNI_INIT_SYMBOL = "Java_computer_iroh_IrohAndroid_installAndroidContext"

ABI_SPECS = {
    "arm64-v8a": {"elf_class": 2, "machine": 183, "target": "aarch64-linux-android"},
    "armeabi-v7a": {"elf_class": 1, "machine": 40, "target": "armv7-linux-androideabi"},
    "x86": {"elf_class": 1, "machine": 3, "target": "i686-linux-android"},
    "x86_64": {"elf_class": 2, "machine": 62, "target": "x86_64-linux-android"},
}

EXPECTED_AAR_FILES = {
    "R.txt",
    "AndroidManifest.xml",
    "classes.jar",
    "META-INF/com/android/build/gradle/aar-metadata.properties",
    *(f"jni/{abi}/libiroh_ffi.so" for abi in ABI_SPECS),
}


class ElfCheckError(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ElfCheckError(message)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) & ~(alignment - 1)


def _cstr(blob: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(blob):
        return ""
    end = blob.find(b"\x00", offset)
    if end == -1:
        end = len(blob)
    return blob[offset:end].decode("utf-8", errors="replace")


def inspect_elf(data: bytes, abi: str, expected_api: int) -> dict:
    require(abi in ABI_SPECS, f"unknown Android ABI: {abi}")
    spec = ABI_SPECS[abi]
    require(len(data) >= 64 and data[:4] == b"\x7fELF", f"{abi}: not an ELF file")
    elf_class = data[4]
    elf_data = data[5]
    require(elf_data == 1, f"{abi}: expected little-endian ELF, got EI_DATA={elf_data}")
    require(elf_class == spec["elf_class"], f"{abi}: ELF class {elf_class} != {spec['elf_class']}")
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    require(e_type == ET_DYN, f"{abi}: expected shared object (ET_DYN), got e_type={e_type}")
    require(e_machine == spec["machine"], f"{abi}: ELF machine {e_machine} != {spec['machine']}")

    if elf_class == 1:
        e_phoff, e_shoff = struct.unpack_from("<II", data, 28)
        e_phentsize, e_phnum, e_shentsize, e_shnum = struct.unpack_from("<HHHH", data, 42)
    else:
        e_phoff, e_shoff = struct.unpack_from("<QQ", data, 32)
        e_phentsize, e_phnum, e_shentsize, e_shnum = struct.unpack_from("<HHHH", data, 54)

    require(e_phnum > 0 and e_phoff + e_phnum * e_phentsize <= len(data), f"{abi}: invalid program headers")

    load_segments: list[tuple[int, int, int]] = []
    android_api: int | None = None
    ndk_version: str | None = None
    ndk_build: str | None = None
    gnu_build_id: str | None = None

    for index in range(e_phnum):
        offset = e_phoff + index * e_phentsize
        if elf_class == 1:
            p_type, p_offset, p_vaddr, _paddr, p_filesz, _memsz, _flags, p_align = struct.unpack_from(
                "<IIIIIIII", data, offset
            )
        else:
            p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz, _memsz, p_align = struct.unpack_from(
                "<IIQQQQQQ", data, offset
            )
        if p_type == PT_LOAD:
            load_segments.append((p_offset, p_vaddr, p_align))
        elif p_type == PT_NOTE:
            require(p_offset + p_filesz <= len(data), f"{abi}: truncated PT_NOTE segment")
            step = 8 if p_align == 8 else 4
            pos = p_offset
            end = p_offset + p_filesz
            while pos + 12 <= end:
                namesz, descsz, ntype = struct.unpack_from("<III", data, pos)
                pos += 12
                if pos + namesz > end:
                    break
                name = data[pos : pos + namesz]
                pos = _align_up(pos + namesz, step)
                if pos + descsz > end:
                    break
                desc = data[pos : pos + descsz]
                pos = _align_up(pos + descsz, step)
                if name == b"Android\x00" and ntype == NT_ANDROID_IDENT and len(desc) >= 4:
                    android_api = struct.unpack_from("<I", desc, 0)[0]
                    if len(desc) >= 68:
                        ndk_version = desc[4:68].split(b"\x00", 1)[0].decode("ascii", errors="replace") or None
                    if len(desc) >= 132:
                        ndk_build = desc[68:132].split(b"\x00", 1)[0].decode("ascii", errors="replace") or None
                elif name == b"GNU\x00" and ntype == NT_GNU_BUILD_ID and desc:
                    gnu_build_id = desc.hex()

    require(bool(load_segments), f"{abi}: ELF has no PT_LOAD segments")
    bad_aligns = [hex(p_align) for _, _, p_align in load_segments if p_align != PAGE_ALIGN_16KB]
    require(not bad_aligns, f"{abi}: non-16KB PT_LOAD alignment(s): {', '.join(bad_aligns)}")
    bad_congruence = [
        f"p_offset={hex(p_offset)} p_vaddr={hex(p_vaddr)}"
        for p_offset, p_vaddr, _ in load_segments
        if (p_offset % PAGE_ALIGN_16KB) != (p_vaddr % PAGE_ALIGN_16KB)
    ]
    require(not bad_congruence, f"{abi}: 16KB PT_LOAD offset/vaddr congruence mismatch: {', '.join(bad_congruence)}")
    require(android_api is not None, f"{abi}: missing .note.android.ident API level")
    require(android_api == expected_api, f"{abi}: Android API level is {android_api}, expected {expected_api}")

    exported_jni = False
    if e_shnum > 0 and e_shoff > 0 and e_shoff + e_shnum * e_shentsize <= len(data):
        sections = []
        for index in range(e_shnum):
            offset = e_shoff + index * e_shentsize
            if elf_class == 1:
                sh = struct.unpack_from("<IIIIIIIIII", data, offset)
                sections.append({
                    "type": sh[1], "offset": sh[4], "size": sh[5], "link": sh[6], "entsize": sh[9],
                })
            else:
                sh = struct.unpack_from("<IIQQQQIIQQ", data, offset)
                sections.append({
                    "type": sh[1], "offset": sh[4], "size": sh[5], "link": sh[6], "entsize": sh[9],
                })
        for section in sections:
            if section["type"] != SHT_DYNSYM:
                continue
            link = section["link"]
            if link >= len(sections) or sections[link]["type"] != SHT_STRTAB:
                continue
            strtab = data[sections[link]["offset"] : sections[link]["offset"] + sections[link]["size"]]
            entsize = section["entsize"] or (16 if elf_class == 1 else 24)
            sym_end = section["offset"] + section["size"]
            pos = section["offset"]
            while pos + entsize <= sym_end:
                if elf_class == 1:
                    st_name, _val, _sz, st_info, st_other, st_shndx = struct.unpack_from("<IIIBBH", data, pos)
                else:
                    st_name, st_info, st_other, st_shndx, _val, _sz = struct.unpack_from("<IBBHQQ", data, pos)
                pos += entsize
                binding = st_info >> 4
                sym_type = st_info & 0x0F
                visibility = st_other & 0x03
                if (
                    st_shndx != SHN_UNDEF
                    and st_shndx < len(sections)
                    and binding in (STB_GLOBAL, STB_WEAK)
                    and sym_type == STT_FUNC
                    and visibility == STV_DEFAULT
                ):
                    if _cstr(strtab, st_name) == JNI_INIT_SYMBOL:
                        exported_jni = True
                        break
            if exported_jni:
                break

    require(exported_jni, f"{abi}: missing exported callable JNI function {JNI_INIT_SYMBOL}")
    return {
        "abi": abi,
        "target": spec["target"],
        "size": len(data),
        "sha256": sha256(data),
        "load_segments": len(load_segments),
        "load_alignment": hex(PAGE_ALIGN_16KB),
        "android_api": android_api,
        "ndk_version": ndk_version,
        "ndk_build": ndk_build,
        "gnu_build_id": gnu_build_id,
        "jni_symbol": JNI_INIT_SYMBOL,
    }


def verify_jni_dir(root: Path, expected_api: int) -> dict[str, dict]:
    require(root.is_dir(), f"JNI directory does not exist: {root}")
    results: dict[str, dict] = {}
    for abi in sorted(ABI_SPECS):
        path = root / abi / "libiroh_ffi.so"
        require(path.is_file(), f"missing native library: {path}")
        results[abi] = inspect_elf(path.read_bytes(), abi, expected_api)
    extra = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.relative_to(root).as_posix() not in {f"{a}/libiroh_ffi.so" for a in ABI_SPECS}
    )
    require(not extra, f"unexpected files in JNI directory: {', '.join(extra)}")
    return results


def verify_aar(aar_path: Path, expected_api: int, expected_classes_jar_sha256: str) -> dict:
    require(aar_path.is_file(), f"AAR does not exist: {aar_path}")
    with zipfile.ZipFile(aar_path) as archive:
        require(archive.testzip() is None, f"corrupt AAR zip: {aar_path}")
        names = [info.filename for info in archive.infolist() if not info.is_dir()]
        require(len(names) == len(set(names)), f"duplicate entries in AAR: {aar_path}")
        require(set(names) == EXPECTED_AAR_FILES, (
            f"unexpected AAR layout: missing={sorted(EXPECTED_AAR_FILES - set(names))}, "
            f"unexpected={sorted(set(names) - EXPECTED_AAR_FILES)}"
        ))
        manifest_text = archive.read("AndroidManifest.xml").decode("utf-8")
        require('package="computer.iroh.android"' in manifest_text, "AAR AndroidManifest package mismatch")
        match = re.search(r'android:minSdkVersion="(\d+)"', manifest_text)
        require(match is not None and int(match.group(1)) == expected_api,
                f"AAR AndroidManifest minSdkVersion is not {expected_api}")
        classes_sha = sha256(archive.read("classes.jar"))
        require(classes_sha == expected_classes_jar_sha256,
                f"AAR classes.jar SHA-256 mismatch: {classes_sha} != {expected_classes_jar_sha256}")
        libraries = {
            abi: inspect_elf(archive.read(f"jni/{abi}/libiroh_ffi.so"), abi, expected_api)
            for abi in sorted(ABI_SPECS)
        }
    return {
        "aar": aar_path.name,
        "aar_sha256": sha256(aar_path.read_bytes()),
        "classes_jar_sha256": classes_sha,
        "min_sdk": expected_api,
        "libraries": libraries,
    }


def verify_apk(
    apk_path: Path,
    expected_api: int,
    expected_aar_libraries: dict[str, dict] | None = None,
    rejected_so_sha256s: dict[str, str] | None = None,
) -> dict:
    require(apk_path.is_file(), f"APK does not exist: {apk_path}")
    with zipfile.ZipFile(apk_path) as archive:
        native_entries = {}
        for info in archive.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if name.startswith("lib/") or name.endswith((".so", ".dll", ".dylib")):
                require(name not in native_entries, f"duplicate native library in APK: {name}")
                native_entries[name] = info
        expected_native = {
            f"lib/{abi}/{lib}.so" for abi in ABI_SPECS for lib in ("libiroh_ffi", "libjnidispatch")
        }
        require(set(native_entries) == expected_native, (
            f"unexpected APK native libraries: missing={sorted(expected_native - set(native_entries))}, "
            f"unexpected={sorted(set(native_entries) - expected_native)}"
        ))
        libraries = {}
        for abi in sorted(ABI_SPECS):
            info = inspect_elf(archive.read(f"lib/{abi}/libiroh_ffi.so"), abi, expected_api)
            if expected_aar_libraries is not None:
                expected_lib = expected_aar_libraries[abi]
                if expected_lib.get("ndk_build"):
                    require(info["ndk_build"] == expected_lib["ndk_build"],
                            f"{abi}: APK NDK build {info['ndk_build']} != {expected_lib['ndk_build']}")
                if expected_lib.get("gnu_build_id"):
                    require(info["gnu_build_id"] == expected_lib["gnu_build_id"],
                            f"{abi}: APK libiroh_ffi.so GNU build-id {info['gnu_build_id']} != {expected_lib['gnu_build_id']}")
            if rejected_so_sha256s is not None and abi in rejected_so_sha256s:
                require(info["sha256"] != rejected_so_sha256s[abi],
                        f"{abi}: APK libiroh_ffi.so unexpectedly matches rejected control binary")
            libraries[abi] = info
    return {"apk": apk_path.name, "libraries": libraries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--jni-dir", type=Path, help="Verify <dir>/<abi>/libiroh_ffi.so for all four ABIs")
    mode.add_argument("--aar", type=Path, help="Verify an assembled iroh-android AAR")
    mode.add_argument("--apk", type=Path, help="Verify lib/<abi>/libiroh_ffi.so inside an APK")
    parser.add_argument("--expected-api", type=int, required=True, help="Expected Android ELF note API level")
    parser.add_argument("--classes-jar-sha256", help="Required classes.jar SHA-256 (for --aar)")
    parser.add_argument("--expected-aar", type=Path, help="Cross-check APK binaries against this AAR (for --apk)")
    parser.add_argument("--reject-apk", type=Path, help="Require APK libiroh_ffi.so hashes differ from this control APK")
    args = parser.parse_args(argv)
    try:
        if args.jni_dir is not None:
            result = verify_jni_dir(args.jni_dir, args.expected_api)
        elif args.aar is not None:
            require(bool(args.classes_jar_sha256), "--aar requires --classes-jar-sha256")
            result = verify_aar(args.aar, args.expected_api, args.classes_jar_sha256)
        else:
            aar_libraries = None
            if args.expected_aar is not None:
                require(bool(args.classes_jar_sha256), "--expected-aar requires --classes-jar-sha256")
                aar_libraries = verify_aar(args.expected_aar, args.expected_api, args.classes_jar_sha256)["libraries"]
            rejected = None
            if args.reject_apk is not None:
                with zipfile.ZipFile(args.reject_apk) as control:
                    rejected = {
                        abi: sha256(control.read(f"lib/{abi}/libiroh_ffi.so"))
                        for abi in sorted(ABI_SPECS)
                    }
            result = verify_apk(args.apk, args.expected_api, aar_libraries, rejected)
    except (ElfCheckError, OSError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
