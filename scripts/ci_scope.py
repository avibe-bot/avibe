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
from pathlib import Path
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
    "ui-browser-checks", "ios-shell", "desktop-shell", "install-upgrade-shards",
    "web-fetch-runtime", "web-fetch-macos", "windows-install-smoke-runners",
    "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native",
)
PRODUCERS = (*FAST_JOBS, *PR_TEST_JOBS, *HEAVY_JOBS)
GATES = {
    "unit-tests": (
        "unit-test-shards", "scenario-evidence", "ui-checks", "ui-tests",
        "ui-browser-checks", "model-hub-hosted-wire", "model-hub-lifecycle-native", "manifest-consistency",
        "python-smoke", "ios-shell", "desktop-shell",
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
NATIVE_UI = ("ui/src/lib/native", "ui/src/lib/useNative", "ui/src/mobile/")
IOS_CONTRACTS = ("ios/", *NATIVE_UI, "vibe/data/", "vibe/message_types.json",
                 "assets/mascot/cloud-tuanzi-v2.png")
# PRs that change the 4-shard method gate, its runtime/verifier dependencies, or
# nightly wiring must exercise the real 4-shard gate rather than pr-native.
IOS_METHOD_GATE_INPUTS = frozenset({
    ".github/workflows/ios-shell.yml",
    ".github/workflows/ios-nightly.yml",
    "ios/scripts/method_gate.py",
    "ios/scripts/method_gate_plan.py",
    "ios/scripts/pr_xctest_shards.py",
    "ios/scripts/show_home_fixture.py",
    "ios/ci/reviewed-tests.tsv",
    "ios/ci/test-owners.tsv",
    "scripts/ci_native_pr_tests.py",
})
# The page desktop-shell's composer caret probe loads, and the composer it guards.
COMPOSER_CARET = (
    "ui/src/components/workbench/Composer.tsx", "ui/src/components/workbench/MentionEditor.tsx",
    "ui/src/components/voice/ComposerHold.tsx", "ui/e2e/voice-shortcut/fixture.",
)
DESKTOP_CONTRACTS = ("desktop/", "ui/src/i18n/", *NATIVE_UI, *COMPOSER_CARET)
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
        "ios-shell": affected(IOS_CONTRACTS),
        "desktop-shell": ("run" if "tests/test_windows_driver_source_harness.py" in scope.paths
                          else affected(DESKTOP_CONTRACTS)),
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
        # #3418: keep PR iOS failures visible but advisory in its own workflow.
        # The main workflow's reusable iOS job belongs to the full backstop only.
        jobs["ios-shell"] = "skip"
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
    if plan['mode'] == 'PR' and jobs['ios-shell'] != 'skip':
        raise ValueError('The PR simulator is advisory; master requires the real result')
    return plan


# Two-lane Linux unit shards per Python version:
# - MASTER_FULL runs both 3.12 and 3.15 at 12 shards each (24 runners, 24 lanes/Python).
# - PR runs the single release-default Python 3.12 at 15 shards (15 runners, 30 lanes),
#   the minimum runner-minute shard count that keeps every shard under the 600s
#   acquisition-to-completion budget across 10-run LOO replay and observed slow-host variance.
MASTER_UNIT_SHARD_COUNT = 12
PR_UNIT_SHARD_COUNT = 15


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--portfolio-gate', choices=['fast-gate', 'sensitive-proof'])
    commands.add_argument("--gate", choices=[*GATES, "master-full-backstop"])
    commands.add_argument("--optional-ios", action="store_true", help="Route the standalone advisory PR iOS check")
    args = parser.parse_args()
    event_name, ref = os.environ.get("GITHUB_EVENT_NAME", ""), os.environ.get("GITHUB_REF", "")
    try:
        if args.portfolio_gate:
            from scripts.ci_fast_pr import verify
            verify(args.portfolio_gate, json.loads(os.environ['NEEDS_JSON']))
            return 0
        if args.gate:
            needs = json.loads(os.environ.get("NEEDS_JSON", ""))
            problems = check_gate(args.gate, needs, event_name=event_name, ref=ref)
            for problem in problems:
                print(f"::error::{problem}")
            if not problems:
                print(f"{args.gate}: every result matches the declared CI scope.")
            return int(bool(problems))
        mode = mode_for_event(event_name, ref)
        scope = None
        if mode != "MASTER_FULL":
            try:
                event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            except (KeyError, OSError, ValueError):
                event = {}
            scope = classify(event_name, event, os.environ.get("GITHUB_SHA", ""), Path.cwd())
        if args.optional_ios:
            if mode != "PR" or scope is None:
                raise ValueError("The advisory iOS route is only valid for a PR")
            route = heavy_routes(scope)["ios-shell"]
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a", encoding="utf-8") as stream:
                    stream.write(f"ios={route}\n")
            print(f"Advisory PR iOS: {route}. {scope.reason}")
            return 0
        plan = make_plan(mode, scope)
        portfolio = mode == 'PR' and os.environ.get('FAST_PR_ENABLED') == 'true'
        advisory_ios = heavy_routes(scope)['ios-shell'] if mode == 'PR' else 'skip'
        dispatch = plan['jobs']
        groups = set()
        native_receipt = ''
        ios_fast_native = False
        if portfolio and not plan['docs_only']:
            from scripts.ci_fast_pr import native_path_receipt, selected
            groups, chosen = selected(scope)
            if 'ios-shell' in chosen:
                if scope.verified_checkout != os.environ.get('GITHUB_SHA'):
                    raise ValueError('Native path receipt requires the classified checkout to match the run SHA')
                native_receipt = native_path_receipt(scope.verified_checkout, scope.verified_paths)
                ios_fast_native = not any(p in IOS_METHOD_GATE_INPUTS for p in scope.verified_paths)
            dispatch = {job: 'run' if job in chosen else 'skip' for job in PRODUCERS}
            advisory_ios = 'skip'  # selected native PR paths call the real required job instead
        elif advisory_ios == 'run' and scope is not None and scope.verified_paths:
            from scripts.ci_fast_pr import native_path_receipt
            if scope.verified_checkout != os.environ.get('GITHUB_SHA'):
                raise ValueError('Native path receipt requires the classified checkout to match the run SHA')
            native_receipt = native_path_receipt(scope.verified_checkout, scope.verified_paths)
        desktop_bootstrap = desktop_bootstrap_route(
            mode, scope, desktop_shell_dispatched=dispatch['desktop-shell'],
        )
        shards = unit_shards(portfolio, mode=mode)
        serialized = json.dumps(plan, separators=(",", ":"))
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write(f"native_path_receipt={native_receipt}\n")
                stream.write(f"ios_fast_native={str(ios_fast_native).lower()}\n")
                stream.write(f"advisory_ios={advisory_ios}\n")
                stream.write(f"desktop_bootstrap={desktop_bootstrap}\n")
                stream.write(f"portfolio={str(portfolio).lower()}\nsensitive={str(bool(groups)).lower()}\n")
                stream.write(f"unit_shards={json.dumps(shards)}\nunit_total=[{len(shards)}]\n")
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
            + f"\n- `desktop_bootstrap` (Linux static): **{desktop_bootstrap}**\n"
        )
        if scope:
            summary += f"\n{scope.reason}\n"
        print(summary)
        if output := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write(summary)
        return 0
    except (KeyError, TypeError, ValueError) as exc:
        print(f"::error::Invalid CI scope: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
