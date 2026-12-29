#!/usr/bin/env python3
"""Generate Android-target Iroh Rust notices from the pinned upstream graph.

The official computer.iroh:iroh-android:1.2.0 AAR contains four
libiroh_ffi.so binaries built from iroh-ffi v1.2.0. This collector resolves the
normal and build Cargo graph independently for every Android ABI target, takes
their union without package-name filtering, and compacts the reviewed notice
files into android/licenses.

The source checkout and vendored crates are inputs, never modified:

    cargo vendor --locked --manifest-path /path/to/iroh-ffi/Cargo.toml /tmp/vendor
    python3 android/scripts/generate_iroh_rust_licenses.py \
      --source /path/to/iroh-ffi \
      --vendor /tmp/vendor \
      --aar /path/to/iroh-android-1.2.0.aar \
      --rust-notices /path/to/rust-1.99.1/share/doc/rust
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[2]
ANDROID = ROOT / "android"
LICENSES = ANDROID / "licenses"
BASE_POLICY = ROOT / "packaging" / "iroh-apple" / "license-sources.json"
OVERLAY = LICENSES / "iroh-rust-policy-overlay.json"
COLLECTOR = ROOT / "scripts" / "cargo_notices.py"
OUTPUT = LICENSES / "iroh-rust.json"
TEXT_DIRECTORY = LICENSES / "iroh-rust-texts"
TEXT_ATTRIBUTES_NAME = ".gitattributes"
TEXT_ATTRIBUTES = (
    b"# Preserve checksum-bound upstream license notices byte-for-byte.\n"
    b"* -text -whitespace\n"
)

UPSTREAM_REPOSITORY = "https://github.com/n0-computer/iroh-ffi"
UPSTREAM_TAG = "v1.2.0"
UPSTREAM_COMMIT = "66a8d619a4d791d458d582f312df6e0ab42bc541"
UPSTREAM_VERSION = "1.2.0"
EXPECTED_CARGO_TOML_SHA256 = "7cc35946ee7154a550f242fe64b0af646bee33eb1373b17e2a72372e9b70d6cb"
EXPECTED_CARGO_LOCK_SHA256 = "a0afd6934b8597944f496c83e1381bb64e35b951593eb5ec883eef42668f8b79"
EXPECTED_RELEASE_WORKFLOW_SHA256 = "9f631887ac759c8e3305cc2331d0315804e57872cd50f15bc9c610abdc4e421d"
EXPECTED_AAR_SHA256 = "2fa89f12369eca9c3d73be318ef70e36444610e6836c6a92caa115af866c2ce6"
ANDROID_RELEASE_RUN_ID = "39839698602"
ANDROID_RELEASE_JOB_ID = "120037205289"
RUST_TOOLCHAIN = "1.99.1"
RUSTC_COMMIT = "58cf8f9c35b355199727627d07ae34a4e2846d67"
RUSTC_COMMIT_DATE = "2026-10-13"
RUST_DISTRIBUTION_DATE = "2026-10-15"
RUST_DISTRIBUTION_MANIFEST_SHA256 = "fb152be80975c194aa5fc684b2aec3a6e14e2b855efe2faa4e5f8ae6e590f463"
RUSTC_ARCHIVE_SHA256 = "2ff05ff9c08a90861e7f6e4065b40a8b87463b4576186fd613871c3e37f2091f"
RUSTC_ARCHIVE_URL = (
    "https://static.rust-lang.org/dist/2026-10-15/"
    "rustc-1.99.1-x86_64-unknown-linux-gnu.tar.xz"
)

TARGETS = {
    "arm64-v8a": "aarch64-linux-android",
    "armeabi-v7a": "armv7-linux-androideabi",
    "x86": "i686-linux-android",
    "x86_64": "x86_64-linux-android",
}


class GenerationError(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise GenerationError(message)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_collector():
    spec = importlib.util.spec_from_file_location("android_cargo_notices", COLLECTOR)
    require(spec is not None and spec.loader is not None, "cannot load the Cargo notice collector")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_policy() -> tuple[dict, dict]:
    base_bytes = BASE_POLICY.read_bytes()
    base = json.loads(base_bytes)
    overlay = json.loads(OVERLAY.read_text(encoding="utf-8"))
    require(overlay.get("schema_version") == 1, "unknown Android Rust license policy overlay schema")
    require(overlay.get("base_policy_sha256") == sha256(base_bytes),
            "Android Rust license policy overlay names a different base policy")
    merged = json.loads(json.dumps(base))
    for expression, selected in overlay.get("expressions", {}).items():
        require(expression not in merged["expressions"], f"Android policy overrides an existing expression: {expression}")
        merged["expressions"][expression] = selected
    for package, rule in overlay.get("packages", {}).items():
        require(package not in merged["packages"], f"Android policy overrides an existing package rule: {package}")
        merged["packages"][package] = rule
    return merged, overlay


@contextmanager
def cargo_home(vendor: Path):
    require(vendor.is_dir(), f"missing vendored Cargo source: {vendor}")
    with tempfile.TemporaryDirectory(prefix="avibe-android-cargo-home-") as directory:
        home = Path(directory)
        config = (
            '[source.crates-io]\n'
            'replace-with = "vendored-sources"\n\n'
            '[source.vendored-sources]\n'
            f"directory = {json.dumps(str(vendor.resolve()))}\n"
        )
        (home / "config.toml").write_text(config, encoding="utf-8")
        previous = os.environ.get("CARGO_HOME")
        os.environ["CARGO_HOME"] = str(home)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("CARGO_HOME", None)
            else:
                os.environ["CARGO_HOME"] = previous


def cargo_json(source: Path, toolchain: str, arguments: list[str]) -> dict:
    command = ["cargo", f"+{toolchain}", *arguments]
    return json.loads(subprocess.check_output(command, cwd=source, text=True))


def resolver(source: Path, toolchain: str, membership: dict[str, list[str]]):
    def resolved_packages(lockfile: Path, targets: list[str], selected_toolchain: str, package: str) -> list[dict]:
        require(lockfile.resolve() == (source / "Cargo.lock").resolve(), "collector used an unexpected Cargo.lock")
        require(selected_toolchain == toolchain, "collector used an unexpected Rust toolchain")
        require(targets == list(TARGETS.values()), "collector used an unexpected Android target set")
        before = lockfile.read_bytes()
        selected: dict[str, dict] = {}
        for target in targets:
            metadata = cargo_json(source, toolchain, [
                "metadata", "--locked", "--offline", "--format-version", "1",
                "--manifest-path", str(source / "Cargo.toml"), "--filter-platform", target,
            ])
            packages = {entry["id"]: entry for entry in metadata["packages"]}
            roots = [identity for identity in metadata["workspace_members"] if packages[identity]["name"] == package]
            require(len(roots) == 1, f"expected one workspace root package: {package}")
            tree = subprocess.check_output([
                "cargo", f"+{toolchain}", "tree", "--locked", "--offline",
                "--manifest-path", str(source / "Cargo.toml"), "--target", target,
                "--package", package, "--edges", "normal,build", "--prefix", "none",
                "--format", "{p}", "--color", "never",
            ], cwd=source, text=True)
            identities: set[str] = set()
            for line in tree.splitlines():
                if not line.strip() or line == "[build-dependencies]":
                    continue
                match = re.fullmatch(r"([A-Za-z0-9_-]+) v([^\s]+)(?: .*)?", line)
                require(match is not None, f"unrecognized Cargo tree package: {line}")
                matches = [
                    entry for entry in packages.values()
                    if (entry["name"], entry["version"]) == match.groups()
                ]
                require(len(matches) == 1, f"ambiguous or missing Cargo metadata identity: {line}")
                identities.add(matches[0]["id"])
            require(roots[0] in identities, f"Cargo tree omitted selected root: {package}")
            target_packages = sorted(f"{packages[identity]['name']}@{packages[identity]['version']}"
                                     for identity in identities)
            membership[target] = target_packages
            for identity in identities:
                selected[identity] = packages[identity]
        require(lockfile.read_bytes() == before, "Cargo.lock changed during Android notice collection")
        return sorted(selected.values(), key=lambda entry: (entry["name"], entry["version"], entry["id"]))

    return resolved_packages


def verify_source(source: Path) -> None:
    require(source.is_dir(), f"missing iroh-ffi source checkout: {source}")
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    require(commit == UPSTREAM_COMMIT, f"iroh-ffi source commit is {commit}, expected {UPSTREAM_COMMIT}")
    cargo_toml = source / "Cargo.toml"
    cargo_lock = source / "Cargo.lock"
    require(sha256(cargo_toml.read_bytes()) == EXPECTED_CARGO_TOML_SHA256,
            "iroh-ffi Cargo.toml checksum differs from v1.2.0")
    require(sha256(cargo_lock.read_bytes()) == EXPECTED_CARGO_LOCK_SHA256,
            "iroh-ffi Cargo.lock checksum differs from v1.2.0")
    release_workflow = source / ".github" / "workflows" / "release.yml"
    require(sha256(release_workflow.read_bytes()) == EXPECTED_RELEASE_WORKFLOW_SHA256,
            "iroh-ffi Android release workflow differs from v1.2.0")


def rust_distribution_files(directory: Path) -> list[Path]:
    """Return the complete canonical notice set from the exact Rust release."""
    require(directory.is_dir() and not directory.is_symlink(),
            f"missing Rust {RUST_TOOLCHAIN} distribution notices: {directory}")
    required = {
        directory / "COPYRIGHT.html",
        directory / "licenses" / "Apache-2.0.txt",
        directory / "licenses" / "MIT.txt",
    }
    require(all(path.is_file() and not path.is_symlink() for path in required),
            "Rust distribution notices omit COPYRIGHT.html, Apache-2.0.txt, or MIT.txt")
    files = [directory / "COPYRIGHT.html"]
    library = directory / "COPYRIGHT-library.html"
    if library.is_file() and not library.is_symlink():
        files.append(library)
    licenses = directory / "licenses"
    require(licenses.is_dir() and not licenses.is_symlink(),
            "Rust distribution notices have no licenses directory")
    license_files = sorted(path for path in licenses.iterdir() if path.is_file() and not path.is_symlink())
    require(license_files and all(path.parent == licenses for path in license_files),
            "Rust distribution license inventory is invalid")
    return files + license_files


def verify_aar(aar: Path) -> list[dict]:
    data = aar.read_bytes()
    require(sha256(data) == EXPECTED_AAR_SHA256, "iroh-android AAR checksum differs from Maven 1.2.0")
    libraries = []
    with zipfile.ZipFile(aar) as archive:
        for abi, target in TARGETS.items():
            member = f"jni/{abi}/libiroh_ffi.so"
            try:
                content = archive.read(member)
            except KeyError as error:
                raise GenerationError(f"iroh-android AAR is missing {member}") from error
            libraries.append({"abi": abi, "cargo_target": target, "path": member, "sha256": sha256(content)})
    return libraries


def source_record(package: dict, relative: str) -> dict:
    supplemental = {
        f"LICENSES/{package['name']}-{package['version']}/supplemental/{entry['name']}": entry
        for entry in package.get("supplemental_sources", [])
    }
    if relative in supplemental:
        entry = supplemental[relative]
        return {"kind": "supplemental", "url": entry["url"], "sha256": entry["sha256"]}
    if package.get("crate_sha256"):
        return {
            "kind": "crate",
            "url": f"https://static.crates.io/crates/{package['name']}/"
                   f"{package['name']}-{package['version']}.crate",
            "crate_sha256": package["crate_sha256"],
            "path": relative.removeprefix(f"LICENSES/{package['name']}-{package['version']}/"),
        }
    return {
        "kind": "upstream",
        "url": f"{UPSTREAM_REPOSITORY}/tree/{UPSTREAM_COMMIT}",
        "commit": UPSTREAM_COMMIT,
        "path": relative.removeprefix(f"LICENSES/{package['name']}-{package['version']}/"),
    }


def add_text(
    text_entries: dict[str, dict],
    staged_texts: Path,
    data: bytes,
    name: str,
    source: dict,
) -> str:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GenerationError(f"notice is not UTF-8: {name}") from error
    digest = sha256(data)
    suffix = ".html" if name.lower().endswith((".html", ".htm")) else ".txt"
    path = f"iroh-rust-texts/{digest}{suffix}"
    entry = text_entries.setdefault(digest, {
        "id": digest,
        "names": [],
        "path": path,
        "sha256": digest,
        "sources": [],
    })
    require(entry["path"] == path, f"same notice bytes have conflicting file types: {name}")
    if name not in entry["names"]:
        entry["names"].append(name)
    if source not in entry["sources"]:
        entry["sources"].append(source)
    output = staged_texts / Path(path).name
    if output.exists():
        require(output.read_bytes() == data, f"notice digest collision: {digest}")
    else:
        output.write_bytes(data)
    return digest


def verify_text_artifact(manifest: dict, directory: Path) -> None:
    """Verify the complete generated notice directory, including Git attributes."""
    entries = manifest.get("texts")
    require(isinstance(entries, list) and entries, "generated Android Rust manifest has no texts")
    expected_files = {TEXT_ATTRIBUTES_NAME}
    for entry in entries:
        text_id, path, expected = entry.get("id"), entry.get("path"), entry.get("sha256")
        require(isinstance(text_id, str)
                and re.fullmatch(r"[0-9a-f]{64}", text_id)
                and path in {
                    f"{TEXT_DIRECTORY.name}/{text_id}.txt",
                    f"{TEXT_DIRECTORY.name}/{text_id}.html",
                }
                and expected == text_id,
                "generated Android Rust text entry is invalid")
        filename = PurePosixPath(path).name
        require(filename not in expected_files, f"duplicate generated Android Rust text: {filename}")
        expected_files.add(filename)
        content = directory / filename
        require(content.is_file() and not content.is_symlink()
                and sha256(content.read_bytes()) == expected,
                f"generated Android Rust text checksum changed: {filename}")
    actual = list(directory.iterdir()) if directory.is_dir() and not directory.is_symlink() else []
    actual_files = {path.name for path in actual if path.is_file() and not path.is_symlink()}
    require(len(actual) == len(actual_files) and actual_files == expected_files,
            "generated Android Rust notice directory is incomplete or has unexpected files")
    attributes = directory / TEXT_ATTRIBUTES_NAME
    require(attributes.read_bytes() == TEXT_ATTRIBUTES,
            "generated Android Rust Git attributes changed")


def ui_sources(mpl_sources: list[dict]) -> list[dict]:
    grouped: dict[tuple[str, str], dict] = {}
    for item in mpl_sources:
        key = (item["version"], item["upstream_url"])
        group = grouped.setdefault(key, {
            "version": item["version"],
            "upstream": item["upstream_url"],
            "crates": [],
        })
        group["crates"].append({"name": item["name"], "registry": item["registry_url"]})
    for group in grouped.values():
        group["crates"].sort(key=lambda entry: entry["name"])
    return sorted(grouped.values(), key=lambda entry: (entry["upstream"], entry["version"]))


def pack(
    collection: dict,
    notice_directory: Path,
    membership: dict[str, list[str]],
    libraries: list[dict],
    overlay: dict,
    rust_notices: Path,
    resolver_toolchain: str,
) -> tuple[dict, Path]:
    temporary = Path(tempfile.mkdtemp(prefix="avibe-android-rust-licenses-"))
    staged_texts = temporary / TEXT_DIRECTORY.name
    staged_texts.mkdir()
    (staged_texts / TEXT_ATTRIBUTES_NAME).write_bytes(TEXT_ATTRIBUTES)
    text_entries: dict[str, dict] = {}
    components = []
    union = {identity for packages in membership.values() for identity in packages}
    inventory = collection["packages"]
    require({f"{entry['name']}@{entry['version']}" for entry in inventory} == union,
            "collected package inventory differs from the Android target union")

    root_component: dict | None = None
    for package in inventory:
        identity = f"{package['name']}@{package['version']}"
        targets = sorted(target for target, packages in membership.items() if identity in packages)
        require(targets, f"package is not used by an Android target: {identity}")
        text_ids = []
        for relative in package["files"]:
            if relative.endswith("/Cargo.toml"):
                continue
            path = notice_directory / relative.removeprefix("LICENSES/")
            require(path.is_file(), f"collected notice is missing: {relative}")
            text_ids.append(add_text(
                text_entries,
                staged_texts,
                path.read_bytes(),
                PurePosixPath(relative).name,
                source_record(package, relative),
            ))
        require(text_ids, f"package has no redistributable notice text: {identity}")
        component = {
            "name": package["name"],
            "version": package["version"],
            "origin": "native",
            "license": package["license"],
            "selected_license": package["selected_license"],
            "class": package["class"],
            "crate_sha256": package.get("crate_sha256"),
            "repository": package.get("repository"),
            "authors": package.get("authors", []),
            "targets": targets,
            "texts": sorted(set(text_ids)),
        }
        components.append(component)
        if package["name"] == "iroh-ffi":
            root_component = component

    require(root_component is not None and root_component["version"] == UPSTREAM_VERSION,
            "Android Rust inventory has no iroh-ffi 1.2.0 root")
    notice = notice_directory / "NOTICE.md"
    notice_id = add_text(
        text_entries,
        staged_texts,
        notice.read_bytes(),
        "NOTICE.md",
        {"kind": "generated", "collector_sha256": sha256(COLLECTOR.read_bytes())},
    )
    root_component["texts"].append(notice_id)
    root_component["texts"] = sorted(set(root_component["texts"]))

    rust_text_ids = []
    rust_distribution = []
    for path in rust_distribution_files(rust_notices):
        relative = path.relative_to(rust_notices).as_posix()
        content = path.read_bytes()
        digest = add_text(
            text_entries,
            staged_texts,
            content,
            relative,
            {
                "kind": "rust-distribution",
                "toolchain": RUST_TOOLCHAIN,
                "archive": RUSTC_ARCHIVE_URL,
                "archive_sha256": RUSTC_ARCHIVE_SHA256,
                "path": relative,
            },
        )
        rust_text_ids.append(digest)
        rust_distribution.append({"path": relative, "sha256": digest})
    components.append({
        "name": "Rust standard library",
        "version": RUST_TOOLCHAIN,
        "origin": "native",
        "license": "Apache-2.0 OR MIT",
        "selected_license": "Apache-2.0",
        "class": "toolchain",
        "crate_sha256": None,
        "repository": "https://github.com/rust-lang/rust",
        "authors": ["The Rust Project Developers"],
        "targets": sorted(TARGETS.values()),
        "texts": sorted(rust_text_ids),
    })

    selected_mpl = {
        (component["name"], component["version"])
        for component in components if component["selected_license"] == "MPL-2.0"
    }
    offered = {(entry["name"], entry["version"]) for entry in collection["mpl_sources"]}
    require(selected_mpl == offered, "MPL-2.0 source offers do not match the selected Android crates")
    require(("uniffi_bindgen", "0.31.2") in offered, "Android MPL source offers omit uniffi_bindgen")
    notice_text = notice.read_text(encoding="utf-8")
    for entry in collection["mpl_sources"]:
        require(entry["registry_url"] in notice_text and entry["upstream_url"] in notice_text,
                f"NOTICE.md omits the source locations for {entry['name']} {entry['version']}")

    manifest = {
        "schema_version": 1,
        "artifact": {
            "coordinate": "computer.iroh:iroh-android:1.2.0",
            "aar_sha256": EXPECTED_AAR_SHA256,
            "libraries": libraries,
        },
        "source_inputs": {
            "repository": UPSTREAM_REPOSITORY,
            "tag": UPSTREAM_TAG,
            "commit": UPSTREAM_COMMIT,
            "cargo_toml_sha256": EXPECTED_CARGO_TOML_SHA256,
            "cargo_lock_sha256": EXPECTED_CARGO_LOCK_SHA256,
            "release_workflow_sha256": EXPECTED_RELEASE_WORKFLOW_SHA256,
            "base_policy_sha256": sha256(BASE_POLICY.read_bytes()),
            "policy_overlay_sha256": sha256(OVERLAY.read_bytes()),
            "notice_collector_sha256": sha256(COLLECTOR.read_bytes()),
            "resolver_toolchain": resolver_toolchain,
            "android_release_build": {
                "workflow": ".github/workflows/release.yml",
                "run_id": ANDROID_RELEASE_RUN_ID,
                "job_id": ANDROID_RELEASE_JOB_ID,
                "rustc_version": RUST_TOOLCHAIN,
                "rustc_commit": RUSTC_COMMIT,
                "rustc_commit_date": RUSTC_COMMIT_DATE,
            },
            "rust_distribution": {
                "version": RUST_TOOLCHAIN,
                "date": RUST_DISTRIBUTION_DATE,
                "manifest_sha256": RUST_DISTRIBUTION_MANIFEST_SHA256,
                "archive": RUSTC_ARCHIVE_URL,
                "archive_sha256": RUSTC_ARCHIVE_SHA256,
                "files": rust_distribution,
            },
        },
        "targets": {target: membership[target] for target in TARGETS.values()},
        "components": sorted(components, key=lambda entry: (entry["name"], entry["version"])),
        "texts": sorted(text_entries.values(), key=lambda entry: entry["id"]),
        "sources": ui_sources(collection["mpl_sources"]),
        "counts": {
            "components": len(components),
            "cargo_components": len(inventory),
            "texts": len(text_entries),
            "mpl_components": len(selected_mpl),
        },
        "policy_overlay": overlay,
    }
    return manifest, temporary


def generate(source: Path, vendor: Path, aar: Path, rust_notices: Path, toolchain: str) -> dict:
    verify_source(source)
    libraries = verify_aar(aar)
    policy, overlay = load_policy()
    membership: dict[str, list[str]] = {}
    collector = load_collector()
    collector.resolved_packages = resolver(source, toolchain, membership)
    with tempfile.TemporaryDirectory(prefix="avibe-android-rust-collection-") as collection_dir:
        collection_path = Path(collection_dir)
        policy_path = collection_path / "policy.json"
        policy_path.write_text(json.dumps(policy, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        notices = collection_path / "LICENSES"
        with cargo_home(vendor):
            provenance = collector.collect_notices(
                source / "Cargo.lock",
                list(TARGETS.values()),
                toolchain,
                "iroh-ffi",
                policy_path,
                notices,
            )
        manifest, staged = pack(
            provenance,
            notices,
            membership,
            libraries,
            overlay,
            rust_notices,
            toolchain,
        )
        try:
            staged_texts = staged / TEXT_DIRECTORY.name
            verify_text_artifact(manifest, staged_texts)
            if TEXT_DIRECTORY.exists():
                shutil.rmtree(TEXT_DIRECTORY)
            shutil.copytree(staged_texts, TEXT_DIRECTORY)
            temporary_output = OUTPUT.with_suffix(".json.tmp")
            temporary_output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            temporary_output.replace(OUTPUT)
        finally:
            shutil.rmtree(staged)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="iroh-ffi v1.2.0 checkout")
    parser.add_argument("--vendor", type=Path, required=True, help="cargo vendor output for the checkout")
    parser.add_argument("--aar", type=Path, required=True, help="official iroh-android-1.2.0.aar")
    parser.add_argument(
        "--rust-notices",
        type=Path,
        required=True,
        help="share/doc/rust from the official Rust 1.99.1 x86_64 Linux distribution",
    )
    parser.add_argument("--toolchain", default="1.97.1", help="installed Rust toolchain used for metadata")
    arguments = parser.parse_args(argv)
    try:
        manifest = generate(
            arguments.source.resolve(),
            arguments.vendor.resolve(),
            arguments.aar.resolve(),
            arguments.rust_notices.resolve(),
            arguments.toolchain,
        )
    except (GenerationError, OSError, ValueError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"{OUTPUT}: {manifest['counts']['components']} Android Rust components, "
          f"{manifest['counts']['mpl_components']} MPL-2.0 source offers")
    return 0


if __name__ == "__main__":
    sys.exit(main())
