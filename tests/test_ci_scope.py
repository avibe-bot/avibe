"""Observable CI contract: every mode gates exactly its declared producers.

The old docs/browser gates could not express a thin queue, routed native jobs,
or a full master certificate. These cases catch a silently skipped producer,
unknown diff, cancelled run, or stale mode before it can admit a queue tree.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from scripts.ci_docs_only import full, scope_of
from scripts.ci_scope import (
    check_gate,
    check_results,
    heavy_routes,
    macos_native_plan,
    make_plan,
    mode_for_event,
    rehearsal_contract_route,
    ui_test_shards,
    unit_python_versions,
    unit_shards,
    validate_macos_native_matrix,
    validate_plan,
)

ROOT = Path(__file__).resolve().parents[1]
FAST = {
    "ruff", "show-router-integration", "build-linux-artifacts",
    "migration-release-guard", "npm-wrapper", "ui-checks", "manifest-consistency",
    "python-smoke", "rehearsal-contract",
}
PR_TESTS = {"unit-test-shards", "ui-tests", "scenario-evidence", "model-hub-hosted-wire"}
HEAVY = {
    "ui-browser-checks", "desktop-shell", "install-upgrade-shards", "web-fetch-runtime",
    "macos-native-checks", "windows-install-smoke-runners", "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native",
}
GATES = {
    "unit-tests": {
        "unit-test-shards", "scenario-evidence", "ui-checks", "ui-tests", "ui-browser-checks",
        "model-hub-hosted-wire", "model-hub-lifecycle-native", "macos-native-checks", "manifest-consistency", "python-smoke", "desktop-shell",
        "ruff", "show-router-integration", "build-linux-artifacts",
        "migration-release-guard", "npm-wrapper", "rehearsal-contract",
    },
    "install-upgrade-regression": {"install-upgrade-shards", "macos-native-checks"},
    "windows-install-smoke": {
        "windows-install-smoke-runners", "web-fetch-runtime", "macos-native-checks", "windows-agent",
        "windows-model-hub", "windows-control-ipc",
    },
}
EVENT = {"PR": "pull_request", "MG_THIN": "merge_group", "MASTER_FULL": "push"}


def scope(*paths):
    return scope_of([("M", "100644", "100644", path) for path in paths], True)


@pytest.mark.parametrize("paths,expected", [
    (("ui/design/frames/vault/example.design.tsx", "docs/guide.md"), set()),
    (("assets/screenshots/example.png",), set()),
    (("ui/design/frame.ts", "desktop/src-tauri/src/main.rs"), {"ui-browser-checks", "desktop-shell", "install-upgrade-shards", "web-fetch-runtime", "macos-native-checks", "windows-install-smoke-runners"}),
    (("ui/src/App.tsx",), {"ui-browser-checks"}),
    (("core/controller.py",), {"web-fetch-runtime", "macos-native-checks", "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native"}),
    (("ios/Avibe/NavigationPolicy.swift",), {"ui-browser-checks", "web-fetch-runtime"}),
    (("desktop/src-tauri/src/main.rs",), {"desktop-shell", "install-upgrade-shards", "web-fetch-runtime", "macos-native-checks", "windows-install-smoke-runners"}),
    (("pyproject.toml",), HEAVY),
    (("install.ps1",), HEAVY),
    (("docs/guide.md",), set()),
    ((".github/workflows/lint.yml",), HEAVY),
    (("unknown/new.py",), HEAVY),
    (("ui/new-config.ts",), HEAVY),
    (("ui/src/mobile/bridge.ts",), {"ui-browser-checks"}),
    (("ui/src/i18n/en.json",), {"ui-browser-checks"}),
    (("ui/src/i18n/zh.json",), {"ui-browser-checks"}),
    (("ui/src/i18n/desktop/en.json",), {"ui-browser-checks", "desktop-shell"}),
    # desktop-shell's composer caret probe guards these.
    (("ui/src/components/workbench/Composer.tsx",), {"ui-browser-checks", "desktop-shell"}),
    (("ui/e2e/voice-shortcut/fixture.tsx",), {"ui-browser-checks", "desktop-shell"}),
    (("ui/src/components/workbench/Composer.layout.test.tsx",), {"ui-browser-checks"}),
])
def test_representative_pr_diffs_are_conservative(paths, expected):
    plan = make_plan("PR", scope(*paths))
    assert set(plan["jobs"]) == FAST | PR_TESTS | HEAVY
    assert all(plan["jobs"][job] == ("skip" if plan["docs_only"] else "run") for job in FAST | PR_TESTS)
    assert {job for job in HEAVY if plan["jobs"][job] == "run"} == expected
    assert "ios-shell" not in heavy_routes(scope(*paths))


@pytest.mark.parametrize("change", [
    [("M", "100644", "100755", "docs/guide.md")],
    [("A", "000000", "120000", "ui/src/link.ts")],
    [],
])
def test_uncertain_diff_runs_every_heavy_pr_job(change):
    assert set(heavy_routes(scope_of(change, True)).values()) == {"run"}
    assert set(heavy_routes(full("Git failed", True)).values()) == {"run"}
    assert set(heavy_routes(scope_of([("M", "100644", "100644", "docs/guide.md")], False)).values()) == {"run"}
    # A Windows-reserved added UI filename is not proven safe for packaging.
    assert set(heavy_routes(scope_of([("A", "000000", "100644", "ui/src/aux.tsx")], True)).values()) == {"run"}


@pytest.mark.parametrize("mode", EVENT)
def test_mode_declares_exact_coverage_even_for_docs(mode):
    plan = make_plan(mode, scope("docs/guide.md"))
    expected = FAST if mode == "MG_THIN" else set() if mode == "PR" else FAST | PR_TESTS | HEAVY
    assert {job for job, route in plan["jobs"].items() if route == "run"} == expected
    assert validate_plan(plan) == plan


def fixture(mode, gate, paths=("ui/src/App.tsx",)):
    sc = scope(*paths)
    plan = make_plan(mode, sc)
    jobs = FAST | PR_TESTS | HEAVY | GATES.keys() if gate == "master-full-backstop" else GATES[gate]
    shards = unit_shards(mode=mode)
    ui_shards = ui_test_shards(mode=mode)
    macos_checks, macos_targets = macos_native_plan(mode, sc, dispatch=plan["jobs"], portfolio=False)
    needs = {
        "changes": {
            "result": "success",
            "outputs": {
                "mode": mode,
                "plan": json.dumps(plan),
                "portfolio": "false",
                "unit_shards": json.dumps(shards),
                "unit_total": json.dumps([len(shards)]),
                "unit_python": json.dumps(unit_python_versions(mode)),
                "ui_test_mode": "full",
                "ui_test_shards": json.dumps(ui_shards),
                "ui_test_selected_files": "[]",
                "macos_native_checks": json.dumps(macos_checks),
                "macos_native_targets": json.dumps(macos_targets),
            },
        }
    }
    needs.update({job: {"result": "success" if plan["jobs"].get(job, "run") == "run" else "skipped"} for job in jobs})
    return plan, needs


@pytest.mark.parametrize("paths", [("ui/src/App.tsx",), ("docs/guide.md",)])
@pytest.mark.parametrize("mode", EVENT)
@pytest.mark.parametrize("gate", GATES)
def test_every_gate_checks_each_scope_success_skip_failure_cancel_and_missing(mode, gate, paths):
    _, needs = fixture(mode, gate, paths)
    kwargs = {"event_name": EVENT[mode], "ref": "refs/heads/master"}
    assert check_gate(gate, needs, **kwargs) == []
    for job in GATES[gate]:
        expected = needs[job]["result"]
        for result in ("success", "skipped", "failure", "cancelled", "timed_out", "unknown", "", None):
            changed = copy.deepcopy(needs)
            changed[job]["result"] = result
            assert bool(check_gate(gate, changed, **kwargs)) == (result != expected), (job, mode, result)
        missing = copy.deepcopy(needs)
        del missing[job]
        with pytest.raises(ValueError, match="dependencies"):
            check_gate(gate, missing, **kwargs)
    for result in ("skipped", "failure", "cancelled", "", None):
        bad = copy.deepcopy(needs)
        bad["changes"]["result"] = result
        with pytest.raises(ValueError, match="classification"):
            check_gate(gate, bad, **kwargs)


def test_master_certificate_requires_all_jobs_including_native_and_gates():
    _, needs = fixture("MASTER_FULL", "master-full-backstop")
    kwargs = {"event_name": "push", "ref": "refs/heads/master"}
    assert check_gate("master-full-backstop", needs, **kwargs) == []
    for job in FAST | PR_TESTS | HEAVY | GATES.keys():
        for result in ("skipped", "failure", "cancelled", "unknown", "", None):
            bad = copy.deepcopy(needs)
            bad[job]["result"] = result
            assert check_gate("master-full-backstop", bad, **kwargs), (job, result)
    for event in ("pull_request", "merge_group"):
        with pytest.raises(ValueError, match="mode"):
            check_gate("master-full-backstop", needs, event_name=event, ref="refs/heads/master")


@pytest.mark.parametrize("mode", EVENT)
def test_invalid_missing_or_unknown_disposition_cannot_authorize_skips(mode):
    plan = make_plan(mode, scope("ui/src/App.tsx"))
    for value in ("", "unknown", "RUN", "skipped", None):
        bad = copy.deepcopy(plan)
        bad["jobs"]["ui-browser-checks"] = value
        with pytest.raises(ValueError):
            validate_plan(bad)
    for mutated in ({}, {**plan, "extra": "skip"}, {**plan, "mode": "PR_FULL"}, {**plan, "jobs": {}}):
        with pytest.raises(ValueError):
            validate_plan(mutated)
    for job in ("ui-checks", "manifest-consistency", "python-smoke"):
        bad = copy.deepcopy(plan)
        bad["jobs"][job] = "skip"
        with pytest.raises(ValueError):
            validate_plan(bad)


@pytest.mark.parametrize("event,ref,expected", [
    ("pull_request", "refs/pull/1/merge", "PR"),
    ("merge_group", "refs/heads/gh-readonly-queue/master/pr-1", "MG_THIN"),
    ("push", "refs/heads/master", "MASTER_FULL"),
    ("workflow_dispatch", "refs/heads/master", "MASTER_FULL"),
    ("workflow_dispatch", "refs/heads/feature", None),
    ("push", "refs/tags/v3.0.0", None),
    ("pull_request_target", "refs/heads/master", None),
])
def test_only_master_events_can_claim_full_mode(event, ref, expected):
    if expected is None:
        with pytest.raises(ValueError):
            mode_for_event(event, ref)
    else:
        assert mode_for_event(event, ref) == expected


def test_real_unit_matrix_evidence_count_matches_pr_and_master():
    from scripts.ci_scenario_evidence import matrix_size

    job = workflow()['jobs']['unit-test-shards']
    assert matrix_size(job, mode='PR') == 12
    assert matrix_size(job, mode='MASTER_FULL') == 24


def test_master_unit_shards_route_12_per_python_and_rollups_reject_missing_or_duplicate_shards(tmp_path):
    output = tmp_path / "output"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_OUTPUT": str(output),
    }
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    routed = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert routed["mode"] == "MASTER_FULL"
    assert routed["portfolio"] == "false"
    assert json.loads(routed["unit_python"]) == ["3.12", "3.15"]
    assert json.loads(routed["unit_shards"]) == list(range(12))
    assert json.loads(routed["unit_total"]) == [12]
    assert routed["ui_test_mode"] == "full"
    assert json.loads(routed["ui_test_shards"]) == [1, 2, 3]
    assert json.loads(routed["ui_test_selected_files"]) == []

    for gate in ("unit-tests", "master-full-backstop"):
        _, needs = fixture("MASTER_FULL", gate)
        kwargs = {"event_name": "push", "ref": "refs/heads/master"}
        assert check_gate(gate, needs, **kwargs) == []

        # Missing shard (11 shards instead of 12)
        missing = copy.deepcopy(needs)
        missing["changes"]["outputs"]["unit_shards"] = json.dumps(list(range(11)))
        assert any("missing shard" in problem for problem in check_gate(gate, missing, **kwargs))

        # Duplicate shard (same count 12, shard 0 repeated and shard 11 omitted)
        dup = copy.deepcopy(needs)
        dup["changes"]["outputs"]["unit_shards"] = json.dumps([0, *range(11)])
        problems = check_gate(gate, dup, **kwargs)
        assert any("duplicate shard" in problem for problem in problems)
        assert any("missing shard" in problem for problem in problems)

        # Extra shard (13 shards)
        extra = copy.deepcopy(needs)
        extra["changes"]["outputs"]["unit_shards"] = json.dumps(list(range(13)))
        assert any("unexpected shard" in problem for problem in check_gate(gate, extra, **kwargs))

        # Mismatched unit_total
        bad_total = copy.deepcopy(needs)
        bad_total["changes"]["outputs"]["unit_total"] = json.dumps([7])
        assert any("unit_total" in problem for problem in check_gate(gate, bad_total, **kwargs))

        # Dropped Python 3.15 on master
        dropped_py = copy.deepcopy(needs)
        dropped_py["changes"]["outputs"]["unit_python"] = json.dumps(["3.12"])
        assert any("unit_python" in problem for problem in check_gate(gate, dropped_py, **kwargs))

        # Master cannot opt into portfolio matrix
        forged_portfolio = copy.deepcopy(needs)
        forged_portfolio["changes"]["outputs"]["portfolio"] = "true"
        assert any("portfolio" in problem for problem in check_gate(gate, forged_portfolio, **kwargs))

        # Master cannot narrow or drop UI Vitest shards
        forged_ui = copy.deepcopy(needs)
        forged_ui["changes"]["outputs"]["ui_test_shards"] = json.dumps([1, 2])
        assert any("ui_test_shards" in problem for problem in check_gate(gate, forged_ui, **kwargs))
        forged_ui_mode = copy.deepcopy(needs)
        forged_ui_mode["changes"]["outputs"]["ui_test_mode"] = "selected"
        forged_ui_mode["changes"]["outputs"]["ui_test_shards"] = json.dumps([1])
        forged_ui_mode["changes"]["outputs"]["ui_test_selected_files"] = json.dumps(["src/components/Foo.test.tsx"])
        assert any("ui_test_mode" in problem for problem in check_gate(gate, forged_ui_mode, **kwargs))


def test_pr_synchronize_workflows_cancel_superseded_runs_without_cancelling_master_or_dispatch():
    workflows_dir = ROOT / ".github" / "workflows"
    checked = []
    for path in sorted(workflows_dir.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = data.get("on", data.get(True, {}))
        if isinstance(triggers, str):
            events = {triggers: None}
        elif isinstance(triggers, list):
            events = {name: None for name in triggers}
        else:
            events = dict(triggers)
        if "pull_request" not in events:
            continue
        pr_cfg = events["pull_request"] or {}
        types = pr_cfg.get("types") if isinstance(pr_cfg, dict) else None
        # Label-only manual acceptance/capture workflows do not trigger on synchronize.
        if types is not None and "synchronize" not in types:
            continue
        checked.append(path.name)
        concurrency = data.get("concurrency")
        assert isinstance(concurrency, dict), f"{path.name} must declare PR concurrency"
        group = str(concurrency.get("group", ""))
        assert (
            "github.event.pull_request.number" in group or "github.ref" in group
        ), f"{path.name} concurrency.group must be PR-scoped: {group!r}"
        cancel = concurrency.get("cancel-in-progress")
        if set(events) == {"pull_request"}:
            assert cancel is True or cancel == "${{ github.event_name == 'pull_request' }}", (
                f"{path.name} must cancel superseded PR runs: {cancel!r}"
            )
        else:
            assert cancel in {
                "${{ github.event_name == 'pull_request' }}",
                "${{ github.ref != 'refs/heads/master' }}",
            }, f"{path.name} must cancel only PR runs (never master/merge_group/dispatch): {cancel!r}"
    assert {
        "lint.yml",
        "ui-browser-main-flow-smoke.yml",
        "config-revision-native.yml",
        "direct-transport.yml",
        "direct-transport-release.yml",
        "offline-relay-interop.yml",
        "solana-nonce-recipe.yml",
    } <= set(checked)


def test_design_fixture_and_added_reserved_names_remain_covered():
    for path in ('ui/design/shell/storage.ts', 'ui/design/frames/chat/fixtures.ts'):
        assert heavy_routes(scope(path))['ui-browser-checks'] == 'run'
    for paths in [('assets/screenshots/aux.png',), ('assets/screenshots/safe.png', 'ui/design/aux.ts')]:
        changed = scope_of([('A', '000000', '100644', p) for p in paths], True)
        assert set(heavy_routes(changed).values()) == {'run'}


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text())


@pytest.mark.parametrize("path", [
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
])
def test_rehearsal_contract_is_required_for_each_input_in_a_verified_diff(path):
    from scripts.ci_fast_pr import selected

    changed = scope("docs/guide.md", path)._replace(
        verified_checkout="9" * 40, verified_paths=("docs/guide.md", path),
    )
    assert rehearsal_contract_route(changed) == "run"
    assert "rehearsal-contract" in selected(changed)[1]


def test_rehearsal_contract_runs_in_dedicated_parallel_job_and_gates_pr_and_master():
    from scripts.ci_fast_pr import LINUX, selected, verify

    assert rehearsal_contract_route(None) == "run"
    assert rehearsal_contract_route(scope("docs/guide.md")) == "run"
    assert rehearsal_contract_route(scope("docs/guide.md")._replace(
        verified_checkout="9" * 40, verified_paths=("docs/guide.md",),
    )) == "skip"
    # Domain-isolated PR diffs outside REHEARSAL_CONTRACT_FILES skip rehearsal-contract.
    assert "rehearsal-contract" not in selected(scope("ui/src/App.tsx"))[1]
    assert "rehearsal-contract" not in selected(scope("core/handlers/model_hub/gateway.py"))[1]

    jobs = workflow()["jobs"]
    # `changes` must stay fast and never compile Swift inline.
    assert not any(
        "check_ios_rehearsal_swift_contract.py" in step.get("run", "")
        for step in jobs["changes"]["steps"]
    )
    job = jobs["rehearsal-contract"]
    assert job["needs"] == "changes"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['rehearsal-contract'] == 'run'"
    assert not job.get("continue-on-error")
    step, = (step for step in job["steps"] if "check_ios_rehearsal_swift_contract.py" in step.get("run", ""))
    assert step["run"] == "python3 -I tests/check_ios_rehearsal_swift_contract.py"
    assert not step.get("if")
    assert not step.get("continue-on-error")

    # Every required PR and master aggregator gate depends on rehearsal-contract.
    for gate in ("fast-gate", "unit-tests", "master-full-backstop"):
        assert "rehearsal-contract" in jobs[gate]["needs"]

    # Failing, cancelling, or unexpectedly skipping rehearsal-contract fails fast-gate.
    dispatch = dict.fromkeys(LINUX, "run")
    fast_needs = {name: {"result": "success"} for name in LINUX}
    fast_needs["ui-browser-targeted"] = {"result": "skipped"}
    fast_needs["desktop-clippy"] = {"result": "skipped"}
    fast_needs["changes"] = {
        "result": "success",
        "outputs": {
            "portfolio": "true",
            "dispatch_jobs": json.dumps(dispatch),
            "unit_shards": json.dumps(unit_shards(True)),
            "unit_total": json.dumps([len(unit_shards(True))]),
            "unit_python": json.dumps(unit_python_versions("PR")),
            "ui_test_mode": "full",
            "ui_test_shards": json.dumps(ui_test_shards(True, mode="PR")),
            "ui_test_selected_files": "[]",
            "ui_browser_targeted_mode": "skip",
            "ui_browser_targeted_specs": "[]",
            "desktop_clippy": "skip",
        },
    }
    verify("fast-gate", fast_needs)
    for bad_status in ("failure", "cancelled", "skipped", ""):
        with pytest.raises(ValueError, match="rehearsal-contract"):
            verify("fast-gate", {**fast_needs, "rehearsal-contract": {"result": bad_status}})

    # Same fail-closed guarantee for unit-tests and master-full-backstop.
    for gate in ("unit-tests", "master-full-backstop"):
        _, gate_needs = fixture("MASTER_FULL", gate)
        assert check_gate(gate, gate_needs, event_name="push", ref="refs/heads/master") == []
        for bad_status in ("failure", "cancelled", "skipped"):
            bad_needs = copy.deepcopy(gate_needs)
            bad_needs["rehearsal-contract"]["result"] = bad_status
            assert any("rehearsal-contract" in p for p in check_gate(gate, bad_needs, event_name="push", ref="refs/heads/master"))


def test_workflow_routes_match_the_contract_and_every_producer_has_a_required_gate():
    jobs = workflow()["jobs"]
    assert set(jobs) == {
        "changes",
        "master-full-backstop",
        "fast-gate",
        "sensitive-proof",
        "desktop-cache-maintenance",
        "publish-python-tia-map",
        "ui-browser-targeted",
        "desktop-clippy",
    } | FAST | PR_TESTS | HEAVY | GATES.keys()
    assert "ios-shell" not in jobs and "advisory-ios" not in jobs
    leaves = {"ruff", "show-router-integration", "migration-release-guard", "npm-wrapper", "build-linux-artifacts"}
    for name in FAST | PR_TESTS | HEAVY:
        job = jobs[name]
        assert not job.get("continue-on-error")
        needs = job.get("needs")
        assert "changes" in ([needs] if isinstance(needs, str) else needs)
        if name == "scenario-evidence":
            assert job["if"] == "always() && needs.changes.result == 'success' && fromJSON(needs.changes.outputs.dispatch_jobs)['scenario-evidence'] == 'run'"
        elif name == 'desktop-shell':
            assert job['if'] == "!cancelled() && needs.changes.result == 'success' && fromJSON(needs.changes.outputs.dispatch_jobs)['desktop-shell'] == 'run'"
        else:
            assert job["if"] == f"fromJSON(needs.changes.outputs.dispatch_jobs)['{name}'] == 'run'"
        assert name in leaves or any(name in members for members in GATES.values())
    for name, producers in GATES.items():
        assert set(jobs[name]["needs"]) == {"changes", *producers}
        assert jobs[name]["if"] == "always() && needs.changes.outputs.portfolio != 'true'"
        step, = [s for s in jobs[name]["steps"] if "run" in s]
        assert step["run"] == f"python3 scripts/ci_scope.py --gate {name}"
        assert step["env"] == {"NEEDS_JSON": "${{ toJSON(needs) }}"}
    assert set(jobs["master-full-backstop"]["needs"]) == {"changes"} | FAST | PR_TESTS | HEAVY | GATES.keys()


@pytest.mark.parametrize("mode", EVENT)
def test_real_workflow_gate_command_enforces_the_event_mode(tmp_path, mode):
    _, needs = fixture(mode, "unit-tests")
    step = next(s for s in workflow()["jobs"]["unit-tests"]["steps"] if "run" in s)
    command = step["run"].replace("python3", sys.executable, 1)
    env = {**os.environ, "GITHUB_EVENT_NAME": EVENT[mode], "GITHUB_REF": "refs/heads/master", "NEEDS_JSON": json.dumps(needs)}
    result = subprocess.run(command, shell=True, cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    needs["ui-checks"]["result"] = "skipped"
    result = subprocess.run(command, shell=True, cwd=ROOT, env={**env, "NEEDS_JSON": json.dumps(needs)}, capture_output=True, text=True)
    assert result.returncode == 1 and "expected success" in result.stdout


def test_full_master_workflow_batches_pending_runs():
    data = workflow()
    assert data[True]["push"] == {"branches": ["master"]}
    assert "workflow_dispatch" in data[True]
    assert data["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    group = data["concurrency"]["group"]
    assert "github.event_name == 'workflow_dispatch' && inputs.rc_candidate_sha != ''" in group
    assert "format('{0}-rc-candidate-{1}', github.workflow, github.sha)" in group
    assert "format('{0}-rc-candidate-reject-{1}', github.workflow, github.run_id)" in group
    assert "github.event_name == 'workflow_dispatch' && 'push' || github.event_name" in group
    assert "github.event.pull_request.number || github.ref" in group
    for filename in ("desktop-shell.yml", "web-fetch-runtime.yml"):
        called = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        assert set(called[True]) == {"workflow_call"}
        assert "concurrency" not in called
    assert "advisory-ios" not in data["jobs"]
    assert "ios-shell" not in data["jobs"]
    for name in ("desktop-shell", "web-fetch-runtime"):
        call = data["jobs"][name]
        assert call["uses"].startswith("./.github/workflows/")
    assert "web-fetch-macos" not in data["jobs"]
    assert data["jobs"]["macos-native-checks"]["needs"] == ["changes", "build-linux-artifacts"]
    assert data["jobs"]["windows-install-smoke-runners"]["strategy"]["matrix"]["runner"] == ["windows-latest", "windows-11-arm"]


@pytest.mark.parametrize("path", ["docs/guide.md", "AGENTS.md", ".github/PULL_REQUEST_TEMPLATE.md"])
def test_docs_fast_path_is_explicit_and_cannot_leak_into_full_modes(path):
    plan = make_plan("PR", scope(path))
    assert plan["docs_only"] is True and set(plan["jobs"].values()) == {"skip"}
    assert set(heavy_routes(scope(path)).values()) == {"skip"}
    for job in plan["jobs"]:
        bad = copy.deepcopy(plan)
        bad["jobs"][job] = "run"
        with pytest.raises(ValueError):
            validate_plan(bad)
    for value in ("true", "false", None, 0, 1):
        with pytest.raises(ValueError):
            validate_plan({**plan, "docs_only": value})
    for mode in ("MG_THIN", "MASTER_FULL"):
        with pytest.raises(ValueError):
            validate_plan({**plan, "mode": mode})
    uncertain = scope(path)._replace(routable=False)
    plan = make_plan("PR", uncertain)
    assert plan["docs_only"] is False
    assert all(plan["jobs"][job] == "run" for job in FAST | PR_TESTS | HEAVY)


def test_docs_fast_path_keeps_only_the_existing_dependency_free_guidance_check():
    steps = workflow()["jobs"]["changes"]["steps"]
    guidance, = [s for s in steps if "pytest --noconftest" in s.get("run", "")]
    assert guidance["if"] == "steps.scope.outputs.docs_only == 'true'"
    assert guidance["env"] == {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    assert guidance["run"].splitlines() == [
        "python -m pip install --disable-pip-version-check pytest==9.0.3",
        "python -m pytest --noconftest -p no:cacheprovider -c /dev/null -q tests/test_repository_guidance.py",
    ]


@pytest.mark.parametrize("path,docs", [
    ("docs/guide.md", True),
    (".github/PULL_REQUEST_TEMPLATE.md", True),
    ("ui/src/App.tsx", False),
    ("ios/Avibe/NavigationPolicy.swift", False),
    ("tests/fixtures/device_channel_wire/redeem.json", False),
    ("scripts/ci_scope.py", False),
    ("unknown/input", False),
    ("storage/alembic/env.py", False),
])
def test_real_scope_cli_routes_docs_and_non_ios_pr_checks_from_the_same_git_diff(tmp_path, path, docs):
    from tests.test_ci_docs_only import make_repo, synthetic_pr, writes

    repo = make_repo(tmp_path / "repo")
    event, sha = synthetic_pr(repo, writes(path))
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event))
    output = tmp_path / "output"
    env = {**os.environ, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/1/merge",
           "GITHUB_EVENT_PATH": str(event_file), "GITHUB_SHA": sha, "GITHUB_OUTPUT": str(output)}
    command = [sys.executable, str(ROOT / "scripts/ci_scope.py")]
    result = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    plan = json.loads(outputs["plan"])
    assert plan["docs_only"] is docs and outputs["docs_only"] == str(docs).lower()
    assert "ios-shell" not in plan["jobs"]
    assert "advisory_ios" not in outputs and outputs["portfolio"] == "false"
    output.unlink()
    enabled = {**env, "FAST_PR_ENABLED": "true", "RUNNER_TEMP": str(tmp_path)}
    result = subprocess.run(command, cwd=repo, env=enabled, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    routed = dict(line.split("=", 1) for line in output.read_text().splitlines())
    from scripts.ci_fast_pr import LINUX
    extras = {
        "storage/alembic/env.py": {"install-upgrade-shards", "macos-native-checks"},
        "scripts/ci_scope.py": {"manifest-consistency"},
        "ui/src/App.tsx": set(),  # UI domain runs ui-checks, ui-tests, and build-linux-artifacts (mobile bundle).
        "ios/Avibe/NavigationPolicy.swift": set(),  # iOS simulator runs only via trusted manual ios-gate.yml.
    }.get(path, set())
    expected_linux = {
        "ui/src/App.tsx": {"ui-checks", "ui-tests", "build-linux-artifacts"},
        "ios/Avibe/NavigationPolicy.swift": {"unit-test-shards"},
        "tests/fixtures/device_channel_wire/redeem.json": {"ruff", "unit-test-shards", "ui-checks", "ui-tests"},
        "storage/alembic/env.py": {"ruff", "unit-test-shards", "migration-release-guard", "build-linux-artifacts"},
    }.get(path, LINUX)
    expected_dispatch = set() if docs else expected_linux | extras
    assert routed["portfolio"] == "true" and routed["sensitive"] == str(bool(extras)).lower()
    assert routed["docs_only"] == str(docs).lower()
    assert {k for k, v in json.loads(routed["dispatch_jobs"]).items() if v == "run"} == expected_dispatch
    assert json.loads(routed["unit_shards"]) == list(range(12))
    assert json.loads(routed["unit_total"]) == [12]
    assert routed["ui_test_mode"] == "full"
    assert json.loads(routed["ui_test_shards"]) == [1, 2, 3]
    assert json.loads(routed["ui_test_selected_files"]) == []
    assert json.loads(routed["unit_python"]) == ["3.12"]
    assert "advisory_ios" not in routed
    assert "ios_fast_native" not in routed
    assert "native_path_receipt" not in routed


@pytest.mark.parametrize("with_tests", [True, False])
def test_ui_python_fallback_selects_vitest_guard_for_pr7498(tmp_path, with_tests):
    from tests.test_ci_docs_only import make_repo, synthetic_pr, writes

    paths = ["ui/src/components/workbench/TerminalView.tsx", "ui/src/lib/native.ts", "ui/src/lib/pageConnections.ts"]
    if with_tests:
        paths.extend([
            "ui/src/components/workbench/TerminalView.directTransport.test.tsx",
            "ui/src/lib/native.directWindow.test.ts",
            "ui/src/lib/native.holdUntilAnswered.test.ts",
            "ui/src/lib/pageConnections.test.ts",
            "ui/src/lib/pageWriteHoldInventory.test.ts",
            "ui/src/lib/pageWriteUnderWay.test.ts",
        ])
    repo = make_repo(tmp_path / "repo")
    event, sha = synthetic_pr(repo, writes(*paths))
    payload, output = tmp_path / "event.json", tmp_path / "output"
    payload.write_text(json.dumps(event))
    env = {**os.environ, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7498/merge",
           "GITHUB_EVENT_PATH": str(payload), "GITHUB_SHA": sha, "GITHUB_OUTPUT": str(output), "FAST_PR_ENABLED": "true"}
    subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, check=True)
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    jobs = json.loads(outputs["dispatch_jobs"])
    assert jobs["ui-checks"] == "run" and jobs["unit-test-shards"] == "skip"
    assert outputs.get("ui_vitest_guard", "") == ("tests/test_ci_ui_vitest_tia.py" if with_tests else "")


def test_native_path_receipt_helper_rejects_mismatched_checkout_or_paths(tmp_path):
    from scripts.ci_fast_pr import native_path_receipt
    from scripts.ci_native_pr_tests import verified_merge_paths
    from tests.test_ci_docs_only import make_repo, synthetic_pr, write

    path = "ios/Avibe/NavigationPolicy.swift"
    cases = []
    for name in ("first", "second"):
        repo = make_repo(tmp_path / name)
        event, merge = synthetic_pr(repo, lambda root: write(root, path, f"// {name}\n"))
        cases.append((repo, event, merge))
    repo, event, merge = cases[0]
    other, _, other_merge = cases[1]
    assert merge != other_merge
    receipt = native_path_receipt(merge, (path,))
    assert verified_merge_paths(repo, receipt) == (event["pull_request"]["base"]["sha"], (path,))
    with pytest.raises(ValueError, match="do not match"):
        verified_merge_paths(other, receipt)
    for stale in ("", native_path_receipt("1" * 40, (path,)), native_path_receipt(merge, ("wrong/path",))):
        with pytest.raises(ValueError, match="do not match"):
            verified_merge_paths(repo, stale)


def test_ios_gate_and_nightly_browser_workflow_changes_trigger_manifest_consistency_without_simulator(tmp_path):
    from scripts.ci_fast_pr import LINUX, selected

    for path in (
        ".github/workflows/ios-gate.yml",
        ".github/workflows/model-hub-ui-regression.yml",
        "scripts/ios_candidate_proof.py",
        "scripts/testflight_source_gate.py",
    ):
        assert selected(scope(path)) == ({"shared"}, LINUX | {"manifest-consistency"}), path
    # Pure iOS Swift edits no longer dispatch a PR simulator job; Python iOS contract tests still run.
    groups, jobs = selected(scope("ios/Avibe/NavigationPolicy.swift"))
    assert groups == set() and jobs == {"unit-test-shards"}


@pytest.mark.parametrize("path", ["vibe/ui_network_access.py", "tests/test_ui_listener_lifecycle.py"])
def test_native_ui_listener_changes_run_on_all_three_operating_systems(path):
    sc = scope(path)
    jobs = make_plan("PR", sc)["jobs"]
    assert all(jobs[job] == "run" for job in ("unit-test-shards", "install-upgrade-shards", "macos-native-checks", "windows-control-ipc"))
    checks, targets = macos_native_plan("PR", sc, dispatch=jobs, portfolio=False)
    assert checks == {"lifecycle": "skip", "web_fetch": "skip", "installer": "run"}
    assert targets == ["macos-15"]
    for job in ("macos-native-checks", "windows-control-ipc"):
        assert any("tests/test_ui_listener_lifecycle.py" in step.get("run", "") for step in workflow()["jobs"][job]["steps"])


@pytest.mark.parametrize("path", ["vibe/ui_server.py", "vibe/desktop_runtime.py"])
def test_listener_consumers_alone_do_not_trigger_install_regressions(path):
    assert make_plan("PR", scope(path))["jobs"]["install-upgrade-shards"] == "skip"


@pytest.mark.parametrize('paths,expected_groups,expected_extra', [
    (('desktop/src-tauri/src/direct/offer.rs', 'desktop/src-tauri/tests/direct/cross_network.rs'), {'desktop'}, {'desktop-shell'}),
    (('desktop/src-tauri/src/direct/shell_windows.rs', 'desktop/src-tauri/src/lib.rs'), {'desktop'}, {'desktop-shell'}),
    (('desktop/new-product-area/new-file.rs',), {'desktop'}, {'desktop-shell'}),
    (('.github/workflows/desktop-shell.yml',), {'desktop', 'shared'}, {'desktop-shell', 'manifest-consistency'}),
])
def test_desktop_directory_requires_desktop_shell_only_beyond_linux(paths, expected_groups, expected_extra):
    from scripts.ci_fast_pr import LINUX, selected

    groups, jobs = selected(scope(*paths))
    assert groups == expected_groups
    assert jobs - LINUX == expected_extra
    assert 'desktop-shell' in workflow()['jobs']['sensitive-proof']['needs']


def test_portfolio_unions_mixed_sensitive_paths_and_ordinary_unknown_paths():
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope('unknown/area', 'docs/guide.md')) == (set(), LINUX)
    groups, jobs = selected(scope('core/auth.py', 'storage/alembic/env.py', 'uv.lock'))
    assert groups == {'identity', 'migration', 'shared'}
    assert jobs == LINUX | {'ui-browser-checks', 'windows-control-ipc', 'install-upgrade-shards', 'macos-native-checks', 'manifest-consistency'}
    rename = scope_of([('D', '100644', '000000', 'storage/vault_policy.py'), ('A', '000000', '100644', 'docs/b.md')], True)
    assert 'vault' in selected(rename)[0]
    with pytest.raises(ValueError):
        selected(full('unknown diff', False))


@pytest.mark.parametrize('path,group,proof', [
    ('vibe/model_hub_runtime/cliproxyapi_manifest.json', 'engine-wire', 'model-hub-hosted-wire'),
    ('core/control_ipc.py', 'identity', 'windows-control-ipc'),
    ('core/private_fs.py', 'identity', 'windows-control-ipc'),
    ('tests/test_control_ipc.py', 'identity', 'windows-control-ipc'),
    ('scripts/desktop_release.py', 'desktop', 'desktop-shell'),
    ('ui/src/components/workbench/Composer.tsx', 'desktop', 'desktop-shell'),
    ('ui/src/components/workbench/MentionEditor.tsx', 'desktop', 'desktop-shell'),
    ('ui/src/components/voice/ComposerHold.tsx', 'desktop', 'desktop-shell'),
    ('ui/e2e/voice-shortcut/fixture.tsx', 'desktop', 'desktop-shell'),
    ('storage/compatibility.py', 'migration', 'install-upgrade-shards'),
])
def test_indirect_sensitive_inputs_require_the_consuming_producer(path, group, proof):
    from scripts.ci_fast_pr import selected

    # Once a real admission boundary is touched, the old producer policy
    # still sees all paths, including indirect inputs that no longer admit alone.
    groups, jobs = selected(scope(path, 'vibe/binding_admission.py'))
    assert group in groups and proof in jobs
    assert proof in workflow()['jobs']['sensitive-proof']['needs']


IDENTITY_PRODUCERS = {'ui-browser-checks', 'windows-control-ipc'}


@pytest.mark.parametrize('path', [
    'vibe/binding_admission.py', 'vibe/personal_claims.py', 'core/agent_auth_service.py',
    'vibe/ui_server.py', 'vibe/authorization.py', 'vibe/remote_access.py',
    'storage/resource_access_service.py', 'storage/remote_access_authorization_service.py',
    'vibe/account_session_revoke.py', 'vibe/account_signout_worker.py', 'vibe/device_metadata.py',
    'storage/device_registry.py', 'storage/device_account_signout.py', 'storage/device_activity.py',
    'storage/device_health_owner_checks.py',
    'vibe/ui_compat.py', 'vibe/declared_proxy.py', 'vibe/direct_ingress.py', 'vibe/network_position.py', 'vibe/instance_address.py',
    'storage/lock.py', 'storage/db.py', 'storage/models.py',
    'config/atomic_io.py',
])
def test_interactive_admission_path_alone_requires_both_identity_producers(path):
    from scripts.ci_fast_pr import LINUX, selected

    service_start_overlap = {'vibe/ui_server.py', 'storage/db.py'}
    expected_groups = {'identity', 'windows-service-start'} if path in service_start_overlap else {'identity'}
    expected_extra = IDENTITY_PRODUCERS | ({'windows-model-hub'} if path in service_start_overlap else set())
    groups, jobs = selected(scope(path))
    assert groups == expected_groups
    assert jobs - LINUX == expected_extra
    assert {'ruff', 'unit-test-shards', 'build-linux-artifacts'} <= jobs


@pytest.mark.parametrize('path', [
    'docs/vibe/remote_access.py', 'docs/plans/authorization.md', 'storage/unrelated.py', 'vibe/login_path.py',
])
def test_unrelated_paths_do_not_admit_identity_by_name(path):
    from scripts.ci_fast_pr import LINUX, selected

    groups, jobs = selected(scope(path))
    assert groups == set()
    assert jobs - LINUX == set()
    assert 'unit-test-shards' in jobs


@pytest.mark.parametrize('paths', [
    ('scripts/ci_manifest_guard.py',),
    ('tests/test_ci_manifest_guard.py',),
    ('scripts/desktop_gate/tests/fixtures/record_malformed.json',),
    ('scripts/desktop_gate/tests/fixtures/record_malformed.json', 'scripts/desktop_gate/tests/test_gate_parse.py'),
    ('scripts/desktop_gate/tests/fixtures/new_case.yaml',),
])
def test_manifest_guard_inputs_run_the_named_manifest_job_only(paths):
    from scripts.ci_fast_pr import LINUX, selected

    groups, jobs = selected(scope(*paths))
    assert groups == {'shared'}
    assert jobs - LINUX == {'manifest-consistency'}
    assert 'unit-test-shards' in jobs
    assert 'manifest-consistency' in workflow()['jobs']['sensitive-proof']['needs']


def test_text_fixtures_beside_desktop_gate_do_not_run_the_manifest_job():
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope('scripts/desktop_gate/tests/fixtures/xattr_quarantine.txt')) == (set(), LINUX)


def test_admission_unions_with_other_named_proofs():
    from scripts.ci_fast_pr import LINUX, selected

    groups_a, jobs_a = selected(scope('vibe/account_signout_worker.py', 'storage/device_health_owner_checks.py'))
    assert groups_a == {'identity'}
    assert jobs_a - LINUX == IDENTITY_PRODUCERS
    assert {'ruff', 'unit-test-shards', 'migration-release-guard', 'build-linux-artifacts'} <= jobs_a

    groups_b, jobs_b = selected(scope('storage/db.py', 'storage/alembic/env.py', 'desktop/src-tauri/src/lib.rs'))
    assert groups_b == {'identity', 'migration', 'desktop', 'windows-service-start'}
    assert jobs_b - LINUX == IDENTITY_PRODUCERS | {'install-upgrade-shards', 'macos-native-checks', 'desktop-shell', 'windows-model-hub'}
    assert {'ruff', 'unit-test-shards', 'migration-release-guard', 'build-linux-artifacts'} <= jobs_b


def test_4608_merge_paths_require_real_identity_results_without_marker(tmp_path):
    from scripts.ci_fast_pr import LINUX
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write, writes

    # Exact first-parent diff of 92b183478abbd140d5791cdd1a1801d67a5f3469.
    # Only test_device_instance_pool.py was added; every other file was modified.
    modified = (
        'config/v2_config.py', 'core/handlers/device_discovery.py', 'core/handlers/device_schedule.py',
        'core/handlers/device_schedule_recovery.py', 'core/handlers/devices.py',
        'docs/plans/device-channel-admission-amendment.md', 'docs/plans/device-channel.md',
        'docs/plans/issue-4389-health-owner-subject.md', 'storage/db.py', 'storage/device_link_read_proof.py',
        'storage/mobile_read_proof.py', 'storage/remote_access_authorization_service.py', 'tests/device_channel_fixture.py',
        'tests/scenarios/auth_setup/catalog.yaml', 'tests/scenarios/auth_setup/test_auth_setup_scenarios.py',
        'tests/test_device_channel_schedule_flow.py', 'tests/test_device_channel_service.py',
        'tests/test_device_link_read_proof.py', 'vibe/remote_access.py',
    )
    repo = make_repo(tmp_path / 'repo')
    for path in modified:
        write(repo, path)
    commit(repo)
    event, sha = synthetic_pr(repo, writes(*modified, 'tests/test_device_instance_pool.py'))
    payload, output = tmp_path / 'event.json', tmp_path / 'scope.out'
    payload.write_text(json.dumps(event))
    env = {**os.environ, 'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_SHA': sha,
           'GITHUB_EVENT_PATH': str(payload), 'GITHUB_OUTPUT': str(output), 'FAST_PR_ENABLED': 'true'}
    subprocess.run([sys.executable, str(ROOT / 'scripts/ci_scope.py')], cwd=repo, env=env, check=True)
    outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
    assert outputs['portfolio'] == outputs['sensitive'] == 'true'
    dispatch = json.loads(outputs['dispatch_jobs'])
    snapshot_producers = IDENTITY_PRODUCERS | {'windows-model-hub'}  # config/v2_config.py
    ran = {job for job, route in dispatch.items() if route == 'run'}
    assert ran - LINUX == snapshot_producers
    assert {'ruff', 'unit-test-shards', 'migration-release-guard', 'build-linux-artifacts'} <= ran

    gate = workflow()['jobs']['sensitive-proof']
    assert gate['if'] == (
        "always() && (github.event_name == 'pull_request' || github.event_name == 'merge_group') && "
        "(needs.changes.outputs.portfolio != 'true' || needs.changes.outputs.sensitive == 'true')"
    )
    step = next(s for s in gate['steps'] if s.get('env', {}).get('NEEDS_JSON'))
    interpreter, *args = step['run'].split()
    assert interpreter == 'python3'
    needs = {job: {'result': 'success' if dispatch.get(job) == 'run' else 'skipped'} for job in gate['needs']}
    needs['changes'] = {'result': 'success', 'outputs': outputs}

    def check(results):
        return subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True,
                              env={**env, 'NEEDS_JSON': json.dumps(results)})

    assert check(needs).returncode == 0
    for job in snapshot_producers:
        assert job in gate['needs']
        for status in ('skipped', 'failure'):
            bad = check({**needs, job: {'result': status}})
            assert bad.returncode == 1 and f'{job}: {status} (expected success)' in bad.stdout
        missing = check({k: v for k, v in needs.items() if k != job})
        assert missing.returncode == 1 and 'Missing or unexpected gate dependencies' in missing.stdout


def test_named_files_and_manual_request_select_real_proofs():
    from scripts.ci_fast_pr import EXTRA, LINUX, selected
    from scripts.ci_targeted_paths import BOUNDARIES

    for paths in BOUNDARIES.values():
        for path in paths:
            assert (ROOT / path).is_file()
            assert selected(scope(path))[1] - LINUX, path
    g, j = selected(scope('vibe/model_hub_runtime/cliproxyapi_manifest.json'))
    assert g == {'engine-wire'} and j - LINUX == {'model-hub-hosted-wire'} and {'ruff', 'unit-test-shards'} <= j
    assert selected(scope('ui/src/components/update/versions.ts'))[1] - LINUX == {'desktop-shell'}
    assert selected(scope('patches/model-hub-engine-channel.json')) == ({'shared'}, LINUX | {'manifest-consistency'})
    assert selected(scope('storage/alembic/versions/new_revision.py'))[1] - LINUX == {'install-upgrade-shards', 'macos-native-checks', 'windows-model-hub'}
    assert selected(scope('ios/AvibeTests/MobileOnboardingTests.swift', 'ui/thread_bootstrap.ts'))[1] == LINUX
    marker = '.github/request-sensitive-checks.md'
    assert selected(scope(marker))[1] == LINUX | EXTRA
    assert selected(scope(marker, 'config/v2_config.py'))[1] == LINUX | EXTRA | {'windows-model-hub'}
    g_cfg, j_cfg = selected(scope('config/v2_config.py'))
    assert g_cfg == {'identity', 'windows-config'} and j_cfg - LINUX == IDENTITY_PRODUCERS | {'windows-model-hub'}
    g_db, j_db = selected(scope('core/live_database_files.py'))
    assert g_db == {'windows-file-kinds'} and j_db - LINUX == {'windows-agent'}
    g_snap, j_snap = selected(scope('tests/test_config_snapshots.py'))
    assert g_snap == {'windows-config'} and j_snap - LINUX == {'windows-model-hub'}


@pytest.mark.parametrize('path', [
    'storage/device_verified_image.py', 'storage/device_cutover.py', 'storage/device_cutover_admission.py',
    'storage/device_empty_move.py', 'vibe/device_cutover_handoff.py', 'vibe/device_cutover_processes.py',
    'tests/e2e/test_model_hub_service_acceptance.py',
])
def test_device_start_selects_installed_windows_service_proof(path):
    from scripts.ci_fast_pr import selected

    groups, jobs = selected(scope(path))
    assert 'windows-device-start' in groups and 'windows-model-hub' in jobs
    assert 'windows-agent' not in jobs


def test_device_registry_alone_does_not_select_installed_windows_service_proof():
    from scripts.ci_fast_pr import selected

    groups, jobs = selected(scope('storage/device_registry.py'))
    assert 'windows-device-start' not in groups and 'windows-model-hub' not in jobs


def test_file_tools_and_browser_paths_select_windows_agent_additively():
    from scripts.ci_fast_pr import EXTRA, LINUX, PROOFS, WINDOWS_AGENT_PATHS, selected

    assert 'windows-agent' in workflow()['jobs']['sensitive-proof']['needs']
    for path in WINDOWS_AGENT_PATHS:
        assert (ROOT / path).is_file(), path
        groups, jobs = selected(scope(path))
        assert 'windows-file-kinds' in groups and 'windows-agent' in jobs, path
    # #4663 touched file tools, file browser, live DB guard, and their tests.
    pr_4663_paths = (
        'core/agent_core/tools/write.py',
        'core/file_browser_service.py',
        'core/live_database_files.py',
        'tests/agent_core/tools/test_database_file_reads.py',
        'tests/test_file_browser_backend.py',
        'tests/test_file_browser_database_reads.py',
    )
    g_4663, j_4663 = selected(scope(*pr_4663_paths))
    assert g_4663 == {'windows-file-kinds'} and j_4663 - LINUX == {'windows-agent'} and {'ruff', 'unit-test-shards'} <= j_4663
    # Job retention and recovery can fail on Windows even when the POSIX suite passes.
    for path in ('core/agent_core/tools/jobs.py', 'tests/agent_core/tools/test_jobs_retention.py'):
        g_j, j_j = selected(scope(path))
        assert g_j == {'windows-file-kinds'} and j_j - LINUX == {'windows-agent'}
    for path in ('core/process_isolation.py', 'modules/agents/acp/child_owner.py',
                 'modules/agents/acp/client.py', 'tests/test_configured_child_owner.py'):
        assert 'windows-agent' in selected(scope(path))[1], path
    host_steps = workflow()['jobs']['windows-agent']['steps']
    assert any('tests/test_configured_child_owner.py' in step.get('run', '') for step in host_steps)
    assert any(
        'tests/agent_core/tools/test_jobs_windows.py' in step.get('run', '')
        and 'tests/agent_core/tools/test_jobs_retention.py' in step.get('run', '')
        for step in host_steps
    )
    g_wf, j_wf = selected(scope('core/agent_core/tools/windows_files.py'))
    assert g_wf == {'identity', 'windows-file-kinds'} and j_wf - LINUX == IDENTITY_PRODUCERS | {'windows-agent'}
    marker = '.github/request-sensitive-checks.md'
    assert selected(scope(marker, 'core/agent_core/tools/write.py')) == (
        set(PROOFS) | {'windows-file-kinds'}, set(LINUX | EXTRA | {'windows-agent'}),
    )


def test_upgrade_and_restart_paths_select_install_and_windows_smoke_additively():
    from scripts.ci_fast_pr import LINUX, selected
    from scripts.ci_targeted_paths import BOUNDARIES

    install_producers = {'install-upgrade-shards', 'macos-native-checks', 'windows-install-smoke-runners'}
    for path in BOUNDARIES['upgrade-runtime']:
        assert (ROOT / path).is_file(), path
        groups, jobs = selected(scope(path))
        assert 'install' in groups and install_producers <= jobs and 'build-linux-artifacts' in jobs, path
        plan = make_plan('PR', scope(path))['jobs']
        assert all(plan[job] == 'run' for job in install_producers), path
    g_rt, j_rt = selected(scope('vibe/runtime.py'))
    assert g_rt == {'identity', 'install', 'windows-service-start'}
    assert j_rt - LINUX == IDENTITY_PRODUCERS | install_producers | {'windows-model-hub'}
    for path in ('vibe/restart_supervisor.py', 'vibe/upgrade.py'):
        g_u, j_u = selected(scope(path))
        assert g_u == {'install', 'windows-service-start'}
        assert j_u - LINUX == install_producers | {'windows-model-hub'}, path
    for path in ('vibe/restart_state.py', 'core/install_integrity.py',
                 'scripts/python315_install_regression.py', 'scripts/windows_launcher_upgrade_regression.py',
                 'tests/test_restart_supervisor.py', 'tests/test_python315_install_regression.py'):
        g_i, j_i = selected(scope(path))
        assert g_i == {'install'} and j_i - LINUX == install_producers, path
    # vibe/cli.py stays off install-upgrade/windows-install-smoke-runners while
    # still requiring the Windows installed-service acceptance check.
    g_cli, j_cli = selected(scope('vibe/cli.py'))
    assert g_cli == {'windows-service-start'} and j_cli - LINUX == {'windows-model-hub'}
    # Broad API entrypoint stays off the heavy PR matrix; master's full run covers it.
    g_api, j_api = selected(scope('vibe/api.py'))
    assert g_api == set() and j_api - LINUX == set() and {'ruff', 'unit-test-shards'} <= j_api


def test_sensitive_request_markers_match_legacy_and_single_level_directory_additively():
    from scripts.ci_fast_pr import EXTRA, LINUX, PROOFS, selected

    legacy = '.github/request-sensitive-checks.md'
    scoped = '.github/sensitive-requests/pr-123.md'
    slugged = '.github/sensitive-requests/fix-auth-race.md'
    expected_standard = (set(PROOFS), set(LINUX | EXTRA))
    expected_windows_config = (set(PROOFS) | {'windows-config'}, set(LINUX | EXTRA | {'windows-model-hub'}))

    assert selected(scope(legacy)) == expected_standard
    assert selected(scope(scoped)) == expected_standard
    assert selected(scope(slugged)) == expected_standard
    assert selected(scope('core/unrelated.py', scoped)) == expected_standard
    assert selected(scope(legacy, scoped)) == expected_standard
    assert selected(scope(legacy, scoped, slugged)) == expected_standard

    for config_path in ('config/v2_config.py', 'tests/test_config_snapshots.py'):
        assert selected(scope(legacy, config_path)) == expected_windows_config
        assert selected(scope(scoped, config_path)) == expected_windows_config
        assert selected(scope(legacy, scoped, config_path)) == expected_windows_config


@pytest.mark.parametrize("path", [
    "uv.lock", "pyproject.toml", "desktop/runtime-sources.json",
    "desktop/scripts/build-runtime-bundle.py", "desktop/scripts/acceptance-runtime-layout.json",
])
def test_acceptance_wheel_layout_inputs_require_manifest_guard(path):
    from scripts.ci_fast_pr import selected

    # Test a one-file PR so that another changed file cannot mask a routing gap.
    _, jobs = selected(scope(path))
    assert "manifest-consistency" in jobs


@pytest.mark.parametrize('path', [
    '.github/sensitive-requests/sub/pr-123.md',
    '.github/sensitive-requests/a/b/pr-123.md',
    '.github/sensitive-requests/pr-123.txt',
    '.github/sensitive-requests/pr-123.md.bak',
    '.github/sensitive-requests/pr-123.MD',
    '.github/sensitive-requests/.md',
    '.github/sensitive-requests/..md',
    '.github/sensitive-requests/.hidden.md',
    '.github/sensitive-requests-extra/pr-123.md',
    '.github/request-sensitive-checks.md.bak',
    'docs/.github/sensitive-requests/pr-123.md',
])
def test_non_matching_or_nested_sensitive_request_paths_do_not_select_all_proofs(path):
    from scripts.ci_fast_pr import LINUX, selected

    g, j = selected(scope(path))
    assert g == set() and j - LINUX == set() and j <= LINUX
    g_w, j_w = selected(scope(path, 'tests/test_config_snapshots.py'))
    assert g_w == {'windows-config'} and j_w - LINUX == {'windows-model-hub'}


def test_base_sensitive_request_files_do_not_trigger_other_prs_and_parallel_files_merge_cleanly(tmp_path):
    from scripts.ci_fast_pr import EXTRA, LINUX
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write, writes

    def make_base_repo(path):
        repo = make_repo(path)
        write(repo, '.github/request-sensitive-checks.md', 'old request\n')
        write(repo, '.github/sensitive-requests/pr-999.md', 'another PR request\n')
        write(repo, 'core/unrelated.py', 'x = 1\n')
        write(repo, 'tests/test_config_snapshots.py', 'y = 1\n')
        return repo, commit(repo)

    def run_scope(repo, event, sha, name):
        payload = tmp_path / f'{name}-event.json'
        output = tmp_path / f'{name}-scope.out'
        payload.write_text(json.dumps(event))
        env = {**os.environ, 'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_REF': 'refs/pull/1/merge',
               'GITHUB_EVENT_PATH': str(payload), 'GITHUB_SHA': sha, 'GITHUB_OUTPUT': str(output),
               'FAST_PR_ENABLED': 'true'}
        subprocess.run([sys.executable, str(ROOT / 'scripts/ci_scope.py')], cwd=repo, env=env, check=True)
        outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
        dispatch = {k for k, v in json.loads(outputs['dispatch_jobs']).items() if v == 'run'}
        return outputs, dispatch

    # Ordinary PR: untouched marker files already on base must not select sensitive proofs.
    repo_ordinary, _ = make_base_repo(tmp_path / 'ordinary')
    event_ordinary, sha_ordinary = synthetic_pr(repo_ordinary, writes('core/unrelated.py'))
    out_ordinary, jobs_ordinary = run_scope(repo_ordinary, event_ordinary, sha_ordinary, 'ordinary')
    assert out_ordinary['portfolio'] == 'true' and out_ordinary['sensitive'] == 'false'
    assert jobs_ordinary == {'ruff', 'unit-test-shards'}

    # Windows-config PR: selects only its own additive windows-config proof, not all EXTRA.
    repo_win, _ = make_base_repo(tmp_path / 'win-config')
    event_win, sha_win = synthetic_pr(repo_win, writes('tests/test_config_snapshots.py'))
    out_win, jobs_win = run_scope(repo_win, event_win, sha_win, 'win-config')
    assert out_win['portfolio'] == 'true' and out_win['sensitive'] == 'true'
    assert jobs_win - LINUX == {'windows-model-hub'}
    assert {'ruff', 'unit-test-shards', 'build-linux-artifacts'} <= jobs_win

    # Per-PR request file added in this PR's diff selects the full sensitive portfolio.
    repo_req, _ = make_base_repo(tmp_path / 'requested')
    event_req, sha_req = synthetic_pr(
        repo_req,
        lambda root: (write(root, 'core/unrelated.py', 'x = 2\n'),
                      write(root, '.github/sensitive-requests/pr-1000.md', 'need native proofs\n')),
    )
    out_req, jobs_req = run_scope(repo_req, event_req, sha_req, 'requested')
    assert out_req['portfolio'] == 'true' and out_req['sensitive'] == 'true'
    assert jobs_req == LINUX | EXTRA

    # Two parallel branches adding distinct per-PR request files merge without conflict.
    repo_merge, base = make_base_repo(tmp_path / 'merge-check')
    subprocess.run(['git', 'checkout', '-q', '-b', 'branch-a', base], cwd=repo_merge, check=True)
    write(repo_merge, '.github/sensitive-requests/pr-1001.md', 'branch a\n')
    commit(repo_merge)
    subprocess.run(['git', 'checkout', '-q', '-b', 'branch-b', base], cwd=repo_merge, check=True)
    write(repo_merge, '.github/sensitive-requests/pr-1002.md', 'branch b\n')
    commit(repo_merge)
    merge_tree = subprocess.run(
        ['git', 'merge-tree', '--write-tree', 'branch-a', 'branch-b'],
        cwd=repo_merge, capture_output=True, text=True,
    )
    assert merge_tree.returncode == 0, merge_tree.stdout + merge_tree.stderr


@pytest.mark.parametrize('path,expected_groups,expected_extra', [
    ('ios/Avibe/DirectPathController.swift', set(), set()),
    ('ios/AvibeTests/LiveActivityTests.swift', set(), set()),
    ('.github/workflows/ios-gate.yml', {'shared'}, {'manifest-consistency'}),
    ('ui/src/lib/native.ts', set(), set()),
    ('ui/src/mobile/bridge.ts', set(), set()),
    ('packaging/iroh-apple/release.json', set(), set()),
    ('tests/fixtures/live_activity/contract_vectors.json', set(), set()),
    ('scripts/cargo_notices.py', set(), set()),
    ('tests/fixtures/system_schedule_contract_vectors.json', set(), set()),
    ('tests/fixtures/device_channel_wire/redeem.json', set(), set()),
])
def test_ios_paths_use_linux_floor_and_manifest_guard_without_pr_simulator(path, expected_groups, expected_extra):
    from scripts.ci_fast_pr import LINUX, selected

    groups, jobs = selected(scope(path))
    assert groups == expected_groups
    assert jobs - LINUX == expected_extra
    assert jobs & LINUX
    assert 'ios-shell' not in workflow()['jobs']['sensitive-proof']['needs']


@pytest.mark.parametrize('path', [
    'ui/src/components/MobileChrome.tsx', 'ui/mobile.html', 'ui/package-lock.json',
    'ui/scripts/bundleNotices.mjs', 'ui/vite.mobile.config.ts',
])
def test_ui_bundle_inputs_are_built_on_linux_without_the_simulator(path):
    from scripts.ci_fast_pr import LINUX, selected

    groups, jobs = selected(scope(path))
    assert groups == set() and jobs - LINUX == set()
    assert {'ui-checks', 'ui-tests', 'build-linux-artifacts'} <= jobs
    job = workflow()['jobs']['build-linux-artifacts']
    assert 'build-linux-artifacts' in LINUX and job['runs-on'] == 'ubuntu-latest'
    assert any('npm run build:mobile' in s.get('run', '') for s in job['steps'])
    assert 'tsc -b' in json.loads((ROOT / 'ui/package.json').read_text())['scripts']['build:mobile']


@pytest.mark.parametrize('gate', ['fast-gate', 'sensitive-proof'])
def test_portfolio_aggregate_rejects_missing_cancelled_skipped_or_red(gate):
    from scripts.ci_fast_pr import LINUX, EXTRA, verify

    jobs = LINUX if gate == 'fast-gate' else EXTRA | {'windows-model-hub', 'windows-agent'}
    dispatch = dict.fromkeys(jobs, 'run')
    needs = {name: {'result': 'success'} for name in jobs}
    if gate == 'fast-gate':
        needs['ui-browser-targeted'] = {'result': 'skipped'}
        needs['desktop-clippy'] = {'result': 'skipped'}
    if gate == 'sensitive-proof':
        needs.update({name: {'result': 'skipped'} for name in GATES})
    needs['changes'] = {
        'result': 'success',
        'outputs': {
            'portfolio': 'true',
            'dispatch_jobs': json.dumps(dispatch),
            'unit_shards': json.dumps(unit_shards(True)),
            'unit_total': json.dumps([len(unit_shards(True))]),
            'unit_python': json.dumps(unit_python_versions('PR')),
            'ui_test_mode': 'full',
            'ui_test_shards': json.dumps(ui_test_shards(True, mode='PR')),
            'ui_test_selected_files': '[]',
            'ui_browser_targeted_mode': 'skip',
            'ui_browser_targeted_specs': '[]',
            'desktop_clippy': 'skip',
            'macos_native_checks': json.dumps({'lifecycle': 'skip', 'web_fetch': 'skip', 'installer': 'run'}),
            'macos_native_targets': json.dumps(['macos-15']),
        },
    }
    assert set(workflow()['jobs'][gate]['needs']) == set(needs)
    verify(gate, needs)
    for status in ('failure', 'cancelled', 'skipped', ''):
        with pytest.raises(ValueError):
            verify(gate, {**needs, min(jobs): {'result': status}})
    with pytest.raises(ValueError):
        verify(gate, {k: v for k, v in needs.items() if k != min(jobs)})
    if gate == 'fast-gate':
        for key, bad_value in (
            ('unit_shards', json.dumps(list(range(11)))),
            ('unit_shards', json.dumps([0, *range(11)])),
            ('unit_total', json.dumps([8])),
            ('unit_python', json.dumps(['3.15'])),
            ('ui_test_shards', json.dumps([1, 2])),
            ('ui_test_shards', json.dumps([1, 1, 2])),
            ('ui_test_mode', 'partial'),
            ('ui_test_selected_files', json.dumps(['src/a.test.tsx'])),
        ):
            mutated = copy.deepcopy(needs)
            mutated['changes']['outputs'][key] = bad_value
            with pytest.raises(ValueError):
                verify(gate, mutated)


def test_check_results_never_accepts_absent_results():
    plan = make_plan("MG_THIN")
    assert check_results(plan, {}, ("unit-test-shards", "ui-checks"))


def test_native_lifecycle_harness_is_a_required_six_platform_pr_producer_not_qualification():
    jobs = workflow()["jobs"]
    job = jobs["model-hub-lifecycle-native"]
    macos = jobs["macos-native-checks"]
    matrix = job["strategy"]["matrix"]["include"]
    assert {item["engine_platform"] for item in matrix} == {
        "linux-amd64", "linux-arm64", "windows-amd64", "windows-arm64",
    }
    assert all(item["python_arch"] == "x64" for item in matrix if item["runner"].startswith("windows"))
    assert job["needs"] == "changes" and not job.get("continue-on-error")
    assert macos["needs"] == ["changes", "build-linux-artifacts"] and not macos.get("continue-on-error")
    assert macos["runs-on"] == '${{ fromJSON(\'{"macos-15":"macos-15","macos-15-intel":"macos-15-intel"}\')[matrix.target] }}'
    for candidate in (job, macos):
        scripts = "\n".join(step.get("run", "") for step in candidate["steps"])
        assert "git fetch --no-tags --depth=1 origin ea402b8bc3ab5f7f29cc85b28f22aed17544cc2d" in scripts
        for suffix in ("lifecycle", "admission", "consumers", "processes", "owner_crashes", "released_callers"):
            assert f"tests/test_model_hub_engine_{suffix}.py" in scripts
        assert "AVIBE_EXPECT_ENGINE_PLATFORM" in scripts
        assert "qualification" not in scripts and "workflow_dispatch" not in scripts
    assert "win-amd64" in "\n".join(step.get("run", "") for step in job["steps"])
    lifecycle_step = next(
        s for s in macos["steps"]
        if s.get("name") == "Exercise journal, admission, native owner death and released callers"
    )
    assert lifecycle_step["env"]["AVIBE_EXPECT_ENGINE_PLATFORM"] == "${{ matrix.target == 'macos-15' && 'darwin-arm64' || 'darwin-x64' }}"
    for path in ("vibe/model_hub_runtime/lifecycle.py", "core/managed_runtime.py", "tests/model_hub_owner_crash_driver.py"):
        sc = scope(path)
        plan_jobs = make_plan("PR", sc)["jobs"]
        assert plan_jobs["model-hub-lifecycle-native"] == "run"
        assert plan_jobs["macos-native-checks"] == "run"
        checks, targets = macos_native_plan("PR", sc, dispatch=plan_jobs, portfolio=False)
        assert checks["lifecycle"] == "run"
        assert targets == ["macos-15", "macos-15-intel"]


def test_desktop_bootstrap_build_graph_has_no_drift_and_wires_linux_ui_checks():
    from scripts.ci_desktop_bootstrap_paths import (
        DESKTOP_BOOTSTRAP_BUILD_FILES,
        DESKTOP_BOOTSTRAP_CI_FILES,
        check_desktop_bootstrap_graph_drift,
    )

    missing, stale = check_desktop_bootstrap_graph_drift(ROOT)
    assert missing == [], f"Desktop bootstrap build graph added untracked inputs: {missing}"
    assert stale == [], f"DESKTOP_BOOTSTRAP_BUILD_FILES has stale entries: {stale}"
    for path in DESKTOP_BOOTSTRAP_BUILD_FILES | DESKTOP_BOOTSTRAP_CI_FILES:
        assert (ROOT / path).is_file(), path

    desktop_scripts = json.loads((ROOT / "desktop/package.json").read_text(encoding="utf-8"))["scripts"]
    assert desktop_scripts["build"] == "tsc --noEmit && vite build && npm --prefix ../ui run build:desktop-account"

    data = workflow()
    assert data["jobs"]["changes"]["outputs"]["desktop_bootstrap"] == "${{ steps.scope.outputs.desktop_bootstrap }}"
    ui_checks = data["jobs"]["ui-checks"]
    assert ui_checks["runs-on"] == "ubuntu-latest"
    setup_node = next(s for s in ui_checks["steps"] if str(s.get("uses", "")).startswith("actions/setup-node@"))
    cache_paths = setup_node["with"]["cache-dependency-path"].splitlines()
    assert {"ui/package-lock.json", "desktop/package-lock.json"} <= {p.strip() for p in cache_paths}


def test_desktop_bootstrap_drift_guard_catches_future_edges_and_stale_entries(tmp_path):
    from scripts.ci_desktop_bootstrap_paths import (
        check_desktop_bootstrap_graph_drift,
        trace_desktop_bootstrap_build_graph,
    )

    def write_file(rel: str, content: str) -> None:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    write_file("desktop/package.json", "{}\n")
    write_file("desktop/package-lock.json", "{}\n")
    write_file(
        "desktop/tsconfig.json",
        json.dumps({
            "compilerOptions": {"paths": {"@/*": ["../ui/src/*"]}},
            "include": ["src", "vite.config.ts", "../ui/src/i18n/i18next.d.ts"],
        }),
    )
    write_file("desktop/vite.config.ts", "import cfg from '../ui/vite.desktop.config'\nexport default cfg\n")
    write_file("desktop/index.html", '<script type="module" src="/src/main.ts"></script>\n')
    write_file("desktop/account/index.html", '<script type="module" src="../src/account.tsx"></script>\n')
    write_file("desktop/src/main.ts", "import './styles.css'\n")
    write_file("desktop/src/styles.css", "@import '../../ui/src/desktop/bootstrap.css';\n")
    write_file("desktop/src/account.tsx", "import '../../ui/src/desktop/mount'\n")
    write_file("ui/package.json", "{}\n")
    write_file("ui/package-lock.json", "{}\n")
    write_file("ui/vite.desktop.config.ts", "export default {}\n")
    write_file("ui/src/i18n/i18next.d.ts", "export {}\n")
    write_file("ui/src/desktop/bootstrap.css", ".card {}\n")
    write_file("ui/src/desktop/mount.tsx", "export const ok = true\n")

    declared = frozenset({
        "desktop/index.html",
        "desktop/package-lock.json",
        "desktop/package.json",
        "desktop/tsconfig.json",
        "desktop/vite.config.ts",
        "ui/package-lock.json",
        "ui/package.json",
        "ui/src/desktop/bootstrap.css",
        "ui/src/desktop/mount.tsx",
        "ui/src/i18n/i18next.d.ts",
        "ui/vite.desktop.config.ts",
    })
    assert check_desktop_bootstrap_graph_drift(tmp_path, declared) == ([], [])

    # Future edge via tsconfig @/* alias + type import.
    write_file("ui/src/lib/newType.ts", "export type T = string\n")
    write_file("desktop/src/main.ts", "import type { T } from '@/lib/newType'\nimport './styles.css'\nexport type X = T\n")
    missing, stale = check_desktop_bootstrap_graph_drift(tmp_path, declared)
    assert missing == ["ui/src/lib/newType.ts"] and stale == []

    # Future edge via CSS @import.
    write_file("ui/src/desktop/tokens.css", ":root {}\n")
    write_file("ui/src/desktop/bootstrap.css", "@import './tokens.css';\n")
    missing, _ = check_desktop_bootstrap_graph_drift(tmp_path, declared)
    assert set(missing) == {"ui/src/lib/newType.ts", "ui/src/desktop/tokens.css"}

    # Stale entry when an existing import is removed.
    write_file("desktop/src/main.ts", "export const clean = 1\n")
    write_file("ui/src/desktop/bootstrap.css", ".card {}\n")
    missing, stale = check_desktop_bootstrap_graph_drift(tmp_path, declared)
    assert missing == [] and stale == ["ui/src/desktop/bootstrap.css"]

    # Unresolvable relative specifier fails loud rather than silently dropping edges.
    write_file("desktop/src/main.ts", "import '@/lib/doesNotExist'\n")
    with pytest.raises(ValueError, match="Unresolved local import"):
        trace_desktop_bootstrap_build_graph(tmp_path)


def test_desktop_bootstrap_catches_4733_regression_without_dispatching_native(tmp_path):
    from scripts.ci_desktop_bootstrap_paths import (
        desktop_bootstrap_route,
        matches_ui_root_vite_config_policy,
    )
    from scripts.ci_fast_pr import LINUX, selected
    from tests.test_ci_docs_only import make_repo, synthetic_pr, writes

    # Explicit root-level `ui/vite*.config.*` policy (distinct from traced imports).
    for matching_vite in (
        "ui/vite.config.ts",
        "ui/vite.mobile.config.ts",
        "ui/vite.desktop.config.ts",
        "ui/vite.future.config.mjs",
    ):
        assert matches_ui_root_vite_config_policy(matching_vite)
        assert desktop_bootstrap_route("PR", scope(matching_vite), desktop_shell_dispatched="skip") == "run"
    for non_matching_vite in (
        "ui/src/vite.config.ts",
        "ui/e2e/vite.config.ts",
        "ui/vite.ts",
        "ui/playwright.config.ts",
    ):
        assert not matches_ui_root_vite_config_policy(non_matching_vite)
        assert desktop_bootstrap_route("PR", scope(non_matching_vite), desktop_shell_dispatched="skip") == "skip"

    # Exact 4-file diff of PR #4733 (Vite 8.3.8 -> 8.4.0 break in desktop bootstrap).
    pr_4733 = (
        "ui/package-lock.json",
        "ui/package.json",
        "ui/scripts/lintPolicy.mjs",
        "ui/scripts/lintPolicy.test.mjs",
    )
    sc = scope(*pr_4733)
    assert desktop_bootstrap_route("PR", sc, desktop_shell_dispatched="skip") == "run"
    assert selected(sc) == (set(), LINUX)

    repo = make_repo(tmp_path / "repo")
    event, sha = synthetic_pr(repo, writes(*pr_4733))
    payload = tmp_path / "event.json"
    output = tmp_path / "scope.out"
    payload.write_text(json.dumps(event))
    base_env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/4733/merge",
        "GITHUB_EVENT_PATH": str(payload),
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(output),
    }
    for fast_pr in ("true", "false"):
        if output.exists():
            output.unlink()
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_scope.py")],
            cwd=repo,
            env={**base_env, "FAST_PR_ENABLED": fast_pr},
            check=True,
            capture_output=True,
            text=True,
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        dispatch = json.loads(outputs["dispatch_jobs"])
        assert dispatch["ui-checks"] == "run"
        if fast_pr == "true":
            assert dispatch["desktop-shell"] == "skip"
            assert outputs["desktop_bootstrap"] == "run"
        else:
            # Legacy PR mode already dispatches desktop-shell (Mac+Win) for ui/package.json;
            # Linux desktop_bootstrap skips to avoid duplicating the build.
            assert dispatch["desktop-shell"] == "run"
            assert outputs["desktop_bootstrap"] == "skip"

    # MASTER_FULL skips duplicate Linux desktop_bootstrap (desktop-shell runs unconditionally);
    # MG_THIN keeps desktop_bootstrap=run because desktop-shell is skipped there.
    for event_name, ref, expected_bootstrap in (
        ("push", "refs/heads/master", "skip"),
        ("merge_group", "refs/heads/gh-readonly-queue/master/pr-1", "run"),
    ):
        output.unlink()
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_scope.py")],
            cwd=repo,
            env={
                **os.environ,
                "GITHUB_EVENT_NAME": event_name,
                "GITHUB_REF": ref,
                "GITHUB_SHA": sha,
                "GITHUB_OUTPUT": str(output),
            },
            check=True,
            capture_output=True,
            text=True,
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert outputs["desktop_bootstrap"] == expected_bootstrap


@pytest.mark.parametrize("path", [
    # Unrelated UI sources and tests
    "ui/src/App.tsx",
    "ui/src/components/workbench/Composer.tsx",
    "ui/src/desktop/AccountApp.test.tsx",
    "ui/src/desktop/bootstrapView.test.ts",
    "ui/scripts/lintPolicy.mjs",
    "ui/src/lib/vaultCrypto.ts",
    # Native Rust test-only cross-root reads (not part of desktop npm run build)
    "ui/src/pet/petBridge.ts",
    "ui/src/apps/nativeWindowCloseGuard.ts",
    "ui/index.html",
    "ios/Avibe/Resources/InfoPlist.xcstrings",
    "tests/fixtures/desktop_update_control.json",
    # Docs and backend files
    "desktop/README.md",
    "docs/desktop-computer-use.md",
    "docs/guide.md",
    "core/controller.py",
])
def test_desktop_bootstrap_skips_unrelated_ui_native_test_reads_and_docs(path):
    from scripts.ci_desktop_bootstrap_paths import desktop_bootstrap_route

    assert desktop_bootstrap_route("PR", scope(path), desktop_shell_dispatched="skip") == "skip"


def test_desktop_bootstrap_mixed_diffs_keep_all_existing_checks_and_deduplicate():
    from scripts.ci_desktop_bootstrap_paths import desktop_bootstrap_route
    from scripts.ci_fast_pr import LINUX, selected

    def route_fast_pr(sc):
        groups, jobs = selected(sc)
        shell = "run" if "desktop-shell" in jobs else "skip"
        return groups, jobs, desktop_bootstrap_route("PR", sc, desktop_shell_dispatched=shell)

    # Mixed: #4733 dependency bump + identity admission -> desktop_bootstrap runs AND identity proofs stay intact.
    groups, jobs, bootstrap = route_fast_pr(scope("ui/package.json", "vibe/binding_admission.py"))
    assert bootstrap == "run"
    assert (groups, jobs) == ({"identity", "shared"}, LINUX | IDENTITY_PRODUCERS | {"manifest-consistency"})

    # Mixed: desktop account UI + desktop Rust native -> desktop-shell runs Mac+Win; Linux desktop_bootstrap skips (no dup).
    groups, jobs, bootstrap = route_fast_pr(scope("ui/src/desktop/AccountApp.tsx", "desktop/src-tauri/src/lib.rs"))
    assert bootstrap == "skip"
    assert groups == {"desktop"} and jobs - LINUX == {"desktop-shell"}
    assert {"ui-checks", "ui-tests", "build-linux-artifacts", "unit-test-shards"} <= jobs

    # Mixed: updater-ui already dispatches desktop-shell -> no duplicate Linux bootstrap build.
    groups, jobs, bootstrap = route_fast_pr(scope("ui/src/components/update/versions.ts"))
    assert bootstrap == "skip"
    assert groups == {"desktop"} and jobs - LINUX == {"desktop-shell"}
    assert {"ui-checks", "ui-tests", "build-linux-artifacts"} <= jobs

    # Mixed: sensitive-request marker already dispatches desktop-shell -> no duplicate Linux bootstrap build.
    groups, jobs, bootstrap = route_fast_pr(scope(".github/sensitive-requests/pr-123.md"))
    assert bootstrap == "skip" and "desktop-shell" in jobs

    # Mixed: bootstrap Dom + alembic migration -> desktop_bootstrap runs AND migration proof stays intact.
    groups, jobs, bootstrap = route_fast_pr(scope("ui/src/desktop/bootstrapDom.ts", "storage/alembic/env.py"))
    assert bootstrap == "run"
    assert "migration" in groups and "install-upgrade-shards" in jobs and "desktop-shell" not in jobs

    # Mixed: desktop UI + unrelated UI -> desktop_bootstrap runs, no Mac/Win dispatch.
    groups, jobs, bootstrap = route_fast_pr(scope("ui/src/desktop/bootstrap.css", "ui/src/App.tsx"))
    assert bootstrap == "run"
    assert groups == set() and jobs == {"ui-checks", "ui-tests", "build-linux-artifacts"}

    # Rename diff counts both old (deleted) and new (added) paths.
    rename_out = scope_of([("D", "100644", "000000", "ui/src/desktop/AccountApp.tsx"), ("A", "000000", "100644", "ui/src/unrelated.tsx")], True)
    assert desktop_bootstrap_route("PR", rename_out, desktop_shell_dispatched="skip") == "run"

    # Mode, deduplication, and fail-closed invariants.
    assert desktop_bootstrap_route("MG_THIN", None) == "run"
    assert desktop_bootstrap_route("MASTER_FULL", None) == "skip"
    assert desktop_bootstrap_route("PR", full("Git failed", True), desktop_shell_dispatched="skip") == "run"
    assert desktop_bootstrap_route("PR", full("Git failed", True), desktop_shell_dispatched="run") == "skip"
    assert desktop_bootstrap_route("PR", scope("docs/guide.md"), desktop_shell_dispatched="skip") == "skip"


def test_w3_pr_4513_docs_only_preserves_skip_under_portfolio_and_real_required_gate_verdicts(tmp_path):
    """PR #4513 (docs/release.md) must skip unrelated matrix jobs under FAST_PR_ENABLED=true while keeping real gate checks."""
    from scripts.ci_fast_pr import LINUX, verify
    from scripts.ci_manifest_guard import WORKFLOW_NAMES
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write, writes

    repo = make_repo(tmp_path / "repo")
    write(repo, "docs/release.md", "# Release\n")
    commit(repo)
    event, sha = synthetic_pr(repo, writes("docs/release.md"))
    payload = tmp_path / "event.json"
    output = tmp_path / "scope.out"
    payload.write_text(json.dumps(event))
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/4513/merge",
        "GITHUB_EVENT_PATH": str(payload),
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(output),
        "FAST_PR_ENABLED": "true",
    }
    res = subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "## CI scope: PR (docs-only)" in res.stdout
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    dispatch = json.loads(outputs["dispatch_jobs"])
    assert outputs["portfolio"] == "true"
    assert outputs["docs_only"] == "true"
    assert outputs["sensitive"] == "false"
    assert "advisory_ios" not in outputs
    assert outputs["desktop_bootstrap"] == "skip"
    assert set(dispatch.values()) == {"skip"}

    # lint.yml must expose changes.outputs.docs_only so fast-gate can verify real docs-only semantics.
    lint = workflow()
    assert lint["jobs"]["changes"]["outputs"]["docs_only"] == "${{ steps.scope.outputs.docs_only }}"

    # Real fast-gate accepts a verified docs-only skip and rejects any failure, forged skip, or non-PR mode.
    fast_needs = {job: {"result": "skipped"} for job in LINUX}
    fast_needs["ui-browser-targeted"] = {"result": "skipped"}
    fast_needs["desktop-clippy"] = {"result": "skipped"}
    fast_needs["changes"] = {"result": "success", "outputs": outputs}
    verify("fast-gate", fast_needs)

    # Failed guidance check inside `changes` fails required `fast-gate`.
    failed_changes = copy.deepcopy(fast_needs)
    failed_changes["changes"]["result"] = "failure"
    with pytest.raises(ValueError, match="Classification"):
        verify("fast-gate", failed_changes)

    # Any producer with unexpected result (failure, cancelled, success, empty) fails `fast-gate`.
    for bad_status in ("failure", "cancelled", "success", ""):
        bad = copy.deepcopy(fast_needs)
        bad[min(LINUX)]["result"] = bad_status
        with pytest.raises(ValueError):
            verify("fast-gate", bad)

    # Forged docs_only metadata cannot authorize skipping Linux floor jobs.
    for mutate in (
        lambda out: out.update(docs_only="false"),
        lambda out: out.pop("docs_only"),
        lambda out: out.update(mode="MG_THIN"),
        lambda out: out.update(sensitive="true"),
        lambda out: out.update(plan=json.dumps({**json.loads(out["plan"]), "docs_only": False})),
        lambda out: out.update(dispatch_jobs=json.dumps({**json.loads(out["dispatch_jobs"]), "ruff": "run"})),
    ):
        forged = copy.deepcopy(fast_needs)
        mutate(forged["changes"]["outputs"])
        with pytest.raises(ValueError):
            verify("fast-gate", forged)

    # ui-browser-main-flow-smoke.yml gates both Playwright jobs via scripts/ci_scope.py (never paths-ignore)
    # and is semantically validated by actionlint via WORKFLOW_NAMES.
    smoke = yaml.safe_load((ROOT / ".github/workflows/ui-browser-main-flow-smoke.yml").read_text(encoding="utf-8"))
    assert "ui-browser-main-flow-smoke.yml" in WORKFLOW_NAMES
    pr_trigger = smoke[True]["pull_request"]
    assert not (isinstance(pr_trigger, dict) and ("paths-ignore" in pr_trigger or "paths" in pr_trigger))
    changes_job = smoke["jobs"]["changes"]
    assert changes_job["outputs"]["mode"] == "${{ steps.scope.outputs.mode }}"
    assert changes_job["outputs"]["docs_only"] == "${{ steps.scope.outputs.docs_only }}"
    assert changes_job["outputs"]["main_flow_smoke"] == "${{ steps.scope.outputs.main_flow_smoke }}"
    assert changes_job["outputs"]["u1_update_check"] == "${{ steps.scope.outputs.u1_update_check }}"
    assert any("scripts/ci_scope.py" in step.get("run", "") for step in changes_job["steps"])
    expected_ifs = {
        "main-flow-smoke": "needs.changes.outputs.mode != 'PR' || needs.changes.outputs.main_flow_smoke == 'run'",
        "update-check-contract-u1": "needs.changes.outputs.mode != 'PR' || needs.changes.outputs.u1_update_check == 'run'",
    }
    for job_id, expected_if in expected_ifs.items():
        assert smoke["jobs"][job_id]["needs"] == "changes"
        assert smoke["jobs"][job_id]["if"] == expected_if


def test_w3_pr_4789_and_4794_ci_edits_require_manifest_consistency_and_applicable_checks(tmp_path):
    """PR #4789 and PR #4794 workflow/CI edits must run actionlint/manifest-consistency plus their real consumers."""
    from scripts.ci_fast_pr import EXTRA, LINUX, selected, verify
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write, writes

    # Exact 7-file diff of PR #4789 (previously skipped manifest-consistency/actionlint).
    pr_4789 = (
        ".github/workflows/lint.yml",
        "scripts/ci_scenario_evidence.py",
        "scripts/ci_scope.py",
        "scripts/ci_unit_test_timings.json",
        "tests/test_ci_scenario_evidence.py",
        "tests/test_ci_scope.py",
        "tests/test_ci_unit_test_shards.py",
    )
    repo = make_repo(tmp_path / "repo")
    for p in pr_4789:
        write(repo, p, "# base\n")
    commit(repo)
    event, sha = synthetic_pr(repo, writes(*pr_4789))
    payload = tmp_path / "event.json"
    output = tmp_path / "scope.out"
    payload.write_text(json.dumps(event))
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/4789/merge",
        "GITHUB_EVENT_PATH": str(payload),
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(output),
        "FAST_PR_ENABLED": "true",
    }
    res = subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    dispatch = json.loads(outputs["dispatch_jobs"])
    assert outputs["portfolio"] == "true"
    assert outputs["docs_only"] == "false"
    assert outputs["sensitive"] == "true"
    assert outputs["desktop_bootstrap"] == "run"
    assert {job for job, route in dispatch.items() if route == "run"} == LINUX | {"manifest-consistency"}

    # sensitive-proof requires real success on manifest-consistency (rejects skipped or failure).
    sens_jobs = EXTRA | {"windows-model-hub", "windows-agent"}
    sens_needs = {job: {"result": "success" if dispatch[job] == "run" else "skipped"} for job in sens_jobs}
    sens_needs.update({gate: {"result": "skipped"} for gate in GATES})
    sens_needs["changes"] = {"result": "success", "outputs": outputs}
    verify("sensitive-proof", sens_needs)
    for bad_status in ("skipped", "failure", "cancelled"):
        with pytest.raises(ValueError, match="manifest-consistency"):
            verify("sensitive-proof", {**sens_needs, "manifest-consistency": {"result": bad_status}})

    # Exact 3-file diff of PR #4794 (previously ran desktop-shell but skipped manifest-consistency/actionlint).
    pr_4794 = (
        ".github/workflows/desktop-shell.yml",
        ".github/workflows/windows-driver.yml",
        "tests/test_desktop_cache_keepalive.py",
    )
    assert selected(scope(*pr_4794)) == ({"desktop", "shared"}, LINUX | {"desktop-shell", "manifest-consistency"})

    # Every workflow, composite action, actionlint/dependabot YAML, CI script, and manifest-guard test runs actionlint/manifest-consistency.
    for ci_path in (
        ".github/workflows/ui-browser-main-flow-smoke.yml",
        ".github/workflows/web-fetch-runtime.yml",
        ".github/workflows/publish.yml",
        ".github/workflows/new-workflow.yml",
        ".github/actions/sqlite-predecessor-contract/action.yml",
        ".github/actionlint.yaml",
        ".github/dependabot.yml",
        "scripts/ci_fast_pr.py",
        "scripts/ci_docs_only.py",
        "scripts/ci_new_helper.py",
        "tests/test_ci_pipeline.py",
        "tests/test_workflow_runner_isolation.py",
    ):
        groups, jobs = selected(scope(ci_path))
        assert "shared" in groups and "manifest-consistency" in jobs and "unit-test-shards" in jobs, ci_path

    # Workflow/CI edits and ios/ci/ manifests trigger Linux manifest-consistency (sensitive-proof) without PR iOS simulators.
    assert selected(scope(".github/workflows/ios-gate.yml")) == ({"shared"}, LINUX | {"manifest-consistency"})
    assert selected(scope(".github/workflows/ios-optional-pr.yml")) == ({"shared"}, LINUX | {"manifest-consistency"})
    assert selected(scope("scripts/ci_native_pr_tests.py")) == ({"shared"}, LINUX | {"manifest-consistency"})
    for ios_ci_path in (
        "ios/ci/rc-candidate-set.tsv",
        "ios/ci/dormant-feature-rc.tsv",
        "ios/ci/reviewed-tests.tsv",
        "ios/ci/test-owners.tsv",
    ):
        groups, jobs = selected(scope(ios_ci_path))
        assert "manifest-consistency" in jobs and "unit-test-shards" in jobs, ios_ci_path
        assert "ios-shell" not in jobs, ios_ci_path


def test_w3_negative_controls_protect_docs_mixed_renames_deletes_new_and_unclassifiable(tmp_path):
    """Protected docs, mixed diffs, renames, deletions, unknown paths, and unclassifiable diffs never silently skip."""
    from scripts.ci_fast_pr import LINUX, selected
    from tests.test_ci_docs_only import commit, irregular_change, make_repo, moves, synthetic_pr, write, writes

    def run_pr_scope(repo, event, sha, *, fast_pr: bool = True):
        payload = tmp_path / "neg-event.json"
        output = tmp_path / "neg-scope.out"
        output.unlink(missing_ok=True)
        payload.write_text(json.dumps(event))
        env = {
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/1/merge",
            "GITHUB_EVENT_PATH": str(payload),
            "GITHUB_SHA": sha,
            "GITHUB_OUTPUT": str(output),
            "FAST_PR_ENABLED": "true" if fast_pr else "false",
        }
        res = subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, capture_output=True, text=True)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
        return res.returncode, outputs

    # Packaged README, test-read docs, workflow-consumed docs, plans, skills: NEVER docs_only.
    for protected in (
        "README.md",
        "README_ZH.md",
        "LICENSE",
        "docs/CLI.md",
        "docs/CLI_ZH.md",
        "docs/COMMANDS.md",
        "docs/COMMANDS_ZH.md",
        "docs/INSTALL_FOR_AI.md",
        "docs/INSTALL_FOR_AI_ZH.md",
        "docs/testing/ios-direct-interop.md",
        "docs/plans/new-plan.md",
        "skills/use-avibe/SKILL.md",
        ".agents/skills/pr-delivery-loop/SKILL.md",
    ):
        plan = make_plan("PR", scope(protected))
        assert plan["docs_only"] is False, protected
        g_p, j_p = selected(scope(protected))
        assert g_p == set() and "unit-test-shards" in j_p and j_p <= LINUX, protected

    # Mixed diffs: narrative doc + protected doc / CI / migration / admission / unknown.
    assert make_plan("PR", scope("docs/release.md", "docs/CLI.md"))["docs_only"] is False
    assert make_plan("PR", scope("docs/release.md", "README.md"))["docs_only"] is False
    assert selected(scope("docs/release.md", ".github/workflows/lint.yml")) == ({"shared"}, LINUX | {"manifest-consistency"})
    assert selected(scope(".github/workflows/lint.yml", "storage/alembic/env.py")) == (
        {"migration", "shared"}, LINUX | {"install-upgrade-shards", "macos-native-checks", "manifest-consistency"},
    )
    assert selected(scope(".github/workflows/lint.yml", "vibe/binding_admission.py")) == (
        {"identity", "shared"}, LINUX | IDENTITY_PRODUCERS | {"manifest-consistency"},
    )
    assert make_plan("PR", scope("docs/release.md", "unknown/new_area.py"))["docs_only"] is False
    assert selected(scope("docs/release.md", "unknown/new_area.py")) == (set(), LINUX)

    # Real Git rename & delete diffs keep both sides protected.
    # Rename test-read doc -> narrative path still runs Python contract tests (never docs_only).
    r_cli = make_repo(tmp_path / "r-cli")
    write(r_cli, "docs/CLI.md", "# cli\n")
    commit(r_cli)
    ev, sha = synthetic_pr(r_cli, moves("docs/CLI.md", "docs/renamed_guide.md"))
    rc, out = run_pr_scope(r_cli, ev, sha)
    assert rc == 0 and out["docs_only"] == "false"
    assert {k for k, v in json.loads(out["dispatch_jobs"]).items() if v == "run"} == {"unit-test-shards"}

    # Rename workflow -> narrative path still runs LINUX + manifest-consistency.
    r_wf = make_repo(tmp_path / "r-wf")
    write(r_wf, ".github/workflows/lint.yml", "on: push\n")
    commit(r_wf)
    ev, sha = synthetic_pr(r_wf, moves(".github/workflows/lint.yml", "docs/old_lint.md"))
    rc, out = run_pr_scope(r_wf, ev, sha)
    assert rc == 0 and out["docs_only"] == "false" and out["sensitive"] == "true"
    assert {k for k, v in json.loads(out["dispatch_jobs"]).items() if v == "run"} == LINUX | {"manifest-consistency"}

    # Deleting a workflow or CI script still runs LINUX + manifest-consistency.
    def delete_file(rel: str):
        def change(r: Path) -> None:
            subprocess.run(["git", "-C", str(r), "rm", "-q", rel], check=True)
        return change

    r_del = make_repo(tmp_path / "r-del")
    write(r_del, "scripts/ci_scope.py", "# scope\n")
    commit(r_del)
    ev, sha = synthetic_pr(r_del, delete_file("scripts/ci_scope.py"))
    rc, out = run_pr_scope(r_del, ev, sha)
    assert rc == 0 and out["docs_only"] == "false" and out["sensitive"] == "true"
    assert {k for k, v in json.loads(out["dispatch_jobs"]).items() if v == "run"} == LINUX | {"manifest-consistency"}

    # Irregular file mode (executable or symlink) on a narrative path never skips.
    for idx, kind in enumerate(("executable", "symlink")):
        r_irr = make_repo(tmp_path / f"r-irr-{idx}")
        ev, sha = synthetic_pr(r_irr, lambda r, k=kind: irregular_change(r, k, "docs/guide.md"))
        rc, out = run_pr_scope(r_irr, ev, sha)
        assert rc == 0 and out["docs_only"] == "false"
        assert {k for k, v in json.loads(out["dispatch_jobs"]).items() if v == "run"} == LINUX

    # Non-default base branch or broken event payload fails closed (never skips).
    r_unclass = make_repo(tmp_path / "r-unclass")
    ev, sha = synthetic_pr(r_unclass, writes("docs/release.md"))
    ev["pull_request"]["base"]["ref"] = "release"
    rc_fast, _ = run_pr_scope(r_unclass, ev, sha, fast_pr=True)
    assert rc_fast == 1
    rc_legacy, out_legacy = run_pr_scope(r_unclass, ev, sha, fast_pr=False)
    assert rc_legacy == 0 and out_legacy["docs_only"] == "false"
    assert {k for k, v in json.loads(out_legacy["dispatch_jobs"]).items() if v == "run"} == FAST | PR_TESTS | HEAVY
    rc_broken, _ = run_pr_scope(r_unclass, {}, sha, fast_pr=True)
    assert rc_broken == 1


def test_linux_pr_runs_ios_inventory_drift_check_for_tests_manifests_and_checker():
    """Linux PRs touching Swift test targets, ios/ci TSVs, or the checker execute the drift check without PR Mac."""
    from scripts.ci_docs_only import narrative_path
    from scripts.ci_fast_pr import LINUX, selected
    from scripts.ci_unit_test_shards import discover_unit_test_files

    unit_files = {p.relative_to(ROOT).as_posix() for p in discover_unit_test_files(ROOT / "tests")}
    assert "tests/test_ios_method_gate.py" in unit_files
    assert "tests/test_ci_native_pr_tests.py" in unit_files
    assert "unit-test-shards" in LINUX

    # Touching either iOS test directory runs Python contract tests (unit-test-shards -> test_ios_method_gate.py),
    # never docs-only skip and never reviving PR Mac simulator jobs.
    for swift_test_path in (
        "ios/AvibeTests/DirectPathControllerTests.swift",
        "ios/AvibeSheetFixtureTests/ShowHomeScreenUITests.swift",
    ):
        assert not narrative_path(swift_test_path)
        groups, jobs = selected(scope(swift_test_path))
        assert groups == set() and jobs == {"unit-test-shards"}, (swift_test_path, groups, jobs)
        assert "ios-shell" not in jobs

    # Touching any ios/ci TSV or the checker/tests runs BOTH unit-test-shards and manifest-consistency.
    for guarded_path in (
        "ios/ci/test-owners.tsv",
        "ios/ci/rc-candidate-set.tsv",
        "ios/ci/dormant-feature-rc.tsv",
        "ios/ci/reviewed-tests.tsv",
        "ios/scripts/method_gate_plan.py",
        "tests/test_ios_method_gate.py",
        "scripts/ci_native_pr_tests.py",
        "tests/test_ci_native_pr_tests.py",
    ):
        groups, jobs = selected(scope(guarded_path))
        assert "shared" in groups and "manifest-consistency" in jobs and "unit-test-shards" in jobs, (guarded_path, groups, jobs)
        assert "ios-shell" not in jobs

    mc_run = "\n".join(s.get("run", "") for s in workflow()["jobs"]["manifest-consistency"]["steps"])
    assert "tests/test_ios_method_gate.py" in mc_run
    assert "tests/test_ci_native_pr_tests.py" in mc_run


def test_windows_service_start_paths_dispatch_real_installed_service_acceptance_and_block_gates(tmp_path):
    """Service startup, lock, handoff, and shared migration/storage inputs run and gate windows-model-hub on x64 and ARM64."""
    from scripts.ci_fast_pr import EXTRA, LINUX, WINDOWS_SERVICE_START_PATHS, selected
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write, writes

    # 1. Verify lint.yml executes BOTH the 3.2.11 upgrade and fresh-home installed-service acceptance cases
    #    unconditionally on both Windows x64 and ARM64 runners, and blocks all applicable gates on failure.
    wf = workflow()
    jobs = wf["jobs"]
    wmh = jobs["windows-model-hub"]
    assert wmh["needs"] == ["changes", "build-linux-artifacts"]
    assert wmh["if"] == "fromJSON(needs.changes.outputs.dispatch_jobs)['windows-model-hub'] == 'run'"
    assert not wmh.get("continue-on-error")
    assert wmh["strategy"]["fail-fast"] is False
    assert wmh["strategy"]["matrix"]["include"] == [
        {"runner": "windows-latest", "engine_platform": "windows-amd64"},
        {"runner": "windows-11-arm", "engine_platform": "windows-arm64"},
    ]
    acceptance = next(
        step for step in wmh["steps"]
        if step.get("name") == "Verify Model Hub through the installed service"
    )
    assert "if" not in acceptance and not acceptance.get("continue-on-error")
    assert acceptance["env"] == {"AVIBE_EXPECT_ENGINE_PLATFORM": "${{ matrix.engine_platform }}"}
    run_script = acceptance["run"]
    upgrade_case = "test_published_3211_home_starts_restarts_and_answers_after_upgrade"
    fresh_case = "test_fresh_install_serves_vibey_and_claude_through_the_hub_and_reaps_an_orphaned_engine"
    assert "$env:AVIBE_ACCEPTANCE_WHEEL" in run_script
    assert "tests/e2e/test_model_hub_service_acceptance.py" in run_script
    assert f"::{upgrade_case}" in run_script and f"::{fresh_case}" in run_script
    assert "-m e2e_service" in run_script
    assert "$LASTEXITCODE -ne 0" in run_script
    assert "2 passed" in run_script and "SKIPPED" in run_script
    acceptance_source = (ROOT / "tests/e2e/test_model_hub_service_acceptance.py").read_text(encoding="utf-8")
    assert f"def {upgrade_case}(" in acceptance_source
    assert f"def {fresh_case}(" in acceptance_source
    for gate_name in ("sensitive-proof", "windows-install-smoke", "master-full-backstop"):
        assert "windows-model-hub" in jobs[gate_name]["needs"], gate_name

    # 2. Pin #4861's 7 exact windows-device-start paths (kept disjoint from WINDOWS_SERVICE_START_PATHS).
    device_start_paths = (
        "storage/device_verified_image.py",
        "storage/device_cutover.py",
        "storage/device_cutover_admission.py",
        "storage/device_empty_move.py",
        "vibe/device_cutover_handoff.py",
        "vibe/device_cutover_processes.py",
        "tests/e2e/test_model_hub_service_acceptance.py",
    )
    assert set(device_start_paths).isdisjoint(WINDOWS_SERVICE_START_PATHS)
    for path in device_start_paths:
        assert (ROOT / path).is_file(), path
        g_ds, j_ds = selected(scope(path))
        assert g_ds == {"windows-device-start"} and j_ds - LINUX == {"windows-model-hub"}, path
        assert {"ruff", "unit-test-shards", "build-linux-artifacts"} <= j_ds, path
        assert make_plan("PR", scope(path))["jobs"]["windows-model-hub"] == "run", path

    # 3. Every complementary named startup/restart/lock/handoff/shared path exists and selects
    #    windows-model-hub without misrouting unrelated Windows jobs.
    install_producers = {"install-upgrade-shards", "macos-native-checks", "windows-install-smoke-runners"}
    pure_service_start = (
        "vibe/cli.py",
        "vibe/device_storage_state.py",
        "vibe/ui_device_channel_routes.py",
        "vibe/device_listener_readiness.py",
        "vibe/device_start_messages.py",
        "vibe/device_start_result.py",
        "storage/migrations.py",
        "storage/registry_binding.py",
        "storage/mobile_store.py",
        "storage/mobile_store_file.py",
        "storage/mobile_read_proof.py",
        "storage/device_migration_target.py",
        "storage/device_move_space.py",
        "storage/device_private_namespace.py",
        "storage/device_cutover_predecessor.py",
        "storage/device_evidence_domains.py",
        "storage/device_evidence_slice.py",
        "storage/device_legacy_attach.py",
        "storage/device_legacy_notice.py",
        "core/private_fs.py",
        "core/device_channel_release.py",
        "config/paths.py",
        "scripts/migration_release_guard.py",
        "scripts/sqlite_predecessor_contract.py",
    )
    overlapping_service_start = {
        "main.py": (
            {"windows-service-start", "windows-startup-preload"},
            LINUX | {"windows-model-hub", "windows-control-ipc"},
        ),
        "vibe/runtime.py": (
            {"identity", "install", "windows-service-start"},
            LINUX | IDENTITY_PRODUCERS | install_producers | {"windows-model-hub"},
        ),
        "vibe/restart_supervisor.py": (
            {"install", "windows-service-start"},
            LINUX | install_producers | {"windows-model-hub"},
        ),
        "vibe/upgrade.py": (
            {"install", "windows-service-start"},
            LINUX | install_producers | {"windows-model-hub"},
        ),
        "vibe/ui_server.py": (
            {"identity", "windows-service-start"},
            LINUX | IDENTITY_PRODUCERS | {"windows-model-hub"},
        ),
        "storage/compatibility.py": (
            {"migration", "windows-service-start"},
            LINUX | {"install-upgrade-shards", "macos-native-checks", "windows-model-hub"},
        ),
        "storage/db.py": (
            {"identity", "windows-service-start"},
            LINUX | IDENTITY_PRODUCERS | {"windows-model-hub"},
        ),
    }
    assert set(pure_service_start) | set(overlapping_service_start) == set(WINDOWS_SERVICE_START_PATHS)
    for path in pure_service_start:
        assert (ROOT / path).is_file(), path
        g_ps, j_ps = selected(scope(path))
        assert g_ps == {"windows-service-start"} and j_ps - LINUX == {"windows-model-hub"}, path
        assert {"ruff", "unit-test-shards", "build-linux-artifacts"} <= j_ps, path
        assert make_plan("PR", scope(path))["jobs"]["windows-model-hub"] == "run", path
    for path, (exp_groups, exp_jobs) in overlapping_service_start.items():
        assert (ROOT / path).is_file(), path
        g_ov, j_ov = selected(scope(path))
        assert g_ov == exp_groups and j_ov - LINUX == exp_jobs - LINUX, path
        assert {"ruff", "unit-test-shards", "build-linux-artifacts"} <= j_ov, path
        assert make_plan("PR", scope(path))["jobs"]["windows-model-hub"] == "run", path

    # Bounded Alembic revisions pattern: storage/alembic/versions/**.
    g_al, j_al = selected(scope("storage/alembic/versions/20261201_0107_device_storage_cut.py"))
    assert g_al == {"migration", "windows-service-start"} and j_al - LINUX == {"install-upgrade-shards", "macos-native-checks", "windows-model-hub"}
    assert {"ruff", "unit-test-shards", "migration-release-guard", "build-linux-artifacts"} <= j_al
    g_aln, j_aln = selected(scope("storage/alembic/versions/nested/helper.py"))
    assert g_aln == {"windows-service-start"} and j_aln - LINUX == {"windows-model-hub"}

    # 4. End-to-end PR routing and final gate blocking for both #4861's touchpoint
    #    (storage/device_verified_image.py) and a complementary entrypoint (main.py) alone.
    sens_gate = jobs["sensitive-proof"]
    step = next(s for s in sens_gate["steps"] if s.get("env", {}).get("NEEDS_JSON"))
    interpreter, *gate_args = step["run"].split()
    assert interpreter == "python3"
    win_gate = jobs["windows-install-smoke"]

    for slug, target_path in (("verified-image", "storage/device_verified_image.py"), ("main-entry", "main.py")):
        repo = make_repo(tmp_path / slug)
        write(repo, target_path, "# base\n")
        commit(repo)
        event, sha = synthetic_pr(repo, writes(target_path))
        payload = tmp_path / f"{slug}-event.json"
        output = tmp_path / f"{slug}-scope.out"
        payload.write_text(json.dumps(event))
        base_env = {
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/4862/merge",
            "GITHUB_EVENT_PATH": str(payload),
            "GITHUB_SHA": sha,
            "GITHUB_OUTPUT": str(output),
        }

        # Portfolio PR mode (FAST_PR_ENABLED=true): dispatches domain Linux jobs + windows-model-hub,
        # and sensitive-proof blocks on failure/cancelled/skipped/missing.
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_scope.py")],
            cwd=repo, env={**base_env, "FAST_PR_ENABLED": "true"}, check=True,
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        dispatch = json.loads(outputs["dispatch_jobs"])
        assert outputs["portfolio"] == "true" and outputs["sensitive"] == "true" and outputs["docs_only"] == "false"
        ran = {job for job, route in dispatch.items() if route == "run"}
        expected_extra = {"windows-model-hub", "windows-control-ipc"} if target_path == "main.py" else {"windows-model-hub"}
        assert ran - LINUX == expected_extra
        assert {"ruff", "unit-test-shards", "migration-release-guard", "build-linux-artifacts"} <= ran

        sens_needs = {job: {"result": "success" if dispatch.get(job) == "run" else "skipped"} for job in sens_gate["needs"]}
        sens_needs["changes"] = {"result": "success", "outputs": outputs}

        def run_gate(needs_payload: dict) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, *gate_args], cwd=ROOT, capture_output=True, text=True,
                env={**base_env, "NEEDS_JSON": json.dumps(needs_payload)},
            )

        assert run_gate(sens_needs).returncode == 0
        for bad_status in ("failure", "cancelled", "skipped"):
            bad = run_gate({**sens_needs, "windows-model-hub": {"result": bad_status}})
            assert bad.returncode == 1 and f"windows-model-hub: {bad_status} (expected success)" in bad.stdout
        missing = run_gate({k: v for k, v in sens_needs.items() if k != "windows-model-hub"})
        assert missing.returncode == 1 and "Missing or unexpected gate dependencies" in missing.stdout

        # Legacy PR mode (FAST_PR_ENABLED=false): windows-model-hub runs and windows-install-smoke blocks on it.
        output.unlink()
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_scope.py")],
            cwd=repo, env={**base_env, "FAST_PR_ENABLED": "false"}, check=True,
        )
        legacy_out = dict(line.split("=", 1) for line in output.read_text().splitlines())
        legacy_dispatch = json.loads(legacy_out["dispatch_jobs"])
        assert legacy_out["portfolio"] == "false" and legacy_dispatch["windows-model-hub"] == "run"
        win_needs = {job: {"result": "success" if legacy_dispatch.get(job) == "run" else "skipped"} for job in win_gate["needs"]}
        win_needs["changes"] = {"result": "success", "outputs": legacy_out}
        assert check_gate("windows-install-smoke", win_needs, event_name="pull_request", ref="refs/pull/4862/merge") == []
        for bad_status in ("failure", "cancelled", "skipped"):
            problems = check_gate(
                "windows-install-smoke",
                {**win_needs, "windows-model-hub": {"result": bad_status}},
                event_name="pull_request",
                ref="refs/pull/4862/merge",
            )
            assert any("windows-model-hub" in problem for problem in problems), (slug, bad_status, problems)

    # MASTER_FULL stays full and unchanged, and EXTRA is not expanded.
    master_plan = make_plan("MASTER_FULL")
    assert set(master_plan["jobs"]) == FAST | PR_TESTS | HEAVY
    assert set(master_plan["jobs"].values()) == {"run"}
    assert "windows-model-hub" not in EXTRA


def test_windows_service_start_negative_controls_mixed_unions_and_rename_delete(tmp_path):
    """No indiscriminate storage/device_* or product-tree wildcards; mixed diffs union; renames and deletions stay routed."""
    from scripts.ci_fast_pr import EXTRA, LINUX, PROOFS, selected, verify
    from tests.test_ci_docs_only import commit, make_repo, moves, synthetic_pr, write

    # Unrelated files (including non-startup storage/device_*.py and vibe/device_*.py) stay on LINUX only.
    for unrelated in (
        "storage/unrelated.py",
        "storage/sessions_service.py",
        "storage/backups.py",
        "storage/importer.py",
        "storage/mobile_health_reads.py",
        "storage/device_activity_feed.py",
        "storage/device_catalog.py",
        "storage/device_health_consent.py",
        "storage/device_schedule_status.py",
        "storage/device_unrelated.py",
        "storage/device_sub/helper.py",
        "storage/sub/device_helper.py",
        "storage/device_notes.md",
        "storage/device_verified_image.py.bak",
        "storage/alembic/versions_other/rev.py",
        "vibe/device_other.py",
        "vibe/api.py",
        "vibe/desktop_runtime.py",
        "core/controller.py",
        "core/handlers/devices.py",
        "config/v2_compat.py",
        "ui/src/App.tsx",
        "ios/Avibe/NavigationPolicy.swift",
        "docs/storage/device_verified_image.py",
        "docs/main.py",
    ):
        g_un, j_un = selected(scope(unrelated))
        assert g_un == set() and j_un - LINUX == set() and j_un <= LINUX and j_un, unrelated

    # Non-startup sensitive boundaries (notably storage/device_registry.py) keep their exact existing
    # portfolios without windows-device-start, windows-service-start, or windows-model-hub.
    for path, (exp_groups, exp_jobs) in (
        ("storage/device_registry.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("storage/device_account_signout.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("storage/device_activity.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("storage/device_health_owner_checks.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("vibe/device_metadata.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("storage/models.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("storage/lock.py", ({"identity"}, LINUX | IDENTITY_PRODUCERS)),
        ("storage/alembic/env.py", ({"migration"}, LINUX | {"install-upgrade-shards", "macos-native-checks"})),
        ("vibe/restart_state.py", ({"install"}, LINUX | {"install-upgrade-shards", "macos-native-checks", "windows-install-smoke-runners"})),
        ("scripts/ci_fast_pr.py", ({"shared"}, LINUX | {"manifest-consistency"})),
        ("tests/test_ci_scope.py", ({"shared"}, LINUX | {"manifest-consistency"})),
    ):
        g_ns, j_ns = selected(scope(path))
        assert g_ns == exp_groups and j_ns - LINUX == exp_jobs - LINUX, path
    assert make_plan("PR", scope("docs/guide.md"))["docs_only"] is True

    # Mixed diffs union cleanly without dropping or over-expanding existing proofs.
    for paths, exp_groups, exp_extra in (
        (("storage/device_verified_image.py", "core/controller.py", "docs/guide.md"), {"windows-device-start"}, {"windows-model-hub"}),
        (("storage/device_verified_image.py", "main.py"), {"windows-device-start", "windows-service-start", "windows-startup-preload"}, {"windows-model-hub", "windows-control-ipc"}),
        (("main.py", "desktop/src-tauri/src/lib.rs"), {"desktop", "windows-service-start", "windows-startup-preload"}, {"desktop-shell", "windows-model-hub", "windows-control-ipc"}),
        (("vibe/cli.py", "vibe/binding_admission.py"), {"identity", "windows-service-start"}, IDENTITY_PRODUCERS | {"windows-model-hub"}),
        (("config/paths.py", "core/live_database_files.py"), {"windows-service-start", "windows-file-kinds"}, {"windows-model-hub", "windows-agent"}),
        (("main.py", "config/v2_config.py"), {"identity", "windows-config", "windows-service-start", "windows-startup-preload"}, IDENTITY_PRODUCERS | {"windows-model-hub"}),
    ):
        g_m, j_m = selected(scope(*paths))
        assert g_m == exp_groups and j_m - LINUX == exp_extra, paths
    assert selected(scope(".github/sensitive-requests/pr-123.md", "main.py")) == (
        set(PROOFS) | {"windows-service-start", "windows-startup-preload"}, set(LINUX | EXTRA | {"windows-model-hub"}),
    )

    # Real Git delete and rename diffs preserve existing --no-renames semantics and gate windows-model-hub.
    def run_pr(repo: Path, event: dict, sha: str) -> tuple[dict[str, str], dict[str, str]]:
        payload = tmp_path / f"{repo.name}-event.json"
        output = tmp_path / f"{repo.name}-scope.out"
        payload.write_text(json.dumps(event))
        env = {
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/4862/merge",
            "GITHUB_EVENT_PATH": str(payload),
            "GITHUB_SHA": sha,
            "GITHUB_OUTPUT": str(output),
            "FAST_PR_ENABLED": "true",
        }
        subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, check=True)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return outputs, json.loads(outputs["dispatch_jobs"])

    def delete_file(rel: str):
        def change(repo: Path) -> None:
            subprocess.run(["git", "-C", str(repo), "rm", "-q", rel], check=True)
        return change

    cases = (
        ("delete-verified-image", "storage/device_verified_image.py", delete_file("storage/device_verified_image.py"), LINUX | {"windows-model-hub"}),
        ("rename-main-to-doc", "main.py", moves("main.py", "docs/old_main.md"), LINUX | {"windows-model-hub", "windows-control-ipc"}),
        ("rename-doc-to-target", "docs/guide.md", moves("docs/guide.md", "storage/device_migration_target.py"), LINUX | {"windows-model-hub"}),
        (
            "rename-alembic-to-doc",
            "storage/alembic/versions/20261201_0107_device_storage_cut.py",
            moves("storage/alembic/versions/20261201_0107_device_storage_cut.py", "docs/old_cut.md"),
            LINUX | {"install-upgrade-shards", "macos-native-checks", "windows-model-hub"},
        ),
    )
    sens_jobs = EXTRA | {"windows-model-hub", "windows-agent"}
    for name, seed_path, mutation, expected_run in cases:
        repo = make_repo(tmp_path / name)
        write(repo, seed_path, "# seed\n")
        commit(repo)
        ev, sha = synthetic_pr(repo, mutation)
        outputs, dispatch = run_pr(repo, ev, sha)
        assert outputs["docs_only"] == "false" and outputs["sensitive"] == "true", name
        ran = {job for job, route in dispatch.items() if route == "run"}
        assert ran - LINUX == expected_run - LINUX, name
        assert {"ruff", "unit-test-shards", "migration-release-guard", "build-linux-artifacts"} <= ran, name
        sens_needs = {job: {"result": "success" if dispatch[job] == "run" else "skipped"} for job in sens_jobs}
        sens_needs.update({gate: {"result": "skipped"} for gate in GATES})
        sens_needs["changes"] = {"result": "success", "outputs": outputs}
        verify("sensitive-proof", sens_needs)
        with pytest.raises(ValueError, match="windows-model-hub"):
            verify("sensitive-proof", {**sens_needs, "windows-model-hub": {"result": "failure"}})


def test_4700_merge_diff_replay_now_dispatches_and_gates_both_windows_service_checks(tmp_path):
    """Replay #4700's exact 219-file merge diff (f950c406): previously skipped windows-model-hub, now dispatches and gates both Windows runners."""
    from scripts.ci_fast_pr import EXTRA, LINUX, _standard_portfolio, verify
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write

    added = (
        ".github/actions/device-test-seed/action.yml",
        "docs/plans/device-channel-start-reasons.md",
        "scripts/migration_release_health_fixture.py",
        "storage/alembic/versions/20261201_0107_device_storage_cut.py",
        "storage/device_empty_move.py",
        "storage/device_health_history_owner.py",
        "storage/device_health_instance_repair.py",
        "storage/device_migration_target.py",
        "storage/device_move_space.py",
        "storage/device_verified_image.py",
        "storage/registry_binding.py",
        "tests/fixtures/device_cleanup_home.py",
        "tests/fixtures/device_command/health_status_approved_waiting.json",
        "tests/fixtures/device_fresh_paired.py",
        "tests/fixtures/device_issuer_call_baseline.json",
        "tests/fixtures/device_moved_home.py",
        "tests/fixtures/device_owner_history.py",
        "tests/fixtures/device_serving_origin.py",
        "tests/fixtures/guarded_device_home.py",
        "tests/fixtures/released_health_history_actor.py",
        "tests/test_device_deferred_routes.py",
        "tests/test_device_empty_move.py",
        "tests/test_device_fresh_paired.py",
        "tests/test_device_guarded_listener_status.py",
        "tests/test_device_guarded_restart.py",
        "tests/test_device_listener_readiness.py",
        "tests/test_device_migration_target.py",
        "tests/test_device_move_storage.py",
        "tests/test_device_private_opener.py",
        "tests/test_device_registry_open_inventory.py",
        "tests/test_device_unbind_walk.py",
        "tests/test_device_verified_image.py",
        "vibe/device_listener_readiness.py",
        "vibe/device_start_result.py",
    )
    deleted = ("tests/test_device_health_ticket_scope.py",)
    modified = (
        ".github/workflows/config-revision-native.yml",
        ".github/workflows/lint.yml",
        "core/device_channel_release.py",
        "core/handlers/device_health_commands.py",
        "core/handlers/device_health_service.py",
        "core/handlers/device_health_transaction.py",
        "core/handlers/device_native_delivery.py",
        "core/handlers/device_schedule.py",
        "core/handlers/device_schedule_admission.py",
        "core/handlers/device_schedule_recovery.py",
        "core/handlers/devices.py",
        "core/internal_server.py",
        "core/managed_skills.py",
        "core/scheduled_tasks.py",
        "main.py",
        "scripts/ci_native_pr_tests.py",
        "scripts/migration_release_guard.py",
        "scripts/sqlite_epoch3_measure.py",
        "scripts/sqlite_predecessor_contract.py",
        "storage/alembic/env.py",
        "storage/backups.py",
        "storage/compatibility.py",
        "storage/db.py",
        "storage/device_activity_feed.py",
        "storage/device_catalog.py",
        "storage/device_channel_registry.py",
        "storage/device_cutover.py",
        "storage/device_cutover_admission.py",
        "storage/device_evidence_slice.py",
        "storage/device_health_consent.py",
        "storage/device_health_data.py",
        "storage/device_health_owner_checks.py",
        "storage/device_health_registry.py",
        "storage/device_health_retirement.py",
        "storage/device_health_selection.py",
        "storage/device_health_source.py",
        "storage/device_legacy_attach.py",
        "storage/device_legacy_cut.py",
        "storage/device_legacy_health.py",
        "storage/device_legacy_notice.py",
        "storage/device_legacy_provider.py",
        "storage/device_link_read_proof.py",
        "storage/importer.py",
        "storage/migrations.py",
        "storage/mobile_health_reads.py",
        "storage/mobile_read_proof.py",
        "storage/mobile_store.py",
        "storage/sessions_service.py",
        "tests/conftest.py",
        "tests/device_schedule_output_worker.py",
        "tests/fixtures/cutover_admission.py",
        "tests/fixtures/device_channel_wire/claim_alarm_cancel.json",
        "tests/fixtures/device_channel_wire/claim_alarm_create.json",
        "tests/fixtures/device_channel_wire/claim_empty.json",
        "tests/fixtures/device_channel_wire/claim_health_connect.json",
        "tests/fixtures/device_channel_wire/claim_health_connect_replaces.json",
        "tests/fixtures/device_channel_wire/claim_health_refresh.json",
        "tests/fixtures/device_channel_wire/claim_reminder_cancel.json",
        "tests/fixtures/device_channel_wire/claim_reminder_create.json",
        "tests/fixtures/device_channel_wire/consent.json",
        "tests/fixtures/device_channel_wire/error_401_unknown_credential.json",
        "tests/fixtures/device_channel_wire/error_403_link_revoked.json",
        "tests/fixtures/device_channel_wire/error_404_request_not_found.json",
        "tests/fixtures/device_channel_wire/error_409_claim_mismatch.json",
        "tests/fixtures/device_channel_wire/error_409_grant_retired.json",
        "tests/fixtures/device_channel_wire/error_409_link_changed.json",
        "tests/fixtures/device_channel_wire/error_409_link_exists.json",
        "tests/fixtures/device_channel_wire/error_409_receipt_conflict.json",
        "tests/fixtures/device_channel_wire/error_409_source_changed.json",
        "tests/fixtures/device_channel_wire/error_410_request_terminal_result.json",
        "tests/fixtures/device_channel_wire/error_410_request_terminal_stale_lease.json",
        "tests/fixtures/device_channel_wire/error_503_instance_eligibility_unavailable.json",
        "tests/fixtures/device_channel_wire/health_days_ack.json",
        "tests/fixtures/device_channel_wire/health_days_history_ack.json",
        "tests/fixtures/device_channel_wire/manifest_granted.json",
        "tests/fixtures/device_channel_wire/manifest_ungranted.json",
        "tests/fixtures/device_channel_wire/progress.json",
        "tests/fixtures/device_channel_wire/push_alarm_cancel.json",
        "tests/fixtures/device_channel_wire/push_alarm_create.json",
        "tests/fixtures/device_channel_wire/push_health_connect.json",
        "tests/fixtures/device_channel_wire/redeem.json",
        "tests/fixtures/device_channel_wire/result_health.json",
        "tests/fixtures/device_channel_wire/result_schedule.json",
        "tests/fixtures/device_channel_wire/result_schedule_canceled_late.json",
        "tests/fixtures/device_handoff_graph.py",
        "tests/fixtures/released_cutover.py",
        "tests/fixtures/released_health_phone.py",
        "tests/fixtures/released_schedule_items.py",
        "tests/migration_helpers.py",
        "tests/scenarios/auth_setup/catalog.yaml",
        "tests/scenarios/auth_setup/test_auth_setup_scenarios.py",
        "tests/scenarios/permissions/test_cli_invocation_authority.py",
        "tests/test_binding_reset.py",
        "tests/test_bound_network_position.py",
        "tests/test_ci_native_pr_tests.py",
        "tests/test_ci_scope.py",
        "tests/test_device_activity_projection.py",
        "tests/test_device_channel_registry.py",
        "tests/test_device_channel_routes.py",
        "tests/test_device_channel_schedule_flow.py",
        "tests/test_device_channel_service.py",
        "tests/test_device_channel_wire_fixtures.py",
        "tests/test_device_cutover.py",
        "tests/test_device_cutover_admission.py",
        "tests/test_device_cutover_handoff.py",
        "tests/test_device_cutover_released.py",
        "tests/test_device_decision_boundaries.py",
        "tests/test_device_function_transitions.py",
        "tests/test_device_handoff_issuer.py",
        "tests/test_device_handoff_startup.py",
        "tests/test_device_health_catalog_parity.py",
        "tests/test_device_health_cleanup.py",
        "tests/test_device_health_clear.py",
        "tests/test_device_health_consent.py",
        "tests/test_device_health_publication.py",
        "tests/test_device_health_release_compat.py",
        "tests/test_device_health_service.py",
        "tests/test_device_instance_pool.py",
        "tests/test_device_item_not_managed.py",
        "tests/test_device_legacy_attachment.py",
        "tests/test_device_legacy_catalog.py",
        "tests/test_device_legacy_cut.py",
        "tests/test_device_legacy_health.py",
        "tests/test_device_legacy_notice.py",
        "tests/test_device_link_read_proof.py",
        "tests/test_device_native_health_delivery.py",
        "tests/test_device_poll_wake.py",
        "tests/test_device_relogin.py",
        "tests/test_device_request_store.py",
        "tests/test_device_retirement_ingress.py",
        "tests/test_device_schedule_admission.py",
        "tests/test_device_schedule_commit.py",
        "tests/test_device_schedule_recovery.py",
        "tests/test_device_sealed_health_adopt.py",
        "tests/test_device_sealed_health_lifecycle.py",
        "tests/test_device_sealed_health_selection.py",
        "tests/test_device_sealed_health_upgrade.py",
        "tests/test_device_start_messages.py",
        "tests/test_device_stored_evidence.py",
        "tests/test_device_update_hold.py",
        "tests/test_epoch3_low_space.py",
        "tests/test_instance_address.py",
        "tests/test_macos_session_diagnostics.py",
        "tests/test_managed_skills.py",
        "tests/test_member_management_parity.py",
        "tests/test_message_answers.py",
        "tests/test_message_mirror.py",
        "tests/test_migration_release_guard.py",
        "tests/test_mobile_health.py",
        "tests/test_mobile_health_history.py",
        "tests/test_mobile_health_owner_subject.py",
        "tests/test_mobile_health_read_proof.py",
        "tests/test_mobile_health_request_selection.py",
        "tests/test_mobile_store_locks.py",
        "tests/test_offline_compaction.py",
        "tests/test_scheduled_tasks.py",
        "tests/test_service_logging.py",
        "tests/test_service_logging_handlers.py",
        "tests/test_session_archive.py",
        "tests/test_show_api_integration.py",
        "tests/test_sqlite_backup_expiry.py",
        "tests/test_sqlite_compatibility_epoch.py",
        "tests/test_sqlite_predecessor_contract.py",
        "tests/test_sqlite_readiness.py",
        "tests/test_sqlite_snapshot.py",
        "tests/test_sqlite_state_migration.py",
        "tests/test_sqlite_unpaired_no_copy.py",
        "tests/test_sqlite_write_retry.py",
        "tests/test_state_backups.py",
        "tests/test_tool_trace_suppression.py",
        "tests/test_turn_last_reply_store.py",
        "tests/test_version_identity.py",
        "vibe/account_session_revoke.py",
        "vibe/binding_reset.py",
        "vibe/cli.py",
        "vibe/cli_mobile.py",
        "vibe/device_cutover_handoff.py",
        "vibe/device_start_messages.py",
        "vibe/device_update_hold.py",
        "vibe/instance_address.py",
        "vibe/restart_supervisor.py",
        "vibe/runtime.py",
        "vibe/ui_device_channel_routes.py",
        "vibe/ui_server.py",
    )
    all_paths = (*added, *deleted, *modified)
    assert len(all_paths) == 219

    # Proof of the original miss: the standard portfolio (without windows-device-start /
    # windows-service-start) ran identity/install/migration/shared but skipped windows-model-hub.
    old_groups, old_jobs = _standard_portfolio(all_paths)
    assert old_groups == {"identity", "install", "migration", "shared"}
    assert "windows-model-hub" not in old_jobs

    # Replay the exact 219-file PR diff through scripts/ci_scope.py with FAST_PR_ENABLED=true.
    repo = make_repo(tmp_path / "pr4700")
    for path in (*modified, *deleted):
        write(repo, path, "# base\n")
    commit(repo)

    def apply_4700(root: Path) -> None:
        for path in (*modified, *added):
            write(root, path, "# pr 4700\n")
        for path in deleted:
            subprocess.run(["git", "-C", str(root), "rm", "-q", path], check=True)

    event, sha = synthetic_pr(repo, apply_4700)
    payload = tmp_path / "pr4700-event.json"
    output = tmp_path / "pr4700-scope.out"
    payload.write_text(json.dumps(event))
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/4700/merge",
        "GITHUB_EVENT_PATH": str(payload),
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(output),
        "FAST_PR_ENABLED": "true",
    }
    res = subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "windows-device-start" in res.stdout and "windows-service-start" in res.stdout

    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    dispatch = json.loads(outputs["dispatch_jobs"])
    assert outputs["portfolio"] == "true" and outputs["sensitive"] == "true" and outputs["docs_only"] == "false"
    assert dispatch["windows-model-hub"] == "run"
    assert {job for job, route in dispatch.items() if route == "run"} == old_jobs | {"windows-model-hub"}

    # Confirm both x64 and ARM64 matrix legs execute the upgrade + fresh-home installed-service
    # checks and sensitive-proof blocks on failure/cancelled/skipped.
    wmh_matrix = workflow()["jobs"]["windows-model-hub"]["strategy"]["matrix"]["include"]
    assert {entry["runner"] for entry in wmh_matrix} == {"windows-latest", "windows-11-arm"}
    sens_jobs = EXTRA | {"windows-model-hub", "windows-agent"}
    sens_needs = {job: {"result": "success" if dispatch[job] == "run" else "skipped"} for job in sens_jobs}
    sens_needs.update({gate: {"result": "skipped"} for gate in GATES})
    sens_needs["changes"] = {"result": "success", "outputs": outputs}
    verify("sensitive-proof", sens_needs)
    for bad_status in ("failure", "cancelled", "skipped"):
        with pytest.raises(ValueError, match="windows-model-hub"):
            verify("sensitive-proof", {**sens_needs, "windows-model-hub": {"result": bad_status}})


def _trace_ui_entry_graph(repo_root: Path, entry_rels: tuple[str, ...]) -> set[str]:
    """Trace transitive local UI imports for drift guards; reject non-node_modules globs."""
    import re
    from scripts.ci_desktop_bootstrap_paths import (
        _CSS_IMPORT_RE,
        _CSS_URL_RE,
        _HTML_ATTR_RE,
        _TRIPLE_SLASH_RE,
        _TS_PATTERNS,
        _resolve_local_spec,
        _strip_comments,
    )

    root = repo_root.resolve()
    aliases = {"@/": (root / "ui/src").resolve()}
    glob_call_re = re.compile(r"""\bimport\.meta\.glob(?:\s*<[^>]*>)?\s*\(([\s\S]*?)\)""")
    str_lit_re = re.compile(r"""(['"])([^'"]+)\1""")

    visited: set[str] = set()
    queue = [(root / rel).resolve() for rel in entry_rels]
    while queue:
        cur = queue.pop(0)
        rel = cur.relative_to(root).as_posix()
        if rel in visited:
            continue
        visited.add(rel)
        text = cur.read_text(encoding="utf-8", errors="replace")
        suffix = cur.suffix.lower()
        specs: list[str] = []
        if suffix in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
            for match in _TRIPLE_SLASH_RE.finditer(text):
                specs.append(match.group("spec"))
            cleaned = _strip_comments(text)
            for gmatch in glob_call_re.finditer(cleaned):
                first_arg = gmatch.group(1).split(",", 1)[0]
                patterns = [m.group(2) for m in str_lit_re.finditer(first_arg)]
                assert patterns, f"Unparseable import.meta.glob in {rel}"
                for pat in patterns:
                    clean_pat = pat.lstrip("!")
                    if rel == "ui/src/lib/emojiStills.ts" and clean_pat == "../assets/noto/*.webp":
                        continue  # Pictures by their address (`?url`), never code.
                    assert clean_pat.startswith("/node_modules/"), (
                        f"Non-node_modules import.meta.glob in {rel}: {pat!r} "
                        "(review desktop-shell scope before adding dynamic UI globs)"
                    )
            for pattern in _TS_PATTERNS:
                for match in pattern.finditer(cleaned):
                    specs.append(match.group("spec"))
        elif suffix == ".css":
            cleaned = _strip_comments(text)
            for match in _CSS_IMPORT_RE.finditer(cleaned):
                specs.append(match.group("spec"))
            for match in _CSS_URL_RE.finditer(cleaned):
                spec = match.group("spec")
                if not spec.startswith(("data:", "http:", "https:", "#")):
                    specs.append(spec)
        elif suffix == ".html":
            cleaned = re.sub(r"<!--[\s\S]*?-->", "", text)
            for match in _HTML_ATTR_RE.finditer(cleaned):
                spec = match.group("spec")
                if not spec.startswith(("http:", "https:", "mailto:", "data:", "#")):
                    specs.append(spec)
        for spec in dict.fromkeys(specs):
            dst, _ = _resolve_local_spec(root, cur, spec, aliases)
            if dst is not None:
                try:
                    drel = dst.relative_to(root).as_posix()
                except ValueError:
                    continue
                if drel not in visited:
                    queue.append(dst)
    return visited


def test_mobile_ui_remains_unreachable_from_desktop_bootstrap_workbench_and_probes():
    """Drift guard: ui/src/mobile/ may stay off desktop-shell only while zero
    desktop bootstrap, Workbench (ui/dist), composer probe, or desktop/ files
    import or read it."""
    from scripts.ci_desktop_bootstrap_paths import trace_desktop_bootstrap_build_graph

    graphs = {
        "desktop_bootstrap": trace_desktop_bootstrap_build_graph(ROOT),
        "workbench": _trace_ui_entry_graph(ROOT, ("ui/index.html", "ui/src/main.tsx")),
        "composer_caret_probe": _trace_ui_entry_graph(
            ROOT, ("ui/e2e/voice-shortcut/fixture.html", "ui/e2e/voice-shortcut/fixture.tsx")
        ),
    }
    for name, files in graphs.items():
        mobile_hits = sorted(p for p in files if p.startswith("ui/src/mobile/"))
        assert not mobile_hits, f"{name} now imports mobile-only files: {mobile_hits}"

    # Verify desktop/ source/script/config files do not reference ui/src/mobile/ in executable lines.
    for path in (ROOT / "desktop").rglob("*"):
        if (
            not path.is_file()
            or path.suffix in {".md", ".png", ".icns", ".ico", ".patch", ".lock"}
            or "node_modules" in path.parts
            or "target" in path.parts
        ):
            continue
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "#", "*", "/*")):
                continue
            assert "ui/src/mobile" not in line, f"{rel}:{lineno} references ui/src/mobile"


def test_desktop_shell_pr_admission_narrowing_direct_inputs_and_edge_cases(tmp_path: Path):
    from scripts.ci_desktop_bootstrap_paths import desktop_bootstrap_route
    from scripts.ci_fast_pr import EXTRA, LINUX, PROOFS, selected
    from scripts.ci_scope import (
        DESKTOP_SHELL_DIRECT_FILES,
        is_direct_desktop_shell_path,
        matches_desktop_contract,
    )
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write

    # Every declared direct desktop-shell file exists in the repository.
    for rel in sorted(DESKTOP_SHELL_DIRECT_FILES):
        assert (ROOT / rel).is_file(), f"stale DESKTOP_SHELL_DIRECT_FILES entry: {rel}"

    # 1. Latest Product ruling (superseding 2B): shared ui/src/i18n/{en,zh}.json
    # do NOT dispatch macOS/Windows desktop-shell alone, together, or when mixed
    # with unrelated sensitive backend/UI files — instead they are guarded on
    # every PR by `changes` (`scripts/ci_desktop_i18n_contract.py`), `ui-checks`
    # (`desktop_bootstrap == "run"`), and `ui-tests` (Vitest).
    for shared_paths in (
        ("ui/src/i18n/en.json",),
        ("ui/src/i18n/zh.json",),
        ("ui/src/i18n/en.json", "ui/src/i18n/zh.json"),
    ):
        sc = scope(*shared_paths)
        g_s, j_s = selected(sc)
        assert g_s == set() and j_s == {"ui-checks", "ui-tests", "build-linux-artifacts", "unit-test-shards"}, shared_paths
        assert desktop_bootstrap_route("PR", sc, desktop_shell_dispatched="skip") == "run", shared_paths

    # Shared en/zh mixed with unrelated sensitive boundaries keeps those proofs
    # without adding desktop-shell.
    for paths, expected_groups, expected_extra in (
        (("ui/src/i18n/en.json", "vibe/binding_admission.py"), {"identity"}, IDENTITY_PRODUCERS),
        (("ui/src/i18n/zh.json", "storage/vault_policy.py"), {"vault"}, {"ui-browser-checks", "windows-control-ipc"}),
        (("ui/src/i18n/en.json", "ui/src/i18n/zh.json", "vibe/upgrade.py"), {"install", "windows-service-start"}, {"install-upgrade-shards", "macos-native-checks", "windows-install-smoke-runners", "windows-model-hub"}),
        (("ui/src/i18n/en.json", "scripts/ci_scope.py"), {"shared"}, {"manifest-consistency"}),
    ):
        groups, jobs = selected(scope(*paths))
        assert groups == expected_groups and jobs - LINUX == expected_extra, paths
        assert {"ui-checks", "ui-tests", "build-linux-artifacts", "unit-test-shards"} <= jobs, paths
        assert "desktop-shell" not in jobs, paths

    # Shared en/zh mixed with real desktop inputs or explicit full-sensitive
    # markers STILL dispatch desktop-shell.
    for paths in (
        ("ui/src/i18n/en.json", "desktop/src-tauri/src/lib.rs"),
        ("ui/src/i18n/zh.json", "ui/src/i18n/desktop/zh.json"),
        ("ui/src/i18n/en.json", "ui/src/components/update/versions.ts"),
        ("ui/src/i18n/en.json", "scripts/desktop_release.py"),
        ("ui/src/i18n/en.json", ".github/sensitive-requests/pr-4980.md"),
        ("ui/src/i18n/zh.json", ".github/request-sensitive-checks.md"),
    ):
        groups, jobs = selected(scope(*paths))
        assert "desktop" in groups and "desktop-shell" in jobs, paths

    # Desktop-dedicated catalogs under ui/src/i18n/desktop/ are NOT exempted:
    # they still trigger desktop-shell standalone and mixed.
    for i18n_path in (
        "ui/src/i18n/desktop/en.json",
        "ui/src/i18n/desktop/zh.json",
        "ui/src/i18n/desktop/index.ts",
    ):
        sc = scope(i18n_path)
        g_d, j_d = selected(sc)
        assert g_d == {"desktop"} and j_d - LINUX == {"desktop-shell"}, i18n_path
        assert {"ui-checks", "ui-tests", "build-linux-artifacts", "unit-test-shards"} <= j_d, i18n_path
        assert desktop_bootstrap_route("PR", sc, desktop_shell_dispatched="run") == "skip"
        mixed_groups, mixed_jobs = selected(scope(i18n_path, "vibe/binding_admission.py"))
        assert {"desktop", "identity"} <= mixed_groups, i18n_path
        assert (IDENTITY_PRODUCERS | {"desktop-shell", "ui-checks", "ui-tests", "build-linux-artifacts", "unit-test-shards", "ruff"}) <= mixed_jobs, i18n_path

    # Existing fast Linux `changes` job runs `scripts/ci_desktop_i18n_contract.py`
    # unconditionally on all PRs (including docs-only), merge groups, and master.
    changes_steps = workflow()["jobs"]["changes"]["steps"]
    i18n_steps = [
        s for s in changes_steps
        if "python3 scripts/ci_desktop_i18n_contract.py" in s.get("run", "")
    ]
    assert len(i18n_steps) == 1
    assert "if" not in i18n_steps[0]

    # 2. Direct desktop-shell scripts, signing/updater boundaries (#4973),
    # #4310 updater-ui, and direct Rust cross-root reads/fixtures trigger
    # desktop-shell standalone.
    for direct_path in (
        "scripts/desktop_release.py",
        "scripts/desktop_debug_cache.py",
        "scripts/ci_desktop_debug_artifact.py",
        "scripts/desktop_prep_lanes.py",
        "scripts/certum_signing.py",
        "scripts/desktop_updater.py",
        "desktop/updater/public-key.txt",
        "ui/src/components/update/versions.ts",
        "ui/src/components/VersionBadge.tsx",
        "ui/src/pet/petBridge.ts",
        "ui/src/lib/desktopShell.ts",
        "ui/src/lib/applicationRoutes.ts",
        "ui/src/apps/nativeWindowCloseGuard.ts",
        "ui/index.html",
        "ui/src/index.css",
        "ios/Avibe/Resources/InfoPlist.xcstrings",
        "tests/fixtures/desktop_startup_process.py",
        "tests/fixtures/desktop_ready_external_controller_bundled_ui.json",
        "tests/fixtures/desktop_endpoint_replace_runtime.json",
        "tests/fixtures/desktop_update_control.json",
        "tests/fixtures/desktop_update_status_available.json",
        "tests/fixtures/desktop_i18n_locked_copy.json",
        "tests/e2e/drivers/loopback_guard_site/sitecustomize.py",
    ):
        groups, jobs = selected(scope(direct_path))
        assert "desktop" in groups and "desktop-shell" in jobs, direct_path

    # 3. Ruling 1 & narrowed run->skip classes: mobile-only files, Vault/engine
    # signing paths, Linux-only updater/signing pytest files, desktop_gate text
    # fixtures, and Vitest test files do NOT trigger desktop-shell (standalone
    # OR mixed with unrelated sensitive boundaries), while preserving all
    # applicable non-desktop proofs (identity, vault, windows-control-ipc,
    # ui-browser-checks, manifest-consistency).
    for paths, expected_groups, expected_extra in (
        # Mobile-only UI (standalone + mixed with admission or ios workflow)
        (("ui/src/mobile/bridge.ts",), set(), set()),
        (("ui/src/mobile/MobileOnboarding.tsx", "vibe/binding_admission.py"), {"identity"}, IDENTITY_PRODUCERS),
        (("ui/src/mobile/MobileOnboarding.tsx", ".github/workflows/ios-gate.yml"), {"identity", "shared"}, IDENTITY_PRODUCERS | {"manifest-consistency"}),
        (("ui/src/mobile/InstanceList.tsx", ".github/workflows/ios-gate.yml"), {"shared"}, {"manifest-consistency"}),
        # Vault crypto signing (no longer hijacked by 'signing' substring)
        (("storage/vault_signing_input.py",), {"identity", "vault"}, {"ui-browser-checks", "windows-control-ipc"}),
        (("storage/vault_policy.py", "tests/fixtures/vault_signing/bip340.csv", "tests/test_vault_signing_policy.py", "ui/src/lib/vaultSigningPolicy.ts"), {"identity", "vault"}, {"ui-browser-checks", "windows-control-ipc"}),
        # Model Hub engine signing (exact 9226b3ed1c class)
        (("scripts/model_hub_engine_signing_key.py", "tests/test_model_hub_engine_signing_key.py", "scripts/ci_targeted_paths.py"), {"identity", "shared"}, IDENTITY_PRODUCERS | {"manifest-consistency"}),
        # Linux-only desktop updater/signing pytest files (exact e9419be08a class)
        ((".github/workflows/desktop-package.yml", "tests/test_desktop_release.py", "tests/test_desktop_updater.py"), {"shared"}, {"manifest-consistency"}),
        # desktop_gate text fixtures (exact 5fe190760a class)
        (("scripts/desktop_gate/tests/fixtures/codesign_dvv_adhoc.txt", "scripts/desktop_gate/tests/fixtures/record_malformed.json"), {"shared"}, {"manifest-consistency"}),
        # Vitest test files & i18n tsconfig guard mixed with unrelated sensitive file
        (("ui/src/i18n/keyCoverage.test.ts", "ui/src/lib/native.test.ts", "ui/src/lib/useNativeOuterScrollLock.test.tsx", "vibe/binding_admission.py"), {"identity"}, IDENTITY_PRODUCERS),
        (("ui/src/i18n/tsconfig.guard.json", "vibe/binding_admission.py"), {"identity", "shared"}, IDENTITY_PRODUCERS | {"manifest-consistency"}),
    ):
        groups, jobs = selected(scope(*paths))
        assert groups == expected_groups and jobs - LINUX == expected_extra, paths
        assert "desktop-shell" not in jobs, paths

    # 4. Explicit full-sensitive markers, malformed paths, and MASTER_FULL fail closed.
    assert selected(scope(".github/request-sensitive-checks.md")) == (set(PROOFS), set(LINUX | EXTRA))
    assert selected(scope(".github/sensitive-requests/pr-999.md")) == (set(PROOFS), set(LINUX | EXTRA))
    assert is_direct_desktop_shell_path("../escape") is True
    assert matches_desktop_contract("ui\\src\\mobile\\bridge.ts") is True
    assert make_plan("MASTER_FULL")["jobs"]["desktop-shell"] == "run"
    assert make_plan("MG_THIN")["jobs"]["desktop-shell"] == "skip"

    # 5. End-to-end scripts/ci_scope.py (FAST_PR_ENABLED=true) on real Git PR
    # diffs: shared en.json/zh.json skip desktop-shell while running Linux
    # desktop_bootstrap; desktop-dedicated ui/src/i18n/desktop/en.json (and its
    # two-tree rename/delete) still run desktop-shell; mobile-only rename skips.
    def run_scope_cli(repo: Path, event: dict, sha: str, tag: str) -> dict[str, str]:
        payload = tmp_path / f"{tag}-event.json"
        output = tmp_path / f"{tag}-scope.out"
        payload.write_text(json.dumps(event))
        env = {
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/4999/merge",
            "GITHUB_EVENT_PATH": str(payload),
            "GITHUB_SHA": sha,
            "GITHUB_OUTPUT": str(output),
            "FAST_PR_ENABLED": "true",
        }
        subprocess.run([sys.executable, str(ROOT / "scripts/ci_scope.py")], cwd=repo, env=env, check=True)
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    for tag, rel_path in (("en-only", "ui/src/i18n/en.json"), ("zh-only", "ui/src/i18n/zh.json")):
        repo = make_repo(tmp_path / f"repo-{tag}")
        write(repo, rel_path, '{"a": 1}\n')
        commit(repo)
        event, sha = synthetic_pr(repo, lambda r, p=rel_path: write(r, p, '{"a": 2}\n'))
        outputs = run_scope_cli(repo, event, sha, tag)
        dispatch = json.loads(outputs["dispatch_jobs"])
        assert dispatch["desktop-shell"] == "skip", tag
        assert outputs["desktop_bootstrap"] == "run", tag

    # Two-tree rename/delete of desktop-dedicated ui/src/i18n/desktop/en.json
    # still triggers desktop-shell (--no-renames sees the deleted old path).
    repo_ren = make_repo(tmp_path / "repo-rename-desktop-i18n")
    write(repo_ren, "ui/src/i18n/desktop/en.json", '{"a": 1}\n')
    commit(repo_ren)

    def rename_desktop_i18n(r: Path) -> None:
        subprocess.run(["git", "-C", str(r), "rm", "-q", "ui/src/i18n/desktop/en.json"], check=True)
        write(r, "docs/moved.md", "# moved\n")

    ev_ren, sha_ren = synthetic_pr(repo_ren, rename_desktop_i18n)
    out_ren = run_scope_cli(repo_ren, ev_ren, sha_ren, "rename-desktop-i18n")
    assert json.loads(out_ren["dispatch_jobs"])["desktop-shell"] == "run"

    # Two-tree rename/delete of mobile-only bridge.ts stays off desktop-shell.
    repo_mob = make_repo(tmp_path / "repo-rename-mobile")
    write(repo_mob, "ui/src/mobile/bridge.ts", "export const x = 1;\n")
    commit(repo_mob)

    def rename_mobile(r: Path) -> None:
        subprocess.run(["git", "-C", str(r), "rm", "-q", "ui/src/mobile/bridge.ts"], check=True)
        write(r, "ui/src/mobile/bridge_v2.ts", "export const x = 1;\n")

    ev_mob, sha_mob = synthetic_pr(repo_mob, rename_mobile)
    out_mob = run_scope_cli(repo_mob, ev_mob, sha_mob, "rename-mobile")
    assert json.loads(out_mob["dispatch_jobs"])["desktop-shell"] == "skip"


def test_domain_isolated_pr_routing_and_artifact_dependency_completeness():
    """Domain-isolated PR routing skips provably-unaffected domains and never drops artifact producers."""
    from scripts.ci_fast_pr import (
        ARTIFACT_CONSUMING_EXTRAS,
        LINUX,
        browser_smoke_routes,
        selected,
        verify,
    )

    # 1. Every producer job in lint.yml that needs build-linux-artifacts must be in ARTIFACT_CONSUMING_EXTRAS.
    wf_jobs = workflow()["jobs"]
    gates = {"fast-gate", "sensitive-proof", "master-full-backstop", "unit-tests", "install-upgrade-regression", "windows-install-smoke"}
    consumers = {
        name for name, job in wf_jobs.items()
        if name not in gates and "build-linux-artifacts" in (
            [job["needs"]] if isinstance(job.get("needs"), str) else job.get("needs", [])
        )
    }
    assert consumers <= ARTIFACT_CONSUMING_EXTRAS, f"Missing artifact consumers: {consumers - ARTIFACT_CONSUMING_EXTRAS}"

    # 2. Pure UI PR skips Python shards, ruff, migration-release-guard, show-router, npm-wrapper.
    assert selected(scope("ui/src/App.tsx")) == (set(), {"ui-checks", "ui-tests", "build-linux-artifacts"})
    assert browser_smoke_routes("PR", scope("ui/src/App.tsx"), False) == ("run", "run")

    # 3. UI files read by Python unit tests (including write-fence sources & fixtures) keep unit-test-shards.
    for ui_contract_path in (
        "ui/src/context/ApiContext.tsx",
        "ui/src/lib/hostedActivity.fixture.json",
        "ui/src/lib/signOutGeneration.ts",
        "ui/src/lib/localStore/index.ts",
        "ui/src/lib/bootSession.ts",
        "ui/src/lib/addressRetired.ts",
        "ui/src/lib/support.ts",
    ):
        assert "unit-test-shards" in selected(scope(ui_contract_path))[1], ui_contract_path

    # 3b. Shared contract fixtures & cross-language mirror files trigger ui-checks and ui-tests.
    for shared_ui_input in (
        "tests/fixtures/citation_consumer_bridge.json",
        "tests/fixtures/citation_body_digest.json",
        "tests/fixtures/link_destination_matrix.json",
        "tests/fixtures/message_answer_contract_vectors.json",
        "docs/plans/model-hub-contracts/source-create.schema.json",
        "docs/plans/model-hub-contracts/source.schema.json",
        "docs/plans/web-ui-first-load.md",
        "vibe/backend_model_catalog.py",
        "vibe/model_hub_client.py",
        "desktop/src-tauri/src/lib.rs",
    ):
        assert {"ui-checks", "ui-tests"} <= selected(scope(shared_ui_input))[1], shared_ui_input

    # 4. Pure Desktop Rust PR skips all 8 Linux jobs and browser smoke; runs desktop-shell only.
    assert selected(scope("desktop/src-tauri/src/computer_use.rs")) == ({"desktop"}, {"desktop-shell"})
    assert browser_smoke_routes("PR", scope("desktop/src-tauri/src/computer_use.rs"), False) == ("skip", "skip")

    # 5. Desktop files read by Python unit tests keep unit-test-shards alongside desktop-shell.
    for desk_contract in (
        "desktop/src-tauri/src/updater.rs",
        "desktop/runtime-host/src/update.rs",
        "desktop/cua-driver/sources.json",
        "desktop/runtime-host/tests/fixtures/recurring-command-run.json",
    ):
        assert {"desktop-shell", "unit-test-shards"} <= selected(scope(desk_contract))[1], desk_contract

    # 6. Pure Python backend PR skips UI checks/tests, migration-release-guard, show-router, npm-wrapper, build-artifacts, U1.
    assert selected(scope("core/handlers/model_hub/gateway.py")) == (set(), {"ruff", "unit-test-shards"})
    assert browser_smoke_routes("PR", scope("core/handlers/model_hub/gateway.py"), False) == ("run", "skip")

    # 7. Storage/migration PR runs migration-release-guard; Show PR runs show-router-integration; npm PR runs npm-wrapper.
    assert "migration-release-guard" in selected(scope("storage/migrations.py"))[1]
    assert "show-router-integration" in selected(scope("vibe/show_runtime.py"))[1]
    assert "npm-wrapper" in selected(scope("npm/avibe/index.js"))[1]

    # 8. Pure iOS PR runs unit-test-shards only and skips browser smoke.
    assert selected(scope("ios/Avibe/NavigationPolicy.swift")) == (set(), {"unit-test-shards"})
    assert browser_smoke_routes("PR", scope("ios/Avibe/NavigationPolicy.swift"), False) == ("skip", "skip")

    # 9. Shared/unknown/non-portable/non-PR diffs fail closed to full LINUX and full smoke.
    assert selected(scope("pyproject.toml"))[1] >= LINUX
    assert selected(scope("unknown/file.txt")) == (set(), LINUX)
    assert browser_smoke_routes("PR", scope("pyproject.toml"), False) == ("run", "run")
    assert browser_smoke_routes("MASTER_FULL", None, False) == ("run", "run")
    assert browser_smoke_routes("PR", scope("docs/guide.md"), True) == ("skip", "skip")

    # 10. fast-gate accepts valid domain-isolated skips, but rejects forged all-skip non-docs PRs.
    ui_dispatch = {job: ("run" if job in {"ui-checks", "ui-tests", "build-linux-artifacts"} else "skip") for job in FAST | PR_TESTS | HEAVY}
    ui_needs = {job: {"result": "success" if ui_dispatch[job] == "run" else "skipped"} for job in LINUX}
    ui_needs["ui-browser-targeted"] = {"result": "skipped"}
    ui_needs["desktop-clippy"] = {"result": "skipped"}
    ui_needs["changes"] = {
        "result": "success",
        "outputs": {
            "portfolio": "true",
            "docs_only": "false",
            "dispatch_jobs": json.dumps(ui_dispatch),
            "ui_browser_targeted_mode": "skip",
            "ui_browser_targeted_specs": "[]",
            "desktop_clippy": "skip",
        },
    }
    verify("fast-gate", ui_needs)

    all_skip = dict.fromkeys(FAST | PR_TESTS | HEAVY, "skip")
    forged_needs = {job: {"result": "skipped"} for job in LINUX}
    forged_needs["ui-browser-targeted"] = {"result": "skipped"}
    forged_needs["desktop-clippy"] = {"result": "skipped"}
    forged_needs["changes"] = {
        "result": "success",
        "outputs": {
            "portfolio": "true",
            "docs_only": "false",
            "dispatch_jobs": json.dumps(all_skip),
            "ui_browser_targeted_mode": "skip",
            "ui_browser_targeted_specs": "[]",
            "desktop_clippy": "skip",
        },
    }
    with pytest.raises(ValueError, match="at least one producer"):
        verify("fast-gate", forged_needs)

    # 11. UI-wide Python contracts run inside ui-checks whenever unit-test-shards is skipped,
    #     and changes runs the stdlib desktop-mobile boundary check on every PR.
    ui_steps = "\n".join(s.get("run", "") for s in wf_jobs["ui-checks"]["steps"])
    for contract_test in (
        "tests/test_backend_registration_contract.py",
        "tests/test_show_page_legacy_ui_removed.py",
        "tests/test_api_save_config_merge.py",
        "tests/test_ci_scope.py::test_mobile_ui_remains_unreachable_from_desktop_bootstrap_workbench_and_probes",
    ):
        assert contract_test in ui_steps, contract_test
    assert wf_jobs["changes"]["outputs"]["ui_vitest_guard"] == "${{ steps.scope.outputs.ui_vitest_guard }}"
    fallback = next(step for step in wf_jobs["ui-checks"]["steps"] if "-m pytest" in step.get("run", ""))
    assert fallback["env"]["UI_VITEST_GUARD"] == "${{ needs.changes.outputs.ui_vitest_guard }}"
    assert '${UI_VITEST_GUARD:+"$UI_VITEST_GUARD"}' in fallback["run"]
    changes_steps = "\n".join(s.get("run", "") for s in wf_jobs["changes"]["steps"])
    assert "scripts/ci_scope.py --check-desktop-mobile-boundary" in changes_steps


def test_cross_domain_file_reads_have_no_routing_drift():
    """Drift guard: every non-comment cross-domain file reference is covered by ci_fast_pr routing."""
    import re
    from scripts.ci_fast_pr import (
        _is_python_unit_independent,
        _is_shared_or_uncertain_for_linux,
        _needs_ui_jobs,
    )

    def strip_js_comments(src: str) -> str:
        src = re.sub(r"/\*[\s\S]*?\*/", "", src)
        return "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("//"))

    def strip_py_comments(src: str) -> str:
        return "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))

    outside_ui: set[str] = set()
    for top in ("core", "modules", "vibe", "storage", "config", "tests", "desktop", "ios", "docs", "assets", "skills", "scripts", "npm"):
        base = ROOT / top
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", "target", "__pycache__", ".git")]
            for fn in filenames:
                outside_ui.add((Path(dirpath) / fn).relative_to(ROOT).as_posix())

    missing_ui_inputs: dict[str, set[str]] = {}
    for path in sorted((ROOT / "ui").rglob("*")):
        if not path.is_file() or path.suffix not in {".ts", ".tsx", ".js", ".mjs", ".cjs"}:
            continue
        rel = path.relative_to(ROOT).as_posix()
        if any(skip in rel for skip in ("/node_modules/", "/dist/", "/release/", "/legacy/")):
            continue
        src = strip_js_comments(path.read_text(encoding="utf-8", errors="ignore"))
        cands: set[str] = set()
        for match in re.finditer(r"""['"`]((?:\.\./)*[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+)['"`]""", src):
            cand = match.group(1)
            while cand.startswith("../"):
                cand = cand[3:]
            if cand in outside_ui:
                cands.add(cand)
        for match in re.finditer(r"""(?:resolve|join)\(([^)]+)\)""", src):
            segs = re.findall(r"""['"]([^'"]+)['"]""", match.group(1))
            for i in range(len(segs)):
                cand = "/".join(segs[i:]).lstrip("./")
                while cand.startswith("../"):
                    cand = cand[3:]
                if cand in outside_ui:
                    cands.add(cand)
        for cand in cands:
            if not _needs_ui_jobs(cand) and not _is_shared_or_uncertain_for_linux(cand):
                missing_ui_inputs.setdefault(cand, set()).add(rel)

    assert not missing_ui_inputs, (
        f"ui/ references external repo files not routed to ui-checks/ui-tests: {sorted(missing_ui_inputs)}"
    )

    ui_and_desk: set[str] = set()
    for top in ("ui", "desktop"):
        base = ROOT / top
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", "target", "__pycache__", ".git", "dist", "release", "legacy")]
            for fn in filenames:
                ui_and_desk.add((Path(dirpath) / fn).relative_to(ROOT).as_posix())

    meta_ci_tests = {
        "tests/test_ci_scope.py",
        "tests/test_ci_docs_only.py",
        "tests/test_ci_pipeline.py",
        "tests/test_ci_manifest_guard.py",
        "tests/test_ci_python_tia.py",
        "tests/test_ci_ui_vitest_tia.py",
        "tests/test_ci_ui_browser_tia.py",
        "tests/test_incus_regression.py",
    }
    missing_py_contracts: dict[str, set[str]] = {}
    for path in sorted((ROOT / "tests").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if "/e2e/" in rel or rel in meta_ci_tests:
            continue
        src = strip_py_comments(path.read_text(encoding="utf-8", errors="ignore"))
        cands = set()
        for match in re.finditer(r"""['"]((?:ui|desktop)/[a-zA-Z0-9_./-]+)['"]""", src):
            cand = match.group(1)
            if cand in ui_and_desk:
                cands.add(cand)
        for match in re.finditer(r"""(?:/\s*['"](?:ui|desktop)['"](?:\s*/\s*['"][^'"]+['"])+)""", src):
            cand = "/".join(re.findall(r"""['"]([^'"]+)['"]""", match.group(0)))
            if cand in ui_and_desk:
                cands.add(cand)
        for cand in cands:
            if _is_python_unit_independent(cand) and not _is_shared_or_uncertain_for_linux(cand):
                missing_py_contracts.setdefault(cand, set()).add(rel)

    assert not missing_py_contracts, (
        f"tests/ references ui/ or desktop/ files not routed to unit-test-shards: {sorted(missing_py_contracts)}"
    )

    # Show-router integration script reads shared repo fixtures directly; guard against drift.
    from scripts.ci_fast_pr import selected as fast_selected

    show_script = ROOT / "scripts/check_show_router.mjs"
    show_src = strip_js_comments(show_script.read_text(encoding="utf-8", errors="ignore"))
    missing_show_inputs: set[str] = set()
    for match in re.finditer(r"""['"`]([a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+)['"`]""", show_src):
        cand = match.group(1)
        if (ROOT / cand).is_file():
            if "show-router-integration" not in fast_selected(scope(cand))[1]:
                missing_show_inputs.add(cand)
    assert not missing_show_inputs, (
        f"scripts/check_show_router.mjs references repo files not routed to show-router-integration: {sorted(missing_show_inputs)}"
    )

    # Full-history guard inputs include probes launched in isolated interpreters,
    # not just modules imported by the pytest process.
    import ast

    lint_text = (ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8")
    mg_match = re.search(r"  migration-release-guard:\n([\s\S]+?)(?=\n  [a-z][a-z0-9-]+:\n)", lint_text)
    assert mg_match is not None
    mg_targets = set(re.findall(r"tests/[a-zA-Z0-9_./-]+\.py", mg_match.group(1)))
    mg_targets.update({"scripts/migration_release_guard.py", "scripts/ci_migration_release_guard_lanes.py"})

    def _by_path_inputs(file_path: Path) -> set[str]:
        # ROOT / 'tests/fixtures/…', Path(...).parent / 'fixtures' / '…',
        # with_name(...), subprocess argv and bare released_home probe names.
        # Resolve only real fixtures/scripts, not generated files in test homes.
        found = set()
        for node in ast.walk(ast.parse(file_path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                name = node.value
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                # Also handle a nested fixture directory split over several / operands.
                parts = []
                while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                    if not isinstance(node.right, ast.Constant) or not isinstance(node.right.value, str):
                        break
                    parts.append(node.right.value)
                    node = node.left
                name = "/".join(reversed(parts))
            else:
                continue
            if not re.fullmatch(r"[\w./-]+", name) or ".." in name or name.startswith("/"):
                continue
            if name.startswith("fixtures/"):
                name = f"tests/{name}"
            for base in ("tests/fixtures", "scripts"):
                candidate = name if name.startswith(base + "/") else f"{base}/{name}"
                if (ROOT / candidate).is_file():
                    found.add(candidate)
        return found

    def _py_imports(file_path: Path) -> set[str]:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="ignore"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
                for alias in node.names:
                    mods.add(f"{node.module}.{alias.name}")
        return mods

    def _resolve_repo_mod(mod: str, base: Path = ROOT) -> str | None:
        parts = mod.split(".")
        for n in range(len(parts), 0, -1):
            cand_py = base.joinpath(*parts[:n]).with_suffix(".py")
            if cand_py.is_file():
                return cand_py.relative_to(ROOT).as_posix()
            cand_pkg = base.joinpath(*parts[:n]) / "__init__.py"
            if cand_pkg.is_file():
                return cand_pkg.relative_to(ROOT).as_posix()
        return None

    mg_inputs: set[str] = set()
    for target in mg_targets:
        p = ROOT / target
        if not p.is_file():
            continue
        mg_inputs.add(target)
        for mod in _py_imports(p):
            resolved = _resolve_repo_mod(mod)
            if resolved and not resolved.startswith("tests/test_"):
                mg_inputs.add(resolved)
    # Keep the existing depth: direct imports of tests/ inputs, not the
    # imports of scripts called by path. A probe can select a tagged checkout
    # at runtime; conservatively route its repo imports even in that case.
    by_path = set(mg_targets)
    for f in mg_inputs:
        if f.startswith("tests/") or f in mg_targets:
            by_path.update(_by_path_inputs(ROOT / f))
    mg_inputs.update(by_path)
    for f in list(mg_inputs):
        if f.startswith("tests/") and f.endswith(".py"):
            for mod in _py_imports(ROOT / f):
                resolved = _resolve_repo_mod(mod)
                if not resolved and f.startswith("tests/fixtures/"):
                    # Isolated probes also import siblings via their own directory.
                    resolved = _resolve_repo_mod(mod, (ROOT / f).parent)
                if resolved:
                    mg_inputs.add(resolved)

    # Positive controls for discovery from the job and from a target's source.
    for path in ("tests/release_vault_measurement.py", "tests/fixtures/vault_measurement_writer.py"):
        assert path in by_path, path
        assert "migration-release-guard" in fast_selected(scope(path))[1], path

    missing_mg_inputs = sorted(
        f for f in mg_inputs
        if "migration-release-guard" not in fast_selected(scope(f))[1]
    )
    assert not missing_mg_inputs, (
        f"migration-release-guard inputs not routed to migration-release-guard: {missing_mg_inputs}"
    )


def test_ci_scope_cli_consumes_verified_runtime_map_on_pr_and_ignores_on_master(tmp_path):
    from scripts.ci_python_tia import MAX_SELECTED_FILES
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write

    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/leaf_dyn.py", "VAL = 1\n")
    write(repo, "core/hub.py", "from core.leaf_dyn import VAL\n")
    write(repo, "tests/test_dyn_hit.py", "def test_dyn():\n    assert True\n")
    measured = ["tests/test_dyn_hit.py"]
    for idx in range(MAX_SELECTED_FILES + 5):
        rel = f"tests/test_hub_{idx:03d}.py"
        write(repo, rel, "from core.hub import VAL\ndef test_h():\n    assert VAL\n")
        measured.append(rel)
    commit(repo)

    event, merge_sha = synthetic_pr(repo, lambda r: write(r, "core/leaf_dyn.py", "VAL = 2\n"))
    base_sha = event["pull_request"]["base"]["sha"]
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")

    measured_sorted = sorted(measured)
    runtime_map = {
        "schema_version": 1,
        "source_commit": base_sha,
        "source_run_id": "555",
        "max_tests_per_module": MAX_SELECTED_FILES,
        "measured_test_files": measured_sorted,
        "prefork_baseline_modules": [],
        "unbounded_modules": ["core/hub.py"],
        "module_to_tests": {"core/leaf_dyn.py": [measured_sorted.index("tests/test_dyn_hit.py")]},
        "fetch_context": {
            "verified": True,
            "effective_base_sha": base_sha,
            "commit_distance": 0,
            "drifted_files": [],
            "artifact_id": 1001,
            "run_id": 555,
        },
    }
    map_file = tmp_path / "runtime-map.json"
    map_file.write_text(json.dumps(runtime_map), encoding="utf-8")

    gh_out = tmp_path / "gh_out"
    pr_env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/99/merge",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_SHA": merge_sha,
        "GITHUB_OUTPUT": str(gh_out),
        "FAST_PR_ENABLED": "true",
    }
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py"), "--python-tia-runtime-map", str(map_file)],
        cwd=repo,
        env=pr_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs["unit_tia_mode"] == "selected"
    assert json.loads(outputs["unit_shards"]) == [0]
    assert json.loads(outputs["unit_total"]) == [1]
    assert json.loads(outputs["unit_tia_files"]) == ["tests/test_dyn_hit.py"]
    assert f"[runtime-map:{base_sha[:12]}]" in res.stdout

    # Mismatched effective_base_sha in fetch_context falls back cleanly to static AST (full here due to hub fanout).
    forged_map = {
        **runtime_map,
        "fetch_context": {**runtime_map["fetch_context"], "effective_base_sha": "f" * 40},
    }
    map_file.write_text(json.dumps(forged_map), encoding="utf-8")
    gh_out.unlink()
    res_forged = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py"), "--python-tia-runtime-map", str(map_file)],
        cwd=repo,
        env=pr_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_forged.returncode == 0, res_forged.stdout + res_forged.stderr
    forged_out = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert forged_out["unit_tia_mode"] == "full"
    assert json.loads(forged_out["unit_shards"]) == list(range(12))
    assert "base SHA does not match" in res_forged.stdout

    # MASTER_FULL ignores --python-tia-runtime-map completely.
    map_file.write_text(json.dumps(runtime_map), encoding="utf-8")
    gh_out.unlink()
    master_env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_OUTPUT": str(gh_out),
    }
    res_master = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py"), "--python-tia-runtime-map", str(map_file)],
        cwd=repo,
        env=master_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_master.returncode == 0, res_master.stdout + res_master.stderr
    master_out = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert master_out["mode"] == "MASTER_FULL"
    assert master_out["unit_tia_mode"] == "full"
    assert json.loads(master_out["unit_shards"]) == list(range(12))
    assert json.loads(master_out["unit_python"]) == ["3.12", "3.15"]
    assert json.loads(master_out["macos_native_checks"]) == {
        "lifecycle": "run",
        "web_fetch": "run",
        "installer": "run",
    }
    assert json.loads(master_out["macos_native_targets"]) == ["macos-15", "macos-15-intel"]


def test_macos_native_checks_consolidation_routing_isolation_and_fail_closed_validation():
    jobs = workflow()["jobs"]
    assert "web-fetch-macos" not in jobs
    assert all(
        not item["runner"].startswith("macos")
        for item in jobs["model-hub-lifecycle-native"]["strategy"]["matrix"]["include"]
    )
    assert jobs["install-upgrade-shards"]["strategy"]["matrix"]["runner"] == ["ubuntu-latest"]

    macos = jobs["macos-native-checks"]
    assert macos["env"]["AVIBE_CI_JUNIT_DIR"] == "${{ github.workspace }}/ci-junit"
    assert macos["strategy"]["matrix"]["target"] == "${{ fromJSON(needs.changes.outputs.macos_native_targets) }}"
    step_runs = "\n".join(step.get("run", "") for step in macos["steps"])
    step_envs = json.dumps([step.get("env", {}) for step in macos["steps"]])
    for token in (
        "venv-lifecycle",
        "venv-web-fetch",
        "venv-installer",
        "avibe-lifecycle",
        "avibe-web-fetch",
        "avibe-installer",
        "tmp-lifecycle",
        "tmp-web-fetch",
        "tmp-installer",
    ):
        assert token in step_runs or token in step_envs, f"missing isolated path token: {token}"

    # Selective routing across modes and domains.
    from scripts.ci_fast_pr import selected

    for wake_path in ("core/macos_desktop_wake.py", "tests/test_macos_desktop_wake.py"):
        wake_groups, wake_jobs = selected(scope(wake_path))
        assert "macos-desktop-wake" in wake_groups
        assert {"macos-native-checks", "model-hub-lifecycle-native"} <= wake_jobs

    master_plan = make_plan("MASTER_FULL")
    assert macos_native_plan("MASTER_FULL", None, dispatch=master_plan["jobs"]) == (
        {"lifecycle": "run", "web_fetch": "run", "installer": "run"},
        ["macos-15", "macos-15-intel"],
    )
    thin_plan = make_plan("MG_THIN")
    assert macos_native_plan("MG_THIN", None, dispatch=thin_plan["jobs"]) == (
        {"lifecycle": "skip", "web_fetch": "skip", "installer": "skip"},
        [],
    )
    for rel_path, expected_checks, expected_targets in (
        ("ui/src/App.tsx", {"lifecycle": "skip", "web_fetch": "skip", "installer": "skip"}, []),
        ("docs/guide.md", {"lifecycle": "skip", "web_fetch": "skip", "installer": "skip"}, []),
        ("vibe/ui_network_access.py", {"lifecycle": "skip", "web_fetch": "skip", "installer": "run"}, ["macos-15"]),
        ("vibe/upgrade.py", {"lifecycle": "skip", "web_fetch": "skip", "installer": "run"}, ["macos-15"]),
        ("core/controller.py", {"lifecycle": "run", "web_fetch": "skip", "installer": "skip"}, ["macos-15", "macos-15-intel"]),
        ("core/macos_desktop_wake.py", {"lifecycle": "run", "web_fetch": "skip", "installer": "skip"}, ["macos-15", "macos-15-intel"]),
        ("tests/test_macos_desktop_wake.py", {"lifecycle": "run", "web_fetch": "skip", "installer": "skip"}, ["macos-15", "macos-15-intel"]),
        ("core/web_fetch.py", {"lifecycle": "skip", "web_fetch": "run", "installer": "skip"}, ["macos-15", "macos-15-intel"]),
    ):
        sc = scope(rel_path)
        plan = make_plan("PR", sc)
        assert macos_native_plan("PR", sc, dispatch=plan["jobs"], portfolio=False) == (
            expected_checks,
            expected_targets,
        ), rel_path

    # Fail-closed matrix validation rejects missing, narrowed, or forged outputs.
    assert validate_macos_native_matrix(
        {
            "macos_native_checks": json.dumps({"lifecycle": "run", "web_fetch": "run", "installer": "run"}),
            "macos_native_targets": json.dumps(["macos-15", "macos-15-intel"]),
        },
        mode="MASTER_FULL",
        dispatch=master_plan["jobs"],
    ) == []
    for bad_outputs in (
        {},
        {
            "macos_native_checks": json.dumps({"lifecycle": "run", "web_fetch": "skip", "installer": "run"}),
            "macos_native_targets": json.dumps(["macos-15", "macos-15-intel"]),
        },
        {
            "macos_native_checks": json.dumps({"lifecycle": "run", "web_fetch": "run", "installer": "run"}),
            "macos_native_targets": json.dumps(["macos-15"]),
        },
        {
            "macos_native_checks": json.dumps({"lifecycle": "run", "web_fetch": "run", "installer": "run"}),
            "macos_native_targets": json.dumps(["macos-15", "self-hosted"]),
        },
    ):
        assert validate_macos_native_matrix(bad_outputs, mode="MASTER_FULL", dispatch=master_plan["jobs"])

    # Cannot skip macos-native-checks while install-upgrade-shards or model-hub-lifecycle-native runs.
    inconsistent = {**thin_plan["jobs"], "install-upgrade-shards": "run"}
    assert validate_macos_native_matrix(
        {
            "macos_native_checks": json.dumps({"lifecycle": "skip", "web_fetch": "skip", "installer": "skip"}),
            "macos_native_targets": json.dumps([]),
        },
        mode="PR",
        dispatch=inconsistent,
    )
    # Cannot run macos-native-checks with zero enabled sub-checks or mismatched targets.
    installer_plan = make_plan("PR", scope("vibe/upgrade.py"))
    assert validate_macos_native_matrix(
        {
            "macos_native_checks": json.dumps({"lifecycle": "skip", "web_fetch": "skip", "installer": "skip"}),
            "macos_native_targets": json.dumps([]),
        },
        mode="PR",
        dispatch=installer_plan["jobs"],
    )
    assert validate_macos_native_matrix(
        {
            "macos_native_checks": json.dumps({"lifecycle": "skip", "web_fetch": "skip", "installer": "run"}),
            "macos_native_targets": json.dumps(["macos-15", "macos-15-intel"]),
        },
        mode="PR",
        dispatch=installer_plan["jobs"],
    )


def test_mail_paths_select_native_windows_custody_without_browser_proofs():
    from scripts.ci_fast_pr import LINUX, selected

    steps = workflow()["jobs"]["windows-control-ipc"]["steps"]
    command = "python -m pytest tests/test_mail_custody.py tests/test_mail_identity.py -q -ra"
    assert any(step.get("run") == command and not step.get("if") and not step.get("continue-on-error")
               for step in steps)
    for path in ("vibe/mail_custody.py", "vibe/mail_identity.py", "tests/test_mail_custody.py",
                 "tests/test_mail_identity.py", "tests/fixtures/avault/mail_v1.json"):
        _, jobs = selected(scope(path))
        assert jobs - LINUX == {"windows-control-ipc"}, path
        assert "build-linux-artifacts" in jobs, path
        assert make_plan("PR", scope(path))["jobs"]["windows-control-ipc"] == "run", path


def test_windows_source_protocol_changes_run_the_installed_pair_and_native_tests():
    # A new client or even the fixture alone used to select only Linux, where
    # a synthetic transport cannot detect that an ending job killed the helper.
    from scripts.ci_fast_pr import selected
    from scripts.ci_scope import windows_source_pair_route

    for path in ("core/windows_source_process.py", "core/windows_source_service.py", "vibe/windows_source.py",
                 "tests/test_windows_source.py", "tests/e2e/windows_source_service.py", "tests/e2e/source_box.rs",
                 "vibe/vault_sources.py", "storage/vault_sources.py", "core/avault_verification.py"):
        changed = scope(path)._replace(verified_paths=(path,), verified_checkout="a" * 40)
        assert {"build-linux-artifacts", "windows-control-ipc"} <= selected(changed)[1], path
        assert windows_source_pair_route(changed) == "run"
    assert windows_source_pair_route(scope("docs/a.md")._replace(verified_paths=("docs/a.md",), verified_checkout="b" * 40)) == "skip"
    steps = workflow()["jobs"]["windows-control-ipc"]["steps"]
    assert any("tests/test_windows_source.py" in step.get("run", "") and not step.get("if") for step in steps)
    assert any("-m tests.e2e.windows_source_service" in step.get("run", "") and not step.get("continue-on-error")
               and step.get("if") == "needs.changes.outputs.windows_source_pair == 'run'" for step in steps)


def test_terminal_caller_paths_run_the_process_matrix_on_native_hosts():
    from scripts.ci_fast_pr import selected

    suites = ('tests/test_agent_at_a_terminal.py', 'tests/test_terminal_caller.py')
    hosts = {'macos-native-checks', 'windows-control-ipc'}
    for job in hosts:
        assert any(all(suite in step.get('run', '') for suite in suites) and not step.get('continue-on-error')
                   for step in workflow()['jobs'][job]['steps'])
    for path in ('vibe/local_caller.py', 'vibe/remote_allow.py', *suites):
        _, jobs = selected(scope(path))
        assert hosts | {'unit-test-shards', 'model-hub-lifecycle-native'} <= jobs, path
        assert all(make_plan('PR', scope(path))['jobs'][job] == 'run' for job in hosts), path


def test_connector_origin_paths_run_the_whole_file_on_windows():
    from scripts.ci_fast_pr import LINUX, selected

    steps = workflow()["jobs"]["windows-control-ipc"]["steps"]
    command = "python -m pytest -q -ra tests/test_ui_connector_origin.py"
    assert any(step.get("run") == command and not step.get("if") and not step.get("continue-on-error")
               for step in steps)
    for path in ("vibe/local_origin.py", "tests/test_ui_connector_origin.py"):
        _, jobs = selected(scope(path))
        assert jobs - LINUX == {"windows-control-ipc"}, path
        assert {"unit-test-shards", "build-linux-artifacts"} <= jobs, path
        assert make_plan("PR", scope(path))["jobs"]["windows-control-ipc"] == "run", path


def test_windows_startup_preload_paths_dispatch_windows_control_ipc_and_run_guard():
    """Startup preload guard runs in windows-control-ipc and is triggered by main/system_secrets/test edits."""
    from scripts.ci_fast_pr import LINUX, WINDOWS_STARTUP_PRELOAD_PATHS, selected

    ipc_steps = workflow()["jobs"]["windows-control-ipc"]["steps"]
    guard_step = next(
        step for step in ipc_steps
        if step.get("name") == "Verify startup overlap and worker preload boundaries on Windows"
    )
    assert "tests/test_restart_startup_exit.py" in guard_step["run"]
    assert not guard_step.get("if") and not guard_step.get("continue-on-error")

    assert WINDOWS_STARTUP_PRELOAD_PATHS == frozenset({
        "main.py",
        "vibe/system_secrets.py",
        "tests/test_restart_startup_exit.py",
    })
    for path in ("vibe/system_secrets.py", "tests/test_restart_startup_exit.py"):
        assert (ROOT / path).is_file(), path
        groups, jobs = selected(scope(path))
        assert groups == {"windows-startup-preload"}, path
        assert jobs - LINUX == {"windows-control-ipc"}, path
        assert {"ruff", "unit-test-shards", "build-linux-artifacts"} <= jobs, path
        assert make_plan("PR", scope(path))["jobs"]["windows-control-ipc"] == "run", path

    main_groups, main_jobs = selected(scope("main.py"))
    assert "windows-startup-preload" in main_groups
    assert "windows-control-ipc" in main_jobs


def test_desktop_clippy_routes_only_for_desktop_rust_and_gates_fast_gate():
    """PR desktop Clippy runs only for desktop Rust/Cargo edits and is fail-closed in fast-gate."""
    from scripts.ci_fast_pr import LINUX, verify
    from scripts.ci_scope import desktop_clippy_route, is_desktop_rust_path

    for rust_path in (
        "desktop/runtime-host/src/private_runtime.rs",
        "desktop/src-tauri/build.rs",
        "desktop/Cargo.toml",
        "desktop/Cargo.lock",
        "desktop/runtime-host/Cargo.toml",
        "desktop/rustfmt.toml",
    ):
        assert is_desktop_rust_path(rust_path), rust_path
        assert desktop_clippy_route("PR", scope(rust_path)) == "run", rust_path

    for non_rust_path in (
        "desktop/src/main.ts",
        "desktop/README.md",
        "desktop/package-lock.json",
        "vibe/cli_paths.py",
        ".github/workflows/lint.yml",
        "docs/README.md",
    ):
        assert not is_desktop_rust_path(non_rust_path), non_rust_path
        assert desktop_clippy_route("PR", scope(non_rust_path)) == "skip", non_rust_path

    # Non-PR modes and docs-only PRs skip; unroutable PRs fail closed to run.
    assert desktop_clippy_route("MASTER_FULL", None) == "skip"
    assert desktop_clippy_route("MG_THIN", scope("desktop/Cargo.lock")) == "skip"
    assert desktop_clippy_route("PR", scope("docs/guide.md"), docs_only=True) == "skip"
    assert desktop_clippy_route("PR", scope()._replace(routable=False)) == "run"

    # fast-gate enforces desktop-clippy disposition fail-closed.
    dispatch = dict.fromkeys(LINUX, "run")
    base_needs = {name: {"result": "success"} for name in LINUX}
    base_needs["ui-browser-targeted"] = {"result": "skipped"}
    base_needs["changes"] = {
        "result": "success",
        "outputs": {
            "mode": "PR",
            "portfolio": "true",
            "dispatch_jobs": json.dumps(dispatch),
            "unit_shards": json.dumps(unit_shards(True)),
            "unit_total": json.dumps([len(unit_shards(True))]),
            "unit_python": json.dumps(unit_python_versions("PR")),
            "ui_test_mode": "full",
            "ui_test_shards": json.dumps(ui_test_shards(True, mode="PR")),
            "ui_test_selected_files": "[]",
            "ui_browser_targeted_mode": "skip",
            "ui_browser_targeted_specs": "[]",
            "desktop_clippy": "run",
        },
    }
    verify("fast-gate", {**base_needs, "desktop-clippy": {"result": "success"}})
    for bad in ("failure", "cancelled", "skipped", ""):
        with pytest.raises(ValueError, match="desktop-clippy"):
            verify("fast-gate", {**base_needs, "desktop-clippy": {"result": bad}})
    skip_needs = copy.deepcopy(base_needs)
    skip_needs["changes"]["outputs"]["desktop_clippy"] = "skip"
    verify("fast-gate", {**skip_needs, "desktop-clippy": {"result": "skipped"}})
    with pytest.raises(ValueError, match="desktop-clippy"):
        verify("fast-gate", {**skip_needs, "desktop-clippy": {"result": "success"}})

    assert make_plan("PR", scope("main.py"))["jobs"]["windows-control-ipc"] == "run"
