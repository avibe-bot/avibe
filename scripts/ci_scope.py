#!/usr/bin/env python3
"""One scope contract for CI producers, required gates, and scenario evidence.

PR preserves the proven narrative-only fast path; other PRs run cheap Linux
checks and conservatively route heavy jobs. MG_THIN checks the combination;
MASTER_FULL runs every producer. A skip is a declaration, never a passing test.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_desktop_bootstrap_paths import desktop_bootstrap_route
from scripts.ci_docs_only import Scope, classify, narrative_path, well_formed

REHEARSAL_CONTRACT_FILES = frozenset({
    "ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift",
    "ios/scripts/review_rehearsal.py",
    "tests/check_ios_rehearsal_swift_contract.py",
    "tests/fixtures/ios_rehearsal_step_contract.swift",
    "tests/fixtures/ios_rehearsal_bilingual_predicates.swift",
    "tests/test_ios_rehearsal_instance_copy.py",
    "tests/test_ios_review_rehearsal.py",
    ".github/workflows/ios-review-rehearsal.yml",
    ".github/workflows/lint.yml",
    "scripts/ci_scope.py",
    "scripts/ci_fast_pr.py",
})


def windows_source_pair_route(scope: Scope) -> str:
    # Only PRs changing this protocol need to build a synthetic Rust/Go pair.
    # The native staging, handles and IPC tests also run on every backstop.
    from scripts.ci_fast_pr import WINDOWS_SOURCE_PATHS

    return "run" if not scope.verified_checkout or not WINDOWS_SOURCE_PATHS.isdisjoint(scope.verified_paths) else "skip"


def rehearsal_contract_route(scope: Scope | None) -> str:
    # Use the complete, verified range (not GitHub's bounded path-filter list).
    # A master backstop or unverified range must still check the contract.
    if scope is None or not scope.verified_checkout:
        return "run"
    return "run" if not REHEARSAL_CONTRACT_FILES.isdisjoint(scope.verified_paths) else "skip"


def is_desktop_rust_path(path: str) -> bool:
    """Match desktop Rust sources, Cargo manifests/lockfile, or Rust toolchain/fmt config."""
    if not well_formed(path):
        return True
    if not path.startswith("desktop/"):
        return False
    name = path.rsplit("/", 1)[-1]
    return path.endswith(".rs") or name in {"Cargo.toml", "Cargo.lock", "rustfmt.toml", "rust-toolchain.toml"}


def desktop_clippy_route(mode: str, scope: Scope | None, *, docs_only: bool = False) -> str:
    """Run PR desktop Clippy (macOS + Windows) only when desktop Rust or its lockfile changes."""
    if mode != "PR" or docs_only:
        return "skip"
    if scope is None or not scope.routable:
        return "run"
    paths = scope.verified_paths or scope.paths
    if not paths:
        return "run"
    return "run" if any(is_desktop_rust_path(p) for p in paths) else "skip"


MODES = ("PR", "MG_THIN", "MASTER_FULL")
FAST_JOBS = (
    "ruff", "show-router-integration",
    "build-linux-artifacts", "migration-release-guard", "npm-wrapper",
    "ui-checks", "manifest-consistency", "python-smoke", "rehearsal-contract",
)
PR_TEST_JOBS = ("unit-test-shards", "ui-tests", "scenario-evidence", "model-hub-hosted-wire")
HEAVY_JOBS = (
    "ui-browser-checks", "desktop-shell", "install-upgrade-shards",
    "web-fetch-runtime", "macos-native-checks", "windows-install-smoke-runners",
    "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native",
)
PRODUCERS = (*FAST_JOBS, *PR_TEST_JOBS, *HEAVY_JOBS)
MACOS_NATIVE_CHECKS = ("lifecycle", "web_fetch", "installer")
MACOS_NATIVE_TARGETS = ("macos-15", "macos-15-intel")
GATES = {
    "unit-tests": (
        "unit-test-shards", "scenario-evidence", "ui-checks", "ui-tests",
        "ui-browser-checks", "model-hub-hosted-wire", "model-hub-lifecycle-native", "macos-native-checks",
        "manifest-consistency", "python-smoke", "desktop-shell",
        "ruff", "show-router-integration",
        "build-linux-artifacts", "migration-release-guard", "npm-wrapper",
        "rehearsal-contract",
    ),
    "install-upgrade-regression": ("install-upgrade-shards", "macos-native-checks"),
    "windows-install-smoke": (
        "windows-install-smoke-runners", "web-fetch-runtime", "macos-native-checks",
        "windows-agent", "windows-model-hub", "windows-control-ipc",
    ),
}
# Files outside these known roots are uncertain, never a reason to omit a job.
KNOWN_ROOTS = {
    "core", "modules", "vibe", "storage", "config", "tests", "ui", "ios",
    "desktop", "docs", "assets", "skills", "standards", "examples", ".agents",
}
KNOWN_FILES = {"main.py", "AGENTS.md", "VISION.md", "VISION_ZH.md", "SECURITY.md"}
# These can change dependency resolution, generated paths, or the runner itself.
SHARED_INPUTS = (".github/", "scripts/", "npm/", "patches/")
# Shared UI bridge/hook prefixes consumed by Desktop WebView/Workbench paths
# (excludes iOS-only `ui/src/mobile/` and Vitest `*.test.*` files via
# `matches_desktop_contract`).
NATIVE_UI = ("ui/src/lib/native", "ui/src/lib/useNative")
# The page desktop-shell's composer caret probe loads, and the composer it guards.
COMPOSER_CARET = (
    "ui/src/components/workbench/Composer.tsx", "ui/src/components/workbench/MentionEditor.tsx",
    "ui/src/components/voice/ComposerHold.tsx", "ui/e2e/voice-shortcut/fixture.",
)
# Shared UI catalogs validated on every PR by the fast Linux contract gate
# (`scripts/ci_desktop_i18n_contract.py` in `changes`) plus `ui-checks`
# (`desktop` Vite/TS build) and `ui-tests` (Vitest), with native Rust/WebView
# backstop on `master`. Desktop-dedicated catalogs under `ui/src/i18n/desktop/`
# remain direct `desktop-shell` triggers.
SHARED_I18N_CATALOGS = frozenset({
    "ui/src/i18n/en.json",
    "ui/src/i18n/zh.json",
})
# Exact paths outside `desktop/` that directly define `desktop-shell`, its
# signing/updater scripts, its Rust/smoke fixtures, or directly-read desktop
# contracts. Any single edit to these triggers `desktop-shell` on PRs
# (both standalone and in mixed diffs).
DESKTOP_SHELL_DIRECT_PREFIXES = (
    "desktop/",
    "ui/src/i18n/desktop/",
    "tests/e2e/drivers/loopback_guard_site/",
)
DESKTOP_SHELL_DIRECT_FILES = frozenset({
    # Gate workflows and driver harness
    ".github/workflows/desktop-shell.yml",
    ".github/workflows/windows-driver.yml",
    "tests/test_windows_driver_source_harness.py",
    # Helper, cache, release, updater, and signing scripts bound to desktop-shell / #4973
    "scripts/desktop_release.py",
    "scripts/desktop_debug_cache.py",
    "scripts/ci_desktop_debug_artifact.py",
    "scripts/desktop_prep_lanes.py",
    "scripts/certum_signing.py",
    "scripts/desktop_updater.py",
    # Cross-root UI files read directly by desktop/src-tauri Rust boundary tests
    "ui/src/pet/petBridge.ts",
    "ui/src/desktop/claimContract.json",
    "ui/src/lib/desktopShell.ts",
    "ui/src/lib/applicationRoutes.ts",
    "ui/src/apps/nativeWindowCloseGuard.ts",
    "ui/index.html",
    "ui/src/index.css",
    # Cross-root fixtures read directly by desktop/runtime-host & notarization_preflight tests
    "ios/Avibe/Resources/InfoPlist.xcstrings",
    "tests/fixtures/desktop_startup_process.py",
    "tests/fixtures/desktop_ready_external_controller_bundled_ui.json",
    "tests/fixtures/desktop_endpoint_replace_runtime.json",
    "tests/fixtures/desktop_update_control.json",
    "tests/fixtures/desktop_update_status_available.json",
    "tests/fixtures/desktop_i18n_locked_copy.json",
})
DESKTOP_CONTRACTS = ("desktop/", "ui/src/i18n/", *NATIVE_UI, *COMPOSER_CARET)


def _is_ui_vitest_file(path: str) -> bool:
    return ".test." in PurePosixPath(path).name


def is_direct_desktop_shell_path(path: str) -> bool:
    """Match paths that directly trigger `desktop-shell` standalone on PRs."""
    if not well_formed(path):
        return True
    return path in DESKTOP_SHELL_DIRECT_FILES or path.startswith(DESKTOP_SHELL_DIRECT_PREFIXES)


def matches_desktop_contract(path: str) -> bool:
    """Match paths consumed by Desktop builds, native probes, or Rust tests.

    Excludes iOS-only `ui/src/mobile/`, shared `ui/src/i18n/{en,zh}.json`
    (verified on every PR by `scripts/ci_desktop_i18n_contract.py` + Linux
    `ui-checks` desktop bootstrap build), Vitest `*.test.*` files, and
    `ui/src/i18n/tsconfig.guard.json`; fails closed on malformed paths.
    """
    if is_direct_desktop_shell_path(path):
        return True
    if path.startswith(COMPOSER_CARET):
        return True
    if path.startswith(NATIVE_UI) and not _is_ui_vitest_file(path):
        return True
    if (
        path.startswith("ui/src/i18n/")
        and path not in SHARED_I18N_CATALOGS
        and not _is_ui_vitest_file(path)
        and path != "ui/src/i18n/tsconfig.guard.json"
    ):
        return True
    return False
INSTALL_INPUTS = (
    "vibe/runtime", "vibe/install", "vibe/bootstrap", "vibe/upgrade",
    "vibe/restart_supervisor.py", "vibe/restart_state.py",
    "core/install_integrity.py", "core/update_checker.py",
    "vibe/cli.py", "vibe/commands/", "vibe/paths.py", "vibe/model_hub_runtime/",
    "vibe/show_runtime", "vibe/tmux_runtime", "vibe/git_runtime", "vibe/ripgrep_runtime",
    "vibe/cloudflared_runtime", "tests/test_install", "tests/test_upgrade",
    "tests/test_distribution", "tests/e2e/test_install", "tests/test_runtime",
    "tests/test_restart_supervisor.py", "tests/test_python315_install_regression.py",
    "desktop/", "skills/",
)
MAC_FETCH_INPUTS = (
    "core/web_fetch", "core/handlers/model_hub/", "vibe/model_hub_runtime/",
    "tests/test_model_hub_fetch", "tests/test_model_hub_local_fetch",
    "tests/test_desktop_runtime_bundle", "desktop/",
)


def common_input(path: str) -> bool:
    """Only explicitly known non-build paths may be ruled unrelated."""
    return (
        not well_formed(path)
        or path.startswith(SHARED_INPUTS)
        or (path.split("/", 1)[0] not in KNOWN_ROOTS and path not in KNOWN_FILES
            and not narrative_path(path))
        # UI build configuration/plugins can change output paths or native bundles.
        or (path.startswith("ui/") and not path.startswith(("ui/src/", "ui/e2e/", "ui/design/")))
    )


def presentation_only(path: str) -> bool:
    """Design sources are still checked on Linux; they are not shipped native inputs."""
    return well_formed(path) and (
        narrative_path(path) or path.startswith(("design/", "frames/"))
        # Playwright imports the design shell and shared frame fixtures, but
        # not the frame entry points rendered only by the design canvas.
        or (path.startswith("ui/design/frames/") and path.endswith(".design.tsx"))
        or (path.startswith(("shots/", "assets/screenshots/")) and path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")))
    )


def heavy_routes(scope: Scope) -> dict[str, str]:
    if scope.docs_only and scope.routable and scope.paths:
        return dict.fromkeys(HEAVY_JOBS, "skip")
    if (scope.routable and scope.paths and not scope.platform_reason.startswith("added name ")
            and all(presentation_only(p) for p in scope.paths)):
        return dict.fromkeys(HEAVY_JOBS, "skip")
    if (not scope.paths or not scope.routable or any(common_input(p) for p in scope.paths)
            or scope.platform_reason.startswith("added name ")):
        return dict.fromkeys(HEAVY_JOBS, "run")

    def affected(prefixes: tuple[str, ...]) -> str:
        return "run" if any(p.startswith(prefixes) for p in scope.paths) else "skip"

    # Native platform checks cannot prove the behavior of a change only on
    # Linux. All Python/runtime roots are conservatively relevant on Windows;
    # ordinary UI, iOS, desktop and narrative changes do not invoke those tools.
    windows = affected(("core/", "modules/", "vibe/", "storage/", "config/", "tests/", "main.py", "skills/"))
    installer = affected(INSTALL_INPUTS)
    install_shards = affected((*INSTALL_INPUTS, "vibe/ui_network_access.py", "tests/test_ui_listener_lifecycle.py"))
    mac_fetch = affected(MAC_FETCH_INPUTS)
    lifecycle = affected((
        "core/controller.py", "core/macos_desktop_wake.py", "core/managed_runtime.py", "core/internal_server.py", "core/handlers/model_hub/",
        "vibe/model_hub_runtime/", "vibe/api.py", "vibe/cli.py", "vibe/model_hub_client.py", "config/",
        "tests/test_macos_desktop_wake.py", "tests/test_model_hub", "tests/model_hub_",
        "vibe/local_caller.py", "vibe/remote_allow.py", "tests/test_agent_at_a_terminal.py", "tests/test_terminal_caller.py",
    ))
    return {
        "ui-browser-checks": scope.browser,
        "desktop-shell": ("run" if any(matches_desktop_contract(p) for p in scope.paths) else "skip"),
        "install-upgrade-shards": install_shards,
        "web-fetch-runtime": scope.platform,
        "macos-native-checks": ("run" if "run" in (install_shards, mac_fetch, lifecycle) else "skip"),
        "windows-install-smoke-runners": installer,
        "windows-agent": windows,
        "windows-model-hub": windows,
        "windows-control-ipc": windows,
        "model-hub-lifecycle-native": lifecycle,
    }


def make_plan(mode: str, scope: Scope | None = None) -> dict:
    if mode not in MODES:
        raise ValueError(f"Unknown CI mode: {mode!r}")
    jobs = dict.fromkeys(PRODUCERS, "run")
    docs_only = False
    if mode == "MG_THIN":
        jobs.update(dict.fromkeys((*PR_TEST_JOBS, *HEAVY_JOBS), "skip"))
    elif mode == "PR":
        if scope is None:
            raise ValueError("PR routing needs a complete change classification")
        docs_only = scope.docs_only and scope.routable and bool(scope.paths)
        jobs.update(heavy_routes(scope))
        if docs_only:
            jobs = dict.fromkeys(PRODUCERS, "skip")
    return {"mode": mode, "docs_only": docs_only, "jobs": jobs}


def validate_plan(plan: object) -> dict:
    if (not isinstance(plan, dict) or set(plan) != {"mode", "docs_only", "jobs"}
            or plan["mode"] not in MODES or type(plan["docs_only"]) is not bool):
        raise ValueError("Missing or invalid CI mode/plan")
    jobs = plan["jobs"]
    if not isinstance(jobs, dict) or set(jobs) != set(PRODUCERS) or set(jobs.values()) - {"run", "skip"}:
        raise ValueError("Missing, unknown or invalid producer disposition")
    if plan["mode"] != "PR":
        if plan != make_plan(plan["mode"]):
            raise ValueError(f"Producer dispositions do not match {plan['mode']}")
    elif plan["docs_only"]:
        if set(jobs.values()) != {"skip"}:
            raise ValueError("Narrative-only PR must explicitly skip every producer")
    elif any(jobs[job] != "run" for job in (*FAST_JOBS, *PR_TEST_JOBS)):
        raise ValueError("Non-narrative PR must run every cheap Linux check")
    return plan


# Four-lane prefork Linux unit shards per Python version: 3.12 and 3.15 on the full
# master run, the release-default 3.12 on full-suite PRs; TIA-selected PRs run one.
# The suite costs the same runner minutes in 8 shards as in 12 (109 and 111 at the
# end of 2026), and the slowest shard ends after 12 minutes instead of 17.
UNIT_SHARD_COUNT = 12


def unit_shards(
    portfolio: bool = False,
    *,
    mode: str | None = None,
    tia_mode: str = "full",
) -> list[int]:
    if tia_mode not in ("full", "selected"):
        raise ValueError(f"Unsupported TIA mode: {tia_mode!r}")
    if tia_mode == "selected":
        if mode is not None and mode != "PR":
            raise ValueError(f"Selected TIA mode is only valid for PR, not {mode}")
        if not portfolio:
            raise ValueError("Selected TIA mode requires portfolio PR mode")
        return [0]
    if mode is not None:
        if mode not in MODES:
            raise ValueError(f"Unsupported matrix mode: {mode}")
    return list(range(UNIT_SHARD_COUNT))


def unit_python_versions(mode: str) -> list[str]:
    if mode not in MODES:
        raise ValueError(f"Unsupported matrix mode: {mode}")
    # 3.12 is the shipped release-default Python (desktop/runtime-sources.json,
    # Dockerfile, Windows-on-Arm installer policy, and release workflows);
    # forward-compatibility 3.15 runs on the full master backstop.
    return ["3.12", "3.15"] if mode == "MASTER_FULL" else ["3.12"]


def validate_unit_matrix(outputs: dict, *, mode: str, portfolio: bool = False) -> list[str]:
    """Reject missing, duplicate, or miscounted unit shard/Python matrix outputs."""
    from scripts.ci_python_tia import MAX_SELECTED_FILES, is_unit_test_path

    problems: list[str] = []
    if mode != "PR" and portfolio:
        problems.append(f"portfolio unit matrix is only valid for PR, not {mode}")

    raw_tia_mode = outputs.get("unit_tia_mode", "")
    raw_tia_files = outputs.get("unit_tia_files", "")
    if raw_tia_mode == "":
        tia_mode = "full"
    elif raw_tia_mode in ("full", "selected"):
        tia_mode = raw_tia_mode
    else:
        problems.append(f"unit_tia_mode is invalid: {raw_tia_mode!r}")
        tia_mode = "full"

    if tia_mode == "selected":
        if mode != "PR" or not portfolio:
            problems.append(f"unit_tia_mode='selected' is only valid for portfolio PRs, not {mode}")
            expected_shards = unit_shards(False, mode=mode)
        else:
            expected_shards = unit_shards(True, mode="PR", tia_mode="selected")
        try:
            selected_files = json.loads(raw_tia_files)
        except (TypeError, ValueError):
            problems.append("unit_tia_files output is missing or invalid JSON for selected TIA mode")
        else:
            if (
                not isinstance(selected_files, list)
                or not selected_files
                or any(not isinstance(item, str) for item in selected_files)
            ):
                problems.append(f"unit_tia_files must be a non-empty list of paths: {selected_files!r}")
            else:
                if len(selected_files) > MAX_SELECTED_FILES:
                    problems.append(
                        f"unit_tia_files exceeds cap ({len(selected_files)} > {MAX_SELECTED_FILES})"
                    )
                if len(set(selected_files)) != len(selected_files):
                    problems.append("unit_tia_files contains duplicate path(s)")
                invalid_paths = [item for item in selected_files if not is_unit_test_path(item)]
                if invalid_paths:
                    problems.append(f"unit_tia_files contains invalid unit test path(s): {invalid_paths[:5]!r}")
    else:
        expected_shards = unit_shards(portfolio if mode == "PR" else False, mode=mode)
        if raw_tia_files not in ("", None):
            problems.append("unit_tia_files must be empty when unit_tia_mode is full")

    expected_python = unit_python_versions(mode)
    try:
        shards = json.loads(outputs.get("unit_shards", ""))
    except (TypeError, ValueError):
        problems.append("unit_shards output is missing or invalid JSON")
    else:
        if not isinstance(shards, list) or any(type(item) is not int for item in shards):
            problems.append(f"unit_shards is invalid: {shards!r}")
        else:
            duplicates = sorted({item for item in shards if shards.count(item) > 1})
            missing = sorted(set(expected_shards) - set(shards))
            extra = sorted(set(shards) - set(expected_shards))
            if duplicates:
                problems.append(f"unit_shards contains duplicate shard(s): {duplicates}")
            if missing:
                problems.append(f"unit_shards is missing shard(s): {missing}")
            if extra:
                problems.append(f"unit_shards contains unexpected shard(s): {extra}")
            if not (duplicates or missing or extra) and shards != expected_shards:
                problems.append(f"unit_shards order mismatch: {shards!r}; expected {expected_shards!r}")
    try:
        total = json.loads(outputs.get("unit_total", ""))
    except (TypeError, ValueError):
        problems.append("unit_total output is missing or invalid JSON")
    else:
        if total != [len(expected_shards)]:
            problems.append(f"unit_total is {total!r}; expected {[len(expected_shards)]!r}")
    try:
        pythons = json.loads(outputs.get("unit_python", ""))
    except (TypeError, ValueError):
        problems.append("unit_python output is missing or invalid JSON")
    else:
        if pythons != expected_python:
            problems.append(f"unit_python is {pythons!r}; expected {expected_python!r}")
    return problems


UI_FULL_SHARD_COUNT = 3


def ui_test_shards(
    portfolio: bool = False,
    *,
    mode: str | None = None,
    ui_tia_mode: str = "full",
) -> list[int]:
    if ui_tia_mode not in ("full", "selected"):
        raise ValueError(f"Unsupported UI TIA mode: {ui_tia_mode!r}")
    if ui_tia_mode == "selected":
        if mode is not None and mode != "PR":
            raise ValueError(f"Selected UI TIA mode is only valid for PR, not {mode}")
        if not portfolio:
            raise ValueError("Selected UI TIA mode requires portfolio PR mode")
        return [1]
    if mode is not None and mode not in MODES:
        raise ValueError(f"Unsupported matrix mode: {mode}")
    return list(range(1, UI_FULL_SHARD_COUNT + 1))


def validate_ui_test_matrix(outputs: dict, *, mode: str, portfolio: bool = False) -> list[str]:
    """Reject missing, duplicate, forged, or miscounted UI Vitest matrix outputs."""
    from scripts.ci_ui_vitest_tia import (
        MAX_UI_SELECTED_FILES,
        is_safe_vitest_cli_filter,
        is_ui_vitest_path,
    )

    problems: list[str] = []
    if mode != "PR" and portfolio:
        problems.append(f"portfolio UI test matrix is only valid for PR, not {mode}")

    raw_mode = outputs.get("ui_test_mode", "")
    raw_selected = outputs.get("ui_test_selected_files", "")
    if raw_mode in ("full", "selected"):
        ui_tia_mode = raw_mode
    else:
        problems.append(f"ui_test_mode is missing or invalid: {raw_mode!r}")
        ui_tia_mode = "full"

    if ui_tia_mode == "selected":
        if mode != "PR" or not portfolio:
            problems.append(f"ui_test_mode='selected' is only valid for portfolio PRs, not {mode}")
            expected_shards = ui_test_shards(False, mode=mode)
        else:
            expected_shards = ui_test_shards(True, mode="PR", ui_tia_mode="selected")
        try:
            selected_files = json.loads(raw_selected)
        except (TypeError, ValueError):
            problems.append("ui_test_selected_files output is missing or invalid JSON for selected UI TIA mode")
        else:
            if (
                not isinstance(selected_files, list)
                or not selected_files
                or any(not isinstance(item, str) for item in selected_files)
            ):
                problems.append(
                    f"ui_test_selected_files must be a non-empty list of paths: {selected_files!r}"
                )
            else:
                if len(selected_files) > MAX_UI_SELECTED_FILES:
                    problems.append(
                        f"ui_test_selected_files exceeds cap ({len(selected_files)} > {MAX_UI_SELECTED_FILES})"
                    )
                if len(set(selected_files)) != len(selected_files):
                    problems.append("ui_test_selected_files contains duplicate path(s)")
                invalid_paths = [
                    item
                    for item in selected_files
                    if not (is_ui_vitest_path(item) and is_safe_vitest_cli_filter(item))
                ]
                if invalid_paths:
                    problems.append(
                        f"ui_test_selected_files contains invalid UI Vitest path(s): {invalid_paths[:5]!r}"
                    )
    else:
        expected_shards = ui_test_shards(portfolio if mode == "PR" else False, mode=mode)
        if raw_selected not in ("", None):
            try:
                parsed_selected = json.loads(raw_selected)
            except (TypeError, ValueError):
                problems.append("ui_test_selected_files is invalid JSON when ui_test_mode is full")
            else:
                if parsed_selected != []:
                    problems.append("ui_test_selected_files must be empty when ui_test_mode is full")

    try:
        shards = json.loads(outputs.get("ui_test_shards", ""))
    except (TypeError, ValueError):
        problems.append("ui_test_shards output is missing or invalid JSON")
    else:
        if not isinstance(shards, list) or any(type(item) is not int for item in shards):
            problems.append(f"ui_test_shards is invalid: {shards!r}")
        else:
            duplicates = sorted({item for item in shards if shards.count(item) > 1})
            missing = sorted(set(expected_shards) - set(shards))
            extra = sorted(set(shards) - set(expected_shards))
            if duplicates:
                problems.append(f"ui_test_shards contains duplicate shard(s): {duplicates}")
            if missing:
                problems.append(f"ui_test_shards is missing shard(s): {missing}")
            if extra:
                problems.append(f"ui_test_shards contains unexpected shard(s): {extra}")
            if not (duplicates or missing or extra) and shards != expected_shards:
                problems.append(f"ui_test_shards order mismatch: {shards!r}; expected {expected_shards!r}")
    return problems


def macos_native_targets_for(checks: dict[str, str]) -> list[str]:
    if checks.get("lifecycle") == "run" or checks.get("web_fetch") == "run":
        return list(MACOS_NATIVE_TARGETS)
    if checks.get("installer") == "run":
        return ["macos-15"]
    return []


def macos_native_plan(
    mode: str,
    scope: Scope | None,
    *,
    dispatch: dict[str, str],
    portfolio: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """Return (sub-check dispositions, macOS runner targets) for `macos-native-checks`."""
    if mode not in MODES:
        raise ValueError(f"Unknown CI mode: {mode!r}")
    if mode == "MASTER_FULL":
        checks = dict.fromkeys(MACOS_NATIVE_CHECKS, "run")
        return checks, list(MACOS_NATIVE_TARGETS)
    if mode == "MG_THIN" or dispatch.get("macos-native-checks") == "skip":
        return dict.fromkeys(MACOS_NATIVE_CHECKS, "skip"), []

    lifecycle = dispatch.get("model-hub-lifecycle-native", "skip")
    installer = dispatch.get("install-upgrade-shards", "skip")
    if portfolio:
        web_fetch = "skip"
    elif (
        scope is None
        or not scope.paths
        or not scope.routable
        or any(common_input(p) for p in scope.paths)
        or scope.platform_reason.startswith("added name ")
    ):
        web_fetch = "run"
    elif (scope.docs_only and scope.routable and scope.paths) or (
        scope.routable and scope.paths and all(presentation_only(p) for p in scope.paths)
    ):
        web_fetch = "skip"
    else:
        web_fetch = "run" if any(p.startswith(MAC_FETCH_INPUTS) for p in scope.paths) else "skip"

    checks = {
        "lifecycle": lifecycle,
        "web_fetch": web_fetch,
        "installer": installer,
    }
    return checks, macos_native_targets_for(checks)


def validate_macos_native_matrix(
    outputs: dict,
    *,
    mode: str,
    dispatch: dict[str, str],
    portfolio: bool = False,
) -> list[str]:
    """Reject missing, mismatched, or forged macOS consolidated matrix outputs."""
    problems: list[str] = []
    if mode not in MODES:
        return [f"Unsupported CI mode for macos-native-checks: {mode!r}"]
    if mode != "PR" and portfolio:
        problems.append(f"portfolio macos-native-checks matrix is only valid for PR, not {mode}")

    try:
        checks = json.loads(outputs.get("macos_native_checks", ""))
    except (TypeError, ValueError):
        problems.append("macos_native_checks output is missing or invalid JSON")
        checks = None
    else:
        if (
            not isinstance(checks, dict)
            or set(checks) != set(MACOS_NATIVE_CHECKS)
            or set(checks.values()) - {"run", "skip"}
        ):
            problems.append(f"macos_native_checks is invalid: {checks!r}")
            checks = None

    try:
        targets = json.loads(outputs.get("macos_native_targets", ""))
    except (TypeError, ValueError):
        problems.append("macos_native_targets output is missing or invalid JSON")
        targets = None
    else:
        if (
            not isinstance(targets, list)
            or any(not isinstance(item, str) for item in targets)
            or len(set(targets)) != len(targets)
            or set(targets) - set(MACOS_NATIVE_TARGETS)
        ):
            problems.append(f"macos_native_targets is invalid: {targets!r}")
            targets = None

    if checks is None or targets is None:
        return problems

    job_route = dispatch.get("macos-native-checks")
    if mode == "MASTER_FULL":
        expected_checks = dict.fromkeys(MACOS_NATIVE_CHECKS, "run")
        if checks != expected_checks:
            problems.append(f"macos_native_checks must run all checks on MASTER_FULL, got {checks!r}")
        if targets != list(MACOS_NATIVE_TARGETS):
            problems.append(
                f"macos_native_targets must be {list(MACOS_NATIVE_TARGETS)!r} on MASTER_FULL, got {targets!r}"
            )
        return problems

    if mode == "MG_THIN" or job_route == "skip":
        expected_checks = dict.fromkeys(MACOS_NATIVE_CHECKS, "skip")
        if checks != expected_checks:
            problems.append(f"macos_native_checks must skip all checks when macos-native-checks is skipped, got {checks!r}")
        if targets != []:
            problems.append(f"macos_native_targets must be [] when macos-native-checks is skipped, got {targets!r}")
        for coupled in ("model-hub-lifecycle-native", "install-upgrade-shards"):
            if dispatch.get(coupled) == "run":
                problems.append(f"macos-native-checks cannot be skipped while {coupled} is run")
        return problems

    if "model-hub-lifecycle-native" in dispatch and checks["lifecycle"] != dispatch["model-hub-lifecycle-native"]:
        problems.append(
            f"macos_native_checks['lifecycle'] is {checks['lifecycle']!r}; "
            f"expected {dispatch['model-hub-lifecycle-native']!r}"
        )
    if "install-upgrade-shards" in dispatch and checks["installer"] != dispatch["install-upgrade-shards"]:
        problems.append(
            f"macos_native_checks['installer'] is {checks['installer']!r}; "
            f"expected {dispatch['install-upgrade-shards']!r}"
        )
    expected_targets = macos_native_targets_for(checks)
    if not expected_targets:
        problems.append("macos-native-checks is routed to run but no macOS sub-check is enabled")
    elif targets != expected_targets:
        problems.append(f"macos_native_targets is {targets!r}; expected {expected_targets!r}")
    return problems


def mode_for_event(event_name: str, ref: str) -> str:
    if event_name == "pull_request":
        return "PR"
    if event_name == "merge_group":
        return "MG_THIN"
    if event_name in {"push", "workflow_dispatch"} and ref == "refs/heads/master":
        return "MASTER_FULL"
    raise ValueError(f"Unsupported CI event/ref: {event_name}/{ref}")


def plan_from_needs(needs: dict, *, event_name: str, ref: str) -> dict:
    changes = needs.get("changes", {})
    if changes.get("result") != "success":
        raise ValueError("Change classification did not succeed")
    outputs = changes.get("outputs", {})
    plan = validate_plan(json.loads(outputs.get("plan", "")))
    mode = mode_for_event(event_name, ref)
    if outputs.get("mode") != mode or plan["mode"] != mode:
        raise ValueError("CI mode does not match the triggering event")
    return plan


def check_results(plan: dict, needs: dict, jobs: tuple[str, ...]) -> list[str]:
    validate_plan(plan)
    problems = []
    if set(jobs) - (set(PRODUCERS) | set(GATES)):
        raise ValueError("Unknown result producer")
    for job in jobs:
        expected = "success" if plan["jobs"].get(job, "run") == "run" else "skipped"
        result = needs.get(job, {}).get("result")
        if result != expected:
            problems.append(f"{job}: {result!r}; expected {expected} in {plan['mode']}")
    return problems


def check_gate(gate: str, needs: dict, *, event_name: str, ref: str) -> list[str]:
    plan = plan_from_needs(needs, event_name=event_name, ref=ref)
    if gate == "master-full-backstop":
        if plan["mode"] != "MASTER_FULL":
            raise ValueError("Only MASTER_FULL can certify the release backstop")
        jobs = (*PRODUCERS, *GATES)
    else:
        jobs = GATES[gate]
    if set(needs) != {"changes", *jobs}:
        raise ValueError("Gate dependencies are missing or unknown")
    problems = check_results(plan, needs, jobs)
    if "unit-test-shards" in jobs and plan["jobs"]["unit-test-shards"] == "run":
        outputs = needs["changes"].get("outputs", {})
        problems.extend(
            validate_unit_matrix(
                outputs,
                mode=plan["mode"],
                portfolio=outputs.get("portfolio") == "true",
            )
        )
    if "ui-tests" in jobs and plan["jobs"]["ui-tests"] == "run":
        outputs = needs["changes"].get("outputs", {})
        problems.extend(
            validate_ui_test_matrix(
                outputs,
                mode=plan["mode"],
                portfolio=outputs.get("portfolio") == "true",
            )
        )
    if "macos-native-checks" in jobs:
        outputs = needs["changes"].get("outputs", {})
        problems.extend(
            validate_macos_native_matrix(
                outputs,
                mode=plan["mode"],
                dispatch=plan["jobs"],
                portfolio=outputs.get("portfolio") == "true",
            )
        )
    return problems


def _read_event_payload(env: dict[str, str]) -> dict:
    try:
        payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def validate_rc_candidate_context(
    env: dict[str, str],
    *,
    cwd: Path | None = None,
    checkout_head: str | None = None,
    root: Path | None = None,
) -> str | None:
    """Validate trusted RC candidate dispatch context before any heavy job runs.

    Returns the verified canonical 40-hex SHA when ``RC_CANDIDATE_SHA`` is set,
    or ``None`` for ordinary PR, merge_group, master push, and plain manual
    workflow_dispatch runs. Performs no GitHub API calls and never interferes
    with natural master pushes.
    """
    rc_candidate_sha = env.get("RC_CANDIDATE_SHA", "")
    if rc_candidate_sha == "":
        return None

    from scripts import ci_rc_candidate_full as rc_full

    repo_root = root if root is not None else Path(__file__).resolve().parents[1]
    controllers = rc_full.load_trusted_controllers(repo_root)
    actual_head = checkout_head if checkout_head is not None else rc_full.read_checkout_head(cwd)
    return rc_full.verify_trusted_controller_env(
        rc_candidate_sha=rc_candidate_sha,
        repository=env.get("GITHUB_REPOSITORY", ""),
        event_name=env.get("GITHUB_EVENT_NAME", ""),
        ref=env.get("GITHUB_REF", ""),
        github_sha=env.get("GITHUB_SHA", ""),
        actual_checkout_sha=actual_head,
        actor=env.get("GITHUB_ACTOR", ""),
        actor_id=env.get("GITHUB_ACTOR_ID", ""),
        triggering_actor=env.get("GITHUB_TRIGGERING_ACTOR", ""),
        controllers=controllers,
        event_payload=_read_event_payload(env),
    )


def check_desktop_mobile_boundary(repo_root: Path) -> list[str]:
    """Ensure executable desktop/ sources never reference mobile-only ui/src/mobile."""
    desktop_dir = repo_root / "desktop"
    if not desktop_dir.is_dir():
        return []
    problems: list[str] = []
    for path in sorted(desktop_dir.rglob("*")):
        if (
            not path.is_file()
            or path.suffix in {".md", ".png", ".icns", ".ico", ".patch", ".lock"}
            or "node_modules" in path.parts
            or "target" in path.parts
        ):
            continue
        rel = path.relative_to(repo_root).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "#", "*", "/*")):
                continue
            if "ui/src/mobile" in line:
                problems.append(f"{rel}:{lineno} references ui/src/mobile")
    return problems


def _resolve_pr_base_sha(repo_root: Path, scope: Scope | None) -> str | None:
    if scope is None or not scope.routable or not scope.verified_checkout:
        return None
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", f"{scope.verified_checkout}^1"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--portfolio-gate', choices=['fast-gate', 'sensitive-proof'])
    commands.add_argument("--gate", choices=[*GATES, "master-full-backstop"])
    commands.add_argument("--check-desktop-mobile-boundary", action="store_true")
    parser.add_argument(
        "--python-tia-runtime-map",
        type=Path,
        default=None,
        help="Optional verified master Python TIA runtime map JSON for fast PRs.",
    )
    args = parser.parse_args()
    event_name, ref = os.environ.get("GITHUB_EVENT_NAME", ""), os.environ.get("GITHUB_REF", "")
    try:
        if args.check_desktop_mobile_boundary:
            problems = check_desktop_mobile_boundary(Path.cwd())
            for problem in problems:
                print(f"::error::{problem}")
            return int(bool(problems))
        if args.portfolio_gate:
            from scripts.ci_fast_pr import verify
            verify(args.portfolio_gate, json.loads(os.environ['NEEDS_JSON']))
            return 0
        if args.gate:
            if args.gate == "master-full-backstop":
                validate_rc_candidate_context(dict(os.environ), cwd=Path.cwd())
            needs = json.loads(os.environ.get("NEEDS_JSON", ""))
            problems = check_gate(args.gate, needs, event_name=event_name, ref=ref)
            for problem in problems:
                print(f"::error::{problem}")
            if not problems:
                print(f"{args.gate}: every result matches the declared CI scope.")
            return int(bool(problems))
        validate_rc_candidate_context(dict(os.environ), cwd=Path.cwd())
        mode = mode_for_event(event_name, ref)
        scope = None
        if mode != "MASTER_FULL":
            event = _read_event_payload(dict(os.environ))
            scope = classify(event_name, event, os.environ.get("GITHUB_SHA", ""), Path.cwd())
        plan = make_plan(mode, scope)
        portfolio = mode == 'PR' and os.environ.get('FAST_PR_ENABLED') == 'true'
        dispatch = plan['jobs']
        groups = set()
        if portfolio and not plan['docs_only']:
            from scripts.ci_fast_pr import selected
            groups, chosen = selected(scope)
            dispatch = {job: 'run' if job in chosen else 'skip' for job in PRODUCERS}
        desktop_bootstrap = desktop_bootstrap_route(
            mode, scope, desktop_shell_dispatched=dispatch['desktop-shell'],
        )
        desktop_clippy = desktop_clippy_route(mode, scope, docs_only=plan['docs_only'])
        if portfolio and not plan['docs_only'] and desktop_bootstrap == 'run':
            dispatch = {**dispatch, 'ui-checks': 'run'}
        rehearsal_contract = rehearsal_contract_route(scope)
        if portfolio and not plan['docs_only'] and rehearsal_contract == 'run':
            dispatch = {**dispatch, 'rehearsal-contract': 'run'}
        from scripts.ci_fast_pr import browser_smoke_routes
        main_flow_smoke, u1_update_check = browser_smoke_routes(mode, scope, plan['docs_only'])
        from scripts.ci_python_tia import select_unit_tests
        use_runtime_map = mode == "PR" and portfolio and args.python_tia_runtime_map is not None
        tia = select_unit_tests(
            mode=mode,
            portfolio=portfolio,
            unit_job_route=dispatch['unit-test-shards'],
            scope=scope,
            repo_root=Path.cwd(),
            runtime_map_path=args.python_tia_runtime_map if use_runtime_map else None,
            expected_base_sha=_resolve_pr_base_sha(Path.cwd(), scope) if use_runtime_map else None,
            require_verified_fetch=use_runtime_map,
        )
        shards = unit_shards(portfolio, mode=mode, tia_mode=tia.mode)
        tia_files = (
            json.dumps(list(tia.selected_files), separators=(",", ":"))
            if tia.mode == "selected"
            else ""
        )
        from scripts.ci_ui_vitest_tia import is_ui_vitest_path, select_ui_vitest_tests
        # When unit shards skip, ui-checks runs the Python contracts instead.
        # Use the diff, not the Vitest plan: a full run has no selected file list.
        ui_vitest_guard = ""
        if scope and dispatch['unit-test-shards'] == 'skip' and any(
            path.startswith(("ui/src/", "ui/scripts/")) and is_ui_vitest_path(path.removeprefix("ui/"))
            for path in scope.verified_paths or scope.paths
        ):
            ui_vitest_guard = "tests/test_ci_ui_vitest_tia.py"
        ui_tia = select_ui_vitest_tests(
            mode=mode,
            portfolio=portfolio,
            ui_tests_job_route=dispatch['ui-tests'],
            scope=scope,
            repo_root=Path.cwd(),
        )
        ui_shards = ui_test_shards(portfolio, mode=mode, ui_tia_mode=ui_tia.mode)
        ui_selected_files = json.dumps(list(ui_tia.selected_files), separators=(",", ":"))
        from scripts.ci_ui_browser_tia import select_ui_browser_tests
        ui_browser_tia = select_ui_browser_tests(
            mode=mode,
            docs_only=plan["docs_only"],
            scope=scope,
            repo_root=Path.cwd(),
            ui_browser_checks_route=dispatch["ui-browser-checks"],
        )
        ui_browser_targeted_specs = json.dumps(ui_browser_tia.payload, separators=(",", ":"))
        macos_checks, macos_targets = macos_native_plan(mode, scope, dispatch=dispatch, portfolio=portfolio)
        serialized = json.dumps(plan, separators=(",", ":"))
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write(f"desktop_bootstrap={desktop_bootstrap}\n")
                stream.write(f"desktop_clippy={desktop_clippy}\n")
                stream.write(f"rehearsal_contract={rehearsal_contract}\n")
                if mode == 'PR':
                    stream.write(f"windows_source_pair={windows_source_pair_route(scope)}\n")
                stream.write(f"main_flow_smoke={main_flow_smoke}\nu1_update_check={u1_update_check}\n")
                stream.write(f"portfolio={str(portfolio).lower()}\nsensitive={str(bool(groups)).lower()}\n")
                stream.write(f"unit_shards={json.dumps(shards)}\nunit_total=[{len(shards)}]\n")
                stream.write(f"unit_tia_mode={tia.mode}\nunit_tia_files={tia_files}\n")
                stream.write(
                    f"ui_vitest_guard={ui_vitest_guard}\n"
                    f"ui_test_mode={ui_tia.mode}\n"
                    f"ui_test_shards={json.dumps(ui_shards)}\n"
                    f"ui_test_selected_files={ui_selected_files}\n"
                )
                stream.write(
                    f"ui_browser_targeted_mode={ui_browser_tia.mode}\n"
                    f"ui_browser_targeted_specs={ui_browser_targeted_specs}\n"
                )
                stream.write(
                    f"macos_native_checks={json.dumps(macos_checks, separators=(',', ':'))}\n"
                    f"macos_native_targets={json.dumps(macos_targets, separators=(',', ':'))}\n"
                )
                stream.write(f"dispatch_jobs={json.dumps(dispatch)}\n")
                stream.write(f"unit_python={json.dumps(unit_python_versions(mode))}\n")
                stream.write(f"mode={mode}\ndocs_only={str(plan['docs_only']).lower()}\nplan={serialized}\n")
        scope_label = (
            'docs-only' if plan['docs_only']
            else (', '.join(sorted(groups)) or ('ordinary' if portfolio else 'legacy'))
        )
        summary = (
            f"## CI scope: {mode} ({scope_label})\n\n"
            + "\n".join(f"- `{job}`: **{route}**" for job, route in dispatch.items())
            + f"\n- `macos_native_targets`: **{', '.join(macos_targets) or 'none'}** "
            + f"({', '.join(f'{k}={v}' for k, v in macos_checks.items())})\n"
            + f"- `desktop_bootstrap` (Linux static): **{desktop_bootstrap}**\n"
            + f"- `unit_tia`: **{tia.mode}** ({tia.reason})\n"
            + f"- `ui_test_tia`: **{ui_tia.mode}** ({ui_tia.reason})\n"
            + f"- `ui_browser_tia`: **{ui_browser_tia.mode}** ({ui_browser_tia.reason})\n"
        )
        if scope:
            summary += f"\n{scope.reason}\n"
        print(summary)
        if output := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write(summary)
        return 0
    except (KeyError, TypeError, ValueError, RuntimeError) as exc:
        print(f"::error::Invalid CI scope: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
