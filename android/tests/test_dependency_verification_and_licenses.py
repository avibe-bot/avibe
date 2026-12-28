from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

import pytest


ANDROID = Path(__file__).resolve().parents[1]
ROOT = ANDROID.parent
sys.path.insert(0, str(ANDROID / "scripts"))
sys.path.insert(0, str(ANDROID / "tests"))
import generate_app_licenses as android_licenses  # noqa: E402
import generate_iroh_rust_licenses as rust_generator  # noqa: E402
import dependency_verification as verification  # noqa: E402
import app_licenses  # noqa: E402


WEB_LICENSE = """MIT License

Copyright (c) Example

Permission is hereby granted.
"""
WEB = json.dumps({
    "schema_version": 1,
    "local_modules": 1,
    "virtual_modules": {},
    "packages": [{
        "name": "example-web-package",
        "version": "1.0.0",
        "license": "MIT",
        "modules": 1,
        "files": [{"name": "LICENSE", "text": WEB_LICENSE}],
    }],
}).encode()


def manifest() -> dict:
    return json.loads((ANDROID / "licenses" / "components.json").read_text(encoding="utf-8"))


def component_coordinates(data: dict) -> set[str]:
    return {f"{item['name']}:{item['version']}" for item in data["components"]}


def manifest_native_components(data: dict) -> list[dict]:
    return [*data["components"], *data["bundled_components"]]


def rust_manifest(path: Path = ANDROID / "licenses" / "iroh-rust.json") -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def runtime_inventory(data: dict) -> dict:
    components = sorted(component_coordinates(data))
    return {
        "schema_version": 1,
        "configuration": "releaseRuntimeClasspath",
        "qualification_configuration": "irohProbeRuntimeClasspath",
        "release_components": list(components),
        "qualification_delta": [],
        "components": list(components),
    }


def generate(tmp_path: Path) -> dict:
    (tmp_path / android_licenses.WEB_NAME).write_bytes(WEB)
    result = subprocess.run(
        [
            sys.executable,
            str(ANDROID / "scripts" / "generate_app_licenses.py"),
            "--bundle",
            str(tmp_path),
        ],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads((tmp_path / android_licenses.OUTPUT_NAME).read_text(encoding="utf-8"))


def test_android_license_manifest_is_the_exact_resolved_runtime_inventory() -> None:
    data = manifest()
    assert len(data["components"]) == 17
    inventory = runtime_inventory(data)
    verification.assert_license_inventory(ANDROID / "licenses" / "components.json", inventory)
    assert {(item["name"], item["version"], item["origin"], item["license"]) for item in data["components"]} >= {
        ("computer.iroh:iroh-android", "1.2.0", "native", "MIT OR Apache-2.0"),
        ("computer.iroh:iroh", "1.2.0", "native", "MIT OR Apache-2.0"),
        ("net.java.dev.jna:jna", "5.15.0", "native", "Apache-2.0 OR LGPL-2.1-or-later"),
        ("org.jetbrains.kotlinx:kotlinx-coroutines-core", "1.9.0", "native", "Apache-2.0"),
        ("org.jetbrains.kotlinx:kotlinx-coroutines-core-jvm", "1.9.0", "native", "Apache-2.0"),
        ("org.jetbrains.kotlinx:kotlinx-coroutines-android", "1.9.0", "native", "Apache-2.0"),
        ("org.jetbrains.kotlin:kotlin-stdlib", "2.3.10", "native", "Apache-2.0"),
    }
    assert data["bundled_components"] == [{
        "name": "libffi",
        "version": "3.4.4",
        "origin": "native",
        "license": "MIT",
        "texts": ["jna-libffi-mit"],
        "carrier": "net.java.dev.jna:jna:5.15.0",
        "provenance": (
            "https://github.com/java-native-access/jna/commit/"
            "9d46674bb24480075e7f00e533b6fe72218d5ae5"
        ),
    }]


def test_stale_android_license_manifest_version_fails(tmp_path: Path) -> None:
    data = manifest()
    inventory = runtime_inventory(data)
    for component in data["components"]:
        if component["name"] == "computer.iroh:iroh-android":
            component["version"] = "1.2.1"
            break
    stale = tmp_path / "components.json"
    stale.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(verification.VerificationError, match=r"missing .*iroh-android:1\.2\.0.*stale .*1\.2\.1"):
        verification.assert_license_inventory(stale, inventory)


def test_runtime_inventory_rejects_qualification_only_components() -> None:
    data = manifest()
    inventory = runtime_inventory(data)
    probe_only = "example:qualification-only:1.0"
    inventory["qualification_delta"].append(probe_only)
    with pytest.raises(
        verification.VerificationError,
        match="irohProbeRuntimeClasspath has qualification-only components",
    ):
        verification.assert_license_inventory(ANDROID / "licenses" / "components.json", inventory)


def test_runtime_inventory_requires_iroh_in_the_shipping_release_graph() -> None:
    data = manifest()
    inventory = runtime_inventory(data)
    iroh = "computer.iroh:iroh-android:1.2.0"
    inventory["release_components"].remove(iroh)
    inventory["qualification_delta"].append(iroh)
    with pytest.raises(verification.VerificationError, match="releaseRuntimeClasspath does not contain iroh-android"):
        verification.assert_license_inventory(ANDROID / "licenses" / "components.json", inventory)


def test_generated_page_preserves_web_schema_and_groups_exact_android_texts(tmp_path: Path) -> None:
    result = generate(tmp_path)
    data = manifest()
    rust = rust_manifest()
    assert result["schema_version"] == 1
    assert result["native"] is None
    assert result["sources"] == rust["sources"]
    assert result["web"] == {
        "sha256": android_licenses.sha256(WEB),
        "packages": 1,
    }
    expected_components = {
        (item["name"], item["version"], item["origin"])
        for item in manifest_native_components(data)
    } | {
        (item["name"], item["version"], item["origin"]) for item in rust["components"]
    } | {("example-web-package", "1.0.0", "web")}
    actual_components = {
        (component["name"], component["version"], component["origin"])
        for group in result["groups"]
        for component in group["components"]
    }
    assert actual_components == expected_components
    assert result["components"] == len(expected_components)

    by_text = {group["text"]: group for group in result["groups"]}
    expected_by_text: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    components = manifest_native_components(data)
    for notice in data["texts"]:
        path = ANDROID / "licenses" / notice["path"]
        text = app_licenses.decode(notice["path"], path.read_bytes())
        expected_by_text[text].update({
            (component["name"], component["version"], component["origin"])
            for component in components
            if notice["id"] in component["texts"]
        })
    rust_components = rust["components"]
    for notice in rust["texts"]:
        path = ANDROID / "licenses" / notice["path"]
        text = app_licenses.decode(notice["path"], path.read_bytes())
        expected_by_text[text].update({
            (component["name"], component["version"], component["origin"])
            for component in rust_components
            if notice["id"] in component["texts"]
        })
    for text, expected in expected_by_text.items():
        actual = {
            (component["name"], component["version"], component["origin"])
            for component in by_text[text]["components"]
        }
        assert actual == expected


def test_generated_page_preserves_standard_rust_authors() -> None:
    texts = android_licenses.Texts()
    android_licenses.android_rust_notices(texts)
    actual = {
        (component["name"], component["version"]): component.get("authors")
        for group in texts.result()
        for component in group["components"]
    }
    standard = {
        (component["name"], component["version"]): component["authors"]
        for component in rust_manifest()["components"]
        if component["class"] == "standard"
    }
    assert len(standard) == 7
    assert {identity: actual[identity] for identity in standard} == standard


def test_jna_bundled_libffi_notice_is_checksum_bound_and_displayed() -> None:
    data = manifest()
    libffi = data["bundled_components"][0]
    assert libffi["name"] == "libffi"
    assert libffi["version"] == "3.4.4"
    assert libffi["carrier"] == "net.java.dev.jna:jna:5.15.0"
    notice = next(item for item in data["texts"] if item["id"] == libffi["texts"][0])
    assert notice["source"] == (
        "https://raw.githubusercontent.com/java-native-access/jna/"
        "5.15.0/native/libffi/LICENSE"
    )
    content = (ANDROID / "licenses" / notice["path"]).read_bytes()
    assert android_licenses.sha256(content) == notice["sha256"]
    texts = android_licenses.Texts()
    android_licenses.android_notices(texts)
    group = next(group for group in texts.result() if group["text"] == app_licenses.decode(
        notice["path"],
        content,
    ))
    assert {
        (component["name"], component["version"], component["origin"])
        for component in group["components"]
    } == {("libffi", "3.4.4", "native")}


def test_generated_maven_and_rust_group_titles_use_declared_expressions() -> None:
    maven_texts = android_licenses.Texts()
    android_licenses.android_notices(maven_texts)
    maven_groups = {group["text"]: group for group in maven_texts.result()}
    data = manifest()
    for notice in data["texts"]:
        path = ANDROID / "licenses" / notice["path"]
        text = app_licenses.decode(notice["path"], path.read_bytes())
        assert maven_groups[text]["title"] == notice["spdx"]

    native_texts = android_licenses.Texts()
    android_licenses.android_rust_notices(native_texts)
    native_groups = {group["text"]: group for group in native_texts.result()}
    rust = rust_manifest()
    entries = {entry["id"]: entry for entry in rust["texts"]}
    expected_titles: dict[str, str] = {}
    for component in rust["components"]:
        for text_id in component["texts"]:
            entry = entries[text_id]
            path = ANDROID / "licenses" / entry["path"]
            text = app_licenses.decode(entry["path"], path.read_bytes())
            expected_titles.setdefault(
                text,
                app_licenses.title_for(entry["names"][0], text, component["license"]),
            )
    assert {text: native_groups[text]["title"] for text in expected_titles} == expected_titles

    expected_statement_titles = {
        "typenum": "MIT OR Apache-2.0",
        "minimal-lexical": "LICENSE.md",
        "askama_parser": "LICENSE.md",
    }
    for name, expected_title in expected_statement_titles.items():
        component = next(item for item in rust["components"] if item["name"] == name)
        text_id = next(
            text_id
            for text_id in component["texts"]
            if entries[text_id]["names"][0].lower() in {"license", "license.md"}
        )
        entry = entries[text_id]
        path = ANDROID / "licenses" / entry["path"]
        text = app_licenses.decode(entry["path"], path.read_bytes())
        assert native_groups[text]["title"] == expected_title
        assert native_groups[text]["title"] != app_licenses.title_for(
            entry["names"][0],
            text,
            component["selected_license"],
        )


def test_android_license_texts_are_checksum_bound(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    with (copied / "Iroh-LICENSE-MIT.txt").open("a", encoding="utf-8") as handle:
        handle.write("\nchanged\n")
    with pytest.raises(ValueError, match="checksum changed"):
        android_licenses.android_notices(android_licenses.Texts(), copied / "components.json")


def test_every_checksum_bound_license_input_disables_checkout_conversion() -> None:
    data = manifest()
    rust = rust_manifest()
    paths = {
        *(ANDROID / "licenses" / entry["path"] for entry in data["texts"]),
        *(ANDROID / "licenses" / entry["path"] for entry in rust["texts"]),
        android_licenses.RUST_POLICY_OVERLAY,
        android_licenses.BASE_RUST_POLICY,
        android_licenses.RUST_COLLECTOR,
        ANDROID / "licenses" / rust_generator.TEXT_DIRECTORY.name
        / rust_generator.TEXT_ATTRIBUTES_NAME,
    }
    relative = sorted(str(path.relative_to(ROOT)) for path in paths)
    completed = subprocess.run(
        ["git", "check-attr", "-z", "text", "whitespace", "--", *relative],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        check=True,
    )
    fields = completed.stdout.decode().split("\0")
    assert fields[-1] == ""
    triples = [fields[index:index + 3] for index in range(0, len(fields) - 1, 3)]
    assert {(path, attribute): value for path, attribute, value in triples} == {
        (path, attribute): "unset"
        for path in relative
        for attribute in ("text", "whitespace")
    }


def test_android_rust_license_texts_are_checksum_bound(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    data = json.loads((copied / "iroh-rust.json").read_text(encoding="utf-8"))
    target = copied / data["texts"][0]["path"]
    with target.open("a", encoding="utf-8") as handle:
        handle.write("\nchanged\n")
    with pytest.raises(ValueError, match="checksum changed"):
        android_licenses.android_rust_notices(
            android_licenses.Texts(),
            copied / "iroh-rust.json",
        )


def test_android_rust_manifest_rejects_notice_path_prefix_tampering(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    path = copied / "iroh-rust.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["texts"][0]["path"] = f"extra/{data['texts'][0]['path']}"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid Android Rust license text entry"):
        android_licenses.android_rust_notices(android_licenses.Texts(), path)


def test_android_rust_manifest_rejects_native_digest_tampering(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    path = copied / "iroh-rust.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["artifact"]["libraries"][0]["sha256"] = "0" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match the official Iroh AAR"):
        android_licenses.android_rust_notices(android_licenses.Texts(), path)


@pytest.mark.parametrize("change", ["missing", "stale"])
def test_android_rust_manifest_rejects_missing_or_stale_components(tmp_path: Path, change: str) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    path = copied / "iroh-rust.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    index = next(index for index, component in enumerate(data["components"]) if component["name"] == "jni")
    if change == "missing":
        data["components"].pop(index)
        expected = "components do not match"
    else:
        data["components"][index]["version"] = "0.22.5"
        expected = "target membership is stale"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=expected):
        android_licenses.android_rust_notices(android_licenses.Texts(), path)


def test_android_rust_manifest_requires_every_mpl_source_offer(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    path = copied / "iroh-rust.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for source in data["sources"]:
        source["crates"] = [crate for crate in source["crates"] if crate["name"] != "uniffi_bindgen"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="source offers do not match"):
        android_licenses.android_rust_notices(android_licenses.Texts(), path)


def test_android_rust_manifest_requires_complete_rust_distribution_notices(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    path = copied / "iroh-rust.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    distribution = data["source_inputs"]["rust_distribution"]
    distribution["files"] = [
        item for item in distribution["files"] if item["path"] != "COPYRIGHT.html"
    ]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="omits required notices"):
        android_licenses.android_rust_notices(android_licenses.Texts(), path)


def test_android_rust_manifest_is_the_generated_android_target_union() -> None:
    data = rust_manifest()
    targets = data["targets"]
    assert set(targets) == android_licenses.RUST_TARGETS
    target_union = {identity for packages in targets.values() for identity in packages}
    cargo_components = {
        f"{item['name']}@{item['version']}"
        for item in data["components"]
        if item["class"] != "toolchain"
    }
    assert cargo_components == target_union
    assert {"jni@0.22.4", "ndk-context@0.1.1", "rustls-platform-verifier-android@0.2.0"} <= target_union
    assert not {
        "block2@0.6.2",
        "dispatch2@0.3.1",
        "objc2@0.6.5",
        "objc2-security@0.3.2",
        "objc2-system-configuration@0.3.2",
    } & target_union
    toolchain = [item for item in data["components"] if item["class"] == "toolchain"]
    assert toolchain == [{
        "authors": ["The Rust Project Developers"],
        "class": "toolchain",
        "crate_sha256": None,
        "license": "Apache-2.0 OR MIT",
        "name": "Rust standard library",
        "origin": "native",
        "repository": "https://github.com/rust-lang/rust",
        "selected_license": "Apache-2.0",
        "targets": sorted(android_licenses.RUST_TARGETS),
        "texts": toolchain[0]["texts"],
        "version": "1.99.1",
    }]
    distribution = data["source_inputs"]["rust_distribution"]
    assert set(toolchain[0]["texts"]) == {item["sha256"] for item in distribution["files"]}
    assert {
        "COPYRIGHT.html",
        "licenses/Apache-2.0.txt",
        "licenses/MIT.txt",
    } <= {item["path"] for item in distribution["files"]}
    assert data["counts"] == {
        "components": len(cargo_components) + 1,
        "cargo_components": len(cargo_components),
        "texts": len(data["texts"]),
        "mpl_components": 10,
    }


def test_committed_android_rust_notice_directory_is_a_complete_generated_artifact() -> None:
    data = rust_manifest()
    directory = ANDROID / "licenses" / rust_generator.TEXT_DIRECTORY.name
    rust_generator.verify_text_artifact(data, directory)
    expected = {rust_generator.TEXT_ATTRIBUTES_NAME} | {
        Path(entry["path"]).name for entry in data["texts"]
    }
    assert {path.name for path in directory.iterdir()} == expected
    assert (directory / rust_generator.TEXT_ATTRIBUTES_NAME).read_bytes() == rust_generator.TEXT_ATTRIBUTES


def test_android_rust_generator_stages_required_non_notice_artifacts(tmp_path: Path) -> None:
    notice_directory = tmp_path / "collected"
    (notice_directory / "iroh-ffi-1.2.0").mkdir(parents=True)
    (notice_directory / "uniffi_bindgen-0.31.2").mkdir()
    (notice_directory / "iroh-ffi-1.2.0" / "LICENSE").write_text(
        "iroh license\n",
        encoding="utf-8",
    )
    (notice_directory / "uniffi_bindgen-0.31.2" / "LICENSE").write_text(
        "uniffi license\n",
        encoding="utf-8",
    )
    registry = (
        "https://static.crates.io/crates/uniffi_bindgen/"
        "uniffi_bindgen-0.31.2.crate"
    )
    upstream = "https://github.com/mozilla/uniffi-rs/tree/" + "a" * 40
    (notice_directory / "NOTICE.md").write_text(
        f"Source offers:\n{registry}\n{upstream}\n",
        encoding="utf-8",
    )
    rust_notices = tmp_path / "rust-notices"
    (rust_notices / "licenses").mkdir(parents=True)
    (rust_notices / "COPYRIGHT.html").write_text("Rust copyright\n", encoding="utf-8")
    (rust_notices / "licenses" / "Apache-2.0.txt").write_text(
        "Apache license\n",
        encoding="utf-8",
    )
    (rust_notices / "licenses" / "MIT.txt").write_text("MIT license\n", encoding="utf-8")
    package_files = {
        "iroh-ffi": "LICENSES/iroh-ffi-1.2.0/LICENSE",
        "uniffi_bindgen": "LICENSES/uniffi_bindgen-0.31.2/LICENSE",
    }
    collection = {
        "packages": [
            {
                "name": "iroh-ffi",
                "version": "1.2.0",
                "license": "MIT OR Apache-2.0",
                "selected_license": "MIT",
                "class": "workspace",
                "crate_sha256": None,
                "repository": rust_generator.UPSTREAM_REPOSITORY,
                "authors": [],
                "files": [package_files["iroh-ffi"]],
            },
            {
                "name": "uniffi_bindgen",
                "version": "0.31.2",
                "license": "MPL-2.0",
                "selected_license": "MPL-2.0",
                "class": "registry",
                "crate_sha256": "b" * 64,
                "repository": "https://github.com/mozilla/uniffi-rs",
                "authors": [],
                "files": [package_files["uniffi_bindgen"]],
            },
        ],
        "mpl_sources": [{
            "name": "uniffi_bindgen",
            "version": "0.31.2",
            "registry_url": registry,
            "upstream_url": upstream,
        }],
    }
    identities = ["iroh-ffi@1.2.0", "uniffi_bindgen@0.31.2"]
    membership = {target: list(identities) for target in rust_generator.TARGETS.values()}
    manifest_data, staged = rust_generator.pack(
        collection,
        notice_directory,
        membership,
        [],
        {"schema_version": 1},
        rust_notices,
        rust_generator.RUST_TOOLCHAIN,
    )
    try:
        generated = staged / rust_generator.TEXT_DIRECTORY.name
        rust_generator.verify_text_artifact(manifest_data, generated)
        expected = {rust_generator.TEXT_ATTRIBUTES_NAME} | {
            Path(entry["path"]).name for entry in manifest_data["texts"]
        }
        assert {path.name for path in generated.iterdir()} == expected
        assert (generated / rust_generator.TEXT_ATTRIBUTES_NAME).read_bytes() == rust_generator.TEXT_ATTRIBUTES
        (generated / rust_generator.TEXT_ATTRIBUTES_NAME).unlink()
        with pytest.raises(
            rust_generator.GenerationError,
            match="notice directory is incomplete",
        ):
            rust_generator.verify_text_artifact(manifest_data, generated)
    finally:
        shutil.rmtree(staged)


@pytest.mark.parametrize("prepared", [ROOT, ROOT.parent, ANDROID])
def test_prepared_gradle_home_rejects_checkout_overlap(tmp_path: Path, prepared: Path) -> None:
    temporary_root = tmp_path / "proof"
    temporary_root.mkdir()
    with pytest.raises(verification.VerificationError, match="must not overlap the checkout"):
        verification.prepared_home(prepared, temporary_root)


def test_prepared_gradle_home_rejects_case_variant_checkout_path(tmp_path: Path) -> None:
    case_variant = Path(str(ROOT).swapcase())
    if not case_variant.is_dir() or os.path.samefile(case_variant, ROOT) is False:
        pytest.skip("the checkout filesystem is case-sensitive")
    temporary_root = tmp_path / "proof"
    temporary_root.mkdir()
    with pytest.raises(verification.VerificationError, match="must not overlap the checkout"):
        verification.prepared_home(case_variant, temporary_root)


def test_prepared_gradle_home_accepts_a_disjoint_temporary_directory(tmp_path: Path) -> None:
    temporary_root = tmp_path / "proof"
    temporary_root.mkdir()
    prepared = tmp_path / "prepared-gradle-home"
    prepared.mkdir()
    assert verification.prepared_home(prepared, temporary_root) == prepared.resolve()


def test_verification_metadata_covers_the_shipping_iroh_stack() -> None:
    namespace = {"v": "https://schema.gradle.org/dependency-verification"}
    root = ET.parse(ANDROID / "gradle" / "verification-metadata.xml").getroot()
    configuration = root.find("v:configuration", namespace)
    assert configuration is not None
    assert configuration.findtext("v:verify-metadata", namespaces=namespace) == "true"
    assert configuration.findtext("v:verify-signatures", namespaces=namespace) == "false"
    expected = {
        ("com.android.tools.build", "aapt2", "8.13.2-14304508", "aapt2-8.13.2-14304508-linux.jar"):
            "839609d6d776d6dd60a02aa577d97193ce3e650cf1deaabf062321e23bbd6bf6",
        ("com.android.tools.build", "aapt2", "8.13.2-14304508", "aapt2-8.13.2-14304508-osx.jar"):
            "0d47f17c3924e5472b6125aa608d949dd7f46510889729671f31f2f4d801e8e7",
        ("com.android.tools.build", "aapt2", "8.13.2-14304508", "aapt2-8.13.2-14304508-windows.jar"):
            "5dc730c3dc454b76d779a46036c06fd9c874039a31e22214434ecdbe64c3300a",
        ("computer.iroh", "iroh", "1.2.0", "iroh-1.2.0.jar"):
            "acdbccf07885300e9e2f3a04c368b7647981f53aae9d2b97ce61276f97017d4b",
        ("computer.iroh", "iroh-android", "1.2.0", "iroh-android-1.2.0.aar"):
            "2fa89f12369eca9c3d73be318ef70e36444610e6836c6a92caa115af866c2ce6",
        ("net.java.dev.jna", "jna", "5.15.0", "jna-5.15.0.aar"):
            "3ca530b982fa7a31f060fc532c986a92beade90ce605c8df20a18a8b9ce85f8b",
        ("org.jetbrains.kotlinx", "kotlinx-coroutines-android", "1.9.0",
         "kotlinx-coroutines-android-1.9.0.jar"):
            "bd783acd2f9738845d58380f46f45b5cde95d0cb03027d56725338b26bfc4d72",
        ("org.jetbrains.kotlinx", "kotlinx-coroutines-core-jvm", "1.9.0",
         "kotlinx-coroutines-core-jvm-1.9.0.jar"):
            "ad89c2892235e670f222d819cb3d81188143cb19a05b59df9889ae4269f5c70a",
        ("org.jetbrains.kotlin", "kotlin-stdlib", "2.3.10", "kotlin-stdlib-2.3.10.jar"):
            "f61662c6d3a2f8ef5bd34362a02d877772c39f393cd394feb259dfaf7f4d8437",
    }
    actual: dict[tuple[str, str, str, str], str] = {}
    for component in root.findall("v:components/v:component", namespace):
        identity = (component.attrib["group"], component.attrib["name"], component.attrib["version"])
        for artifact in component.findall("v:artifact", namespace):
            checksum = artifact.find("v:sha256", namespace)
            if checksum is not None:
                actual[(*identity, artifact.attrib["name"])] = checksum.attrib["value"]
    for identity, checksum in expected.items():
        assert actual.get(identity) == checksum
