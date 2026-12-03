"""Offline priority-yield, window-dedup, self-preemption, and workflow tests for ios-nightly."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_ios_nightly_guard as guard
from scripts import ci_release_backstop as backstop

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 3, 20, 15, tzinfo=timezone.utc)


def _run(
    run_id: int,
    *,
    path: str,
    event: str = "push",
    status: str = "in_progress",
    conclusion: str | None = None,
    head_branch: str = "master",
    created_at: str = "2026-12-03T18:15:00Z",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "path": path,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "head_branch": head_branch,
        "created_at": created_at,
    }


def _job(name: str, *, status: str = "completed", conclusion: str | None = "success", job_id: int = 1) -> dict[str, Any]:
    return {"id": job_id, "name": name, "status": status, "conclusion": conclusion}


class FakeApi:
    def __init__(
        self,
        *,
        active: dict[str, list[dict[str, Any]]] | None = None,
        nightly_runs: list[dict[str, Any]] | None = None,
        jobs: dict[int, list[dict[str, Any]]] | None = None,
        attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
        run_details: dict[int, dict[str, Any]] | None = None,
        fail_on: str | None = None,
        bad_total_count: bool = False,
    ) -> None:
        self.repository = "avibe-bot/avibe"
        self.token = "tok"
        self.api_root = "https://api.github.com"
        self.active = active or {}
        self.nightly_runs = nightly_runs or []
        self.jobs = jobs or {}
        self.attempt_jobs = attempt_jobs or {}
        self.run_details = run_details or {}
        self.fail_on = fail_on
        self.bad_total_count = bad_total_count
        self.cancelled: list[int] = []

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        if self.fail_on and self.fail_on in path:
            raise backstop.ReleaseBackstopError(f"API error on {path}")
        if path == "actions/runs":
            assert query is not None
            rows = self.active.get(str(query["status"]), []) if query["page"] == 1 else []
            payload: dict[str, Any] = {"workflow_runs": rows}
            if self.bad_total_count:
                payload["total_count"] = len(rows) + 5
            return payload
        if path == "actions/workflows/ios-nightly.yml/runs":
            assert query is not None and query["branch"] == "master"
            return {"workflow_runs": self.nightly_runs if query["page"] == 1 else []}
        if "/attempts/" in path and path.endswith("/jobs"):
            parts = path.split("/")
            key = (int(parts[2]), int(parts[4]))
            return {"jobs": self.attempt_jobs.get(key, []) if (query or {}).get("page", 1) == 1 else []}
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            run_id = int(path.split("/")[2])
            return {"jobs": self.jobs.get(run_id, []) if (query or {}).get("page", 1) == 1 else []}
        if path.startswith("actions/runs/"):
            run_id = int(path.split("/")[2])
            return self.run_details[run_id]
        raise AssertionError(f"unexpected path: {path}")

    def opener(self, request, timeout=30):
        assert request.get_method() == "POST"
        assert request.full_url.endswith("/cancel")
        run_id = int(request.full_url.split("/actions/runs/")[1].split("/")[0])
        self.cancelled.append(run_id)

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return b""

        return _Resp()


def test_idle_check_proceeds_and_ignores_own_nightly_run():
    api = FakeApi(
        active={
            "in_progress": [
                _run(999, path=guard.NIGHTLY_WORKFLOW_PATH, event="schedule", status="in_progress"),
            ]
        }
    )
    status, proceed, message = guard.run_check(
        api, stage="build", event_name="schedule", current_run_id=999, window_hours=12, now_fn=lambda: NOW,
    )
    assert (status, proceed) == ("idle", True)
    assert "2026-12-03T20:15:00+00:00" in message


@pytest.mark.parametrize("workflow_path,event,branch", [
    (".github/workflows/lint.yml", "push", "master"),
    (".github/workflows/lint.yml", "workflow_dispatch", "master"),
    (".github/workflows/release_ai.yml", "push", "gh-v3.2.11rc7"),
    (".github/workflows/desktop-release.yml", "workflow_dispatch", "master"),
    (".github/workflows/publish.yml", "push", "v3.2.11"),
    (".github/workflows/release-mirror.yml", "workflow_run", "master"),
    (".github/workflows/ios-testflight.yml", "workflow_dispatch", "master"),
])
def test_priority_workflows_yield_with_zero_mac_allocation(workflow_path, event, branch):
    api = FakeApi(active={"queued": [_run(501, path=workflow_path, event=event, status="queued", head_branch=branch)]})
    status, proceed, message = guard.run_check(
        api, stage="build", event_name="schedule", current_run_id=999, window_hours=12, now_fn=lambda: NOW,
    )
    assert (status, proceed) == ("yielded", False)
    assert "run=501" in message and workflow_path in message


@pytest.mark.parametrize("jobs,expected_proceed", [
    ([], False),  # unexpanded PR run
    ([_job("changes", status="in_progress", conclusion=None, job_id=10)], False),  # classifier pending
    ([_job("changes", job_id=10), _job("ios-shell / gate-shard (0)", status="queued", conclusion=None, job_id=11)], False),
    ([_job("changes", job_id=10), _job("ios-shell / pr-native", status="in_progress", conclusion=None, job_id=12)], False),
    ([_job("changes", job_id=10), _job("sensitive-proof", status="queued", conclusion=None, job_id=13)], False),
    ([_job("changes", job_id=10), _job("ios-shell", status="completed", conclusion="skipped", job_id=14),
      _job("fast-gate", status="in_progress", conclusion=None, job_id=15)], True),
    ([_job("changes", job_id=10), _job("fast-gate", status="in_progress", conclusion=None, job_id=16)], True),
], ids=[
    "unexpanded", "changes-pending", "ios-shard-queued", "ios-pr-native-running",
    "sensitive-pending-pre-expand", "ios-skipped-linux-pr", "ordinary-linux-pr",
])
def test_pr_lint_yields_only_for_pending_or_active_ios_gating_work(jobs, expected_proceed):
    api = FakeApi(
        active={"in_progress": [_run(700, path=guard.LINT_WORKFLOW_PATH, event="pull_request", head_branch="feat/x")]},
        jobs={700: jobs},
    )
    status, proceed, _ = guard.run_check(
        api, stage="shards", event_name="schedule", current_run_id=999, window_hours=12, now_fn=lambda: NOW,
    )
    assert proceed is expected_proceed
    assert status == ("idle" if expected_proceed else "yielded")


@pytest.mark.parametrize("api_kwargs", [
    {"fail_on": "actions/runs"},
    {"bad_total_count": True},
], ids=["api-error", "incomplete-pagination"])
def test_unknown_or_incomplete_api_state_never_counts_as_idle(api_kwargs):
    api = FakeApi(**api_kwargs)
    status, proceed, message = guard.run_check(
        api, stage="build", event_name="schedule", current_run_id=999, window_hours=12, now_fn=lambda: NOW,
    )
    assert (status, proceed) == ("unknown", False)
    assert "refusing to allocate Mac runners" in message


@pytest.mark.parametrize("run_conclusion,prior_verdict,event_name,expected_status,expected_proceed", [
    ("success", "success", "schedule", "already_completed", False),
    ("failure", "failure", "schedule", "already_completed", False),  # real test red stands and does not burn a duplicate slot
    ("success", "skipped", "schedule", "idle", True),  # prior slot yielded -> retry now
    ("cancelled", "cancelled", "schedule", "idle", True),  # prior slot preempted -> retry now
    ("cancelled", "failure", "schedule", "idle", True),  # cancelled run with failing verdict still never consumes window
    ("success", "success", "workflow_dispatch", "idle", True),  # manual dispatch still runs when idle
])
def test_nightly_window_runs_at_most_one_completed_full_without_blocking_after_yield(
    run_conclusion, prior_verdict, event_name, expected_status, expected_proceed,
):
    api = FakeApi(
        nightly_runs=[
            _run(800, path=guard.NIGHTLY_WORKFLOW_PATH, event="schedule", status="completed",
                 conclusion=run_conclusion, created_at="2026-12-03T18:15:00Z"),
        ],
        jobs={800: [_job("nightly-verdict", status="completed", conclusion=prior_verdict)]},
    )
    status, proceed, _ = guard.run_check(
        api, stage="build", event_name=event_name, current_run_id=999, window_hours=12, now_fn=lambda: NOW,
    )
    assert (status, proceed) == (expected_status, expected_proceed)


def test_watcher_preempts_only_verified_own_nightly_run_when_blocker_arrives():
    polls = 0
    api = FakeApi(
        attempt_jobs={(999, 1): [_job("nightly-build", status="in_progress", conclusion=None)]},
        run_details={999: _run(999, path=guard.NIGHTLY_WORKFLOW_PATH, event="schedule", head_branch="master")},
    )

    def advance(_interval):
        nonlocal polls
        polls += 1
        api.active = {"queued": [_run(555, path=".github/workflows/release_ai.yml", event="push", status="queued")]}

    outcome = guard.run_watch(api, run_id=999, run_attempt=1, interval=1, max_polls=5, sleep_fn=advance, now_fn=lambda: NOW)
    assert outcome == "preempted"
    assert polls == 1
    assert api.cancelled == [999]


def test_watcher_stops_cleanly_when_mac_phases_finish_or_guard_skips_shards():
    all_done = FakeApi(
        attempt_jobs={(999, 1): [_job(f"nightly-shard ({i})", status="completed") for i in range(4)]}
    )
    assert guard.run_watch(all_done, run_id=999, run_attempt=1, interval=0, max_polls=3, now_fn=lambda: NOW) == "completed"
    assert all_done.cancelled == []

    yielded_shards = FakeApi(
        attempt_jobs={(999, 1): [
            _job("nightly-build", status="completed"),
            _job("guard-shards", status="completed"),
            _job("nightly-shard", status="completed", conclusion="skipped"),
        ]}
    )
    assert guard.run_watch(yielded_shards, run_id=999, run_attempt=1, interval=0, max_polls=3, now_fn=lambda: NOW) == "completed"
    assert yielded_shards.cancelled == []


def test_cancel_own_nightly_refuses_non_nightly_or_non_master_runs():
    api = FakeApi(
        run_details={
            100: _run(100, path=".github/workflows/release_ai.yml", head_branch="master"),
            101: _run(101, path=guard.NIGHTLY_WORKFLOW_PATH, head_branch="feat/other"),
        }
    )
    for bad_id in (100, 101):
        with pytest.raises(backstop.ReleaseBackstopError, match="Refusing to cancel"):
            guard.cancel_own_nightly_run(api, run_id=bad_id)
    assert api.cancelled == []


def test_watcher_preempts_own_nightly_when_monitoring_deadline_expires():
    clock = [0.0]
    api = FakeApi(
        attempt_jobs={(999, 1): [_job("nightly-shard (0)", status="in_progress", conclusion=None)]},
        run_details={999: _run(999, path=guard.NIGHTLY_WORKFLOW_PATH, event="schedule", head_branch="master")},
    )

    def advance(seconds):
        clock[0] += seconds

    outcome = guard.run_watch(
        api,
        run_id=999,
        run_attempt=1,
        interval=60,
        max_seconds=120,
        max_polls=5,
        sleep_fn=advance,
        monotonic_fn=lambda: clock[0],
        now_fn=lambda: NOW,
    )
    assert outcome == "preempted_deadline"
    assert api.cancelled == [999]


def test_ios_nightly_workflow_isolates_concurrency_permissions_and_yield_gating():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ios-nightly.yml").read_text(encoding="utf-8"))
    triggers = workflow.get(True) or workflow.get("on")
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert "pull_request" not in triggers
    assert workflow["concurrency"] == {"group": "ios-nightly-master", "cancel-in-progress": False}
    assert workflow["env"]["IOS_TEST_SCOPE"] == "nightly"

    jobs = workflow["jobs"]
    assert set(jobs) == {"guard-build", "nightly-watcher", "nightly-build", "guard-shards", "nightly-shard", "nightly-verdict"}
    # Only the Linux watcher holds actions:write; Mac jobs and verdict never receive it.
    for name, job in jobs.items():
        perms = job.get("permissions", {})
        if name == "nightly-watcher":
            assert perms == {"actions": "write", "contents": "read"}
            assert job["runs-on"] == "ubuntu-latest"
        else:
            assert perms.get("actions") != "write", name
    assert jobs["nightly-build"]["needs"] == "guard-build"
    assert "needs.guard-build.outputs.proceed == 'true'" in jobs["nightly-build"]["if"]
    assert jobs["guard-shards"]["needs"] == ["guard-build", "nightly-build"]
    assert jobs["nightly-shard"]["needs"] == ["nightly-build", "guard-shards"]
    assert jobs["nightly-shard"]["strategy"]["matrix"]["shard"] == [0, 1, 2, 3]
    assert "needs.guard-shards.outputs.proceed == 'true'" in jobs["nightly-shard"]["if"]
    assert "needs.guard-build.outputs.proceed == 'true'" in jobs["nightly-verdict"]["if"]
    assert "needs.guard-shards.outputs.proceed == 'true'" in jobs["nightly-verdict"]["if"]
    assert "!cancelled()" in jobs["nightly-verdict"]["if"]
    assert "needs.nightly-build.result != 'cancelled'" in jobs["nightly-verdict"]["if"]
    assert "needs.nightly-shard.result != 'cancelled'" in jobs["nightly-verdict"]["if"]
    assert jobs["nightly-verdict"]["runs-on"] == "ubuntu-latest"
    watcher_timeout = jobs["nightly-watcher"]["timeout-minutes"]
    mac_budget = (
        jobs["nightly-build"]["timeout-minutes"]
        + jobs["guard-shards"]["timeout-minutes"]
        + jobs["nightly-shard"]["timeout-minutes"]
    )
    assert watcher_timeout > mac_budget
    watch_step, = [s for s in jobs["nightly-watcher"]["steps"] if "ci_ios_nightly_guard.py watch" in s.get("run", "")]
    assert "--max-seconds 10200" in watch_step["run"]
    assert 10200 < watcher_timeout * 60
