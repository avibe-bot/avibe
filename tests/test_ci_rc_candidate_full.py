from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from typing import Any
import zipfile

import pytest
import yaml

from scripts import ci_rc_candidate_full as rc
from scripts import ci_release_backstop as backstop
from scripts import ci_scope
from scripts import ios_candidate_proof as ios_proof
from scripts import testflight_source_gate as tf_gate

ROOT = Path(__file__).resolve().parents[1]
LINT_WORKFLOW = ROOT / ".github/workflows/lint.yml"
CONTROLLERS = rc.load_trusted_controllers(ROOT)
TRUSTED_LOGIN, TRUSTED_ID = next(iter(CONTROLLERS.items()))
UNTRUSTED_ACTOR = {"login": "maxvint", "id": 1715211}
TRUSTED_ACTOR = {"login": TRUSTED_LOGIN, "id": TRUSTED_ID}

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
WORKFLOW_SHA = "e" * 40
RC_TSV_TEXT = (ROOT / "ios/ci/rc-candidate-set.tsv").read_text(encoding="utf-8")
RC_COUNT, RC_DIGEST = ios_proof.compute_rc_set_digest(RC_TSV_TEXT)


def _load_lint() -> dict[str, Any]:
    return yaml.safe_load(LINT_WORKFLOW.read_text(encoding="utf-8"))


def _eval_lint_concurrency_group(ctx: dict[str, Any]) -> str:
    """Evaluate lint.yml's exact concurrency.group semantics against an event context."""
    workflow = _load_lint()
    group_expr = workflow["concurrency"]["group"]
    # Verify the checked-in expression structure stays pinned to the evaluated contract.
    assert "inputs.rc_candidate_sha != ''" in group_expr
    assert f"github.actor_id == '{TRUSTED_ID}'" in group_expr
    assert f"github.actor == '{TRUSTED_LOGIN}'" in group_expr
    assert f"github.triggering_actor == '{TRUSTED_LOGIN}'" in group_expr
    assert "format('{0}-rc-candidate-{1}', github.workflow, github.sha)" in group_expr
    assert "format('{0}-rc-candidate-reject-{1}', github.workflow, github.run_id)" in group_expr

    event = ctx["event_name"]
    rc_input = ctx.get("rc_candidate_sha", "")
    if event == "workflow_dispatch" and rc_input != "":
        trusted_match = (
            ctx.get("repository") == rc.CANONICAL_REPOSITORY
            and ctx.get("ref") == rc.MASTER_REF
            and str(ctx.get("actor_id", "")) == str(TRUSTED_ID)
            and ctx.get("actor") == TRUSTED_LOGIN
            and ctx.get("triggering_actor") == TRUSTED_LOGIN
            and rc_input.lower() == ctx.get("sha", "").lower()
        )
        if trusted_match:
            return f"lint-rc-candidate-{ctx['sha']}"
        return f"lint-rc-candidate-reject-{ctx['run_id']}"
    norm_event = "push" if event == "workflow_dispatch" else event
    scope_id = ctx.get("pr_number") or ctx["ref"]
    return f"lint-{norm_event}-{scope_id}"


def _run(
    run_id: int,
    *,
    event: str = "push",
    sha: str = SHA_A,
    status: str = "completed",
    conclusion: str | None = "success",
    attempt: int = 1,
    display_title: str | None = None,
    actor: dict[str, Any] | None = None,
    triggering_actor: dict[str, Any] | None = None,
    created_at: str = "2026-12-06T09:00:00Z",
    run_started_at: str = "2026-12-06T09:00:00Z",
    updated_at: str = "2026-12-06T09:15:00Z",
    branch: str = "master",
    path: str = ".github/workflows/lint.yml",
) -> dict[str, Any]:
    if display_title is None:
        display_title = f"lint {event} {sha}"
    row: dict[str, Any] = {
        "id": run_id,
        "run_attempt": attempt,
        "event": event,
        "head_branch": branch,
        "head_sha": sha,
        "path": path,
        "status": status,
        "conclusion": conclusion,
        "display_title": display_title,
        "actor": actor if actor is not None else TRUSTED_ACTOR,
        "created_at": created_at,
        "run_started_at": run_started_at,
        "updated_at": updated_at,
    }
    if triggering_actor is not None:
        row["triggering_actor"] = triggering_actor
    return row


def _job(
    name: str,
    *,
    job_id: int = 1,
    run_id: int = 100,
    run_attempt: int = 1,
    head_sha: str = SHA_A,
    status: str = "completed",
    conclusion: str | None = "success",
    started_at: str | None = "2026-12-06T09:01:00Z",
    completed_at: str | None = "2026-12-06T09:15:00Z",
    runner_id: int | None = 42,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "started_at": started_at,
        "completed_at": completed_at if status == "completed" else None,
        "runner_id": runner_id,
    }


def _green_full_jobs(run_id: int, *, attempt: int = 1, sha: str = SHA_A) -> list[dict[str, Any]]:
    return [
        _job("changes", job_id=1, run_id=run_id, run_attempt=attempt, head_sha=sha,
             started_at="2026-12-06T09:00:30Z", completed_at="2026-12-06T09:00:45Z"),
        _job("dedup-cancel", job_id=2, run_id=run_id, run_attempt=attempt, head_sha=sha,
             status="completed", conclusion="skipped", started_at=None, completed_at=None, runner_id=None),
        _job("ruff", job_id=3, run_id=run_id, run_attempt=attempt, head_sha=sha,
             started_at="2026-12-06T09:00:50Z", completed_at="2026-12-06T09:01:10Z"),
        _job("master-full-backstop", job_id=4, run_id=run_id, run_attempt=attempt, head_sha=sha,
             started_at="2026-12-06T09:14:50Z", completed_at="2026-12-06T09:15:00Z"),
    ]


class FakeCandidateApi:
    """Offline stateful GitHub REST fixture for RC candidate controller and dedup tests."""

    def __init__(
        self,
        *,
        master_head: str = SHA_A,
        runs: list[dict[str, Any]] | None = None,
        attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
        caller: dict[str, Any] | None = None,
        on_dispatch: Any = None,
        on_get_runs: Any = None,
        compare_status: str = "ahead",
        compare_merge_base: str | None = None,
        broken_total_count: bool = False,
    ) -> None:
        self.repository = rc.CANONICAL_REPOSITORY
        self.master_head = master_head
        self.runs = list(runs or [])
        self.attempt_jobs = dict(attempt_jobs or {})
        self.caller = caller if caller is not None else dict(TRUSTED_ACTOR)
        self.on_dispatch = on_dispatch
        self.on_get_runs = on_get_runs
        self.compare_status = compare_status
        self.compare_merge_base = compare_merge_base
        self.broken_total_count = broken_total_count
        self.dispatches: list[tuple[str, str, dict[str, str]]] = []
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get_user(self) -> dict[str, Any]:
        self.calls.append(("/user", None))
        return self.caller

    def post_dispatch(self, workflow: str, *, ref: str, inputs: dict[str, str]) -> None:
        self.dispatches.append((workflow, ref, dict(inputs)))
        if self.on_dispatch is not None:
            self.on_dispatch(self, workflow, ref, inputs)

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, query))
        if path == "git/ref/heads/master":
            return {"ref": "refs/heads/master", "object": {"type": "commit", "sha": self.master_head}}
        if path.startswith("compare/") and path.endswith("...master"):
            sha = path.removeprefix("compare/").removesuffix("...master")
            base = sha if self.compare_merge_base is None else self.compare_merge_base
            return {"status": self.compare_status, "merge_base_commit": {"sha": base}}
        if path == "actions/workflows/lint.yml/runs":
            if self.on_get_runs is not None:
                self.on_get_runs(self, query)
            q = query or {}
            rows = [
                r
                for r in self.runs
                if (q.get("event") is None or r.get("event") == q.get("event"))
                and (q.get("branch") is None or r.get("head_branch") == q.get("branch"))
                and (q.get("head_sha") is None or r.get("head_sha") == q.get("head_sha"))
            ]
            rows = sorted(rows, key=lambda r: r["id"], reverse=True)
            page = int(q.get("page", 1))
            per_page = int(q.get("per_page", 50))
            chunk = rows[(page - 1) * per_page : page * per_page]
            total = len(rows) + 1 if self.broken_total_count else len(rows)
            return {"total_count": total, "workflow_runs": chunk}
        if path.startswith("actions/runs/") and "/attempts/" in path and path.endswith("/jobs"):
            parts = path.split("/")
            key = (int(parts[2]), int(parts[4]))
            jobs = self.attempt_jobs.get(key, [])
            return {"total_count": len(jobs), "jobs": jobs}
        if path.startswith("actions/runs/") and path.count("/") == 2:
            run_id = int(path.split("/")[2])
            for run in self.runs:
                if run["id"] == run_id:
                    return run
            raise backstop.ReleaseBackstopError("GitHub API request failed (HTTP 404)")
        raise AssertionError(f"Unexpected API path: {path}")


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 6, 9, 30, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        val = self.current
        self.current = val + timedelta(seconds=1)
        return val


# ---------------------------------------------------------------------------
# 1. Concurrency isolation, run-name, and controller trust boundary contracts
# ---------------------------------------------------------------------------

def test_lint_concurrency_isolates_trusted_rc_candidate_from_unrelated_pushes_and_prs() -> None:
    push_group = _eval_lint_concurrency_group({"event_name": "push", "ref": "refs/heads/master", "sha": SHA_A})
    manual_plain = _eval_lint_concurrency_group({"event_name": "workflow_dispatch", "ref": "refs/heads/master", "sha": SHA_A})
    pr_group = _eval_lint_concurrency_group({"event_name": "pull_request", "ref": "refs/pull/99/merge", "pr_number": 99, "sha": SHA_A})
    mg_group = _eval_lint_concurrency_group({"event_name": "merge_group", "ref": "refs/heads/gh-readonly-queue/master/pr-99", "sha": SHA_A})

    assert push_group == "lint-push-refs/heads/master"
    assert manual_plain == "lint-push-refs/heads/master"
    assert pr_group == "lint-pull_request-99"
    assert mg_group == "lint-merge_group-refs/heads/gh-readonly-queue/master/pr-99"

    cand_a_1 = _eval_lint_concurrency_group({
        "event_name": "workflow_dispatch", "repository": rc.CANONICAL_REPOSITORY, "ref": rc.MASTER_REF,
        "sha": SHA_A, "rc_candidate_sha": SHA_A, "actor": TRUSTED_LOGIN, "actor_id": TRUSTED_ID,
        "triggering_actor": TRUSTED_LOGIN, "run_id": 1001,
    })
    cand_a_2 = _eval_lint_concurrency_group({
        "event_name": "workflow_dispatch", "repository": rc.CANONICAL_REPOSITORY, "ref": rc.MASTER_REF,
        "sha": SHA_A, "rc_candidate_sha": SHA_A, "actor": TRUSTED_LOGIN, "actor_id": TRUSTED_ID,
        "triggering_actor": TRUSTED_LOGIN, "run_id": 1002,
    })
    cand_b = _eval_lint_concurrency_group({
        "event_name": "workflow_dispatch", "repository": rc.CANONICAL_REPOSITORY, "ref": rc.MASTER_REF,
        "sha": SHA_B, "rc_candidate_sha": SHA_B, "actor": TRUSTED_LOGIN, "actor_id": TRUSTED_ID,
        "triggering_actor": TRUSTED_LOGIN, "run_id": 1003,
    })
    head_moved = _eval_lint_concurrency_group({
        "event_name": "workflow_dispatch", "repository": rc.CANONICAL_REPOSITORY, "ref": rc.MASTER_REF,
        "sha": SHA_B, "rc_candidate_sha": SHA_A, "actor": TRUSTED_LOGIN, "actor_id": TRUSTED_ID,
        "triggering_actor": TRUSTED_LOGIN, "run_id": 1004,
    })
    untrusted = _eval_lint_concurrency_group({
        "event_name": "workflow_dispatch", "repository": rc.CANONICAL_REPOSITORY, "ref": rc.MASTER_REF,
        "sha": SHA_A, "rc_candidate_sha": SHA_A, "actor": "maxvint", "actor_id": 1715211,
        "triggering_actor": "maxvint", "run_id": 1005,
    })

    # Same-SHA candidate dispatches share one independent per-SHA group; unrelated push never collides.
    assert cand_a_1 == cand_a_2 == f"lint-rc-candidate-{SHA_A}"
    assert cand_a_1 != push_group
    assert cand_b == f"lint-rc-candidate-{SHA_B}"
    assert cand_b != cand_a_1
    # Rejected head-move or untrusted dispatches never collide with push OR valid candidate groups.
    assert head_moved == "lint-rc-candidate-reject-1004"
    assert untrusted == "lint-rc-candidate-reject-1005"
    assert head_moved not in {push_group, cand_a_1, cand_b}
    assert untrusted not in {push_group, cand_a_1, cand_b}

    workflow = _load_lint()
    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    # dedup-cancel only self-cancels GITHUB_RUN_ID and never touches PRs or other runs.
    dedup_job = workflow["jobs"]["dedup-cancel"]
    assert dedup_job["permissions"] == {"actions": "write"}
    assert "actions/runs/${GITHUB_RUN_ID}/cancel" in dedup_job["steps"][0]["run"]
    assert "exit 1" in dedup_job["steps"][0]["run"]
    assert "github.ref == 'refs/heads/master'" in dedup_job["if"]
    assert "needs.changes.outputs.dedup_suppressed == 'true'" in dedup_job["if"]


def test_ci_scope_rejects_head_move_checkout_mismatch_and_untrusted_actor_before_heavy_jobs() -> None:
    base_env = {
        "RC_CANDIDATE_SHA": SHA_A,
        "GITHUB_REPOSITORY": rc.CANONICAL_REPOSITORY,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": rc.MASTER_REF,
        "GITHUB_SHA": SHA_A,
        "GITHUB_ACTOR": TRUSTED_LOGIN,
        "GITHUB_ACTOR_ID": str(TRUSTED_ID),
        "GITHUB_TRIGGERING_ACTOR": TRUSTED_LOGIN,
        "GITHUB_RUN_ID": "5001",
    }
    api = FakeCandidateApi(master_head=SHA_A)

    # Valid trusted candidate at matching head and checkout proceeds cleanly.
    suppressed, reason, run_id = ci_scope.resolve_master_candidate_and_dedup(
        base_env, api=api, checkout_head=SHA_A, root=ROOT,
    )
    assert (suppressed, reason, run_id) == (False, "", None)

    # Head moved between selection and dispatch -> rejected before any heavy job.
    with pytest.raises(rc.CandidateGateError, match="Master head moved"):
        ci_scope.resolve_master_candidate_and_dedup(
            {**base_env, "GITHUB_SHA": SHA_B}, api=api, checkout_head=SHA_B, root=ROOT,
        )

    # Checkout HEAD mismatch -> rejected before any heavy job.
    with pytest.raises(rc.CandidateGateError, match="Actual git checkout HEAD"):
        ci_scope.resolve_master_candidate_and_dedup(
            base_env, api=api, checkout_head=SHA_B, root=ROOT,
        )

    # Untrusted actor or spoofed actor_id or untrusted triggering_actor -> rejected.
    for bad_fields, pattern in (
        ({"GITHUB_ACTOR": "maxvint", "GITHUB_ACTOR_ID": "1715211", "GITHUB_TRIGGERING_ACTOR": "maxvint"}, "not an authorized"),
        ({"GITHUB_ACTOR_ID": "999999"}, "Server actor_id"),
        ({"GITHUB_TRIGGERING_ACTOR": "maxvint"}, "Triggering actor"),
        ({"GITHUB_REF": "refs/heads/feature"}, "requires refs/heads/master"),
        ({"GITHUB_REPOSITORY": "someone/avibe"}, "restricted to avibe-bot/avibe"),
        ({"RC_CANDIDATE_SHA": SHA_A.upper()}, "canonical 40-character lowercase"),
        ({"RC_CANDIDATE_SHA": f" {SHA_A} "}, "canonical 40-character lowercase"),
        ({"RC_CANDIDATE_SHA": SHA_A[:12]}, "canonical 40-character lowercase"),
    ):
        with pytest.raises(rc.CandidateGateError, match=pattern):
            ci_scope.resolve_master_candidate_and_dedup(
                {**base_env, **bad_fields}, api=api, checkout_head=SHA_A, root=ROOT,
            )

    # master-full-backstop gate itself refuses to certify a dedup-suppressed run.
    plan = ci_scope.make_plan("MASTER_FULL")
    outputs = {
        "mode": "MASTER_FULL",
        "plan": json.dumps(plan),
        "dedup_suppressed": "true",
        "unit_shards": json.dumps(ci_scope.unit_shards(mode="MASTER_FULL")),
        "unit_total": json.dumps([len(ci_scope.unit_shards(mode="MASTER_FULL"))]),
        "unit_python": json.dumps(ci_scope.unit_python_versions("MASTER_FULL")),
    }
    needs = {"changes": {"result": "success", "outputs": outputs}}
    for name in (*ci_scope.PRODUCERS, *ci_scope.GATES):
        needs[name] = {"result": "success"}
    with pytest.raises(ValueError, match="dedup-suppressed"):
        ci_scope.check_gate("master-full-backstop", needs, event_name="workflow_dispatch", ref=rc.MASTER_REF)


# ---------------------------------------------------------------------------
# 2. Idempotency: green reuse, actually-started natural run, zero-job pending, red
# ---------------------------------------------------------------------------

def test_green_reuse_separates_confirm_latency_from_historical_execution() -> None:
    clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc))
    green_run = _run(
        201, event="push", sha=SHA_A, status="completed", conclusion="success", attempt=1,
        created_at="2026-12-06T09:00:00Z", updated_at="2026-12-06T09:15:00Z",
    )
    api = FakeCandidateApi(
        master_head=SHA_B,  # Even if master advanced since SHA_A went green, reuse existing green proof.
        runs=[green_run],
        attempt_jobs={(201, 1): _green_full_jobs(201, attempt=1, sha=SHA_A)},
    )
    rec = rc.ensure_candidate_full(api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, now_fn=clock.now)
    assert api.dispatches == []
    assert rec.action == "reuse_green"
    assert rec.mode == "reuse"
    assert rec.verdict == "success"
    assert rec.run_id == 201 and rec.run_attempt == 1 and rec.run_event == "push"
    assert rec.selection_utc == "2026-12-06T10:00:00Z"
    assert rec.verdict_utc == "2026-12-06T10:00:01Z"
    assert rec.confirm_latency_seconds == 1.0
    assert rec.selection_to_verdict_seconds is None
    assert rec.historical_run_created_utc == "2026-12-06T09:00:00Z"
    assert rec.first_runner_acquired_utc == "2026-12-06T09:00:30Z"
    assert rec.historical_verdict_utc == "2026-12-06T09:15:00Z"
    assert rec.historical_execution_seconds == 900.0
    assert rec.historical_runner_wall_seconds == 870.0


def test_actually_started_natural_push_is_followed_without_duplicate_dispatch() -> None:
    clock = FakeClock()
    running_push = _run(301, event="push", sha=SHA_A, status="in_progress", conclusion=None, attempt=1)
    running_jobs = [
        _job("changes", job_id=10, run_id=301, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="success",
             started_at="2026-12-06T09:30:05Z", completed_at="2026-12-06T09:30:20Z"),
        _job("ruff", job_id=11, run_id=301, run_attempt=1, head_sha=SHA_A, status="in_progress", conclusion=None,
             started_at="2026-12-06T09:30:22Z"),
    ]
    api = FakeCandidateApi(master_head=SHA_A, runs=[running_push], attempt_jobs={(301, 1): running_jobs})
    rec = rc.ensure_candidate_full(api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, now_fn=clock.now)
    assert api.dispatches == []
    assert rec.action == "reuse_running"
    assert rec.mode == "reuse"
    assert rec.run_id == 301 and rec.run_attempt == 1 and rec.run_event == "push"
    assert rec.first_runner_acquired_utc == "2026-12-06T09:30:05Z"
    assert rec.verdict == "pending"


def test_zero_job_fake_in_progress_natural_push_dispatches_independent_candidate_and_second_selection_reuses() -> None:
    clock = FakeClock()
    # Real GitHub concurrency-queue artifact: status=in_progress and run_started_at set, but 0 jobs.
    fake_running_push = _run(
        401, event="push", sha=SHA_A, status="in_progress", conclusion=None, attempt=1,
        created_at="2026-12-06T09:20:00Z", run_started_at="2026-12-06T09:20:00Z",
    )

    def _spawn(fake: FakeCandidateApi, _wf: str, _ref: str, inputs: dict[str, str]) -> None:
        sha = inputs["rc_candidate_sha"]
        fake.runs.append(
            _run(
                402, event="workflow_dispatch", sha=sha, status="queued", conclusion=None, attempt=1,
                display_title=rc.expected_candidate_title(sha), actor=TRUSTED_ACTOR,
            )
        )
        fake.attempt_jobs[(402, 1)] = []

    api = FakeCandidateApi(
        master_head=SHA_A, runs=[fake_running_push], attempt_jobs={(401, 1): []}, on_dispatch=_spawn,
    )
    first = rc.ensure_candidate_full(
        api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, now_fn=clock.now, sleep_fn=lambda _: None,
    )
    assert len(api.dispatches) == 1
    assert api.dispatches[0] == ("lint.yml", "master", {"rc_candidate_sha": SHA_A})
    assert first.action == "dispatched" and first.mode == "dispatch"
    assert first.run_id == 402 and first.run_attempt == 1 and first.run_event == "workflow_dispatch"

    # Second selection for the exact same SHA while candidate 402 still has 0 jobs reuses 402 (no second dispatch).
    second = rc.ensure_candidate_full(
        api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, now_fn=clock.now, sleep_fn=lambda _: None,
    )
    assert len(api.dispatches) == 1
    assert second.action == "reuse_candidate_pending" and second.mode == "reuse"
    assert second.run_id == 402 and second.run_attempt == 1


def test_actual_red_run_refuses_redispatch_in_both_controller_and_workflow_dedup() -> None:
    red_push = _run(501, event="push", sha=SHA_A, status="completed", conclusion="failure", attempt=1)
    red_jobs = [
        _job("changes", job_id=1, run_id=501, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="success"),
        _job("unit-tests", job_id=2, run_id=501, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="failure"),
    ]
    api = FakeCandidateApi(master_head=SHA_A, runs=[red_push], attempt_jobs={(501, 1): red_jobs})

    rec = rc.ensure_candidate_full(api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT)
    assert api.dispatches == []
    assert rec.action == "refused_red" and rec.mode == "refused" and rec.verdict == "failure"
    assert rec.run_id == 501 and rec.run_attempt == 1

    # Server-side changes dedup also refuses if someone dispatches anyway.
    with pytest.raises(rc.ActualRedRunError, match="Actual red full run 501"):
        rc.evaluate_workflow_dedup(
            api, event_name="workflow_dispatch", sha=SHA_A, current_run_id=502, controllers=CONTROLLERS,
        )


# ---------------------------------------------------------------------------
# 3. Races: head-move, lost receipt, API missing page, ambiguous identity,
#    waiting natural push waking up, and zero-mutual-yield dedup handoff
# ---------------------------------------------------------------------------

def test_head_move_before_and_during_dispatch_is_rejected_without_substituting_new_tip() -> None:
    # Before dispatch: master already moved to SHA_B -> zero dispatch calls.
    api_before = FakeCandidateApi(master_head=SHA_B, runs=[], attempt_jobs={})
    rec_before = rc.ensure_candidate_full(api_before, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT)
    assert api_before.dispatches == []
    assert rec_before.action == "rejected_head_moved" and rec_before.verdict == "rejected"
    assert rec_before.master_head_sha == SHA_B

    # During dispatch: master moves to SHA_B right as POST lands -> GitHub spawns rejected run on SHA_B.
    def _spawn_moved(fake: FakeCandidateApi, _wf: str, _ref: str, _inputs: dict[str, str]) -> None:
        fake.master_head = SHA_B
        fake.runs.append(
            _run(
                602, event="workflow_dispatch", sha=SHA_B, status="completed", conclusion="failure", attempt=1,
                display_title=rc.expected_rejected_title(SHA_B), actor=TRUSTED_ACTOR,
            )
        )
        fake.attempt_jobs[(602, 1)] = [
            _job("changes", job_id=1, run_id=602, run_attempt=1, head_sha=SHA_B, status="completed", conclusion="failure")
        ]

    api_race = FakeCandidateApi(master_head=SHA_A, runs=[], attempt_jobs={}, on_dispatch=_spawn_moved)
    rec_race = rc.ensure_candidate_full(
        api_race, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, sleep_fn=lambda _: None,
    )
    assert rec_race.action == "rejected_head_moved" and rec_race.verdict == "rejected"
    assert rec_race.master_head_sha == SHA_B


def test_unauthorized_caller_refused_before_dispatch() -> None:
    api = FakeCandidateApi(master_head=SHA_A, caller=UNTRUSTED_ACTOR)
    rec = rc.ensure_candidate_full(api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT)
    assert api.dispatches == []
    assert rec.action == "rejected_unauthorized" and rec.verdict == "rejected"


def test_lost_receipt_recovers_if_run_appeared_and_fails_unverified_if_missing() -> None:
    # Case 1: POST raises DispatchUncertainError (e.g. timeout), but GitHub did create run 701.
    def _timeout_but_created(fake: FakeCandidateApi, _wf: str, _ref: str, inputs: dict[str, str]) -> None:
        sha = inputs["rc_candidate_sha"]
        fake.runs.append(
            _run(701, event="workflow_dispatch", sha=sha, status="queued", conclusion=None, attempt=1,
                 display_title=rc.expected_candidate_title(sha), actor=TRUSTED_ACTOR)
        )
        fake.attempt_jobs[(701, 1)] = []
        raise rc.DispatchUncertainError("Dispatch transport error (TimeoutError); receipt uncertain")

    api_recovered = FakeCandidateApi(master_head=SHA_A, on_dispatch=_timeout_but_created)
    rec = rc.ensure_candidate_full(
        api_recovered, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT,
        receipt_timeout=1.0, sleep_fn=lambda _: None,
    )
    assert len(api_recovered.dispatches) == 1  # Never blind-retried POST.
    assert rec.action == "dispatched" and rec.run_id == 701 and "recovered after" in rec.reason

    # Case 2: POST raises DispatchUncertainError and NO run ever appears -> explicit unverified.
    def _timeout_no_run(_fake: FakeCandidateApi, _wf: str, _ref: str, _inputs: dict[str, str]) -> None:
        raise rc.DispatchUncertainError("Dispatch HTTP 502; receipt uncertain")

    api_missing = FakeCandidateApi(master_head=SHA_A, on_dispatch=_timeout_no_run)
    with pytest.raises(rc.UnverifiedCandidateError, match="Missing dispatch receipt"):
        rc.ensure_candidate_full(
            api_missing, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT,
            receipt_timeout=0.0, sleep_fn=lambda _: None,
        )
    assert len(api_missing.dispatches) == 1


def test_api_missing_page_and_ambiguous_receipt_fail_closed_unverified() -> None:
    # Truncated pagination / total_count mismatch -> explicit UnverifiedCandidateError.
    api_broken = FakeCandidateApi(master_head=SHA_A, runs=[_run(801, sha=SHA_A)], broken_total_count=True)
    with pytest.raises(rc.UnverifiedCandidateError, match="Could not read"):
        rc.ensure_candidate_full(api_broken, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT)

    # Ambiguous receipt (two new candidate runs appear) -> explicit UnverifiedCandidateError.
    def _spawn_two(fake: FakeCandidateApi, _wf: str, _ref: str, inputs: dict[str, str]) -> None:
        sha = inputs["rc_candidate_sha"]
        for rid in (802, 803):
            fake.runs.append(
                _run(rid, event="workflow_dispatch", sha=sha, status="queued", conclusion=None, attempt=1,
                     display_title=rc.expected_candidate_title(sha), actor=TRUSTED_ACTOR)
            )
            fake.attempt_jobs[(rid, 1)] = []

    api_ambig = FakeCandidateApi(master_head=SHA_A, on_dispatch=_spawn_two)
    with pytest.raises(rc.UnverifiedCandidateError, match="Ambiguous dispatch receipt"):
        rc.ensure_candidate_full(
            api_ambig, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT,
            receipt_timeout=0.0, sleep_fn=lambda _: None,
        )


def test_waiting_natural_push_and_candidate_dedup_never_duplicate_or_mutually_yield() -> None:
    # Case A: Candidate already committed (producer job `ruff` created) when waiting natural push wakes up.
    cand_committed = _run(
        901, event="workflow_dispatch", sha=SHA_A, status="in_progress", conclusion=None, attempt=1,
        display_title=rc.expected_candidate_title(SHA_A), actor=TRUSTED_ACTOR,
    )
    cand_jobs = [
        _job("changes", job_id=1, run_id=901, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="success"),
        _job("dedup-cancel", job_id=2, run_id=901, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="skipped",
             started_at=None, completed_at=None, runner_id=None),
        _job("ruff", job_id=3, run_id=901, run_attempt=1, head_sha=SHA_A, status="in_progress", conclusion=None),
    ]
    api_a = FakeCandidateApi(master_head=SHA_A, runs=[cand_committed], attempt_jobs={(901, 1): cand_jobs})
    dec_push = rc.evaluate_workflow_dedup(
        api_a, event_name="push", sha=SHA_A, current_run_id=900, controllers=CONTROLLERS,
        overlap_wait_seconds=0.0, sleep_fn=lambda _: None,
    )
    assert dec_push == rc.DedupDecision(True, "candidate_already_running", 901)

    # Case B: Candidate yielded to natural push (only changes + dedup-cancel, ZERO non-skipped producers) -> push MUST NOT yield!
    cand_yielding = _run(
        902, event="workflow_dispatch", sha=SHA_A, status="in_progress", conclusion=None, attempt=1,
        display_title=rc.expected_candidate_title(SHA_A), actor=TRUSTED_ACTOR,
    )
    yielding_jobs = [
        _job("changes", job_id=1, run_id=902, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="success"),
        _job("dedup-cancel", job_id=2, run_id=902, run_attempt=1, head_sha=SHA_A, status="in_progress", conclusion=None),
    ]
    api_b = FakeCandidateApi(master_head=SHA_A, runs=[cand_yielding], attempt_jobs={(902, 1): yielding_jobs})
    dec_push_b = rc.evaluate_workflow_dedup(
        api_b, event_name="push", sha=SHA_A, current_run_id=900, controllers=CONTROLLERS,
        overlap_wait_seconds=0.0, sleep_fn=lambda _: None,
    )
    assert dec_push_b == rc.DedupDecision(False)

    # Case C: Query-vs-dispatch race — natural push starts `changes` before candidate finishes `changes` -> candidate yields,
    # and CLI --wait hands off cleanly to the producing natural push run until green verdict.
    push_started = _run(910, event="push", sha=SHA_A, status="completed", conclusion="success", attempt=1)
    cand_cancelled = _run(
        911, event="workflow_dispatch", sha=SHA_A, status="completed", conclusion="cancelled", attempt=1,
        display_title=rc.expected_candidate_title(SHA_A), actor=TRUSTED_ACTOR,
    )
    api_c = FakeCandidateApi(
        master_head=SHA_A,
        runs=[push_started, cand_cancelled],
        attempt_jobs={
            (910, 1): _green_full_jobs(910, attempt=1, sha=SHA_A),
            (911, 1): [
                _job("changes", job_id=1, run_id=911, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="success"),
                _job("dedup-cancel", job_id=2, run_id=911, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="cancelled"),
            ],
        },
    )
    # Verify candidate changes yields to a started push run.
    push_running = _run(910, event="push", sha=SHA_A, status="in_progress", conclusion=None, attempt=1)
    api_c_live = FakeCandidateApi(
        master_head=SHA_A,
        runs=[push_running],
        attempt_jobs={(910, 1): [_job("changes", job_id=1, run_id=910, run_attempt=1, head_sha=SHA_A, status="queued", conclusion=None, started_at=None, runner_id=None)]},
    )
    dec_cand = rc.evaluate_workflow_dedup(
        api_c_live, event_name="workflow_dispatch", sha=SHA_A, current_run_id=911, controllers=CONTROLLERS,
    )
    assert dec_cand == rc.DedupDecision(True, "natural_push_started", 910)

    # And when waiting on 911 after it self-cancelled, CLI hands off to producing push run 910!
    clock = FakeClock()
    rec = rc._wait_for_verdict(
        api_c,
        repository=rc.CANONICAL_REPOSITORY,
        sha=SHA_A,
        selection_dt=clock.now(),
        action="dispatched",
        mode="dispatch",
        initial_run=rc.classify_run(cand_cancelled, api_c.attempt_jobs[(911, 1)], sha=SHA_A, controllers=CONTROLLERS),
        controllers=CONTROLLERS,
        poll_interval=0.0,
        wait_timeout=10.0,
        now_fn=clock.now,
        sleep_fn=lambda _: None,
    )
    assert rec.action == "reuse_handoff" and rec.mode == "reuse"
    assert rec.verdict == "success" and rec.run_id == 910 and rec.run_attempt == 1 and rec.run_event == "push"
    assert rec.handoff_from_run_id == 911


# ---------------------------------------------------------------------------
# 4. Both consumers (ci_release_backstop + testflight_source_gate):
#    accept genuine push & candidate runs; reject wrong SHA and skipped shells
# ---------------------------------------------------------------------------

def _content(text: str) -> dict[str, Any]:
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}


def _ios_proof_zip(sha: str, ios_run_id: int = 99001, attempt: int = 1) -> bytes:
    payload = {
        "schema_version": 1,
        "repository": rc.CANONICAL_REPOSITORY,
        "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
        "workflow_ref": ios_proof.MASTER_REF,
        "workflow_sha": WORKFLOW_SHA,
        "event": "workflow_dispatch",
        "run_id": str(ios_run_id),
        "run_attempt": str(attempt),
        "mode": "rc",
        "source_sha": sha,
        "verdict_job": ios_proof.RC_VERDICT_JOB,
        "plan_sha": "1" * 64,
        "products_sha": "2" * 64,
        "products_id": "777",
        "shard_count": 4,
        "shards": [0, 1, 2, 3],
        "rc_candidate_count": RC_COUNT,
        "assigned_count": RC_COUNT,
        "passed_count": RC_COUNT,
        "rc_set_sha256": RC_DIGEST,
        "retired": [],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(ios_proof.RC_PROOF_FILENAME, json.dumps(payload, sort_keys=True))
    return buf.getvalue()


class ConsumerApi:
    """Offline fixture serving both ci_release_backstop and testflight_source_gate with full iOS 4-shard proof."""

    def __init__(self, *, lint_runs: list[dict[str, Any]], lint_jobs: dict[tuple[int, int], list[dict[str, Any]]], sha: str = SHA_A) -> None:
        self.repository = rc.CANONICAL_REPOSITORY
        self.sha = sha
        self.lint_runs = lint_runs
        self.lint_jobs = lint_jobs
        self.ios_run_id = 99001
        self.ios_run = {
            "id": self.ios_run_id,
            "name": ios_proof.IOS_GATE_WORKFLOW_NAME,
            "display_title": ios_proof.expected_rc_run_name(sha),
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_dispatch",
            "head_branch": "master",
            "head_sha": WORKFLOW_SHA,
            "path": ios_proof.IOS_GATE_WORKFLOW_PATH,
            "run_attempt": 1,
        }
        self.ios_jobs = [
            _job("prepare", job_id=10, run_id=self.ios_run_id, run_attempt=1, head_sha=WORKFLOW_SHA),
            _job("gate-build", job_id=11, run_id=self.ios_run_id, run_attempt=1, head_sha=WORKFLOW_SHA),
            *[_job(f"gate-shard ({i})", job_id=20 + i, run_id=self.ios_run_id, run_attempt=1, head_sha=WORKFLOW_SHA) for i in range(4)],
            _job("ios-gate-verdict", job_id=30, run_id=self.ios_run_id, run_attempt=1, head_sha=WORKFLOW_SHA),
        ]
        self.artifact_bytes = {700: _ios_proof_zip(sha, self.ios_run_id, 1)}

    def get_optional(self, path: str, *, query: dict[str, Any] | None = None) -> Any | None:
        if path == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            return {"type": "file"}
        return self.get(path, query=query)

    def get_bytes(self, path: str, *, query: dict[str, Any] | None = None) -> bytes:
        art_id = int(path.split("/")[2])
        return self.artifact_bytes[art_id]

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        q = query or {}
        if path in (f"compare/{self.sha}...master", f"compare/{WORKFLOW_SHA}...master"):
            target = path.removeprefix("compare/").removesuffix("...master")
            return {"status": "ahead", "merge_base_commit": {"sha": target}}
        if path == f"contents/{ios_proof.RC_CANDIDATE_SET_PATH}":
            return _content(RC_TSV_TEXT)
        if path == "actions/workflows/lint.yml/runs":
            rows = [r for r in self.lint_runs if q.get("event") is None or r.get("event") == q.get("event")]
            return {"total_count": len(rows), "workflow_runs": rows if int(q.get("page", 1)) == 1 else []}
        if path == "actions/workflows/ios-gate.yml/runs":
            return {"total_count": 1, "workflow_runs": [self.ios_run] if int(q.get("page", 1)) == 1 else []}
        if path == f"actions/runs/{self.ios_run_id}/artifacts":
            return {"total_count": 1, "artifacts": [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]}
        if "/attempts/" in path and path.endswith("/jobs"):
            parts = path.split("/")
            rid, att = int(parts[2]), int(parts[4])
            if rid == self.ios_run_id and att == 1:
                return {"total_count": len(self.ios_jobs), "jobs": self.ios_jobs}
            jobs = self.lint_jobs.get((rid, att), [])
            return {"total_count": len(jobs), "jobs": jobs}
        raise AssertionError(f"Unexpected consumer API path: {path}")


@pytest.mark.parametrize("event,title", [
    ("push", f"lint push {SHA_A}"),
    ("workflow_dispatch", rc.expected_candidate_title(SHA_A)),
], ids=["natural-push", "trusted-rc-candidate"])
def test_both_consumers_accept_genuine_push_and_candidate_runs_with_full_ios_proof(event: str, title: str) -> None:
    run = _run(1200, event=event, sha=SHA_A, status="completed", conclusion="success", attempt=1, display_title=title)
    api = ConsumerApi(lint_runs=[run], lint_jobs={(1200, 1): _green_full_jobs(1200, attempt=1, sha=SHA_A)})

    rb = backstop.prove_backstop_sha(api, source_sha=SHA_A)
    assert rb.run_id == 1200 and rb.run_attempt == 1 and rb.event == event and rb.source_sha == SHA_A
    assert rb.ios_gate is not None and rb.ios_gate.run_id == 99001

    tf = tf_gate.prove_source(api, source_sha=SHA_A)
    assert tf.run_id == 1200 and tf.run_attempt == 1 and tf.event == event and tf.source_sha == SHA_A
    assert tf.ios_gate_run_id == 99001


@pytest.mark.parametrize("case,run_overrides,jobs_override", [
    (
        "wrong-run-sha",
        {"event": "workflow_dispatch", "sha": SHA_B, "display_title": rc.expected_candidate_title(SHA_B)},
        None,
    ),
    (
        "mismatched-candidate-title",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_B)},
        None,
    ),
    (
        "rejected-candidate-title",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_rejected_title(SHA_A)},
        None,
    ),
    (
        "skipped-matrix-shell-missing-backstop",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [_job("changes", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A)],
    ),
    (
        "skipped-matrix-shell-skipped-backstop",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [
            _job("changes", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A),
            _job("master-full-backstop", job_id=2, run_id=1300, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="skipped"),
        ],
    ),
    (
        "dedup-cancel-shell",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [
            _job("changes", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A),
            _job("dedup-cancel", job_id=2, run_id=1300, run_attempt=1, head_sha=SHA_A, status="completed", conclusion="cancelled"),
            _job("master-full-backstop", job_id=3, run_id=1300, run_attempt=1, head_sha=SHA_A),
        ],
    ),
    (
        "wrong-job-head-sha",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [_job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_B)],
    ),
    (
        "wrong-job-attempt",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A), "attempt": 2},
        [_job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A)],
    ),
])
def test_both_consumers_reject_wrong_sha_and_shell_runs(
    case: str, run_overrides: dict[str, Any], jobs_override: list[dict[str, Any]] | None,
) -> None:
    run = _run(1300, status="completed", conclusion="success", **run_overrides)
    attempt = int(run.get("run_attempt", 1))
    jobs = _green_full_jobs(1300, attempt=attempt, sha=run["head_sha"]) if jobs_override is None else jobs_override
    api = ConsumerApi(lint_runs=[run], lint_jobs={(1300, attempt): jobs})

    with pytest.raises(backstop.ReleaseBackstopError):
        backstop.prove_backstop_sha(api, source_sha=SHA_A)
    with pytest.raises(tf_gate.TestFlightSourceError):
        tf_gate.prove_source(api, source_sha=SHA_A)


def test_ci_scope_subprocess_rejects_head_move_with_zero_outputs_and_cli_writes_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import subprocess
    import sys

    out_file = tmp_path / "github_output.txt"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": rc.MASTER_REF,
        "GITHUB_REPOSITORY": rc.CANONICAL_REPOSITORY,
        "GITHUB_SHA": SHA_B,
        "RC_CANDIDATE_SHA": SHA_A,
        "GITHUB_ACTOR": TRUSTED_LOGIN,
        "GITHUB_ACTOR_ID": str(TRUSTED_ID),
        "GITHUB_TRIGGERING_ACTOR": TRUSTED_LOGIN,
        "GITHUB_RUN_ID": "9999",
        "GITHUB_OUTPUT": str(out_file),
    }
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "Master head moved" in proc.stdout
    assert not out_file.exists() or out_file.read_text(encoding="utf-8") == ""

    # CLI main() writes structured telemetry JSON and returns exit code 2 on explicit unverified.
    json_out = tmp_path / "telemetry.json"
    fake_broken = FakeCandidateApi(master_head=SHA_A, runs=[_run(1400, sha=SHA_A)], broken_total_count=True)
    monkeypatch.setattr(rc, "DispatchGitHubApi", lambda repo, token: fake_broken)
    code = rc.main(["--repository", rc.CANONICAL_REPOSITORY, "--sha", SHA_A, "--token", "tok", "--json-out", str(json_out)])
    assert code == 2
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["sha"] == SHA_A and data["verdict"] == "unverified" and data["action"] == "unverified"
    assert data["selection_utc"] and data["verdict_utc"]

