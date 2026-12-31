"""End-to-end contracts for stateless PR polling (wait_pr.py + ManagedWatchService).

Proves:
1. Pre-existing Watches created before the upgrade (legacy command, pre-update
   state file, no HTTP cache file) automatically transition to stateless polling
   on restart without being recreated.
2. Between polls, both the watch_worker supervisor and the wait_pr.py process
   exit cleanly while the Watch stays healthy/waiting (`process_alive=True`,
   `_active_pids` empty, no `watch_waiter_missing` anomaly).
3. Cross-cycle ETag revalidation preserves 304 Not Modified (`0` downloads on
   quiet polls) while delivering every event exactly once across restarts and
   replaying staged undelivered reports without loss.
4. Terminal PR merge/close retirement (`exit 65` + `avibe-watch: done`) cleans
   up the sibling `.http-cache.json.gz`.
5. Standalone runs, finite `--timeout`, `--catch-up`, explicit `--since-*`, and
   `--seed-state` keep existing behavior; `--new-prs` supports stateless polling.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import sys
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.scheduled_tasks import TaskExecutionStore
from core.services.harness_status import build_harness_status
from core.watch_protocol import DONE_EXIT_CODE, POLL_WAIT_ENV, POLL_WAIT_PREFIX
from core.watches import ManagedWatchService, ManagedWatchStore, WatchRuntimeStateStore
import core.watches as watches_module
from storage.background import SQLiteBackgroundTaskStore

REPO_ROOT = Path(__file__).resolve().parent.parent
WAIT_PR_SCRIPT = REPO_ROOT / "skills" / "background-watch-hook" / "scripts" / "wait_pr.py"


def _load_wait_pr():
    spec = importlib.util.spec_from_file_location("wait_pr_stateless_test", WAIT_PR_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    with patch("sys.dont_write_bytecode", True):
        spec.loader.exec_module(module)
    return module


class _FakeHTTPResponse:
    def __init__(self, payload, *, etag: str | None = None) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = {"ETag": etag} if etag else {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc_info) -> bool:
        return False


class _FakeGitHubPRServer:
    """In-memory GitHub REST+GraphQL server with real ETag/304 behavior."""

    def __init__(self) -> None:
        self.version = 1
        self.pr_state = "open"
        self.merged_at: str | None = None
        self.head_sha = "a" * 40
        self.issue_comments: list[dict] = []
        self.pull_requests: list[dict] = [
            {
                "id": 100,
                "number": 10,
                "state": "open",
                "title": "Existing PR",
                "user": {"login": "alice"},
                "html_url": "https://github.com/avibe-bot/avibe/pull/10",
                "created_at": "2026-12-24T00:00:00Z",
            }
        ]
        self.rest_200 = 0
        self.rest_304 = 0
        self.graphql_calls = 0
        self.quota_headers: dict[str, str] = {}

    def bump_comment(self, comment_id: int, body: str) -> None:
        self.issue_comments.append(
            {
                "id": comment_id,
                "body": body,
                "user": {"login": "reviewer"},
                "html_url": f"https://github.com/avibe-bot/avibe/pull/77#issuecomment-{comment_id}",
                "created_at": "2026-12-25T01:00:00Z",
                "updated_at": "2026-12-25T01:00:00Z",
            }
        )
        self.version += 1

    def merge_pr(self) -> None:
        self.pr_state = "closed"
        self.merged_at = "2026-12-25T02:00:00Z"
        self.version += 1

    def add_repo_pr(self, pr_id: int, number: int, title: str) -> None:
        self.pull_requests.insert(
            0,
            {
                "id": pr_id,
                "number": number,
                "state": "open",
                "title": title,
                "user": {"login": "bob"},
                "html_url": f"https://github.com/avibe-bot/avibe/pull/{number}",
                "created_at": "2026-12-25T01:30:00Z",
            },
        )
        self.version += 1

    def urlopen(self, request, timeout=None):
        url = request.full_url
        if url == "https://api.github.com/graphql":
            self.graphql_calls += 1
            body = json.loads(request.data)
            assert all(field in body["query"] for field in ("headRefOid", "reviewThreads", "timelineItems"))
            assert body["variables"]["threads"] and body["variables"]["events"]
            return _FakeHTTPResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "headRefOid": self.head_sha,
                                "reviewThreads": {
                                    "nodes": [],
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                },
                                "timelineItems": {
                                    "nodes": [],
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                },
                            }
                        }
                    }
                }
            )
        if url == "https://api.github.com/user":
            self.rest_200 += 1
            return _FakeHTTPResponse({"login": "me"})

        if "/actions/workflows" in url:
            payload = {"workflows": [{"id": 101, "name": "lint", "state": "active"}]}
            tag = 'W/"workflows-v1"'
        elif "/actions/runs" in url:
            payload = {"workflow_runs": []}
            tag = f'W/"runs-{self.head_sha}"'
        elif "/pulls/77/reviews" in url:
            payload, tag = [], f'W/"reviews-v1"'
        elif "/pulls/77/comments" in url:
            payload, tag = [], f'W/"rcomments-v1"'
        elif "/issues/77/comments" in url:
            payload, tag = list(self.issue_comments), f'W/"icomments-{len(self.issue_comments)}"'
        elif "/issues/77/reactions" in url:
            payload, tag = [], f'W/"reactions-v1"'
        elif "/pulls/77" in url:
            payload = {
                "number": 77,
                "state": self.pr_state,
                "draft": False,
                "merged_at": self.merged_at,
                "head": {"sha": self.head_sha},
                "html_url": "https://github.com/avibe-bot/avibe/pull/77",
            }
            tag = f'W/"pr-{self.pr_state}-{self.merged_at}-{self.head_sha}"'
        elif "/pulls?state=all" in url:
            payload, tag = list(self.pull_requests), f'W/"repo-prs-{len(self.pull_requests)}"'
        else:
            raise AssertionError(f"Unexpected URL: {url}")

        if request.get_header("If-none-match") == tag:
            self.rest_304 += 1
            raise urllib.error.HTTPError(url, 304, "Not Modified", hdrs=self.quota_headers, fp=None)
        self.rest_200 += 1
        response = _FakeHTTPResponse(payload, etag=tag)
        response.headers.update(self.quota_headers)
        return response


def _run_wait_pr(module, server: _FakeGitHubPRServer, argv: list[str], env: dict[str, str]):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        patch.dict(os.environ, env, clear=False),
        patch.object(sys, "argv", ["wait_pr.py", *argv]),
        patch.object(module.urllib.request, "urlopen", side_effect=server.urlopen),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = module.run_cli()
    return code, stdout.getvalue(), stderr.getvalue()


def test_old_watch_lifecycle_stateless_poll_304_replay_and_retire(tmp_path: Path) -> None:
    """An existing seeded PR state file transitions seamlessly to stateless polling."""
    module = _load_wait_pr()
    server = _FakeGitHubPRServer()
    state_file = tmp_path / "pr-77.json"
    cache_file = Path(f"{state_file}.http-cache.json.gz")
    common_args = [
        "--repo", "avibe-bot/avibe",
        "--pr", "77",
        "--workflow", "lint",
        "--coalesce-success",
        "--actionable-only",
        "--state-file", str(state_file),
        "--interval", "90",
        "--timeout", "0",
    ]

    # Pre-upgrade seed: manual run without AVIBE_WATCH_POLL_WAIT; no http cache yet.
    seed_env = {
        "GH_TOKEN": "test-token",
        "AVIBE_WATCH_ID": "",
        "AVIBE_WATCH_LAST_DELIVERY": "",
        "AVIBE_WATCH_DONE_EXIT_CODE": "",
        POLL_WAIT_ENV: "",
    }
    code, out, err = _run_wait_pr(module, server, [*common_args, "--seed-state"], seed_env)
    assert code == 0, err
    assert out == ""
    assert state_file.exists()
    assert not cache_file.exists()

    # Upgraded supervisor starts the pre-existing watch without recreating it.
    managed_env = {
        "GH_TOKEN": "test-token",
        "AVIBE_WATCH_ID": "wlegacy12345",
        "AVIBE_WATCH_LAST_DELIVERY": "",
        "AVIBE_WATCH_DONE_EXIT_CODE": str(DONE_EXIT_CODE),
        POLL_WAIT_ENV: "1",
    }

    # Cycle 1: quiet poll -> writes .http-cache.json.gz and exits 75 with poll-wait 90.000.
    # One GraphQL read, four REST collections, workflows, runs and a final PR read.
    server.rest_200 = server.rest_304 = server.graphql_calls = 0
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 75, err
    assert out == ""
    assert f"{POLL_WAIT_PREFIX}90.000" in err.splitlines()
    assert cache_file.exists()
    assert (server.rest_200, server.rest_304, server.graphql_calls) == (7, 0, 1)

    # Cycle 2: quiet poll -> loads .http-cache.json.gz and revalidates all 7 REST requests as 304.
    server.rest_200 = server.rest_304 = server.graphql_calls = 0
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 75, err
    assert out == ""
    assert f"{POLL_WAIT_PREFIX}90.000" in err.splitlines()
    assert (server.rest_200, server.rest_304, server.graphql_calls) == (0, 7, 1)
    assert "7 revalidated as 304" in err

    # Cycle 3: new comment arrives -> reports once, stages cursors, exits 0.
    server.bump_comment(501, "Please add a test")
    server.rest_200 = server.rest_304 = server.graphql_calls = 0
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 0, err
    assert "Please add a test" in out
    assert (server.rest_200, server.rest_304, server.graphql_calls) == (1, 6, 1)

    # Simulated crash/restart BEFORE supervisor acknowledged delivery (same LAST_DELIVERY=""):
    # replays exact staged report without hitting GitHub at all.
    server.rest_200 = server.rest_304 = server.graphql_calls = 0
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 0, err
    assert "Please add a test" in out
    assert (server.rest_200, server.rest_304, server.graphql_calls) == (0, 0, 0)

    # Delivery acknowledged (AVIBE_WATCH_LAST_DELIVERY="1"): promotes staged cursors,
    # revalidates with 304, does NOT double-report, returns poll-wait 90.000.
    acked_env = {**managed_env, "AVIBE_WATCH_LAST_DELIVERY": "1"}
    server.rest_200 = server.rest_304 = server.graphql_calls = 0
    code, out, err = _run_wait_pr(module, server, common_args, acked_env)
    assert code == 75, err
    assert out == ""
    assert f"{POLL_WAIT_PREFIX}90.000" in err.splitlines()
    assert (server.rest_200, server.rest_304, server.graphql_calls) == (0, 7, 1)

    # PR merges: reports once, retires with exit 65 + done marker, and deletes cache file.
    server.merge_pr()
    code, out, err = _run_wait_pr(module, server, common_args, acked_env)
    assert code == DONE_EXIT_CODE, err
    assert "pr_status #77 open -> merged" in out
    assert "avibe-watch: done" in err.splitlines()
    assert not cache_file.exists()


@pytest.mark.parametrize(("remaining", "interval", "delay"), [
    ("1250", 60, 120), ("1251", 60, 60), ("200", 180, 180), ("?", 60, 60), ("0", 60, 903),
])
def test_quiet_watch_yields_core_budget_on_download_and_revalidation(tmp_path, remaining, interval, delay):
    module = _load_wait_pr()
    server = _FakeGitHubPRServer()
    args = ["--repo", "avibe-bot/avibe", "--pr", "77", "--timeout", "0", "--interval", str(interval),
            "--state-file", str(tmp_path / "quota.json")]
    env = {"GH_TOKEN": "test-token", "AVIBE_WATCH_ID": "", POLL_WAIT_ENV: ""}
    assert _run_wait_pr(module, server, [*args, "--seed-state"], env)[0] == 0
    env.update({"AVIBE_WATCH_ID": "wquota123456", POLL_WAIT_ENV: "1", "AVIBE_WATCH_LAST_DELIVERY": ""})
    server.quota_headers = {
        "X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": remaining,
        "X-RateLimit-Reset": str(int(module.time.time()) + 900),
    }
    for _ in range(2):
        with patch.object(module.time, "time", return_value=int(server.quota_headers["X-RateLimit-Reset"]) - 900), \
                patch("random.uniform", return_value=3):
            code, out, err = _run_wait_pr(module, server, args, env)
        assert (code, out) == (75, ""), err
        assert f"{POLL_WAIT_PREFIX}{delay:.3f}" in err.splitlines()
    assert server.rest_304 == 5
    server.quota_headers["X-RateLimit-Reset"] = "1"
    assert f"{POLL_WAIT_PREFIX}{interval:.3f}" in _run_wait_pr(module, server, args, env)[2].splitlines()
    server.quota_headers["X-RateLimit-Reset"] = str(int(module.time.time()) + 900)
    server.bump_comment(891, "Report this now")
    code, out, err = _run_wait_pr(module, server, args, env)
    assert code == 0 and "Report this now" in out and POLL_WAIT_PREFIX not in err


def test_new_prs_stateless_poll_revalidates_and_reports(tmp_path: Path) -> None:
    module = _load_wait_pr()
    server = _FakeGitHubPRServer()
    state_file = tmp_path / "repo-prs.json"
    cache_file = Path(f"{state_file}.http-cache.json.gz")
    common_args = [
        "--repo", "avibe-bot/avibe",
        "--new-prs",
        "--state-file", str(state_file),
        "--interval", "120",
        "--timeout", "0",
    ]
    seed_env = {"GH_TOKEN": "test-token", "AVIBE_WATCH_ID": "", POLL_WAIT_ENV: ""}
    code, _, err = _run_wait_pr(module, server, [*common_args, "--seed-state"], seed_env)
    assert code == 0, err

    managed_env = {
        "GH_TOKEN": "test-token",
        "AVIBE_WATCH_ID": "wrepo1234567",
        "AVIBE_WATCH_LAST_DELIVERY": "",
        POLL_WAIT_ENV: "1",
    }
    server.rest_200 = server.rest_304 = 0
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 75 and out == ""
    assert f"{POLL_WAIT_PREFIX}120.000" in err.splitlines()
    assert cache_file.exists()
    assert (server.rest_200, server.rest_304) == (1, 0)

    server.rest_200 = server.rest_304 = 0
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 75 and out == ""
    assert (server.rest_200, server.rest_304) == (0, 1)

    server.add_repo_pr(101, 11, "New feature")
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 0 and "pull_request #11" in out


def test_stateless_poll_stays_off_for_standalone_or_finite_timeout(tmp_path: Path) -> None:
    module = _load_wait_pr()
    server = _FakeGitHubPRServer()
    state_file = tmp_path / "pr-77-finite.json"
    seed_env = {"GH_TOKEN": "test-token", "AVIBE_WATCH_ID": "", POLL_WAIT_ENV: ""}
    code, _, err = _run_wait_pr(
        module,
        server,
        ["--repo", "avibe-bot/avibe", "--pr", "77", "--state-file", str(state_file), "--seed-state"],
        seed_env,
    )
    assert code == 0, err

    # With finite --timeout > 0, wait_pr.py must keep its in-process timeout contract (exit 124),
    # never returning poll-wait 75 early.
    managed_env = {
        "GH_TOKEN": "test-token",
        "AVIBE_WATCH_ID": "wfinite12345",
        "AVIBE_WATCH_LAST_DELIVERY": "",
        POLL_WAIT_ENV: "1",
    }
    clock = [0.0]
    sleeps = 0

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        assert sleeps <= 5, "unexpected infinite polling loop"
        clock[0] += max(seconds, 10.0)

    with (
        patch.object(module.time, "monotonic", side_effect=fake_monotonic),
        patch.object(module.time, "sleep", side_effect=fake_sleep),
    ):
        code, out, err = _run_wait_pr(
            module,
            server,
            [
                "--repo", "avibe-bot/avibe",
                "--pr", "77",
                "--state-file", str(state_file),
                "--interval", "30",
                "--timeout", "10",
            ],
            managed_env,
        )
    assert code == 124, err
    assert out == ""
    assert POLL_WAIT_PREFIX not in err


def test_stateless_poll_excludes_pinned_sha_so_push_still_reports_pr_head(tmp_path: Path) -> None:
    """Pinned --sha watches must stay resident so a push delivers pr_head instead of startup exit 2."""
    module = _load_wait_pr()
    server = _FakeGitHubPRServer()
    state_file = tmp_path / "pr-77-pinned-sha.json"
    pinned_sha = server.head_sha
    seed_env = {"GH_TOKEN": "test-token", "AVIBE_WATCH_ID": "", POLL_WAIT_ENV: ""}
    common_args = [
        "--repo", "avibe-bot/avibe",
        "--pr", "77",
        "--sha", pinned_sha,
        "--workflow", "lint",
        "--state-file", str(state_file),
        "--interval", "30",
        "--timeout", "0",
    ]
    code, _, err = _run_wait_pr(module, server, [*common_args, "--seed-state"], seed_env)
    assert code == 0, err

    managed_env = {
        "GH_TOKEN": "test-token",
        "AVIBE_WATCH_ID": "wpinned12345",
        "AVIBE_WATCH_LAST_DELIVERY": "",
        POLL_WAIT_ENV: "1",
    }

    sleeps = 0

    def push_during_sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        assert sleeps <= 3, "unexpected infinite polling loop"
        server.head_sha = "b" * 40

    with patch.object(module.time, "sleep", side_effect=push_during_sleep):
        code, out, err = _run_wait_pr(module, server, common_args, managed_env)

    assert code == 0, err
    assert f"pr_head #77 {pinned_sha[:12]} -> {'b' * 12}" in out
    assert POLL_WAIT_PREFIX not in err


@pytest.mark.asyncio
async def test_preexisting_watch_row_runs_stateless_under_real_supervisor_with_zero_idle_pids(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Real ManagedWatchService + watch_worker subprocess upgrade proof.

    Simulates an existing SQLite Watch row created before the upgrade (unchanged
    command, no special metadata), verifies it receives AVIBE_WATCH_POLL_WAIT=1,
    releases all child worker/waiter processes while sleeping between polls,
    stays healthy (`process_alive=True`, zero `watch_waiter_missing` anomalies),
    and delivers cleanly when an event appears on a subsequent cycle.
    """
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(watches_module, "POLL_WAIT_MIN_SECONDS", 0.05)

    marker_file = tmp_path / "cycles.jsonl"
    event_trigger = tmp_path / "emit_event"
    waiter_script = tmp_path / "fake_pr_waiter.py"
    waiter_script.write_text(
        "\n".join(
            [
                "import json, os, pathlib, sys",
                f"log = pathlib.Path({str(marker_file)!r})",
                f"trigger = pathlib.Path({str(event_trigger)!r})",
                "entry = {",
                "    'poll_wait_env': os.getenv('AVIBE_WATCH_POLL_WAIT'),",
                "    'watch_id': os.getenv('AVIBE_WATCH_ID'),",
                "    'last_delivery': os.getenv('AVIBE_WATCH_LAST_DELIVERY'),",
                "    'pid': os.getpid(),",
                "}",
                "with log.open('a', encoding='utf-8') as fp:",
                "    fp.write(json.dumps(entry) + '\\n')",
                "if trigger.exists():",
                "    print('GitHub PR activity detected: new review')",
                "    sys.exit(0)",
                "if os.getenv('AVIBE_WATCH_POLL_WAIT') == '1':",
                "    print('avibe-watch: poll-wait 0.25', file=sys.stderr)",
                "    sys.exit(75)",
                "sys.exit(1)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    store = ManagedWatchStore()
    request_store = TaskExecutionStore()
    runtime_store = WatchRuntimeStateStore()
    watch = store.add_watch(
        name="Pre-upgrade PR Watch",
        session_key="slack::channel::C123",
        command=[sys.executable, "-S", "-B", str(waiter_script)],
        shell_command=None,
        prefix="PR event",
        cwd=str(tmp_path),
        mode="forever",
        timeout_seconds=0,
        lifetime_timeout_seconds=0,
        retry_exit_codes=[75],
        retry_delay_seconds=30,
        post_to=None,
        deliver_key=None,
    )

    service = ManagedWatchService(
        controller=SimpleNamespace(config=SimpleNamespace(language="en")),
        store=store,
        request_store=request_store,
        runtime_store=runtime_store,
    )
    service._requires_service_lease = False
    service._running = True
    service._recovery_pending = False

    task = asyncio.create_task(service._run_watch(watch.id))
    service._active_tasks[watch.id] = task
    try:
        # Wait until cycle 1 completes and enters the 0.25s asyncio poll-wait sleep.
        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            if marker_file.exists() and not service._active_pids.get(watch.id):
                rows = [json.loads(line) for line in marker_file.read_text(encoding="utf-8").splitlines() if line]
                if len(rows) >= 1 and store.get_watch(watch.id).last_exit_code == 75:
                    break
            await asyncio.sleep(0.02)

        rows = [json.loads(line) for line in marker_file.read_text(encoding="utf-8").splitlines() if line]
        assert len(rows) >= 1
        assert rows[0]["poll_wait_env"] == "1"
        assert rows[0]["watch_id"] == watch.id
        # Between polls: ZERO worker/waiter PIDs held in memory!
        assert watch.id not in service._active_pids
        # Runtime projection and Harness status still show healthy & process_alive=True!
        service._write_runtime_state()
        sqlite = SQLiteBackgroundTaskStore()
        try:
            projected = sqlite.get_watch(watch.id)
        finally:
            sqlite.close()
        assert projected is not None
        assert projected["lifecycle_state"] == "waiting"
        assert projected["health"] == "healthy"
        assert projected["process_alive"] is True
        status = build_harness_status(
            runs=[],
            watches=[projected],
            tasks=[],
            runtime_snapshot={"available": True, "ownership_available": True, "owned_run_ids": [], "agents": []},
        )
        assert status["anomalies"] == []

        # Trigger an event and confirm the next stateless cycle delivers it cleanly.
        event_trigger.write_text("go", encoding="utf-8")
        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            pending = request_store.list_pending()
            if pending:
                break
            await asyncio.sleep(0.02)
        pending = request_store.list_pending()
        assert len(pending) == 1
        assert "GitHub PR activity detected: new review" in pending[0].prompt
    finally:
        service._running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_stateless_poll_503_and_rate_limit_emit_poll_wait_preserve_cache_and_recover_once(tmp_path: Path) -> None:
    """In stateless mode, GitHub 503 / rate-limit emit poll-wait (preserving ETag cache), while 404 stays fatal."""
    import io
    import urllib.error

    module = _load_wait_pr()
    server = _FakeGitHubPRServer()
    state_file = tmp_path / "pr-77-outage.json"
    cache_file = Path(f"{state_file}.http-cache.json.gz")
    common_args = [
        "--repo", "avibe-bot/avibe",
        "--pr", "77",
        "--state-file", str(state_file),
        "--interval", "60",
        "--timeout", "0",
    ]
    seed_env = {"GH_TOKEN": "test-token", "AVIBE_WATCH_ID": "", POLL_WAIT_ENV: ""}
    code, _, err = _run_wait_pr(module, server, [*common_args, "--seed-state"], seed_env)
    assert code == 0, err

    managed_env = {
        "GH_TOKEN": "test-token",
        "AVIBE_WATCH_ID": "woutage12345",
        "AVIBE_WATCH_LAST_DELIVERY": "",
        POLL_WAIT_ENV: "1",
    }
    # Establish ETag cache on one quiet stateless look.
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 75 and out == ""
    assert f"{POLL_WAIT_PREFIX}60.000" in err.splitlines()
    assert cache_file.exists()
    cached_bytes = cache_file.read_bytes()

    # 1. Transient HTTP 503 outage: must emit poll-wait 60.000, exit 75, NOT sleep, and preserve ETag cache.
    def _fail_503(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"down"))

    outage_server = SimpleNamespace(urlopen=_fail_503)
    with patch.object(module.time, "sleep", side_effect=AssertionError("must not sleep in-process")):
        code, out, err = _run_wait_pr(module, outage_server, common_args, managed_env)
    assert code == 75 and out == "", err
    assert f"{POLL_WAIT_PREFIX}60.000" in err.splitlines()
    assert cache_file.read_bytes() == cached_bytes

    # 2. HTTP 429 rate limit with Retry-After: must emit poll-wait >= Retry-After and exit 75 immediately.
    def _fail_429(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 429, "Too Many Requests", {"Retry-After": "180"}, io.BytesIO(b"rate limit")
        )

    rate_limit_server = SimpleNamespace(urlopen=_fail_429)
    with patch.object(module.time, "sleep", side_effect=AssertionError("must not sleep in-process")):
        code, out, err = _run_wait_pr(module, rate_limit_server, common_args, managed_env)
    assert code == 75 and out == "", err
    assert f"{POLL_WAIT_PREFIX}180.000" in err.splitlines()
    assert cache_file.read_bytes() == cached_bytes

    # 3. Terminal HTTP 404: must NOT emit poll-wait and must exit 1.
    def _fail_404(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b"missing"))

    not_found_server = SimpleNamespace(urlopen=_fail_404)
    code, out, err = _run_wait_pr(module, not_found_server, common_args, managed_env)
    assert code == 1 and out == "", err
    assert POLL_WAIT_PREFIX not in err

    # Refusal is neither a clean result nor an empty page, even with a warm cache.
    def _deny(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(b"refused"))

    cursor = state_file.read_bytes()
    code, out, err = _run_wait_pr(module, SimpleNamespace(urlopen=_deny), common_args, managed_env)
    assert code == 1 and not out and "403" in err
    assert state_file.read_bytes() == cursor and cache_file.read_bytes() == cached_bytes

    # 4. Recovery: server comes back with a new comment -> delivers once, using preserved ETag cache.
    server.rest_200 = server.rest_304 = 0
    server.bump_comment(5001, "Back online with feedback")
    code, out, err = _run_wait_pr(module, server, common_args, managed_env)
    assert code == 0, err
    assert "issue_comment #5001" in out
    assert server.rest_304 >= 3  # untouched endpoints still revalidated via preserved cache!


def test_http_cache_save_file_is_owner_only_and_cleans_tmp_on_write_failure(tmp_path: Path) -> None:
    """save_file relies on mkstemp owner-only permissions (no os.chmod) and closes/cleans up on failure."""
    import stat

    _load_wait_pr()
    common = sys.modules["_github_wait_common"]
    cache = common.ResponseCache()
    cache.store("https://api.github.com/repos/avibe-bot/avibe/pulls/77", 'W/"v1"', {"number": 77})
    cache_file = tmp_path / "pr-77.json.http-cache.json.gz"

    # 1. Successful save without calling os.chmod (Windows Python 3.12 rejects fd-based os.chmod).
    with patch.object(common.os, "chmod", side_effect=AssertionError("must not call os.chmod")):
        cache.save_file(cache_file, owner="avibe-bot/avibe", token_fingerprint="fp1")
    assert cache_file.exists()
    saved_bytes = cache_file.read_bytes()
    if os.name != "nt":
        assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    # 2. Write failure inside fdopen: fd must be closed, .tmp deleted, existing cache intact, no error raised.
    opened_fds: list[int] = []
    real_mkstemp = common.tempfile.mkstemp
    real_fdopen = common.os.fdopen

    def _tracking_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        opened_fds.append(fd)
        return fd, name

    class _FailingWriter:
        def __init__(self, real_fp):
            self._fp = real_fp

        def __enter__(self):
            self._fp.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._fp.__exit__(exc_type, exc, tb)

        def write(self, _data):
            raise OSError("simulated disk full")

    with (
        patch.object(common.tempfile, "mkstemp", side_effect=_tracking_mkstemp),
        patch.object(common.os, "fdopen", side_effect=lambda fd, mode: _FailingWriter(real_fdopen(fd, mode))),
    ):
        cache.save_file(cache_file, owner="avibe-bot/avibe", token_fingerprint="fp1")

    assert len(opened_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_fds[0])
    assert list(tmp_path.glob("*.tmp")) == []
    assert cache_file.read_bytes() == saved_bytes

    # 3. Replace failure: .tmp deleted and no error escapes.
    with patch.object(common.os, "replace", side_effect=OSError("simulated replace failure")):
        cache.save_file(cache_file, owner="avibe-bot/avibe", token_fingerprint="fp1")
    assert list(tmp_path.glob("*.tmp")) == []
    assert cache_file.read_bytes() == saved_bytes
