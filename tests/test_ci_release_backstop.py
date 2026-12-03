from __future__ import annotations

import hashlib
import io
import json
import re
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call
from urllib.error import HTTPError, URLError

import pytest
import yaml

from scripts import ci_release_backstop as gate
from scripts.ci_scope import unit_python_versions, unit_shards


TAG = "v4.2.0"
RC_TAG = "gh-v4.2.0rc1"
SOURCE_SHA = "a" * 40
HEAD_SHA = "d" * 40
ACTIONS_APP = 15368
WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
MERGED_AT = "2026-11-11T02:42:32Z"
BEFORE_MERGE = "2026-11-11T02:40:00Z"
AFTER_MERGE = "2026-11-11T02:55:00Z"


class FakeApi:
    """GitHub REST responses for one tag; the pull-request fields default to a green RC."""

    def __init__(
        self,
        *,
        runs: list[dict[str, Any]],
        jobs: dict[int, list[dict[str, Any]]],
        pages: dict[int, list[dict[str, Any]]] | None = None,
        compare: dict[str, Any] | None = None,
        pulls: list[dict[str, Any]] | None = None,
        rules: list[dict[str, Any]] | None = None,
        check_runs: list[dict[str, Any]] | None = None,
        runs_unreadable: bool = False,
    ):
        self.runs = runs
        self.jobs = jobs
        self.pages = pages or {}
        self.compare = {"status": "ahead", "merge_base_commit": {"sha": SOURCE_SHA}} if compare is None else compare
        self.pulls = [_pull()] if pulls is None else pulls
        self.rules = _rules("ruff", "unit-tests") if rules is None else rules
        self.check_runs = [_check("ruff", 1), _check("unit-tests", 2)] if check_runs is None else check_runs
        self.runs_unreadable = runs_unreadable
        self.calls: list[tuple[str, dict[str, str | int] | None]] = []

    def get(self, path: str, *, query: dict[str, str | int] | None = None) -> Any:
        self.calls.append((path, query))
        if path.startswith("git/ref/tags/"):
            return {"object": {"type": "tag", "sha": "b" * 40}}
        if path == f"git/tags/{'b' * 40}":
            return {"object": {"type": "commit", "sha": SOURCE_SHA}}
        if path == f"compare/{SOURCE_SHA}...master":
            return self.compare
        if path == f"commits/{SOURCE_SHA}/pulls":
            return self.pulls
        if path == "rules/branches/master":
            return self.rules
        if path == f"commits/{HEAD_SHA}/check-runs":
            return {"total_count": len(self.check_runs), "check_runs": self.check_runs}
        if path.endswith("/runs") and self.runs_unreadable:
            raise gate.ReleaseBackstopError("GitHub API request failed (HTTP 502)")
        if path.endswith("/runs"):
            assert query is not None
            if query["page"] == 1:
                return {"total_count": len(self.runs) + sum(map(len, self.pages.values())), "workflow_runs": self.runs}
            return {"total_count": len(self.runs) + sum(map(len, self.pages.values())),
                    "workflow_runs": self.pages.get(int(query["page"]), [])}
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            run_id = int(path.split("/")[2])
            assert query is not None
            rows = self.jobs.get(run_id, [])
            if query.get("filter") == "all":
                attempt = next(run["run_attempt"] for run in self.runs if run["id"] == run_id)
                rows = [dict({"id": run_id * 1000 + a * 100 + i, "run_id": run_id, "run_attempt": a,
                              "head_sha": SOURCE_SHA}, **job) for a in range(1, attempt + 1) for i, job in enumerate(rows)]
            size = int(query["per_page"])
            start = (int(query["page"]) - 1) * size
            return {"total_count": len(rows), "jobs": rows[start:start + size]}
        raise AssertionError(f"unexpected GitHub API path: {path}")


def _run(
    run_id: int = 1,
    *,
    event: str = "push",
    branch: str = "master",
    sha: str = SOURCE_SHA,
    conclusion: str | None = "success",
    status: str = "completed",
    run_attempt: int | None = 2,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "run_attempt": run_attempt,
        "event": event,
        "path": ".github/workflows/lint.yml",
        "head_branch": branch,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
    }


def _job(*, conclusion: str | None = "success", status: str = "completed", name: str = gate.TERMINAL_JOB) -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


def _pull(**overrides: Any) -> dict[str, Any]:
    return {
        "number": 7,
        "merged_at": MERGED_AT,
        "merge_commit_sha": SOURCE_SHA,
        "base": {"ref": "master"},
        "head": {"sha": HEAD_SHA},
        **overrides,
    }


def _rules(*contexts: str) -> list[dict[str, Any]]:
    checks = [{"context": context, "integration_id": ACTIONS_APP} for context in contexts]
    return [
        {"type": "required_linear_history"},
        {"type": "required_status_checks", "parameters": {"required_status_checks": checks}},
    ]


def _check(
    name: str,
    check_id: int,
    *,
    conclusion: str | None = "success",
    status: str = "completed",
    app: int = ACTIONS_APP,
    completed_at: str | None = BEFORE_MERGE,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app},
        "completed_at": completed_at if status == "completed" else None,
    }


def _rc_api(**overrides: Any) -> FakeApi:
    """A green RC whose SHA has no full master backstop run at all."""

    return FakeApi(**{"runs": [], "jobs": {}, **overrides})


def test_prove_backstop_resolves_annotated_tag_and_exact_successful_run() -> None:
    api = FakeApi(runs=[_run()], jobs={1: [_job()]})

    proof = gate.prove_backstop(api, tag=TAG)

    assert proof == gate.BackstopProof(run_id=1, source_sha=SOURCE_SHA, event="push", run_attempt=2)
    assert [path for path, _query in api.calls[:2]] == ["git/ref/tags/v4.2.0", f"git/tags/{'b' * 40}"]
    run_queries = [query for path, query in api.calls if path.endswith("/runs")]
    assert {query["event"] for query in run_queries if query is not None} == {"push", "workflow_dispatch"}
    assert all(query is not None and query["head_sha"] == SOURCE_SHA for query in run_queries)


@pytest.mark.parametrize(
    "run_kwargs",
    [
        {"conclusion": "failure"},
        {"status": "cancelled", "conclusion": "cancelled"},
        {"event": "pull_request"},
        {"branch": "release"},
        {"sha": "c" * 40},
    ],
    ids=["failed-run", "cancelled-run", "wrong-event", "wrong-ref", "wrong-sha"],
)
def test_prove_backstop_rejects_non_exact_or_unsuccessful_runs(run_kwargs: dict[str, Any]) -> None:
    api = FakeApi(runs=[_run(**run_kwargs)], jobs={1: [_job()]})

    with pytest.raises(gate.ReleaseBackstopError, match="wait for or re-run the full backstop"):
        gate.prove_backstop(api, tag=TAG)


def test_prove_backstop_rejects_wrong_workflow_path() -> None:
    run = _run()
    run["path"] = ".github/workflows/other.yml"
    api = FakeApi(runs=[run], jobs={1: [_job()]})

    with pytest.raises(gate.ReleaseBackstopError, match="exact source SHA"):
        gate.prove_backstop(api, tag=TAG)


def test_prove_backstop_rejects_empty_jobs_page_with_actionable_error() -> None:
    api = FakeApi(runs=[_run()], jobs={})

    with pytest.raises(gate.ReleaseBackstopError, match="wait for or re-run the full backstop"):
        gate.prove_backstop(api, tag=TAG)


def test_prove_backstop_rejects_missing_terminal_job() -> None:
    api = FakeApi(runs=[_run()], jobs={1: [{"name": "unit-tests", "status": "completed", "conclusion": "success"}]})

    with pytest.raises(gate.ReleaseBackstopError, match="coalesced-away SHA"):
        gate.prove_backstop(api, tag=TAG)


def test_prove_backstop_rejects_cancelled_terminal_job() -> None:
    api = FakeApi(runs=[_run()], jobs={1: [_job(status="completed", conclusion="cancelled")]})

    with pytest.raises(gate.ReleaseBackstopError, match="exact source SHA"):
        gate.prove_backstop(api, tag=TAG)


def test_prove_backstop_accepts_explicit_full_manual_master_run() -> None:
    api = FakeApi(runs=[_run(event="workflow_dispatch")], jobs={1: [_job()]})

    proof = gate.prove_backstop(api, tag=TAG)

    assert proof.event == "workflow_dispatch"


@pytest.mark.parametrize(
    "runs,jobs,expected",
    [
        ([_run()], {1: [_job()]}, 0),
        ([_run(event="workflow_dispatch")], {1: [_job()]}, 0),
        ([], {}, 1),
        ([_run(status="in_progress", conclusion=None)], {1: [_job()]}, 1),
        ([_run(conclusion="failure")], {1: [_job()]}, 1),
        ([_run(conclusion="cancelled")], {1: [_job()]}, 1),
        ([_run(conclusion="skipped")], {1: [_job()]}, 1),
        ([_run(sha="c" * 40)], {1: [_job()]}, 1),
        ([_run(branch="topic")], {1: [_job()]}, 1),
        ([_run(event="pull_request")], {1: [_job()]}, 1),
        ([{**_run(), "path": ".github/workflows/other.yml"}], {1: [_job()]}, 1),
        ([_run()], {}, 1),
        ([_run()], {1: [_job(name="unit-tests")]}, 1),
        ([_run()], {1: [_job(conclusion="skipped")]}, 1),
        ([_run()], {1: [_job(status="in_progress", conclusion=None)]}, 1),
        ([_run()], {1: [_job(conclusion="failure")]}, 1),
    ],
    ids=["push", "dispatch", "missing", "running", "failed", "cancelled", "skipped",
         "wrong-sha", "wrong-branch", "wrong-event", "wrong-workflow", "empty-jobs",
         "missing-terminal", "coalesced", "terminal-running", "terminal-failed"],
)
@pytest.mark.parametrize("rc_flag", [[], ["--rc-pull-request-gate"]], ids=["default", "rc-flag-cannot-bypass-sha-proof"])
def test_source_sha_cli_requires_exact_full_proof_without_a_tag(monkeypatch, runs, jobs, expected, rc_flag) -> None:
    # The old tag-only CLI cannot certify a source before publication creates a
    # tag; this boundary must enforce the same full proof without a ref lookup.
    api = FakeApi(runs=runs, jobs=jobs)
    monkeypatch.setattr(gate, "GitHubApi", lambda *_args: api)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    assert gate.main(["--repository", "avibe-bot/avibe", "--source-sha", SOURCE_SHA, *rc_flag]) == expected
    assert api.calls
    assert all(not path.startswith("git/") for path, _query in api.calls)
    assert all(query["head_sha"] == SOURCE_SHA for path, query in api.calls if path.endswith("/runs"))


@pytest.mark.parametrize("sha", ["", "a" * 39, "g" * 40, "master"])
def test_source_sha_rejects_invalid_commit_before_api_access(sha) -> None:
    api = FakeApi(runs=[_run()], jobs={1: [_job()]})
    with pytest.raises(gate.ReleaseBackstopError, match="invalid source SHA"):
        gate.prove_backstop_sha(api, source_sha=sha)
    assert not api.calls


def test_source_sha_cli_api_errors_fail_closed(monkeypatch) -> None:
    api = FakeApi(runs=[], jobs={})

    def unavailable(*_args, **_kwargs):
        raise gate.ReleaseBackstopError("GitHub API request failed (HTTP 403)")

    monkeypatch.setattr(api, "get", unavailable)
    monkeypatch.setattr(gate, "GitHubApi", lambda *_args: api)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert gate.main(["--repository", "avibe-bot/avibe", "--source-sha", SOURCE_SHA]) == 1


@pytest.mark.parametrize("args", [[], ["--tag", TAG, "--source-sha", SOURCE_SHA]])
def test_backstop_cli_requires_exactly_one_source(args) -> None:
    with pytest.raises(SystemExit) as error:
        gate._parser().parse_args(args)
    assert error.value.code == 2


def test_large_job_list_proves_the_same_run_as_one_page(monkeypatch) -> None:
    jobs = [_job(name=f"unit-{i}") for i in range(119)] + [_job()]
    api = FakeApi(runs=[_run()], jobs={1: jobs})
    proof = gate.prove_backstop(api, tag=TAG)
    queries = [q for path, q in api.calls if path.endswith("/jobs")]
    assert [(q["page"], q["per_page"]) for q in queries] == [(1, 50), (2, 50), (3, 50)]

    assert gate._jobs(api, 1) == jobs
    monkeypatch.setattr(gate, "PAGE_SIZE", 120)
    assert gate.prove_backstop(api, tag=TAG) == proof


@pytest.mark.parametrize("total,second_ids", [(120, []), (120, range(50, 69)), (70, range(20))],
                         ids=["empty-middle", "short-middle", "repeated"])
def test_incomplete_job_listing_rejects_even_a_green_prefix(total, second_ids) -> None:
    api = Mock()
    api.get.side_effect = [
        {"total_count": total, "jobs": [dict(_job(), id=i) for i in range(50)]},
        {"total_count": total, "jobs": [{"id": i} for i in second_ids]},
    ]
    with pytest.raises(gate.ReleaseBackstopError, match="GitHub returned an invalid list response"):
        gate._jobs(api, 1)


@pytest.mark.parametrize("failure", [HTTPError("url", 502, "secret", {}, None), URLError("secret")])
def test_transient_get_retries_then_succeeds(monkeypatch, failure) -> None:
    sleep = Mock()
    monkeypatch.setattr(time, "sleep", sleep)
    opener = Mock(side_effect=[failure, io.BytesIO(b'{"ok": true}')])
    assert gate.GitHubApi("o/r", "secret", opener=opener).get("endpoint") == {"ok": True}
    assert opener.call_count == 2
    sleep.assert_called_once_with(1)


@pytest.mark.parametrize("status,delays", [(502, [1, 2, 4]), (403, [])])
def test_failed_second_page_never_returns_partial_jobs_or_secret(monkeypatch, status, delays) -> None:
    sleep = Mock()
    monkeypatch.setattr(time, "sleep", sleep)
    first = {"total_count": 70, "jobs": [_job()] * 50}
    error = HTTPError("url", status, "secret", {}, None)
    opener = Mock(side_effect=[io.BytesIO(json.dumps(first).encode()), *([error] * 4)])
    with pytest.raises(gate.ReleaseBackstopError) as caught:
        gate._jobs(gate.GitHubApi("o/r", "secret", opener=opener), 1)
    assert str(caught.value) == f"GitHub API request failed (HTTP {status})"
    assert opener.call_count == 2 + len(delays)
    assert sleep.call_args_list == [call(delay) for delay in delays]


def test_workflow_run_pagination_is_followed() -> None:
    api = FakeApi(
        runs=[_run(run_id=index, conclusion="failure") for index in range(1, 51)],
        pages={2: [_run(run_id=101)]},
        jobs={101: [_job()]},
    )

    proof = gate.prove_backstop(api, tag=TAG)

    assert proof.run_id == 101
    run_pages = [query["page"] for path, query in api.calls if path.endswith("/runs") and query is not None]
    assert run_pages == [1, 2, 1, 2]


@pytest.mark.parametrize(
    ("overrides", "backstop"),
    [
        ({}, "missing"),
        (
            # GitHub lists a head's superseded runs beside its newest; skipped satisfies a required check.
            {
                "check_runs": [
                    _check("unit-tests", 1, conclusion="failure"),
                    _check("ruff", 2, conclusion="cancelled"),
                    _check("ruff", 3),
                    _check("unit-tests", 4, conclusion="skipped"),
                ]
            },
            "missing",
        ),
        ({"runs": [_run(status="in_progress", conclusion=None)]}, "pending"),
        ({"runs": [_run(conclusion="failure")]}, "failed"),
        ({"runs": [_run(conclusion="cancelled")]}, "missing"),
        ({"runs_unreadable": True}, "unknown"),
    ],
    ids=[
        "no-backstop",
        "newest-check-run-counts",
        "backstop-pending",
        "backstop-failed",
        "backstop-coalesced-away",
        "backstop-unreadable",
    ],
)
def test_rc_releases_on_its_green_pull_request_whatever_the_backstop_state(
    overrides: dict[str, Any], backstop: str
) -> None:
    proof = gate.prove_release(_rc_api(**overrides), tag=RC_TAG, rc_pull_request_gate=True)

    assert isinstance(proof, gate.PullRequestProof)
    assert (proof.source_sha, proof.pull_number, proof.head_sha) == (SOURCE_SHA, 7, HEAD_SHA)
    assert proof.backstop == backstop


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"check_runs": [_check("ruff", 1), _check("unit-tests", 2, conclusion="failure")]}, r"unit-tests \(failure\)"),
        (
            {"check_runs": [_check("ruff", 1), _check("unit-tests", 2), _check("unit-tests", 3, conclusion="failure")]},
            r"unit-tests \(failure\)",
        ),
        (
            {"check_runs": [_check("ruff", 1), _check("unit-tests", 2, status="in_progress", conclusion=None)]},
            r"unit-tests \(no run completed before the merge; newest is in_progress\)",
        ),
        ({"check_runs": [_check("ruff", 1)]}, r"unit-tests \(missing\)"),
        ({"check_runs": [_check("ruff", 1), _check("unit-tests", 2, app=99)]}, r"unit-tests \(missing\)"),
        ({"pulls": []}, "Could not resolve RC source SHA"),
        ({"pulls": [_pull(merged_at=None)]}, "Could not resolve RC source SHA"),
        ({"pulls": [_pull(merge_commit_sha="e" * 40)]}, "Could not resolve RC source SHA"),
        ({"pulls": [_pull(base={"ref": "release"})]}, "Could not resolve RC source SHA"),
        ({"compare": {"status": "diverged", "merge_base_commit": {"sha": "e" * 40}}}, "is not on master"),
        ({"rules": [{"type": "required_linear_history"}]}, "no required status checks"),
    ],
    ids=[
        "failed-required-check",
        "newer-failure-over-older-success",
        "required-check-still-running",
        "required-check-absent",
        "required-check-from-another-app",
        "no-pull-request",
        "unmerged-pull-request",
        "not-the-merge-commit",
        "merged-into-another-branch",
        "not-on-master",
        "no-required-checks-to-prove",
    ],
)
def test_rc_is_refused_without_a_green_merged_pull_request(overrides: dict[str, Any], message: str) -> None:
    # A green full backstop does not stand in for the pull-request proof.
    api = _rc_api(runs=[_run()], jobs={1: [_job()]}, **overrides)

    with pytest.raises(gate.ReleaseBackstopError, match=message):
        gate.prove_release(api, tag=RC_TAG, rc_pull_request_gate=True)


# Only the state the ruleset enforced when the pull request merged counts:
# a run started after the merge (a label event, a manual rerun) neither blocks
# nor vouches for the RC.
def test_rc_gate_ignores_a_run_still_pending_after_a_green_merge() -> None:
    checks = [_check("ruff", 1), _check("unit-tests", 2), _check("unit-tests", 3, status="in_progress", conclusion=None)]

    proof = gate.prove_release(_rc_api(check_runs=checks), tag=RC_TAG, rc_pull_request_gate=True)

    assert isinstance(proof, gate.PullRequestProof)


def test_rc_gate_ignores_a_failure_completed_after_a_green_merge() -> None:
    checks = [_check("ruff", 1), _check("unit-tests", 2), _check("unit-tests", 3, conclusion="failure", completed_at=AFTER_MERGE)]

    proof = gate.prove_release(_rc_api(check_runs=checks), tag=RC_TAG, rc_pull_request_gate=True)

    assert isinstance(proof, gate.PullRequestProof)


def test_rc_gate_refuses_a_failure_at_merge_even_if_a_later_run_is_green() -> None:
    checks = [_check("ruff", 1), _check("unit-tests", 2, conclusion="failure"), _check("unit-tests", 3, completed_at=AFTER_MERGE)]

    with pytest.raises(gate.ReleaseBackstopError, match=r"unit-tests \(failure\)"):
        gate.prove_release(_rc_api(check_runs=checks), tag=RC_TAG, rc_pull_request_gate=True)


def test_rc_gate_treats_a_context_with_only_post_merge_runs_as_missing() -> None:
    checks = [_check("ruff", 1), _check("unit-tests", 3, completed_at=AFTER_MERGE)]

    with pytest.raises(gate.ReleaseBackstopError, match=r"unit-tests \(no run completed before the merge; newest is success\)"):
        gate.prove_release(_rc_api(check_runs=checks), tag=RC_TAG, rc_pull_request_gate=True)


def test_rc_gate_judges_by_the_newest_run_not_the_last_to_finish_before_the_merge() -> None:
    # The superseded run is cancelled after its replacement already passed; both settle before the merge.
    checks = [
        _check("ruff", 1),
        _check("unit-tests", 2, conclusion="cancelled", completed_at="2026-11-11T02:41:00Z"),
        _check("unit-tests", 3, completed_at="2026-11-11T02:40:00Z"),
    ]

    proof = gate.prove_release(_rc_api(check_runs=checks), tag=RC_TAG, rc_pull_request_gate=True)

    assert isinstance(proof, gate.PullRequestProof)


def test_rc_gate_accepts_a_context_skipped_before_the_merge_as_the_ruleset_does() -> None:
    checks = [_check("ruff", 1), _check("unit-tests", 2, conclusion="skipped")]

    proof = gate.prove_release(_rc_api(check_runs=checks), tag=RC_TAG, rc_pull_request_gate=True)

    assert isinstance(proof, gate.PullRequestProof)


@pytest.mark.parametrize(
    ("tag", "rc_pull_request_gate"),
    [(TAG, True), (RC_TAG, False), ("v4.2.0rc1", True), ("gh-v4.2.0", True)],
    ids=["stable", "rc-without-opt-in", "pypi-prerelease", "gh-tag-that-is-not-an-rc"],
)
def test_only_an_opted_in_rc_releases_without_the_full_backstop(tag: str, rc_pull_request_gate: bool) -> None:
    with pytest.raises(gate.ReleaseBackstopError, match="No successful full master backstop"):
        gate.prove_release(_rc_api(), tag=tag, rc_pull_request_gate=rc_pull_request_gate)

    proof = gate.prove_release(
        _rc_api(runs=[_run()], jobs={1: [_job()]}), tag=tag, rc_pull_request_gate=rc_pull_request_gate
    )

    assert proof == gate.BackstopProof(run_id=1, source_sha=SOURCE_SHA, event="push", run_attempt=2)


@pytest.mark.parametrize(
    ("tag", "api", "outputs", "warned"),
    [
        (RC_TAG, _rc_api(runs=[_run(conclusion="failure")]), f"source_sha={SOURCE_SHA}\n", True),
        (RC_TAG, _rc_api(), f"source_sha={SOURCE_SHA}\n", False),
        (RC_TAG, _rc_api(runs=[_run(status="in_progress", conclusion=None)]), f"source_sha={SOURCE_SHA}\n", False),
        (RC_TAG, _rc_api(runs=[_run()], jobs={1: [_job()]}), f"source_sha={SOURCE_SHA}\nrun_id=1\nrun_attempt=2\n", False),
        (TAG, _rc_api(runs=[_run()], jobs={1: [_job()]}), f"source_sha={SOURCE_SHA}\nrun_id=1\nrun_attempt=2\n", False),
    ],
    ids=["rc-with-red-backstop", "rc-without-backstop", "rc-pending-backstop", "rc-with-green-backstop", "stable"],
)
def test_gate_hands_the_exact_source_to_the_release_and_reports_a_red_rc_backstop(
    tag: str,
    api: FakeApi,
    outputs: str,
    warned: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Every later job checks out `source_sha`; an RC must still provide it, and
    # its red backstop is a warning on the release run, never a refusal.
    github_output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(github_output))
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: api)

    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", tag, "--rc-pull-request-gate"]) == 0

    assert github_output.read_text(encoding="utf-8") == outputs
    assert not any("artifacts" in path for path, _ in api.calls)
    if tag == RC_TAG and "run_id=" not in outputs:
        assert not any(path.endswith("/jobs") for path, _ in api.calls)
    assert ("::warning::The full master backstop failed at RC source" in capsys.readouterr().out) is warned


@pytest.mark.parametrize("attempt", [None, 0, -1, True, "2"])
def test_missing_attempt_disables_reuse_without_changing_gate_acceptance(attempt):
    api = _rc_api(runs=[_run(run_attempt=attempt)], jobs={1: [_job()]})
    proof = gate.prove_release(api, tag=RC_TAG, rc_pull_request_gate=True)
    assert proof.backstop == "success"
    assert proof.full_backstop is not None
    assert proof.full_backstop.run_attempt == 0


@pytest.mark.parametrize("workflow", ["publish.yml", "release_ai.yml", "desktop-release.yml"])
def test_no_release_stage_opts_in_to_the_rc_gate(workflow: str) -> None:
    # Every release stage, RC or stable, requires the full master backstop at
    # the tag's exact SHA: ordinary PRs no longer run the native and browser
    # legs, so a green pull request is not full proof. The RC gate stays in the
    # script for reading state by hand only.
    job = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]["release-backstop"]
    (step,) = [step for step in job["steps"] if "ci_release_backstop.py" in step.get("run", "")]

    assert "--rc-pull-request-gate" not in step["run"].split()
    assert "--tag" in step["run"].split()


# The plain override: an operator-attested accepted risk on RC tags only, not machine proof.
UNVERIFIED = gate.UnverifiedJob(job="web-fetch-macos / web-fetch-runtime (macos-15, 3.12)", reason="no macOS runner [see](x)",
                                go="**Product**: ok to ship without it")
LINE = (
    "not verified in this RC: `web-fetch-macos / web-fetch-runtime (macos-15, 3.12)` \u2014 "
    "`no macOS runner [see](x)` (go: `**Product**: ok to ship without it`)"
)


class NotesApi(FakeApi):
    def __init__(self, *, body: str, **kwargs: Any):
        super().__init__(**kwargs)
        self.body = body

    def get(self, path: str, *, query: dict[str, str | int] | None = None) -> Any:
        if path == f"releases/tags/{RC_TAG}":
            self.calls.append((path, query))
            return {"body": self.body}
        return super().get(path, query=query)


def _red() -> dict[str, Any]:
    return {"runs": [_run(conclusion="failure")], "jobs": {1: [_job(conclusion="failure")]}}


def test_rc_override_replaces_a_red_verdict_and_reports_it() -> None:
    proof = gate.prove_release(FakeApi(**_red()), tag=RC_TAG, unverified=UNVERIFIED)

    assert proof == gate.UnverifiedProof(source_sha=SOURCE_SHA, unverified=UNVERIFIED, backstop="failed", backstop_run_id=1)


def test_rc_override_keeps_its_record_when_the_backstop_is_green() -> None:
    proof = gate.prove_release(FakeApi(runs=[_run()], jobs={1: [_job()]}), tag=RC_TAG, unverified=UNVERIFIED)

    assert proof == gate.UnverifiedProof(source_sha=SOURCE_SHA, unverified=UNVERIFIED, backstop="success", backstop_run_id=1)


def test_override_is_refused_for_a_stable_tag() -> None:
    with pytest.raises(gate.ReleaseBackstopError, match=re.escape("only to gh-vX.Y.ZrcN tags")):
        gate.prove_release(FakeApi(**_red()), tag=TAG, unverified=UNVERIFIED)


@pytest.mark.parametrize(
    ("job", "reason", "go"),
    [
        ("ruff", "", "go"), ("ruff", "why", ""), ("", "why", "go"), ("ruff", "why\nnext", "go"), ("ruff", "why", "a `b` c"),
        ("ruff", "<!-- avibe:update-notification=none -->", "go"),
        ("ruff", "why\u2028next", "go"), ("ruff", "why", "a\u0085b"),
    ],
    ids=["no-reason", "no-go", "no-job", "two-lines", "backtick", "release-control-comment", "line-separator", "next-line"],
)
def test_override_needs_all_three_plain_fields(job: str, reason: str, go: str) -> None:
    with pytest.raises(gate.ReleaseBackstopError):
        gate._unverified_from(job, reason, go)


def test_override_line_renders_every_field_literally() -> None:
    assert UNVERIFIED.line() == LINE
    assert gate.NOTES_LINE_RE.findall(LINE) == [(UNVERIFIED.job, UNVERIFIED.reason, UNVERIFIED.go)]


def test_rc_override_prints_the_line_for_the_summary_and_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    github_output, summary = tmp_path / "github-output", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(github_output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("RELEASE_UNVERIFIED_JOB", UNVERIFIED.job)
    monkeypatch.setenv("RELEASE_UNVERIFIED_REASON", UNVERIFIED.reason)
    monkeypatch.setenv("RELEASE_UNVERIFIED_GO", UNVERIFIED.go)
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: FakeApi(**_red()))

    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", RC_TAG]) == 0

    assert github_output.read_text(encoding="utf-8") == f"source_sha={SOURCE_SHA}\nunverified_line={LINE}\n"
    text = summary.read_text(encoding="utf-8")
    assert "Full master backstop at" in text and "failed (run 1)" in text and text.endswith(f"{LINE}\n")
    assert f"::warning::{LINE}" in capsys.readouterr().out


def _marker(line: str = LINE, source: str = SOURCE_SHA) -> str:
    return f"<!-- avibe:rc-unverified source={source} sha256={hashlib.sha256(line.encode()).hexdigest()} -->"


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        (f"# Notes\n\n{LINE}\n{_marker()}\n\n<!-- ready -->", True),
        ("# Notes without the line", False),
        (f"# Generated prose quoting\n{LINE}\n", False),
        (f"{LINE}\n{_marker(source='e' * 40)}", False),
        (f"{LINE.replace('runner', 'Runner')}\n{_marker()}", False),
        (f"{LINE}\n{_marker()}\n{LINE}\n{_marker()}", False),
        (f"{LINE}\r\n{_marker()}\r\nprose\u2028{_marker()}\n", True),
    ],
    ids=["stage1-line", "no-line", "prose-without-marker", "other-source", "edited-line", "two-markers", "crlf-and-non-lf-separator"],
)
def test_stage2_honours_only_the_stage1_notes_line(
    body: str, accepted: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: NotesApi(body=body, **_red()))

    code = gate.main(["--repository", "fixture/release", "--token", "t", "--tag", RC_TAG, "--unverified-from-notes"])

    assert code == (0 if accepted else 1)


def test_stage2_refuses_its_own_override_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELEASE_UNVERIFIED_JOB", UNVERIFIED.job)
    monkeypatch.setenv("RELEASE_UNVERIFIED_REASON", UNVERIFIED.reason)
    monkeypatch.setenv("RELEASE_UNVERIFIED_GO", UNVERIFIED.go)
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: NotesApi(body=f"{LINE}\n{_marker()}", **_red()))

    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", RC_TAG, "--unverified-from-notes"]) == 1


def test_stages_wire_the_override_through_stage1_notes_only() -> None:
    stage1 = yaml.safe_load((WORKFLOWS / "release_ai.yml").read_text(encoding="utf-8"))
    stage2 = yaml.safe_load((WORKFLOWS / "desktop-release.yml").read_text(encoding="utf-8"))
    names = ("unverified_job", "unverified_reason", "unverified_go")
    assert set(names) <= set(stage1[True]["workflow_dispatch"]["inputs"])
    assert not set(names) & set(stage2[True]["workflow_dispatch"]["inputs"])
    (gate1,) = [s for s in stage1["jobs"]["release-backstop"]["steps"] if "ci_release_backstop.py" in s.get("run", "")]
    assert {f"RELEASE_{name.upper()}" for name in names} <= set(gate1["env"])
    (gate2,) = [s for s in stage2["jobs"]["release-backstop"]["steps"] if "ci_release_backstop.py" in s.get("run", "")]
    assert "--unverified-from-notes" in gate2["run"].split() and not any("UNVERIFIED" in k for k in gate2["env"])
    release_steps = stage1["jobs"]["release"]["steps"]
    (dispatch,) = [s for s in release_steps if s.get("name") == "Dispatch desktop Stage 2"]
    assert "unverified" not in dispatch["run"]
    assert any("UNVERIFIED_LINE" in s.get("env", {}) and "${UNVERIFIED_LINE:-}" in s.get("run", "") for s in release_steps)


@pytest.mark.parametrize("tag", [TAG, RC_TAG])
def test_stage2_never_reads_notes_when_the_backstop_is_green(tag: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A stable release can still be a draft here; the get-by-tag lookup would 404.
    api = NotesApi(body="unused", runs=[_run()], jobs={1: [_job()]})
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: api)

    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", tag, "--unverified-from-notes"]) == 0
    assert not any(path.startswith("releases/") for path, _ in api.calls)


def test_stage2_never_reads_notes_for_a_red_stable_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    api = NotesApi(body=LINE, **_red())
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: api)

    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", TAG, "--unverified-from-notes"]) == 1
    assert not any(path.startswith("releases/") for path, _ in api.calls)


def test_stage2_resolves_the_tag_once_for_marker_and_proof(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    api = NotesApi(body=f"{LINE}\n{_marker()}", **_red())
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setattr(gate, "GitHubApi", lambda repository, token: api)

    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", RC_TAG, "--unverified-from-notes"]) == 0
    # One resolution for the plain proof attempt, one shared by the marker and the override proof.
    assert sum(path.startswith("git/ref/tags/") for path, _ in api.calls) == 2


def test_stage1_line_round_trips_through_stage2() -> None:
    unverified = gate._unverified_from("web-fetch-macos", "粘贴的 reason — ok", "她说：可以")
    line = unverified.line()
    api = NotesApi(body=f"# Notes\n{line}\n{_marker(line)}\n", **_red())

    assert gate.unverified_from_notes(api, RC_TAG, SOURCE_SHA) == unverified


SIMULATOR = "ios-shell / simulator"
FAILED_TESTS = "Failed tests: NavigationPolicyTests/testRedirect; runner stalled during the same wait twice"
SIM_TEST_STEP = "Run XCTest on iPhone Simulator"
SIM_BUILD_STEPS = ("Build bundled mobile UI", "Build for the iOS Simulator SDK",
                   "Verify linked iroh binary in the simulator product", "Build the sheet gesture XCUITest fixture")
RED_OVERRIDES = gate.UnverifiedJob(SIMULATOR, FAILED_TESTS, "Product: ship this RC")
UNIT_STEP = "Require exactly the results declared by this CI mode"
MASTER_STEP = "Certify this exact SHA only after every full-scope job succeeded"
BROWSER_CUTOVER = "9d63490b6b5308d4b76a1ecd1a780da103c73fb0"
UNIT_MATRIX_CUTOVER = "c8f0e1db90a5b831c2ddabfa80d07e54c1c28847"
RUN_URL = "https://github.com/fixture/release/actions/runs/1"
# Job display names from historical lint run 46658921567, attempt 1.
HISTORICAL_LEAVES = """
python-smoke
memory-insight-contract
manifest-consistency
migration-release-guard
show-router-integration
build-linux-artifacts
npm-wrapper
ui-checks (static)
ui-checks (tests 1/3)
ui-checks (tests 2/3)
ui-checks (tests 3/3)
ui-browser-checks (1)
ui-browser-checks (2)
ui-browser-checks (3)
ui-browser-checks (4)
desktop-shell / macos-26
desktop-shell / windows-latest
desktop-shell / windows-driver / Windows ordinary-user driver
model-hub-lifecycle-native (windows-latest)
model-hub-lifecycle-native (macos-15)
model-hub-lifecycle-native (macos-15-intel)
model-hub-lifecycle-native (ubuntu-latest)
model-hub-lifecycle-native (windows-11-arm)
model-hub-lifecycle-native (ubuntu-24.04-arm)
model-hub-hosted-wire
windows-agent (windows-latest)
windows-agent (windows-11-arm)
windows-model-hub (windows-latest)
windows-model-hub (windows-11-arm)
windows-control-ipc
windows-install-smoke (windows-latest)
windows-install-smoke (windows-11-arm)
windows-install-smoke
install-upgrade-regression (installer, macos-15)
install-upgrade-regression (installer, ubuntu-latest)
install-upgrade-regression
web-fetch-macos / web-fetch-runtime (macos-15, 3.12)
web-fetch-macos / web-fetch-runtime (macos-15-intel, 3.12)
web-fetch-runtime / web-fetch-runtime (ubuntu-latest, 3.10-3.14)
web-fetch-runtime / web-fetch-runtime (ubuntu-24.04-arm, 3.12)
web-fetch-runtime / web-fetch-runtime (windows-latest, 3.12)
scenario-evidence
""".strip().splitlines()


def _simulator_jobs() -> list[dict[str, Any]]:
    jobs = [
        _job(name="changes"),
        _job(name="ruff"),
        *(_job(name=name) for name in HISTORICAL_LEAVES),
        *(_job(name=f"unit-tests (Python {v}, {i}/8)") for v in ("3.12", "3.15") for i in range(8)),
        *(_job(name=name, conclusion="skipped") for name in (
            "advisory-ios", "fast-gate", "sensitive-proof", "ios-shell / pr-shard",
            "ios-shell / pr-full-inputs", "ios-shell / pr-full-verdict",
        )),
    ]
    # Keep the three red jobs at stable fixture IDs and cross a page boundary.
    jobs[2:2] = [
        _job(name=SIMULATOR, conclusion="failure"),
        _job(name="unit-tests", conclusion="failure"),
        _job(name="master-full-backstop", conclusion="failure"),
    ]
    for index, job in enumerate(jobs, start=101):
        job.update(id=index, run_id=1, run_attempt=2, head_sha=SOURCE_SHA,
                   check_run_url=f"https://api.github.com/repos/fixture/release/check-runs/{index}")
    jobs[2]["steps"] = [*(_job(name=name) for name in SIM_BUILD_STEPS), {
        **_job(name=SIM_TEST_STEP, conclusion="failure"),
        "started_at": "2026-12-01T14:15:00Z", "completed_at": "2026-12-01T14:20:29Z",
    }, _job(name="Upload XCTest result bundle")]
    for job, step in zip(jobs[3:5], (UNIT_STEP, MASTER_STEP), strict=True):
        job["steps"] = [_job(name="Set up job"), _job(name=step, conclusion="failure"), _job(name="Complete job")]
    return jobs


def _stall_log(*, retry_error="Asynchronous wait failed: Exceeded timeout", warning=True) -> str:
    def phase(initial):
        selected = "All tests" if initial else "Selected tests"
        args = "/tmp/AvibeTests.xcresult test" if initial else (
            "/tmp/AvibeTestsRerun.xcresult -only-testing:AvibeTests/NavigationPolicyTests/testRedirect test-without-building"
        )
        name = "-[AvibeTests.NavigationPolicyTests testRedirect]"
        error = "Asynchronous wait failed: Exceeded timeout" if initial else retry_error
        return ["Command line invocation:", f"  /usr/bin/xcodebuild -project ios/Avibe.xcodeproj -scheme Avibe -resultBundlePath {args}",
                f"Test Case '{name}' started.", "WebContent process (0xabc) took 35 seconds to launch",
                f"/src/a.swift:43: error: {name} : {error}", f"Test Case '{name}' failed (65 seconds).",
                f"Test Suite '{selected}' failed at 2026-12-01 14:23:08.001.",
                "\t Executed 1 test, with 1 failure (0 unexpected) in 65.0 (65.0) seconds",
                "Failing tests:", "\tNavigationPolicyTests.testRedirect()",
                "** TEST FAILED **" if initial else "** TEST EXECUTE FAILED **", "Testing started"]

    lines = phase(True)
    if warning:
        lines.append("##[warning]NavigationPolicyTests.testRedirect failed through a simulator stall "
                     "(WebContent process took 35.0 s to launch) and runs once more.")
    lines.extend([*phase(False), "##[error]Process completed with exit code 65."])
    return (
        "2026-12-01T14:15:00.100Z ##[group]Run set -euo pipefail\n"
        "2026-12-01T14:15:00.101Z set -euo pipefail\n"
        "2026-12-01T14:15:00.102Z xctest() {\n"
        '2026-12-01T14:15:00.103Z python3 ios/scripts/xctest_stall_retry.py rerun "$RUNNER_TEMP/AvibeTests.log" \\\n'
        "2026-12-01T14:15:00.104Z ##[endgroup]\n"
        + "".join(f"2026-12-01T14:20:{index:02}.016Z {line}\n" for index, line in enumerate(lines))
        + "2026-12-01T14:20:29.900Z ##[group]Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9\n"
        "2026-12-01T14:20:29.901Z with:\n"
        "2026-12-01T14:20:29.902Z   name: ios-shell-xcresult\n"
        "2026-12-01T14:20:29.903Z   path: /tmp/AvibeTests.xcresult\n"
        "/tmp/AvibeTestsRerun.xcresult\n\n"
        "2026-12-01T14:20:29.904Z ##[endgroup]\n"
    )


def _master_graph_digest(workflows: Path) -> str:
    graph = {}

    def visit(file):
        if file in graph:
            return
        jobs = yaml.safe_load((workflows / file).read_text(encoding="utf-8"))["jobs"]
        graph[file] = {name: {k: job[k] for k in ("name", "if", "needs", "uses", "with") if k in job}
                       for name, job in jobs.items()}
        for name, job in jobs.items():
            if file == "ios-shell.yml" and name == "simulator":
                graph[file][name]["steps"] = [
                    {k: step[k] for k in ("name", "id", "uses", "if") if k in step}
                    | ({"run": step["run"]} if step.get("name") == SIM_TEST_STEP else {})
                    for step in job["steps"]
                ]
            matrix = job.get("strategy", {}).get("matrix")
            if matrix is not None:
                graph[file][name]["matrix"] = {
                    k: [{field: v for field, v in row.items() if field != "suites"} for row in value]
                    if k == "include" and isinstance(value, list) else value for k, value in matrix.items()
                }
            uses = job.get("uses", "")
            if uses.startswith("./.github/workflows/"):
                visit(uses.removeprefix("./.github/workflows/"))

    visit("lint.yml")
    # Workflow expressions still read the same outputs when ci_scope changes.
    graph["lint.yml"]["unit-test-shards"]["resolved_master_matrix"] = {
        "python": unit_python_versions("MASTER_FULL"), "shard": unit_shards(),
    }
    topology = json.dumps(graph, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(topology.encode()).hexdigest()


def test_master_job_graph_changes_require_an_explicit_rc_inventory_decision() -> None:
    assert _master_graph_digest(WORKFLOWS) == "75c3ea773839dac721bc512ba16d1bf30f1cd339bcc4dc5ca9eb9848f8c1ec27", (
        "The master lint job graph changed, including a reusable workflow or matrix. "
        "Review the legacy RC inventory and simulator step contract explicitly; "
        "never add ios-shell / gate-verdict to its allow-list."
    )


def test_xctest_step_framing_with_real_same_second_upload_lines() -> None:
    # Non-contiguous excerpts from 46961274328 attempt 1, job 143793330867.
    # Paths sanitized; durations, Actions framing, and the successful retry are unchanged.
    log = (
        "2026-12-02T21:32:24.0014950Z ##[group]Run set -euo pipefail\n"
        "2026-12-02T21:32:24.0016280Z \x1b[36;1mset -euo pipefail\x1b[0m\n"
        "2026-12-02T21:32:24.0016680Z \x1b[36;1mxctest() {\x1b[0m\n"
        '2026-12-02T21:32:24.0035820Z \x1b[36;1mpython3 ios/scripts/xctest_stall_retry.py rerun "$RUNNER_TEMP/AvibeTests.log" \\\x1b[0m\n'
        "2026-12-02T21:32:24.2672190Z ##[endgroup]\n"
        "2026-12-02T22:46:45.0902750Z \t/runner/tmp/AvibeTestsRerun.xcresult\n"
        "2026-12-02T22:46:45.0904340Z \n"
        "2026-12-02T22:46:45.0904990Z ** TEST EXECUTE SUCCEEDED **\n"
        "2026-12-02T22:46:45.0905480Z \n"
        "2026-12-02T22:46:45.3245060Z Testing started\n"
        "2026-12-02T22:46:45.5665050Z ##[group]Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9\n"
        "2026-12-02T22:46:45.5667320Z with:\n"
        "2026-12-02T22:46:45.5668060Z   name: ios-shell-xcresult\n"
        "2026-12-02T22:46:45.5669300Z   path: /runner/tmp/AvibeTests.xcresult\n"
        "/runner/tmp/AvibeTestsRerun.xcresult\n"
        "/runner/tmp/*TestsRerun[1-3].xcresult\n"
        "/runner/tmp/native-enumeration-retry.txt\n\n"
        "2026-12-02T22:46:45.5680840Z ##[endgroup]\n"
    )
    lines = gate._simulator_step_log(log)
    assert lines == ["\t/runner/tmp/AvibeTestsRerun.xcresult", "", "** TEST EXECUTE SUCCEEDED **", "", "Testing started"]
    with pytest.raises(gate.ReleaseBackstopError, match="does not prove"):
        gate._verify_stall_log(lines, FAILED_TESTS)


def test_release_parser_reads_the_retry_signature_from_the_actual_classifier(tmp_path, monkeypatch, capsys) -> None:
    from ios.scripts.xctest_stall_retry import record_rerun, stalled_failures

    lines = gate._simulator_step_log(_stall_log())
    end = lines.index("** TEST FAILED **")
    cases, reason = stalled_failures(lines[:end + 1], max_tests=3)
    assert reason is None and [case.name for case in cases] == ["NavigationPolicyTests.testRedirect"]
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    record_rerun(cases, tmp_path / "stall-evidence")
    [signature] = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::warning")]
    # Actions turns workflow commands into timestamped ##[warning] records.
    heading, _, body = signature.partition("::warning title=Simulator stall::")
    assert heading == "" and body
    api = SimulatorApi()
    api.logs = re.sub(r"##\[warning\].*", lambda _match: f"##[warning]{body}", api.logs)
    assert gate.prove_release(api, tag=RC_TAG, unverified=RED_OVERRIDES).failed_run_attempt == 2


class SimulatorApi(NotesApi):
    def __init__(self, *, runs=None, body="", five_lanes=False):
        runs = [_run(conclusion="failure")] if runs is None else runs
        for run in runs:
            run.update(html_url=RUN_URL, check_suite_id=20)
        jobs = _simulator_jobs()
        if five_lanes:
            jobs.append({**jobs[1], "name": "ui-browser-checks (5)", "id": 999})
        super().__init__(runs=runs, jobs={1: jobs}, body=body)
        self.annotation_messages = {
            104: ["ios-shell: 'failure'; expected success in MASTER_FULL", "Process completed with exit code 1."],
            105: ["unit-tests: 'failure'; expected success in MASTER_FULL",
                  "ios-shell: 'failure'; expected success in MASTER_FULL", "Process completed with exit code 1."],
        }
        self.checks = {
            row["id"]: {
                "id": row["id"], "name": row["name"], "head_sha": SOURCE_SHA,
                "status": "completed", "conclusion": "failure", "app": {"id": ACTIONS_APP},
                "check_suite": {"id": 20}, "details_url": f"{RUN_URL}/job/{row['id']}",
                "output": {"annotations_count": len(self.annotation_messages[row["id"]])},
            }
            for row in jobs[3:5]
        }
        self.unit_cutover = {"status": "behind", "merge_base_commit": {"sha": SOURCE_SHA}}
        self.inventory = {"status": "ahead" if five_lanes else "behind",
                          "merge_base_commit": {"sha": BROWSER_CUTOVER if five_lanes else SOURCE_SHA}}
        self.total_count = None
        self.logs = _stall_log()
        self.all_jobs: dict[int, list[dict[str, Any]]] = {}

    def job_log(self, job_id: int) -> str:
        assert job_id == self.job(SIMULATOR)["id"]
        return self.logs

    def job(self, name: str) -> dict[str, Any]:
        return next(job for job in self.jobs[1] if job["name"] == name)

    def get(self, path: str, *, query: dict[str, str | int] | None = None) -> Any:
        if path.startswith("actions/runs/") and path.endswith("/jobs") and query is not None and query.get("filter") == "all":
            self.calls.append((path, query))
            run_id = int(path.split("/")[2])
            start = (int(query["page"]) - 1) * int(query["per_page"])
            rows = self.all_jobs.get(run_id, self.jobs.get(run_id, []))
            return {"total_count": len(rows), "jobs": rows[start:start + int(query["per_page"])]}
        if path.startswith("actions/runs/1/") and path.endswith("/jobs"):
            self.calls.append((path, query))
            assert query is not None
            start = (int(query["page"]) - 1) * int(query["per_page"])
            count = len(self.jobs[1]) if self.total_count is None else self.total_count
            return {"total_count": count, "jobs": self.jobs[1][start:start + int(query["per_page"])]}
        if path == f"compare/{UNIT_MATRIX_CUTOVER}...{SOURCE_SHA}":
            self.calls.append((path, query))
            return self.unit_cutover
        if path == f"compare/{BROWSER_CUTOVER}...{SOURCE_SHA}":
            self.calls.append((path, query))
            return self.inventory
        if path.startswith("check-runs/"):
            self.calls.append((path, query))
            check_id = int(path.split("/")[1])
            if path.endswith("/annotations"):
                return [{"annotation_level": "failure", "message": msg} for msg in self.annotation_messages[check_id]]
            return self.checks[check_id]
        return super().get(path, query=query)


@pytest.mark.parametrize("comparison", [
    {"status": "ahead", "merge_base_commit": {"sha": UNIT_MATRIX_CUTOVER}},
    {"status": "identical", "merge_base_commit": {"sha": SOURCE_SHA}},
    {"status": "diverged", "merge_base_commit": {"sha": BROWSER_CUTOVER}},
    {"status": "behind", "merge_base_commit": {"sha": BROWSER_CUTOVER}},
    {},
])
def test_finished_red_requires_proven_ancestry_before_unit_matrix_cutover(comparison) -> None:
    api = SimulatorApi()  # Even an otherwise qualifying legacy graph must not pass.
    api.unit_cutover = comparison
    with pytest.raises(gate.ReleaseBackstopError, match="only before the unit matrix cutover"):
        gate.prove_release(api, tag=RC_TAG, unverified=RED_OVERRIDES)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("second-red-job", r"web-fetch.*got failure"),
        ("outside-allow-list", "not allow-listed"),
        ("stable", r"only to gh-vX\.Y\.ZrcN tags"),
        ("pypi", r"only to gh-vX\.Y\.ZrcN tags"),
        ("in-progress", "still in progress"),
        ("other-source", "No full master lint run found for exact source SHA"),
        ("named-job-green", r"simulator.*must have concluded failure"),
        ("missing-job-data", "incomplete job list"),
        ("missing-leaf", r"missing .*scenario-evidence"),
        ("missing-lane-five", r"missing .*ui-browser-checks \(5\)"),
        ("skipped-mandatory", r"scenario-evidence.*got skipped"),
        ("unknown-green-job", r"extra or unknown .*unreviewed"),
        ("new-verdict-job", r"extra or unknown .*gate-verdict"),
        ("new-verdict-name", "not allow-listed"),
        ("unknown-layout", "Cannot determine the reviewed master job inventory"),
        ("other-attempt", "does not belong to this run attempt"),
        ("other-job-source", "does not belong to this run attempt"),
        ("rollup-wrong-link", "wrong linked check run"),
        ("rollup-wrong-source", "check run does not belong"),
        ("rollup-wrong-suite", "check run does not belong"),
        ("rollup-wrong-details", "check run does not belong"),
        ("rollup-wrong-app", "check run does not belong"),
        ("missing-annotations", "invalid list response"),
        ("ambiguous-job", "duplicate job"),
        ("setup-failed", "must fail in its verdict step alone"),
        ("unexplained-aggregate", "failure annotations do not prove"),
        ("extra-aggregate-failure", "failure annotations do not prove"),
        ("running-job", r"ruff.*not completed"),
        ("missing-tests", "Failed tests: Suite/testMethod"),
    ],
)
def test_finished_red_rc_exception_refuses_other_or_unproven_failures(case: str, error: str) -> None:
    api = SimulatorApi(five_lanes=case == "missing-lane-five")
    job, reason, tag = SIMULATOR, FAILED_TESTS, RC_TAG
    if case == "second-red-job":
        # An unrelated failure on the final page is just as disqualifying.
        api.job("web-fetch-runtime / web-fetch-runtime (windows-latest, 3.12)")["conclusion"] = "failure"
    elif case == "outside-allow-list":
        job = "ruff"
        api.jobs[1][1]["conclusion"] = "failure"
    elif case == "stable":
        tag = TAG
    elif case == "pypi":
        tag = "v4.2.0rc1"
    elif case == "in-progress":
        api.runs.append(_run(run_id=2, status="in_progress", conclusion=None))
    elif case == "other-source":
        api.runs[0]["head_sha"] = HEAD_SHA
    elif case == "named-job-green":
        api.job(SIMULATOR)["conclusion"] = "success"
    elif case == "missing-job-data":
        api.total_count = len(api.jobs[1]) + 1
    elif case == "missing-leaf":
        api.jobs[1].remove(api.job("scenario-evidence"))
    elif case == "missing-lane-five":
        api.jobs[1].remove(api.job("ui-browser-checks (5)"))
    elif case == "skipped-mandatory":
        api.job("scenario-evidence")["conclusion"] = "skipped"
    elif case in ("unknown-green-job", "new-verdict-job"):
        api.jobs[1].append({**api.job("ruff"), "id": 999,
                            "name": "unreviewed" if case == "unknown-green-job" else "ios-shell / gate-verdict"})
    elif case == "new-verdict-name":
        job = "ios-shell / gate-verdict"
        api.job(SIMULATOR)["name"] = job
    elif case == "unknown-layout":
        api.inventory["status"] = "diverged"
    elif case == "other-attempt":
        api.job("ruff")["run_attempt"] = 1
    elif case == "other-job-source":
        api.job("ruff")["head_sha"] = HEAD_SHA
    elif case == "rollup-wrong-link":
        api.job("unit-tests")["check_run_url"] = api.job("master-full-backstop")["check_run_url"]
    elif case == "rollup-wrong-source":
        api.checks[104]["head_sha"] = HEAD_SHA
    elif case == "rollup-wrong-suite":
        api.checks[104]["check_suite"]["id"] = 21
    elif case == "rollup-wrong-details":
        api.checks[104]["details_url"] = "https://github.com/fixture/release/actions/runs/2/job/104"
    elif case == "rollup-wrong-app":
        api.checks[104]["app"]["id"] = 1
    elif case == "missing-annotations":
        api.annotation_messages[105].pop()
    elif case == "ambiguous-job":
        api.job("ruff")["name"] = SIMULATOR
    elif case == "setup-failed":
        api.job("master-full-backstop")["steps"][0]["conclusion"] = "failure"
    elif case == "unexplained-aggregate":
        api.annotation_messages[105][0] = "unexplained rollup failure"
    elif case == "extra-aggregate-failure":
        api.annotation_messages[105].append("desktop-shell: 'skipped'; expected success in MASTER_FULL")
        api.checks[105]["output"]["annotations_count"] += 1
    elif case == "running-job":
        api.jobs[1][1].update(status="in_progress", conclusion=None)
    elif case == "missing-tests":
        reason = "Failed tests: ; runner stall"

    with pytest.raises(gate.ReleaseBackstopError, match=error):
        gate.prove_release(api, tag=tag, unverified=gate.UnverifiedJob(job, reason, RED_OVERRIDES.go))


@pytest.mark.parametrize("job", [SIMULATOR, "ruff"])
@pytest.mark.parametrize("status", ["completed", "in_progress"])
def test_attestation_cannot_relabel_a_named_finished_failure(job: str, status: str) -> None:
    api = SimulatorApi(runs=[_run(status=status, conclusion="failure" if status == "completed" else None)])
    api.job(job)["conclusion"] = "failure"
    with pytest.raises(gate.ReleaseBackstopError, match="actually completed with failure"):
        gate.prove_release(api, tag=RC_TAG, unverified=gate.UnverifiedJob(job, "no runner", RED_OVERRIDES.go))


@pytest.mark.parametrize("runner_id", [None, 17], ids=["no-runner", "assigned-runner"])
def test_fresh_no_runner_attestation_is_distinct_from_the_finished_red_proof(runner_id) -> None:
    api = SimulatorApi(runs=[_run(status="in_progress", conclusion=None)])
    api.job("ruff").update(status="queued", conclusion=None, runner_id=runner_id)
    api.all_jobs[1] = [*api.jobs[1], {**api.job("changes"), "id": 900, "run_attempt": 1}]
    record = gate.UnverifiedJob("ruff", "no runner", RED_OVERRIDES.go)
    if runner_id is None:
        assert gate.prove_release(api, tag=RC_TAG, unverified=record).backstop == "pending"
        assert not any(path.startswith(("compare/", "check-runs/")) for path, _ in api.calls)
    else:
        with pytest.raises(gate.ReleaseBackstopError, match="already got a runner"):
            gate.prove_release(api, tag=RC_TAG, unverified=record)


@pytest.mark.parametrize("fault", ["older-run", "older-attempt", "partial-pagination", "missing-attempt", "new-verdict"])
def test_fresh_no_runner_reads_complete_history_and_never_covers_the_new_verdict(fault) -> None:
    api = SimulatorApi(runs=[_run(status="queued", conclusion=None, run_attempt=2)])
    api.job(SIMULATOR).update(status="queued", conclusion=None, runner_id=None, steps=[])
    historical = dict(api.job(SIMULATOR), id=901, run_attempt=1, status="completed", conclusion="failure")
    api.all_jobs[1] = [*api.jobs[1], historical]
    error = "actually completed with failure"
    if fault == "older-run":
        api.runs.append(_run(run_id=2, status="queued", conclusion=None, run_attempt=1))
        api.all_jobs[2] = [dict(api.job(SIMULATOR), id=902, run_id=2, run_attempt=1)]
    elif fault == "missing-attempt":
        api.all_jobs[1].remove(historical)
        error = "Incomplete job attempts"
    elif fault == "partial-pagination":
        get = api.get

        def missing_page(path, *, query=None):
            payload = get(path, query=query)
            if query is not None and query.get("filter") == "all" and query.get("page") == 2:
                return {**payload, "jobs": []}
            return payload

        api.get = missing_page
        error = "incomplete job list"
    elif fault == "new-verdict":
        historical["name"] = "ios-shell / gate-verdict"
        error = "four-shard iOS gate verdict is red"
    with pytest.raises(gate.ReleaseBackstopError, match=error):
        gate.prove_release(api, tag=RC_TAG, unverified=gate.UnverifiedJob(SIMULATOR, "no runner", RED_OVERRIDES.go))
    assert any(query and query.get("filter") == "all" for _, query in api.calls)


@pytest.mark.parametrize("fault", [*SIM_BUILD_STEPS, "missing-steps", "missing-upload", "no-retry", "wrong-method",
                                  "no-signature", "retry-assertion", "late-assertion", "retry-different-stall", "truncated",
                                  "wrong-step", "extra-method", "incomplete-summary", "ambiguous-step", "unframed-in-step",
                                  "truncated-upload", "retry-outside-step"])
def test_finished_red_requires_the_real_xctest_retry_and_matching_stall_evidence(fault) -> None:
    api = SimulatorApi()
    job = api.job(SIMULATOR)
    reason = FAILED_TESTS
    if fault in SIM_BUILD_STEPS:
        for step in job["steps"]:
            step["conclusion"] = "failure" if step["name"] == fault else "success"
        error = "fail only in XCTest"
    elif fault == "missing-steps":
        job.pop("steps")
        error = "missing or invalid step evidence"
    elif fault == "missing-upload":
        job["steps"].pop()
        error = "following upload step"
    elif fault in ("no-retry", "retry-outside-step"):
        start, upload = api.logs.split("##[group]Run actions/upload-artifact", 1)
        first, retry = start.split("##[warning]", 1)
        first, warning_timestamp = first.rsplit("\n", 1)
        moved = warning_timestamp + "##[warning]" + retry.rsplit("\n", 1)[0] + "\n" if fault == "retry-outside-step" else ""
        api.logs = first + "\n2026-12-01T14:20:29.900Z ##[group]Run actions/upload-artifact" + upload + moved
        error = "does not prove"
    elif fault in ("wrong-method", "extra-method"):
        reason = reason.replace("/testRedirect", "/testOther" if fault == "wrong-method" else "/testRedirect, Suite/testOther")
        error = "exact simulator failing-test list" if fault == "wrong-method" else "does not prove"
    elif fault == "no-signature":
        api.logs = _stall_log(warning=False)
        error = "missing the classifier's retry signatures"
    elif fault == "retry-assertion":
        api.logs = _stall_log(retry_error="XCTAssertEqual failed: durable state changed")
        error = "does not prove"
    elif fault == "late-assertion":
        api.logs = api.logs.replace("Test Suite 'Selected tests' failed", "src/a.swift:45: error: -[AvibeTests.NavigationPolicyTests testRedirect] : XCTAssertEqual failed\\n2026-12-01T14:20:25.016Z Test Suite 'Selected tests' failed")
        error = "does not prove"
    elif fault == "retry-different-stall":
        first, retry = api.logs.split("test-without-building", 1)
        api.logs = first + "test-without-building" + retry.replace("WebContent process", "GPU process")
        error = "same simulator stall signature"
    elif fault == "wrong-step":
        api.logs = api.logs.replace("xctest() {", "something_else() {")
        error = "Cannot identify one Actions XCTest step group"
    elif fault == "ambiguous-step":
        api.logs += api.logs
        error = "Cannot identify one Actions XCTest step group"
    elif fault == "unframed-in-step":
        api.logs = api.logs.replace("\n2026-12-01T14:20:00", "\nunframed XCTest diagnostic\n2026-12-01T14:20:00", 1)
        error = "incomplete or ambiguous Actions framing"
    elif fault == "incomplete-summary":
        api.logs = api.logs.replace("Executed 1 test, with 1 failure", "Executed 1 test, with 2 failures")
        error = "does not prove"
    elif fault == "truncated-upload":
        api.logs = api.logs.rsplit("\n", 2)[0] + "\n"
        error = "following Actions upload boundary"
    else:
        api.logs = api.logs.split("##[group]Run actions/upload-artifact", 1)[0].rsplit("\n", 1)[0] + "\n"
        error = "following Actions upload boundary"
    with pytest.raises(gate.ReleaseBackstopError, match=error):
        gate.prove_release(api, tag=RC_TAG, unverified=gate.UnverifiedJob(SIMULATOR, reason, RED_OVERRIDES.go))


def test_finished_red_refuses_the_complete_four_shard_topology() -> None:
    api = SimulatorApi(five_lanes=True)
    legacy = api.job(SIMULATOR)
    api.jobs[1].remove(legacy)
    api.jobs[1].extend(dict(legacy, name=f"ios-shell / {name}", id=1001 + i, conclusion=conclusion)
                       for i, (name, conclusion) in enumerate([
                           ("gate-build", "success"), *((f"gate-shard ({i})", "success") for i in range(4)),
                           ("gate-verdict", "failure"), ("pr-native", "skipped"),
                       ]))
    with pytest.raises(gate.ReleaseBackstopError, match="extra or unknown .*gate-verdict"):
        gate.prove_release(api, tag=RC_TAG, unverified=RED_OVERRIDES)


def test_stage2_keeps_a_published_no_runner_attestation_after_the_job_runs(monkeypatch, tmp_path) -> None:
    attested = gate.UnverifiedJob(SIMULATOR, "never got a runner", RED_OVERRIDES.go)
    line = attested.line()
    api = SimulatorApi(body=f"{line}\n{_marker(line)}\n")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setattr(gate, "GitHubApi", lambda *_args: api)
    assert gate.main(["--repository", "fixture/release", "--token", "t", "--tag", RC_TAG, "--unverified-from-notes"]) == 0


@pytest.mark.parametrize("five_lanes", [False, True], ids=["historical", "current"])
def test_simulator_only_rc_exception_proves_the_same_attempt_in_both_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, five_lanes: bool,
) -> None:
    output, summary = tmp_path / "output", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    api = SimulatorApi(five_lanes=five_lanes)
    monkeypatch.setattr(gate, "GitHubApi", lambda *_args: api)
    args = ["--repository", "fixture/release", "--token", "t", "--tag", RC_TAG]

    assert gate.main([*args, "--unverified-job", SIMULATOR, "--unverified-reason", FAILED_TESTS,
                      "--unverified-go", RED_OVERRIDES.go]) == 0

    line = RED_OVERRIDES.line()
    assert output.read_text() == f"source_sha={SOURCE_SHA}\nunverified_line={line}\n"
    assert line in summary.read_text() and "run 1, attempt 2" in summary.read_text()
    assert ("actions/runs/1/attempts/2/jobs", {"page": 1, "per_page": 30}) in api.calls
    # Stage 2 has no exception inputs. It reads the bound line and rechecks the evidence.
    api.body = f"# Notes\n\n{line}\n{_marker(line)}\n"
    assert gate.main([*args, "--unverified-from-notes"]) == 0
    api.body = f"# Notes\n\n{line}\n{_marker(line, source=HEAD_SHA)}\n"
    assert gate.main([*args, "--unverified-from-notes"]) == 1
    api.body = f"# Notes\n\n{line}\n{_marker(line)}\n"
    api.jobs[1][1]["conclusion"] = "timed_out"
    assert gate.main([*args, "--unverified-from-notes"]) == 1
