#!/usr/bin/env python3
"""Generate grouped JavaScript, Android Maven, and Iroh Rust notices."""

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ios" / "scripts"))
from app_licenses import OUTPUT_NAME, SCHEMA_VERSION, WEB_NAME, Texts, encode, sha256, web_notices  # noqa: E402

ANDROID_ROOT = Path(__file__).resolve().parents[1]
LICENSES = ANDROID_ROOT / "licenses"
MANIFEST = LICENSES / "components.json"
RUST_MANIFEST = LICENSES / "iroh-rust.json"
RUST_POLICY_OVERLAY = LICENSES / "iroh-rust-policy-overlay.json"
BASE_RUST_POLICY = ANDROID_ROOT.parent / "packaging" / "iroh-apple" / "license-sources.json"
RUST_COLLECTOR = ANDROID_ROOT.parent / "scripts" / "cargo_notices.py"
RUST_TARGETS = {
    "aarch64-linux-android",
    "armv7-linux-androideabi",
    "i686-linux-android",
    "x86_64-linux-android",
}
RUST_COMMIT = "66a8d619a4d791d458d582f312df6e0ab42bc541"
RUST_LOCK_SHA256 = "a0afd6934b8597944f496c83e1381bb64e35b951593eb5ec883eef42668f8b79"
RUST_RELEASE_WORKFLOW_SHA256 = "9f631887ac759c8e3305cc2331d0315804e57872cd50f15bc9c610abdc4e421d"
RUST_TOOLCHAIN = "1.99.1"
RUSTC_COMMIT = "58cf8f9c35b355199727627d07ae34a4e2846d67"
RUST_DISTRIBUTION_MANIFEST_SHA256 = "fb152be80975c194aa5fc684b2aec3a6e14e2b855efe2faa4e5f8ae6e590f463"
RUSTC_ARCHIVE_SHA256 = "2ff05ff9c08a90861e7f6e4065b40a8b87463b4576186fd613871c3e37f2091f"
RUSTC_ARCHIVE_URL = (
    "https://static.rust-lang.org/dist/2026-10-15/"
    "rustc-1.99.1-x86_64-unknown-linux-gnu.tar.xz"
)
IROH_ANDROID_AAR_SHA256 = "2fa89f12369eca9c3d73be318ef70e36444610e6836c6a92caa115af866c2ce6"
IROH_ANDROID_LIBRARIES = [
    {
        "abi": "arm64-v8a",
        "cargo_target": "aarch64-linux-android",
        "path": "jni/arm64-v8a/libiroh_ffi.so",
        "sha256": "51714c7179625374101d0639df3c946992c1ec3241c27ca4ce6a8074cd4240da",
    },
    {
        "abi": "armeabi-v7a",
        "cargo_target": "armv7-linux-androideabi",
        "path": "jni/armeabi-v7a/libiroh_ffi.so",
        "sha256": "da795d93534f487bdb585b37b1da561e97e0796aa2417352228092cc7c0ab035",
    },
    {
        "abi": "x86",
        "cargo_target": "i686-linux-android",
        "path": "jni/x86/libiroh_ffi.so",
        "sha256": "ada2143721168456a9124b22c1d1fd674fa679a94fc17dd9fa86846729a45177",
    },
    {
        "abi": "x86_64",
        "cargo_target": "x86_64-linux-android",
        "path": "jni/x86_64/libiroh_ffi.so",
        "sha256": "32edde1abab667de62e8905be1d3f46d7b2459de902e3a387771a71dcf77b3c8",
    },
]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def android_notices(texts: Texts, manifest_path: Path = MANIFEST) -> list[dict]:
    """Add the exact notices for the resolved Android runtime components."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    require(isinstance(manifest, dict) and manifest.get("schema_version") == 1,
            "Android license manifest has an unknown schema")

    entries = manifest.get("texts")
    require(isinstance(entries, list) and entries, "Android license manifest has no texts")
    notice_files: dict[str, tuple[bytes, str]] = {}
    for entry in entries:
        require(isinstance(entry, dict), "invalid Android license text entry")
        text_id, path, spdx = entry.get("id"), entry.get("path"), entry.get("spdx")
        source, expected = entry.get("source"), entry.get("sha256")
        require(all(isinstance(value, str) and value for value in (text_id, path, spdx, source, expected)),
                "invalid Android license text entry")
        require(text_id not in notice_files, f"duplicate Android license text id: {text_id}")
        require(Path(path).name == path, f"unsafe Android license text path: {path}")
        require(source.startswith("https://"), f"Android license text has no HTTPS origin: {text_id}")
        require(re.fullmatch(r"[0-9a-f]{64}", expected) is not None,
                f"Android license text has an invalid checksum: {text_id}")
        content = (manifest_path.parent / path).read_bytes()
        require(sha256(content) == expected, f"Android license text checksum changed: {path}")
        notice_files[text_id] = (content, spdx)

    components = manifest.get("components")
    require(isinstance(components, list) and components, "Android license manifest has no components")
    seen: set[tuple[str, str, str]] = set()
    carriers: set[str] = set()
    result: list[dict] = []
    for item in components:
        require(isinstance(item, dict), "invalid Android license component")
        name, version, origin, expression = (
            item.get("name"), item.get("version"), item.get("origin"), item.get("license")
        )
        notices = item.get("texts")
        require(all(isinstance(value, str) and value for value in (name, version, origin, expression)),
                "invalid Android license component")
        require(name.count(":") == 1, f"Android component is not a Maven coordinate: {name}")
        require(origin == "native", f"unknown Android license origin for {name}: {origin}")
        require(isinstance(notices, list) and notices
                and all(isinstance(text_id, str) and text_id in notice_files for text_id in notices),
                f"Android component has unknown license texts: {name} {version}")
        component = {"name": name, "version": version, "origin": origin}
        identity = (name, version, origin)
        require(identity not in seen, f"duplicate Android license component: {name} {version}")
        seen.add(identity)
        carriers.add(f"{name}:{version}")
        result.append({**component, "license": expression, "texts": list(notices)})
        for text_id in notices:
            content, spdx = notice_files[text_id]
            texts.add(component, "LICENSE", content, spdx)

    bundled = manifest.get("bundled_components")
    require(isinstance(bundled, list) and bundled,
            "Android license manifest has no bundled native components")
    for item in bundled:
        require(isinstance(item, dict), "invalid bundled Android license component")
        name, version, origin, expression = (
            item.get("name"), item.get("version"), item.get("origin"), item.get("license")
        )
        notices, carrier, provenance = (
            item.get("texts"), item.get("carrier"), item.get("provenance")
        )
        require(all(isinstance(value, str) and value for value in
                    (name, version, origin, expression, carrier, provenance)),
                "invalid bundled Android license component")
        require(":" not in name and origin == "native",
                f"invalid bundled Android component identity: {name} {version}")
        require(carrier in carriers, f"unknown bundled Android component carrier: {carrier}")
        require(provenance.startswith("https://github.com/"),
                f"bundled Android component has no GitHub provenance: {name} {version}")
        require(isinstance(notices, list) and notices
                and all(isinstance(text_id, str) and text_id in notice_files for text_id in notices),
                f"bundled Android component has unknown license texts: {name} {version}")
        component = {"name": name, "version": version, "origin": origin}
        identity = (name, version, origin)
        require(identity not in seen, f"duplicate Android license component: {name} {version}")
        seen.add(identity)
        result.append({**component, "license": expression, "texts": list(notices)})
        for text_id in notices:
            content, spdx = notice_files[text_id]
            texts.add(component, "LICENSE", content, spdx)
    return result


def android_rust_notices(
    texts: Texts,
    manifest_path: Path = RUST_MANIFEST,
) -> tuple[list[dict], list[dict]]:
    """Add the checksum-bound, target-resolved Rust notices carried by Iroh."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    require(isinstance(manifest, dict) and manifest.get("schema_version") == 1,
            "Android Rust license manifest has an unknown schema")

    inputs = manifest.get("source_inputs")
    require(isinstance(inputs, dict), "Android Rust license manifest has no source inputs")
    require(inputs.get("repository") == "https://github.com/n0-computer/iroh-ffi"
            and inputs.get("tag") == "v1.2.0"
            and inputs.get("commit") == RUST_COMMIT,
            "Android Rust license manifest names a different iroh-ffi source")
    require(inputs.get("cargo_lock_sha256") == RUST_LOCK_SHA256,
            "Android Rust license manifest names a different Cargo.lock")
    require(inputs.get("release_workflow_sha256") == RUST_RELEASE_WORKFLOW_SHA256,
            "Android Rust license manifest names a different release workflow")
    build = inputs.get("android_release_build")
    require(build == {
        "workflow": ".github/workflows/release.yml",
        "run_id": "39839698602",
        "job_id": "120037205289",
        "rustc_version": RUST_TOOLCHAIN,
        "rustc_commit": RUSTC_COMMIT,
        "rustc_commit_date": "2026-10-13",
    }, "Android Rust license manifest has different official build provenance")
    distribution = inputs.get("rust_distribution")
    require(isinstance(distribution, dict)
            and distribution.get("version") == RUST_TOOLCHAIN
            and distribution.get("date") == "2026-10-15"
            and distribution.get("manifest_sha256") == RUST_DISTRIBUTION_MANIFEST_SHA256
            and distribution.get("archive") == RUSTC_ARCHIVE_URL
            and distribution.get("archive_sha256") == RUSTC_ARCHIVE_SHA256,
            "Android Rust license manifest names a different Rust distribution")
    bound_inputs = {
        "base_policy_sha256": BASE_RUST_POLICY,
        "policy_overlay_sha256": RUST_POLICY_OVERLAY,
        "notice_collector_sha256": RUST_COLLECTOR,
    }
    for field, path in bound_inputs.items():
        require(inputs.get(field) == sha256(path.read_bytes()),
                f"Android Rust source input checksum changed: {path.name}")

    artifact = manifest.get("artifact")
    require(isinstance(artifact, dict)
            and artifact.get("coordinate") == "computer.iroh:iroh-android:1.2.0"
            and artifact.get("aar_sha256") == IROH_ANDROID_AAR_SHA256,
            "Android Rust license manifest names a different Iroh AAR")
    libraries = artifact.get("libraries")
    require(libraries == IROH_ANDROID_LIBRARIES,
            "Android Rust native library inventory does not match the official Iroh AAR")

    target_packages = manifest.get("targets")
    require(isinstance(target_packages, dict) and set(target_packages) == RUST_TARGETS,
            "Android Rust license manifest has an invalid target set")
    for target, packages in target_packages.items():
        require(isinstance(packages, list) and packages == sorted(set(packages))
                and all(isinstance(identity, str) and re.fullmatch(r"[^@\s]+@[^@\s]+", identity)
                        for identity in packages),
                f"Android Rust target package inventory is invalid: {target}")
    target_union = {identity for packages in target_packages.values() for identity in packages}

    entries = manifest.get("texts")
    require(isinstance(entries, list) and entries, "Android Rust license manifest has no texts")
    notice_files: dict[str, tuple[dict, bytes]] = {}
    for entry in entries:
        require(isinstance(entry, dict), "invalid Android Rust license text entry")
        text_id, path, expected = entry.get("id"), entry.get("path"), entry.get("sha256")
        names, sources = entry.get("names"), entry.get("sources")
        require(isinstance(text_id, str) and re.fullmatch(r"[0-9a-f]{64}", text_id) is not None
                and isinstance(path, str)
                and re.fullmatch(rf"iroh-rust-texts/{re.escape(text_id)}\.(?:txt|html)", path)
                and expected == text_id,
                "invalid Android Rust license text entry")
        require(isinstance(names, list) and names and all(isinstance(name, str) and name for name in names)
                and isinstance(sources, list) and sources,
                f"Android Rust license text has no provenance: {text_id}")
        require(text_id not in notice_files, f"duplicate Android Rust license text id: {text_id}")
        content = (manifest_path.parent / path).read_bytes()
        require(sha256(content) == expected, f"Android Rust license text checksum changed: {path}")
        notice_files[text_id] = (entry, content)

    components = manifest.get("components")
    require(isinstance(components, list) and components, "Android Rust license manifest has no components")
    seen: set[str] = set()
    cargo_seen: set[str] = set()
    result: list[dict] = []
    selected_mpl: set[tuple[str, str]] = set()
    rust_toolchain_texts: set[str] | None = None
    for item in components:
        require(isinstance(item, dict), "invalid Android Rust license component")
        name, version, origin, expression, selected = (
            item.get("name"), item.get("version"), item.get("origin"),
            item.get("license"), item.get("selected_license"),
        )
        targets, notices = item.get("targets"), item.get("texts")
        require(all(isinstance(value, str) and value for value in
                    (name, version, origin, expression, selected)),
                "invalid Android Rust license component")
        require(":" not in name and origin == "native",
                f"invalid Android Rust component identity: {name} {version}")
        identity = f"{name}@{version}"
        require(identity not in seen, f"duplicate Android Rust license component: {identity}")
        seen.add(identity)
        if item.get("class") == "toolchain":
            require(identity == f"Rust standard library@{RUST_TOOLCHAIN}"
                    and expression == "Apache-2.0 OR MIT"
                    and selected == "Apache-2.0"
                    and set(targets or []) == RUST_TARGETS,
                    "Android Rust standard library component is invalid")
            require(rust_toolchain_texts is None,
                    "Android Rust manifest has duplicate standard library components")
            rust_toolchain_texts = set(notices or [])
        else:
            cargo_seen.add(identity)
            require(isinstance(targets, list) and targets
                    and set(targets).issubset(RUST_TARGETS)
                    and set(targets) == {target for target, packages in target_packages.items()
                                         if identity in packages},
                    f"Android Rust target membership is stale: {identity}")
        require(isinstance(notices, list) and notices
                and all(isinstance(text_id, str) and text_id in notice_files for text_id in notices),
                f"Android Rust component has unknown license texts: {identity}")
        component = {"name": name, "version": version, "origin": origin}
        if item.get("class") == "standard":
            authors = item.get("authors")
            require(isinstance(authors, list)
                    and all(isinstance(author, str) and author for author in authors),
                    f"Android Rust standard component has invalid authors: {identity}")
            component["authors"] = list(authors)
        result.append({**component, "license": expression, "texts": list(notices)})
        for text_id in notices:
            entry, content = notice_files[text_id]
            texts.add(component, entry["names"][0], content, expression)
        if selected == "MPL-2.0":
            selected_mpl.add((name, version))
    require(cargo_seen == target_union,
            "Android Rust Cargo components do not match the generated target package union")

    distribution_files = distribution.get("files")
    require(isinstance(distribution_files, list) and distribution_files,
            "Android Rust distribution has no notice inventory")
    expected_distribution: dict[str, str] = {}
    for item in distribution_files:
        path, digest = item.get("path"), item.get("sha256")
        require(isinstance(path, str)
                and re.fullmatch(r"(?:COPYRIGHT(?:-library)?\.html|licenses/[^/]+\.txt)", path)
                and isinstance(digest, str)
                and re.fullmatch(r"[0-9a-f]{64}", digest)
                and path not in expected_distribution,
                "Android Rust distribution notice inventory is invalid")
        expected_distribution[path] = digest
    require({"COPYRIGHT.html", "licenses/Apache-2.0.txt", "licenses/MIT.txt"}
            <= expected_distribution.keys(),
            "Android Rust distribution omits required notices")
    require(rust_toolchain_texts == set(expected_distribution.values()),
            "Android Rust standard library notices do not match the Rust distribution")
    for path, digest in expected_distribution.items():
        entry, _ = notice_files.get(digest, ({}, b""))
        require(path in entry.get("names", []),
                f"Android Rust distribution notice name is stale: {path}")
    require(manifest.get("counts") == {
        "components": len(components),
        "cargo_components": len(cargo_seen),
        "texts": len(entries),
        "mpl_components": len(selected_mpl),
    }, "Android Rust manifest counts are stale")

    sources = manifest.get("sources")
    require(isinstance(sources, list) and sources, "Android Rust manifest has no MPL source offers")
    offered: set[tuple[str, str]] = set()
    locations: set[str] = set()
    for source in sources:
        version, upstream, crates = source.get("version"), source.get("upstream"), source.get("crates")
        require(isinstance(version, str)
                and isinstance(upstream, str)
                and re.fullmatch(r"https://github\.com/[^/]+/[^/]+/tree/[0-9a-f]{40}", upstream)
                and isinstance(crates, list) and crates,
                "invalid Android MPL source offer")
        locations.add(upstream)
        for crate in crates:
            name, registry = crate.get("name"), crate.get("registry")
            require(isinstance(name, str)
                    and isinstance(registry, str)
                    and registry == f"https://static.crates.io/crates/{name}/{name}-{version}.crate",
                    f"invalid Android MPL registry source: {name} {version}")
            offered.add((name, version))
            locations.add(registry)
    require(offered == selected_mpl, "Android MPL source offers do not match the selected components")
    require(("uniffi_bindgen", "0.31.2") in offered, "Android MPL source offer omits uniffi_bindgen")
    collection_notices = [
        content.decode("utf-8")
        for entry, content in notice_files.values()
        if "NOTICE.md" in entry["names"]
    ]
    require(len(collection_notices) == 1
            and all(location in collection_notices[0] for location in locations),
            "Android MPL source locations are missing from NOTICE.md")
    return result, sources


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path, help="the bundled mobile UI directory")
    bundle = parser.parse_args().bundle
    output = bundle / OUTPUT_NAME
    try:
        web = (bundle / WEB_NAME).read_bytes()
        texts = Texts()
        packages = web_notices(web, texts)
        android_notices(texts)
        _, sources = android_rust_notices(texts)
        groups = texts.result()
        components = {(c["name"], c["version"], c["origin"]) for group in groups for c in group["components"]}
        output.write_bytes(encode({
            "schema_version": SCHEMA_VERSION,
            "native": None,
            "web": {"sha256": sha256(web), "packages": packages},
            "components": len(components),
            "sources": sources,
            "groups": groups,
        }))
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"{output}: bundled JavaScript and Android notices")
    return 0


if __name__ == "__main__":
    sys.exit(main())
