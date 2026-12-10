"""Gate covered scenario evidence in PR CI and in the release workflows.

The PR citation check (``tests/scenarios/test_catalog_citations.py``) proves
that each cited case is collected, while this gate reads the JUnit records from
pytest itself. A normal CI run may classify a case as ``release-gated`` because
its release workflow selects it; release mode is stricter and requires every
selected covered ``test`` case to have a passing JUnit record from that release
run.

PR usage: ``python scripts/ci_scenario_evidence.py <junit-dir> --mode PR``,
with the classifier plan and producer results in ``NEEDS_JSON``. Each
subdirectory is one job's ``junit-<job>-<index>`` artifact. MASTER_FULL requires
all producers; MG_THIN deliberately skips the evidence job and attests no rows.

Release usage: ``python scripts/ci_scenario_evidence.py --release <junit-dir>
--workflow <workflow> --pytest-root <root> --pytest-command-index <index>``.
The workflow command is collected from ``<root>`` and its one JUnit report is
required to contain a passing result for every covered case that command
selects. The explicit root is important for ``publish.yml``: its retired
updater test runs from the separate ``release-automation`` checkout.

Release join usage: ``python scripts/ci_scenario_evidence.py --release-join
<evidence-dir> --workflow <workflow> --pytest-root <root> [--expect-version
<name>=<version>]``, with the shard jobs' results in ``NEEDS_JSON``. A workflow
that shares its release selection out over several jobs ends in this join:
``<evidence-dir>/<job>`` holds each job's one JUnit report and its
``provenance.json``. The join passes only when those jobs, between them, ran
every case of the workflow's entry in ``RELEASE_SELECTIONS`` exactly once in
this run attempt, at this commit and against the same version of everything
its entry in ``RELEASE_SHARD_VERSIONS`` names, and every covered case passed.
Both are fixed here, not passed by the workflow, so an edit to the shards
cannot also shrink what they are compared with or what they must name.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_ROOT = REPO_ROOT / "tests" / "scenarios"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
LINT_WORKFLOW = "lint.yml"
# The workflows a release needs green at its SHA (docs/release.md).
RELEASE_WORKFLOWS = ("model-hub-e2e.yml", "publish.yml")
# The whole selection a release workflow owes, however its jobs share it out.
RELEASE_SELECTIONS = {"model-hub-e2e.yml": ("-m", "e2e_model_hub", "tests/e2e")}
# What each of its shards must name a version of: the agent CLIs it installed and the engine it ran.
RELEASE_SHARD_VERSIONS = {"model-hub-e2e.yml": ("codex", "opencode", "claude-agent-sdk", "model-hub-engine")}
# What scripts/ci_unit_tests.sh runs: every test file outside tests/e2e, without the integration marker.
UNIT_SHARD_ARGS = ("-m", "not integration", "--ignore=tests/e2e", "tests")
# The launchers that run it: the serial runner, or its concurrent lanes on one runner.
UNIT_SHARD_LAUNCHERS = ("scripts/ci_unit_tests.sh", "scripts/ci_unit_test_lanes.py")
# The job this gate runs after on every event: its reports must all be there,
# or a broken report would read as every case "out of scope".
UNIT_SHARD_JOB = "unit-test-shards"
# Options that change what a pytest command selects, and those that take a value.
_SELECTING = {"-m", "-k", "-p", "-c", "-o", "--noconftest", "--ignore", "--deselect", "--rootdir"}
_VALUED = {"-m", "-k", "-p", "-c", "-o", "--ignore", "--deselect", "--rootdir"}
_SEPARATORS = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
# What a release shard job records about itself, next to its JUnit report.
PROVENANCE = "provenance.json"


class ReleaseEvidenceError(RuntimeError):
    """A release evidence contract is missing or records a non-passing case."""


@dataclass
class Evidence:
    """One case a ``covered`` row cites, the rows citing it, and what CI recorded for it."""

    citation: str
    rows: list[str]
    skips: list[str] = field(default_factory=list)


def covered_evidence(scenario_root: Path = SCENARIO_ROOT) -> dict[str, Evidence]:
    """Every pytest case a ``covered`` row cites as evidence, by citation.

    Its evidence keys are those the citation check reads as evidence: each case
    under ``test``, and the one ``partial_evidence.test`` names.
    """

    evidence: dict[str, Evidence] = {}
    for catalog in sorted(scenario_root.glob("*/catalog.yaml")):
        for row in yaml.safe_load(catalog.read_text(encoding="utf-8")).get("scenarios") or []:
            if row.get("status") != "covered":
                continue
            cited = row.get("test")
            cited = list(cited) if isinstance(cited, list) else [cited]
            partial = row.get("partial_evidence")
            if isinstance(partial, dict):
                cited.append(partial.get("test"))
            for citation in cited:
                if isinstance(citation, str) and citation.partition("::")[0].endswith(".py") and "::" in citation:
                    evidence.setdefault(citation, Evidence(citation, [])).rows.append(row["id"])
    return evidence


def covered_test_evidence(scenario_root: Path = SCENARIO_ROOT) -> dict[str, Evidence]:
    """The covered rows' primary ``test`` evidence, excluding #2775 partial evidence."""

    evidence: dict[str, Evidence] = {}
    for catalog in sorted(scenario_root.glob("*/catalog.yaml")):
        for row in yaml.safe_load(catalog.read_text(encoding="utf-8")).get("scenarios") or []:
            if row.get("status") != "covered":
                continue
            cited = row.get("test")
            cited = list(cited) if isinstance(cited, list) else [cited]
            for citation in cited:
                if isinstance(citation, str) and citation.partition("::")[0].endswith(".py") and "::" in citation:
                    evidence.setdefault(citation, Evidence(citation, [])).rows.append(row["id"])
    return evidence


def names_case(citation: str, nodeid: str) -> bool:
    """Whether ``nodeid`` is a run of the case ``citation`` names, by the citation check's rule."""

    file, _, name = citation.partition("::")
    node_file, _, rest = nodeid.partition("::")
    if node_file != file:
        return False
    base, bracket, param = name.partition("[")
    node_base, node_bracket, node_param = rest.partition("[")
    parts, node_parts = base.split("::"), node_base.split("::")
    named = node_parts == parts or (len(parts) == 1 and node_parts[-1] == parts[0])
    return named and (not bracket or node_bracket + node_param == bracket + param)


def _nodeid(classname: str, name: str, repo_root: Path) -> str | None:
    """The node id junit's ``classname`` and ``name`` came from; None for a file outside the repository."""

    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        path = "/".join(parts[:end]) + ".py"
        if (repo_root / path).is_file():
            return "::".join([path, *parts[end:], name])
    return None


@dataclass
class Reports:
    """What each job's junit artifacts recorded, and how many artifacts each left."""

    outcomes: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    artifacts: dict[str, int] = field(default_factory=dict)
    artifact_indices: dict[str, list[str]] = field(default_factory=dict)
    empty_artifacts: dict[str, list[str]] = field(default_factory=dict)

    def by_file(self) -> dict[str, list[tuple[str, str, str]]]:
        indexed: dict[str, list[tuple[str, str, str]]] = {}
        for job in self.outcomes.values():
            for nodeid, (outcome, message) in job.items():
                indexed.setdefault(nodeid.partition("::")[0], []).append((nodeid, outcome, message))
        return indexed


def read_reports(junit_dir: Path, repo_root: Path = REPO_ROOT) -> Reports:
    """Each job's outcomes, ``{nodeid: (outcome, message)}``, from its ``junit-<job>-<index>`` artifacts."""

    reports = Reports()
    for artifact in sorted(path for path in junit_dir.iterdir() if path.is_dir() and path.name.startswith("junit-")):
        body = artifact.name.removeprefix("junit-")
        job, sep, raw_index = body.rpartition("-")
        if not sep:
            job, raw_index = body, ""
        reports.artifacts[job] = reports.artifacts.get(job, 0) + 1
        reports.artifact_indices.setdefault(job, []).append(raw_index)
        outcomes = reports.outcomes.setdefault(job, {})
        xml_reports = sorted(artifact.rglob("*.xml"))
        if not xml_reports:
            reports.empty_artifacts.setdefault(job, []).append(artifact.name)
        for report in xml_reports:
            for case in ElementTree.parse(report).getroot().iter("testcase"):
                nodeid = _nodeid(case.get("classname", ""), case.get("name", ""), repo_root)
                if nodeid is None:
                    continue
                skipped = case.find("skipped")
                if case.find("failure") is not None or case.find("error") is not None:
                    outcome = ("failed", "")
                elif skipped is not None:
                    outcome = ("skipped", skipped.get("message", ""))
                else:
                    outcome = ("passed", "")
                # One pass anywhere in the job is the job's answer.
                if outcomes.get(nodeid, ("",))[0] != "passed":
                    outcomes[nodeid] = outcome
    return reports


def read_release_report(junit_dir: Path, repo_root: Path = REPO_ROOT) -> dict[str, tuple[str, str]]:
    """Read exactly one non-empty release JUnit report, failing closed on bad input."""

    if not junit_dir.is_dir():
        raise ReleaseEvidenceError(f"release JUnit directory does not exist: {junit_dir}")
    reports = sorted(path for path in junit_dir.rglob("*.xml") if path.is_file())
    if not reports:
        raise ReleaseEvidenceError(f"release JUnit directory is empty: {junit_dir}")
    if len(reports) != 1:
        names = ", ".join(str(path.relative_to(junit_dir)) for path in reports)
        raise ReleaseEvidenceError(
            f"release JUnit directory must contain exactly one report, found {len(reports)}: {names}"
        )

    report = reports[0]
    try:
        root = ElementTree.parse(report).getroot()
    except (ElementTree.ParseError, OSError) as exc:
        raise ReleaseEvidenceError(f"could not parse release JUnit report {report}: {exc}") from exc
    cases = list(root.iter("testcase"))
    if not cases:
        raise ReleaseEvidenceError(f"release JUnit report contains no testcases: {report}")

    outcomes: dict[str, tuple[str, str]] = {}
    for case in cases:
        nodeid = _nodeid(case.get("classname", ""), case.get("name", ""), repo_root)
        if nodeid is None:
            continue
        failure = case.find("failure")
        error = case.find("error")
        skipped = case.find("skipped")
        if failure is not None or error is not None:
            outcome = ("failed", (failure if failure is not None else error).get("message", ""))
        elif skipped is not None:
            outcome = ("skipped", skipped.get("message", "") or skipped.get("type", ""))
        else:
            outcome = ("passed", "")
        # One record a case: pytest writes a second only for a failure in the call and another in teardown.
        if nodeid in outcomes:
            raise ReleaseEvidenceError(f"release JUnit report records {nodeid} more than once")
        outcomes[nodeid] = outcome

    if not outcomes:
        raise ReleaseEvidenceError(
            f"release JUnit report contains no testcases from checkout {repo_root}: {report}"
        )
    return outcomes


def matrix_size(job: dict, *, mode: str | None = None, outputs: dict | None = None) -> int:
    """How many runs a job's matrix makes: the product of its value lists, or its ``include`` entries alone."""

    matrix = (job.get("strategy") or {}).get("matrix")
    if not isinstance(matrix, dict):
        return 1
    if matrix.get('python') == '${{ fromJSON(needs.changes.outputs.unit_python) }}':
        from scripts.ci_scope import unit_python_versions, unit_shards

        if mode is None:
            raise ValueError('Unit evidence requires a validated workflow mode')
        matrix = {**matrix, 'python': unit_python_versions(mode)}
        if matrix.get('shard') == '${{ fromJSON(needs.changes.outputs.unit_shards) }}':
            matrix['shard'] = unit_shards(mode=mode)
    if matrix.get('target') == '${{ fromJSON(needs.changes.outputs.macos_native_targets) }}':
        from scripts.ci_scope import MACOS_NATIVE_TARGETS

        if mode == 'MASTER_FULL':
            matrix = {**matrix, 'target': list(MACOS_NATIVE_TARGETS)}
        elif outputs is not None and 'macos_native_targets' in outputs:
            targets = json.loads(outputs['macos_native_targets'])
            if isinstance(targets, list):
                if not targets:
                    return 0
                matrix = {**matrix, 'target': targets}
        else:
            matrix = {**matrix, 'target': list(MACOS_NATIVE_TARGETS)}
    size = 1
    lists = [value for key, value in matrix.items() if key not in ("include", "exclude") and isinstance(value, list)]
    for value in lists:
        size *= len(value)
    if not lists and isinstance(matrix.get("include"), list):
        size = len(matrix["include"])
    return max(size, 1)


def workflow_jobs(workflow: Path) -> dict[str, dict]:
    return yaml.safe_load(workflow.read_text(encoding="utf-8")).get("jobs") or {}


def pytest_commands(workflow: Path) -> dict[str, list[tuple[str, ...]]]:
    """Each job's pytest commands, as the arguments that decide what they select.

    A command whose arguments depend on the shell (``$``, a backtick) is left
    out: its selection cannot be known from the file.
    """

    jobs = workflow_jobs(workflow)
    commands: dict[str, list[tuple[str, ...]]] = {}
    for job_id, job in jobs.items():
        for step in job.get("steps") or []:
            script = re.sub(r"[\\`]\r?\n", " ", step.get("run") or "")
            if any(launcher in script for launcher in UNIT_SHARD_LAUNCHERS):
                commands.setdefault(job_id, []).append(UNIT_SHARD_ARGS)
                continue
            for line in script.splitlines():
                for command in _SEPARATORS.split(line):
                    try:
                        tokens = [token.strip("()") for token in shlex.split(command)]
                    except ValueError:
                        continue
                    if "pytest" not in tokens:
                        continue
                    args = _selecting_args(tokens[tokens.index("pytest") + 1 :])
                    if args is not None:
                        commands.setdefault(job_id, []).append(args)
    return commands


def _selecting_args(tokens: list[str]) -> tuple[str, ...] | None:
    selecting: list[str] = []
    take_value = False
    for token in tokens:
        if take_value:
            selecting.append(token)
            take_value = False
        elif token.split("=", 1)[0] in _SELECTING:
            selecting.append(token)
            take_value = token in _VALUED
        elif token.startswith("tests"):
            selecting.append(token)
    if any("$" in token or "`" in token for token in selecting) or not any(token.startswith("tests") for token in selecting):
        return None
    return tuple(selecting)


def release_pytest_commands(workflow: Path) -> list[tuple[str, ...]]:
    """The parsed pytest commands in workflow order for a release contract."""

    return [args for commands in pytest_commands(workflow).values() for args in commands]


def _collect_release(args: Iterable[str], pytest_root: Path) -> list[str]:
    """The node ids a release pytest command selects from ``pytest_root``."""

    from scripts import pytest_collection

    args = list(args)
    try:
        return [entry["nodeid"] for entry in pytest_collection.collect(args, pytest_root)]
    except Exception as exc:
        raise ReleaseEvidenceError(
            f"could not collect release pytest command from {pytest_root}: {' '.join(args)}: {exc}"
        ) from exc


def _selected_evidence(nodeids: list[str], scenario_root: Path) -> dict[str, list[str]]:
    """Each covered ``test`` citation that names a selected case, with the cases it names."""

    selected: dict[str, list[str]] = {}
    for citation in covered_test_evidence(scenario_root):
        named = [nodeid for nodeid in nodeids if names_case(citation, nodeid)]
        if named:
            selected[citation] = named
    return selected


def _unpassed_evidence(selected: dict[str, list[str]], outcomes: dict[str, tuple[str, str]]) -> list[str]:
    """What keeps each selected covered case from being a pass in the release run."""

    problems: list[str] = []
    for citation, nodeids in selected.items():
        missing = [nodeid for nodeid in nodeids if nodeid not in outcomes]
        if missing:
            problems.append(f"{citation} is missing from the release JUnit report: {', '.join(missing)}")
            continue
        failed = [
            f"{nodeid}={outcomes[nodeid][0]}{': ' + outcomes[nodeid][1] if outcomes[nodeid][1] else ''}"
            for nodeid in nodeids
            if outcomes[nodeid][0] != "passed"
        ]
        if failed:
            problems.append(f"{citation} did not pass in the release run ({'; '.join(failed)})")
    return problems


def check_release_evidence(
    junit_dir: Path,
    workflow: Path,
    pytest_root: Path,
    pytest_command_index: int = 0,
    scenario_root: Path = SCENARIO_ROOT,
) -> dict[str, list[str]]:
    """Require every covered case selected by one release command to pass in its JUnit report."""

    if not workflow.is_file():
        raise ReleaseEvidenceError(f"release workflow does not exist: {workflow}")
    if not pytest_root.is_dir():
        raise ReleaseEvidenceError(f"release pytest checkout does not exist: {pytest_root}")
    commands = release_pytest_commands(workflow)
    if not commands:
        raise ReleaseEvidenceError(f"could not parse a pytest command from release workflow: {workflow}")
    if not 0 <= pytest_command_index < len(commands):
        raise ReleaseEvidenceError(
            f"release workflow has {len(commands)} parsed pytest command(s), "
            f"but --pytest-command-index is {pytest_command_index}: {workflow}"
        )

    args = commands[pytest_command_index]
    selected = _selected_evidence(_collect_release(args, pytest_root), scenario_root)
    if not selected:
        raise ReleaseEvidenceError(
            "parsed release pytest command selects no covered scenario test evidence: "
            + " ".join(args)
        )

    problems = _unpassed_evidence(selected, read_release_report(junit_dir, pytest_root))
    if problems:
        raise ReleaseEvidenceError("; ".join(problems))
    return selected


def _some(nodeids: Iterable[str], limit: int = 5) -> str:
    nodeids = sorted(nodeids)
    more = len(nodeids) - limit
    return ", ".join(nodeids[:limit]) + (f" and {more} more" if more > 0 else "")


def release_shards(workflow: Path, pytest_root: Path, selection: list[str]) -> dict[str, list[str]]:
    """The cases each shard job selects, once the shards share ``selection`` out exactly.

    A shard is a workflow job with one statically parsed pytest command. Collected
    from ``pytest_root``, the shards must select no case twice, and together
    select the cases of ``selection`` and no others.
    """

    commands = pytest_commands(workflow)
    if not commands:
        raise ReleaseEvidenceError(f"could not parse a pytest command from release workflow: {workflow}")
    several = sorted(job for job, args in commands.items() if len(args) != 1)
    if several:
        raise ReleaseEvidenceError(f"a release shard job runs one pytest command, not several: {', '.join(several)}")
    # A command that selects nothing does not collect: pytest exits 5 and the collection raises.
    complete = set(_collect_release(selection, pytest_root))
    shards = {job: _collect_release(args, pytest_root) for job, (args,) in commands.items()}

    owners: dict[str, list[str]] = {}
    for job, nodeids in shards.items():
        for nodeid in nodeids:
            owners.setdefault(nodeid, []).append(job)
    problems: list[str] = []
    duplicated = [nodeid for nodeid, jobs in owners.items() if len(jobs) > 1]
    if duplicated:
        problems.append(f"{len(duplicated)} case(s) are selected by more than one shard: {_some(duplicated)}")
    omitted = complete - set(owners)
    if omitted:
        problems.append(f"{len(omitted)} case(s) of the release selection are selected by no shard: {_some(omitted)}")
    outside = set(owners) - complete
    if outside:
        problems.append(f"{len(outside)} case(s) are selected by a shard but not by the release selection: {_some(outside)}")
    if problems:
        raise ReleaseEvidenceError("; ".join(problems))
    return shards


def _read_provenance(shard_dir: Path, version_names: Iterable[str]) -> dict:
    """A shard's own record of its commit, run, attempt and a version for each of ``version_names``."""

    path = shard_dir / PROVENANCE
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseEvidenceError(f"could not read release shard provenance {path}: {exc}") from exc
    versions = record.get("versions") if isinstance(record, dict) else None
    if not isinstance(versions, dict) or not all(
        isinstance(record.get(key), str) and record[key] for key in ("sha", "run_id", "run_attempt")
    ):
        raise ReleaseEvidenceError(f"release shard provenance is incomplete: {path}")
    names = sorted(version_names)
    if sorted(versions) != names:
        raise ReleaseEvidenceError(
            f"release shard provenance must name a version of exactly {', '.join(names)}, "
            f"not {', '.join(sorted(versions)) or 'nothing'}: {path}"
        )
    blank = [name for name in names if not (isinstance(versions[name], str) and versions[name].strip())]
    if blank:
        raise ReleaseEvidenceError(f"release shard provenance names no version of {', '.join(blank)}: {path}")
    return record


def check_release_join(
    evidence_dir: Path,
    workflow: Path,
    pytest_root: Path,
    selection: list[str],
    *,
    needs: dict,
    source_sha: str,
    run_id: str,
    run_attempt: str,
    version_names: Iterable[str],
    expected_versions: dict[str, str] | None = None,
    scenario_root: Path = SCENARIO_ROOT,
) -> dict[str, list[str]]:
    """Require the workflow's shard jobs to have run all of ``selection`` in this run attempt.

    Every job that runs a pytest command must be one the join waited for and must
    have succeeded. Each must have left, under ``evidence_dir/<job>``, one JUnit
    report holding exactly the cases its command selects, none failed, and a
    provenance record naming this commit, run and attempt, a version of exactly
    ``version_names`` that is the same as the other shards', and each of
    ``expected_versions``: what the join's own checkout pins. The shards must share ``selection`` out exactly, and every
    covered case in it must have passed; any other case may skip or xfail, as in
    one job. Returns each shard's cases.
    """

    if not workflow.is_file():
        raise ReleaseEvidenceError(f"release workflow does not exist: {workflow}")
    if not pytest_root.is_dir():
        raise ReleaseEvidenceError(f"release pytest checkout does not exist: {pytest_root}")
    jobs = list(pytest_commands(workflow))
    if not jobs:
        raise ReleaseEvidenceError(f"could not parse a pytest command from release workflow: {workflow}")

    # What the jobs say about themselves comes first: it needs no collection.
    problems: list[str] = []
    if not isinstance(needs, dict) or set(needs) != set(jobs):
        waited = sorted(needs) if isinstance(needs, dict) else []
        raise ReleaseEvidenceError(
            f"the release join must wait for exactly the shard jobs {sorted(jobs)}, not {waited}"
        )
    for job in jobs:
        result = needs[job].get("result") if isinstance(needs[job], dict) else None
        if result != "success":
            problems.append(f"{job} concluded {result or 'without a result'}, not success")
    if evidence_dir.is_dir():
        unknown = sorted(path.name for path in evidence_dir.iterdir() if path.is_dir() and path.name not in jobs)
        if unknown:
            problems.append(f"unknown release evidence producers: {', '.join(unknown)}")
    reports: dict[str, dict[str, tuple[str, str]]] = {}
    provenance: dict[str, dict] = {}
    for job in jobs:
        try:
            reports[job] = read_release_report(evidence_dir / job, pytest_root)
            provenance[job] = _read_provenance(evidence_dir / job, version_names)
        except ReleaseEvidenceError as exc:
            problems.append(f"{job}: {exc}")
    for job, record in provenance.items():
        for key, expected in (("sha", source_sha), ("run_id", run_id), ("run_attempt", run_attempt)):
            if record[key] != expected:
                problems.append(f"{job} recorded {key} {record[key]}, but this join is for {expected}")
        versions = record["versions"]
        for name, expected in (expected_versions or {}).items():
            if versions.get(name) != expected:
                problems.append(f"{job} ran against {name} {versions.get(name)!r}, but this checkout pins {expected!r}")
        first, first_versions = next((other, found["versions"]) for other, found in provenance.items())
        differing = sorted(
            f"{name} {version!r} != {first_versions[name]!r}"
            for name, version in versions.items()
            if version != first_versions[name]
        )
        if differing:
            problems.append(f"{job} and {first} ran against different versions: {'; '.join(differing)}")
    if problems:
        raise ReleaseEvidenceError("; ".join(problems))

    shards = release_shards(workflow, pytest_root, selection)
    outcomes: dict[str, tuple[str, str]] = {}
    for job, nodeids in shards.items():
        report = reports[job]
        not_run = set(nodeids) - set(report)
        if not_run:
            problems.append(f"{job} did not run {len(not_run)} case(s) it selects: {_some(not_run)}")
        foreign = set(report) - set(nodeids)
        if foreign:
            problems.append(f"{job} reported {len(foreign)} case(s) it does not select: {_some(foreign)}")
        failed = [nodeid for nodeid, (outcome, _) in report.items() if outcome == "failed"]
        if failed:
            problems.append(f"{job} recorded {len(failed)} failed case(s): {_some(failed)}")
        outcomes.update((nodeid, report[nodeid]) for nodeid in nodeids if nodeid in report)
    selected = _selected_evidence([nodeid for nodeids in shards.values() for nodeid in nodeids], scenario_root)
    if not selected:
        raise ReleaseEvidenceError(
            "the release selection selects no covered scenario test evidence: " + " ".join(selection)
        )
    problems.extend(_unpassed_evidence(selected, outcomes))
    if problems:
        raise ReleaseEvidenceError("; ".join(problems))
    return shards


def judge(
    evidence: dict[str, Evidence],
    reports: Reports,
    lint_commands: dict[str, list[tuple[str, ...]]],
    lint_runs: dict[str, int],
    release_commands: list[tuple[str, ...]],
    select: Callable[[tuple[str, ...]], Iterable[str]],
    *,
    plan: dict,
) -> tuple[list[str], dict[str, list[str]]]:
    """The problems with ``evidence`` given what CI reported, and which cases were release-gated or not run.

    Every in-scope JUnit producer must leave exactly its declared matrix count.
    Missing or extra reports fail; only a literal out-of-scope disposition can
    account for a case not exercised by this PR. MASTER_FULL cannot use that
    exception. MG_THIN reports no scenario execution at all. ``select`` returns
    the node IDs selected by a command when no report shows a case passing.
    """

    from scripts.ci_scope import validate_plan

    validate_plan(plan)
    if plan["mode"] == "MG_THIN":
        if reports.artifacts or reports.outcomes:
            return ["MG_THIN cannot claim scenario execution evidence"], {}
        return [], {"out of scope (MG_THIN)": list(evidence)}
    problems = []
    for job, expected in lint_runs.items():
        actual = reports.artifacts.get(job, 0)
        if plan["jobs"][job] == "run":
            if actual != expected:
                problems.append(f"{job} left {actual} of {expected} junit reports")
            elif job in reports.artifact_indices:
                raw_indices = reports.artifact_indices[job]
                expected_indices = [str(index) for index in range(expected)]
                if sorted(raw_indices) != sorted(expected_indices):
                    missing = sorted(set(expected_indices) - set(raw_indices))
                    extra = sorted(set(raw_indices) - set(expected_indices))
                    duplicates = sorted({idx for idx in raw_indices if raw_indices.count(idx) > 1})
                    details = []
                    if missing:
                        details.append(f"missing {missing}")
                    if extra:
                        details.append(f"unexpected {extra}")
                    if duplicates:
                        details.append(f"duplicate {duplicates}")
                    problems.append(
                        f"{job} junit shard indices do not match 0..{expected - 1} ({'; '.join(details)})"
                    )
            if empty := reports.empty_artifacts.get(job):
                problems.append(f"{job} left empty junit report artifact(s): {', '.join(empty)}")
        elif plan["jobs"][job] == "skip" and actual:
            problems.append(f"{job} left evidence despite being out of scope")
    unknown = set(reports.artifacts) - set(lint_runs)
    if unknown:
        problems.append(f"Unknown evidence producers: {sorted(unknown)}")
    if problems:
        return problems, {}
    by_file = reports.by_file()
    pending: list[Evidence] = []
    for case in evidence.values():
        outcomes = [
            (outcome, message)
            for nodeid, outcome, message in by_file.get(case.citation.partition("::")[0], [])
            if names_case(case.citation, nodeid)
        ]
        if any(outcome == "passed" for outcome, _ in outcomes):
            continue
        case.skips = sorted({message or outcome for outcome, message in outcomes})
        pending.append(case)
    accounted: dict[str, list[str]] = {"release-gated": [], "out of scope": []}
    if not pending:
        return [], accounted
    selections: dict[tuple[str, ...], list[str]] = {}

    def selects(args: tuple[str, ...], citation: str) -> bool:
        if args not in selections:
            selections[args] = list(select(args))
        return any(names_case(citation, nodeid) for nodeid in selections[args])

    unreported = [
        args
        for job, commands in lint_commands.items()
        if job in plan["jobs"] and plan["jobs"][job] == "skip"
        for args in commands
    ]
    problems: list[str] = []
    for case in pending:
        rows = ", ".join(case.rows)
        if any(selects(args, case.citation) for args in release_commands):
            accounted["release-gated"].append(case.citation)
        elif any(selects(args, case.citation) for args in unreported):
            accounted["out of scope"].append(case.citation)
        elif case.skips:
            problems.append(f"{rows}: {case.citation} was skipped everywhere it ran ({'; '.join(case.skips)})")
        else:
            problems.append(f"{rows}: {case.citation} was collected by no CI job that ran, and no release runs it")
    return problems, accounted


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("junit_dir", help="JUnit directory to inspect")
    parser.add_argument("--release", action="store_true", help="enforce the release-run evidence contract")
    parser.add_argument("--release-join", action="store_true", help="join a release workflow's shard jobs into one verdict")
    parser.add_argument("--mode", choices=("PR", "MG_THIN", "MASTER_FULL"), help="explicit CI evidence scope")
    parser.add_argument("--workflow", type=Path, help="release workflow containing the pytest command")
    parser.add_argument("--pytest-root", type=Path, default=Path.cwd(), help="checkout root used by that pytest command")
    parser.add_argument("--pytest-command-index", type=int, default=0, help="parsed pytest command to verify")
    parser.add_argument(
        "--expect-version", action="append", default=[], metavar="NAME=VERSION",
        help="a version the release join's checkout pins, which every shard must have recorded",
    )
    return parser.parse_args(argv)


def _path_from_cwd(path: Path) -> Path:
    return path if path.is_absolute() else (Path.cwd() / path).resolve()


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    if args.release_join:
        selection = RELEASE_SELECTIONS.get(args.workflow.name) if args.workflow else None
        version_names = RELEASE_SHARD_VERSIONS.get(args.workflow.name) if args.workflow else None
        if selection is None or version_names is None:
            print(f"::error::release join mode requires a --workflow that RELEASE_SELECTIONS and RELEASE_SHARD_VERSIONS name: {sorted(RELEASE_SELECTIONS)}")
            return 1
        expected_versions = dict(pin.split("=", 1) for pin in args.expect_version if "=" in pin)
        if len(expected_versions) != len(args.expect_version) or not all(expected_versions.values()):
            print(f"::error::--expect-version takes NAME=VERSION, each name once: {args.expect_version}")
            return 1
        try:
            needs = json.loads(os.environ.get("NEEDS_JSON", ""))
            source_sha, run_id, run_attempt = (
                os.environ[name] for name in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
            )
        except (ValueError, KeyError) as exc:
            print(f"::error::release join mode could not read its run from the environment: {exc!r}")
            return 1
        evidence_dir = _path_from_cwd(Path(args.junit_dir))
        try:
            shards = check_release_join(
                evidence_dir,
                _path_from_cwd(args.workflow),
                _path_from_cwd(args.pytest_root),
                list(selection),
                needs=needs,
                source_sha=source_sha,
                run_id=run_id,
                run_attempt=run_attempt,
                version_names=version_names,
                expected_versions=expected_versions,
            )
        except ReleaseEvidenceError as exc:
            print(f"::error::{exc}")
            return 1
        versions = _read_provenance(evidence_dir / next(iter(shards)), version_names)["versions"]
        print(
            f"Release join passed for {sum(map(len, shards.values()))} case(s) of `{' '.join(selection)}` "
            f"at {source_sha}, run {run_id} attempt {run_attempt}."
        )
        for job, nodeids in shards.items():
            print(f"  {job}: {len(nodeids)} case(s)")
        for name, version in sorted(versions.items()):
            print(f"  {name}: {version}")
        return 0
    if args.release:
        if args.workflow is None:
            print("::error::release mode requires --workflow")
            return 1
        try:
            selected = check_release_evidence(
                _path_from_cwd(Path(args.junit_dir)),
                _path_from_cwd(args.workflow),
                _path_from_cwd(args.pytest_root),
                args.pytest_command_index,
            )
        except ReleaseEvidenceError as exc:
            print(f"::error::{exc}")
            return 1
        print(
            f"Release evidence passed for {len(selected)} covered test case(s) "
            f"from {args.workflow} using checkout {_path_from_cwd(args.pytest_root)}."
        )
        return 0

    from scripts import pytest_collection
    from scripts.ci_scope import check_results, plan_from_needs, validate_macos_native_matrix, validate_unit_matrix

    try:
        needs = json.loads(os.environ.get("NEEDS_JSON", ""))
        plan = plan_from_needs(needs, event_name=os.environ.get("GITHUB_EVENT_NAME", ""),
                               ref=os.environ.get("GITHUB_REF", ""))
        if args.mode != plan["mode"]:
            raise ValueError("Scenario evidence mode must match the classified scope")
        producers = tuple(job for job in needs if job != "changes")
        problems = check_results(plan, needs, producers)
        outputs = needs["changes"].get("outputs", {})
        if plan["jobs"][UNIT_SHARD_JOB] == "run":
            if outputs.get("portfolio") == "true":
                problems.append("scenario-evidence cannot validate a portfolio unit shard layout")
            problems.extend(validate_unit_matrix(outputs, mode=plan["mode"], portfolio=False))
        if "macos-native-checks" in producers:
            problems.extend(
                validate_macos_native_matrix(
                    outputs,
                    mode=plan["mode"],
                    dispatch=plan["jobs"],
                    portfolio=False,
                )
            )
        if problems:
            raise ValueError("; ".join(problems))
    except (ValueError, KeyError, TypeError) as exc:
        print(f"::error::Invalid scenario evidence scope: {exc}")
        return 1
    junit_dir = Path(args.junit_dir)
    reports = read_reports(junit_dir)
    lint_commands = pytest_commands(WORKFLOWS / LINT_WORKFLOW)
    lint_runs = {
        job_id: matrix_size(job, mode=plan['mode'], outputs=outputs)
        for job_id, job in workflow_jobs(WORKFLOWS / LINT_WORKFLOW).items()
        if "AVIBE_CI_JUNIT_DIR" in job.get("env", {})
    }
    release_commands = [args for name in RELEASE_WORKFLOWS for commands in pytest_commands(WORKFLOWS / name).values() for args in commands]
    if set(needs) != {"changes", *lint_runs}:
        print("::error::Scenario evidence must wait for exactly every declared JUnit producer")
        return 1
    evidence = covered_evidence()
    problems, accounted = judge(
        evidence,
        reports,
        lint_commands,
        lint_runs,
        release_commands,
        lambda args: [entry["nodeid"] for entry in pytest_collection.collect(list(args))],
        plan=plan,
    )
    print(f"Read reports from {len(reports.outcomes)} job(s): {', '.join(sorted(reports.outcomes)) or 'none'}.")
    print(f"{len(evidence)} case(s) evidence covered rows; {len(problems)} never ran.")
    for kind, citations in accounted.items():
        for citation in citations:
            print(f"  {kind}: {citation}")
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.path.insert(0, str(REPO_ROOT))
    sys.exit(main(sys.argv[1:]))
