"""The desktop build caches: one trusted writer, exact reads, and a read-only keep-alive.

A release restores what the master warm-up saved. These tests hold the three
properties that make that safe and worth having: only the warm-up writes, a
build uses an entry only on an exact key hit, and the keep-alive can refresh an
entry without being able to change one.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
MAC_TARGETS = ("aarch64-apple-darwin", "x86_64-apple-darwin")
RUST_PATHS = ("desktop/target/release/.fingerprint", "desktop/target/release/build", "desktop/target/release/deps")


def workflow(name):
    document = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
    document["on"] = document.pop(True) if True in document else document["on"]
    return document


def package_step(name):
    return next(item for item in workflow("desktop-package.yml")["jobs"]["package"]["steps"] if item.get("name") == name)


def keepalive_steps():
    return workflow("desktop-cache-keepalive.yml")["jobs"]["touch"]["steps"]


def keepalive_step(name):
    return next(item for item in keepalive_steps() if item.get("name") == name)


def paths(item):
    return item["with"]["path"].split()


def run_step(script, tmp_path, *, gh, env):
    """Run a workflow step's shell text against a recorded `gh`, as the runner's bash would."""
    binaries = tmp_path / "bin"
    binaries.mkdir(exist_ok=True)
    calls = tmp_path / "gh-calls.jsonl"
    (binaries / "gh").write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        f"open({str(calls)!r}, 'a').write(json.dumps(args) + '\\n')\n"
        "answers = json.loads(os.environ['GH_ANSWERS'])\n"
        "sys.stdout.write(answers.get(args[args.index('--json') + 1], {}).get(args[args.index('--key') + 1], ''))\n",
        encoding="utf-8",
    )
    (binaries / "gh").chmod(0o755)
    (binaries / "sleep").write_text("#!/bin/sh\n", encoding="utf-8")
    (binaries / "sleep").chmod(0o755)
    output, summary = tmp_path / "output", tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-e", "-c", script], capture_output=True, text=True, timeout=30,
        env={"PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}", "GITHUB_REPOSITORY": "avibe-bot/avibe",
             "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary), "GH_ANSWERS": json.dumps(gh), **env},
    )
    assert result.returncode == 0, result.stderr
    recorded = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    return result.stdout, (output.read_text() if output.exists() else ""), (summary.read_text() if summary.exists() else ""), recorded


def test_only_the_master_warmup_saves_and_every_build_restores_an_exact_key():
    """A release must never write a cache and never build on an entry for other inputs.

    A save step that a tagged or manual run can reach lets signed-build output
    into the entries later releases read; a prefix fallback lets a release
    compile against another lockfile's output.
    """
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    caches = [item for item in steps if str(item.get("uses", "")).startswith("actions/cache")]
    saves = [item for item in caches if item["uses"].startswith("actions/cache/save@")]
    restores = [item for item in caches if item["uses"].startswith("actions/cache/restore@")]
    assert {item["name"] for item in saves} == {
        "Save prepared Cua Driver",
        "Save prepared Windows Cua Driver",
        "Save Windows Cua Driver security-test Rust cache",
        "Save Rust build cache",
    }
    for item in saves:
        assert "!inputs.release_tag" in item["if"] and "env.DESKTOP_CACHE_WARMUP == 'true'" in item["if"]
    assert all("restore-keys" not in item["with"] for item in restores)
    # The warm-up is a master push or the default-branch schedule, so its entries are master's.
    triggers = workflow("desktop-package.yml")["on"]
    assert triggers["push"]["branches"] == ["master"] and "tags" not in triggers["push"]
    warmup = workflow("desktop-package.yml")["jobs"]["package"]["env"]["DESKTOP_CACHE_WARMUP"]
    assert warmup == ("${{ !inputs.release_tag && github.ref == 'refs/heads/master' && "
                         "((github.event_name == 'push' || github.event_name == 'schedule') || "
                         "(github.event_name == 'workflow_dispatch' && inputs.warmup)) }}")
    # Restore and save name the same paths, or the saved entry is not the one a build looks up.
    for restore, save in (
        ("Restore Rust build cache", "Save Rust build cache"),
        ("Restore prepared Cua Driver", "Save prepared Cua Driver"),
        ("Restore prepared Windows Cua Driver", "Save prepared Windows Cua Driver"),
        (
            "Restore Windows Cua Driver security-test Rust cache",
            "Save Windows Cua Driver security-test Rust cache",
        ),
    ):
        assert paths(package_step(restore)) == paths(package_step(save))
        assert package_step(save)["with"]["key"] == f"${{{{ steps.{package_step(restore)['id']}.outputs.cache-primary-key }}}}"
    # The Windows prepared driver is saved only after ordinary-user verification and snapshot checks pass.
    win_restore = package_step("Restore prepared Windows Cua Driver")
    win_prepare = package_step("Prepare and verify pinned Windows Cua Driver as ordinary user")
    win_save = package_step("Save prepared Windows Cua Driver")
    assert steps.index(win_restore) < steps.index(win_prepare) < steps.index(win_save)
    assert win_restore["uses"] == package_step("Restore prepared Cua Driver")["uses"]
    assert win_save["uses"] == package_step("Save prepared Cua Driver")["uses"]
    assert win_restore["if"] == "runner.os == 'Windows'"
    assert win_save["if"] == (
        "runner.os == 'Windows' && !inputs.release_tag && env.DESKTOP_CACHE_WARMUP == 'true' "
        "&& steps.windows-cua-driver-cache.outputs.cache-hit != 'true'"
    )
    assert win_restore["with"]["key"] == (
        "cua-driver-${{ matrix.target }}-${{ steps.toolchain.outputs.windows }}-"
        "${{ hashFiles('desktop/cua-driver/**', 'desktop/scripts/prepare-cua-driver.py') }}"
    )


def test_the_rust_cache_is_saved_without_first_party_output():
    """The key pins third-party sources only, so first-party output must not be in the entry.

    A workspace crate missing from the clean, or a clean that runs on fewer
    builds than the save, puts Avibe's own compiled code into release input.
    """
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    clean, save = package_step("Remove first-party build output before saving"), package_step("Save Rust build cache")
    assert steps.index(clean) + 1 == steps.index(save) and clean["if"] == save["if"]
    assert clean["working-directory"] == "desktop"
    manifest = (ROOT / "desktop/Cargo.toml").read_text(encoding="utf-8")
    members = re.search(r"^members = \[(.*)\]$", manifest, re.M).group(1).replace('"', "").split(", ")
    crates = [
        re.search(r'^name = "([^"]+)"$', (ROOT / "desktop" / member / "Cargo.toml").read_text(encoding="utf-8"), re.M).group(1)
        for member in members
    ]
    assert set(crates) == {"avibe-computer-use-windows", "avibe-runtime-host", "avibe-desktop", "avibe-system-proxy"}
    assert clean["run"] == "cargo clean --locked --release " + " ".join(f"-p {crate}" for crate in sorted(crates))


def test_the_signpath_test_lane_reads_the_entry_the_windows_warmup_saves():
    """It restores the package job's Windows entry, which is matched by key and path list together."""
    lane = workflow("desktop-signpath-test.yml")["jobs"]["signpath-test-build"]["steps"]
    restore = next(item for item in lane if item.get("name") == "Restore Rust build cache")
    assert restore["uses"].startswith("actions/cache/restore@")
    assert paths(restore) == paths(package_step("Save Rust build cache"))


def test_an_inexact_rust_cache_match_is_removed_before_anything_compiles(tmp_path):
    """The cache service can answer a key with an entry whose key only starts with it."""
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    restore, discard = package_step("Restore Rust build cache"), package_step("Discard an inexact Rust cache match")
    assert steps.index(discard) == steps.index(restore) + 1
    assert discard["if"] == ("steps.rust-cache.outputs.cache-hit != 'true' "
                             "&& steps.rust-cache.outputs.cache-matched-key != ''")
    assert set(RUST_PATHS) <= set(paths(restore))
    for path in RUST_PATHS:
        (tmp_path / path).mkdir(parents=True)
        (tmp_path / path / "stale").write_text("x")
    subprocess.run(["bash", "-e", "-c", discard["run"]], cwd=tmp_path, check=True, timeout=10)
    assert not any((tmp_path / path).exists() for path in RUST_PATHS)


def test_an_inexact_windows_driver_cache_match_is_removed_before_preparation(tmp_path):
    """Only an exact Windows driver cache hit may reach prepare-cua-driver.py."""
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    restore = package_step("Restore prepared Windows Cua Driver")
    discard = package_step("Discard an inexact Windows Cua Driver cache match")
    assert steps.index(discard) == steps.index(restore) + 1
    assert discard["if"] == (
        "runner.os == 'Windows' && steps.windows-cua-driver-cache.outputs.cache-hit != 'true' "
        "&& steps.windows-cua-driver-cache.outputs.cache-matched-key != ''"
    )
    assert discard["env"] == {"TARGET": "${{ matrix.target }}"}
    target = "x86_64-pc-windows-msvc"
    staged = [
        tmp_path / f"desktop/src-tauri/binaries/cua-driver-{target}.exe",
        tmp_path / f"desktop/src-tauri/binaries/cua-driver-{target}.exe.provenance.json",
    ]
    for path in staged:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stale")
    subprocess.run(
        ["bash", "-e", "-c", discard["run"]],
        cwd=tmp_path,
        env={**os.environ, "TARGET": target},
        check=True,
        timeout=10,
    )
    assert not any(path.exists() for path in staged)


def test_windows_toolchain_fingerprint_binds_rustc_and_runner_image(tmp_path):
    """A rustc or Windows runner image change must produce a distinct Windows cache key."""
    toolchain = package_step("Resolve build cache identity")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    rustc = binaries / "rustc"
    rustc.write_text(
        f"#!{sys.executable}\nimport os, sys\nsys.stdout.write(os.environ['FAKE_RUSTC'])\n",
        encoding="utf-8",
    )
    rustc.chmod(0o755)
    python_dir = str(Path(sys.executable).parent)

    def run_id(*, rustc_text: str, image_version: str | None) -> subprocess.CompletedProcess[str]:
        output = tmp_path / "output"
        output.unlink(missing_ok=True)
        env = {
            "PATH": f"{binaries}{os.pathsep}{python_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "RUNNER_OS": "Windows",
            "ImageOS": "win25",
            "FAKE_RUSTC": rustc_text,
        }
        if image_version is not None:
            env["ImageVersion"] = image_version
        return subprocess.run(
            ["bash", "-e", "-c", toolchain["run"]],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )

    first = run_id(rustc_text="rustc 1.88.0\n", image_version="20261129.326.1")
    assert first.returncode == 0, first.stderr
    first_out = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert re.fullmatch(r"[0-9a-f]{16}", first_out["windows"])
    assert re.fullmatch(r"[0-9a-f]{16}", first_out["rustc"])

    second = run_id(rustc_text="rustc 1.88.0\n", image_version="20261206.400.1")
    assert second.returncode == 0, second.stderr
    second_out = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert second_out["windows"] != first_out["windows"]

    third = run_id(rustc_text="rustc 1.89.0\n", image_version="20261129.326.1")
    assert third.returncode == 0, third.stderr
    third_out = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert third_out["windows"] != first_out["windows"]

    missing = run_id(rustc_text="rustc 1.88.0\n", image_version=None)
    assert missing.returncode != 0


@pytest.mark.parametrize(("tag", "runner_os", "rust", "mac_driver", "win_driver", "win_driver_test", "warned"), [
    ("gh-v3.2.6rc7", "macOS", "", "true", "", "", ["Rust build"]),
    ("v3.2.6", "macOS", "true", "false", "", "", ["prepared Cua Driver"]),
    ("v3.2.6", "macOS", "true", "true", "", "", []),
    ("gh-v3.2.6rc7", "Windows", "", "", "true", "true", ["Rust build"]),
    ("v3.2.6", "Windows", "true", "", "false", "true", ["prepared Cua Driver"]),
    ("v3.2.6", "Windows", "true", "", "true", "false", ["Cua Driver security-test Rust deps"]),
    ("v3.2.6", "Windows", "true", "", "true", "true", []),
    ("gh-v3.2.6rc7", "Windows", "", "", "", "", ["Rust build", "prepared Cua Driver", "Cua Driver security-test Rust deps"]),
    # The warm-up is the writer: its own miss is how an entry gets saved.
    ("", "macOS", "", "", "", "", []),
    ("", "Windows", "", "", "", "", []),
])
def test_a_release_cache_miss_is_a_warning_on_the_run(tmp_path, tag, runner_os, rust, mac_driver, win_driver, win_driver_test, warned):
    report = package_step("Report build cache state")
    target = "x86_64-pc-windows-msvc" if runner_os == "Windows" else "x86_64-apple-darwin"
    stdout, _, summary, _ = run_step(report["run"], tmp_path, gh={}, env={
        "RELEASE_TAG": tag, "TARGET": target, "RUNNER_OS": runner_os,
        "RUST_CACHE_HIT": rust, "MACOS_DRIVER_CACHE_HIT": mac_driver,
        "WINDOWS_DRIVER_CACHE_HIT": win_driver,
        "WINDOWS_DRIVER_TEST_CACHE_HIT": win_driver_test,
    })
    warnings = [line for line in stdout.splitlines() if line.startswith("::warning ")]
    assert len(warnings) == len(warned)
    for line, name in zip(warnings, warned):
        assert f"no {name} cache for {tag}" in line
    assert "| prepared Cua Driver |" in summary
    if runner_os == "Windows":
        assert "| Cua Driver security-test Rust deps |" in summary
    steps = workflow("desktop-package.yml")["jobs"]["package"]["steps"]
    assert steps.index(package_step("Restore prepared Cua Driver")) < steps.index(report)
    assert steps.index(package_step("Restore prepared Windows Cua Driver")) < steps.index(report)
    assert steps.index(package_step("Restore Windows Cua Driver security-test Rust cache")) < steps.index(report)
    assert report["env"]["RUST_CACHE_HIT"] == "${{ steps.rust-cache.outputs.cache-hit }}"
    assert report["env"]["MACOS_DRIVER_CACHE_HIT"] == "${{ steps.cua-driver-cache.outputs.cache-hit }}"
    assert report["env"]["WINDOWS_DRIVER_CACHE_HIT"] == "${{ steps.windows-cua-driver-cache.outputs.cache-hit }}"
    assert report["env"]["WINDOWS_DRIVER_TEST_CACHE_HIT"] == "${{ steps.windows-cua-driver-test-cache.outputs.cache-hit }}"


def test_keepalive_can_read_master_entries_and_change_nothing():
    """The keep-alive runs on every landing, so it must be unable to alter release input."""
    document = workflow("desktop-cache-keepalive.yml")
    assert set(document["on"]) == {"push", "schedule", "workflow_dispatch"}
    assert document["on"]["push"] == {"branches": ["master"]}
    assert document["on"]["schedule"] == [{"cron": "41 18 */5 * *"}]
    assert document["permissions"] == {"actions": "read"}
    assert document["concurrency"] == {"group": "desktop-cache-keepalive", "cancel-in-progress": False}
    assert set(document["jobs"]) == {"touch"}
    job = document["jobs"]["touch"]
    assert job["if"] == "github.ref == 'refs/heads/master'"
    assert job["runs-on"] == "ubuntu-latest" and "environment" not in job and "permissions" not in job
    text = (ROOT / ".github/workflows/desktop-cache-keepalive.yml").read_text(encoding="utf-8")
    assert "secrets." not in text and "uses: ./" not in text
    pin = package_step("Restore Rust build cache")["uses"]
    actions = [item for item in job["steps"] if "uses" in item]
    assert len(actions) == 4
    for item in actions:
        # No checkout and no save: the same pinned restore action, asked only whether the entry exists.
        assert item["uses"] == pin and item["with"]["lookup-only"] is True
        assert set(item["with"]) == {"lookup-only", "path", "key"}
        assert item["with"]["key"] == f"${{{{ steps.keys.outputs.{item['id']} }}}}"
        assert item["if"] == f"steps.keys.outputs.{item['id']} != ''"


@pytest.mark.parametrize("target", MAC_TARGETS)
def test_keepalive_looks_up_exactly_what_the_warmup_saves(target):
    """A cache entry is matched by key and by a hash of its path list; a different list finds nothing."""
    arch = target.split("-")[0]
    driver = keepalive_step(f"Look up the prepared Cua Driver ({target})")
    rust = keepalive_step(f"Look up the Rust build cache ({target})")
    assert (driver["id"], rust["id"]) == (f"driver_{arch}", f"rust_{arch}")
    saved_driver = package_step("Save prepared Cua Driver")["with"]["path"].replace("${{ matrix.target }}", target)
    assert paths(driver) == saved_driver.split()
    assert paths(rust) == paths(package_step("Save Rust build cache"))
    # The prefixes the keep-alive lists are the fixed heads of the keys the warm-up computes.
    find = keepalive_step("Find the newest master entry of each macOS cache")["run"]
    for name, restore, os_name in ((f"driver_{arch}", "Restore prepared Cua Driver", "macOS"),
                                   (f"rust_{arch}", "Restore Rust build cache", "macOS")):
        prefix = re.search(rf"find_entry {name} (\S+)\n", find).group(1)
        key = (package_step(restore)["with"]["key"]
               .replace("${{ runner.os }}", os_name).replace("${{ matrix.target }}", target))
        assert key.startswith(prefix + "${{") and target in prefix


VALID = "cua-driver-x86_64-apple-darwin-97fbebad46494f21-default-target-" + "ac0b" * 16


@pytest.mark.parametrize(("listed", "key", "seen", "refused"), [
    (f"{VALID}\t2026-11-11T06:06:07.81906Z\n", VALID, "2026-11-11T06:06:07.81906Z", False),
    ("", "", "", False),
    # Shell text, an output-file injection, and a key from another target's namespace.
    ("cua-driver-x86_64-apple-darwin-$(touch pwned)\t2026-11-11T06:06:07Z\n", "", "", True),
    ("cua-driver-x86_64-apple-darwin-a\\nrust_x86_64=evil\t2026-11-11T06:06:07Z\n", "", "", True),
    ("cua-driver-aarch64-apple-darwin-97fbebad46494f21\t2026-11-11T06:06:07Z\n", "", "", True),
    (f"{VALID}\t$(touch pwned)\n", "", "", True),
])
def test_keepalive_passes_on_only_a_plain_key_from_the_target_prefix(tmp_path, listed, key, seen, refused):
    """A cache key is data another run chose; it may reach an action input and nothing else."""
    find = keepalive_step("Find the newest master entry of each macOS cache")
    stdout, output, _, calls = run_step(
        find["run"], tmp_path, env={},
        gh={"key,lastAccessedAt": {"cua-driver-x86_64-apple-darwin-": listed}},
    )
    outputs = dict(line.split("=", 1) for line in output.splitlines())
    assert outputs == {
        "driver_aarch64": "", "driver_aarch64_seen": "", "driver_x86_64": key, "driver_x86_64_seen": seen,
        "rust_aarch64": "", "rust_aarch64_seen": "", "rust_x86_64": "", "rust_x86_64_seen": "",
    }
    assert ("::warning title=Desktop cache key refused::" in stdout) == refused
    assert not (tmp_path / "pwned").exists()
    assert [call[call.index("--key") + 1] for call in calls] == [
        "cua-driver-aarch64-apple-darwin-", "cua-driver-x86_64-apple-darwin-",
        "macOS-aarch64-apple-darwin-desktop-package-", "macOS-x86_64-apple-darwin-desktop-package-",
    ]
    for call in calls:
        # The newest entry of the default branch only: another ref's entry is never release input.
        assert call[:2] == ["cache", "list"] and call[call.index("--ref") + 1] == "refs/heads/master"
        assert call[call.index("--sort") + 1] == "created_at" and call[call.index("--order") + 1] == "desc"
        assert call[call.index("--limit") + 1] == "1"


def test_keepalive_reports_every_entry_a_release_could_not_rely_on(tmp_path):
    """Missing, unrestorable, and not-refreshed entries are each a warning before a release meets them."""
    report = keepalive_step("Report what a release would restore")
    kept, stale = VALID, VALID.replace("x86_64", "aarch64")
    entries = "\n".join([
        "prepared Cua Driver|aarch64-apple-darwin|" + stale + "|2026-11-11T06:06:07Z|true",
        "prepared Cua Driver|x86_64-apple-darwin|" + kept + "|2026-11-11T06:06:07Z|true",
        "Rust build|aarch64-apple-darwin|||",
        "Rust build|x86_64-apple-darwin|macOS-x86_64-apple-darwin-desktop-package-1|2026-11-11T06:06:07Z|",
    ]) + "\n"
    stdout, _, summary, _ = run_step(report["run"], tmp_path, env={"ENTRIES": entries}, gh={"lastAccessedAt": {
        kept: "2026-11-11T08:00:00Z", stale: "2026-11-11T06:06:07Z",
    }})
    warnings = [line.split("::")[1] for line in stdout.splitlines() if line.startswith("::warning ")]
    assert warnings == ["warning title=Desktop cache not refreshed", "warning title=Desktop cache missing",
                        "warning title=Desktop cache unreadable"]
    states = [row.split(" | ")[2] for row in summary.splitlines()[2:]]
    assert states == ["not-refreshed", "kept", "missing", "unreadable"]
    # Every lookup's result and the access time it started from reach the report.
    for line in report["env"]["ENTRIES"].splitlines():
        _, target, key, seen, hit = line.split("|")
        name = re.fullmatch(r"\$\{\{ steps\.keys\.outputs\.(\w+) \}\}", key).group(1)
        assert name.endswith(target.split("-")[0])
        assert seen == f"${{{{ steps.keys.outputs.{name}_seen }}}}"
        assert hit == f"${{{{ steps.{name}.outputs.cache-hit }}}}"
    assert len(report["env"]["ENTRIES"].splitlines()) == 4
    assert "Run the next desktop warm-up" in report["run"]


def test_warmup_maintenance_retries_failures_and_prunes_only_owned_namespaces():
    document = workflow("desktop-cache-maintenance.yml")
    triggers = document["on"]
    assert triggers["workflow_run"] == {
        "workflows": ["desktop-self-contained-package"],
        "types": ["completed"],
    }
    assert "workflow_dispatch" in triggers
    assert document["permissions"] == {"actions": "write", "contents": "read"}
    assert document["concurrency"] == {
        "group": "desktop-cache-maintenance", "cancel-in-progress": False,
    }
    retry = document["jobs"]["retry-master-warmup"]
    assert "conclusion == 'failure'" in retry["if"]
    assert "head_branch == 'master'" in retry["if"]
    assert "workflow_run.event == 'push'" in retry["if"]
    assert "workflow_run.event == 'schedule'" in retry["if"]
    retry_run = next(step for step in retry["steps"] if step.get("name") == "Retry the unsigned master warm-up")
    assert "workflow run desktop-package.yml" in retry_run["run"]
    assert "--field warmup=true" in retry_run["run"]
    prune_step = document["jobs"]["prune-desktop-caches"]["steps"][0]
    prune_run = prune_step["run"]
    for prefix in (
        "cua-driver-aarch64-apple-darwin-",
        "cua-driver-x86_64-apple-darwin-",
        "cua-driver-x86_64-pc-windows-msvc-",
        "cua-driver-test-target-x86_64-pc-windows-msvc-",
        "macOS-aarch64-apple-darwin-desktop-package-",
        "macOS-x86_64-apple-darwin-desktop-package-",
        "Windows-x86_64-pc-windows-msvc-desktop-package-",
    ):
        assert prefix in prune_run
    assert "Deleting superseded" in prune_run
    assert "desktop-cargo-" in prune_run
    assert "gh cache delete \"$id\"" in prune_run
    assert "--all" not in prune_run
    assert "RELEASE_CACHE_BUDGET" in prune_run
    assert "10000000000" in prune_run
    release_budget = int(prune_step["env"]["RELEASE_CACHE_BUDGET"])
    assert release_budget == 2_000_000_000
    assert release_budget < 10_000_000_000


def test_pr_shell_cache_is_restore_only_and_cannot_create_pr_entries():
    shell = workflow("desktop-shell.yml")
    cache = next(item for item in shell["jobs"]["shell"]["steps"] if "cache/restore@" in item.get("uses", ""))
    assert cache["uses"].startswith("actions/cache/restore@")
    assert "restore-keys" not in cache["with"]
    text = (ROOT / ".github/workflows/desktop-shell.yml").read_text(encoding="utf-8")
    assert "actions/cache@" not in text
    save = next(item for item in shell['jobs']['shell']['steps'] if 'cache/save@' in item.get('uses', ''))
    assert save['with']['path'] == cache['with']['path']
    assert cache['with']['key'] == '${{ steps.trusted.outputs.key }}'
    assert cache['if'] == (
        "steps.artifact-unpack.outputs.ready != 'true' && steps.trusted.outputs.key != '' && "
        "(github.event_name == 'pull_request' || (github.ref == 'refs/heads/master' && steps.trusted.outputs.fresh == 'true'))"
    )
    steps = shell['jobs']['shell']['steps']
    ids = {s['id']: s for s in steps if 'id' in s}
    assert ids['trusted']['if'] == (
        "matrix.os != 'xcode-27' && (github.event_name == 'push' || "
        "(github.event_name == 'pull_request' && steps.artifact-unpack.outputs.ready != 'true'))"
    )
    assert ids['reuse']['if'] == "steps.artifact-unpack.outputs.ready == 'true' || steps.cargo-read.outputs.cache-hit == 'true'"
    assert ids['cargo-size']['if'].startswith("github.event_name == 'push' && github.ref == 'refs/heads/master' &&")
    assert "matrix.os != 'xcode-27' && steps.trusted.outputs.fresh != 'true' && inputs.cache-maintained" in ids['cargo-size']['if']
    assert ids['cargo-size']['env']['CHECK_ACTIONS_CACHE'] == (
        "${{ matrix.os != 'xcode-27' && steps.trusted.outputs.fresh != 'true' && inputs.cache-maintained }}"
    )
    assert save['with']['key'] == '${{ steps.cargo-key.outputs.key }}-${{ github.run_id }}-${{ github.run_attempt }}'
    assert save['if'] == (
        "matrix.os != 'xcode-27' && github.event_name == 'push' && github.ref == 'refs/heads/master' && "
        "steps.cargo-size.outputs.fits == 'true'"
    )
    artifact_save = ids['cargo-artifact-save']
    assert artifact_save['if'] == "github.event_name == 'push' && github.ref == 'refs/heads/master' && steps.cargo-size.outputs.artifact_fits == 'true'"


def test_closed_pr_cleanup_rechecks_identity_and_state_before_deleting(monkeypatch):
    script = workflow('desktop-cache-maintenance.yml')['jobs']['prune-closed-pr-caches']['steps'][0]['run']
    # Only 2 remains closed with the same cache identity through both reads.
    def entry(i, ref):
        return {'id': i, 'ref': ref, 'key': 'node', 'version': 'v1'}

    rows = [entry(i, f'refs/pull/{i}/merge') for i in range(1, 5)]
    rows += [entry(5, 'refs/heads/master'), entry(6, 'refs/tags/v1'), entry(7, 'refs/pull/7/head')]
    rows += [entry(8, 'refs/pull/8/merge')]
    replies = {1: ['open'], 2: ['closed', 'closed'], 3: ['closed', 'open'], 4: ['closed'], 8: ['closed', 'closed']}
    deleted = []

    def read(cmd):
        if '--jq' in cmd:
            n = int(cmd[2].split('/')[-1])
            return json.dumps({'number': n, 'state': replies[n].pop(0)})
        if 'ref=' not in cmd[-1]:
            return json.dumps([{'actions_caches': rows}])
        from urllib.parse import parse_qs, urlsplit
        ref = parse_qs(urlsplit(cmd[-1]).query)['ref'][0]
        matches = [dict(row) for row in rows if row['ref'] == ref]
        if matches[0]['id'] == 4:
            matches[0]['version'] = 'changed'
        return json.dumps([{'actions_caches': matches}])

    monkeypatch.setenv('GITHUB_REPOSITORY', 'fixture/repo')
    monkeypatch.setattr(subprocess, 'check_output', read)
    def delete(cmd, capture_output):
        deleted.append(cmd)
        if cmd[-1].endswith('/2'):
            return subprocess.CompletedProcess(cmd, 1, b'HTTP/2.0 404 Not Found\r\n')
        return subprocess.CompletedProcess(cmd, 0, b'HTTP/2.0 204 No Content\r\n')

    monkeypatch.setattr(subprocess, 'run', delete)
    exec(script, {})
    assert deleted == [['gh', 'api', '--include', '--method', 'DELETE', f'repos/fixture/repo/actions/caches/{i}'] for i in (2, 8)]


@pytest.mark.parametrize('age_hours,fresh', [(1, 'true'), (25, 'false')])
def test_cache_lookup_selects_only_master_and_matching_generation(tmp_path, monkeypatch, age_hours, fresh):
    from datetime import datetime, timedelta, timezone
    from urllib.parse import parse_qs, urlsplit

    step = next(s for s in workflow('desktop-shell.yml')['jobs']['shell']['steps'] if s.get('id') == 'trusted')
    created = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
    output = tmp_path / 'outputs'
    monkeypatch.setenv('PREFIX', 'test-profile')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'example/repo')
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))

    def read_cache(cmd):
        assert cmd[:2] == ['gh', 'api']
        query = parse_qs(urlsplit(cmd[2]).query)
        assert query['ref'] == ['refs/heads/master'] and query['key'] == ['test-profile-']
        return json.dumps({'actions_caches': [
            {'ref': ref, 'key': key, 'created_at': created} for ref, key in [
                ('refs/pull/1/merge', 'test-profile-99-1'), ('refs/heads/master', 'test-profile-other-1'),
                ('refs/heads/master', 'test-profile-42-1'),
            ]
        ]})

    monkeypatch.setattr(subprocess, 'check_output', read_cache)
    exec(step['run'], {})
    assert output.read_text().splitlines() == ['key=test-profile-42-1', f'fresh={fresh}']


@pytest.mark.parametrize('mode', ['warm', 'missing debug directory', 'truncated'])
def test_debug_cache_install_is_staged_or_leaves_a_cold_build(tmp_path, monkeypatch, mode):
    import tarfile

    steps = workflow('desktop-shell.yml')['jobs']['shell']['steps']
    step = next(s for s in steps if s.get('id') == 'reuse')
    assert step['continue-on-error'] is True
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary'))
    data = tmp_path / 'dep'
    data.write_bytes(b'fixture')
    archive = tmp_path / 'desktop-debug-deps.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(data, arcname='other' if mode == 'missing debug directory' else 'debug/deps/libfixture.rlib')
    if mode == 'truncated':
        archive.write_bytes(archive.read_bytes()[:20])
    if mode == 'warm':
        exec(step['run'], {})
        assert (tmp_path / 'target/debug/deps/libfixture.rlib').read_bytes() == b'fixture'
    else:
        with pytest.raises((FileNotFoundError, tarfile.TarError, EOFError)):
            exec(step['run'], {})
        assert not (tmp_path / 'target/debug').exists()


def test_prune_desktop_caches_retains_configured_depth_per_prefix(tmp_path):
    """Retain newest 3 tiny Cua Driver caches, 2 Windows test caches, and 1 large Rust target cache."""
    prune_step = workflow("desktop-cache-maintenance.yml")["jobs"]["prune-desktop-caches"]["steps"][0]
    expected_retention = [
        ("cua-driver-aarch64-apple-darwin-", 5, 3, 11_000_000),
        ("cua-driver-x86_64-apple-darwin-", 5, 3, 12_000_000),
        ("cua-driver-x86_64-pc-windows-msvc-", 5, 3, 11_000_000),
        ("cua-driver-test-target-x86_64-pc-windows-msvc-", 4, 2, 275_000_000),
        ("macOS-aarch64-apple-darwin-desktop-package-", 3, 1, 365_000_000),
        ("macOS-x86_64-apple-darwin-desktop-package-", 3, 1, 370_000_000),
        ("Windows-x86_64-pc-windows-msvc-desktop-package-", 3, 1, 365_000_000),
    ]
    rows_by_prefix: dict[str, list[dict[str, object]]] = {}
    expected_deleted: list[str] = []
    next_id = 100
    for prefix, total_count, keep_count, size in expected_retention:
        entries = []
        for idx in range(total_count):
            cid = next_id
            next_id += 1
            entries.append({"id": cid, "key": f"{prefix}gen{idx}", "size": size, "ref": "refs/heads/master"})
            if idx >= keep_count:
                expected_deleted.append(str(cid))
        rows_by_prefix[prefix] = entries

    retired_id = next_id
    retired_row = {
        "id": retired_id,
        "key": "Linux-desktop-cargo-legacy-1",
        "size": 50_000_000,
        "ref": "refs/pull/42/merge",
    }
    expected_deleted.append(str(retired_id))

    all_rows = [row for entries in rows_by_prefix.values() for row in entries] + [retired_row]
    fixture_file = tmp_path / "fixture.json"
    fixture_file.write_text(
        json.dumps({"by_prefix": rows_by_prefix, "all": all_rows}),
        encoding="utf-8",
    )
    calls_file = tmp_path / "gh-calls.jsonl"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    gh = binaries / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"calls_path = Path({str(calls_file)!r})\n"
        "with calls_path.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(args) + '\\n')\n"
        f"data = json.loads(Path({str(fixture_file)!r}).read_text(encoding='utf-8'))\n"
        "if args[:2] == ['cache', 'list']:\n"
        "    prefix = args[args.index('--key') + 1]\n"
        "    for row in data['by_prefix'].get(prefix, []):\n"
        "        print(f\"{row['id']}\\t{row['key']}\\t{row['size']}\")\n"
        "elif args[:2] == ['cache', 'delete']:\n"
        "    cid = int(args[2])\n"
        "    data['all'] = [r for r in data['all'] if r['id'] != cid]\n"
        f"    Path({str(fixture_file)!r}).write_text(json.dumps(data), encoding='utf-8')\n"
        "elif args[:2] == ['api', '--paginate']:\n"
        "    jq = args[args.index('--jq') + 1]\n"
        "    if '@tsv' in jq:\n"
        "        for row in data['all']:\n"
        "            print(f\"{row['id']}\\t{row['key']}\\t{row['ref']}\\t{row['size']}\")\n"
        "    elif 'startswith(' in jq:\n"
        "        for row in data['all']:\n"
        "            if row['key'].startswith(('cua-driver-', 'macOS-aarch64-apple-darwin-desktop-package-', 'macOS-x86_64-apple-darwin-desktop-package-', 'Windows-x86_64-pc-windows-msvc-desktop-package-')):\n"
        "                print(row['size'])\n"
        "    else:\n"
        "        for row in data['all']:\n"
        "            print(row['size'])\n"
        "else:\n"
        "    raise SystemExit(f'unexpected gh call: {args}')\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", prune_step["run"]],
        env={
            "PATH": f"{binaries}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "GITHUB_REPOSITORY": "avibe-bot/avibe",
            "GITHUB_STEP_SUMMARY": str(summary),
            "RELEASE_CACHE_BUDGET": prune_step["env"]["RELEASE_CACHE_BUDGET"],
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
    list_calls = [call for call in calls if call[:2] == ["cache", "list"]]
    assert [call[call.index("--key") + 1] for call in list_calls] == [item[0] for item in expected_retention]
    for call in list_calls:
        assert call[call.index("--ref") + 1] == "refs/heads/master"
        assert call[call.index("--sort") + 1] == "created_at"
        assert call[call.index("--order") + 1] == "desc"
        assert "--all" not in call

    deleted_ids = [call[2] for call in calls if call[:2] == ["cache", "delete"]]
    assert deleted_ids == expected_deleted
    assert "::warning" not in result.stdout
    assert "| Current desktop release set | 1752000000 |" in summary.read_text(encoding="utf-8")
