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
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_desktop_bootstrap_paths import desktop_bootstrap_route
from scripts.ci_docs_only import Scope, classify, narrative_path, well_formed

MODES = ("PR", "MG_THIN", "MASTER_FULL")
FAST_JOBS = (
    "ruff", "show-router-integration",
    "build-linux-artifacts", "migration-release-guard", "npm-wrapper",
    "ui-checks", "manifest-consistency", "python-smoke",
)
PR_TEST_JOBS = ("unit-test-shards", "ui-tests", "scenario-evidence", "model-hub-hosted-wire")
HEAVY_JOBS = (
    "ui-browser-checks", "desktop-shell", "install-upgrade-shards",
    "web-fetch-runtime", "web-fetch-macos", "windows-install-smoke-runners",
    "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native",
)
PRODUCERS = (*FAST_JOBS, *PR_TEST_JOBS, *HEAVY_JOBS)
GATES = {
    "unit-tests": (
        "unit-test-shards", "scenario-evidence", "ui-checks", "ui-tests",
        "ui-browser-checks", "model-hub-hosted-wire", "model-hub-lifecycle-native", "manifest-consistency",
        "python-smoke", "desktop-shell",
        "ruff", "show-router-integration",
        "build-linux-artifacts", "migration-release-guard", "npm-wrapper",
    ),
    "install-upgrade-regression": ("install-upgrade-shards",),
    "windows-install-smoke": (
        "windows-install-smoke-runners", "web-fetch-runtime", "web-fetch-macos",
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
    return {
        "ui-browser-checks": scope.browser,
        "desktop-shell": ("run" if any(matches_desktop_contract(p) for p in scope.paths) else "skip"),
        "install-upgrade-shards": affected((*INSTALL_INPUTS, "vibe/ui_network_access.py", "tests/test_ui_listener_lifecycle.py")),
        "web-fetch-runtime": scope.platform,
        "web-fetch-macos": affected(MAC_FETCH_INPUTS),
        "windows-install-smoke-runners": installer,
        "windows-agent": windows,
        "windows-model-hub": windows,
        "windows-control-ipc": windows,
        "model-hub-lifecycle-native": affected((
            "core/controller.py", "core/managed_runtime.py", "core/internal_server.py", "core/handlers/model_hub/",
            "vibe/model_hub_runtime/", "vibe/api.py", "vibe/cli.py", "vibe/model_hub_client.py", "config/",
            "tests/test_model_hub", "tests/model_hub_",
        )),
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


# Two-lane Linux unit shards per Python version:
# - MASTER_FULL runs both 3.12 and 3.15 at 16 shards each (32 runners, 32 lanes/Python).
# - PR runs the single release-default Python 3.12 at 16 shards (16 runners, 32 lanes).
# 16 shards is the smallest post-device shard count that keeps slowest hosted
# execution under 600s with practical slow-host margin across held-out and LOO
# replays of both Python 3.12 and 3.15 while reducing total runner-seconds.
MASTER_UNIT_SHARD_COUNT = 16
PR_UNIT_SHARD_COUNT = 16


def unit_shards(portfolio: bool = False, *, mode: str | None = None) -> list[int]:
    if mode is not None:
        if mode not in MODES:
            raise ValueError(f"Unsupported matrix mode: {mode}")
        return list(range(MASTER_UNIT_SHARD_COUNT if mode == "MASTER_FULL" else PR_UNIT_SHARD_COUNT))
    return list(range(PR_UNIT_SHARD_COUNT if portfolio else MASTER_UNIT_SHARD_COUNT))


def unit_python_versions(mode: str) -> list[str]:
    if mode not in MODES:
        raise ValueError(f"Unsupported matrix mode: {mode}")
    # 3.12 is the shipped release-default Python (desktop/runtime-sources.json,
    # Dockerfile, Windows-on-Arm installer policy, and release workflows);
    # forward-compatibility 3.15 runs on the full master backstop.
    return ["3.12", "3.15"] if mode == "MASTER_FULL" else ["3.12"]


def validate_unit_matrix(outputs: dict, *, mode: str, portfolio: bool = False) -> list[str]:
    """Reject missing, duplicate, or miscounted unit shard/Python matrix outputs."""
    problems: list[str] = []
    if mode != "PR" and portfolio:
        problems.append(f"portfolio unit matrix is only valid for PR, not {mode}")
    expected_shards = unit_shards(portfolio if mode == "PR" else False, mode=mode)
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
        if needs["changes"].get("outputs", {}).get("dedup_suppressed") == "true":
            raise ValueError("Cannot certify master-full-backstop on a dedup-suppressed run")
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
    return problems


def _read_event_payload(env: dict[str, str]) -> dict:
    try:
        payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _parse_positive_int(raw: str) -> int | None:
    if raw and raw.isdigit() and int(raw) > 0:
        return int(raw)
    return None


def resolve_master_candidate_and_dedup(
    env: dict[str, str],
    *,
    cwd: Path | None = None,
    api: object | None = None,
    checkout_head: str | None = None,
    root: Path | None = None,
    overlap_wait_seconds: float = 15.0,
    poll_interval: float = 3.0,
) -> tuple[bool, str, int | None]:
    """Enforce RC candidate trust/head binding and evaluate same-SHA master dedup.

    Returns ``(dedup_suppressed, dedup_reason, dedup_run_id)``.
    Raises ``ValueError`` / ``CandidateGateError`` when a candidate dispatch
    fails authorization, head-match, checkout-match, actual-red, or fail-closed
    API checks.
    """
    rc_candidate_sha = env.get("RC_CANDIDATE_SHA", "")
    event_name = env.get("GITHUB_EVENT_NAME", "")
    ref = env.get("GITHUB_REF", "")
    repository = env.get("GITHUB_REPOSITORY", "")

    if rc_candidate_sha == "" and not (
        event_name == "push" and ref == "refs/heads/master" and repository == "avibe-bot/avibe"
    ):
        return False, "", None

    from scripts import ci_rc_candidate_full as rc_full
    from scripts import ci_release_backstop as backstop

    repo_root = root if root is not None else Path(__file__).resolve().parents[1]
    controllers = rc_full.load_trusted_controllers(repo_root)

    if rc_candidate_sha != "":
        actual_head = checkout_head if checkout_head is not None else rc_full.read_checkout_head(cwd)
        canonical_sha = rc_full.verify_trusted_controller_env(
            rc_candidate_sha=rc_candidate_sha,
            repository=repository,
            event_name=event_name,
            ref=ref,
            github_sha=env.get("GITHUB_SHA", ""),
            actual_checkout_sha=actual_head,
            actor=env.get("GITHUB_ACTOR", ""),
            actor_id=env.get("GITHUB_ACTOR_ID", ""),
            triggering_actor=env.get("GITHUB_TRIGGERING_ACTOR", ""),
            controllers=controllers,
            event_payload=_read_event_payload(env),
        )
        run_id = _parse_positive_int(env.get("GITHUB_RUN_ID", ""))
        if run_id is None:
            raise rc_full.UnverifiedCandidateError("Missing or invalid GITHUB_RUN_ID for RC candidate dedup")
        client = api
        if client is None:
            token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN", "")
            if not token:
                raise rc_full.UnverifiedCandidateError("Missing GH_TOKEN for RC candidate dedup verification")
            client = backstop.GitHubApi(repository, token)
        decision = rc_full.evaluate_workflow_dedup(
            client,
            event_name="workflow_dispatch",
            sha=canonical_sha,
            current_run_id=run_id,
            controllers=controllers,
            overlap_wait_seconds=overlap_wait_seconds,
            poll_interval=poll_interval,
        )
        return decision.suppress, decision.reason, decision.existing_run_id

    # Ordinary master push on avibe-bot/avibe: suppress only if a trusted RC
    # candidate run for this exact SHA already committed or completed green.
    sha = env.get("GITHUB_SHA", "").strip().lower()
    run_id = _parse_positive_int(env.get("GITHUB_RUN_ID", ""))
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN", "")
    if not rc_full.CANONICAL_SHA_RE.fullmatch(sha) or run_id is None or (api is None and not token):
        return False, "", None
    client = api if api is not None else backstop.GitHubApi(repository, token)
    try:
        decision = rc_full.evaluate_workflow_dedup(
            client,
            event_name="push",
            sha=sha,
            current_run_id=run_id,
            controllers=controllers,
            overlap_wait_seconds=overlap_wait_seconds,
            poll_interval=poll_interval,
        )
    except (rc_full.CandidateGateError, backstop.ReleaseBackstopError) as exc:
        print(f"::warning::Could not verify RC candidate dedup state on master push ({exc}); continuing normal MASTER_FULL.")
        return False, "", None
    return decision.suppress, decision.reason, decision.existing_run_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--portfolio-gate', choices=['fast-gate', 'sensitive-proof'])
    commands.add_argument("--gate", choices=[*GATES, "master-full-backstop"])
    args = parser.parse_args()
    event_name, ref = os.environ.get("GITHUB_EVENT_NAME", ""), os.environ.get("GITHUB_REF", "")
    try:
        if args.portfolio_gate:
            from scripts.ci_fast_pr import verify
            verify(args.portfolio_gate, json.loads(os.environ['NEEDS_JSON']))
            return 0
        if args.gate:
            if args.gate == "master-full-backstop" and os.environ.get("RC_CANDIDATE_SHA", "") != "":
                from scripts import ci_rc_candidate_full as rc_full
                controllers = rc_full.load_trusted_controllers(Path(__file__).resolve().parents[1])
                rc_full.verify_trusted_controller_env(
                    rc_candidate_sha=os.environ.get("RC_CANDIDATE_SHA", ""),
                    repository=os.environ.get("GITHUB_REPOSITORY", ""),
                    event_name=event_name,
                    ref=ref,
                    github_sha=os.environ.get("GITHUB_SHA", ""),
                    actual_checkout_sha=rc_full.read_checkout_head(Path.cwd()),
                    actor=os.environ.get("GITHUB_ACTOR", ""),
                    actor_id=os.environ.get("GITHUB_ACTOR_ID", ""),
                    triggering_actor=os.environ.get("GITHUB_TRIGGERING_ACTOR", ""),
                    controllers=controllers,
                    event_payload=_read_event_payload(dict(os.environ)),
                )
            needs = json.loads(os.environ.get("NEEDS_JSON", ""))
            problems = check_gate(args.gate, needs, event_name=event_name, ref=ref)
            for problem in problems:
                print(f"::error::{problem}")
            if not problems:
                print(f"{args.gate}: every result matches the declared CI scope.")
            return int(bool(problems))
        dedup_suppressed, dedup_reason, dedup_run_id = resolve_master_candidate_and_dedup(
            dict(os.environ), cwd=Path.cwd(),
        )
        mode = mode_for_event(event_name, ref)
        scope = None
        if mode != "MASTER_FULL":
            event = _read_event_payload(dict(os.environ))
            scope = classify(event_name, event, os.environ.get("GITHUB_SHA", ""), Path.cwd())
        plan = make_plan(mode, scope)
        portfolio = mode == 'PR' and os.environ.get('FAST_PR_ENABLED') == 'true'
        dispatch = plan['jobs']
        groups = set()
        if dedup_suppressed:
            dispatch = dict.fromkeys(PRODUCERS, "skip")
        elif portfolio and not plan['docs_only']:
            from scripts.ci_fast_pr import selected
            groups, chosen = selected(scope)
            dispatch = {job: 'run' if job in chosen else 'skip' for job in PRODUCERS}
        desktop_bootstrap = (
            "skip"
            if dedup_suppressed
            else desktop_bootstrap_route(mode, scope, desktop_shell_dispatched=dispatch['desktop-shell'])
        )
        shards = unit_shards(portfolio, mode=mode)
        serialized = json.dumps(plan, separators=(",", ":"))
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write(f"desktop_bootstrap={desktop_bootstrap}\n")
                stream.write(f"portfolio={str(portfolio).lower()}\nsensitive={str(bool(groups)).lower()}\n")
                stream.write(f"unit_shards={json.dumps(shards)}\nunit_total=[{len(shards)}]\n")
                stream.write(f"dispatch_jobs={json.dumps(dispatch)}\n")
                stream.write(f"unit_python={json.dumps(unit_python_versions(mode))}\n")
                stream.write(f"mode={mode}\ndocs_only={str(plan['docs_only']).lower()}\nplan={serialized}\n")
                stream.write(
                    f"dedup_suppressed={str(dedup_suppressed).lower()}\n"
                    f"dedup_reason={dedup_reason}\n"
                    f"dedup_run_id={dedup_run_id if dedup_run_id is not None else ''}\n"
                )
        scope_label = (
            f"dedup-suppressed: {dedup_reason} -> run {dedup_run_id}"
            if dedup_suppressed
            else (
                'docs-only' if plan['docs_only']
                else (', '.join(sorted(groups)) or ('ordinary' if portfolio else 'legacy'))
            )
        )
        summary = (
            f"## CI scope: {mode} ({scope_label})\n\n"
            + "\n".join(f"- `{job}`: **{route}**" for job, route in dispatch.items())
            + f"\n- `desktop_bootstrap` (Linux static): **{desktop_bootstrap}**\n"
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
