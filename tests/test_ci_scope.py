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
    make_plan,
    mode_for_event,
    unit_python_versions,
    unit_shards,
    validate_plan,
)

ROOT = Path(__file__).resolve().parents[1]
FAST = {
    "ruff", "memory-insight-contract", "show-router-integration", "build-linux-artifacts",
    "migration-release-guard", "npm-wrapper", "ui-checks", "manifest-consistency",
    "python-smoke",
}
PR_TESTS = {"unit-test-shards", "ui-tests", "scenario-evidence", "model-hub-hosted-wire"}
HEAVY = {
    "ui-browser-checks", "ios-shell", "desktop-shell", "install-upgrade-shards", "web-fetch-runtime",
    "web-fetch-macos", "windows-install-smoke-runners", "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native",
}
GATES = {
    "unit-tests": {
        "unit-test-shards", "scenario-evidence", "ui-checks", "ui-tests", "ui-browser-checks",
        "model-hub-hosted-wire", "model-hub-lifecycle-native", "manifest-consistency", "python-smoke", "ios-shell", "desktop-shell",
        "ruff", "memory-insight-contract", "show-router-integration", "build-linux-artifacts",
        "migration-release-guard", "npm-wrapper",
    },
    "install-upgrade-regression": {"install-upgrade-shards"},
    "windows-install-smoke": {
        "windows-install-smoke-runners", "web-fetch-runtime", "web-fetch-macos", "windows-agent",
        "windows-model-hub", "windows-control-ipc",
    },
}
EVENT = {"PR": "pull_request", "MG_THIN": "merge_group", "MASTER_FULL": "push"}


def scope(*paths):
    return scope_of([("M", "100644", "100644", path) for path in paths], True)


@pytest.mark.parametrize("paths,expected", [
    (("ui/design/frames/vault/example.design.tsx", "docs/guide.md"), set()),
    (("assets/screenshots/example.png",), set()),
    (("ui/design/frame.ts", "desktop/src-tauri/src/main.rs"), {"ui-browser-checks", "desktop-shell", "install-upgrade-shards", "web-fetch-runtime", "web-fetch-macos", "windows-install-smoke-runners"}),
    (("ui/src/App.tsx",), {"ui-browser-checks"}),
    (("core/controller.py",), {"web-fetch-runtime", "windows-agent", "windows-model-hub", "windows-control-ipc", "model-hub-lifecycle-native"}),
    (("ios/Avibe/NavigationPolicy.swift",), {"ui-browser-checks", "ios-shell", "web-fetch-runtime"}),
    (("desktop/src-tauri/src/main.rs",), {"desktop-shell", "install-upgrade-shards", "web-fetch-runtime", "web-fetch-macos", "windows-install-smoke-runners"}),
    (("pyproject.toml",), HEAVY),
    (("install.ps1",), HEAVY),
    (("docs/guide.md",), set()),
    ((".github/workflows/lint.yml",), HEAVY),
    (("unknown/new.py",), HEAVY),
    (("ui/new-config.ts",), HEAVY),
    (("ui/src/mobile/bridge.ts",), {"ui-browser-checks", "ios-shell", "desktop-shell"}),
    (("ui/src/i18n/en.json",), {"ui-browser-checks", "desktop-shell"}),
    # desktop-shell's composer caret probe guards these.
    (("ui/src/components/workbench/Composer.tsx",), {"ui-browser-checks", "desktop-shell"}),
    (("ui/e2e/voice-shortcut/fixture.tsx",), {"ui-browser-checks", "desktop-shell"}),
    (("ui/src/components/workbench/Composer.layout.test.tsx",), {"ui-browser-checks"}),
])
def test_representative_pr_diffs_are_conservative(paths, expected):
    plan = make_plan("PR", scope(*paths))
    assert set(plan["jobs"]) == FAST | PR_TESTS | HEAVY
    assert all(plan["jobs"][job] == ("skip" if plan["docs_only"] else "run") for job in FAST | PR_TESTS)
    assert {job for job in HEAVY if plan["jobs"][job] == "run"} == expected - {"ios-shell"}
    # The same classification drives the visible but non-required PR iOS workflow.
    assert heavy_routes(scope(*paths))["ios-shell"] == ("run" if "ios-shell" in expected else "skip")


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
    plan = make_plan(mode, scope(*paths))
    jobs = FAST | PR_TESTS | HEAVY | GATES.keys() if gate == "master-full-backstop" else GATES[gate]
    shards = unit_shards(False)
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
    assert matrix_size(job, mode='PR') == 16
    assert matrix_size(job, mode='MASTER_FULL') == 32


def test_master_unit_shards_route_16_per_python_and_rollups_reject_missing_or_duplicate_shards(tmp_path):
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
    assert json.loads(routed["unit_shards"]) == list(range(16))
    assert json.loads(routed["unit_total"]) == [16]

    for gate in ("unit-tests", "master-full-backstop"):
        _, needs = fixture("MASTER_FULL", gate)
        kwargs = {"event_name": "push", "ref": "refs/heads/master"}
        assert check_gate(gate, needs, **kwargs) == []

        # Missing shard (15 shards instead of 16)
        missing = copy.deepcopy(needs)
        missing["changes"]["outputs"]["unit_shards"] = json.dumps(list(range(15)))
        assert any("missing shard" in problem for problem in check_gate(gate, missing, **kwargs))

        # Duplicate shard (same count 16, shard 0 repeated and shard 15 omitted)
        dup = copy.deepcopy(needs)
        dup["changes"]["outputs"]["unit_shards"] = json.dumps([0, *range(15)])
        problems = check_gate(gate, dup, **kwargs)
        assert any("duplicate shard" in problem for problem in problems)
        assert any("missing shard" in problem for problem in problems)

        # Extra shard (17 shards)
        extra = copy.deepcopy(needs)
        extra["changes"]["outputs"]["unit_shards"] = json.dumps(list(range(17)))
        assert any("unexpected shard" in problem for problem in check_gate(gate, extra, **kwargs))

        # Mismatched unit_total
        bad_total = copy.deepcopy(needs)
        bad_total["changes"]["outputs"]["unit_total"] = json.dumps([15])
        assert any("unit_total" in problem for problem in check_gate(gate, bad_total, **kwargs))

        # Dropped Python 3.15 on master
        dropped_py = copy.deepcopy(needs)
        dropped_py["changes"]["outputs"]["unit_python"] = json.dumps(["3.12"])
        assert any("unit_python" in problem for problem in check_gate(gate, dropped_py, **kwargs))

        # Master cannot opt into portfolio matrix
        forged_portfolio = copy.deepcopy(needs)
        forged_portfolio["changes"]["outputs"]["portfolio"] = "true"
        assert any("portfolio" in problem for problem in check_gate(gate, forged_portfolio, **kwargs))


def test_design_fixture_and_added_reserved_names_remain_covered():
    for path in ('ui/design/shell/storage.ts', 'ui/design/frames/chat/fixtures.ts'):
        assert heavy_routes(scope(path))['ui-browser-checks'] == 'run'
    for paths in [('assets/screenshots/aux.png',), ('assets/screenshots/safe.png', 'ui/design/aux.ts')]:
        changed = scope_of([('A', '000000', '100644', p) for p in paths], True)
        assert set(heavy_routes(changed).values()) == {'run'}


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text())


def test_workflow_routes_match_the_contract_and_every_producer_has_a_required_gate():
    jobs = workflow()["jobs"]
    assert set(jobs) == {"changes", "master-full-backstop", "fast-gate", "sensitive-proof", "advisory-ios"} | FAST | PR_TESTS | HEAVY | GATES.keys()
    leaves = {"ruff", "show-router-integration", "memory-insight-contract", "migration-release-guard", "npm-wrapper", "build-linux-artifacts"}
    for name in FAST | PR_TESTS | HEAVY:
        job = jobs[name]
        assert not job.get("continue-on-error")
        needs = job.get("needs")
        assert "changes" in ([needs] if isinstance(needs, str) else needs)
        if name == "scenario-evidence":
            assert job["if"] == "always() && needs.changes.result == 'success' && fromJSON(needs.changes.outputs.dispatch_jobs)['scenario-evidence'] == 'run'"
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
    assert data["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event_name == 'workflow_dispatch' && 'push' || github.event_name }}-${{ github.event.pull_request.number || github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    for filename in ("ios-shell.yml", "desktop-shell.yml", "web-fetch-runtime.yml"):
        called = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        assert set(called[True]) == {"workflow_call"}
        assert "concurrency" not in called
    assert data['jobs']['advisory-ios']['if'] == "needs.changes.outputs.advisory_ios == 'run'"
    for name in ("ios-shell", "desktop-shell", "web-fetch-runtime", "web-fetch-macos"):
        call = data["jobs"][name]
        assert call["uses"].startswith("./.github/workflows/")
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
    assert all(plan["jobs"][job] == "run" for job in FAST | PR_TESTS | (HEAVY - {"ios-shell"}))


def test_docs_fast_path_keeps_only_the_existing_dependency_free_guidance_check():
    steps = workflow()["jobs"]["changes"]["steps"]
    guidance, = [s for s in steps if "pytest --noconftest" in s.get("run", "")]
    assert guidance["if"] == "steps.scope.outputs.docs_only == 'true'"
    assert guidance["env"] == {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    assert guidance["run"].splitlines() == [
        "python -m pip install --disable-pip-version-check pytest==9.0.3",
        "python -m pytest --noconftest -p no:cacheprovider -c /dev/null -q tests/test_repository_guidance.py",
    ]


@pytest.mark.parametrize("path,docs,ios", [
    ("docs/guide.md", True, "skip"),
    (".github/PULL_REQUEST_TEMPLATE.md", True, "skip"),
    ("ui/src/App.tsx", False, "skip"),
    ("ios/Avibe/NavigationPolicy.swift", False, "run"),
    ("scripts/ci_scope.py", False, "run"),
    ("unknown/input", False, "run"),
    ("storage/alembic/env.py", False, "skip"),
])
def test_real_scope_cli_routes_docs_and_advisory_ios_from_the_same_git_diff(tmp_path, path, docs, ios):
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
    assert plan["jobs"]["ios-shell"] == "skip"
    assert outputs['advisory_ios'] == ios and outputs['portfolio'] == 'false'
    output.unlink()
    enabled = {**env, 'FAST_PR_ENABLED': 'true', 'RUNNER_TEMP': str(tmp_path)}
    result = subprocess.run(command, cwd=repo, env=enabled, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    routed = dict(line.split('=', 1) for line in output.read_text().splitlines())
    from scripts.ci_fast_pr import LINUX
    extras = {
        'storage/alembic/env.py': {'install-upgrade-shards'},
        'ios/Avibe/NavigationPolicy.swift': {'ios-shell'},
        'ui/src/App.tsx': set(),  # The Linux floor builds and type-checks the mobile bundle.
    }.get(path, set())
    assert routed['portfolio'] == 'true' and routed['sensitive'] == str(bool(extras)).lower()
    assert {k for k, v in json.loads(routed['dispatch_jobs']).items() if v == 'run'} == LINUX | extras
    assert json.loads(routed['unit_shards']) == list(range(24))
    assert routed['advisory_ios'] == 'skip'
    if ios == 'run':
        from scripts.ci_fast_pr import native_path_receipt
        assert outputs['native_path_receipt'] == native_path_receipt(sha, (path,))
    else:
        assert outputs['native_path_receipt'] == ''
    if 'ios-shell' in extras:
        from scripts.ci_fast_pr import native_path_receipt
        from scripts.ci_native_pr_tests import verified_merge_paths
        assert routed['ios_fast_native'] == 'true'
        shallow = tmp_path / 'native-worker'
        subprocess.run(['git', 'clone', '--depth=2', repo.as_uri(), str(shallow)], check=True)
        assert verified_merge_paths(shallow, routed['native_path_receipt']) == (event['pull_request']['base']['sha'], (path,))
        for stale in ('', native_path_receipt('1' * 40, (path,)), native_path_receipt(sha, ('wrong/path',))):
            with pytest.raises(ValueError, match='do not match'):
                verified_merge_paths(shallow, stale)
        subprocess.run(['git', 'checkout', '--detach', 'HEAD^2'], cwd=shallow, check=True)
        with pytest.raises(ValueError, match='two-parent merge'):
            verified_merge_paths(shallow, routed['native_path_receipt'])
    else:
        assert routed['native_path_receipt'] == ''
        assert routed['ios_fast_native'] == 'false'
    output.unlink()
    result = subprocess.run([*command, "--optional-ios"], cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text() == f"ios={ios}\n"
    output.unlink()
    # Missing event evidence never silently skips the optional native probe.
    event_file.write_text("{}")
    result = subprocess.run([*command, "--optional-ios"], cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and output.read_text() == "ios=run\n"


def test_native_receipt_uses_the_classified_checkout_not_another_run(tmp_path):
    from scripts.ci_native_pr_tests import verified_merge_paths
    from tests.test_ci_docs_only import make_repo, synthetic_pr, write

    path = 'ios/Avibe/NavigationPolicy.swift'
    cases = []
    for name in ('first', 'second'):
        repo = make_repo(tmp_path / name)
        event, merge = synthetic_pr(repo, lambda root: write(root, path, f'// {name}\n'))
        cases.append((repo, event, merge))
    repo, event, merge = cases[0]
    other, _, other_merge = cases[1]
    assert merge != other_merge
    payload, output = tmp_path / 'event.json', tmp_path / 'scope.out'
    payload.write_text(json.dumps(event))
    env = {**os.environ, 'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_REF': 'refs/pull/1/merge',
           'GITHUB_EVENT_PATH': str(payload), 'GITHUB_OUTPUT': str(output), 'FAST_PR_ENABLED': 'true'}
    command = [sys.executable, str(ROOT / 'scripts/ci_scope.py')]
    # Two valid merges change the same path. A stale run identity must fail on
    # the issuing worker, before any receipt or dispatch outputs are written.
    mixed = subprocess.run(command, cwd=repo, env={**env, 'GITHUB_SHA': other_merge}, capture_output=True, text=True)
    assert mixed.returncode != 0 and 'classified checkout' in mixed.stdout and not output.exists()
    subprocess.run(command, cwd=repo, env={**env, 'GITHUB_SHA': merge}, check=True, capture_output=True)
    receipt = dict(line.split('=', 1) for line in output.read_text().splitlines())['native_path_receipt']
    assert verified_merge_paths(repo, receipt) == (event['pull_request']['base']['sha'], (path,))
    with pytest.raises(ValueError, match='do not match'):
        verified_merge_paths(other, receipt)


@pytest.mark.parametrize('path,expected_fast', [
    ('ios/Avibe/NavigationPolicy.swift', 'true'),
    ('.github/workflows/ios-shell.yml', 'false'),
    ('.github/workflows/ios-nightly.yml', 'false'),
    ('ios/scripts/method_gate.py', 'false'),
    ('ios/scripts/method_gate_plan.py', 'false'),
    ('ios/scripts/pr_xctest_shards.py', 'false'),
    ('ios/scripts/show_home_fixture.py', 'false'),
    ('ios/ci/reviewed-tests.tsv', 'false'),
    ('ios/ci/test-owners.tsv', 'false'),
    ('scripts/ci_native_pr_tests.py', 'false'),
])
def test_ios_method_gate_inputs_exercise_the_four_shard_gate_on_pr(tmp_path, path, expected_fast):
    from tests.test_ci_docs_only import make_repo, synthetic_pr, writes

    repo = make_repo(tmp_path / 'repo')
    event, sha = synthetic_pr(repo, writes(path))
    payload, output = tmp_path / 'event.json', tmp_path / 'scope.out'
    payload.write_text(json.dumps(event))
    env = {**os.environ, 'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_REF': 'refs/pull/1/merge',
           'GITHUB_EVENT_PATH': str(payload), 'GITHUB_SHA': sha, 'GITHUB_OUTPUT': str(output),
           'FAST_PR_ENABLED': 'true'}
    subprocess.run([sys.executable, str(ROOT / 'scripts/ci_scope.py')], cwd=repo, env=env, check=True)
    routed = dict(line.split('=', 1) for line in output.read_text().splitlines())
    assert json.loads(routed['dispatch_jobs'])['ios-shell'] == 'run'
    assert routed['native_path_receipt']
    assert routed['ios_fast_native'] == expected_fast


def test_nightly_guard_changes_trigger_manifest_consistency_and_advisory_ios_fails_closed_on_sha_mismatch(tmp_path):
    from scripts.ci_fast_pr import LINUX, selected
    from tests.test_ci_docs_only import make_repo, synthetic_pr, writes

    assert selected(scope('scripts/ci_ios_nightly_guard.py')) == ({'shared'}, LINUX | {'manifest-consistency'})
    assert selected(scope('.github/workflows/ios-nightly.yml')) == (
        {'ios', 'shared'}, LINUX | {'ios-shell', 'manifest-consistency'},
    )
    # Legacy advisory-ios path must still reject a checkout SHA mismatch before writing outputs.
    repo = make_repo(tmp_path / 'repo')
    event, _sha = synthetic_pr(repo, writes('ios/Avibe/NavigationPolicy.swift'))
    payload, output = tmp_path / 'event.json', tmp_path / 'scope.out'
    payload.write_text(json.dumps(event))
    env = {**os.environ, 'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_REF': 'refs/pull/1/merge',
           'GITHUB_EVENT_PATH': str(payload), 'GITHUB_SHA': '1' * 40, 'GITHUB_OUTPUT': str(output)}
    failed = subprocess.run([sys.executable, str(ROOT / 'scripts/ci_scope.py')], cwd=repo, env=env,
                            capture_output=True, text=True)
    assert failed.returncode != 0 and 'classified checkout' in failed.stdout and not output.exists()


@pytest.mark.parametrize("path", ["vibe/ui_network_access.py", "tests/test_ui_listener_lifecycle.py"])
def test_native_ui_listener_changes_run_on_all_three_operating_systems(path):
    jobs = make_plan("PR", scope(path))["jobs"]
    assert all(jobs[job] == "run" for job in ("unit-test-shards", "install-upgrade-shards", "windows-control-ipc"))
    for job in ("install-upgrade-shards", "windows-control-ipc"):
        assert any("tests/test_ui_listener_lifecycle.py" in step.get("run", "") for step in workflow()["jobs"][job]["steps"])


@pytest.mark.parametrize("path", ["vibe/ui_server.py", "vibe/desktop_runtime.py"])
def test_listener_consumers_alone_do_not_trigger_install_regressions(path):
    assert make_plan("PR", scope(path))["jobs"]["install-upgrade-shards"] == "skip"


@pytest.mark.parametrize('paths', [
    ('desktop/src-tauri/src/direct/offer.rs', 'desktop/src-tauri/tests/direct/cross_network.rs'),
    ('desktop/src-tauri/src/direct/shell_windows.rs', 'desktop/src-tauri/src/lib.rs'),
    ('desktop/new-product-area/new-file.rs',),
    ('.github/workflows/desktop-shell.yml',),
])
def test_desktop_directory_requires_desktop_shell_only_beyond_linux(paths):
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope(*paths)) == ({'desktop'}, LINUX | {'desktop-shell'})
    assert 'desktop-shell' in workflow()['jobs']['sensitive-proof']['needs']


def test_portfolio_unions_mixed_sensitive_paths_and_ordinary_unknown_paths():
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope('unknown/area', 'docs/guide.md')) == (set(), LINUX)
    groups, jobs = selected(scope('core/auth.py', 'storage/alembic/env.py', 'uv.lock'))
    assert groups == {'identity', 'migration', 'shared'}
    assert jobs == LINUX | {'ui-browser-checks', 'windows-control-ipc', 'install-upgrade-shards', 'manifest-consistency'}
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
    ('assets/mascot/cloud-tuanzi-v2.png', 'ios', 'ios-shell'),
    ('packaging/iroh-apple/release.json', 'ios', 'ios-shell'),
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

    assert selected(scope(path)) == ({'identity'}, LINUX | IDENTITY_PRODUCERS)


@pytest.mark.parametrize('path', [
    'docs/vibe/remote_access.py', 'docs/plans/authorization.md', 'storage/unrelated.py', 'vibe/login_path.py',
])
def test_unrelated_paths_do_not_admit_identity_by_name(path):
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope(path)) == (set(), LINUX)


@pytest.mark.parametrize('paths', [
    ('scripts/ci_manifest_guard.py',),
    ('tests/test_ci_manifest_guard.py',),
    ('scripts/desktop_gate/tests/fixtures/record_malformed.json',),
    ('scripts/desktop_gate/tests/fixtures/record_malformed.json', 'scripts/desktop_gate/tests/test_gate_parse.py'),
    ('scripts/desktop_gate/tests/fixtures/new_case.yaml',),
])
def test_manifest_guard_inputs_run_the_named_manifest_job_only(paths):
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope(*paths)) == ({'shared'}, LINUX | {'manifest-consistency'})
    assert 'manifest-consistency' in workflow()['jobs']['sensitive-proof']['needs']


def test_text_fixtures_beside_desktop_gate_do_not_run_the_manifest_job():
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope('scripts/desktop_gate/tests/fixtures/xattr_quarantine.txt')) == (set(), LINUX)


def test_admission_unions_with_other_named_proofs():
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope('vibe/account_signout_worker.py', 'storage/device_health_owner_checks.py')) == (
        {'identity'}, LINUX | IDENTITY_PRODUCERS,
    )
    assert selected(scope('storage/db.py', 'storage/alembic/env.py', 'ios/Avibe/App.swift')) == (
        {'identity', 'migration', 'ios'}, LINUX | IDENTITY_PRODUCERS | {'install-upgrade-shards', 'ios-shell'},
    )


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
    assert {job for job, route in dispatch.items() if route == 'run'} == LINUX | snapshot_producers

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
    assert selected(scope('vibe/model_hub_runtime/cliproxyapi_manifest.json')) == (
        {'engine-wire'}, LINUX | {'model-hub-hosted-wire'},
    )
    assert selected(scope('ui/src/components/update/versions.ts'))[1] == LINUX | {'desktop-shell'}
    assert selected(scope('patches/model-hub-engine-channel.json')) == ({'shared'}, LINUX | {'manifest-consistency'})
    assert selected(scope('storage/alembic/versions/new_revision.py'))[1] == LINUX | {'install-upgrade-shards'}
    assert selected(scope('ios/AvibeTests/MobileOnboardingTests.swift', 'ui/thread_bootstrap.ts'))[1] == LINUX | {'ios-shell'}
    marker = '.github/request-sensitive-checks.md'
    assert selected(scope(marker))[1] == LINUX | EXTRA
    assert selected(scope(marker, 'config/v2_config.py'))[1] == LINUX | EXTRA | {'windows-model-hub'}
    assert selected(scope('config/v2_config.py')) == ({'identity', 'windows-config'}, LINUX | IDENTITY_PRODUCERS | {'windows-model-hub'})
    assert selected(scope('core/live_database_files.py')) == ({'windows-file-kinds'}, LINUX | {'windows-agent'})
    assert selected(scope('tests/test_config_snapshots.py')) == ({'windows-config'}, LINUX | {'windows-model-hub'})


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
    assert selected(scope(*pr_4663_paths)) == ({'windows-file-kinds'}, LINUX | {'windows-agent'})
    # Job retention and recovery can fail on Windows even when the POSIX suite passes.
    for path in ('core/agent_core/tools/jobs.py', 'tests/agent_core/tools/test_jobs_retention.py'):
        assert selected(scope(path)) == ({'windows-file-kinds'}, LINUX | {'windows-agent'})
    host_steps = workflow()['jobs']['windows-agent']['steps']
    assert any(
        'tests/agent_core/tools/test_jobs_windows.py' in step.get('run', '')
        and 'tests/agent_core/tools/test_jobs_retention.py' in step.get('run', '')
        for step in host_steps
    )
    assert selected(scope('core/agent_core/tools/windows_files.py')) == (
        {'identity', 'windows-file-kinds'}, LINUX | IDENTITY_PRODUCERS | {'windows-agent'},
    )
    marker = '.github/request-sensitive-checks.md'
    assert selected(scope(marker, 'core/agent_core/tools/write.py')) == (
        set(PROOFS) | {'windows-file-kinds'}, set(LINUX | EXTRA | {'windows-agent'}),
    )


def test_upgrade_and_restart_paths_select_install_and_windows_smoke_additively():
    from scripts.ci_fast_pr import LINUX, selected
    from scripts.ci_targeted_paths import BOUNDARIES

    install_producers = {'install-upgrade-shards', 'windows-install-smoke-runners'}
    for path in BOUNDARIES['upgrade-runtime']:
        assert (ROOT / path).is_file(), path
        groups, jobs = selected(scope(path))
        assert 'install' in groups and install_producers <= jobs, path
        plan = make_plan('PR', scope(path))['jobs']
        assert all(plan[job] == 'run' for job in install_producers), path
    assert selected(scope('vibe/runtime.py')) == (
        {'identity', 'install'}, LINUX | IDENTITY_PRODUCERS | install_producers,
    )
    for path in ('vibe/restart_supervisor.py', 'vibe/restart_state.py', 'core/install_integrity.py',
                 'scripts/python315_install_regression.py', 'scripts/windows_launcher_upgrade_regression.py',
                 'tests/test_restart_supervisor.py', 'tests/test_python315_install_regression.py'):
        assert selected(scope(path)) == ({'install'}, LINUX | install_producers), path
    # Broad entrypoints stay off the heavy PR matrix; master's full run covers them.
    for path in ('vibe/cli.py', 'vibe/api.py'):
        assert selected(scope(path)) == (set(), LINUX), path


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

    assert selected(scope(path)) == (set(), LINUX)
    assert selected(scope(path, 'tests/test_config_snapshots.py')) == (
        {'windows-config'}, LINUX | {'windows-model-hub'},
    )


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
    assert jobs_ordinary == LINUX

    # Windows-config PR: selects only its own additive windows-config proof, not all EXTRA.
    repo_win, _ = make_base_repo(tmp_path / 'win-config')
    event_win, sha_win = synthetic_pr(repo_win, writes('tests/test_config_snapshots.py'))
    out_win, jobs_win = run_scope(repo_win, event_win, sha_win, 'win-config')
    assert out_win['portfolio'] == 'true' and out_win['sensitive'] == 'true'
    assert jobs_win == LINUX | {'windows-model-hub'}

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


@pytest.mark.parametrize('path', [
    'ios/Avibe/DirectPathController.swift', 'ios/AvibeTests/LiveActivityTests.swift',
    '.github/workflows/ios-shell.yml', 'ui/src/lib/native.ts', 'ui/src/mobile/bridge.ts',
    'packaging/iroh-apple/release.json',
    'tests/fixtures/live_activity/contract_vectors.json', 'scripts/cargo_notices.py',
    'tests/fixtures/system_schedule_contract_vectors.json',
])
def test_app_build_input_alone_requires_simulator_proof(path):
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope(path)) == ({'ios'}, LINUX | {'ios-shell'})
    assert 'ios-shell' in workflow()['jobs']['sensitive-proof']['needs']


@pytest.mark.parametrize('path', [
    'ui/src/components/MobileChrome.tsx', 'ui/mobile.html', 'ui/package-lock.json',
    'ui/scripts/bundleNotices.mjs', 'ui/vite.mobile.config.ts',
])
def test_ui_bundle_inputs_are_built_on_linux_without_the_simulator(path):
    from scripts.ci_fast_pr import LINUX, selected

    assert selected(scope(path)) == (set(), LINUX)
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
    if gate == 'sensitive-proof':
        needs.update({name: {'result': 'skipped'} for name in GATES})
    needs['changes'] = {'result': 'success', 'outputs': {'portfolio': 'true', 'dispatch_jobs': json.dumps(dispatch)}}
    assert set(workflow()['jobs'][gate]['needs']) == set(needs)
    verify(gate, needs)
    for status in ('failure', 'cancelled', 'skipped', ''):
        with pytest.raises(ValueError):
            verify(gate, {**needs, min(jobs): {'result': status}})
    with pytest.raises(ValueError):
        verify(gate, {k: v for k, v in needs.items() if k != min(jobs)})


def test_check_results_never_accepts_absent_results():
    plan = make_plan("MG_THIN")
    assert check_results(plan, {}, ("unit-test-shards", "ui-checks"))


def test_native_lifecycle_harness_is_a_required_six_platform_pr_producer_not_qualification():
    job = workflow()["jobs"]["model-hub-lifecycle-native"]
    matrix = job["strategy"]["matrix"]["include"]
    assert {item["engine_platform"] for item in matrix} == {
        "linux-amd64", "linux-arm64", "darwin-arm64", "darwin-x64", "windows-amd64", "windows-arm64",
    }
    assert all(item["python_arch"] == "x64" for item in matrix if item["runner"].startswith("windows"))
    assert job["needs"] == "changes" and not job.get("continue-on-error")
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    assert "git fetch --no-tags --depth=1 origin ea402b8bc3ab5f7f29cc85b28f22aed17544cc2d" in scripts
    for suffix in ("lifecycle", "admission", "consumers", "processes", "owner_crashes", "released_callers"):
        assert f"tests/test_model_hub_engine_{suffix}.py" in scripts
    assert "win-amd64" in scripts and "AVIBE_EXPECT_ENGINE_PLATFORM" in scripts
    assert "qualification" not in scripts and "workflow_dispatch" not in scripts
    for path in ("vibe/model_hub_runtime/lifecycle.py", "core/managed_runtime.py", "tests/model_hub_owner_crash_driver.py"):
        assert make_plan("PR", scope(path))["jobs"]["model-hub-lifecycle-native"] == "run"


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
    assert (groups, jobs) == ({"desktop"}, LINUX | {"desktop-shell"})

    # Mixed: updater-ui already dispatches desktop-shell -> no duplicate Linux bootstrap build.
    groups, jobs, bootstrap = route_fast_pr(scope("ui/src/components/update/versions.ts"))
    assert bootstrap == "skip"
    assert (groups, jobs) == ({"desktop"}, LINUX | {"desktop-shell"})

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
    assert (groups, jobs) == (set(), LINUX)

    # Rename diff counts both old (deleted) and new (added) paths.
    rename_out = scope_of([("D", "100644", "000000", "ui/src/desktop/AccountApp.tsx"), ("A", "000000", "100644", "ui/src/unrelated.tsx")], True)
    assert desktop_bootstrap_route("PR", rename_out, desktop_shell_dispatched="skip") == "run"

    # Mode, deduplication, and fail-closed invariants.
    assert desktop_bootstrap_route("MG_THIN", None) == "run"
    assert desktop_bootstrap_route("MASTER_FULL", None) == "skip"
    assert desktop_bootstrap_route("PR", full("Git failed", True), desktop_shell_dispatched="skip") == "run"
    assert desktop_bootstrap_route("PR", full("Git failed", True), desktop_shell_dispatched="run") == "skip"
    assert desktop_bootstrap_route("PR", scope("docs/guide.md"), desktop_shell_dispatched="skip") == "skip"

