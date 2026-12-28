from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest


ANDROID = Path(__file__).resolve().parents[1]
ROOT = ANDROID.parent
sys.path.insert(0, str(ANDROID / "scripts"))
sys.path.insert(0, str(ANDROID / "tests"))
import generate_app_licenses as android_licenses  # noqa: E402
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
    inventory = {
        "schema_version": 1,
        "configuration": "irohProbeRuntimeClasspath",
        "components": sorted(component_coordinates(data)),
    }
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


def test_stale_android_license_manifest_version_fails(tmp_path: Path) -> None:
    data = manifest()
    inventory = {
        "schema_version": 1,
        "configuration": "irohProbeRuntimeClasspath",
        "components": sorted(component_coordinates(data)),
    }
    for component in data["components"]:
        if component["name"] == "computer.iroh:iroh-android":
            component["version"] = "1.2.1"
            break
    stale = tmp_path / "components.json"
    stale.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(verification.VerificationError, match=r"missing .*iroh-android:1\.2\.0.*stale .*1\.2\.1"):
        verification.assert_license_inventory(stale, inventory)


def test_generated_page_preserves_web_schema_and_groups_exact_android_texts(tmp_path: Path) -> None:
    result = generate(tmp_path)
    data = manifest()
    assert result["schema_version"] == 1
    assert result["native"] is None
    assert result["sources"] == []
    assert result["web"] == {
        "sha256": android_licenses.sha256(WEB),
        "packages": 1,
    }
    expected_components = {
        (item["name"], item["version"], item["origin"]) for item in data["components"]
    } | {("example-web-package", "1.0.0", "web")}
    actual_components = {
        (component["name"], component["version"], component["origin"])
        for group in result["groups"]
        for component in group["components"]
    }
    assert actual_components == expected_components
    assert result["components"] == len(expected_components)

    by_text = {group["text"]: group for group in result["groups"]}
    components = data["components"]
    for notice in data["texts"]:
        path = ANDROID / "licenses" / notice["path"]
        text = app_licenses.decode(notice["path"], path.read_bytes())
        expected = {
            (component["name"], component["version"], component["origin"])
            for component in components
            if notice["id"] in component["texts"]
        }
        actual = {
            (component["name"], component["version"], component["origin"])
            for component in by_text[text]["components"]
        }
        assert actual == expected
        assert by_text[text]["title"] == notice["spdx"]


def test_android_license_texts_are_checksum_bound(tmp_path: Path) -> None:
    copied = tmp_path / "licenses"
    shutil.copytree(ANDROID / "licenses", copied)
    with (copied / "Iroh-LICENSE-MIT.txt").open("a", encoding="utf-8") as handle:
        handle.write("\nchanged\n")
    with pytest.raises(ValueError, match="checksum changed"):
        android_licenses.android_notices(android_licenses.Texts(), copied / "components.json")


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
