#!/usr/bin/env python3
"""Prove Android dependency verification fails closed for a wrong Iroh checksum.

The positive seed and the offline negative run use a copied Android project,
an isolated Gradle user home, and an isolated project cache. The repository's
Gradle cache and verification metadata are never written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


ANDROID = Path(__file__).resolve().parents[1]
MANIFEST = ANDROID / "licenses" / "components.json"
METADATA = ANDROID / "gradle" / "verification-metadata.xml"
INIT_SCRIPT = ANDROID / "tests" / "resolve_dependency_verification.init.gradle"
TARGET_ARTIFACT = "iroh-android-1.2.0.aar"


class VerificationError(RuntimeError):
    pass


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_android_project(destination: Path) -> Path:
    project = destination / "android"
    shutil.copytree(
        ANDROID,
        project,
        ignore=shutil.ignore_patterns(".gradle", "build", "local.properties"),
    )
    return project


def sdk_environment() -> dict[str, str]:
    environment = os.environ.copy()
    sdk = environment.get("ANDROID_HOME") or environment.get("ANDROID_SDK_ROOT")
    if not sdk:
        default = Path.home() / "Library" / "Android" / "sdk"
        if default.is_dir():
            sdk = str(default)
    if not sdk or not Path(sdk).is_dir():
        raise VerificationError("ANDROID_HOME or ANDROID_SDK_ROOT must name an installed Android SDK")
    environment["ANDROID_HOME"] = sdk
    return environment


def run_gradle(
    project: Path,
    gradle_home: Path,
    project_cache: Path,
    tasks: list[str],
    *,
    inventory: Path | None = None,
    offline: bool = False,
) -> subprocess.CompletedProcess[str]:
    command = [
        str(project / "gradlew"),
        "-p",
        str(project),
        "--project-cache-dir",
        str(project_cache),
        "--no-daemon",
        "--dependency-verification",
        "strict",
        "-PverificationConfiguration=releaseRuntimeClasspath",
        "-I",
        str(project / "tests" / INIT_SCRIPT.name),
    ]
    if offline:
        command.append("--offline")
    if inventory is not None:
        command.append(f"-PverificationInventoryOutput={inventory}")
    command.extend(tasks)
    environment = sdk_environment()
    environment["GRADLE_USER_HOME"] = str(gradle_home)
    return subprocess.run(
        command,
        cwd=project,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )


def assert_license_inventory(manifest_path: Path, inventory: dict) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1 or inventory.get("schema_version") != 1:
        raise VerificationError("unknown Android license or runtime inventory schema")
    if inventory.get("configuration") != "releaseRuntimeClasspath":
        raise VerificationError("runtime inventory is not based on releaseRuntimeClasspath")
    if inventory.get("qualification_configuration") != "irohProbeRuntimeClasspath":
        raise VerificationError("runtime inventory did not qualify irohProbeRuntimeClasspath")
    release = inventory.get("release_components")
    delta = inventory.get("qualification_delta")
    resolved = inventory.get("components")
    for label, values in (
        ("release", release),
        ("Iroh qualification delta", delta),
        ("combined", resolved),
    ):
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise VerificationError(f"runtime inventory has an invalid {label} component list")
    release_set = set(release)
    delta_set = set(delta)
    resolved_set = set(resolved)
    if release_set & delta_set:
        raise VerificationError("Iroh qualification delta overlaps releaseRuntimeClasspath")
    if "computer.iroh:iroh-android:1.2.0" not in release_set:
        raise VerificationError("releaseRuntimeClasspath does not contain iroh-android 1.2.0")
    if delta_set:
        raise VerificationError("irohProbeRuntimeClasspath has qualification-only components")
    if release_set != resolved_set:
        raise VerificationError("runtime inventory does not equal releaseRuntimeClasspath")
    components = manifest.get("components")
    if not isinstance(components, list):
        raise VerificationError("Android license manifest has no component list")
    licensed: set[str] = set()
    for component in components:
        if not isinstance(component, dict):
            raise VerificationError("Android license manifest has an invalid component")
        name, version, origin = component.get("name"), component.get("version"), component.get("origin")
        if not all(isinstance(value, str) and value for value in (name, version, origin)):
            raise VerificationError("Android license manifest has an invalid component")
        if origin != "native":
            raise VerificationError(f"Android license component has an invalid origin: {name} {origin}")
        coordinate = f"{name}:{version}"
        if coordinate in licensed:
            raise VerificationError(f"duplicate Android license component: {coordinate}")
        licensed.add(coordinate)
    if licensed != resolved_set:
        missing = sorted(resolved_set - licensed)
        stale = sorted(licensed - resolved_set)
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if stale:
            details.append("stale " + ", ".join(stale))
        raise VerificationError("Android license manifest does not match the resolved runtime: " + "; ".join(details))


def corrupt_iroh_checksum(metadata: Path) -> str:
    xml = metadata.read_text(encoding="utf-8")
    pattern = re.compile(
        r'(<component group="computer\.iroh" name="iroh-android" version="1\.2\.0">'
        r'.*?<artifact name="iroh-android-1\.2\.0\.aar">'
        r'.*?<sha256 value=")([0-9a-f]{64})(")',
        re.DOTALL,
    )
    match = pattern.search(xml)
    if match is None:
        raise VerificationError(f"{TARGET_ARTIFACT} has no checked-in SHA-256")
    original = match.group(2)
    corrupted = xml[:match.start(2)] + ("0" * 64) + xml[match.end(2):]
    metadata.write_text(corrupted, encoding="utf-8")
    return original


def failure_excerpt(output: str) -> str:
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if TARGET_ARTIFACT in line:
            return "\n".join(lines[max(0, index - 3): min(len(lines), index + 5)])
    return "\n".join(lines[-12:])


def paths_overlap(left: Path, right: Path) -> bool:
    """Whether two existing paths are equal or one contains the other."""

    def same_path(candidate: Path, protected: Path) -> bool:
        try:
            return candidate.samefile(protected)
        except OSError:
            return False

    return (
        same_path(left, right)
        or any(same_path(parent, right) for parent in left.parents)
        or any(same_path(left, parent) for parent in right.parents)
    )


def prepared_home(path: Path | None, temporary_root: Path) -> Path:
    if path is None:
        home = temporary_root / "gradle-home"
        home.mkdir()
        return home
    resolved = path.resolve()
    if not resolved.is_dir():
        raise VerificationError(f"prepared Gradle home does not exist: {resolved}")
    user_gradle = (Path.home() / ".gradle").resolve()
    if paths_overlap(resolved, user_gradle):
        raise VerificationError("the prepared Gradle home must not overlap ~/.gradle")
    checkout = ANDROID.parent.resolve()
    if paths_overlap(resolved, checkout):
        raise VerificationError("the prepared Gradle home must not overlap the checkout")
    return resolved


def run_proof(seed_home: Path | None = None, keep_temp: bool = False) -> tuple[str, Path | None]:
    workspace_checksum = digest(METADATA)
    temporary_root = Path(tempfile.mkdtemp(prefix="avibe-android-verification-"))
    retained: Path | None = temporary_root if keep_temp else None
    try:
        project = copy_android_project(temporary_root)
        gradle_home = prepared_home(seed_home, temporary_root)
        project_cache = temporary_root / "project-cache"
        project_cache.mkdir()
        inventory_path = temporary_root / "runtime-inventory.json"
        positive = run_gradle(
            project,
            gradle_home,
            project_cache,
            ["resolveDependencyVerificationArtifacts", "writeAndroidRuntimeInventory"],
            inventory=inventory_path,
        )
        if positive.returncode != 0:
            raise VerificationError("verified dependency seed failed:\n" + "\n".join(positive.stdout.splitlines()[-30:]))
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        assert_license_inventory(project / "licenses" / "components.json", inventory)

        original = corrupt_iroh_checksum(project / "gradle" / "verification-metadata.xml")
        negative = run_gradle(
            project,
            gradle_home,
            project_cache,
            ["resolveDependencyVerificationArtifacts"],
            offline=True,
        )
        if negative.returncode == 0:
            raise VerificationError("offline resolution unexpectedly accepted the wrong Iroh checksum")
        if "Dependency verification failed" not in negative.stdout or TARGET_ARTIFACT not in negative.stdout:
            raise VerificationError("offline failure did not identify dependency verification and the Iroh artifact:\n"
                                    + failure_excerpt(negative.stdout))
        if digest(METADATA) != workspace_checksum:
            raise VerificationError("the workspace verification metadata changed during the proof")
        return (
            f"corrupted {TARGET_ARTIFACT} SHA-256 {original} -> {'0' * 64}\n"
            + failure_excerpt(negative.stdout),
            retained,
        )
    finally:
        if not keep_temp:
            shutil.rmtree(temporary_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prepared-gradle-home",
        type=Path,
        help="reuse an isolated, test-owned Gradle home; ~/.gradle and checkout-overlapping paths are rejected",
    )
    parser.add_argument("--keep-temp", action="store_true", help="retain the copied test project and caches")
    arguments = parser.parse_args(argv)
    try:
        excerpt, retained = run_proof(arguments.prepared_gradle_home, arguments.keep_temp)
    except (OSError, ValueError, VerificationError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print("Verified resolution and Android license inventory passed.")
    print("Offline wrong-checksum resolution failed closed as expected:")
    print(excerpt)
    if retained is not None:
        print(f"Retained test state: {retained}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
