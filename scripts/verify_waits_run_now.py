#!/usr/bin/env python3
"""Real-service proof for 定时和等待 (Waits) manual run-now against a local Incus guest.

Run ONLY inside an isolated local Incus regression guest (never on the owner's Mac):
  python3 scripts/verify_waits_run_now.py --base-url http://127.0.0.1:<ui-port>

Checks:
1. Seeds one enabled Task that is not due yet (2099-01-01) and one paused Task (2099-01-02)
   in the guest's AVIBE_HOME, bound to a stand-in command / session so no real model is billed.
2. Verifies GET /api/harness/waits lists the enabled Task under `waiting` and the paused Task
   under `paused`.
3. Presses run-now once (POST /api/harness/tasks/<enabled_id>/run): asserts HTTP 200, one run
   created and settled, and the Task's schedule (`next_run_at`, `run_at`, `enabled`) unchanged.
4. Calls POST /api/harness/tasks/<paused_id>/run directly (the UI omits the button on paused
   Tasks): asserts HTTP 409 `task_paused`, zero runs created, and `enabled` remains False.
5. Cleans up both temporary Tasks via DELETE /api/harness/tasks/<id>.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import http.cookiejar
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from storage.background import SQLiteBackgroundTaskStore


def resolve_test_owned_avibe_home(raw_home: str | None) -> Path:
    """Require an explicit, non-production AVIBE_HOME before touching SQLite."""
    candidate = (raw_home or os.environ.get("AVIBE_HOME") or "").strip()
    if not candidate:
        raise ValueError("Missing --avibe-home / AVIBE_HOME; refusing to write default user state.")
    resolved = Path(candidate).expanduser().resolve()
    home = Path.home().resolve()
    forbidden = {home, (home / ".avibe").resolve(), (home / ".vibe_remote").resolve()}
    if resolved in forbidden:
        raise ValueError(f"Refusing to seed production Avibe home: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"Test-owned AVIBE_HOME directory does not exist: {resolved}")
    return resolved


def report(stage: str, **fields: object) -> None:
    print(json.dumps({"stage": stage, **fields}, sort_keys=True), flush=True)


class ApiClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlsplit(self.base_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf_token = self._fetch_csrf()

    def _fetch_csrf(self) -> str:
        status, body = self.request("GET", "/api/csrf-token")
        if status != 200 or not isinstance(body, dict) or not body.get("csrf_token"):
            raise RuntimeError(f"Failed to fetch CSRF token: status={status} body={body}")
        return str(body["csrf_token"])

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
    ) -> tuple[int, dict]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        data: bytes | None = None
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            headers["Origin"] = self.origin
            headers["X-Vibe-CSRF-Token"] = self.csrf_token
            if payload is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                body = {"raw": raw}
            return err.code, body


def seed_tasks(enabled_id: str, paused_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    store = SQLiteBackgroundTaskStore()
    try:
        store.upsert_scheduled_task(
            {
                "id": enabled_id,
                "name": "waits-proof-not-due",
                "schedule_type": "at",
                "run_at": "2099-01-01T01:00:00Z",
                "timezone": "UTC",
                "enabled": True,
                "shell_command": "echo waits-proof-ok",
                "prompt": "",
                "message": "",
                "created_at": now,
                "updated_at": now,
            }
        )
        store.upsert_scheduled_task(
            {
                "id": paused_id,
                "name": "waits-proof-paused",
                "schedule_type": "at",
                "run_at": "2099-01-02T01:00:00Z",
                "timezone": "UTC",
                "enabled": False,
                "shell_command": "echo waits-proof-paused",
                "prompt": "",
                "message": "",
                "created_at": now,
                "updated_at": now,
            }
        )
    finally:
        store.close()


def wait_for_run_settled(
    client: ApiClient,
    definition_id: str,
    run_id: str,
    timeout_s: float,
) -> dict:
    deadline = time.monotonic() + timeout_s
    last_runs: list[dict] = []
    while time.monotonic() < deadline:
        qs = urllib.parse.urlencode({"definition_id": definition_id, "limit": 5})
        status, body = client.request("GET", f"/api/harness/runs?{qs}")
        runs = body.get("runs") if isinstance(body, dict) else None
        assert status == 200 and isinstance(runs, list), f"runs read failed: {status} {body}"
        last_runs = runs
        matching = [r for r in last_runs if r.get("id") == run_id]
        if matching and matching[0].get("status") in ("succeeded", "completed", "failed", "canceled"):
            return {"runs": last_runs, "target": matching[0]}
        time.sleep(0.5)
    raise TimeoutError(f"Run {run_id} did not settle within {timeout_s}s (runs={last_runs})")


def cleanup_local_tasks(task_ids: tuple[str, ...]) -> None:
    store = SQLiteBackgroundTaskStore()
    try:
        for task_id in task_ids:
            store.remove_task(task_id)
    finally:
        store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Waits run-now against an isolated Incus Avibe service.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8765", help="Guest UI server base URL")
    parser.add_argument(
        "--avibe-home",
        default=None,
        help="Explicit test-owned AVIBE_HOME shared with --base-url (defaults to AVIBE_HOME env var; refuses ~/.avibe)",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Seconds to wait for the manual run to settle")
    parser.add_argument("--allow-non-linux", action="store_true", help="Override Linux-guest safety check")
    args = parser.parse_args()

    if sys.platform != "linux" and not args.allow_non_linux:
        print("Refusing to run outside a Linux Incus guest (use --allow-non-linux only in an isolated test).", file=sys.stderr)
        return 2

    try:
        test_home = resolve_test_owned_avibe_home(args.avibe_home)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    os.environ["AVIBE_HOME"] = str(test_home)
    suffix = uuid.uuid4().hex[:8]
    enabled_id = f"waits_proof_enabled_{suffix}"
    paused_id = f"waits_proof_paused_{suffix}"
    client = ApiClient(args.base_url)

    seed_tasks(enabled_id, paused_id)
    report("seeded", avibe_home=str(test_home), enabled_id=enabled_id, paused_id=paused_id)

    try:
        # Verify the target HTTP service reads the exact same test-owned SQLite DB before mutating.
        st_probe, probe_body = client.request("GET", f"/api/harness/tasks/{enabled_id}")
        if st_probe != 200 or not isinstance(probe_body, dict) or probe_body.get("ok") is not True:
            raise RuntimeError(
                f"Target service {args.base_url} does not share AVIBE_HOME={test_home}: "
                f"GET /api/harness/tasks/{enabled_id} returned status={st_probe} body={probe_body}"
            )

        # 1. Verify unified list sees both tasks in the right groups.
        st_w, waiting_body = client.request("GET", "/api/harness/waits?group=waiting&q=waits-proof")
        assert st_w == 200 and waiting_body.get("ok") is True, f"waiting list failed: {st_w} {waiting_body}"
        assert any(row.get("id") == enabled_id for row in waiting_body.get("waits", [])), waiting_body

        st_p, paused_body = client.request("GET", "/api/harness/waits?group=paused&q=waits-proof")
        assert st_p == 200 and paused_body.get("ok") is True, f"paused list failed: {st_p} {paused_body}"
        assert any(row.get("id") == paused_id for row in paused_body.get("waits", [])), paused_body

        # 2. Capture the enabled task's schedule before manual run-now.
        before_task = probe_body["task"]
        before_plan = {
            "next_run_at": before_task.get("next_run_at"),
            "run_at": before_task.get("run_at"),
            "schedule_type": before_task.get("schedule_type"),
            "enabled": before_task.get("enabled"),
            "wait_group": before_task.get("wait_group"),
        }
        assert before_plan["next_run_at"], f"expected future next_run_at, got {before_plan}"

        # 3. Press run-now once on the not-due task.
        st_run, run_body = client.request("POST", f"/api/harness/tasks/{enabled_id}/run", {})
        assert st_run == 200 and run_body.get("ok") is True, f"run-now failed: {st_run} {run_body}"
        assert isinstance(run_body.get("queued"), bool), f"expected boolean queued flag: {run_body}"
        run_id = run_body["run"]["id"]
        report("run_enqueued", task_id=enabled_id, run_id=run_id, queued=run_body["queued"])

        settled = wait_for_run_settled(client, enabled_id, run_id, args.timeout)
        assert len(settled["runs"]) == 1, f"expected exactly 1 run, got {len(settled['runs'])}"
        assert settled["target"]["status"] in ("succeeded", "completed"), settled["target"]
        report("run_settled", run_id=run_id, status=settled["target"]["status"])

        # 4. Verify the task's schedule is unchanged.
        st_after, after_body = client.request("GET", f"/api/harness/tasks/{enabled_id}")
        assert st_after == 200 and after_body.get("ok") is True, f"task after failed: {st_after} {after_body}"
        after_task = after_body["task"]
        after_plan = {
            "next_run_at": after_task.get("next_run_at"),
            "run_at": after_task.get("run_at"),
            "schedule_type": after_task.get("schedule_type"),
            "enabled": after_task.get("enabled"),
            "wait_group": after_task.get("wait_group"),
        }
        assert after_plan == before_plan, f"schedule mutated by run-now: before={before_plan} after={after_plan}"
        report("plan_unchanged", plan=after_plan)

        # 5. Direct route check: paused task must be refused with 409 task_paused.
        st_refused, refused_body = client.request("POST", f"/api/harness/tasks/{paused_id}/run", {})
        assert st_refused == 409, f"expected 409 for paused task, got {st_refused} {refused_body}"
        assert refused_body.get("code") == "task_paused", f"expected task_paused code, got {refused_body}"

        qs_paused = urllib.parse.urlencode({"definition_id": paused_id, "limit": 5})
        st_pr, paused_runs = client.request("GET", f"/api/harness/runs?{qs_paused}")
        assert st_pr == 200 and isinstance(paused_runs.get("runs"), list) and len(paused_runs["runs"]) == 0, paused_runs

        st_pd, paused_detail = client.request("GET", f"/api/harness/tasks/{paused_id}")
        assert st_pd == 200 and paused_detail["task"]["enabled"] is False, paused_detail
        report("paused_refused", task_id=paused_id, status=st_refused, code=refused_body.get("code"))
    finally:
        for task_id in (enabled_id, paused_id):
            client.request("DELETE", f"/api/harness/tasks/{task_id}")
        cleanup_local_tasks((enabled_id, paused_id))

    report("done", status="passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
