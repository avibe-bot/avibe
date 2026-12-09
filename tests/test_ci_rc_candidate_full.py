from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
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
WORKFLOW_SHA = "e" * 40
RC_TSV_TEXT = (ROOT / "ios/ci/rc-candidate-set.tsv").read_text(encoding="utf-8")
RC_COUNT, RC_DIGEST = ios_proof.compute_rc_set_digest(RC_TSV_TEXT)

_GHA_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<OP>&&|\|\||==|!=)
      | (?P<PUNCT>[(),])
      | (?P<STR>'(?:''|[^'])*')
      | (?P<IDENT>[A-Za-z_][A-Za-z0-9_.-]*)
    )""",
    re.VERBOSE,
)


def _load_lint() -> dict[str, Any]:
    return yaml.safe_load(LINT_WORKFLOW.read_text(encoding="utf-8"))


def _gha_truthy(value: Any) -> bool:
    if value is None or value is False or value == "" or value == 0:
        return False
    return True


def _gha_equal(left: Any, right: Any) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return left.lower() == right.lower()
    return left == right


def _gha_lookup(context: dict[str, Any], dotted_path: str) -> Any:
    current: Any = context
    for part in dotted_path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return ""
    return "" if current is None else current


class _GhaExprParser:
    """Minimal recursive-descent parser/evaluator for GitHub Actions `${{ ... }}` expressions."""

    def __init__(self, tokens: list[tuple[str, str]], context: dict[str, Any]) -> None:
        self.tokens = tokens
        self.context = context
        self.pos = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _take(self, expected_kind: str | None = None, expected_val: str | None = None) -> tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise AssertionError("Unexpected end of GitHub Actions expression")
        if expected_kind is not None and tok[0] != expected_kind:
            raise AssertionError(f"Expected {expected_kind}, got {tok!r}")
        if expected_val is not None and tok[1] != expected_val:
            raise AssertionError(f"Expected {expected_val!r}, got {tok!r}")
        self.pos += 1
        return tok

    def parse(self) -> Any:
        val = self._parse_or()
        if self._peek() is not None:
            raise AssertionError(f"Unconsumed token in GitHub Actions expression: {self._peek()!r}")
        return val

    def _parse_or(self) -> Any:
        val = self._parse_and()
        while self._peek() == ("OP", "||"):
            self._take("OP", "||")
            rhs = self._parse_and()
            val = val if _gha_truthy(val) else rhs
        return val

    def _parse_and(self) -> Any:
        val = self._parse_eq()
        while self._peek() == ("OP", "&&"):
            self._take("OP", "&&")
            rhs = self._parse_eq()
            val = rhs if _gha_truthy(val) else val
        return val

    def _parse_eq(self) -> Any:
        val = self._parse_primary()
        while self._peek() in {("OP", "=="), ("OP", "!=")}:
            _, op = self._take("OP")
            rhs = self._parse_primary()
            eq = _gha_equal(val, rhs)
            val = eq if op == "==" else not eq
        return val

    def _parse_primary(self) -> Any:
        tok = self._peek()
        if tok is None:
            raise AssertionError("Unexpected end of GitHub Actions expression")
        kind, text = tok
        if kind == "PUNCT" and text == "(":
            self._take("PUNCT", "(")
            inner = self._parse_or()
            self._take("PUNCT", ")")
            return inner
        if kind == "STR":
            self._take("STR")
            return text[1:-1].replace("''", "'")
        if kind == "IDENT":
            self._take("IDENT")
            if self._peek() == ("PUNCT", "("):
                self._take("PUNCT", "(")
                args: list[Any] = []
                if self._peek() != ("PUNCT", ")"):
                    args.append(self._parse_or())
                    while self._peek() == ("PUNCT", ","):
                        self._take("PUNCT", ",")
                        args.append(self._parse_or())
                self._take("PUNCT", ")")
                if text == "format":
                    fmt = str(args[0])
                    return re.sub(r"\{(\d+)\}", lambda m: str(args[int(m.group(1)) + 1]), fmt)
                raise AssertionError(f"Unsupported GitHub Actions function: {text!r}")
            if text == "true":
                return True
            if text == "false":
                return False
            if text == "null":
                return None
            return _gha_lookup(self.context, text)
        raise AssertionError(f"Unexpected token in GitHub Actions expression: {tok!r}")


def _eval_gha_expr(template: str, context: dict[str, Any]) -> Any:
    stripped = template.strip()
    assert stripped.startswith("${{") and stripped.endswith("}}"), f"Expected single expression: {template!r}"
    expr = stripped[3:-2].strip()
    tokens: list[tuple[str, str]] = []
    idx = 0
    while idx < len(expr):
        if expr[idx].isspace():
            idx += 1
            continue
        match = _GHA_TOKEN_RE.match(expr, idx)
        assert match is not None, f"Could not tokenize GitHub Actions expression at {expr[idx:]!r}"
        assert match.lastgroup is not None
        tokens.append((match.lastgroup, match.group(match.lastgroup)))
        idx = match.end()
    return _GhaExprParser(tokens, context).parse()


def _gha_context(
    *,
    event_name: str,
    ref: str,
    sha: str,
    repository: str = rc.CANONICAL_REPOSITORY,
    actor: str = TRUSTED_LOGIN,
    actor_id: str | int = TRUSTED_ID,
    triggering_actor: str = TRUSTED_LOGIN,
    run_id: int = 1000,
    rc_candidate_sha: str = "",
    pr_number: int | None = None,
    pr_title: str = "",
) -> dict[str, Any]:
    event_obj: dict[str, Any] = {}
    if pr_number is not None:
        event_obj["pull_request"] = {"number": pr_number, "title": pr_title}
    return {
        "github": {
            "workflow": "lint",
            "event_name": event_name,
            "ref": ref,
            "sha": sha,
            "repository": repository,
            "actor": actor,
            "actor_id": str(actor_id),
            "triggering_actor": triggering_actor,
            "run_id": str(run_id),
            "event": event_obj,
        },
        "inputs": {"rc_candidate_sha": rc_candidate_sha},
    }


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
        _job("ruff", job_id=2, run_id=run_id, run_attempt=attempt, head_sha=sha,
             started_at="2026-12-06T09:00:50Z", completed_at="2026-12-06T09:01:10Z"),
        _job("master-full-backstop", job_id=3, run_id=run_id, run_attempt=attempt, head_sha=sha,
             started_at="2026-12-06T09:14:50Z", completed_at="2026-12-06T09:15:00Z"),
    ]


class FakeCandidateApi:
    """Offline stateful GitHub REST fixture for RC candidate controller tests."""

    def __init__(
        self,
        *,
        master_head: str = SHA_A,
        runs: list[dict[str, Any]] | None = None,
        attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
        prior_attempts: dict[tuple[int, int], dict[str, Any]] | None = None,
        caller: dict[str, Any] | None = None,
        on_dispatch: Any = None,
        compare_status: str = "ahead",
        compare_merge_base: str | None = None,
        broken_total_count: bool = False,
    ) -> None:
        self.repository = rc.CANONICAL_REPOSITORY
        self.master_head = master_head
        self.runs = list(runs or [])
        self.attempt_jobs = dict(attempt_jobs or {})
        self.prior_attempts = dict(prior_attempts or {})
        self.caller = caller if caller is not None else dict(TRUSTED_ACTOR)
        self.on_dispatch = on_dispatch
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

    def get_optional(self, path: str, *, query: dict[str, Any] | None = None) -> Any | None:
        self.calls.append((path, query))
        if path.startswith("actions/runs/") and "/attempts/" in path and not path.endswith("/jobs"):
            parts = path.split("/")
            return self.prior_attempts.get((int(parts[2]), int(parts[4])))
        return self.get(path, query=query)

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, query))
        if path == "git/ref/heads/master":
            return {"ref": "refs/heads/master", "object": {"type": "commit", "sha": self.master_head}}
        if path.startswith("compare/") and path.endswith("...master"):
            sha = path.removeprefix("compare/").removesuffix("...master")
            base = sha if self.compare_merge_base is None else self.compare_merge_base
            return {"status": self.compare_status, "merge_base_commit": {"sha": base}}
        if path == "actions/workflows/lint.yml/runs":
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
# 1. Concurrency isolation, minimal permissions, and controller trust boundary
# ---------------------------------------------------------------------------

def _assert_lint_concurrency_contract(group_expr: str, cancel_expr: str, run_name_expr: str) -> None:
    push_ctx = _gha_context(event_name="push", ref="refs/heads/master", sha=SHA_A)
    manual_plain_ctx = _gha_context(event_name="workflow_dispatch", ref="refs/heads/master", sha=SHA_A)
    pr_ctx = _gha_context(
        event_name="pull_request", ref="refs/pull/99/merge", sha=SHA_A, pr_number=99, pr_title="fix(ci): sample PR",
    )
    mg_ctx = _gha_context(event_name="merge_group", ref="refs/heads/gh-readonly-queue/master/pr-99", sha=SHA_A)
    cand_a1_ctx = _gha_context(
        event_name="workflow_dispatch", ref=rc.MASTER_REF, sha=SHA_A, rc_candidate_sha=SHA_A, run_id=1001,
    )
    cand_a2_ctx = _gha_context(
        event_name="workflow_dispatch", ref=rc.MASTER_REF, sha=SHA_A, rc_candidate_sha=SHA_A, run_id=1002,
    )
    cand_b_ctx = _gha_context(
        event_name="workflow_dispatch", ref=rc.MASTER_REF, sha=SHA_B, rc_candidate_sha=SHA_B, run_id=1003,
    )
    head_moved_ctx = _gha_context(
        event_name="workflow_dispatch", ref=rc.MASTER_REF, sha=SHA_B, rc_candidate_sha=SHA_A, run_id=1004,
    )
    untrusted_ctx = _gha_context(
        event_name="workflow_dispatch", ref=rc.MASTER_REF, sha=SHA_A, rc_candidate_sha=SHA_A,
        actor="maxvint", actor_id=1715211, triggering_actor="maxvint", run_id=1005,
    )
    non_master_ctx = _gha_context(
        event_name="workflow_dispatch", ref="refs/heads/feature", sha=SHA_A, rc_candidate_sha=SHA_A, run_id=1006,
    )
    fork_ctx = _gha_context(
        event_name="workflow_dispatch", repository="someone/avibe", ref=rc.MASTER_REF,
        sha=SHA_A, rc_candidate_sha=SHA_A, run_id=1007,
    )

    push_group = _eval_gha_expr(group_expr, push_ctx)
    manual_plain = _eval_gha_expr(group_expr, manual_plain_ctx)
    pr_group = _eval_gha_expr(group_expr, pr_ctx)
    mg_group = _eval_gha_expr(group_expr, mg_ctx)
    cand_a_1 = _eval_gha_expr(group_expr, cand_a1_ctx)
    cand_a_2 = _eval_gha_expr(group_expr, cand_a2_ctx)
    cand_b = _eval_gha_expr(group_expr, cand_b_ctx)
    head_moved = _eval_gha_expr(group_expr, head_moved_ctx)
    untrusted = _eval_gha_expr(group_expr, untrusted_ctx)
    non_master = _eval_gha_expr(group_expr, non_master_ctx)
    fork = _eval_gha_expr(group_expr, fork_ctx)

    assert push_group == "lint-push-refs/heads/master"
    assert manual_plain == "lint-push-refs/heads/master"
    assert pr_group == "lint-pull_request-99"
    assert mg_group == "lint-merge_group-refs/heads/gh-readonly-queue/master/pr-99"
    assert cand_a_1 == cand_a_2 == f"lint-rc-candidate-{SHA_A}"
    assert cand_a_1 != push_group
    assert cand_b == f"lint-rc-candidate-{SHA_B}"
    assert cand_b != cand_a_1
    assert head_moved == "lint-rc-candidate-reject-1004"
    assert untrusted == "lint-rc-candidate-reject-1005"
    assert non_master == "lint-rc-candidate-reject-1006"
    assert fork == "lint-rc-candidate-reject-1007"
    assert {head_moved, untrusted, non_master, fork}.isdisjoint({push_group, cand_a_1, cand_b})

    assert _eval_gha_expr(cancel_expr, pr_ctx) is True
    for non_pr_ctx in (push_ctx, manual_plain_ctx, mg_ctx, cand_a1_ctx, head_moved_ctx):
        assert _eval_gha_expr(cancel_expr, non_pr_ctx) is False

    assert _eval_gha_expr(run_name_expr, cand_a1_ctx) == rc.expected_candidate_title(SHA_A)
    assert _eval_gha_expr(run_name_expr, head_moved_ctx) == rc.expected_rejected_title(SHA_B)
    assert _eval_gha_expr(run_name_expr, untrusted_ctx) == rc.expected_rejected_title(SHA_A)
    assert _eval_gha_expr(run_name_expr, push_ctx) == f"lint push {SHA_A}"
    assert _eval_gha_expr(run_name_expr, pr_ctx) == "fix(ci): sample PR"


def test_lint_concurrency_isolates_trusted_rc_candidate_with_no_extra_write_permissions() -> None:
    workflow = _load_lint()
    _assert_lint_concurrency_contract(
        workflow["concurrency"]["group"],
        workflow["concurrency"]["cancel-in-progress"],
        workflow["run-name"],
    )
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["changes"]["permissions"] == {"contents": "read", "actions": "read"}
    assert "dedup-cancel" not in workflow["jobs"]
    assert "claim" not in workflow["jobs"]
    for job_name, job in workflow["jobs"].items():
        perms = job.get("permissions") or {}
        if isinstance(perms, dict):
            assert perms.get("contents") != "write", f"lint.yml/{job_name} must not acquire contents: write"


def test_lint_concurrency_expression_catches_operator_and_grouping_mutations() -> None:
    """Prove the expression test fails when only boolean operators or parentheses are mutated."""
    workflow = _load_lint()
    group_expr = workflow["concurrency"]["group"]
    cancel_expr = workflow["concurrency"]["cancel-in-progress"]
    run_name_expr = workflow["run-name"]

    # Mutation 1: weaken `&&` to `||` on the actor_id guard (untrusted collaborator leaks into candidate group).
    mutated_operator = group_expr.replace(
        f"&& github.actor_id == '{TRUSTED_ID}'",
        f"|| github.actor_id == '{TRUSTED_ID}'",
        1,
    )
    assert mutated_operator != group_expr
    with pytest.raises(AssertionError):
        _assert_lint_concurrency_contract(mutated_operator, cancel_expr, run_name_expr)

    # Mutation 2: break parentheses grouping around the candidate reject fallback.
    mutated_grouping = group_expr.replace("(\n", "", 1).replace("\n      )", "", 1)
    assert mutated_grouping != group_expr
    with pytest.raises(AssertionError):
        _assert_lint_concurrency_contract(mutated_grouping, cancel_expr, run_name_expr)

    # Unmodified lint.yml expression passes cleanly.
    _assert_lint_concurrency_contract(group_expr, cancel_expr, run_name_expr)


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
    }

    # Valid trusted candidate at matching head and checkout proceeds cleanly.
    assert ci_scope.validate_rc_candidate_context(base_env, checkout_head=SHA_A, root=ROOT) == SHA_A

    # Ordinary push / plain manual dispatch passes with zero candidate checks and no interference.
    assert ci_scope.validate_rc_candidate_context(
        {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": rc.MASTER_REF, "GITHUB_SHA": SHA_A},
        checkout_head=SHA_A,
        root=ROOT,
    ) is None

    # Head moved between selection and dispatch -> rejected before any heavy job.
    with pytest.raises(rc.CandidateGateError, match="Master head moved"):
        ci_scope.validate_rc_candidate_context({**base_env, "GITHUB_SHA": SHA_B}, checkout_head=SHA_B, root=ROOT)

    # Checkout HEAD mismatch -> rejected before any heavy job.
    with pytest.raises(rc.CandidateGateError, match="Actual git checkout HEAD"):
        ci_scope.validate_rc_candidate_context(base_env, checkout_head=SHA_B, root=ROOT)

    # Untrusted actor, spoofed actor_id, untrusted triggering_actor, wrong ref/repo, bad SHA -> rejected.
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
            ci_scope.validate_rc_candidate_context({**base_env, **bad_fields}, checkout_head=SHA_A, root=ROOT)


# ---------------------------------------------------------------------------
# 2. Pre-dispatch query-time reuse vs post-query dual start allowed
# ---------------------------------------------------------------------------

def test_visible_green_run_at_query_reuses_and_separates_confirm_latency_and_prior_failures() -> None:
    clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc))
    green_run = _run(
        201, event="push", sha=SHA_A, status="completed", conclusion="success", attempt=2,
        created_at="2026-12-06T09:00:00Z", updated_at="2026-12-06T09:15:00Z",
    )
    earlier_red_run = _run(200, event="push", sha=SHA_A, status="completed", conclusion="failure", attempt=1)
    api = FakeCandidateApi(
        master_head=SHA_B,
        runs=[green_run, earlier_red_run],
        attempt_jobs={
            (201, 2): _green_full_jobs(201, attempt=2, sha=SHA_A),
            (200, 1): [_job("unit-tests", job_id=9, run_id=200, run_attempt=1, head_sha=SHA_A, conclusion="failure")],
        },
        prior_attempts={(201, 1): {"id": 201, "run_attempt": 1, "status": "completed", "conclusion": "failure"}},
    )
    rec = rc.ensure_candidate_full(api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, now_fn=clock.now)
    assert api.dispatches == []
    assert rec.action == "reuse_green" and rec.mode == "reuse" and rec.verdict == "success"
    assert rec.run_id == 201 and rec.run_attempt == 2 and rec.run_event == "push"
    assert rec.selection_utc == "2026-12-06T10:00:00Z"
    assert rec.verdict_utc == "2026-12-06T10:00:01Z"
    assert rec.confirm_latency_seconds == 1.0
    assert rec.selection_to_verdict_seconds is None
    assert rec.historical_run_created_utc == "2026-12-06T09:00:00Z"
    assert rec.first_runner_acquired_utc == "2026-12-06T09:00:30Z"
    assert rec.historical_verdict_utc == "2026-12-06T09:15:00Z"
    assert rec.historical_execution_seconds == 900.0
    assert rec.historical_runner_wall_seconds == 870.0
    # Prior non-green attempt and earlier failed sibling run remain explicitly visible (never erased).
    assert rec.prior_non_green_attempts == ["attempt 1: failure"]
    assert rec.prior_non_green_runs == ["run 200/1 (push): failure"]


def test_visible_started_natural_push_at_query_is_reused_without_dispatch() -> None:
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
    assert rec.action == "reuse_running" and rec.mode == "reuse"
    assert rec.run_id == 301 and rec.run_attempt == 1 and rec.run_event == "push"
    assert rec.first_runner_acquired_utc == "2026-12-06T09:30:05Z"
    assert rec.verdict == "pending"


def test_zero_job_fake_in_progress_push_dispatches_candidate_and_post_query_dual_start_is_allowed() -> None:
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

    # Second selection for the exact same SHA while candidate 402 is visible reuses 402 (no second dispatch).
    second = rc.ensure_candidate_full(
        api, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT, now_fn=clock.now, sleep_fn=lambda _: None,
    )
    assert len(api.dispatches) == 1
    assert second.action == "reuse_candidate_pending" and second.mode == "reuse"
    assert second.run_id == 402 and second.run_attempt == 1

    # Post-query dual start: if the waiting natural push 401 later wakes up while candidate 402 is also
    # starting, BOTH runs are allowed to execute full MASTER_FULL without cancelling or suppressing each other.
    push_plan = ci_scope.make_plan(ci_scope.mode_for_event("push", rc.MASTER_REF))
    cand_plan = ci_scope.make_plan(ci_scope.mode_for_event("workflow_dispatch", rc.MASTER_REF))
    assert set(push_plan["jobs"].values()) == {"run"}
    assert set(cand_plan["jobs"].values()) == {"run"}
    assert ci_scope.validate_rc_candidate_context(
        {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": rc.MASTER_REF, "GITHUB_SHA": SHA_A},
        checkout_head=SHA_A, root=ROOT,
    ) is None
    assert ci_scope.validate_rc_candidate_context(
        {
            "RC_CANDIDATE_SHA": SHA_A, "GITHUB_REPOSITORY": rc.CANONICAL_REPOSITORY,
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": rc.MASTER_REF, "GITHUB_SHA": SHA_A,
            "GITHUB_ACTOR": TRUSTED_LOGIN, "GITHUB_ACTOR_ID": str(TRUSTED_ID), "GITHUB_TRIGGERING_ACTOR": TRUSTED_LOGIN,
        },
        checkout_head=SHA_A, root=ROOT,
    ) == SHA_A


def test_actual_red_run_refuses_redispatch_and_cannot_wash_red_to_green() -> None:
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


# ---------------------------------------------------------------------------
# 3. Head-move, unauthorized caller, lost receipt, API anomalies, and shell
# ---------------------------------------------------------------------------

def test_head_move_before_and_during_dispatch_is_rejected_without_substituting_new_tip() -> None:
    api_before = FakeCandidateApi(master_head=SHA_B, runs=[], attempt_jobs={})
    rec_before = rc.ensure_candidate_full(api_before, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT)
    assert api_before.dispatches == []
    assert rec_before.action == "rejected_head_moved" and rec_before.verdict == "rejected"
    assert rec_before.master_head_sha == SHA_B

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
    assert len(api_recovered.dispatches) == 1
    assert rec.action == "dispatched" and rec.run_id == 701 and "recovered after" in rec.reason

    def _timeout_no_run(_fake: FakeCandidateApi, _wf: str, _ref: str, _inputs: dict[str, str]) -> None:
        raise rc.DispatchUncertainError("Dispatch HTTP 502; receipt uncertain")

    api_missing = FakeCandidateApi(master_head=SHA_A, on_dispatch=_timeout_no_run)
    with pytest.raises(rc.UnverifiedCandidateError, match="Missing dispatch receipt"):
        rc.ensure_candidate_full(
            api_missing, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT,
            receipt_timeout=0.0, sleep_fn=lambda _: None,
        )
    assert len(api_missing.dispatches) == 1


def test_api_missing_page_ambiguous_receipt_and_wait_shell_fail_closed_unverified() -> None:
    api_broken = FakeCandidateApi(master_head=SHA_A, runs=[_run(801, sha=SHA_A)], broken_total_count=True)
    with pytest.raises(rc.UnverifiedCandidateError, match="Could not read"):
        rc.ensure_candidate_full(api_broken, repository=rc.CANONICAL_REPOSITORY, sha=SHA_A, root=ROOT)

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

    # A completed success shell without master-full-backstop fails closed in --wait.
    shell_run = _run(
        804, event="workflow_dispatch", sha=SHA_A, status="completed", conclusion="success", attempt=1,
        display_title=rc.expected_candidate_title(SHA_A), actor=TRUSTED_ACTOR,
    )
    shell_jobs = [_job("changes", job_id=1, run_id=804, run_attempt=1, head_sha=SHA_A)]
    api_shell = FakeCandidateApi(master_head=SHA_A, runs=[shell_run], attempt_jobs={(804, 1): shell_jobs})
    clock = FakeClock()
    with pytest.raises(rc.UnverifiedCandidateError, match="skipped-matrix shell"):
        rc._wait_for_verdict(
            api_shell,
            repository=rc.CANONICAL_REPOSITORY,
            sha=SHA_A,
            selection_dt=clock.now(),
            action="dispatched",
            mode="dispatch",
            initial_run=rc.classify_run(shell_run, shell_jobs, sha=SHA_A, controllers=CONTROLLERS),
            controllers=CONTROLLERS,
            poll_interval=0.0,
            wait_timeout=1.0,
            now_fn=clock.now,
            sleep_fn=lambda _: None,
        )


# ---------------------------------------------------------------------------
# 4. Both consumers (ci_release_backstop + testflight_source_gate):
#    accept genuine push & candidate runs; reject wrong SHA, attempt, path, shells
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
        "wrong-workflow-path",
        {"event": "workflow_dispatch", "sha": SHA_A, "path": ".github/workflows/other.yml", "display_title": rc.expected_candidate_title(SHA_A)},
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
        "wrong-job-head-sha",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [_job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_B)],
    ),
    (
        "wrong-job-attempt",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A), "attempt": 2},
        [_job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A)],
    ),
    (
        "wrong-job-run-id",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [_job("master-full-backstop", job_id=1, run_id=9999, run_attempt=1, head_sha=SHA_A)],
    ),
    (
        "missing-job-run-id",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [{k: v for k, v in _job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A).items() if k != "run_id"}],
    ),
    (
        "missing-job-run-attempt",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [{k: v for k, v in _job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A).items() if k != "run_attempt"}],
    ),
    (
        "missing-job-head-sha",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [{k: v for k, v in _job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A).items() if k != "head_sha"}],
    ),
    (
        "none-job-head-sha",
        {"event": "workflow_dispatch", "sha": SHA_A, "display_title": rc.expected_candidate_title(SHA_A)},
        [{**_job("master-full-backstop", job_id=1, run_id=1300, run_attempt=1, head_sha=SHA_A), "head_sha": None}],
    ),
])
def test_both_consumers_reject_wrong_identity_and_shell_runs(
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


def test_both_consumers_accept_real_github_job_payload_shape_without_requiring_absent_fields() -> None:
    """Real GitHub Actions job objects include run_id/run_attempt/head_sha (never event/path)."""
    real_shape_job = {
        "id": 146024015106,
        "run_id": 47628431808,
        "run_attempt": 1,
        "head_branch": "master",
        "head_sha": SHA_A,
        "name": "master-full-backstop",
        "status": "completed",
        "conclusion": "success",
        "workflow_name": "lint",
        "started_at": "2026-12-06T08:51:20Z",
        "completed_at": "2026-12-06T08:51:40Z",
        "steps": [],
    }
    run = _run(
        47628431808, event="workflow_dispatch", sha=SHA_A, status="completed", conclusion="success",
        attempt=1, display_title=rc.expected_candidate_title(SHA_A),
    )
    api = ConsumerApi(lint_runs=[run], lint_jobs={(47628431808, 1): [real_shape_job]})

    rb = backstop.prove_backstop_sha(api, source_sha=SHA_A)
    assert rb.run_id == 47628431808 and rb.run_attempt == 1 and rb.source_sha == SHA_A

    tf = tf_gate.prove_source(api, source_sha=SHA_A)
    assert tf.run_id == 47628431808 and tf.run_attempt == 1 and tf.source_sha == SHA_A


def test_ci_scope_subprocess_rejects_head_move_with_zero_outputs_and_cli_writes_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    json_out = tmp_path / "telemetry.json"
    fake_broken = FakeCandidateApi(master_head=SHA_A, runs=[_run(1400, sha=SHA_A)], broken_total_count=True)
    monkeypatch.setattr(rc, "DispatchGitHubApi", lambda repo, token: fake_broken)
    code = rc.main(["--repository", rc.CANONICAL_REPOSITORY, "--sha", SHA_A, "--token", "tok", "--json-out", str(json_out)])
    assert code == 2
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["sha"] == SHA_A and data["verdict"] == "unverified" and data["action"] == "unverified"
    assert data["selection_utc"] and data["verdict_utc"]
