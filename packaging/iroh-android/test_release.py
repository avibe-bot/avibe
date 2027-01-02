"""Offline qualification and publication contract tests for packaging/iroh-android."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


check_elf = _load("iroh_android_check_elf", "check_elf.py")
release = _load("iroh_android_release", "release.py")
publish_release = _load("iroh_android_publish_release", "publish_release.py")


def build_synthetic_elf(
    abi: str,
    *,
    load_align: int = check_elf.PAGE_ALIGN_16KB,
    load_offset: int = 0,
    load_vaddr: int = 0,
    api_level: int = 26,
    ndk_version: str = "r27c",
    ndk_build: str = "12479018",
    gnu_build_id: bytes | None = b"\xaa\xbb\xcc\xdd",
    include_jni_symbol: bool = True,
    jni_sym_type: int = check_elf.STT_FUNC,
    jni_sym_visibility: int = check_elf.STV_DEFAULT,
    e_type: int = check_elf.ET_DYN,
    machine_override: int | None = None,
) -> bytes:
    """Create a minimal valid 32-bit or 64-bit little-endian ELF for testing check_elf."""
    spec = check_elf.ABI_SPECS[abi]
    elf_class = spec["elf_class"]
    machine = spec["machine"] if machine_override is None else machine_override

    notes = bytearray()

    def add_note(name: bytes, ntype: int, desc: bytes) -> None:
        notes.extend(struct.pack("<III", len(name), len(desc), ntype))
        notes.extend(name)
        while len(notes) % 4:
            notes.append(0)
        notes.extend(desc)
        while len(notes) % 4:
            notes.append(0)

    android_desc = (
        struct.pack("<I", api_level)
        + ndk_version.encode("ascii").ljust(64, b"\x00")[:64]
        + ndk_build.encode("ascii").ljust(64, b"\x00")[:64]
    )
    add_note(b"Android\x00", check_elf.NT_ANDROID_IDENT, android_desc)
    if gnu_build_id is not None:
        add_note(b"GNU\x00", check_elf.NT_GNU_BUILD_ID, gnu_build_id)

    strtab = b"\x00"
    sym_name = check_elf.JNI_INIT_SYMBOL if include_jni_symbol else "other_symbol"
    sym_offset = len(strtab)
    strtab += sym_name.encode("utf-8") + b"\x00"
    st_info = (check_elf.STB_GLOBAL << 4) | (jni_sym_type & 0x0F)
    st_other = jni_sym_visibility & 0x03

    if elf_class == 1:
        ehdr_size, ph_size, sh_size, sym_size = 52, 32, 40, 16
        dynsym = b"\x00" * sym_size + struct.pack("<IIIBBH", sym_offset, 0x1000, 16, st_info, st_other, 1)
    else:
        ehdr_size, ph_size, sh_size, sym_size = 64, 56, 64, 24
        dynsym = b"\x00" * sym_size + struct.pack("<IBBHQQ", sym_offset, st_info, st_other, 1, 0x1000, 16)

    phoff = ehdr_size
    phnum = 2
    note_off = phoff + phnum * ph_size
    strtab_off = note_off + len(notes)
    dynsym_off = strtab_off + len(strtab)
    shoff = dynsym_off + len(dynsym)
    shnum = 3  # NULL, strtab (1), dynsym (2)

    ident = bytearray(16)
    ident[0:4] = b"\x7fELF"
    ident[4] = elf_class
    ident[5] = 1  # little-endian
    ident[6] = 1  # EV_CURRENT

    if elf_class == 1:
        ehdr = bytes(ident) + struct.pack(
            "<HHIIIIIHHHHHH",
            e_type, machine, 1, 0, phoff, shoff, 0, ehdr_size, ph_size, phnum, sh_size, shnum, 0,
        )
        ph_load = struct.pack("<IIIIIIII", check_elf.PT_LOAD, load_offset, load_vaddr, 0, 4096, 4096, 5, load_align)
        ph_note = struct.pack("<IIIIIIII", check_elf.PT_NOTE, note_off, note_off, note_off, len(notes), len(notes), 4, 4)
        sh_null = b"\x00" * sh_size
        sh_str = struct.pack("<IIIIIIIIII", 0, check_elf.SHT_STRTAB, 0, 0, strtab_off, len(strtab), 0, 0, 1, 0)
        sh_sym = struct.pack("<IIIIIIIIII", 0, check_elf.SHT_DYNSYM, 0, 0, dynsym_off, len(dynsym), 1, 1, 4, sym_size)
    else:
        ehdr = bytes(ident) + struct.pack(
            "<HHIQQQIHHHHHH",
            e_type, machine, 1, 0, phoff, shoff, 0, ehdr_size, ph_size, phnum, sh_size, shnum, 0,
        )
        ph_load = struct.pack("<IIQQQQQQ", check_elf.PT_LOAD, 5, load_offset, load_vaddr, 0, 4096, 4096, load_align)
        ph_note = struct.pack("<IIQQQQQQ", check_elf.PT_NOTE, 4, note_off, note_off, note_off, len(notes), len(notes), 4)
        sh_null = b"\x00" * sh_size
        sh_str = struct.pack("<IIQQQQIIQQ", 0, check_elf.SHT_STRTAB, 0, 0, strtab_off, len(strtab), 0, 0, 1, 0)
        sh_sym = struct.pack("<IIQQQQIIQQ", 0, check_elf.SHT_DYNSYM, 0, 0, dynsym_off, len(dynsym), 1, 1, 8, sym_size)

    return ehdr + ph_load + ph_note + bytes(notes) + strtab + dynsym + sh_null + sh_str + sh_sym


def build_synthetic_aar(
    path: Path,
    *,
    min_sdk: int = 26,
    api_level: int = 26,
    load_align: int = check_elf.PAGE_ALIGN_16KB,
    classes_bytes: bytes = b"synthetic-classes-jar",
    extra_entry: tuple[str, bytes] | None = None,
    elf_kwargs_by_abi: dict[str, dict] | None = None,
) -> dict[str, dict]:
    manifest = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android"\n'
        '    package="computer.iroh.android" >\n'
        f'    <uses-sdk android:minSdkVersion="{min_sdk}" />\n'
        "</manifest>\n"
    ).encode("utf-8")
    libraries = {}
    overrides = elf_kwargs_by_abi or {}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("R.txt", b"")
        archive.writestr("AndroidManifest.xml", manifest)
        archive.writestr("classes.jar", classes_bytes)
        archive.writestr("META-INF/com/android/build/gradle/aar-metadata.properties", b"aarFormatVersion=1.0\n")
        for abi in sorted(check_elf.ABI_SPECS):
            kw = {"load_align": load_align, "api_level": api_level, **overrides.get(abi, {})}
            elf = build_synthetic_elf(abi, **kw)
            archive.writestr(f"jni/{abi}/libiroh_ffi.so", elf)
            if not overrides:
                libraries[abi] = check_elf.inspect_elf(elf, abi, api_level)
        if extra_entry is not None:
            archive.writestr(extra_entry[0], extra_entry[1])
    return libraries


class ElfCheckTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def test_valid_32bit_and_64bit_android_elfs_pass(self):
        for abi in check_elf.ABI_SPECS:
            with self.subTest(abi=abi):
                elf = build_synthetic_elf(abi, api_level=26, load_align=0x4000, load_offset=0x4000, load_vaddr=0x8000)
                info = check_elf.inspect_elf(elf, abi, 26)
                self.assertEqual(info["android_api"], 26)
                self.assertEqual(info["load_alignment"], "0x4000")
                self.assertEqual(info["ndk_build"], "12479018")
                self.assertEqual(info["gnu_build_id"], "aabbccdd")

    def test_4kb_alignment_congruence_wrong_api_machine_and_non_callable_jni_fail(self):
        with self.assertRaisesRegex(check_elf.ElfCheckError, "non-16KB"):
            check_elf.inspect_elf(build_synthetic_elf("arm64-v8a", load_align=0x1000), "arm64-v8a", 26)
        with self.assertRaisesRegex(check_elf.ElfCheckError, "congruence mismatch"):
            check_elf.inspect_elf(
                build_synthetic_elf("arm64-v8a", load_align=0x4000, load_offset=0x1000, load_vaddr=0x2000),
                "arm64-v8a",
                26,
            )
        with self.assertRaisesRegex(check_elf.ElfCheckError, "Android API level"):
            check_elf.inspect_elf(build_synthetic_elf("arm64-v8a", api_level=21), "arm64-v8a", 26)
        with self.assertRaisesRegex(check_elf.ElfCheckError, "ELF machine"):
            check_elf.inspect_elf(build_synthetic_elf("arm64-v8a", machine_override=62), "arm64-v8a", 26)
        with self.assertRaisesRegex(check_elf.ElfCheckError, "missing exported callable JNI function"):
            check_elf.inspect_elf(build_synthetic_elf("x86_64", include_jni_symbol=False), "x86_64", 26)
        with self.assertRaisesRegex(check_elf.ElfCheckError, "missing exported callable JNI function"):
            check_elf.inspect_elf(
                build_synthetic_elf("arm64-v8a", jni_sym_visibility=2),  # STV_HIDDEN
                "arm64-v8a",
                26,
            )
        with self.assertRaisesRegex(check_elf.ElfCheckError, "missing exported callable JNI function"):
            check_elf.inspect_elf(
                build_synthetic_elf("arm64-v8a", jni_sym_type=1),  # STT_OBJECT
                "arm64-v8a",
                26,
            )

    def test_aar_and_apk_layout_checks_fail_closed(self):
        classes = b"published-classes-jar"
        classes_sha = hashlib.sha256(classes).hexdigest()
        aar = self.directory / "iroh-android-1.2.0-1.aar"
        build_synthetic_aar(aar, min_sdk=26, api_level=26, classes_bytes=classes)
        verified = check_elf.verify_aar(aar, 26, classes_sha)
        self.assertEqual(verified["min_sdk"], 26)

        bad_sdk = self.directory / "bad-sdk.aar"
        build_synthetic_aar(bad_sdk, min_sdk=24, api_level=26, classes_bytes=classes)
        with self.assertRaisesRegex(check_elf.ElfCheckError, "minSdkVersion"):
            check_elf.verify_aar(bad_sdk, 26, classes_sha)

        bad_extra = self.directory / "bad-extra.aar"
        build_synthetic_aar(bad_extra, min_sdk=26, api_level=26, classes_bytes=classes, extra_entry=("extra.txt", b"x"))
        with self.assertRaisesRegex(check_elf.ElfCheckError, "unexpected AAR layout"):
            check_elf.verify_aar(bad_extra, 26, classes_sha)

        bad_hidden_arm64 = self.directory / "bad-hidden-arm64.aar"
        build_synthetic_aar(
            bad_hidden_arm64,
            min_sdk=26,
            api_level=26,
            classes_bytes=classes,
            elf_kwargs_by_abi={"arm64-v8a": {"jni_sym_visibility": 2}},
        )
        with self.assertRaisesRegex(check_elf.ElfCheckError, "arm64-v8a: missing exported callable JNI function"):
            check_elf.verify_aar(bad_hidden_arm64, 26, classes_sha)

        with self.assertRaisesRegex(check_elf.ElfCheckError, "classes.jar SHA-256"):
            check_elf.verify_aar(aar, 26, "0" * 64)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.config = release.pins()
        self.tag = release.expected_tag(self.config)
        self.aar = release.aar_name(self.config)
        self.sha = "a" * 40
        self.env = {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/master",
            "GITHUB_REPOSITORY": "avibe-bot/avibe",
            "GITHUB_SHA": self.sha,
            "GITHUB_RUN_ID": "123",
        }

    def fixture(
        self,
        *,
        control_pm: int = 3,
        qualified_pm: int = 0,
        qualified_udp: int = 42,
        qualified_start: int = 1,
        qualified_end: int = 1,
        qualified_survived: bool = True,
    ):
        d = self.directory
        for item in list(d.iterdir()):
            if item.is_file():
                item.unlink()
        classes_bytes = b"fixture-published-classes-jar"
        classes_sha = hashlib.sha256(classes_bytes).hexdigest()
        aar_path = d / self.aar
        libraries = build_synthetic_aar(aar_path, min_sdk=26, api_level=26, classes_bytes=classes_bytes)
        aar_sha = release.digest(aar_path)
        (d / f"{self.aar}.sha256").write_text(f"{aar_sha}  {self.aar}\n", encoding="utf-8")

        manifest = {
            "iroh_ffi_tag": self.config["IROH_FFI_TAG"],
            "iroh_ffi_commit": self.config["IROH_FFI_COMMIT"],
            "iroh_core_version": self.config["IROH_CORE_VERSION"],
            "iroh_relay_version": self.config["IROH_RELAY_VERSION"],
            "noq_version": self.config["NOQ_VERSION"],
            "features": ["metrics", "tls-ring"],
            "resolved_iroh_features": ["metrics", "tls-ring", "unstable-net-report"],
            "excluded_iroh_features": ["fast-apple-datapath", "portmapper"],
            "rust_toolchain": self.config["RUST_VERSION"],
            "android_ndk_version": self.config["ANDROID_NDK_VERSION"],
            "android_min_sdk": int(self.config["ANDROID_MIN_SDK"]),
            "aar_name": self.aar,
            "aar_sha256": aar_sha,
            "upstream_aar_sha256": self.config["UPSTREAM_AAR_SHA256"],
            "classes_jar_sha256": classes_sha,
            "libraries": libraries,
        }
        (d / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        (d / "elf-check.log").write_text("0x4000\n", encoding="utf-8")
        (d / "gradle-verification.log").write_text(
            f"Dependency verification failed for {self.aar}\n", encoding="utf-8",
        )
        (d / "android-runtime-test.log").write_text("Android runtime qualification PASSED\n", encoding="utf-8")
        (d / "control-capture.log").write_text(
            "tcpdump_survived=true\n"
            "capture_start_markers=1\n"
            "capture_end_markers=1\n"
            "total_udp_packets=55\n"
            f"portmapper_packets={control_pm}\n",
            encoding="utf-8",
        )
        (d / "qualified-capture.log").write_text(
            f"tcpdump_survived={'true' if qualified_survived else 'false'}\n"
            f"capture_start_markers={qualified_start}\n"
            f"capture_end_markers={qualified_end}\n"
            f"total_udp_packets={qualified_udp}\n"
            f"portmapper_packets={qualified_pm}\n",
            encoding="utf-8",
        )
        runtime = {
            "schema_version": 1,
            "emulator_image": self.config["ANDROID_EMULATOR_IMAGE"],
            "emulator_api": int(self.config["ANDROID_EMULATOR_API"]),
            "android_min_sdk": int(self.config["ANDROID_MIN_SDK"]),
            "aar_name": self.aar,
            "aar_sha256": aar_sha,
            "gradle_strict_verification": True,
            "gradle_negative_refusal": True,
            "apk_elf_verified": True,
            "control": {
                "coordinate": "computer.iroh:iroh-android:1.2.0",
                "instrumentation_passed": True,
                "tcpdump_survived": True,
                "capture_start_markers": 1,
                "capture_end_markers": 1,
                "total_udp_packets": 55,
                "portmapper_packets": control_pm,
            },
            "qualified": {
                "coordinate": "bot.avibe.iroh:iroh-android:1.2.0-1",
                "kotlin_api_coordinate": "computer.iroh:iroh:1.2.0",
                "instrumentation_passed": True,
                "direct_connection_exercised": True,
                "tcpdump_survived": qualified_survived,
                "capture_start_markers": qualified_start,
                "capture_end_markers": qualified_end,
                "total_udp_packets": qualified_udp,
                "portmapper_packets": qualified_pm,
            },
        }
        (d / "android-runtime-test.json").write_text(json.dumps(runtime, indent=2), encoding="utf-8")
        for target in release.ANDROID_TARGETS:
            (d / f"feature-graph-{target}.txt").write_text(
                'iroh feature "metrics"\niroh feature "tls-ring"\n', encoding="utf-8",
            )

        merged_policy_sha = hashlib.sha256(release.merged_license_policy_bytes()).hexdigest()
        with zipfile.ZipFile(d / release.SUPPORT_NAME, "w") as archive:
            for name in ("LICENSE-APACHE", "LICENSE-MIT"):
                archive.writestr(f"LICENSES/iroh-ffi/{name}", "upstream license")
            for name in ("licenses/Apache-2.0.txt", "licenses/MIT.txt", "COPYRIGHT.html"):
                archive.writestr(f"LICENSES/rust-{self.config['RUST_VERSION']}/{name}", "Rust notice")
            inventory = [{"name": "iroh-ffi", "version": "1.2.0", "files": ["LICENSES/iroh-ffi/LICENSE-MIT"]}]
            archive.writestr("LICENSES/packages.json", json.dumps(inventory))
            archive.writestr("LICENSES/NOTICE.md", "MPL covered sources: registry-source upstream-source\n")
            archive.writestr("LICENSES/provenance.json", json.dumps({
                "targets": list(release.ANDROID_TARGETS),
                "packages": inventory,
                "policy_sha256": merged_policy_sha,
                "mpl_sources": [{
                    "name": "uniffi_bindgen",
                    "modification_status": "unmodified",
                    "registry_url": "registry-source",
                    "upstream_url": "upstream-source",
                }],
            }))
        return {**self.config, "UPSTREAM_CLASSES_JAR_SHA256": classes_sha}

    def test_prepare_matches_files_and_keeps_pin_pending(self):
        pins = self.fixture()
        with patch.object(release, "pins", return_value=pins):
            result = release.prepare(self.directory, self.tag, self.sha, "123")
        self.assertEqual(result["release_state"], "pending")
        self.assertEqual(result["iroh_core_version"], "1.4.1")
        self.assertEqual(result["android_min_sdk"], 26)
        self.assertEqual(result["source_commit"], self.sha)
        self.assertEqual(result["sha256"], release.digest(self.directory / self.aar))

    def test_runtime_capture_refusals_and_log_json_consistency(self):
        for name, kwargs, error in (
            ("control_no_portmapper", {"control_pm": 0}, "positive control did not emit"),
            ("qualified_emits_portmapper", {"qualified_pm": 1}, "qualified library emitted portmapper"),
            ("qualified_vacuous_capture", {"qualified_udp": 0}, "qualified capture recorded no UDP"),
            ("qualified_missing_start_marker", {"qualified_start": 0}, "qualified capture missing start marker"),
            ("qualified_missing_end_marker", {"qualified_end": 0}, "qualified capture missing end marker"),
            ("qualified_tcpdump_died", {"qualified_survived": False}, "qualified tcpdump did not survive"),
        ):
            with self.subTest(name=name):
                pins = self.fixture(**kwargs)
                with patch.object(release, "pins", return_value=pins):
                    with self.assertRaisesRegex(ValueError, error):
                        release.prepare(self.directory, self.tag, self.sha, "123")

        # Contradictory capture log (total_udp_packets=0) against positive JSON must fail.
        pins = self.fixture(qualified_udp=42)
        (self.directory / "qualified-capture.log").write_text(
            "tcpdump_survived=true\n"
            "capture_start_markers=1\n"
            "capture_end_markers=1\n"
            "total_udp_packets=0\n"
            "portmapper_packets=0\n",
            encoding="utf-8",
        )
        with patch.object(release, "pins", return_value=pins):
            with self.assertRaisesRegex(ValueError, "disagrees with JSON"):
                release.prepare(self.directory, self.tag, self.sha, "123")

    def test_unexpected_extra_file_in_dist_is_rejected(self):
        pins = self.fixture()
        (self.directory / "iroh-android-other.aar").write_bytes(b"stray unvalidated aar")
        with patch.object(release, "pins", return_value=pins):
            with self.assertRaisesRegex(ValueError, "unexpected file"):
                release.prepare(self.directory, self.tag, self.sha, "123")

    def test_forbidden_portmapper_feature_in_graph_refuses(self):
        pins = self.fixture()
        (self.directory / "feature-graph-aarch64-linux-android.txt").write_text(
            'iroh feature "metrics"\niroh feature "tls-ring"\niroh feature "portmapper"\n',
            encoding="utf-8",
        )
        with patch.object(release, "pins", return_value=pins):
            with self.assertRaisesRegex(ValueError, "forbidden feature"):
                release.prepare(self.directory, self.tag, self.sha, "123")

    def test_dispatch_authority_tag_family_and_collisions_refuse(self):
        release.publication_context(self.env, self.tag)
        for key, value in (
            ("GITHUB_EVENT_NAME", "pull_request"),
            ("GITHUB_REF", "refs/heads/topic"),
            ("GITHUB_REF", "refs/tags/v1.0.0"),
            ("GITHUB_REPOSITORY", "someone/fork"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                release.publication_context({**self.env, key: value}, self.tag)
        for tag in ("v1.2.0", "android-v0.1.2-1", "iroh-android-v1.2.0-0", "iroh-android-v1.2.0-2", ""):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release.publication_context(self.env, tag)

        for pages in (([[{"name": self.tag}]], [[]]), ([[]], [[{"tag_name": self.tag, "draft": True}]])):
            with self.subTest(pages=pages), patch.object(release, "gh_json", side_effect=pages):
                with self.assertRaisesRegex(ValueError, "already exists"):
                    release.refuse_existing_tag(self.tag)
        with patch.object(release, "gh_json", side_effect=subprocess.CalledProcessError(1, "gh")):
            with self.assertRaises(subprocess.CalledProcessError):
                release.refuse_existing_tag(self.tag)
        with patch.object(release, "gh_json", return_value=[[]]):
            release.refuse_existing_tag(self.tag)

    def test_support_merges_overlay_policy_and_verifies_target_graphs(self):
        self.fixture()
        source = self.directory / "upstream"
        source.mkdir()
        (source / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
        for name in ("LICENSE-APACHE", "LICENSE-MIT"):
            (source / name).write_text("upstream license fixture", encoding="utf-8")
        rust_notices = self.directory / "share/doc/rust"
        (rust_notices / "licenses").mkdir(parents=True)
        for name in ("licenses/Apache-2.0.txt", "licenses/MIT.txt", "COPYRIGHT.html", "COPYRIGHT-library.html"):
            (rust_notices / name).write_text("Rust distribution notice", encoding="utf-8")
        for target in release.ANDROID_TARGETS:
            (self.directory / f"feature-graph-{target}.txt").write_text("jni v0.22.4\n", encoding="utf-8")

        def collect(lockfile, targets, toolchain, package, policy, output):
            merged = json.loads(policy.read_text(encoding="utf-8"))
            self.assertIn("jni-0.22.4", merged["packages"])
            self.assertIn("iroh-1.4.1", merged["packages"])
            self.assertEqual(targets, list(release.ANDROID_TARGETS))
            output.mkdir(parents=True)
            (output / "NOTICE.md").write_text("MPL covered sources\n", encoding="utf-8")
            return {"counts": {"standard": 1}, "mpl_sources": [], "packages": [{"name": "jni", "version": "0.22.4"}]}

        with patch.object(release, "collect_notices", side_effect=collect), \
             patch.object(release.subprocess, "check_output", return_value=str(self.directory)):
            release.support_bundle(source, self.directory, source / "Cargo.lock", list(release.ANDROID_TARGETS))
        with zipfile.ZipFile(self.directory / release.SUPPORT_NAME) as archive:
            self.assertIn(f"LICENSES/rust-{self.config['RUST_VERSION']}/COPYRIGHT-library.html", archive.namelist())
            self.assertIn("LICENSES/iroh-ffi/LICENSE-MIT", archive.namelist())

        (self.directory / "feature-graph-x86_64-linux-android.txt").write_text("other v1.0.0\n", encoding="utf-8")
        with patch.object(release, "collect_notices", side_effect=collect), \
             patch.object(release.subprocess, "check_output", return_value=str(self.directory)):
            with self.assertRaisesRegex(ValueError, "differs from qualified"):
                release.support_bundle(source, self.directory, source / "Cargo.lock", list(release.ANDROID_TARGETS))

    def test_publication_commands_require_backstop_but_pr_dry_run_does_not(self):
        for command, explicit_tag in (("prepare", False), ("prepare", True), ("preflight", True)):
            for proof_succeeds in (False, True):
                with self.subTest(command=command, explicit_tag=explicit_tag, proof_succeeds=proof_succeeds):
                    pins = self.fixture()
                    if command == "preflight":
                        with patch.object(release, "pins", return_value=pins):
                            release.prepare(self.directory, self.tag, self.sha, "123")
                    argv = ["release.py", command, "--directory", str(self.directory)]
                    if explicit_tag:
                        argv += ["--tag", self.tag]
                    failure = None if proof_succeeds else subprocess.CalledProcessError(1, "backstop")
                    with patch.object(release, "pins", return_value=pins), \
                         patch.dict(release.os.environ, self.env, clear=True), \
                         patch.object(sys, "argv", argv), \
                         patch.object(release, "gh_json", return_value=[[]]), \
                         patch.object(release.subprocess, "run", side_effect=failure) as backstop:
                        if explicit_tag and not proof_succeeds:
                            with self.assertRaises(subprocess.CalledProcessError):
                                release.main()
                        else:
                            release.main()
                    if explicit_tag:
                        backstop.assert_called_once_with([
                            sys.executable,
                            str(release.ROOT / "scripts/ci_release_backstop.py"),
                            "--repository", "avibe-bot/avibe", "--source-sha", self.sha,
                        ], check=True)
                    else:
                        backstop.assert_not_called()
                    if command == "prepare" and explicit_tag and not proof_succeeds:
                        self.assertFalse((self.directory / release.RELEASE_NAME).exists())
                    else:
                        state = release.read_json(self.directory / release.RELEASE_NAME)["release_state"]
                        self.assertEqual(state, "published" if command == "preflight" and proof_succeeds else "pending")

    def test_create_only_publisher_uploads_verified_set_and_refuses_conflicts(self):
        pins = self.fixture()
        with patch.object(release, "pins", return_value=pins):
            candidate = release.prepare(self.directory, self.tag, self.sha, "123")
        candidate["release_state"] = "published"
        (self.directory / release.RELEASE_NAME).write_text(json.dumps(candidate, indent=2), encoding="utf-8")

        class FakeClient:
            def __init__(
                self,
                *,
                fail_ref=False,
                existing_draft=False,
                move_ref_before_finalize=False,
                mutate_draft_assets=None,
                draft_turned_public=False,
            ):
                self.fail_ref = fail_ref
                self.existing_draft = existing_draft
                self.move_ref_before_finalize = move_ref_before_finalize
                self.mutate_draft_assets = mutate_draft_assets
                self.draft_turned_public = draft_turned_public
                self.calls = []
                self.uploaded = []
                self.draft_created = False
                self._next_asset_id = 100

            def _draft_assets(self):
                assets = [dict(item) for item in self.uploaded]
                if self.mutate_draft_assets is not None:
                    self.mutate_draft_assets(assets)
                return assets

            def list_releases(self):
                self.calls.append("list_releases")
                if self.existing_draft:
                    return [{"id": 99, "tag_name": "iroh-android-v1.2.0-1", "draft": True}]
                if self.draft_created:
                    return [{
                        "id": 42,
                        "tag_name": "iroh-android-v1.2.0-1",
                        "draft": not self.draft_turned_public,
                        "assets": self._draft_assets(),
                    }]
                return []

            def get_release(self, release_id):
                self.calls.append(("get_release", release_id))
                return {
                    "id": release_id,
                    "tag_name": "iroh-android-v1.2.0-1",
                    "draft": not self.draft_turned_public,
                    "assets": self._draft_assets(),
                }

            def create_tag_ref(self, tag, sha):
                self.calls.append(("create_tag_ref", tag, sha))
                if self.fail_ref:
                    raise publish_release.PublishError("GitHub API POST failed (HTTP 422): Reference already exists")
                return {"ref": f"refs/tags/{tag}", "object": {"sha": sha}}

            def create_draft_release(self, tag, sha, name, body):
                self.calls.append(("create_draft_release", tag, sha))
                self.draft_created = True
                return {
                    "id": 42,
                    "tag_name": tag,
                    "draft": True,
                    "assets": [],
                    "upload_url": "https://uploads.github.com/repos/avibe-bot/avibe/releases/42/assets{?name,label}",
                }

            def upload_asset(self, upload_url, path):
                data = path.read_bytes()
                self._next_asset_id += 1
                receipt = {
                    "id": self._next_asset_id,
                    "name": path.name,
                    "state": "uploaded",
                    "size": len(data),
                    "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
                }
                self.uploaded.append(receipt)
                return dict(receipt)

            def get_tag_ref(self, tag):
                self.calls.append(("get_tag_ref", tag))
                return {"ref": f"refs/tags/{tag}", "object": {"sha": ("b" * 40) if self.move_ref_before_finalize else "a" * 40}}

            def finalize_release(self, release_id):
                self.calls.append(("finalize_release", release_id))
                return {
                    "id": release_id,
                    "tag_name": "iroh-android-v1.2.0-1",
                    "draft": False,
                    "assets": self._draft_assets(),
                }

        ok_client = FakeClient()
        finalized = publish_release.publish_release(ok_client, self.directory, self.tag, self.env)
        self.assertEqual(finalized["id"], 42)
        self.assertFalse(finalized["draft"])
        self.assertEqual(
            {item["name"] for item in ok_client.uploaded},
            set(candidate["assets"].keys()) | {release.RELEASE_NAME},
        )
        self.assertIn(("get_release", 42), ok_client.calls)
        self.assertIn(("finalize_release", 42), ok_client.calls)

        # Existing draft blocks before tag creation.
        draft_client = FakeClient(existing_draft=True)
        with self.assertRaisesRegex(publish_release.PublishError, "already exists"):
            publish_release.publish_release(draft_client, self.directory, self.tag, self.env)
        self.assertEqual(draft_client.calls, ["list_releases"])

        # Concurrent ref creation (HTTP 422) blocks before creating or adopting any release.
        ref_client = FakeClient(fail_ref=True)
        with self.assertRaisesRegex(publish_release.PublishError, "HTTP 422"):
            publish_release.publish_release(ref_client, self.directory, self.tag, self.env)
        self.assertFalse(ref_client.draft_created)

        # Moved tag ref blocks before finalizing draft.
        moved_client = FakeClient(move_ref_before_finalize=True)
        with self.assertRaisesRegex(publish_release.PublishError, "moved before finalization"):
            publish_release.publish_release(moved_client, self.directory, self.tag, self.env)
        self.assertNotIn(("finalize_release", 42), moved_client.calls)

        # Release already turned public blocks before finalize.
        public_client = FakeClient(draft_turned_public=True)
        with self.assertRaisesRegex(publish_release.PublishError, "non-draft"):
            publish_release.publish_release(public_client, self.directory, self.tag, self.env)
        self.assertNotIn(("finalize_release", 42), public_client.calls)

        # Removed, extra, replaced-ID, wrong-digest, wrong-size, or non-uploaded draft asset blocks before finalize.
        draft_tamper_cases = [
            ("removed_asset", lambda assets: assets.pop(), "asset set differs"),
            ("extra_asset", lambda assets: assets.append({
                "id": 999, "name": "evil.aar", "state": "uploaded", "size": 4, "digest": "sha256:" + "0" * 64,
            }), "asset set differs"),
            ("replaced_id", lambda assets: assets[0].__setitem__("id", 9999), "asset id mismatch"),
            ("replaced_digest", lambda assets: assets[0].__setitem__("digest", "sha256:" + "0" * 64), "digest mismatch"),
            ("replaced_size", lambda assets: assets[0].__setitem__("size", assets[0]["size"] + 1), "size mismatch"),
            ("incomplete_state", lambda assets: assets[0].__setitem__("state", "starter"), "not in uploaded state"),
        ]
        for label, mutator, expected_error in draft_tamper_cases:
            with self.subTest(tamper=label):
                tampered_client = FakeClient(mutate_draft_assets=mutator)
                with self.assertRaisesRegex(publish_release.PublishError, expected_error):
                    publish_release.publish_release(tampered_client, self.directory, self.tag, self.env)
                self.assertNotIn(("finalize_release", 42), tampered_client.calls)

        # Extra unvalidated file in dist blocks before touching GitHub.
        (self.directory / "stray.aar").write_bytes(b"extra")
        stray_client = FakeClient()
        with self.assertRaisesRegex(publish_release.PublishError, "unvalidated files"):
            publish_release.publish_release(stray_client, self.directory, self.tag, self.env)
        self.assertEqual(stray_client.calls, [])

    def test_source_sha_ancestor_support_and_refusals(self):
        ancestor_sha = "c" * 40
        pins = self.fixture()
        with patch.object(release, "pins", return_value=pins), \
             patch.dict(release.os.environ, self.env, clear=True), \
             patch.object(
                 sys, "argv",
                 ["release.py", "prepare", "--directory", str(self.directory), "--tag", self.tag, "--source-sha", ancestor_sha],
             ), \
             patch.object(release, "gh_json", return_value=[[]]), \
             patch.object(release.subprocess, "run") as backstop:
            release.main()
        backstop.assert_called_once_with([
            sys.executable,
            str(release.ROOT / "scripts/ci_release_backstop.py"),
            "--repository", "avibe-bot/avibe", "--source-sha", ancestor_sha,
        ], check=True)
        candidate = release.read_json(self.directory / release.RELEASE_NAME)
        self.assertEqual(candidate["source_commit"], ancestor_sha)
        candidate["release_state"] = "published"
        (self.directory / release.RELEASE_NAME).write_text(json.dumps(candidate, indent=2), encoding="utf-8")

        class AncestorClient:
            def __init__(self, *, is_ancestor: bool):
                self.is_ancestor = is_ancestor
                self.calls = []
                self.uploaded = []
                self.draft_created = False
                self._next_id = 200

            def compare_commits(self, base, head):
                self.calls.append(("compare_commits", base, head))
                if not self.is_ancestor:
                    return {"status": "diverged", "merge_base_commit": {"sha": "d" * 40}}
                return {"status": "ahead", "merge_base_commit": {"sha": base}}

            def list_releases(self):
                if self.draft_created:
                    return [{"id": 77, "tag_name": "iroh-android-v1.2.0-1", "draft": True, "assets": list(self.uploaded)}]
                return []

            def get_release(self, release_id):
                return {"id": release_id, "tag_name": "iroh-android-v1.2.0-1", "draft": True, "assets": list(self.uploaded)}

            def create_tag_ref(self, tag, sha):
                self.calls.append(("create_tag_ref", tag, sha))
                return {"ref": f"refs/tags/{tag}", "object": {"sha": sha}}

            def create_draft_release(self, tag, sha, name, body):
                self.calls.append(("create_draft_release", tag, sha))
                self.draft_created = True
                return {
                    "id": 77,
                    "tag_name": tag,
                    "draft": True,
                    "assets": [],
                    "upload_url": "https://uploads.github.com/repos/avibe-bot/avibe/releases/77/assets{?name,label}",
                }

            def upload_asset(self, upload_url, path):
                data = path.read_bytes()
                self._next_id += 1
                receipt = {
                    "id": self._next_id,
                    "name": path.name,
                    "state": "uploaded",
                    "size": len(data),
                    "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
                }
                self.uploaded.append(receipt)
                return dict(receipt)

            def get_tag_ref(self, tag):
                return {"ref": f"refs/tags/{tag}", "object": {"sha": ancestor_sha}}

            def finalize_release(self, release_id):
                self.calls.append(("finalize_release", release_id))
                return {"id": release_id, "tag_name": "iroh-android-v1.2.0-1", "draft": False, "assets": list(self.uploaded)}

        bad_client = AncestorClient(is_ancestor=False)
        with self.assertRaisesRegex(publish_release.PublishError, "not an ancestor"):
            publish_release.publish_release(bad_client, self.directory, self.tag, self.env, source_sha=ancestor_sha)
        self.assertEqual(bad_client.calls, [("compare_commits", ancestor_sha, self.sha)])

        good_client = AncestorClient(is_ancestor=True)
        finalized = publish_release.publish_release(
            good_client, self.directory, self.tag, self.env, source_sha=ancestor_sha,
        )
        self.assertEqual(finalized["id"], 77)
        self.assertIn(("compare_commits", ancestor_sha, self.sha), good_client.calls)
        self.assertIn(("create_tag_ref", self.tag, ancestor_sha), good_client.calls)

    def test_workflow_upload_paths_are_explicit_without_globs(self):
        workflow_text = (release.ROOT / ".github/workflows/iroh-android-gate.yml").read_text(encoding="utf-8")
        self.assertNotIn("iroh-android-*.aar", workflow_text)
        self.assertNotIn("feature-graph-*.txt", workflow_text)
        self.assertNotIn("softprops/action-gh-release", workflow_text)
        self.assertNotIn("iroh-android-gate-${{ github.sha }}", workflow_text)
        self.assertNotIn("iroh-android-support-${{ github.sha }}", workflow_text)
        self.assertNotIn("iroh-android-release-candidate-${{ github.sha }}", workflow_text)
        self.assertIn("needs.gate.outputs.source_sha", workflow_text)
        self.assertIn(self.aar, workflow_text)
        for target in release.ANDROID_TARGETS:
            self.assertIn(f"feature-graph-{target}.txt", workflow_text)

    def test_auxiliary_tag_is_neither_product_nor_android_app_release(self):
        version_helpers = _load("version_helpers", "../../scripts/release_package_version.py")
        mirror_helpers = _load("mirror_helpers", "../../scripts/release_mirror.py")
        self.assertIsNone(version_helpers.official_stable_version_key(self.tag))
        self.assertFalse(mirror_helpers.avibe_asset_tag(self.tag))


if __name__ == "__main__":
    unittest.main()
