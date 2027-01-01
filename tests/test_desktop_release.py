from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

import pytest
import yaml

from scripts import desktop_release as release
from tests.test_cua_driver_packaging import windows_pe_bytes
from tests.test_desktop_runtime_bundle_builder import builder


ROOT = Path(__file__).resolve().parents[1]
TAG = "gh-v3.1.2rc1"
VERSION = "3.1.2-rc.1"
SOURCE = "a" * 40
INNER_TAG = "gh-v3.2.11rc1"
WINDOWS_TARGET = "x86_64-pc-windows-msvc"
WINDOWS_HISTORY_TAG = "gh-v3.2.11rc7"
WINDOWS_HISTORY_SOURCE = "c9bc6cdb239cc749e1056611124225b243289bbf"
INNER_LAYERS = (
    "installer-certum-authenticode-timestamped\n"
    "shell-certum-authenticode-timestamped\n"
    "driver-certum-authenticode-timestamped\n"
)


def workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())


def step(name, job="package", file="desktop-package.yml"):
    return next(item for item in workflow(file)["jobs"][job]["steps"] if item.get("name") == name)


def secret_references(value):
    """Names from canonical `${{ secrets.NAME }}` references; None marks any other `secrets` mention.

    Any access to the secrets context must spell the token, so counting every mention fails closed
    without parsing the expression language (index syntax, format strings, toJSON, prose).
    """
    if isinstance(value, dict):
        return set().union(*(secret_references(item) for pair in value.items() for item in pair))
    if isinstance(value, list):
        return set().union(*(secret_references(item) for item in value))
    if not isinstance(value, str):
        return set()
    canonical = re.findall(r"\$\{\{\s*secrets\.([A-Za-z_]\w*)\s*\}\}", value, re.IGNORECASE)
    other = len(re.findall(r"\bsecrets\b", value, re.IGNORECASE)) > len(canonical)
    return {name.upper() for name in canonical} | ({None} if other else set())


def driver_provenance_payload(target, prepared_binary_sha256):
    pinned_driver = release.pinned_driver_source(target)
    arch = release.TARGETS[target][1]
    payload = {
        "schema_version": 2,
        "version": pinned_driver["version"],
        "tag": pinned_driver["tag"],
        "source_commit": pinned_driver["source_commit"],
        "target": target,
        "arch": "arm64" if arch == "aarch64" else arch,
        "source_archive": pinned_driver["source_archive"],
        "source_archive_sha256": pinned_driver["source_archive_sha256"],
        "patch_variant": pinned_driver["patch_variant"],
        "patch_file": pinned_driver["patch_file"],
        "patch_sha256": pinned_driver["patch_sha256"],
        "patch_contract": pinned_driver["patch_contract"],
        "tool_snapshot_sha256": pinned_driver["tool_snapshot_sha256"],
        "prepared_binary_sha256": prepared_binary_sha256,
        "build_origin": "repository_patch_built",
    }
    if "patch_chain" in pinned_driver:
        payload["patch_order"] = pinned_driver["patch_order"]
        payload["patch_chain"] = pinned_driver["patch_chain"]
    return payload


def driver_pe_pair():
    """Format-only PE pair for the preservation check; not a signature or an executable."""
    before = bytearray(windows_pe_bytes())
    optional = 64 + 24
    struct.pack_into("<H", before, 64 + 20, 240)  # PE32+ optional header, 16 directories
    struct.pack_into("<I", before, optional + 108, 16)
    after = before.copy()
    struct.pack_into("<II", after, optional + 112 + 32, len(before), 16)
    return before, after + struct.pack("<IHH8s", 16, 0x200, 2, b"fixture!")


def assemble_assets(root, source=SOURCE, *, tag=TAG, inner_signed=False):
    """Use the real Runtime archive writer and desktop producer, then merge downloads."""
    version = release.desktop_version_from_tag(tag)
    directory = root / "desktop-dist"
    directory.mkdir()
    for target in release.release_targets(tag):
        system, arch, suffix = release.TARGETS[target]
        work = root / target
        payload = work / "payload"
        payload.mkdir(parents=True)
        (payload / "说明.txt").write_text("Runtime fixture 中文", encoding="utf-8")
        runtime = work / "runtime"
        runtime.mkdir()
        archive = runtime / "runtime.zip"
        size, count, tree = builder.create_runtime_zip(payload, archive)
        manifest = {
            "schema_version": 2, "runtime_version": release.package_version_from_release_tag(tag), "os": system, "arch": arch,
            "archive": archive.name, "archive_sha256": release.digest(archive),
            "archive_size": archive.stat().st_size, "unpacked_size": size,
            "entry_count": count, "tree_sha256": tree,
        }
        (runtime / "runtime-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        installer = work / ("native installer" + suffix)
        installer.write_bytes(f"installer bytes for {target}".encode())
        output = work / "output"
        driver_args = {}
        if system == "macos":
            prepared_driver = work / "prepared-cua-driver"
            prepared_driver.write_bytes(f"prepared driver for {target}".encode())
            driver = work / "cua-driver"
            driver.write_bytes(f"packaged driver for {target}".encode())
            provenance = work / "driver-provenance.json"
            provenance.write_text(
                json.dumps(
                    driver_provenance_payload(
                        target,
                        release.digest(prepared_driver),
                    )
                ),
                encoding="utf-8",
            )
            driver_args = {
                "prepared_driver": prepared_driver,
                "driver": driver,
                "driver_provenance_path": provenance,
                "driver_cdhash": "5" * 40,
            }
        else:
            prepared_driver = work / "prepared-cua-driver"
            prepared_driver.write_bytes(windows_pe_bytes())
            driver = work / "cua-driver"
            shutil.copyfile(prepared_driver, driver)
            provenance = work / "driver-provenance.json"
            provenance.write_text(json.dumps(driver_provenance_payload(target, release.digest(prepared_driver))))
            driver_args = {
                "prepared_driver": prepared_driver,
                "driver": driver,
                "driver_provenance_path": provenance,
            }
        signing = release.RELEASE_SIGNING_PROFILE[system]
        if system == "windows" and inner_signed:
            prepared_bytes, packaged_bytes = driver_pe_pair()
            prepared_driver.write_bytes(prepared_bytes)
            driver.write_bytes(packaged_bytes)
            provenance.write_text(json.dumps(driver_provenance_payload(target, release.digest(prepared_driver))))
            receipt = work / "inner-receipt.json"
            receipt.write_text(json.dumps({
                "source_sha": source, "target": target,
                "installed_sha256": {"avibe-desktop.exe": "b" * 64, "computer-use/cua-driver.exe": release.digest(driver)},
            }))
            signing = "certum-authenticode-inner"
            driver_args["inner_receipt"] = receipt
        release.record(version=version, target=target, tag=tag, source_sha=source,
                       installer=installer, runtime=runtime, output=output,
                       signing=signing, **driver_args)
        for path in output.iterdir():
            shutil.copyfile(path, directory / path.name)
    return directory


def rewrite_record(directory, target, *, source=None, signature=None, version=VERSION):
    """Replace a target's source record and/or SIGNATURE and re-hash, so only
    the semantic checks can tell."""
    names = release.asset_names(version, target)
    if source is not None:
        (directory / names[2]).write_text(json.dumps(source, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if signature is not None:
        (directory / names[3]).write_text(signature, encoding="utf-8")
    (directory / names[4]).write_text(
        "".join(f"{release.digest(directory / name)}  {name}\n" for name in sorted(names[:4])),
        encoding="utf-8",
    )


def test_new_desktop_release_rejects_rebuilt_wheel_even_with_valid_checksums(tmp_path, monkeypatch):
    tag = "gh-v3.2.15rc6"
    version = "3.2.15-rc.6"
    name = "avibe_os-3.2.15rc6-py3-none-any.whl"
    directory = assemble_assets(tmp_path, tag=tag, inner_signed=True)
    asset = {"name": name, "digest": "sha256:" + "a" * 64, "state": "uploaded", "size": 123}
    response = {"tagName": tag, "isDraft": False, "assets": [asset]}
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_kw: json.dumps(response))
    for target in release.release_targets(tag):
        path = directory / release.asset_names(version, target)[1]
        manifest = json.loads(path.read_bytes())
        manifest["avibe_wheel"] = {"name": name, "sha256": "a" * 64}
        path.write_text(json.dumps(manifest))
        rewrite_record(directory, target, version=version)
    release.verify(directory, tag, SOURCE)
    for wrong in ({}, {"name": name, "sha256": "b" * 64}, {"name": "other.whl", "sha256": "a" * 64}):
        manifest["avibe_wheel"] = wrong
        path.write_text(json.dumps(manifest))
        rewrite_record(directory, target, version=version)
        with pytest.raises(ValueError, match="published wheel"):
            release.verify(directory, tag, SOURCE)


@pytest.mark.parametrize("tag,required", [("gh-v3.2.15rc5", False), ("gh-v3.2.15rc6", True),
                                         ("v3.2.14", False), ("v3.2.15", True), ("gh-v3.2.16rc1", True)])
def test_wheel_policy_replay_and_missing_release_proof(monkeypatch, tag, required):
    calls = []

    def read(cmd, **kwargs):
        calls.append(cmd)
        return json.dumps({"tagName": tag, "isDraft": False, "assets": assets})

    monkeypatch.setattr(subprocess, "check_output", read)
    if not required:
        assert release.published_wheel(tag) is None
        assert not calls
        return
    asset = {"name": f"avibe_os-{release.package_version_from_release_tag(tag)}-py3-none-any.whl",
             "digest": "sha256:" + "a" * 64, "state": "uploaded", "size": 42}
    for assets in ([], [asset, asset], [dict(asset, state="open")], [dict(asset, digest=None)],
                   [dict(asset, digest="sha256:" + "z" * 64)], [dict(asset, name="avibe_os-wrong.whl")]):
        with pytest.raises(ValueError, match="published wheel"):
            release.published_wheel(tag)


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


@pytest.mark.parametrize("annotated", [False, True])
def test_real_tag_resolution_and_prepare_pin_runtime_before_build(tmp_path, monkeypatch, annotated):
    git(tmp_path, "init", "-q")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-qm", "tagged source")
    source = git(tmp_path, "rev-parse", "HEAD")
    if annotated:
        git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "tag", "-a", TAG, "-m", "test only")
    else:
        git(tmp_path, "tag", TAG)
    monkeypatch.chdir(tmp_path)
    assert release.resolve(TAG) == {"tag": TAG, "source_sha": source, "version": VERSION,
                                    "package_version": "3.1.2rc1", "inner_signing": "false",
                                    "targets": '["aarch64-apple-darwin","x86_64-pc-windows-msvc"]'}
    config, environment = tmp_path / "config.json", tmp_path / "env"
    release.prepare(VERSION, TAG, source, config, environment)
    assert environment.read_text().splitlines() == [
        "SETUPTOOLS_SCM_PRETEND_VERSION=3.1.2rc1",
        "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS=3.1.2rc1",
    ]
    override = json.loads(config.read_text())
    assert override["version"] == VERSION
    assert override["bundle"]["macOS"]["signingIdentity"] == "-"
    assert override["bundle"]["windows"] == {"certificateThumbprint": None, "signCommand": None}
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-qm", "different caller branch")
    with pytest.raises(ValueError, match="checkout/version"):
        release.prepare(VERSION, TAG, source, config, environment)
    with pytest.raises(ValueError, match="source SHA"):
        release.resolve(TAG, "b" * 40)


@pytest.mark.parametrize(("tag", "expected"), [("gh-v3.2.10rc999", "false"), ("v3.2.10", "false"),
                                             ("gh-v3.2.11rc0", "false"), (INNER_TAG, "true"),
                                             ("v3.2.11", "true"), ("gh-v4.0.0rc1", "true")])
def test_resolver_exports_numeric_windows_inner_signing_boundary(tmp_path, monkeypatch, tag, expected):
    output = tmp_path / "github-output"
    monkeypatch.setattr(release, "git_output", lambda *_: SOURCE)
    monkeypatch.setattr(sys, "argv", ["desktop_release", "resolve", "--tag", tag, "--output", str(output)])
    release.main()
    assert f"inner_signing={expected}" in output.read_text().splitlines()


@pytest.mark.parametrize(("tag", "expected"), [
    ("gh-v3.2.10rc999", "false"), ("v3.2.10", "false"), ("gh-v3.2.11rc0", "false"),
    (INNER_TAG, "true"), ("v3.2.11", "true"), ("gh-v4.0.0rc1", "true"),
    ("gh-v3.2.11rc01", None), ("v3.2.11rc1", None), ("refs/tags/v3.2.11", None), ("", None),
])
def test_windows_signing_policy_cli_does_not_need_a_tag_checkout(tmp_path, tag, expected):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/desktop_release.py"),
                             "windows-signing-policy", "--tag", tag], cwd=tmp_path,
                            capture_output=True, text=True)
    if expected is None:
        assert result.returncode != 0 and not result.stdout and "canonical" in result.stderr
    else:
        assert result.returncode == 0 and result.stdout == expected + "\n"


@pytest.mark.parametrize("tag", [TAG, "v3.1.2"])
@pytest.mark.parametrize("matching", [True, False])
def test_resolver_cli_enforces_backstop_sha_before_writing_outputs(tmp_path, tag, matching):
    git(tmp_path, "init", "-q")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-qm", "release fixture")
    source = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "tag", tag)
    output = tmp_path / "output"
    existing = "enabled=true\nupdater_enabled=false\n"
    output.write_text(existing)
    command = [sys.executable, str(ROOT / "scripts/desktop_release.py"), "resolve",
               "--tag", tag, "--source-sha", source if matching else "b" * 40,
               "--output", str(output)]
    result = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True)
    if matching:
        assert result.returncode == 0, result.stderr
        fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert fields["source_sha"] == source and fields["tag"] == tag
        assert (fields.get("deferred_announcement") == "true") == tag.startswith("v")
        assert json.loads(fields["targets"]) == list(release.release_targets(tag))
        assert fields["inner_signing"] == "false"
        assert fields["enabled"] == "true" and fields["updater_enabled"] == "false"
    else:
        assert result.returncode != 0 and "exact source SHA" in result.stderr
        assert output.read_text() == existing
        output.unlink()
        result = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True)
        assert result.returncode != 0 and not output.exists()


@pytest.mark.parametrize("tag", ["gh-v3.1.2", "gh-v3.1.2-rc1", "gh-v03.1.2rc1", "gh-v3.1.2rc01",
                                 "v3.1.2rc1", "gh-vnext", "gh-v3.1.2rc1\n", "--help", ""])
def test_malformed_test_tags_fail_before_git_or_publication(tag, monkeypatch):
    monkeypatch.setattr(release, "git_output", lambda *_: pytest.fail("invalid tag reached git"))
    with pytest.raises(ValueError, match="canonical"):
        release.resolve(tag)
    with pytest.raises(ValueError, match="canonical"):
        release.release_targets(tag)


def test_manual_prepare_retains_optional_signing_and_native_version(tmp_path):
    config, environment = tmp_path / "config.json", tmp_path / "env"
    release.prepare("2.0.0-beta.1+build.4", "", "", config, environment)
    assert json.loads(config.read_text()) == {"version": "2.0.0-beta.1+build.4"}
    assert not environment.exists()
    with pytest.raises(ValueError, match="SemVer"):
        release.prepare("2.0.0-01", "", "", config, environment)


@pytest.mark.parametrize(
    ("target", "expected_bundle"),
    [
        (
            "aarch64-apple-darwin",
            {
                "macOS": {
                    "files": {
                        "Helpers/cua-driver": "binaries/cua-driver-aarch64-apple-darwin",
                    },
                    "signingIdentity": "-",
                },
                "resources": {
                    "../cua-driver/policy-macos.yaml": "computer-use/policy.yaml",
                    "../cua-driver/tools-v0.31.0.json": "computer-use/tools-v0.31.0.json",
                    "../cua-driver/legacy/policy.yaml": "computer-use/legacy/policy.yaml",
                    "../cua-driver/legacy/tools-v0.31.0.json": "computer-use/legacy/tools-v0.31.0.json",
                    "../cua-driver/menu/policy.yaml": "computer-use/menu/policy.yaml",
                    "../cua-driver/menu/tools-v0.31.0.json": "computer-use/menu/tools-v0.31.0.json",
                    "../cua-driver/desktop-control/policy.yaml": "computer-use/desktop-control/policy.yaml",
                    "../cua-driver/desktop-control/tools-v0.31.0.json": "computer-use/desktop-control/tools-v0.31.0.json",
                    "../cua-driver/file-picker/policy.yaml": "computer-use/file-picker/policy.yaml",
                    "../cua-driver/file-picker/tools-v0.31.0.json": "computer-use/file-picker/tools-v0.31.0.json",
                    "../cua-driver/LICENSE.md": "computer-use/LICENSE.md",
                    "../cua-driver/sources.json": "computer-use/sources.json",
                    "binaries/cua-driver-aarch64-apple-darwin.provenance.json":
                        "computer-use/driver-provenance.json",
                },
            },
        ),
        (
            "x86_64-pc-windows-msvc",
            {
                "resources": {
                    "binaries/cua-driver-x86_64-pc-windows-msvc.exe": "computer-use/cua-driver.exe",
                    "../cua-driver/policy.yaml": "computer-use/policy.yaml",
                    "../cua-driver/tools-windows-v0.31.0.json": "computer-use/tools-windows-v0.31.0.json",
                    "../cua-driver/legacy/policy.yaml": "computer-use/legacy/policy.yaml",
                    "../cua-driver/legacy/tools-windows-v0.31.0.json": "computer-use/legacy/tools-windows-v0.31.0.json",
                    "../cua-driver/desktop-control/policy-windows.yaml": "computer-use/desktop-control/policy.yaml",
                    "../cua-driver/desktop-control/tools-windows-v0.31.0.json": "computer-use/desktop-control/tools-windows-v0.31.0.json",
                    "../cua-driver/LICENSE.md": "computer-use/LICENSE.md",
                    "../cua-driver/sources.json": "computer-use/sources.json",
                    "binaries/cua-driver-x86_64-pc-windows-msvc.exe.provenance.json":
                        "computer-use/driver-provenance.json",
                },
            },
        ),
    ],
)
def test_prepare_packages_platform_specific_computer_use_assets(tmp_path, target, expected_bundle):
    config, environment = tmp_path / "config.json", tmp_path / "env"
    release.prepare("2.0.0", "", "", config, environment, target)
    override = json.loads(config.read_text())
    assert override["version"] == "2.0.0"
    assert override.get("bundle") == expected_bundle
    assert not environment.exists()


def test_real_assembled_assets_pass_the_release_consumer(tmp_path, monkeypatch):
    directory = assemble_assets(tmp_path)
    monkeypatch.setattr(
        release.subprocess, "check_output",
        lambda *_args, **_kwargs: pytest.fail("current profile must not consult Git history"),
    )
    paths = release.verify(directory, TAG, SOURCE)
    assert len(paths) == len({path.name for path in paths}) == 10
    assert {path.suffix for path in paths} >= {".dmg", ".exe"}
    for target in release.release_targets(TAG):
        source = json.loads(
            (directory / release.asset_names(VERSION, target)[2]).read_text()
        )
        assert source["schema_version"] == (3 if "darwin" in target else 4)
        signature = (directory / release.asset_names(VERSION, target)[3]).read_text()
        if "darwin" in target:
            assert signature == (
                "runtime-developer-id-signed\n"
                "app-developer-id-notarized-stapled\n"
                "dmg-developer-id-notarized-stapled\n"
            )
        else:
            assert signature == "installer-certum-authenticode-timestamped\n"


@pytest.mark.parametrize(("tag", "targets"), [
    (TAG, ("aarch64-apple-darwin", "x86_64-pc-windows-msvc")),
    ("v3.1.2", tuple(release.TARGETS)),
])
def test_channel_targets_define_complete_publication_not_successful_job_subset(tmp_path, tag, targets):
    assert release.release_targets(tag) == targets
    directory = assemble_assets(tmp_path, tag=tag)
    assert len(release.verify(directory, tag, SOURCE)) == 5 * len(targets)
    # A missing platform cannot silently redefine the required set, stable Intel included.
    version = release.desktop_version_from_tag(tag)
    for target in targets:
        removed = {name: (directory / name).read_bytes() for name in release.asset_names(version, target)}
        for name in removed:
            (directory / name).unlink()
        with pytest.raises(ValueError, match="asset set"):
            release.verify(directory, tag, SOURCE)
        for name, content in removed.items():
            (directory / name).write_bytes(content)


def test_rc_verifier_refuses_unexpected_intel_assets(tmp_path):
    directory = assemble_assets(tmp_path)
    (directory / f"Avibe_{VERSION}_x86_64-apple-darwin.dmg").write_bytes(b"not an RC target")
    with pytest.raises(ValueError, match="asset set"):
        release.verify(directory, TAG, SOURCE)


def test_rc_intel_producers_fail_before_build_or_signing(tmp_path, monkeypatch):
    from scripts import desktop_updater

    monkeypatch.setattr(release, "git_output", lambda *_: pytest.fail("unsupported target reached git"))
    target = "x86_64-apple-darwin"
    with pytest.raises(ValueError, match="not published"):
        release.prepare(VERSION, TAG, SOURCE, tmp_path / "config", tmp_path / "env", target)
    with pytest.raises(ValueError, match="not published"):
        release.record(version=VERSION, target=target, tag=TAG, source_sha=SOURCE,
                       installer=tmp_path / "absent.dmg", runtime=tmp_path, output=tmp_path / "output",
                       signing="developer-id")
    with pytest.raises(ValueError, match="not published"):
        desktop_updater.produce(tmp_path, TAG, SOURCE, target, None)
    assert not list(tmp_path.iterdir())


HISTORICAL_RELEASES = [
    ("v3.2.7", "af7d0fb9ceebf7c961bdd21afa36e2bf6898f84b", {
        "aarch64-apple-darwin": "5eecefe71e1ea5f9fb2385fef0e1a8d6c08c2621bd68dabfe72c3dab63b1c3e5",
        "x86_64-apple-darwin": "f369db14850b0cc2f29ba59b638a86abc893ddf8e476fdef3c51d61522202b9c",
        WINDOWS_TARGET: "b3b8f545ab1aa6cb61a10361393a1232b858a855c10b9d7d645051de75eaf02b",
    }),
    ("v3.2.8", "643075b3fa441939e4aa476e53cff747703e22a3", {
        "aarch64-apple-darwin": "926a1754e9b7a98f45678eaf2a038d4245479604ab96fcd874c54bd115ffab4d",
        "x86_64-apple-darwin": "b61ac6ec27802af15c28598f7e0babc031f1f9f11fab67467c27501f514deade",
        WINDOWS_TARGET: "743ae3e20e250b432a91fb4665033e15464acf80e9a97dcf76b578854ee43300",
    }),
    ("gh-v3.2.10rc1", "56e006ebd89c50d55ce5bbbbd57e8568ce3b98e4", {
        "aarch64-apple-darwin": "e0e31ce04527de795781d8e0dd4a2edd07ed5988bc72f589bdd7311c9cc9f5f2",
        WINDOWS_TARGET: "819d4821632f07b006e1410a66e4e76dd543fe02efeb4841ba9d3a3adc4eb610",
    }),
]


def public_release_assets(tmp_path, tag, installer_hashes):
    directory = tmp_path / tag
    shutil.copytree(ROOT / "tests/fixtures/desktop_release" / tag, directory)
    for target, public_digest in installer_hashes.items():
        names = release.asset_names(release.desktop_version_from_tag(tag), target)
        installer = directory / names[0]
        installer.write_bytes(b"small installer stand-in")
        sums = directory / names[4]
        original = sums.read_bytes()
        published = f"{public_digest}  {installer.name}".encode()
        assert original.splitlines().count(published) == 1
        sums.write_bytes(original.replace(published, f"{release.digest(installer)}  {installer.name}".encode()))
    return directory


def trusted_historical_git(monkeypatch, *, fault=None):
    """Substitute only Git I/O, never the verifier's source selection or comparison."""
    manifest = (ROOT / "tests/fixtures/desktop_release/historical-c1d-sources.json").read_text(encoding="utf-8")
    assert hashlib.sha256(manifest.encode("utf-8")).hexdigest() == (
        "4fd3e168b0ffd7f633f8847feb1d57bb1f6ea7f0c6f129e6d9875407d9a442a3"
    )
    tags = {tag: source for tag, source, _ in HISTORICAL_RELEASES}
    tags[WINDOWS_HISTORY_TAG] = WINDOWS_HISTORY_SOURCE
    calls = []
    for key in ("GIT_NO_LAZY_FETCH", "GIT_NO_REPLACE_OBJECTS"):
        monkeypatch.setenv(key, "0")

    def read(command, **kwargs):
        assert command[:3] == ["git", "-C", str(ROOT)]
        assert kwargs["encoding"] == "utf-8"
        for key in ("GIT_NO_LAZY_FETCH", "GIT_NO_REPLACE_OBJECTS"):
            assert kwargs["env"][key] == "1"
            assert os.environ[key] == "0"  # Override only these Git children.
        args = command[3:]
        calls.append(args)
        if args[:2] == ["rev-parse", "--verify"]:
            if fault == "missing-tag":
                raise subprocess.CalledProcessError(128, command, stderr="missing local tag")
            assert args[2].startswith("refs/tags/") and args[2].endswith("^{commit}")
            tag = args[2][len("refs/tags/"):-len("^{commit}")]
            if fault == "tag-source-swap":
                return "b" * 40 + "\n"
            return (SOURCE if tag in {TAG, INNER_TAG} else tags[tag]) + "\n"
        assert args[0] == "show"
        source, name = args[1].split(":", 1)
        assert name == "desktop/cua-driver/sources.json"
        if fault in {"missing-object", "missing-manifest"}:
            raise subprocess.CalledProcessError(128, command, stderr=fault)
        if fault == "malformed-manifest":
            return '{"schema_version":1,"driver":{}}\n'
        if fault == "invalid-json":
            return "not json\n"
        if source == SOURCE:
            return release.CUA_DRIVER_SOURCES.read_text(encoding="utf-8")
        assert source in tags.values()
        return manifest

    monkeypatch.setattr(release.subprocess, "check_output", read)
    return calls


@pytest.mark.parametrize(("tag", "source_sha", "installer_hashes"), HISTORICAL_RELEASES)
def test_public_release_metadata_remains_verifiable(tmp_path, monkeypatch, tag, source_sha, installer_hashes):
    """Real public sidecars remain verifiable against independent tag-source pins.

    This proves metadata compatibility, not installer authenticity or update acceptance.
    Sidecars: github.com/avibe-bot/avibe/releases/download/{tag}/{name}.
    Installer digests: releases/expanded_assets/{tag}. Trusted source fixture:
    independently read Git objects documented in fixtures/desktop_release/README.md.
    """
    directory = public_release_assets(tmp_path, tag, installer_hashes)
    calls = trusted_historical_git(monkeypatch)
    monkeypatch.chdir(tmp_path)  # Never resolve history in a caller/Bot repository.
    assert len(release.verify(directory, tag, source_sha)) == 5 * len(installer_hashes)
    assert calls
    assert calls == [
        entry
        for target in release.release_targets(tag)
        for entry in [
            ["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
            ["show", f"{source_sha}:desktop/cua-driver/sources.json"],
        ]
    ]


@pytest.mark.parametrize("fault", [
    "tag-source-swap", "missing-tag", "missing-object", "missing-manifest",
    "malformed-manifest", "invalid-json", "altered-old-profile", "bad-cdhash",
    "bad-origin", "bad-signature", "bad-hash",
])
def test_historical_release_requires_bound_source_and_retains_other_checks(tmp_path, monkeypatch, fault):
    tag, source_sha, installer_hashes = HISTORICAL_RELEASES[-1]
    directory = public_release_assets(tmp_path, tag, installer_hashes)
    target = "aarch64-apple-darwin"
    version = release.desktop_version_from_tag(tag)
    names = release.asset_names(version, target)
    source = json.loads((directory / names[2]).read_text())
    if fault == "altered-old-profile":
        source["computer_use_driver"]["patch_contract"] = "unreviewed contract"
    elif fault == "bad-cdhash":
        source["computer_use_driver"]["packaged_cdhash"] = "invalid"
    elif fault == "bad-origin":
        source["computer_use_driver"]["build_origin"] = "upstream_release"
    if fault in {"altered-old-profile", "bad-cdhash", "bad-origin"}:
        rewrite_record(directory, target, source=source, version=version)
    elif fault == "bad-signature":
        rewrite_record(directory, target, signature="app-adhoc\n", version=version)
    elif fault == "bad-hash":
        (directory / names[0]).write_bytes(b"modified after recorded checksum")
    calls = trusted_historical_git(monkeypatch, fault=fault)
    expected = (
        "hash mismatch" if fault == "bad-hash" else
        "signature policy" if fault == "bad-signature" else
        "tag.*source" if fault == "tag-source-swap" else
        "local historical" if fault in {
            "missing-tag", "missing-object", "missing-manifest", "malformed-manifest", "invalid-json",
        } else "Driver provenance mismatch"
    )
    with pytest.raises(ValueError, match=expected):
        release.verify(directory, tag, source_sha)
    if fault == "bad-hash":
        assert calls == []  # Do not catch/reinterpret a hash failure as historical.
    elif fault in {"tag-source-swap", "missing-tag"}:
        assert len(calls) == 1  # Refuse before reading a manifest for an unbound tag.
    else:
        assert calls[-1] == ["show", f"{source_sha}:desktop/cua-driver/sources.json"]


def test_old_driver_profile_cannot_be_selected_by_a_current_release_sidecar(tmp_path, monkeypatch):
    directory = assemble_assets(tmp_path)
    target = "aarch64-apple-darwin"
    names = release.asset_names(VERSION, target)
    source = json.loads((directory / names[2]).read_text())
    old_sidecar = ROOT / "tests/fixtures/desktop_release/gh-v3.2.10rc1/Avibe_3.2.10-rc.1_aarch64-apple-darwin.SOURCE.json"
    source["computer_use_driver"] = json.loads(old_sidecar.read_text())["computer_use_driver"]
    rewrite_record(directory, target, source=source)
    calls = trusted_historical_git(monkeypatch)
    with pytest.raises(ValueError, match="Driver provenance mismatch"):
        release.verify(directory, TAG, SOURCE)
    assert calls == [
        ["rev-parse", "--verify", f"refs/tags/{TAG}^{{commit}}"],
        ["show", f"{SOURCE}:desktop/cua-driver/sources.json"],
    ]


def test_current_prepared_driver_consumer_rejects_historical_profile_without_git(tmp_path, monkeypatch):
    """History is a verifier-only compatibility path, never a producer bypass."""
    target = "aarch64-apple-darwin"
    prepared = tmp_path / "prepared-cua-driver"
    prepared.write_bytes(b"test-owned helper bytes")
    old_sidecar = ROOT / "tests/fixtures/desktop_release/gh-v3.2.10rc1/Avibe_3.2.10-rc.1_aarch64-apple-darwin.SOURCE.json"
    provenance = json.loads(old_sidecar.read_text())["computer_use_driver"]
    provenance["prepared_binary_sha256"] = release.digest(prepared)
    path = tmp_path / "provenance.json"
    path.write_text(json.dumps(provenance), encoding="utf-8")
    monkeypatch.setattr(
        release.subprocess, "check_output",
        lambda *_args, **_kwargs: pytest.fail("producer must not consult historical pins"),
    )
    with pytest.raises(ValueError, match="Invalid prepared Cua Driver provenance"):
        release.verify_driver_prepared(target, prepared, path)


def published_windows_inner_source():
    path = ROOT / "tests/fixtures/desktop_release/gh-v3.2.11rc7/Avibe_3.2.11-rc.7_x86_64-pc-windows-msvc.SOURCE.json"
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "937891bd64be1fa1e5bef5b5af3b378c8ddb4bb7ea38e9855bbf1db7aa52cb94"
    return raw


@pytest.mark.parametrize("fault", [
    None, "tag-source-swap", "missing-tag", "missing-object", "missing-manifest",
    "changed-chain", "changed-order", "new-source-old-chain", "target", "origin",
    "installed-payload", "unsigned-driver", "extra-field", "signature", "hash",
])
def test_published_windows_schema_five_binds_historical_chain_and_signed_fields(tmp_path, monkeypatch, fault):
    """The real RC7 schema5 chain needs history; schema4 fixtures cannot cover it."""
    tag, source_sha = (
        (INNER_TAG, SOURCE) if fault == "new-source-old-chain"
        else (WINDOWS_HISTORY_TAG, WINDOWS_HISTORY_SOURCE)
    )
    version = release.desktop_version_from_tag(tag)
    directory = assemble_assets(tmp_path, source=source_sha, tag=tag, inner_signed=True)
    names = release.asset_names(version, WINDOWS_TARGET)
    raw = published_windows_inner_source()
    record = json.loads(raw)
    driver = record["computer_use_driver"]
    if fault == "new-source-old-chain":
        record.update(tag=tag, source_sha=source_sha, version=version,
                      package_version=release.package_version_from_release_tag(tag))
    elif fault == "changed-chain":
        driver["patch_chain"][0]["sha256"] = "0" * 64
    elif fault == "changed-order":
        driver["patch_order"].reverse()
    elif fault == "target":
        driver["target"] = "aarch64-pc-windows-msvc"
    elif fault == "origin":
        driver["build_origin"] = "upstream_release"
    elif fault == "installed-payload":
        record["installed_sha256"]["computer-use/cua-driver.exe"] = "0" * 64
    elif fault == "unsigned-driver":
        driver["prepared_binary_sha256"] = driver["packaged_sha256"]
    elif fault == "extra-field":
        driver["packaged_cdhash"] = "5" * 40
    modified = fault in {
        "new-source-old-chain", "changed-chain", "changed-order", "target", "origin",
        "installed-payload", "unsigned-driver", "extra-field",
    }
    (directory / names[2]).write_bytes(raw)
    rewrite_record(
        directory, WINDOWS_TARGET, version=version, source=record if modified else None,
        signature="installer-unsigned\n" if fault == "signature" else None,
    )
    if fault == "hash":
        (directory / names[0]).write_bytes(b"modified after recorded checksum")
    calls = trusted_historical_git(monkeypatch, fault=fault)
    if fault is None:
        assert (directory / names[2]).read_bytes() == raw
        assert len(release.verify(directory, tag, source_sha)) == 10
    else:
        expected = (
            "hash mismatch" if fault == "hash" else
            "signature policy" if fault == "signature" else
            "installed Windows payload" if fault == "installed-payload" else
            "tag.*source" if fault == "tag-source-swap" else
            "local historical" if fault in {"missing-tag", "missing-object", "missing-manifest"} else
            "Windows Cua Driver provenance"
        )
        with pytest.raises(ValueError, match=expected):
            release.verify(directory, tag, source_sha)
    if fault == "hash":
        assert calls == []
    elif fault in {"tag-source-swap", "missing-tag"}:
        assert calls == [["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"]]
    else:
        assert calls == [
            ["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
            ["show", f"{source_sha}:desktop/cua-driver/sources.json"],
        ]


@pytest.mark.parametrize("consumer", ["record-validator", "prepared"])
def test_windows_producers_reject_old_schema_five_chain_without_history(tmp_path, monkeypatch, consumer):
    driver = json.loads(published_windows_inner_source())["computer_use_driver"]
    monkeypatch.setattr(
        release.subprocess, "check_output",
        lambda *_args, **_kwargs: pytest.fail("Windows producer must not consult historical pins"),
    )
    if consumer == "record-validator":
        with pytest.raises(ValueError, match="Windows Cua Driver provenance"):
            release.validate_windows_driver_record(WINDOWS_TARGET, driver, inner_signed=True)
    else:
        prepared = tmp_path / "cua-driver.exe"
        prepared.write_bytes(windows_pe_bytes())
        driver["prepared_binary_sha256"] = release.digest(prepared)
        provenance = tmp_path / "provenance.json"
        provenance.write_text(json.dumps(driver), encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid prepared Cua Driver provenance"):
            release.verify_driver_prepared(WINDOWS_TARGET, prepared, provenance)


@pytest.mark.parametrize("tag", [INNER_TAG, "v3.2.11"])
def test_new_windows_release_round_trip(tmp_path, tag):
    directory = assemble_assets(tmp_path, tag=tag, inner_signed=True)
    assert len(release.verify(directory, tag, SOURCE)) == 5 * len(release.release_targets(tag))
    work = tmp_path / WINDOWS_TARGET
    source = json.loads(next(directory.glob("*windows-msvc.SOURCE.json")).read_bytes())
    assert source["schema_version"] == 5
    driver = source["computer_use_driver"]
    packaged = driver.pop("packaged_sha256")
    assert driver == json.loads((work / "driver-provenance.json").read_text())
    assert packaged != driver["prepared_binary_sha256"] == release.digest(work / "prepared-cua-driver")
    assert source["installed_sha256"] == {"avibe-desktop.exe": "b" * 64, "computer-use/cua-driver.exe": packaged}
    assert packaged == release.digest(work / "cua-driver")
    assert next(directory.glob("*windows-msvc.SIGNATURE")).read_text() == INNER_LAYERS


@pytest.mark.parametrize(("tag", "target"), [("v3.2.10", WINDOWS_TARGET), (INNER_TAG, "aarch64-apple-darwin")])
def test_schema_five_is_only_valid_for_windows_from_cutoff(tmp_path, tag, target):
    directory = assemble_assets(tmp_path, tag=tag, inner_signed=(tag == INNER_TAG))
    version = release.desktop_version_from_tag(tag)
    names = release.asset_names(version, target)
    source = json.loads((directory / names[2]).read_text())
    source.update(schema_version=5, installed_sha256={"avibe-desktop.exe": "b" * 64,
                                                      "computer-use/cua-driver.exe": "c" * 64})
    rewrite_record(directory, target, source=source, signature=INNER_LAYERS, version=version)
    with pytest.raises(ValueError, match="schema mismatch"):
        release.verify(directory, tag, SOURCE)


@pytest.mark.parametrize("mutation", ["schema1", "schema2", "schema3", "schema4", "no-shell-layer",
                                      "no-driver-layer", "vendor-layer", "swapped-layers", "vendor-hash",
                                      "no-shell-hash", "bad-shell-hash", "wrong-driver-hash", "unsigned-driver",
                                      "wrong-patch-chain", "wrong-patch-order"])
def test_schema_five_semantic_checks_survive_rehashed_sidecars(tmp_path, mutation):
    directory = assemble_assets(tmp_path, tag=INNER_TAG, inner_signed=True)
    source = json.loads(next(directory.glob("*windows-msvc.SOURCE.json")).read_text())
    driver = source["computer_use_driver"]
    hashes = source["installed_sha256"]
    layers = INNER_LAYERS.splitlines(keepends=True)
    if mutation.startswith("schema"):
        # Strip all new evidence and supply a self-consistent *legacy* record.
        schema = source["schema_version"] = int(mutation[-1])
        del source["installed_sha256"]
        driver["packaged_sha256"] = driver["prepared_binary_sha256"]
        if schema <= 3:
            del source["computer_use_driver"]
        layers = layers[:1] if schema >= 3 else ["installer-unsigned\n"]
    elif mutation == "no-shell-layer":
        del layers[1]
    elif mutation == "no-driver-layer":
        del layers[2]
    elif mutation == "swapped-layers":
        layers[1:] = reversed(layers[1:])
    elif mutation == "vendor-layer":
        layers.append("runtime-certum-authenticode-timestamped\n")
    elif mutation == "vendor-hash":
        hashes["runtime/python.exe"] = "d" * 64
    elif mutation == "no-shell-hash":
        del hashes["avibe-desktop.exe"]
    elif mutation == "bad-shell-hash":
        hashes["avibe-desktop.exe"] = 1
    elif mutation == "wrong-driver-hash":
        hashes["computer-use/cua-driver.exe"] = "d" * 64
    elif mutation == "unsigned-driver":
        hashes["computer-use/cua-driver.exe"] = driver["packaged_sha256"] = driver["prepared_binary_sha256"]
    elif mutation == "wrong-patch-chain":
        driver["patch_chain"][0]["sha256"] = "0" * 64
    elif mutation == "wrong-patch-order":
        driver["patch_order"].reverse()
    rewrite_record(directory, WINDOWS_TARGET, source=source, signature="".join(layers), version="3.2.11-rc.1")
    with pytest.raises(ValueError, match="schema mismatch|signature policy|payload hashes|Cua Driver provenance"):
        release.verify(directory, INNER_TAG, SOURCE)


@pytest.mark.parametrize(("mutation", "error"), [
    (None, None), ("missing", "inner receipt"), ("stale", "receipt identity"), ("target", "receipt identity"),
    ("duplicate", "Duplicate desktop evidence"), ("wrong-digest", "payload hashes"), ("extra", "payload hashes"),
    ("old-profile", "inner signing profile"), ("unsigned-intermediate", "inner signing profile"),
    ("changed-payload", "changed installer payload"), ("old-tag", "inner receipt"), ("manual", "inner receipt"),
])
def test_record_cli_requires_bound_extraction_receipt_and_preserved_driver(tmp_path, mutation, error):
    assemble_assets(tmp_path, tag=INNER_TAG, inner_signed=True)
    work = tmp_path / WINDOWS_TARGET
    receipt = work / "inner-receipt.json"
    evidence = json.loads(receipt.read_text())
    driver = work / "cua-driver"
    tag = INNER_TAG
    profile = "certum-authenticode-inner"
    args = []
    if mutation == "stale":
        evidence["source_sha"] = "c" * 40
    elif mutation == "target":
        evidence["target"] = "aarch64-apple-darwin"
    elif mutation == "wrong-digest":
        evidence["installed_sha256"]["computer-use/cua-driver.exe"] = "d" * 64
    elif mutation == "extra":
        evidence["installed_sha256"]["vendor/node.exe"] = "d" * 64
    elif mutation == "changed-payload":
        damaged = bytearray(driver.read_bytes())
        damaged[400] ^= 1
        driver.write_bytes(damaged)
        # Matching both receipt and digest must not excuse unrelated built bytes.
        evidence["installed_sha256"]["computer-use/cua-driver.exe"] = release.digest(driver)
    elif mutation == "old-profile":
        profile = "certum-authenticode"
    elif mutation == "unsigned-intermediate":
        args.append("--intermediate")
        profile = "unsigned"
    elif mutation == "old-tag":
        tag = "v3.2.10"
    elif mutation == "manual":
        tag = ""
    serialized = json.dumps(evidence)
    if mutation == "duplicate":
        serialized = serialized.replace('"avibe-desktop.exe":', '"avibe-desktop.exe":"shadowed", "avibe-desktop.exe":')
    receipt.write_text(serialized)
    if mutation != "missing":
        args.extend(["--inner-receipt", str(receipt)])
    output = work / "cli-output"
    result = subprocess.run([
        sys.executable, str(ROOT / "scripts/desktop_release.py"), "record", "--tag", tag,
        "--version", "3.2.11-rc.1", "--source-sha", SOURCE, "--target", WINDOWS_TARGET,
        "--installer", str(work / "native installer.exe"), "--runtime", str(work / "runtime"),
        "--prepared-driver", str(work / "prepared-cua-driver"), "--driver", str(driver),
        "--driver-provenance-path", str(work / "driver-provenance.json"),
        "--output", str(output), "--signing", profile, *args,
    ], capture_output=True, text=True)
    if error:
        assert result.returncode != 0 and error in result.stderr
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert next(output.glob("*.SIGNATURE")).read_text() == INNER_LAYERS


@pytest.mark.parametrize(("tag", "target", "schema"), [
    (TAG, WINDOWS_TARGET, 1), (TAG, WINDOWS_TARGET, 2), (TAG, WINDOWS_TARGET, 3),
    (TAG, WINDOWS_TARGET, 4), (INNER_TAG, "aarch64-apple-darwin", 3),
])
def test_historical_source_parser_keeps_its_published_json_rules(tmp_path, tag, target, schema):
    # A new Windows policy must not change the legacy decoder, even for macOS on that tag.
    directory = assemble_assets(tmp_path, tag=tag, inner_signed=(tag == INNER_TAG))
    version = release.desktop_version_from_tag(tag)
    names = release.asset_names(version, target)
    path = directory / names[2]
    source = json.loads(path.read_text())
    source["schema_version"] = float(schema)
    if target == WINDOWS_TARGET and schema < 4:
        del source["computer_use_driver"]
    old_signature = "installer-unsigned\n" if schema < 3 else None
    # Last schema field wins. Historically JSON 4.0 compares equal to schema 4, etc.
    raw = json.dumps(source).replace('"schema_version": ' + str(float(schema)),
                                     '"schema_version": 5, "schema_version": ' + str(float(schema)))
    path.write_text(raw, encoding="utf-8")
    rewrite_record(directory, target, signature=old_signature, version=version)
    assert len(release.verify(directory, tag, SOURCE)) == 10
    # Conversely, Python's original UTF-8 (not UTF-8-SIG) decoder rejects a BOM.
    path.write_text(raw, encoding="utf-8-sig")
    rewrite_record(directory, target, version=version)
    with pytest.raises(json.JSONDecodeError):
        release.verify(directory, tag, SOURCE)


@pytest.mark.parametrize(("schema_fields", "error"), [
    ('"schema_version": 5.0', "schema mismatch"),
    ('"schema_version": 4, "schema_version": 5', "Duplicate desktop evidence"),
    ('"schema_version": 5, "schema_version": 4', "Duplicate desktop evidence"),
])
def test_schema_five_decoder_cannot_be_selected_by_record_fields(tmp_path, schema_fields, error):
    directory = assemble_assets(tmp_path, tag=INNER_TAG, inner_signed=True)
    path = next(directory.glob("*windows-msvc.SOURCE.json"))
    raw = path.read_text().replace('"schema_version": 5', schema_fields)
    path.write_text(raw, encoding="utf-8")
    rewrite_record(directory, WINDOWS_TARGET, version=release.desktop_version_from_tag(INNER_TAG))
    with pytest.raises(ValueError, match=error):
        release.verify(directory, INNER_TAG, SOURCE)


@pytest.mark.parametrize("schema", [1, 2])
def test_verify_accepts_published_legacy_records_with_their_adhoc_layers(tmp_path, schema):
    directory = assemble_assets(tmp_path)
    for target in release.release_targets(TAG):
        system = release.TARGETS[target][0]
        names = release.asset_names(VERSION, target)
        source = json.loads((directory / names[2]).read_text(encoding="utf-8"))
        source["schema_version"] = schema
        if schema == 1 or system == "windows":
            source.pop("computer_use_driver", None)
        legacy = (
            "app-adhoc\ndmg-unsigned-unnotarized\n"
            if system == "macos" else "installer-unsigned\n"
        )
        rewrite_record(directory, target, source=source, signature=legacy)
    assert len(release.verify(directory, TAG, SOURCE)) == 10


def test_verify_accepts_published_schema_three_windows_without_a_driver(tmp_path):
    """Schema 3 Windows installers predate Computer Use but already use Certum."""
    directory = assemble_assets(tmp_path)
    target = "x86_64-pc-windows-msvc"
    source = json.loads((directory / release.asset_names(VERSION, target)[2]).read_text())
    source["schema_version"] = 3
    source.pop("computer_use_driver")
    rewrite_record(directory, target, source=source)
    assert len(release.verify(directory, TAG, SOURCE)) == 10


@pytest.mark.parametrize("mutation", ["missing", "macos-snapshot", "patch", "target", "upstream", "resigned", "cdhash"])
def test_windows_release_consumer_requires_exact_source_build_provenance(tmp_path, monkeypatch, mutation):
    """Matching release checksums must not conceal wrong-platform or unsigned-contract drift."""
    directory = assemble_assets(tmp_path)
    target = "x86_64-pc-windows-msvc"
    source = json.loads((directory / release.asset_names(VERSION, target)[2]).read_text())
    driver = source["computer_use_driver"]
    if mutation == "missing":
        source.pop("computer_use_driver")
    elif mutation == "macos-snapshot":
        driver["tool_snapshot_sha256"] = release.pinned_driver_source()["tool_snapshot_sha256"]
    else:
        field, value = {
            "patch": ("patch_sha256", "0" * 64),
            "target": ("target", "aarch64-pc-windows-msvc"),
            "upstream": ("build_origin", "upstream_release"),
            "resigned": ("packaged_sha256", "0" * 64),
            "cdhash": ("packaged_cdhash", "0" * 40),
        }[mutation]
        driver[field] = value
    rewrite_record(directory, target, source=source)
    trusted_historical_git(monkeypatch)
    with pytest.raises(ValueError, match="Windows Cua Driver provenance"):
        release.verify(directory, TAG, SOURCE)


@pytest.mark.parametrize("fault", ["altered-old-profile", "tag-source-swap", "missing-tag"])
def test_historical_windows_schema_four_requires_bound_source_and_rejects_forged_profile(
    tmp_path, monkeypatch, fault
):
    tag, source_sha, installer_hashes = HISTORICAL_RELEASES[-1]
    directory = public_release_assets(tmp_path, tag, installer_hashes)
    target = "x86_64-pc-windows-msvc"
    version = release.desktop_version_from_tag(tag)
    names = release.asset_names(version, target)
    if fault == "altered-old-profile":
        source = json.loads((directory / names[2]).read_text())
        source["computer_use_driver"]["patch_sha256"] = "0" * 64
        rewrite_record(directory, target, source=source, version=version)
    calls = trusted_historical_git(monkeypatch)
    base_read = release.subprocess.check_output

    def read_with_windows_fault(command, **kwargs):
        # Let the macOS target resolve first (2 git reads) so the fault tests
        # the Windows schema-4 historical lookup rather than stopping on macOS.
        if fault in {"tag-source-swap", "missing-tag"} and len(calls) >= 2:
            calls.append(command[3:])
            if fault == "missing-tag":
                raise subprocess.CalledProcessError(128, command, stderr="missing local tag")
            return "b" * 40 + "\n"
        return base_read(command, **kwargs)

    monkeypatch.setattr(release.subprocess, "check_output", read_with_windows_fault)
    expected = (
        "tag.*source" if fault == "tag-source-swap" else
        "local historical" if fault == "missing-tag" else
        "Windows Cua Driver provenance"
    )
    with pytest.raises(ValueError, match=expected):
        release.verify(directory, tag, source_sha)
    if fault == "altered-old-profile":
        assert len(calls) == 4
        assert calls[-1] == ["show", f"{source_sha}:desktop/cua-driver/sources.json"]
    else:
        assert len(calls) == 3
        assert calls[-1] == ["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"]


@pytest.mark.parametrize("mutation", [None, "changed-pe", "bad-pe", "cdhash"])
def test_windows_handoff_binds_unchanged_helper_bytes(tmp_path, mutation):
    """The Certum handoff may alter the outer installer, never its inner helper."""
    assemble_assets(tmp_path)
    target = "x86_64-pc-windows-msvc"
    work = tmp_path / target
    driver = work / "cua-driver"
    if mutation == "changed-pe":
        driver.write_bytes(driver.read_bytes() + b"changed after preparation")
    elif mutation == "bad-pe":
        driver.write_bytes(b"not an executable")
    kwargs = {
        "packaged_driver": driver,
        "packaged_cdhash": "0" * 40 if mutation == "cdhash" else None,
    }
    if mutation:
        with pytest.raises(ValueError, match="Windows Cua Driver"):
            release.driver_provenance(target, work / "prepared-cua-driver", work / "driver-provenance.json", **kwargs)
    else:
        result = release.driver_provenance(target, work / "prepared-cua-driver", work / "driver-provenance.json", **kwargs)
        assert result["packaged_sha256"] == result["prepared_binary_sha256"]
        assert "packaged_cdhash" not in result


@pytest.mark.parametrize("mutation", [None, "staged-exe", "captured-exe", "capture-record", "native-record", "missing-record"])
def test_windows_packaging_gate_binds_capture_to_staged_exe(tmp_path, mutation):
    """A valid source provenance cannot substitute evidence from another EXE.

    Exercise the workflow's CLI boundary: the prior prepared-only verification
    accepted an unrelated capture, and had no evidence-bound summary.
    """
    target = "x86_64-pc-windows-msvc"
    driver = tmp_path / "staged.exe"
    driver.write_bytes(windows_pe_bytes())
    expected = release.digest(driver)
    provenance = tmp_path / "driver-provenance.json"
    provenance.write_text(json.dumps(driver_provenance_payload(target, expected)))
    evidence = tmp_path / "evidence"
    production = evidence / "production"
    production.mkdir(parents=True)
    captured = production / "cua-driver.exe"
    captured.write_bytes(driver.read_bytes())
    capture_path = production / "capture.json"
    capture_path.write_text(json.dumps({"binary_sha256": expected}))
    native_path = evidence / "provenance.json"
    # PowerShell's writer may include a UTF-8 BOM.
    native_path.write_text(json.dumps({"production_binary_sha256": expected}), encoding="utf-8-sig")
    if mutation == "staged-exe":
        driver.write_bytes(driver.read_bytes() + b"different staged build")
    elif mutation == "captured-exe":
        captured.write_bytes(captured.read_bytes() + b"different captured build")
    elif mutation == "capture-record":
        capture_path.write_text(json.dumps({"binary_sha256": "0" * 64}))
    elif mutation == "native-record":
        native_path.write_text(json.dumps({"production_binary_sha256": "0" * 64}))
    elif mutation == "missing-record":
        capture_path.unlink()
    summary = tmp_path / "summary.md"
    summary.write_text("Earlier job summary\n")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/desktop_release.py"), "verify-driver-prepared",
         "--target", target, "--driver", str(driver), "--provenance-path", str(provenance),
         "--windows-evidence", str(evidence), "--summary", str(summary)],
        capture_output=True, text=True,
    )
    if mutation:
        assert result.returncode != 0
        assert summary.read_text() == "Earlier job summary\n"
        if mutation in {"captured-exe", "capture-record", "native-record"}:
            assert "capture does not match the staged installer input" in result.stderr
        elif mutation == "staged-exe":
            assert "Invalid prepared Cua Driver provenance" in result.stderr
        else:
            assert "capture.json" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert summary.read_text().startswith("Earlier job summary\n")
        assert f"Packaged candidate SHA-256: `{expected}`" in summary.read_text()
        assert "separate source-built Rust test executables, not production EXE actions" in summary.read_text()
        assert json.loads(provenance.read_text())["prepared_binary_sha256"] == expected


def test_windows_workflow_keeps_helper_provenance_through_outer_signing():
    """The staged paths are an inter-job artifact contract not exercised by Python calls."""
    prepare = step("Prepare and verify pinned Windows Cua Driver as ordinary user")
    assert prepare["if"] == "runner.os == 'Windows'"
    assert prepare["env"] == {"DRIVER_CACHE_HIT": "${{ steps.windows-cua-driver-cache.outputs.cache-hit }}"}
    assert 'prepare-cua-driver.py --target "${{ matrix.target }}" --defer-windows-contract --reuse-verified' in prepare["run"]
    assert "Cua Driver cache rejected" in prepare["run"]
    assert "-ProductionBinaryPath" in prepare["run"]
    assert "-ProductionEvidencePath" in prepare["run"]
    assert "verify-driver-prepared" in prepare["run"]
    assert "--windows-evidence $evidence" in prepare["run"]
    assert "--summary $env:GITHUB_STEP_SUMMARY" in prepare["run"]
    assert prepare["run"].index("generate-windows-cua-snapshot.py") < prepare["run"].index("verify-driver-prepared")
    assert "PyYAML==6.0.3" in prepare["run"]
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    assert steps.index(prepare) < steps.index(step("Build self-contained installer"))
    staged = step("Stage unsigned Windows installer for Certum")["run"]
    final = step("Record final signed desktop metadata", "certum-windows-sign", "desktop-release.yml")["run"]
    assert "windows-signing-input/computer-use/cua-driver.exe" in staged
    assert "windows-signing-input/computer-use/driver-provenance.json" in staged
    assert "--prepared-driver windows-input/computer-use/cua-driver.exe" in final
    assert "--driver windows-input/computer-use/cua-driver.exe" in final
    assert "--driver-provenance-path windows-input/computer-use/driver-provenance.json" in final
    assert "--signing certum-authenticode" in final
    signing = step("Sign installer with Certum SimplySign", "certum-windows-sign", "desktop-release.yml")["run"]
    assert "computer-use" not in signing and "cua-driver" not in signing


def test_verify_requires_signed_macos_layers_on_current_records(tmp_path):
    directory = assemble_assets(tmp_path)
    target = "aarch64-apple-darwin"
    rewrite_record(directory, target, signature="app-adhoc\ndmg-unsigned-unnotarized\n")
    with pytest.raises(ValueError, match="signature policy"):
        release.verify(directory, TAG, SOURCE)


def test_verify_rejects_schema_two_macos_metadata_without_driver(tmp_path):
    directory = assemble_assets(tmp_path)
    target = next(
        target
        for target, (system, _arch, _suffix) in release.TARGETS.items()
        if system == "macos"
    )
    names = release.asset_names(VERSION, target)
    source_path = directory / names[2]
    source = json.loads(source_path.read_text(encoding="utf-8"))
    assert source["schema_version"] == 3
    source.pop("computer_use_driver")
    source_path.write_text(
        json.dumps(source, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (directory / names[4]).write_text(
        "".join(
            f"{release.digest(directory / name)}  {name}\n"
            for name in sorted(names[:4])
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Driver provenance"):
        release.verify(directory, TAG, SOURCE)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 1),
        ("arch", "wrong-arch"),
        ("source_archive", "wrong-source.tar.gz"),
        ("source_archive_sha256", "f" * 64),
        ("patch_sha256", "e" * 64),
    ],
)
def test_verify_rejects_mismatched_driver_provenance(tmp_path, field, value):
    directory = assemble_assets(tmp_path)
    target = next(
        target
        for target, (system, _arch, _suffix) in release.TARGETS.items()
        if system == "macos"
    )
    names = release.asset_names(VERSION, target)
    source_path = directory / names[2]
    source = json.loads(source_path.read_text(encoding="utf-8"))
    source["computer_use_driver"][field] = value
    source_path.write_text(
        json.dumps(source, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (directory / names[4]).write_text(
        "".join(
            f"{release.digest(directory / name)}  {name}\n"
            for name in sorted(names[:4])
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Driver provenance"):
        release.verify(directory, TAG, SOURCE)


def test_driver_provenance_binds_prepared_and_packaged_driver_bytes(tmp_path):
    target = "aarch64-apple-darwin"
    prepared = tmp_path / "prepared-cua-driver"
    prepared.write_bytes(b"prepared driver")
    packaged = tmp_path / "packaged-cua-driver"
    packaged.write_bytes(b"signed packaged driver")
    provenance = tmp_path / "driver-provenance.json"
    provenance.write_text(
        json.dumps(driver_provenance_payload(target, release.digest(prepared))),
        encoding="utf-8",
    )

    result = release.driver_provenance(
        target,
        prepared,
        provenance,
        packaged_driver=packaged,
        packaged_cdhash="5" * 40,
    )

    assert result["prepared_binary_sha256"] == release.digest(prepared)
    assert result["packaged_sha256"] == release.digest(packaged)
    assert result["prepared_binary_sha256"] != result["packaged_sha256"]


@pytest.mark.parametrize("digest_source", ["wrong", "packaged"])
def test_driver_provenance_rejects_unbound_prepared_digest(
    tmp_path, digest_source
):
    target = "aarch64-apple-darwin"
    prepared = tmp_path / "prepared-cua-driver"
    prepared.write_bytes(b"prepared driver")
    packaged = tmp_path / "packaged-cua-driver"
    packaged.write_bytes(b"signed packaged driver")
    prepared_digest = (
        "f" * 64
        if digest_source == "wrong"
        else release.digest(packaged)
    )
    provenance = tmp_path / "driver-provenance.json"
    provenance.write_text(
        json.dumps(driver_provenance_payload(target, prepared_digest)),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Invalid prepared Cua Driver provenance"):
        release.driver_provenance(
            target,
            prepared,
            provenance,
            packaged_driver=packaged,
            packaged_cdhash="5" * 40,
        )


@pytest.mark.parametrize("target", release.release_targets(TAG))
def test_workflow_record_command_feeds_the_release_consumer(tmp_path, target):
    windows = target == "x86_64-pc-windows-msvc"
    directory = assemble_assets(tmp_path)
    work = tmp_path / target
    scripts = work / "scripts"
    scripts.mkdir()
    for name in ("desktop_release.py", "release_package_version.py", "github_release.py"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    source_dir = work / "desktop/cua-driver"
    source_dir.mkdir(parents=True)
    shutil.copyfile(
        ROOT / "desktop/cua-driver/sources.json",
        source_dir / "sources.json",
    )
    runtime = work / "desktop/src-tauri/resources/runtime"
    runtime.parent.mkdir(parents=True)
    shutil.copytree(work / "runtime", runtime)
    installer = work / (
        "desktop/target/release/bundle/nsis/Avibe_fixture-setup.exe"
        if windows else "desktop/target/release/bundle/dmg/Avibe_fixture.dmg"
    )
    installer.parent.mkdir(parents=True)
    shutil.copyfile(work / ("native installer" + release.TARGETS[target][2]), installer)
    prepared_driver = work / f"desktop/src-tauri/binaries/cua-driver-{target}{'.exe' if windows else ''}"
    prepared_driver.parent.mkdir(parents=True)
    shutil.copyfile(work / "prepared-cua-driver", prepared_driver)
    if windows:
        shutil.copyfile(work / "driver-provenance.json", prepared_driver.with_name(prepared_driver.name + ".provenance.json"))
    binaries = work / "bin"
    binaries.mkdir()
    (binaries / "python").symlink_to(sys.executable)
    (binaries / "git").write_text(f"#!/bin/sh\nprintf '%s\\n' '{SOURCE}'\n")
    (binaries / "git").chmod(0o755)
    command = step("Record artifact hashes")["run"].replace("${{ matrix.target }}", target)
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", command], cwd=work,
                            env={**os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
                                 "AVIBE_DESKTOP_VERSION": VERSION, "RELEASE_TAG": "" if windows else TAG, "TARGET": target,
                                 "RUNNER_OS": "macOS" if "darwin" in target else "Windows",
                                 "apple_signing": "enabled",
                                 "driver_packaged_path": str(work / "cua-driver"),
                                 "driver_provenance_path": str(work / "driver-provenance.json"),
                                 "driver_packaged_cdhash": "5" * 40},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    if windows:
        # Non-release builds record locally; tagged builds defer this command to Certum.
        names = release.asset_names(VERSION, target)
        output = work / "desktop-package"
        assert (output / names[3]).read_text() == "installer-unsigned\n"
        source = json.loads((output / names[2]).read_text())
        assert source["schema_version"] == 4 and source["tag"] == ""
        assert source["computer_use_driver"]["packaged_sha256"] == release.digest(prepared_driver)
    else:
        for path in (work / "desktop-package").iterdir():
            shutil.copyfile(path, directory / path.name)
        assert len(release.verify(directory, TAG, SOURCE)) == 10


@pytest.mark.parametrize("mutation", ["missing-target", "extra-file", "installer-bytes", "runtime-version",
                                     "runtime-target", "source-sha", "signature", "missing-hashes"])
def test_consumer_rejects_incomplete_or_mismatched_release(tmp_path, mutation):
    directory = assemble_assets(tmp_path)
    target = next(iter(release.TARGETS))
    names = release.asset_names(VERSION, target)
    if mutation == "missing-target":
        for name in names:
            (directory / name).unlink()
    elif mutation == "extra-file":
        (directory / "SIGNATURE").write_text("ambiguous metadata")
    elif mutation == "missing-hashes":
        (directory / names[4]).unlink()
    elif mutation == "installer-bytes":
        (directory / names[0]).write_bytes(b"changed installer")
    else:
        if mutation == "signature":
            (directory / names[3]).write_text("app-identity-signed\n")
        else:
            name = names[2] if mutation == "source-sha" else names[1]
            path = directory / name
            data = json.loads(path.read_text())
            data[{"source-sha": "source_sha", "runtime-version": "runtime_version",
                  "runtime-target": "arch"}[mutation]] = "incorrect"
            path.write_text(json.dumps(data))
        # Matching hashes alone cannot substitute for the semantic contract.
        (directory / names[4]).write_text("".join(
            f"{release.digest(directory / name)}  {name}\n" for name in sorted(names[:4])
        ))
    with pytest.raises(ValueError):
        release.verify(directory, TAG, SOURCE)


@pytest.mark.parametrize("mutation", ["archive", "version", "signing", "ad-hoc-release"])
def test_producer_rejects_incorrect_runtime_or_signing(tmp_path, mutation):
    assemble_assets(tmp_path)
    target = next(iter(release.TARGETS))
    work = tmp_path / target
    if mutation == "archive":
        (work / "runtime/runtime.zip").write_bytes(b"tampered archive")
    if mutation == "version":
        path = work / "runtime/runtime-manifest.json"
        data = json.loads(path.read_text())
        data["runtime_version"] = "0.1.0"
        path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        driver_args = {}
        if "darwin" in target:
            driver_args = {
                "prepared_driver": work / "prepared-cua-driver",
                "driver": work / "cua-driver",
                "driver_provenance_path": work / "driver-provenance.json",
                "driver_cdhash": "5" * 40,
            }
        release.record(version=VERSION, target=target, tag=TAG, source_sha=SOURCE,
                       installer=work / "native installer.dmg", runtime=work / "runtime",
                       output=work / "rejected", signing={"signing": "identity", "ad-hoc-release": "ad-hoc"}.get(
                           mutation, "developer-id"), **driver_args)
    assert not (work / "rejected").exists()


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("gh-v3.2.6rc1", "installer-certum-authenticode-timestamped\n"),
        ("v3.2.5", "installer-certum-authenticode-timestamped\n"),
        ("", "installer-unsigned\n"),
        ("refs/heads/master", "installer-unsigned\n"),
    ],
)
def test_windows_release_policy_signs_rc_and_stable_but_not_manual_or_nonrelease(tag, expected):
    assert release.release_signature("x86_64-pc-windows-msvc", tag) == expected


@pytest.mark.parametrize(("profile", "layers"), [
    ("developer-id", "runtime-developer-id-signed\napp-developer-id-notarized-stapled\ndmg-developer-id-notarized-stapled\n"),
    ("ad-hoc", "runtime-unsigned\napp-adhoc\ndmg-unsigned-unnotarized\n"),
])
def test_manual_record_names_the_layers_it_produced(tmp_path, profile, layers):
    assemble_assets(tmp_path)
    work = tmp_path / "aarch64-apple-darwin"
    release.record(version="3.1.2-dev.1", target="aarch64-apple-darwin", tag="", source_sha=SOURCE,
                   installer=work / "native installer.dmg", runtime=work / "runtime", output=work / "manual",
                   signing=profile, prepared_driver=work / "prepared-cua-driver", driver=work / "cua-driver",
                   driver_provenance_path=work / "driver-provenance.json", driver_cdhash="5" * 40)
    assert (work / "manual" / "Avibe_3.1.2-dev.1_aarch64-apple-darwin.SIGNATURE").read_text() == layers


def test_macos_build_version_parser_supports_both_platform_commands():
    def build_version(minos="11.0", sdk="26.5"):
        return f"""
Load command 9
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform 1
    minos {minos}
      sdk {sdk}
   ntools 1
"""

    def version_min(version="10.13", sdk="26.5"):
        return f"""
Load command 9
      cmd LC_VERSION_MIN_MACOSX
  cmdsize 16
  version {version}
      sdk {sdk}
"""

    assert release.parse_macos_build_versions(build_version()) == [
        ("LC_BUILD_VERSION", "11.0", "26.5")
    ]
    assert release.parse_macos_build_versions(version_min()) == [
        ("LC_VERSION_MIN_MACOSX", "10.13", "26.5")
    ]


def test_macos_build_version_verifier_checks_each_binary_ceiling(
    tmp_path, monkeypatch, capsys
):
    binary = tmp_path / "avibe-desktop"
    binary.write_bytes(b"Mach-O fixture")

    def build_version(minos="11.0", sdk="26.5"):
        return f"""
Load command 9
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform 1
    minos {minos}
      sdk {sdk}
   ntools 1
"""

    def version_min(version="10.13", sdk="26.5"):
        return f"""
Load command 9
      cmd LC_VERSION_MIN_MACOSX
  cmdsize 16
  version {version}
      sdk {sdk}
"""

    def verify(output, maximum_deployment_target, architectures="x86_64"):
        def check_output(command, **kwargs):
            if command[:2] == ["lipo", "-archs"]:
                return architectures
            assert command[:2] == ["otool", "-arch"]
            return output

        monkeypatch.setattr(release.subprocess, "check_output", check_output)
        release.verify_macos_build_versions(
            [(binary, maximum_deployment_target)],
            minimum_sdk="26.0",
        )

    verify(version_min(), "11.0")
    assert (
        f"{binary} [x86_64]: LC_VERSION_MIN_MACOSX deployment target 10.13, sdk 26.5"
        in capsys.readouterr().out
    )
    verify(build_version(minos="13.0"), "13.0", architectures="arm64")
    assert (
        f"{binary} [arm64]: LC_BUILD_VERSION deployment target 13.0, sdk 26.5"
        in capsys.readouterr().out
    )
    for output, message in (
        (build_version(sdk="15.5"), "sdk >= 26.0"),
        (build_version(minos="14.0"), "deployment target <= 13.0"),
    ):
        with pytest.raises(ValueError, match=message):
            verify(output, "13.0")

    with pytest.raises(ValueError, match="no LC_BUILD_VERSION or LC_VERSION_MIN_MACOSX"):
        verify("Load command 1\n      cmd LC_SYMTAB\n", "11.0")
    with pytest.raises(ValueError, match="expected exactly one"):
        verify(f"{build_version()}\n{version_min()}", "11.0")


def test_macos_desktop_builds_pin_xcode_and_check_link_metadata():
    package = workflow("desktop-package.yml")["jobs"]["package"]
    runners = json.loads(re.fullmatch(r"\$\{\{ fromJSON\('(.*)'\)\[matrix.target\] \}\}", package["runs-on"])[1])
    assert runners == {
        "aarch64-apple-darwin": "macos-26",
        "x86_64-apple-darwin": "macos-26-intel",
        "x86_64-pc-windows-msvc": "windows-latest",
    }
    assert package["env"]["DEVELOPER_DIR"] == (
        "${{ contains(matrix.target, '-apple-') && '/Applications/Xcode_26.6.app/Contents/Developer' || '' }}"
    )
    assert "MACOSX_DEPLOYMENT_TARGET" not in package["env"]
    cache = next(
        item for item in package["steps"] if item.get("name") == "Restore Rust build cache"
    )
    assert "steps.toolchain.outputs.apple" in cache["with"]["key"]
    assert "format('default-target-{0}-', steps.toolchain.outputs.apple)" in cache["with"]["key"]

    shell = workflow("desktop-shell.yml")["jobs"]["shell"]
    shell_macos = next(
        item
        for item in shell["strategy"]["matrix"]["include"]
        if item["os"] == "macos-26"
    )
    assert shell_macos["developer_dir"] == "/Applications/Xcode_26.6.app/Contents/Developer"
    assert "macosx_deployment_target" not in shell_macos
    assert "MACOSX_DEPLOYMENT_TARGET" not in shell["env"]

    for job in (package, shell):
        report = next(
            item
            for item in job["steps"]
            if item.get("name") == "Report pinned Apple toolchain"
        )
        assert "xcodebuild -version" in report["run"]
        assert "xcrun --sdk macosx --show-sdk-version" in report["run"]
        assert "SDKROOT=" in report["run"]
        check = next(
            item
            for item in job["steps"]
            if item.get("name") == "Verify macOS SDK and deployment target ceiling"
        )
        assert "verify-macos-build-version" in check["run"]
        assert "--minimum-sdk 26.0" in check["run"]
        assert "target/debug/avibe-desktop=11.0" in check["run"] or (
            "Contents/MacOS/$executable=11.0" in check["run"]
        )
    package_check = next(
        item
        for item in package["steps"]
        if item.get("name") == "Verify macOS SDK and deployment target ceiling"
    )
    assert 'Contents/MacOS/$executable=11.0' in package_check["run"]
    assert "Contents/Helpers/cua-driver=13.0" in package_check["run"]


@pytest.mark.parametrize("tag", [TAG, "v3.1.2", ""])
def test_desktop_workflow_builds_with_the_matching_release_manifest(tmp_path, tag):
    # RC, stable, and unsigned warm-up all enter the same reusable package job.
    prepare = step("Prepare Show Runtime manifest")
    assert prepare["env"]["RELEASE_TAG"] == "${{ inputs.release_tag }}"
    runtime = step("Build verified private Runtime")
    # Run the actual workflow commands, intercepting just the two external programs.
    programs = ["scripts/prepare_local_show_runtime_manifest.py", "desktop/scripts/build-runtime-bundle.py"]
    for i, program in enumerate(programs):
        path = tmp_path / program
        path.parent.mkdir(parents=True)
        path.write_text(f"import json, sys\nfrom pathlib import Path\nPath('args{i}').write_text(json.dumps(sys.argv[1:]))")
    # Exercise both steps without assuming the developer's Python is named 'python'.
    env = {**os.environ, "RELEASE_TAG": tag, "RUNNER_TEMP": str(tmp_path / "runner temp"), "TEST_PYTHON": sys.executable}
    for command in (prepare["run"], runtime["run"].replace("${{ matrix.target }}", "aarch64-apple-darwin")):
        subprocess.run(["bash", "-ec", 'python() { "$TEST_PYTHON" "$@"; }; ' + command], cwd=tmp_path, env=env, check=True)
    source = json.loads((tmp_path / "args0").read_text())
    package = json.loads((tmp_path / "args1").read_text())
    manifest = runtime["env"]["AVIBE_DESKTOP_SHOW_MANIFEST"].replace("${{ runner.temp }}", env["RUNNER_TEMP"])
    assert source == (["--release-tag", tag] if tag else []) + ["--output", manifest]
    # Historical tags replay with their own builder; keep its CLI unchanged.
    assert package == ["--target", "aarch64-apple-darwin"]


def test_pinned_wheel_download_hands_only_the_tagged_file_and_digest_to_builder(tmp_path):
    download = step("Download the pinned Stage 1 wheel")
    assert download["if"] == "inputs.wheel_sha256 != ''"
    assert download["env"]["WHEEL_SHA256"] == "${{ inputs.wheel_sha256 }}"
    temp = tmp_path / "runner temp"
    env = {**os.environ, "RELEASE_TAG": "gh-v3.2.15rc6", "WHEEL_SHA256": "a" * 64,
           "GITHUB_ENV": str(tmp_path / "env"), "RUNNER_TEMP": str(temp),
           "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS": "3.2.15rc6"}
    subprocess.run(["bash", "-ec", 'gh() { printf "%s\\n" "$@" > args; }; ' + download["run"]],
                   cwd=tmp_path, env=env, check=True)
    name = "avibe_os-3.2.15rc6-py3-none-any.whl"
    assert (tmp_path / "args").read_text().splitlines() == [
        "release", "download", "gh-v3.2.15rc6", "--repo", "avibe-bot/avibe", "--pattern", name, "--dir", str(temp),
    ]
    assert (tmp_path / "env").read_text().splitlines() == [
        f"AVIBE_DESKTOP_WHEEL={temp}/{name}", "AVIBE_DESKTOP_WHEEL_SHA256=" + "a" * 64,
    ]


def test_workflow_signs_every_macos_layer_before_recording():
    package = workflow("desktop-package.yml")
    triggers = package.get("on", package.get(True))
    assert set(triggers) == {"workflow_dispatch", "workflow_call", "push", "schedule"}
    assert "secrets" not in triggers["workflow_call"]
    assert package["concurrency"]["cancel-in-progress"] == (
        "${{ (github.event_name == 'push' || github.event_name == 'schedule' || "
        "inputs.warmup == true) && github.ref == 'refs/heads/master' && !inputs.release_tag }}"
    )
    # Only the default branch warms caches; tag pushes reach this build only through desktop-release.yml.
    assert triggers["push"]["branches"] == ["master"] and "tags" not in triggers["push"]
    jobs = workflow("desktop-release.yml")["jobs"]
    for job_name, targets_output, inner_signing in (
        ("desktop-packages-macos", "macos_targets", False),
        (
            "desktop-packages-windows",
            "windows_targets",
            "${{ needs.resolve-desktop-release.outputs.inner_signing == 'true' }}",
        ),
    ):
        caller = jobs[job_name]
        assert caller["uses"] == "./.github/workflows/desktop-package.yml"
        # Environment secrets resolve empty in a called job without inheritance (actions/runner#4453).
        assert caller["secrets"] == "inherit"
        assert caller["with"]["source_sha"] == "${{ needs.resolve-desktop-release.outputs.source_sha }}"
        assert caller["with"]["targets"] == f"${{{{ needs.resolve-desktop-release.outputs.{targets_output} }}}}"
        assert caller["with"]["inner_signing"] == inner_signing
        assert caller["with"]["wheel_sha256"] == "${{ needs.release-backstop.outputs.wheel_sha256 }}"
    build = package["jobs"]["package"]
    steps = build["steps"]
    assert steps[0]["with"]["ref"] == "${{ inputs.source_sha || github.sha }}"
    matrix = build["strategy"]["matrix"]
    assert set(matrix) == {"target"}  # No include entries can add Intel back to an RC.
    default = re.fullmatch(r"\$\{\{ fromJSON\(inputs.targets \|\| '(.*)'\) \}\}", matrix["target"])[1]
    assert json.loads(default) == list(release.TARGETS)
    assert jobs["resolve-desktop-release"]["outputs"]["targets"] == "${{ steps.resolve.outputs.targets }}"
    assert jobs["resolve-desktop-release"]["outputs"]["macos_targets"] == "${{ steps.partition.outputs.macos_targets }}"
    assert jobs["resolve-desktop-release"]["outputs"]["windows_targets"] == "${{ steps.partition.outputs.windows_targets }}"
    assert not any("continue-on-error" in item for item in steps)
    order = [
        "Prepare package version",
        "Import Apple signing identity",
        "Build verified private Runtime",
        "Verify prepared Cua Driver provenance",
        "Build self-contained installer",
        "Sign macOS app",
        "Smoke-test macOS app launch",
        "Create headless-safe DMG",
        "Sign and notarize macOS DMG",
        "Record artifact hashes",
        "Sign and verify final updater artifacts",
    ]
    assert [steps.index(step(name)) for name in order] == sorted(steps.index(step(name)) for name in order)
    # Every macOS build but the unsigned cache warm-up imports: a tag build fails
    # there without the complete set, and a build carrying a tag is never a warm-up.
    warmup = build["env"]["DESKTOP_CACHE_WARMUP"]
    assert warmup.startswith("${{ !inputs.release_tag && github.ref == 'refs/heads/master' &&")
    assert "github.event_name == 'workflow_dispatch' && inputs.warmup" in warmup
    identity = step("Import Apple signing identity")
    assert identity["if"] == "runner.os == 'macOS' && env.DESKTOP_CACHE_WARMUP != 'true'"
    # Only reruns of the same tag could read a cache a release build saved.
    caches = [item for item in steps if str(item.get("uses", "")).startswith("actions/cache")]
    assert {item["uses"].split("@")[0] for item in caches} == {"actions/cache/restore", "actions/cache/save"}
    for item in caches:
        if item["uses"].startswith("actions/cache/save@"):
            assert "!inputs.release_tag" in item["if"], item["name"]
    assert identity["env"]["RELEASE_TAG"] == "${{ inputs.release_tag || (github.ref_type == 'tag' && github.ref_name) || '' }}"
    assert "import-identity" in identity["run"]
    prepared_driver = step("Verify prepared Cua Driver provenance")
    assert prepared_driver["if"] == "runner.os == 'macOS'"
    assert "verify-driver-prepared" in prepared_driver["run"]
    assert steps.index(prepared_driver) + 1 == steps.index(step("Build self-contained installer"))
    signing = step("Sign macOS app")["run"]
    assert "macos_signing.py sign-app" in signing and "macos_signing.py notarize" in signing
    assert "release builds must be Developer ID signed" in signing
    # The manual no-credential branch keeps the ad-hoc, inside-out seal, and
    # with it the profile-free entitlements Tauri sealed the bundle with.
    assert signing.count("--preserve-metadata=identifier,entitlements,flags,runtime") == 2
    remainder = signing.split("release builds must be Developer ID signed", 1)[1]
    assert "\nfi\n" in remainder
    adhoc_branch = remainder.split("\nfi\n", 1)[0]
    assert "codesign --force --sign -" in adhoc_branch and "Signature=adhoc" in adhoc_branch
    assert "--entitlements" not in adhoc_branch and "provisionprofile" not in adhoc_branch
    assert "driver_packaged_cdhash" not in adhoc_branch
    # The profile entitlements reach a signature only through the Developer ID
    # signer; workflows name them only through the shared runner control.
    control_script = "scripts/check-restricted-entitlement-refusal.sh"
    for name in ("desktop-package.yml", "desktop-shell.yml"):
        assert "app-developer-id" not in (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
    script = (ROOT / "desktop" / control_script).read_text(encoding="utf-8")
    assert '--entitlements "$desktop/entitlements/app-developer-id.plist"' in script
    assert '[ "$status" -ne 137 ]' in script and "exit 1" in script
    # On a signed build the smoke test first proves this runner kills a program
    # claiming those entitlements without a profile, then launches the app.
    smoke = step("Smoke-test macOS app launch")["run"]
    control = smoke.split('if [ "${apple_signing:-absent}" = "enabled" ]; then', 1)[1].split("\nfi\n", 1)[0]
    assert control.strip() == f"sh {control_script}"
    assert smoke.index(control_script) < smoke.index('"$binary" >"$launch_log"')
    # Pull request CI runs the same control, with no credentials, on the
    # hosted image Apple silicon releases build on.
    shell = workflow("desktop-shell.yml")["jobs"]["shell"]
    assert "macos-26" in [entry["os"] for entry in shell["strategy"]["matrix"]["include"]]
    assert build["runs-on"].count('"aarch64-apple-darwin":"macos-26"') == 1
    pr_control = next(item for item in shell["steps"] if control_script in item.get("run", ""))
    # Nothing may soften it, such as continue-on-error.
    assert set(pr_control) == {"name", "if", "run"}
    assert pr_control["if"] == "runner.os == 'macOS'"
    assert pr_control["run"].strip() == f"sh {control_script}"
    assert "environment" not in shell and secret_references(shell) == set()
    assert "--deep --sign" not in signing
    assert "Contents/Helpers/cua-driver" in signing
    assert "Contents/MacOS/cua-driver" in signing
    dmg = step("Sign and notarize macOS DMG")
    assert dmg["if"] == "runner.os == 'macOS' && env.apple_signing == 'enabled'"
    for command in ("sign-dmg", "notarize", "verify-release"):
        assert f"macos_signing.py {command}" in dmg["run"]
    assert "NotSigned" in step("Verify unsigned Windows installer before Certum handoff")["run"]
    stage = step("Stage unsigned Windows installer for Certum")
    assert "startsWith(inputs.release_tag, 'gh-v')" in stage["if"]
    assert "startsWith(inputs.release_tag, 'v')" in stage["if"]
    record = step("Record artifact hashes")
    assert "!startsWith(inputs.release_tag, 'gh-v')" in record["if"]
    assert "!startsWith(inputs.release_tag, 'v')" in record["if"]
    updater = step("Sign and verify final updater artifacts")
    assert "!startsWith(inputs.release_tag, 'v')" in updater["if"]
    certum_verify = next(
        item
        for item in jobs["certum-windows-sign"]["steps"]
        if item.get("name") == "Verify publisher, code-signing EKU, timestamp, and tamper rejection"
    )
    assert "2.5.29.37" in certum_verify["run"]
    assert "1.3.6.1.5.5.7.3.3" in certum_verify["run"]
    assert "Oid.Value -eq '1.3.6.1.5.5.7.3.3'" not in certum_verify["run"]
    verifier = (ROOT / "scripts/verify-certum.ps1").read_text()
    assert "2.5.29.37" in verifier and "1.3.6.1.5.5.7.3.3" in verifier
    # The desktop upload stays on the repository's one maintained, full-SHA upload-artifact pin.
    upload_pins = {
        item["uses"]
        for path in (ROOT / ".github/workflows").glob("*.yml")
        for job in workflow(path.name)["jobs"].values()
        for item in job.get("steps", [])
        if str(item.get("uses", "")).startswith("actions/upload-artifact@")
    }
    mac_upload = next(
        item for item in steps
        if item.get("uses", "").startswith("actions/upload-artifact@")
        and item.get("if") == "runner.os == 'macOS' && env.DESKTOP_CACHE_WARMUP != 'true'"
    )
    assert re.fullmatch(r"actions/upload-artifact@[0-9a-f]{40}", mac_upload["uses"])
    assert upload_pins == {mac_upload["uses"]}
    assert mac_upload["if"] == "runner.os == 'macOS' && env.DESKTOP_CACHE_WARMUP != 'true'"
    assert steps[-1]["name"] == "Remove Apple signing material"
    assert steps[-1]["if"] == "always() && runner.os == 'macOS'"
    workflow_text = (ROOT / ".github/workflows/desktop-package.yml").read_text(encoding="utf-8")
    assert "computer-use-test-overrides" not in workflow_text
    assert "AVIBE_COMPUTER_USE_DRIVER_PATH" not in workflow_text
    assert "AVIBE_COMPUTER_USE_POLICY_PATH" not in workflow_text
    assert "AVIBE_COMPUTER_USE_SNAPSHOT_PATH" not in workflow_text


# Cargo subcommands that resolve the dependency graph, and so read Cargo.lock.
_RESOLVING_CARGO = re.compile(r"\bcargo\s+(?:build|check|clippy|test|run|bench|doc|metadata|tree|install)\b([^\n;&|]*)")
# `tauri build` runs `cargo build`; arguments after its own `--` go to cargo.
_TAURI_BUILD = re.compile(r"\btauri\s+--\s+build\b([^\n;&|]*)")


def test_every_workflow_cargo_step_refuses_a_stale_lock():
    """Without --locked, cargo rewrites a Cargo.lock that no longer matches the manifests and
    passes; the release's `cargo run --locked` then fails (rc14). Every workflow step that
    resolves the graph must refuse instead, so the stale lock fails the pull request."""
    seen = set()
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}
        for job in jobs.values():
            for item in job.get("steps", []):
                run = item.get("run", "")
                for match in _RESOLVING_CARGO.finditer(run):
                    seen.add(path.name)
                    assert "--locked" in match.group(1).split(" -- ")[0].split(), (path.name, match.group(0))
                for match in _TAURI_BUILD.finditer(run):
                    seen.add(path.name)
                    assert "--locked" in match.group(1).partition(" -- ")[2].split(), (path.name, match.group(0))
    assert {"desktop-shell.yml", "desktop-package.yml", "desktop-signpath-test.yml"} <= seen


def test_driver_workflows_parse_and_install_yaml_before_driver_validation():
    package = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    shell = workflow("desktop-shell.yml")["jobs"]["shell"]["steps"]
    for steps, consumer_name in (
        (package, "Prepare and verify pinned Windows Cua Driver as ordinary user"),
        (shell, "Validate private Runtime build inputs"),
    ):
        dependency = next(
            item
            for item in steps
            if item.get("name") == "Install pinned driver validation dependency"
        )
        consumer = next(item for item in steps if item.get("name") == consumer_name)
        assert steps.index(dependency) < steps.index(consumer)
        assert "PyYAML==6.0.3" in dependency["run"]
    windows_step = next(item for item in package if item.get("name") == "Prepare and verify pinned Windows Cua Driver as ordinary user")
    assert "--defer-windows-contract" in windows_step["run"]
    assert "-ProductionBinaryPath" in windows_step["run"]
    assert "-ProductionEvidencePath" in windows_step["run"]


def test_package_job_pins_python_before_any_host_python_runs():
    """A runner image's own `python` moves ahead of what the release's scripts and pinned wheels
    support (macos-26 moved to 3.15, where PyYAML 6.0.3 has no wheel). Every package step that
    runs Python must run on the pinned interpreter, so a tag build is never the first run of
    signing or packaging on a new one."""
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    pinned = [index for index, item in enumerate(steps) if "actions/setup-python@" in item.get("uses", "")]
    assert pinned, "the package job pins no Python"
    assert steps[pinned[0]]["with"]["python-version"] == "3.12"
    uses_python = [
        index for index, item in enumerate(steps)
        if re.search(r"(?<![\w./-])python3?(?![\w.-])", item.get("run", ""))
    ]
    assert uses_python, "no package step runs Python"
    assert pinned[0] < uses_python[0], steps[uses_python[0]].get("name")


@pytest.mark.parametrize(("value", "names"), [
    ("${{ secrets.tauri_signing_private_key }}", {"TAURI_SIGNING_PRIVATE_KEY"}),
    ("a ${{secrets.APPLE_API_KEY}} b ${{ Secrets.APPLE_API_ISSUER }}", {"APPLE_API_KEY", "APPLE_API_ISSUER"}),
    ("${{ secrets['APPLE_CERTIFICATE'] }}", {None}),
    ("${{ format('{{Hello {0}!}}', secrets.APPLE_CERTIFICATE) }}", {None}),
    ("${{ secrets.TAURI_SIGNING_PRIVATE_KEY }} ${{ toJSON(secrets) }}", {"TAURI_SIGNING_PRIVATE_KEY", None}),
    ("${{ secrets[matrix.name] }}", {None}),
    ("secrets.APPLE_CERTIFICATE != ''", {None}),
    ("echo ${{ inputs.secrets }}", {None}),
    ("echo ${{ inputs.release_tag }}", set()),
])
def test_secret_scanner_fails_closed_on_every_noncanonical_form(value, names):
    assert secret_references({"env": {"VALUE": value}}) == names


def _package_expression(source, context):
    """Evaluate only the tokens used by the package routing/step guards; never execute workflow text."""
    source = source.removeprefix("${{").removesuffix("}}")
    operators = {"!": "not", "!=": "!=", "==": "==", "&&": "and", "||": "or",
                 "(": "(", ")": ")", ",": ",", "startsWith": "starts_with"}
    tokens = []
    for token in re.findall(r"'[^']*'|[\w.]+|!=|==|&&|\|\||\S", source):
        if token in operators:
            tokens.append(operators[token])
        else:
            value = token[1:-1] if token.startswith("'") else context[token]
            tokens.append(repr(value.casefold() if isinstance(value, str) else value))
    return eval(" ".join(tokens), {"__builtins__": {}, "starts_with": str.startswith})


@pytest.mark.parametrize("runner", ["macOS", "Windows"])
@pytest.mark.parametrize("event,ref,tag,retry,updater,cache", [
    ("push", "refs/heads/master", "", False, False, True),
    ("schedule", "refs/heads/master", "", False, False, True),
    # Maintenance dispatches and operator retries after a keepalive warning use warmup=true.
    ("workflow_dispatch", "refs/heads/master", "", True, False, True),
    # Future conflicting inputs must not put a signing key on a warm-up runner.
    ("workflow_dispatch", "refs/heads/master", "", True, True, True),
    # Actions compares strings without case. This tests routing, NOT deployment
    # admission: desktop-cache's own deployment-branch policy lists only master.
    ("workflow_dispatch", "refs/heads/Master", "", True, False, True),
    ("workflow_dispatch", "refs/heads/master", "", False, False, False),
    ("workflow_dispatch", "refs/heads/master", "", False, True, False),
    ("workflow_dispatch", "refs/heads/master", TAG, True, True, False),
    ("push", "refs/tags/v3.2.11", "v3.2.11", False, True, False),
    ("workflow_dispatch", "refs/tags/v3.2.11", "", True, False, False),
    ("workflow_dispatch", "refs/tags/" + TAG, TAG, False, False, False),
    ("workflow_dispatch", "refs/heads/topic", "", True, False, False),
    ("pull_request", "refs/pull/123/merge", "", True, False, False),
])
def test_package_environment_and_reachable_signing_steps(event, ref, tag, retry, updater, cache, runner):
    package = workflow("desktop-package.yml")["jobs"]["package"]
    context = {"github.event_name": event, "github.ref": ref, "inputs.release_tag": tag,
               "inputs.warmup": retry, "inputs.updater_enabled": updater, "runner.os": runner}
    warmup = package["env"]["DESKTOP_CACHE_WARMUP"]
    assert package["environment"] == warmup.removesuffix(" }}") + " && 'desktop-cache' || 'desktop-updater' }}"
    assert _package_expression(package["environment"], context) == ("desktop-cache" if cache else "desktop-updater")
    assert _package_expression(warmup, context) is cache
    context["env.DESKTOP_CACHE_WARMUP"] = str(cache).lower()

    expected = [("Disable updater", set())] if cache or not updater else [
        ("Configure signed updater", {"TAURI_SIGNING_PRIVATE_KEY"})]
    if not cache and runner == "macOS":
        expected.append(("Import Apple signing identity", APPLE_SECRETS))
    if not cache and updater and not (runner == "Windows" and tag.startswith(("gh-v", "v"))):
        expected.append(("Sign and verify final updater artifacts", {"TAURI_SIGNING_PRIVATE_KEY", "TAURI_SIGNING_PRIVATE_KEY_PASSWORD"}))
    reached = []
    for item in package["steps"]:
        names = secret_references(item)
        if names or "desktop_updater.py configure" in item.get("run", ""):
            if _package_expression(item.get("if", "true"), {**context, "true": True}):
                reached.append((item.get("name"), names))
    assert reached == expected


APPLE_SECRETS = {
    "APPLE_CERTIFICATE", "APPLE_CERTIFICATE_PASSWORD", "APPLE_SIGNING_IDENTITY", "APPLE_TEAM_ID",
    "APPLE_API_KEY", "APPLE_API_ISSUER", "APPLE_API_PRIVATE_KEY", "APPLE_PROVISIONING_PROFILE",
}


def test_apple_secrets_reach_only_the_identity_import_and_never_tauri():
    package = workflow("desktop-package.yml")
    assert package["on" if "on" in package else True]["workflow_call"]["inputs"]["release_tag"]["required"] is True
    assert secret_references({key: value for key, value in package.items() if key != "jobs"}) == set()
    updater = {"TAURI_SIGNING_PRIVATE_KEY", "TAURI_SIGNING_PRIVATE_KEY_PASSWORD"}
    by_step = {}
    for job in package["jobs"].values():
        assert secret_references({key: value for key, value in job.items() if key != "steps"}) == set()
        for item in job["steps"]:
            names = secret_references(item)
            assert None not in names, item.get("name")
            if names:
                by_step[item["name"]] = names
    assert by_step.pop("Import Apple signing identity") == APPLE_SECRETS
    assert set().union(*by_step.values()) == updater
    # Exported names stay outside what tauri-bundler reads, so the bundler can
    # never sign or notarize with an identity on its own.
    import_run = step("Import Apple signing identity")["run"]
    assert "--env-file \"$GITHUB_ENV\"" in import_run
    installer = step("Build self-contained installer")
    assert not any(key.startswith("APPLE_") for key in installer.get("env", {}))


def test_signpath_test_signing_is_a_dispatch_only_isolated_lane():
    sys.path.insert(0, str(ROOT / "desktop" / "scripts"))
    import signpath_test_signing as verifier

    package = workflow("desktop-package.yml")
    package_triggers = package.get("on", package.get(True))
    assert "signpath_test" not in package_triggers["workflow_dispatch"]["inputs"]
    assert "signpath_test" not in package_triggers["workflow_call"]["inputs"]
    assert set(package["jobs"]) == {"build-workbench", "package", "unsigned-acceptance"}
    assert "signpath" not in package["jobs"]["package"]["if"]

    test_workflow = workflow("desktop-signpath-test.yml")
    triggers = test_workflow.get("on", test_workflow.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    test_input = triggers["workflow_dispatch"]["inputs"]["signpath_test"]
    assert (test_input["type"], test_input["default"], test_input.get("required", False)) == ("boolean", False, False)
    assert secret_references({key: value for key, value in test_workflow.items() if key != "jobs"}) == set()
    lane = test_workflow["jobs"]
    assert set(lane) == {"signpath-test-build", "signpath-test-sign", "signpath-test-verify"}
    for name, job in lane.items():
        assert job["if"] == "inputs.signpath_test == true", name
        assert job["runs-on"] in {"windows-latest", "ubuntu-latest"}, name
        assert "secrets" not in job and "uses" not in job, name
        assert job["permissions"] == ({"contents": "read", "actions": "read"} if name == "signpath-test-sign"
                                      else {"contents": "read"}), name
        if name != "signpath-test-sign":
            assert "environment" not in job, name
            assert secret_references(job) == set(), name

    # The token job binds only the test environment and never checks out or runs repository code.
    sign = lane["signpath-test-sign"]
    assert sign["environment"] == "signpath-test"
    assert secret_references(sign) == {"SIGNPATH_TEST_API_TOKEN"}
    assert secret_references({key: value for key, value in sign.items() if key != "steps"}) == set()
    submit, upload = sign["steps"]
    assert all("run" not in item for item in sign["steps"])
    assert submit["uses"] == (
        "signpath/github-action-submit-signing-request@f6fab66967157cd0cb21458b70a4dcf0d0c273eb"
    )
    assert submit["with"] == {
        "api-token": "${{ secrets.SIGNPATH_TEST_API_TOKEN }}",
        "organization-id": "cd712383-10e4-47d1-8267-d395bd8104b1",
        "project-slug": "avibe",
        "signing-policy-slug": "test-signing",
        "artifact-configuration-slug": "windows-installer-test",
        "github-artifact-id": "${{ needs.signpath-test-build.outputs.artifact-id }}",
        "wait-for-completion": True,
        "output-artifact-directory": "signpath-test/signed",
    }
    assert upload["uses"].startswith("actions/upload-artifact@")

    # SignPath's artifact configuration signs exactly this ZIP-root file, and the
    # verifier requires the same name on both sides.
    build = lane["signpath-test-build"]["steps"]
    unsigned = next(item for item in build if item.get("id") == "unsigned")
    assert unsigned["with"]["path"] == f"signpath-test/unsigned/{verifier.INSTALLER}"
    assert verifier.INSTALLER == "Avibe-test-setup.exe"
    assert f"-Destination signpath-test/unsigned/{verifier.INSTALLER}" in next(
        item for item in build if item.get("name") == "Stage unsigned installer for SignPath")["run"]
    assert "NotSigned" in next(
        item for item in build if item.get("name") == "Stage unsigned installer for SignPath")["run"]
    names = {item["with"]["name"]: item["with"]["retention-days"]
             for job in lane.values() for item in job["steps"]
             if str(item.get("uses", "")).startswith("actions/upload-artifact@")}
    assert names == {"avibe-signpath-test-unsigned": 3, "avibe-signpath-test-signed": 3,
                     "avibe-signpath-test-report": 14}
    verify = next(item for item in lane["signpath-test-verify"]["steps"]
                  if item.get("name") == "Verify test signature independently")
    assert "desktop/scripts/signpath_test_signing.py verify" in verify["run"]
    assert verifier.CERTIFICATE_SHA256 == "38f8d097ed29ecd73394e347a401c0d099379e89e1c47a3843f442041829bc0a"


@pytest.mark.parametrize("state", ["draft-partial", "published-identical", "published-legacy",
                                  "changed-desktop", "upload-corrupt", "missing-local"])
def test_real_publication_shell_checks_assets_before_finalize(tmp_path, state):
    tag = "v3.1.2" if state == "upload-corrupt" else TAG
    directory = assemble_assets(tmp_path, tag=tag)
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in ("vibe-show-runtime-node-darwin-arm64.tgz", "show-runtime-manifest.json",
                 "avibe_os-3.1.2rc1.whl", "avibe_os-3.1.2rc1.tar.gz"):
        (dist / name).write_bytes(name.encode())
    remote = tmp_path / "remote"
    remote.mkdir()
    desktop_paths = sorted(directory.iterdir())
    if state in {"published-identical", "changed-desktop", "changed-package"}:
        for path in [*desktop_paths, *dist.iterdir()]:
            shutil.copyfile(path, remote / path.name)
    elif state == "draft-partial":
        shutil.copyfile(desktop_paths[0], remote / desktop_paths[0].name)
    elif state == "published-legacy":
        for path in dist.iterdir():
            shutil.copyfile(path, remote / path.name)
    if state == "changed-desktop":
        (remote / desktop_paths[0].name).write_bytes(b"different published bytes")
    for path in dist.iterdir():
        if not (remote / path.name).exists():
            shutil.copyfile(path, remote / path.name)
    if state == "missing-local":
        desktop_paths[0].unlink()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("desktop_release.py", "release_package_version.py", "github_release.py"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    source_dir = tmp_path / "desktop/cua-driver"
    source_dir.mkdir(parents=True)
    shutil.copyfile(
        ROOT / "desktop/cua-driver/sources.json",
        source_dir / "sources.json",
    )
    (tmp_path / "release.md").write_text("# TEST release\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "python").symlink_to(sys.executable)
    gh = binaries / "gh"
    gh.write_text(f"#!{sys.executable}\n" + '''
import json, pathlib, shutil, sys
args = sys.argv[1:]
root = pathlib.Path.cwd()
remote = root / 'remote'
with (root / 'events.jsonl').open('a') as stream:
    stream.write(json.dumps(args) + '\\n')
state_path = root / 'state.json'
state = json.loads(state_path.read_text()) if state_path.exists() else None
if args[0] == 'api':
    if '--jq' in args:
        print('v1.0.0')
    elif '--paginate' in args:
        print(json.dumps([[state]] if state else [[]]))
    elif state:
        print(json.dumps(state))
    else:
        print('HTTP 404', file=sys.stderr)
        sys.exit(1)
elif args[1] == 'create':
    state = dict(tag_name=args[2], draft=True, prerelease=False, body='', html_url='https://example.invalid/release')
elif args[1] == 'edit':
    if '--notes-file' in args:
        state['body'] = pathlib.Path(args[args.index('--notes-file') + 1]).read_text()
    if '--draft=false' in args:
        state['draft'] = False
        state['prerelease'] = '--prerelease' in args
elif args[1] == 'view':
    names = sorted(path.name for path in remote.iterdir())
    print('\\n'.join(names) if '--jq' in args else json.dumps({'assets': [{'name': n} for n in names]}))
elif args[1] == 'download':
    name = args[args.index('--pattern') + 1]
    shutil.copyfile(remote / name, pathlib.Path(args[args.index('--dir') + 1]) / name)
elif args[1] == 'upload':
    assert '--clobber' not in args
    for item in args[args.index('--repo') + 2:]:
        path = pathlib.Path(item)
        assert not (remote / path.name).exists()
        shutil.copyfile(path, remote / path.name)
        if (root / 'corrupt').exists() and path.suffix == '.dmg':
            data = (remote / path.name).read_bytes()
            (remote / path.name).write_bytes(bytes([data[0] ^ 1]) + data[1:])  # same name and size, wrong digest
else:
    raise AssertionError(args)
if state:
    state_path.write_text(json.dumps(state))
''')
    gh.chmod(0o755)
    if state != "new":
        (tmp_path / "state.json").write_text(json.dumps({
            "tag_name": tag, "draft": not state.startswith("published") and tag == TAG, "prerelease": tag == TAG,
            "body": "prior notes", "html_url": "https://example.invalid/release",
        }))
    if state == "upload-corrupt":
        (tmp_path / "corrupt").touch()
    command = step("Attach verified desktop assets to the same release", "stage-desktop", "desktop-release.yml")["run"]
    command = command.replace("${{ inputs.tag }}", TAG)
    command = command.replace("${{ needs.resolve-desktop-release.outputs.source_sha }}", SOURCE)
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", command], cwd=tmp_path,
                            env={**os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
                                 "SOURCE_SHA": SOURCE, "RELEASE_TAG": tag,
                                 "GITHUB_REPOSITORY": "avibe-bot/avibe",
                                 "UPDATER_ENABLED": "false"},
                            capture_output=True, text=True, timeout=30)
    success = state in {"draft-partial", "published-identical", "published-legacy"}
    assert (result.returncode == 0) == success, result.stdout + result.stderr
    events_path = tmp_path / "events.jsonl"
    events = [json.loads(line) for line in events_path.read_text().splitlines()] if events_path.exists() else []
    finalizations = [args for args in events if "--draft=false" in args]
    assert not finalizations
    if success:
        assert {path.name for path in remote.iterdir()} == {path.name for path in [*directory.iterdir(), *dist.iterdir()]}
        if state == "published-identical":
            assert not any(args[:2] == ["release", "upload"] for args in events)
    elif state == "upload-corrupt":
        assert "Uploaded desktop asset differs" in result.stderr
        assert any(args[:2] == ["release", "upload"] for args in events)
    else:
        assert not any(args[:2] == ["release", "upload"] for args in events)


def test_workflow_shell_syntax():
    for file in ("desktop-package.yml", "release_ai.yml"):
        for job in workflow(file)["jobs"].values():
            for item in job.get("steps", []):
                if "run" not in item or item.get("shell") == "pwsh":
                    continue
                command = re.sub(r"\$\{\{.*?\}\}", "fixture", item["run"])
                result = subprocess.run(["bash", "-n"], input=command, text=True, capture_output=True)
                assert result.returncode == 0, (file, item.get("name"), result.stderr)


@pytest.mark.parametrize("previous", ["v3.0.5", "gh-v3.0.6rc1"])
def test_release_notes_start_at_the_previous_release_not_a_runtime_tag(tmp_path, previous):
    def commit(*tags):
        git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "fixture")
        for tag in tags:
            git(tmp_path, "tag", tag)

    git(tmp_path, "init", "-q")
    commit(previous)
    # Runtime asset tags and retired prerelease schemes are not release tags.
    commit("git-runtime-v2.55.0-1", "staging-20260319-24b5356")
    commit("model-hub-engine-v7.2.149-1", "pre-v3.0.6-rc1")
    commit("gh-v3.0.6rc2")
    command = step("Compute previous tag", job="release", file="release_ai.yml")["run"]
    output = tmp_path / "github_output"
    result = subprocess.run(["bash", "-e", "-c", command], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, "GITHUB_OUTPUT": str(output), "TAG": "gh-v3.0.6rc2"}, timeout=10)
    assert result.returncode == 0, result.stderr
    assert output.read_text().splitlines() == [f"prev={previous}"]


def test_shared_workbench_ui_job_boundary_and_wiring():
    """Shared UI builds once on Linux with read-only permissions and exact-ID SHA-256 verification."""
    document = workflow("desktop-package.yml")
    jobs = document["jobs"]
    ui_job = jobs["build-workbench"]
    pkg_job = jobs["package"]

    assert ui_job["runs-on"] == "ubuntu-latest"
    assert ui_job["permissions"] == {"contents": "read"}
    assert "environment" not in ui_job
    assert secret_references(ui_job) == set()
    assert ui_job["if"] == pkg_job["if"] == "${{ !startsWith(github.ref, 'refs/heads/acceptance/') }}"
    assert ui_job["outputs"] == {
        "artifact_id": "${{ steps.upload_ui.outputs.artifact-id }}",
        "archive_name": "${{ steps.pack_ui.outputs.archive_name }}",
        "bundle_sha256": "${{ steps.pack_ui.outputs.bundle_sha256 }}",
        "manifest_sha256": "${{ steps.pack_ui.outputs.manifest_sha256 }}",
        "source_sha": "${{ steps.pack_ui.outputs.source_sha }}",
    }

    ui_steps = ui_job["steps"]
    assert ui_steps[0]["uses"].startswith("actions/checkout@")
    assert ui_steps[0]["with"]["ref"] == "${{ inputs.source_sha || github.sha }}"
    assert ui_steps[0]["with"]["persist-credentials"] is False
    assert ui_steps[1]["uses"].startswith("actions/setup-python@")
    assert ui_steps[1]["with"]["python-version"] == "3.12"
    ui_node = next(item for item in ui_steps if str(item.get("uses", "")).startswith("actions/setup-node@"))
    assert ui_node["with"]["node-version"] == "22.23.4"
    assert set(ui_node["with"]["cache-dependency-path"].split()) == {
        "ui/package-lock.json",
        "desktop/package-lock.json",
    }
    upload = next(item for item in ui_steps if item.get("id") == "upload_ui")
    assert re.fullmatch(r"actions/upload-artifact@[0-9a-f]{40}", upload["uses"])
    assert "name" not in upload["with"]
    assert upload["with"]["path"] == "${{ runner.temp }}/desktop-ui-bundle/${{ steps.pack_ui.outputs.archive_name }}"
    assert upload["with"]["archive"] is False
    assert upload["with"]["retention-days"] == 1
    assert upload["with"]["if-no-files-found"] == "error"
    assert not any("continue-on-error" in item for item in ui_steps)

    # Package targets wait on build-workbench, download by exact artifact ID, verify before Runtime/Tauri,
    # and never rebuild ui/ or run Tauri's beforeBuildCommand.
    assert pkg_job["needs"] == ["build-workbench"]
    pkg_steps = pkg_job["steps"]
    pkg_node = next(item for item in pkg_steps if str(item.get("uses", "")).startswith("actions/setup-node@"))
    assert pkg_node["with"]["cache-dependency-path"] == "desktop/package-lock.json"
    download = step("Download shared UI bundle")
    assert re.fullmatch(r"actions/download-artifact@[0-9a-f]{40}", download["uses"])
    assert download["with"] == {
        "artifact-ids": "${{ needs.build-workbench.outputs.artifact_id || 'missing-id' }}",
        "path": "${{ runner.temp }}/desktop-ui-bundle",
        "skip-decompress": True,
        "digest-mismatch": "error",
    }
    unpack = step("Verify and unpack shared UI bundle")
    install_cli = step("Install locked Tauri CLI")
    assert install_cli["working-directory"] == "desktop"
    assert install_cli["run"] == "npm ci --ignore-scripts"
    assert not any(item.get("name") in {"Build Workbench", "Build bootstrap UI"} for item in pkg_steps)
    assert (
        pkg_steps.index(download)
        < pkg_steps.index(unpack)
        < pkg_steps.index(install_cli)
        < pkg_steps.index(step("Build verified private Runtime"))
    )
    for tauri_step_name in ("Build self-contained installer", "Compile Windows shell without NSIS"):
        run_text = step(tauri_step_name)["run"]
        assert "--config tauri.release.conf.json" in run_text
        assert '--config "${{ runner.temp }}/tauri-prebuilt-ui.conf.json"' in run_text


@pytest.mark.parametrize(
    "mutation",
    [
        None,
        "published-wheel",
        "archive-digest",
        "manifest-digest",
        "source-sha",
        "symlink-member",
        "path-traversal",
        "unexpected-path",
        "case-collision",
        "file-content",
        "extra-unlisted",
        "missing-listed",
        "duplicate-incoming",
        "wrong-archive-name",
        "producer-symlink",
    ],
)
def test_shared_ui_bundle_pack_and_unpack_round_trip_and_rejects_tampering(tmp_path, mutation):
    """Execute the real workflow pack/unpack scripts and prove fail-closed rejection on tampering."""
    import gzip
    import io
    import tarfile

    pack_script = step("Pack and seal shared UI bundle", job="build-workbench")["run"]
    unpack_script = step("Verify and unpack shared UI bundle", job="package")["run"]

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-qm", "ui fixture")
    head_sha = git(repo, "rev-parse", "HEAD")

    (repo / "ui/dist/assets").mkdir(parents=True)
    (repo / "ui/dist/index.html").write_text("<html>workbench</html>\n", encoding="utf-8")
    (repo / "ui/dist/assets/app.js").write_text("console.log('ok');\n", encoding="utf-8")
    (repo / "ui/dist/assets/app.js.br").write_bytes(b"\x01\x02\x03brotli")
    (repo / "desktop/account").mkdir(parents=True)
    (repo / "desktop/account/index.html").write_text("<html>src</html>\n", encoding="utf-8")
    (repo / "desktop/dist/account").mkdir(parents=True)
    (repo / "desktop/dist/index.html").write_text("<html>bootstrap</html>\n", encoding="utf-8")
    (repo / "desktop/dist/account/index.html").write_text("<html>account</html>\n", encoding="utf-8")

    if mutation == "producer-symlink":
        (repo / "ui/dist/evil-link").symlink_to(repo / "ui/dist/index.html")

    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "python").symlink_to(sys.executable)
    base_env = {**os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}"}

    if mutation == "published-wheel":
        shutil.rmtree(repo / "ui/dist")
        base_env["WHEEL_SHA256"] = "a" * 64

    pack_temp = tmp_path / "pack-temp"
    pack_temp.mkdir()
    pack_out = tmp_path / "pack-output"
    pack_result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", pack_script],
        cwd=repo,
        env={
            **base_env,
            "RUNNER_TEMP": str(pack_temp),
            "GITHUB_OUTPUT": str(pack_out),
            "INPUT_SOURCE_SHA": head_sha,
            "TARGETS_INPUT": '["aarch64-apple-darwin"]',
            "RUN_ATTEMPT": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    if mutation == "producer-symlink":
        assert pack_result.returncode != 0
        assert "non-regular" in pack_result.stderr or "symlink" in pack_result.stderr
        return

    assert pack_result.returncode == 0, pack_result.stderr
    outputs = dict(line.split("=", 1) for line in pack_out.read_text(encoding="utf-8").splitlines())
    assert outputs["source_sha"] == head_sha
    assert re.fullmatch(r"[0-9a-f]{64}", outputs["bundle_sha256"])
    assert re.fullmatch(r"[0-9a-f]{64}", outputs["manifest_sha256"])
    assert re.fullmatch(r"desktop-workbench-ui-[0-9a-f]{12}-[0-9a-f]{8}\.tar\.gz", outputs["archive_name"])

    # Distinct archive basenames prevent 409 collisions across parallel macOS/Windows workflow calls.
    pack_out_2 = tmp_path / "pack-output-2"
    pack_result_2 = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", pack_script],
        cwd=repo,
        env={
            **base_env,
            "RUNNER_TEMP": str(pack_temp),
            "GITHUB_OUTPUT": str(pack_out_2),
            "INPUT_SOURCE_SHA": head_sha,
            "TARGETS_INPUT": '["x86_64-pc-windows-msvc"]',
            "RUN_ATTEMPT": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert pack_result_2.returncode == 0, pack_result_2.stderr
    outputs_2 = dict(line.split("=", 1) for line in pack_out_2.read_text(encoding="utf-8").splitlines())
    assert outputs_2["archive_name"] != outputs["archive_name"]

    # Prepare clean consumer checkout with no dist/ directories.
    consumer = tmp_path / "consumer"
    shutil.copytree(repo, consumer)
    if mutation != "published-wheel":
        shutil.rmtree(consumer / "ui/dist")
    shutil.rmtree(consumer / "desktop/dist")

    unpack_temp = tmp_path / "unpack-temp"
    incoming = unpack_temp / "desktop-ui-bundle"
    incoming.mkdir(parents=True)
    archive = incoming / outputs["archive_name"]
    shutil.copyfile(pack_temp / "desktop-ui-bundle" / outputs["archive_name"], archive)

    expected_source_sha = outputs["source_sha"]
    expected_bundle_sha = outputs["bundle_sha256"]
    expected_manifest_sha = outputs["manifest_sha256"]

    def repack(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> tuple[str, str]:
        buf = io.BytesIO()
        with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=3, mtime=0) as gz_out:
            with tarfile.open(fileobj=gz_out, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for info, payload in entries:
                    if payload is None:
                        tar.addfile(info)
                    else:
                        info.size = len(payload)
                        tar.addfile(info, io.BytesIO(payload))
        raw = buf.getvalue()
        archive.write_bytes(raw)
        manifest_bytes = next(p for i, p in entries if i.name == "manifest.json")
        return hashlib.sha256(raw).hexdigest(), hashlib.sha256(manifest_bytes).hexdigest()

    def load_entries() -> list[tuple[tarfile.TarInfo, bytes]]:
        loaded = []
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                loaded.append((member, tar.extractfile(member).read()))
        return loaded

    if mutation == "archive-digest":
        data = bytearray(archive.read_bytes())
        data[-1] ^= 1
        archive.write_bytes(data)
    elif mutation == "manifest-digest":
        entries = load_entries()
        manifest = json.loads(entries[0][1])
        manifest["source_sha"] = "0" * 40
        entries[0] = (entries[0][0], json.dumps(manifest).encode("utf-8"))
        expected_bundle_sha, _ = repack(entries)
    elif mutation == "source-sha":
        git(consumer, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "different head")
    elif mutation == "symlink-member":
        entries = load_entries()
        sym = tarfile.TarInfo(name="ui/dist/link.js")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        entries.append((sym, None))
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "path-traversal":
        entries = load_entries()
        bad = tarfile.TarInfo(name="ui/dist/../../evil.txt")
        entries.append((bad, b"pwn"))
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "unexpected-path":
        entries = load_entries()
        bad = tarfile.TarInfo(name="scripts/evil.py")
        entries.append((bad, b"pwn"))
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "case-collision":
        entries = load_entries()
        manifest = json.loads(entries[0][1])
        extra_bytes = b"collide"
        manifest["files"]["ui/dist/INDEX.HTML"] = {
            "sha256": hashlib.sha256(extra_bytes).hexdigest(),
            "size": len(extra_bytes),
        }
        entries[0] = (entries[0][0], json.dumps(manifest, sort_keys=True).encode("utf-8"))
        entries.append((tarfile.TarInfo(name="ui/dist/INDEX.HTML"), extra_bytes))
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "file-content":
        entries = load_entries()
        idx = next(i for i, (info, _) in enumerate(entries) if info.name == "ui/dist/index.html")
        orig = entries[idx][1]
        entries[idx] = (entries[idx][0], b"X" + orig[1:])
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "extra-unlisted":
        entries = load_entries()
        entries.append((tarfile.TarInfo(name="ui/dist/extra.js"), b"surprise"))
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "missing-listed":
        entries = [item for item in load_entries() if item[0].name != "ui/dist/assets/app.js"]
        expected_bundle_sha, expected_manifest_sha = repack(entries)
    elif mutation == "duplicate-incoming":
        (incoming / "second.tar.gz").write_bytes(b"extra")
    elif mutation == "wrong-archive-name":
        archive.rename(incoming / "desktop-workbench-ui-000000000000-00000000.tar.gz")

    unpack_result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", unpack_script],
        cwd=consumer,
        env={
            **base_env,
            "RUNNER_TEMP": str(unpack_temp),
            "INPUT_SOURCE_SHA": "" if mutation == "source-sha" else head_sha,
            "EXPECTED_ARCHIVE_NAME": outputs["archive_name"],
            "EXPECTED_SOURCE_SHA": expected_source_sha,
            "EXPECTED_BUNDLE_SHA256": expected_bundle_sha,
            "EXPECTED_MANIFEST_SHA256": expected_manifest_sha,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    if mutation in (None, "published-wheel"):
        assert unpack_result.returncode == 0, unpack_result.stderr
        if mutation == "published-wheel":
            assert not (consumer / "ui/dist").exists()
        else:
            assert (consumer / "ui/dist/index.html").read_text(encoding="utf-8") == "<html>workbench</html>\n"
            assert (consumer / "ui/dist/assets/app.js.br").read_bytes() == b"\x01\x02\x03brotli"
        assert (consumer / "desktop/dist/index.html").read_text(encoding="utf-8") == "<html>bootstrap</html>\n"
        assert (consumer / "desktop/dist/account/index.html").read_text(encoding="utf-8") == "<html>account</html>\n"
        prebuilt = json.loads((unpack_temp / "tauri-prebuilt-ui.conf.json").read_text(encoding="utf-8"))
        assert prebuilt == {"build": {"beforeBuildCommand": None}}
    else:
        assert unpack_result.returncode != 0, f"Expected failure for {mutation}"
        assert not (consumer / "ui/dist").exists()
        assert not (consumer / "desktop/dist").exists()
        assert not (unpack_temp / "tauri-prebuilt-ui.conf.json").exists()
