#!/usr/bin/env python3
"""Read-only packaging and validation for the owner-triggered Android iroh release job.

This program never creates a tag or release. Only the workflow's guarded action
can publish. Run with --help for the support, manifest and pre-publication checks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
from check_elf import verify_aar  # noqa: E402
from scripts.cargo_notices import collect_notices  # noqa: E402

REPOSITORY = "avibe-bot/avibe"
SUPPORT_NAME = "iroh-android-support.zip"
RELEASE_NAME = "iroh-android-release.json"
BASE_POLICY = ROOT / "packaging" / "iroh-apple" / "license-sources.json"
ANDROID_POLICY_OVERLAY = ROOT / "android" / "licenses" / "iroh-rust-policy-overlay.json"
ANDROID_TARGETS = (
    "aarch64-linux-android",
    "armv7-linux-androideabi",
    "i686-linux-android",
    "x86_64-linux-android",
)
FORBIDDEN_FEATURE_RE = re.compile(
    r'iroh feature "fast-apple-datapath"|noq feature "fast-apple-datapath"|'
    r'noq-udp feature "fast-apple-datapath"|iroh feature "portmapper"'
)
LOCAL_DISCOVERY_RE = re.compile(
    r'(?:^|[^A-Za-z0-9])(address[-_ ]?lookup|dns[-_ ]?sd|dnssd|local[-_ ]?net(?:work)?|'
    r'mdns|m[-_ ]?dns|multicast|service[-_ ]?discovery|zeroconf)(?:[^A-Za-z0-9]|$)',
    re.IGNORECASE,
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def pins() -> dict[str, str]:
    result = {}
    for line in (HERE / "versions.env").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            result[key] = shlex.split(value)[0]
    return result


def aar_name(config: dict[str, str]) -> str:
    version = config["IROH_FFI_TAG"].removeprefix("v")
    return f"iroh-android-{version}-{config['IROH_ANDROID_REVISION']}.aar"


def expected_tag(config: dict[str, str]) -> str:
    return f"iroh-android-{config['IROH_FFI_TAG']}-{config['IROH_ANDROID_REVISION']}"


def validate_tag(tag: str, config: dict[str, str]) -> None:
    require(bool(re.fullmatch(r"iroh-android-v\d+\.\d+\.\d+-[1-9]\d*", tag)), "invalid tag family")
    require(tag == expected_tag(config), "tag does not match pinned upstream version and revision")


def merged_license_policy_bytes(
    base_path: Path = BASE_POLICY,
    overlay_path: Path = ANDROID_POLICY_OVERLAY,
) -> bytes:
    base_bytes = base_path.read_bytes()
    base = json.loads(base_bytes.decode("utf-8"))
    overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
    require(overlay.get("schema_version") == 1, "unknown Android license policy overlay schema")
    require(
        overlay.get("base_policy_sha256") == hashlib.sha256(base_bytes).hexdigest(),
        "Android license policy overlay names a different base policy",
    )
    merged = json.loads(json.dumps(base))
    for expression, selected in overlay.get("expressions", {}).items():
        require(expression not in merged["expressions"], f"duplicate Android policy expression: {expression}")
        merged["expressions"][expression] = selected
    for package, rule in overlay.get("packages", {}).items():
        require(package not in merged["packages"], f"duplicate Android policy package: {package}")
        merged["packages"][package] = rule
    return (json.dumps(merged, indent=2, sort_keys=True) + "\n").encode("utf-8")


def support_bundle(source: Path, output: Path, lockfile: Path, targets: list[str]) -> None:
    """Keep the qualified AAR unchanged and carry its target-resolved notices."""
    config = pins()
    sysroot = Path(subprocess.check_output(
        ["rustc", f"+{config['RUST_VERSION']}", "--print", "sysroot"], text=True,
    ).strip())
    rust_notices = sysroot / "share/doc/rust"
    policy_bytes = merged_license_policy_bytes()
    with tempfile.TemporaryDirectory(prefix="iroh-android-notices-") as temporary:
        temp_dir = Path(temporary)
        policy_path = temp_dir / "merged-license-sources.json"
        policy_path.write_bytes(policy_bytes)
        notices = temp_dir / "LICENSES"
        result = collect_notices(
            lockfile, targets, config["RUST_VERSION"], "iroh-ffi", policy_path, notices,
        )
        qualified = set()
        for target in targets:
            graph = (output / f"feature-graph-{target}.txt").read_text(encoding="utf-8")
            coordinates = set(re.findall(r"(?:^|[\s─├└│])([A-Za-z0-9_-]+) v([^\s]+)", graph, re.M))
            require(bool(coordinates), f"missing qualified package graph: {target}")
            qualified.update(coordinates)
        require(
            {(p["name"], p["version"]) for p in result["packages"]} == qualified,
            "notice inventory differs from qualified target graphs",
        )
        with zipfile.ZipFile(output / SUPPORT_NAME, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(notices.rglob("*")):
                if path.is_file():
                    archive.write(path, f"LICENSES/{path.relative_to(notices).as_posix()}")
    with zipfile.ZipFile(output / SUPPORT_NAME, "a", zipfile.ZIP_DEFLATED) as archive:
        for name in ("LICENSE-APACHE", "LICENSE-MIT"):
            archive.write(source / name, f"LICENSES/iroh-ffi/{name}")
        rust_prefix = f"LICENSES/rust-{config['RUST_VERSION']}"
        for name in ("COPYRIGHT.html", "licenses/Apache-2.0.txt", "licenses/MIT.txt"):
            require((rust_notices / name).is_file(), f"missing Rust distribution notice: {name}")
        rust_files = [rust_notices / "COPYRIGHT.html", *sorted((rust_notices / "licenses").rglob("*"))]
        library_copyright = rust_notices / "COPYRIGHT-library.html"
        if library_copyright.is_file():
            rust_files.append(library_copyright)
        for path in rust_files:
            if path.is_file():
                archive.write(path, f"{rust_prefix}/{path.relative_to(rust_notices).as_posix()}")
    print(f"Collected target-resolved Android notices: {result['counts']}")


def qualification_files(directory: Path, config: dict[str, str], *, allow_release_manifest: bool = False) -> list[Path]:
    aar = aar_name(config)
    names = [
        aar, f"{aar}.sha256", SUPPORT_NAME, "manifest.json",
        "elf-check.log", "gradle-verification.log",
        "android-runtime-test.json", "android-runtime-test.log",
        "control-capture.log", "qualified-capture.log",
        *(f"feature-graph-{target}.txt" for target in ANDROID_TARGETS),
    ]
    expected_set = set(names)
    allowed_set = expected_set | ({RELEASE_NAME} if allow_release_manifest else set())
    actual_entries = list(directory.iterdir())
    unexpected = sorted(
        entry.name for entry in actual_entries
        if not entry.is_file() or entry.is_symlink() or entry.name not in allowed_set
    )
    require(not unexpected, f"unexpected file(s) in qualification directory: {', '.join(unexpected)}")
    result = [directory / name for name in names]
    for path in result:
        require(path.is_file() and path.stat().st_size > 0, f"missing artifact: {path.name}")
    return result


def parse_capture_log(path: Path, label: str) -> dict[str, int | bool]:
    text = path.read_text(encoding="utf-8")
    values: dict[str, str] = {}
    for key in (
        "tcpdump_survived",
        "capture_start_markers",
        "capture_end_markers",
        "total_udp_packets",
        "portmapper_packets",
    ):
        matches = re.findall(rf"^{re.escape(key)}=([^\r\n]+)$", text, re.M)
        require(len(matches) == 1, f"{label} capture log must declare one exact {key}= line")
        values[key] = matches[0]
    require(values["tcpdump_survived"] == "true", f"{label} capture log does not report tcpdump_survived=true")
    parsed: dict[str, int | bool] = {"tcpdump_survived": True}
    for key in ("capture_start_markers", "capture_end_markers", "total_udp_packets", "portmapper_packets"):
        raw = values[key]
        require(raw.isdecimal(), f"{label} capture log has invalid integer for {key}: {raw!r}")
        parsed[key] = int(raw)
    return parsed


def prepare(directory: Path, tag: str, source_sha: str, run_id: str, *, allow_release_manifest: bool = False) -> dict:
    config = pins()
    validate_tag(tag, config)
    require(bool(re.fullmatch(r"[0-9a-f]{40}", source_sha)), "invalid source commit")
    require(run_id.isdecimal() and int(run_id) > 0, "invalid qualification run id")
    files = qualification_files(directory, config, allow_release_manifest=allow_release_manifest)
    aar = aar_name(config)
    aar_path = directory / aar
    manifest = read_json(directory / "manifest.json")
    runtime = read_json(directory / "android-runtime-test.json")

    for field, pin in (
        ("iroh_ffi_tag", "IROH_FFI_TAG"),
        ("iroh_ffi_commit", "IROH_FFI_COMMIT"),
        ("iroh_core_version", "IROH_CORE_VERSION"),
        ("rust_toolchain", "RUST_VERSION"),
        ("android_ndk_version", "ANDROID_NDK_VERSION"),
        ("upstream_aar_sha256", "UPSTREAM_AAR_SHA256"),
        ("classes_jar_sha256", "UPSTREAM_CLASSES_JAR_SHA256"),
    ):
        require(manifest.get(field) == config[pin], f"qualification pin mismatch: {field}")

    min_sdk = int(config["ANDROID_MIN_SDK"])
    require(manifest.get("android_min_sdk") == min_sdk, "qualification pin mismatch: android_min_sdk")
    require(manifest.get("aar_name") == aar, "qualification AAR name mismatch")
    require("portmapper" in (manifest.get("excluded_iroh_features") or []), "portmapper exclusion missing from manifest")
    require("portmapper" not in (manifest.get("resolved_iroh_features") or []), "portmapper present in resolved features")

    for target in ANDROID_TARGETS:
        graph_text = (directory / f"feature-graph-{target}.txt").read_text(encoding="utf-8")
        require('iroh feature "metrics"' in graph_text, f"metrics feature missing in {target} graph")
        require('iroh feature "tls-ring"' in graph_text, f"tls-ring feature missing in {target} graph")
        require(FORBIDDEN_FEATURE_RE.search(graph_text) is None, f"forbidden feature in {target} graph")
        require(LOCAL_DISCOVERY_RE.search(graph_text) is None, f"forbidden local discovery in {target} graph")

    aar_sha = digest(aar_path)
    require((directory / f"{aar}.sha256").read_text(encoding="utf-8").split()[0] == aar_sha, "AAR checksum mismatch")
    require(manifest.get("aar_sha256") == aar_sha, "manifest AAR checksum mismatch")
    aar_info = verify_aar(aar_path, min_sdk, config["UPSTREAM_CLASSES_JAR_SHA256"])

    require(runtime.get("aar_name") == aar and runtime.get("aar_sha256") == aar_sha, "runtime test AAR mismatch")
    require(runtime.get("android_min_sdk") == min_sdk, "runtime test minSdk mismatch")
    require(runtime.get("emulator_image") == config["ANDROID_EMULATOR_IMAGE"], "runtime test emulator image mismatch")
    require(runtime.get("emulator_api") == int(config["ANDROID_EMULATOR_API"]), "runtime test emulator API mismatch")
    require(runtime.get("gradle_strict_verification") is True, "strict Gradle verification did not pass")
    require(runtime.get("gradle_negative_refusal") is True, "offline Gradle wrong-checksum refusal did not pass")
    require(runtime.get("apk_elf_verified") is True, "APK ELF verification did not pass")

    control = runtime.get("control") or {}
    qualified = runtime.get("qualified") or {}
    require(control.get("instrumentation_passed") is True, "control instrumentation did not pass")
    require(control.get("tcpdump_survived") is True, "control tcpdump did not survive probe")
    require(type(control.get("capture_start_markers")) is int and control["capture_start_markers"] >= 1,
            "control capture missing start marker")
    require(type(control.get("capture_end_markers")) is int and control["capture_end_markers"] >= 1,
            "control capture missing end marker")
    require(type(control.get("total_udp_packets")) is int and control["total_udp_packets"] > 0,
            "control capture recorded no UDP packets")
    require(type(control.get("portmapper_packets")) is int and control["portmapper_packets"] >= 1,
            "positive control did not emit any portmapper packet (port 1900/5351)")
    require(qualified.get("instrumentation_passed") is True, "qualified instrumentation did not pass")
    require(qualified.get("direct_connection_exercised") is True, "qualified test did not exercise direct connection")
    require(qualified.get("tcpdump_survived") is True, "qualified tcpdump did not survive probe")
    require(type(qualified.get("capture_start_markers")) is int and qualified["capture_start_markers"] >= 1,
            "qualified capture missing start marker")
    require(type(qualified.get("capture_end_markers")) is int and qualified["capture_end_markers"] >= 1,
            "qualified capture missing end marker")
    require(qualified.get("kotlin_api_coordinate") == "computer.iroh:iroh:1.2.0",
            "qualified test did not use published computer.iroh:iroh:1.2.0 Kotlin classes")
    require(type(qualified.get("total_udp_packets")) is int and qualified["total_udp_packets"] > 0,
            "qualified capture recorded no UDP packets")
    require(type(qualified.get("portmapper_packets")) is int and qualified["portmapper_packets"] == 0,
            "qualified library emitted portmapper packet(s) to port 1900/5351")

    gradle_log = (directory / "gradle-verification.log").read_text(encoding="utf-8")
    require("Dependency verification failed" in gradle_log and aar in gradle_log,
            "missing Gradle wrong-checksum refusal evidence")
    runtime_log = (directory / "android-runtime-test.log").read_text(encoding="utf-8")
    require("Android runtime qualification PASSED" in runtime_log, "missing passing runtime log")
    for label, section in (("control", control), ("qualified", qualified)):
        parsed = parse_capture_log(directory / f"{label}-capture.log", label)
        for field in (
            "tcpdump_survived",
            "capture_start_markers",
            "capture_end_markers",
            "total_udp_packets",
            "portmapper_packets",
        ):
            require(
                parsed[field] == section[field],
                f"{label} capture log {field}={parsed[field]!r} disagrees with JSON {section[field]!r}",
            )

    expected_merged_policy_sha = hashlib.sha256(merged_license_policy_bytes()).hexdigest()
    with zipfile.ZipFile(directory / SUPPORT_NAME) as archive:
        require(archive.testzip() is None, "corrupt support zip")
        for name in (
            "LICENSES/iroh-ffi/LICENSE-APACHE",
            "LICENSES/iroh-ffi/LICENSE-MIT",
            f"LICENSES/rust-{config['RUST_VERSION']}/licenses/Apache-2.0.txt",
            f"LICENSES/rust-{config['RUST_VERSION']}/licenses/MIT.txt",
            f"LICENSES/rust-{config['RUST_VERSION']}/COPYRIGHT.html",
        ):
            require(bool(archive.read(name)), f"missing upstream license: {name}")
        inventory = json.loads(archive.read("LICENSES/packages.json").decode("utf-8"))
        provenance = json.loads(archive.read("LICENSES/provenance.json").decode("utf-8"))
        require(set(provenance["targets"]) == set(ANDROID_TARGETS), "notice target coverage mismatch")
        require(provenance["policy_sha256"] == expected_merged_policy_sha, "notice policy mismatch")
        require(provenance["packages"] == inventory, "notice inventory/provenance mismatch")
        notice = archive.read("LICENSES/NOTICE.md").decode("utf-8")
        for source_item in provenance["mpl_sources"]:
            require(
                source_item["modification_status"] == "unmodified"
                and source_item["registry_url"] in notice
                and source_item["upstream_url"] in notice,
                "missing MPL covered-source pointer",
            )
        require(bool(inventory), "empty dependency license inventory")
        for package in inventory:
            require(bool(package["files"]), "empty package license inventory")
            for name in package["files"]:
                require(bool(archive.read(name)), f"empty license: {name}")

    base = f"https://github.com/{REPOSITORY}/releases/download/{tag}"
    result = {
        "schema_version": 1,
        "release_state": "pending",
        "release_tag": tag,
        "asset_url": f"{base}/{aar}",
        "sha256": aar_sha,
        "upstream_commit": config["IROH_FFI_COMMIT"],
        "iroh_core_version": config["IROH_CORE_VERSION"],
        "android_min_sdk": min_sdk,
        "android_ndk_version": config["ANDROID_NDK_VERSION"],
        "rust_toolchain": config["RUST_VERSION"],
        "classes_jar_sha256": aar_info["classes_jar_sha256"],
        "libraries": aar_info["libraries"],
        "emulator_image": runtime["emulator_image"],
        "emulator_api": runtime["emulator_api"],
        "patch_sha256": digest(HERE / "iroh-ffi-no-portmapper.patch"),
        "build_recipe_sha256": digest(HERE / "build-iroh-android.sh"),
        "runtime_test_sha256": digest(HERE / "test-android-runtime.sh"),
        "elf_checker_sha256": digest(HERE / "check_elf.py"),
        "publish_script_sha256": digest(HERE / "publish_release.py"),
        "license_policy_sha256": digest(BASE_POLICY),
        "license_policy_overlay_sha256": digest(ANDROID_POLICY_OVERLAY),
        "notice_collector_sha256": digest(ROOT / "scripts" / "cargo_notices.py"),
        "source_commit": source_sha,
        "qualification_run_id": run_id,
        "assets": {
            path.name: {"url": f"{base}/{path.name}", "sha256": digest(path), "size": path.stat().st_size}
            for path in files
        },
    }
    (directory / RELEASE_NAME).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def gh_json(endpoint: str):
    return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint], text=True))


def refuse_existing_tag(tag: str) -> None:
    for endpoint, field in (("tags", "name"), ("releases", "tag_name")):
        pages = gh_json(f"repos/{REPOSITORY}/{endpoint}?per_page=100")
        require(isinstance(pages, list) and all(isinstance(page, list) for page in pages), "invalid collision response")
        require(not any(item[field] == tag for page in pages for item in page), f"tag/release already exists: {tag}")


def publication_context(env: dict[str, str], tag: str) -> None:
    validate_tag(tag, pins())
    require(env.get("GITHUB_REPOSITORY") == REPOSITORY, "publication repository is not avibe-bot/avibe")
    require(env.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "publication requires manual dispatch")
    require(env.get("GITHUB_REF") == "refs/heads/master", "publication requires master")


def publication_backstop(source_sha: str) -> None:
    subprocess.run([
        sys.executable, str(ROOT / "scripts" / "ci_release_backstop.py"),
        "--repository", REPOSITORY, "--source-sha", source_sha,
    ], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("support", "prepare", "preflight"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--lockfile", type=Path)
    parser.add_argument("--target", action="append")
    parser.add_argument("--tag", default="")
    parser.add_argument("--source-sha", default="")
    args = parser.parse_args()
    if args.command == "support":
        require(args.source is not None and args.lockfile is not None and bool(args.target),
                "support requires --source, --lockfile and --target")
        require(args.lockfile.resolve() == (args.source / "Cargo.lock").resolve(), "lockfile/source mismatch")
        require(set(args.target) == set(ANDROID_TARGETS), "Android support requires every qualified Android target")
        support_bundle(args.source, args.directory, args.lockfile, args.target)
        return
    tag = args.tag or expected_tag(pins())
    workflow_sha = os.environ["GITHUB_SHA"]
    source_sha = args.source_sha or workflow_sha
    require(bool(re.fullmatch(r"[0-9a-f]{40}", source_sha)), "invalid source commit")
    if args.command == "preflight":
        publication_context(dict(os.environ), tag)
        existing = read_json(args.directory / RELEASE_NAME)
        fresh = prepare(
            args.directory, tag, source_sha, os.environ["GITHUB_RUN_ID"],
            allow_release_manifest=True,
        )
        require(existing == fresh, "release candidate differs from the same-run manifest")
        publication_backstop(source_sha)
        refuse_existing_tag(tag)
        fresh["release_state"] = "published"
        (args.directory / RELEASE_NAME).write_text(json.dumps(fresh, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    else:
        if args.tag or source_sha != workflow_sha:
            publication_context(dict(os.environ), tag)
            publication_backstop(source_sha)
            if args.tag:
                refuse_existing_tag(tag)
        prepare(args.directory, tag, source_sha, os.environ["GITHUB_RUN_ID"])
    print(f"Validated {tag} @ {source_sha}; no release or tag written by this command.")


if __name__ == "__main__":
    main()
