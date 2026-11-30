#!/usr/bin/env python3
"""Focused HTTP route-level addendum benchmark for GET /api/inbox & POST mark-read.

Directly invokes the real ``vibe.ui_server.inbox_list`` and
``vibe.ui_server.sessions_mark_read`` route functions inside
``ui_server.app.test_request_context(...)`` against identical synthetic SQLite
databases on ``--base`` and ``--candidate`` checkouts, with hermetic stubs for
SSE broker publishing, Web Push reconciliation, and notification preferences.

Between every mutating ``sessions_mark_read`` repetition, the target session's
exact unread rows are restored outside the timed window so every warm iteration
executes against the identical database state.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Sequence

# Reuse seeder, presets, EXPLAIN analyzer, stats, and parity diff from bench_indexed_reads.py
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import bench_indexed_reads as core_bench


def _extract_response_json(resp: Any) -> tuple[int, Any]:
    """Normalize Flask/Quart/_UIApp jsonify return values into (status_code, json_obj)."""
    status = 200
    body = resp
    if isinstance(resp, tuple):
        body = resp[0]
        if len(resp) > 1 and isinstance(resp[1], int):
            status = resp[1]
    if hasattr(body, "status_code"):
        status = int(body.status_code)
    if hasattr(body, "body") and isinstance(body.body, (bytes, bytearray, str)):
        raw = body.body.decode("utf-8") if isinstance(body.body, (bytes, bytearray)) else body.body
        return status, json.loads(raw)
    if hasattr(body, "get_json"):
        return status, body.get_json()
    if hasattr(body, "data"):
        raw = body.data.decode("utf-8") if isinstance(body.data, (bytes, bytearray)) else str(body.data)
        return status, json.loads(raw)
    if isinstance(body, (dict, list)):
        return status, body
    return status, repr(body)


def _worker_run_routes(cfg_path: Path, out_path: Path) -> None:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    db_path = Path(cfg["db_path"])
    anchors = cfg["anchors"]
    warmup = int(cfg["warmup"])
    iterations = int(cfg["iterations"])

    pre_bytes = core_bench._checkpoint_and_size_bytes(db_path)
    t_mig = time.perf_counter()
    from storage.migrations import ensure_background_indexes, run_migrations

    run_migrations(db_path)
    ensure_background_indexes(db_path)
    mig_ms = round((time.perf_counter() - t_mig) * 1000.0, 2)
    post_bytes = core_bench._checkpoint_and_size_bytes(db_path)
    schema_info = core_bench._worker_collect_schema_info(db_path)

    from sqlalchemy import event, select
    from storage.db import create_sqlite_engine
    from storage.models import messages
    from core import notification_preferences, web_push_notifications
    from vibe import sse_broker, ui_server

    engine = create_sqlite_engine(db_path)

    # Hermetic stubs for external/non-DB side effects only
    captured_broker: list[tuple[str, Any]] = []
    captured_push: list[tuple[Any, ...]] = []
    default_prefs = {"enabled": True, "bots": True, "sessions": True}

    orig_projects_engine = ui_server._projects_engine
    orig_user_key = ui_server._web_push_user_key
    orig_prefs = notification_preferences.get_notification_preferences
    orig_publish = sse_broker.broker.publish
    orig_schedule_push = web_push_notifications.schedule_badge_reconciliation

    ui_server._projects_engine = lambda: engine
    ui_server._web_push_user_key = lambda: "local-bench-owner"
    notification_preferences.get_notification_preferences = lambda _k: dict(default_prefs)
    sse_broker.broker.publish = lambda event_type, payload, *a, **kw: captured_broker.append((event_type, payload))
    web_push_notifications.schedule_badge_reconciliation = lambda *a, **kw: captured_push.append(a)

    mark_read_sid = anchors["mark_read_session_id"]
    mark_read_until_mid = anchors["mark_read_until_message_id"]

    # Snapshot exact original unread rows of mark_read_sid for lossless restore between repeats
    with engine.connect() as conn:
        orig_unread_rows = [
            (str(r[0]), str(r[1]))
            for r in conn.execute(
                select(messages.c.id, messages.c.updated_at)
                .where(
                    messages.c.session_id == mark_read_sid,
                    messages.c.author == "agent",
                    messages.c.read_at.is_(None),
                )
                .order_by(messages.c.id)
            ).all()
        ]
        # Find an active foreground session with 0 unread messages for noop mark-read
        already_read_sid = anchors["harness_session_id"]

    def _restore_mark_read_target() -> None:
        raw = sqlite3.connect(str(db_path))
        try:
            raw.executemany(
                "UPDATE messages SET read_at = NULL, updated_at = ? WHERE id = ?",
                [(upd, mid) for mid, upd in orig_unread_rows],
            )
            raw.commit()
        finally:
            raw.close()

    def _run_route_case(
        *,
        case_name: str,
        call_fn: Callable[[], Any],
        restore_fn: Callable[[], None] | None = None,
        post_db_state_fn: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        captured_sql: list[dict[str, Any]] = []

        def _before_exec(_conn, _cursor, statement, parameters, _context, executemany):
            captured_sql.append(
                {
                    "sql": statement,
                    "params": parameters if not executemany else (parameters[0] if parameters else None),
                }
            )

        # 1. Probe pass: capture exact route SQL, HTTP JSON response, broker/push side effects, and DB state
        if restore_fn:
            restore_fn()
        captured_broker.clear()
        captured_push.clear()
        event.listen(engine, "before_cursor_execute", _before_exec)
        try:
            raw_resp = call_fn()
        finally:
            event.remove(engine, "before_cursor_execute", _before_exec)

        status, body_json = _extract_response_json(raw_resp)
        db_state = post_db_state_fn() if post_db_state_fn else None
        parity_payload = core_bench.normalize_json_value(
            {
                "status": status,
                "body": body_json,
                "broker_events": list(captured_broker),
                "push_reconciliations": len(captured_push),
                "db_state": db_state,
            }
        )
        if restore_fn:
            restore_fn()

        explained = core_bench._explain_captured_statements(db_path, captured_sql)
        all_plan_lines = [line for entry in explained for line in entry["explain_query_plan"]]
        plan_summary = core_bench.analyze_explain_lines(all_plan_lines)

        # 2. Warmup pass (zero SQLAlchemy listeners attached)
        for _ in range(warmup):
            captured_broker.clear()
            captured_push.clear()
            call_fn()
            if restore_fn:
                restore_fn()

        # 3. Measured warm iterations (restore runs strictly outside timer)
        samples_ms: list[float] = []
        for _ in range(iterations):
            captured_broker.clear()
            captured_push.clear()
            t0 = time.perf_counter()
            call_fn()
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
            if restore_fn:
                restore_fn()

        return {
            "case": case_name,
            "sql_count": len(explained),
            "timings": core_bench.summarize_timings(samples_ms),
            "samples_ms": [round(x, 4) for x in samples_ms],
            "plan_summary": plan_summary,
            "statements": explained,
            "parity_result": parity_payload,
        }

    def _call_inbox_get(query_string: str) -> Any:
        with ui_server.app.test_request_context(f"/api/inbox?{query_string}", method="GET"):
            return ui_server.inbox_list()

    def _call_mark_read_post(sid: str, payload: dict[str, Any]) -> Any:
        with ui_server.app.test_request_context(
            f"/api/sessions/{sid}/mark-read",
            method="POST",
            json=payload,
        ):
            return ui_server.sessions_mark_read(sid)

    def _mark_read_db_state() -> dict[str, Any]:
        with engine.connect() as conn:
            read_ids = [
                r[0]
                for r in conn.execute(
                    select(messages.c.id)
                    .where(
                        messages.c.session_id == mark_read_sid,
                        messages.c.author == "agent",
                        messages.c.read_at.is_not(None),
                    )
                    .order_by(messages.c.id)
                ).all()
            ]
            unread_ids = [
                r[0]
                for r in conn.execute(
                    select(messages.c.id)
                    .where(
                        messages.c.session_id == mark_read_sid,
                        messages.c.author == "agent",
                        messages.c.read_at.is_(None),
                    )
                    .order_by(messages.c.id)
                ).all()
            ]
            return {"read_ids": read_ids, "unread_ids": unread_ids}

    results: dict[str, Any] = {}
    try:
        # 1. GET /api/inbox default
        results["route_inbox_get_default"] = _run_route_case(
            case_name="route_inbox_get_default",
            call_fn=lambda: _call_inbox_get("platform=avibe&limit=30"),
        )
        page1_cursor = results["route_inbox_get_default"]["parity_result"]["body"].get("next_cursor")

        # 2. GET /api/inbox paginated cursor
        if page1_cursor:
            from urllib.parse import quote

            qs = f"platform=avibe&limit=30&before={quote(str(page1_cursor), safe='')}"
            results["route_inbox_get_cursor"] = _run_route_case(
                case_name="route_inbox_get_cursor",
                call_fn=lambda: _call_inbox_get(qs),
            )

        # 3. GET /api/inbox unread_only=1
        results["route_inbox_get_unread_only"] = _run_route_case(
            case_name="route_inbox_get_unread_only",
            call_fn=lambda: _call_inbox_get("platform=avibe&unread_only=1&limit=30"),
        )

        # 4. GET /api/inbox platform=all
        results["route_inbox_get_all_platforms"] = _run_route_case(
            case_name="route_inbox_get_all_platforms",
            call_fn=lambda: _call_inbox_get("platform=all&limit=30"),
        )

        # 5. POST /api/sessions/<id>/mark-read (all unread rows)
        results["route_mark_read_all"] = _run_route_case(
            case_name="route_mark_read_all",
            call_fn=lambda: _call_mark_read_post(mark_read_sid, {}),
            restore_fn=_restore_mark_read_target,
            post_db_state_fn=_mark_read_db_state,
        )

        # 6. POST /api/sessions/<id>/mark-read (until_message_id)
        if mark_read_until_mid:
            results["route_mark_read_until_message"] = _run_route_case(
                case_name="route_mark_read_until_message",
                call_fn=lambda: _call_mark_read_post(
                    mark_read_sid, {"until_message_id": mark_read_until_mid}
                ),
                restore_fn=_restore_mark_read_target,
                post_db_state_fn=_mark_read_db_state,
            )

        # 7. POST /api/sessions/<id>/mark-read (noop already-read session)
        results["route_mark_read_noop"] = _run_route_case(
            case_name="route_mark_read_noop",
            call_fn=lambda: _call_mark_read_post(already_read_sid, {}),
        )
    finally:
        ui_server._projects_engine = orig_projects_engine
        ui_server._web_push_user_key = orig_user_key
        notification_preferences.get_notification_preferences = orig_prefs
        sse_broker.broker.publish = orig_publish
        web_push_notifications.schedule_badge_reconciliation = orig_schedule_push
        engine.dispose()

    payload = {
        "suite": "http_routes_addendum",
        "db_path": str(db_path),
        "pre_migration_db_bytes": pre_bytes,
        "post_migration_db_bytes": post_bytes,
        "db_size_delta_bytes": post_bytes - pre_bytes,
        "db_size_delta_mb": round((post_bytes - pre_bytes) / (1024 * 1024), 3),
        "db_size_delta_pct": round(((post_bytes - pre_bytes) / pre_bytes) * 100.0, 2) if pre_bytes else 0.0,
        "db_size_mb": round(post_bytes / (1024 * 1024), 2),
        "migration_elapsed_ms": mig_ms,
        "schema": schema_info,
        "cases": results,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _spawn(worker_python: str, repo_path: Path, avibe_home: Path, worker_args: Sequence[str]) -> None:
    avibe_home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["AVIBE_HOME"] = str(avibe_home)
    env["PYTHONPATH"] = str(repo_path.resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [worker_python, str(Path(__file__).resolve()), "_worker", *worker_args],
        env=env,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Worker failed ({repo_path}, rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )


def cmd_compare(args: argparse.Namespace) -> int:
    base_path = Path(args.base).expanduser().resolve()
    cand_path = Path(args.candidate).expanduser().resolve()
    spec = core_bench.COMPARE_PRESETS[args.preset]
    core_bench._guard_local_mac(spec.is_heavy(), args.allow_heavy_local, f"http-addendum --preset {args.preset}")
    worker_python = core_bench._resolve_worker_python(args.python, cand_path, base_path)

    work_dir = Path(tempfile.mkdtemp(prefix="avibe-http-route-addendum-"))
    try:
        canonical_db = work_dir / "canonical.sqlite"
        base_db = work_dir / "base.sqlite"
        cand_db = work_dir / "candidate.sqlite"

        core_bench._spawn_worker(
            worker_python=worker_python,
            repo_path=base_path,
            avibe_home=work_dir / "home_init",
            worker_args=["init-db", "--db", str(canonical_db)],
        )
        seed_info = core_bench.seed_synthetic_db(canonical_db, spec)
        shutil.copy2(canonical_db, base_db)
        shutil.copy2(canonical_db, cand_db)

        for label, repo_p, db_p in (("base", base_path, base_db), ("candidate", cand_path, cand_db)):
            cfg_p = work_dir / f"{label}_cfg.json"
            out_p = work_dir / f"{label}_out.json"
            cfg_p.write_text(
                json.dumps(
                    {
                        "db_path": str(db_p),
                        "anchors": seed_info["anchors"],
                        "warmup": args.warmup,
                        "iterations": args.iterations,
                    }
                ),
                encoding="utf-8",
            )
            _spawn(worker_python, repo_p, work_dir / f"home_{label}", ["run-routes", "--config", str(cfg_p), "--out", str(out_p)])

        base_res = json.loads((work_dir / "base_out.json").read_text(encoding="utf-8"))
        cand_res = json.loads((work_dir / "candidate_out.json").read_text(encoding="utf-8"))

        base_ix = {ix["name"] for ix in base_res["schema"]["indexes"]}
        cand_ix = {ix["name"] for ix in cand_res["schema"]["indexes"]}
        all_cases = list(dict.fromkeys([*base_res["cases"].keys(), *cand_res["cases"].keys()]))

        comparison_rows = []
        parity_passed = 0
        for cname in all_cases:
            b = base_res["cases"].get(cname)
            c = cand_res["cases"].get(cname)
            if b is None or c is None:
                diffs = [f"missing on {'base' if b is None else 'candidate'}"]
                ok = False
            else:
                diffs = core_bench.compute_parity_diff(b["parity_result"], c["parity_result"])
                ok = len(diffs) == 0
            if ok:
                parity_passed += 1
            comparison_rows.append(
                {
                    "case": cname,
                    "base_p50_ms": b["timings"]["p50_ms"] if b else 0.0,
                    "candidate_p50_ms": c["timings"]["p50_ms"] if c else 0.0,
                    "base_p95_ms": b["timings"]["p95_ms"] if b else 0.0,
                    "candidate_p95_ms": c["timings"]["p95_ms"] if c else 0.0,
                    "base_sql_count": b["sql_count"] if b else 0,
                    "candidate_sql_count": c["sql_count"] if c else 0,
                    "base_plan_flags": b["plan_summary"]["flags"] if b else [],
                    "candidate_plan_flags": c["plan_summary"]["flags"] if c else [],
                    "parity_ok": ok,
                    "parity_diffs": diffs,
                }
            )

        report = {
            "meta": {
                "mode": "http_routes_addendum",
                "preset": args.preset,
                "seed": spec.seed,
                "warmup": args.warmup,
                "iterations": args.iterations,
                "base_path": str(base_path),
                "base_rev": core_bench._git_short_rev(base_path),
                "candidate_path": str(cand_path),
                "candidate_rev": core_bench._git_short_rev(cand_path),
            },
            "seed": seed_info,
            "schema_diff": {
                "added_indexes": sorted(cand_ix - base_ix),
                "removed_indexes": sorted(base_ix - cand_ix),
            },
            "parity_all_passed": parity_passed == len(all_cases),
            "parity_passed_count": parity_passed,
            "parity_total_count": len(all_cases),
            "comparison": comparison_rows,
            "base": base_res,
            "candidate": cand_res,
        }

        md_text = core_bench._render_compare_markdown(report)
        if args.json_out:
            p = Path(args.json_out).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if args.md_out:
            p = Path(args.md_out).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md_text, encoding="utf-8")
        if not args.quiet:
            print(md_text)
        return 0 if report["parity_all_passed"] else 2
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HTTP route-level addendum benchmark for Inbox GET & mark-read POST.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cmp = sub.add_parser("compare")
    p_cmp.add_argument("--base", required=True)
    p_cmp.add_argument("--candidate", required=True)
    p_cmp.add_argument("--preset", choices=sorted(core_bench.COMPARE_PRESETS.keys()), default="tiny")
    p_cmp.add_argument("--warmup", type=int, default=2)
    p_cmp.add_argument("--iterations", type=int, default=9)
    p_cmp.add_argument("--python", default=None)
    p_cmp.add_argument("--json-out", default=None)
    p_cmp.add_argument("--md-out", default=None)
    p_cmp.add_argument("--quiet", action="store_true")
    p_cmp.add_argument("--allow-heavy-local", action="store_true")
    p_cmp.set_defaults(func=cmd_compare)

    p_wrk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_wrk.add_argument("action", choices=("run-routes",))
    p_wrk.add_argument("--config", required=True)
    p_wrk.add_argument("--out", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "_worker":
        _worker_run_routes(Path(args.config), Path(args.out))
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
