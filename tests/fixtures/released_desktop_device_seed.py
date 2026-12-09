"""Cross-platform fixture for seeding and verifying a released 3.2.11 Avibe home with device data.

Populates a synthetic pre-move Avibe home using the released 3.2.11 writers
(no hand-written SQL, no account, no phone, no secrets), then reads back and
verifies both the pre-move layout (revision 20261201_0106) and the post-move
layout (at the installed head of the build that moved the home, on or after
the device cut 20261201_0107) in strict read-only SQLite mode.

Modes when run as a script (including under the released 3.2.11 interpreter):
  seed     Populate a stopped released home using Avibe's released writers.
  summary  Print one canonical read-only JSON summary across pre/post-move layouts.
  verify   Check pre-move seed invariants in strict read-only mode.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Any
import urllib.request

RELEASED_VERSION = "3.2.11"
RELEASED_ALEMBIC_REVISION = "20261201_0106"
DEVICE_CUT_REVISION = "20261201_0107"

REHEARSAL_ALARM_ID = "rehearsal-alarm-1"
REHEARSAL_REMINDER_ID = "rehearsal-reminder-1"
REHEARSAL_SCHEDULE_ALIAS = "rehearsal-ios-schedule-1"
REHEARSAL_INSTALLATION_ID = "rehearsal-iphone-install-1"
REHEARSAL_DEVICE_NAME = "Rehearsal iPhone"
REHEARSAL_INSTANCE_ID = "rehearsal-instance"
REHEARSAL_HEALTH_DAY = "2026-11-30"
REHEARSAL_STEPS_COUNT = 4321

_MAIN_RELEASED = ("system_schedule_operations", "system_schedule_attempts")
_MAIN_MOVED = (
    "device_sealed_system_schedule_operations",
    "device_sealed_system_schedule_attempts",
)
_HEALTH_CORE = ("devices", "health_days", "accesses")
_HEALTH_MOVED_PREFIX = "device_private_"


class SeedError(RuntimeError):
    """Expected precondition or verification failure."""


def _assert_not_real_avibe_home(path: Path) -> Path:
    resolved = path.expanduser().resolve(strict=False)
    roots = [Path.home()]
    for env_key in ("HOME", "USERPROFILE"):
        raw = os.environ.get(env_key)
        if raw:
            roots.append(Path(raw))
    for root in roots:
        for name in (".avibe", ".vibe_remote"):
            protected = (root / name).expanduser().resolve(strict=False)
            if resolved == protected or protected in resolved.parents:
                raise SeedError(f"Refusing to touch real Avibe home path: {resolved}")
    return resolved


def resolve_avibe_home() -> Path:
    custom = os.environ.get("AVIBE_HOME")
    if custom:
        return Path(custom).expanduser().resolve()
    home = Path.home()
    avibe_dir = home / ".avibe"
    legacy_dir = home / ".vibe_remote"
    if avibe_dir.exists() or avibe_dir.is_symlink():
        return avibe_dir
    if legacy_dir.exists() or legacy_dir.is_symlink():
        return legacy_dir
    return avibe_dir


def _connect_ro(path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}{suffix}", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN")
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _resolve_health_db_path(state_dir: Path) -> Path:
    """Locate the Health SQLite file in either the released or moved layout."""
    mobile_dir = state_dir / "mobile"
    legacy = mobile_dir / "mobile.sqlite3"
    lazy = mobile_dir / "device-v1.sqlite3"

    try:
        info = legacy.lstat()
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise SeedError(f"Cannot inspect Health store path {legacy}: {exc}") from None

    if info is not None:
        if stat.S_ISREG(info.st_mode):
            return legacy
        if not stat.S_ISDIR(info.st_mode):
            raise SeedError(f"Health store path is not a regular file or sentinel directory: {legacy}")

    try:
        lazy_info = lazy.lstat()
    except FileNotFoundError:
        raise SeedError(f"Health store missing under {mobile_dir}") from None
    except OSError as exc:
        raise SeedError(f"Cannot inspect lazy Health store path {lazy}: {exc}") from None

    if not stat.S_ISREG(lazy_info.st_mode):
        raise SeedError(f"Lazy Health store path is not a regular file: {lazy}")
    return lazy


def _derive_schedule_state(attempts: list[dict[str, Any]]) -> str:
    creates = [item for item in attempts if item["action"] == "create"]
    if not creates:
        raise SeedError("Schedule operation is missing its create attempt")
    create = creates[0]
    cancels = [item for item in attempts if item["action"] == "cancel"]
    user_cancels = [item for item in cancels if item["purpose"] == "user"]
    active_cancels = [
        item
        for item in cancels
        if item["claim_state"] in ("pending", "claimed") and item["terminal_state"] is None
    ]
    if any(item["terminal_state"] == "cancelled" for item in user_cancels):
        return "cancelled"
    if create["terminal_state"] is not None:
        state = str(create["terminal_state"])
        if state == "scheduled" and active_cancels:
            return "cancelling"
        return state
    return str(create["claim_state"])


def build_summary(home: Path) -> dict[str, Any]:
    """Read device data from both SQLite stores in strict read-only mode."""
    state_dir = home / "state"
    main_db = state_dir / "vibe.sqlite"
    try:
        main_info = main_db.lstat()
    except FileNotFoundError:
        raise SeedError(f"Main database missing: {main_db}") from None
    except OSError as exc:
        raise SeedError(f"Cannot inspect main database {main_db}: {exc}") from None
    if not stat.S_ISREG(main_info.st_mode):
        raise SeedError(f"Main database is not a regular file: {main_db}")

    health_db = _resolve_health_db_path(state_dir)

    try:
        with closing(_connect_ro(main_db)) as main_conn:
            main_tables = _table_names(main_conn)
            has_released_main = all(t in main_tables for t in _MAIN_RELEASED)
            has_moved_main = all(t in main_tables for t in _MAIN_MOVED)
            if has_released_main and not any(t in main_tables for t in _MAIN_MOVED):
                ops_table, attempts_table = _MAIN_RELEASED
            elif has_moved_main and not any(t in main_tables for t in _MAIN_RELEASED):
                ops_table, attempts_table = _MAIN_MOVED
            else:
                raise SeedError(f"Main database has missing or mixed schedule tables: {main_db}")
            if "device_health_links" not in main_tables:
                raise SeedError(f"Main database is missing device_health_links: {main_db}")

            op_rows = main_conn.execute(
                f"SELECT operation_id, kind, title, fire_at, time_zone, bound_device_id "
                f"FROM {ops_table} ORDER BY operation_id"
            ).fetchall()
            attempt_rows = main_conn.execute(
                f"SELECT operation_id, request_id, action, generation, purpose, "
                f"claim_state, terminal_state, deadline "
                f"FROM {attempts_table} ORDER BY operation_id, action, generation, request_id"
            ).fetchall()
            linked_mobile_ids = {
                row["mobile_id"]
                for row in main_conn.execute(
                    "SELECT mobile_id FROM device_health_links "
                    "WHERE linked_at IS NOT NULL AND code_hash IS NULL AND cleanup_pending IS NULL"
                ).fetchall()
            }
    except SeedError:
        raise
    except sqlite3.Error as exc:
        raise SeedError(f"Failed to read main database {main_db}: {exc}") from None

    attempts_by_op: dict[str, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        attempts_by_op.setdefault(row["operation_id"], []).append(
            {
                "action": row["action"],
                "claim_state": row["claim_state"],
                "deadline": row["deadline"],
                "generation": row["generation"],
                "purpose": row["purpose"],
                "request_id": row["request_id"],
                "terminal_state": row["terminal_state"],
            }
        )

    schedule_items: list[dict[str, Any]] = []
    for row in op_rows:
        op_id = row["operation_id"]
        op_attempts = attempts_by_op.get(op_id, [])
        state = _derive_schedule_state(op_attempts)
        schedule_items.append(
            {
                "attempts": [
                    {
                        "action": a["action"],
                        "claim_state": a["claim_state"],
                        "deadline": a["deadline"],
                        "generation": a["generation"],
                        "request_id": a["request_id"],
                        "terminal_state": a["terminal_state"],
                    }
                    for a in op_attempts
                ],
                "bound_device_id": row["bound_device_id"],
                "fire_at": row["fire_at"],
                "kind": row["kind"],
                "operation_id": op_id,
                "state": state,
                "time_zone": row["time_zone"],
                "title": row["title"],
            }
        )

    try:
        with closing(_connect_ro(health_db)) as health_conn:
            health_tables = _table_names(health_conn)
            has_released_health = all(t in health_tables for t in _HEALTH_CORE)
            has_moved_health = all(
                (_HEALTH_MOVED_PREFIX + t) in health_tables for t in _HEALTH_CORE
            )
            if has_released_health and not any(
                (_HEALTH_MOVED_PREFIX + t) in health_tables for t in _HEALTH_CORE
            ):
                prefix = ""
            elif has_moved_health and not any(t in health_tables for t in _HEALTH_CORE):
                prefix = _HEALTH_MOVED_PREFIX
            else:
                raise SeedError(f"Health store has missing or mixed tables: {health_db}")

            device_rows = health_conn.execute(
                f"SELECT id, name, instance_id, metrics, revoked_at "
                f"FROM {prefix}devices ORDER BY id"
            ).fetchall()
            day_rows = health_conn.execute(
                f"SELECT device_id, day, metric, item "
                f"FROM {prefix}health_days ORDER BY device_id, day, metric"
            ).fetchall()
            read_audit_count = int(
                health_conn.execute(
                    f"SELECT COUNT(*) FROM {prefix}accesses WHERE operation = 'health.read'"
                ).fetchone()[0]
            )
    except SeedError:
        raise
    except sqlite3.Error as exc:
        raise SeedError(f"Failed to read Health store {health_db}: {exc}") from None

    phones = []
    for row in device_rows:
        try:
            parsed_metrics = json.loads(row["metrics"])
        except (TypeError, ValueError) as exc:
            raise SeedError(f"Invalid metrics JSON for phone {row['id']}: {exc}") from None
        phones.append(
            {
                "id": row["id"],
                "instance_id": row["instance_id"],
                "linked": row["id"] in linked_mobile_ids,
                "metrics": parsed_metrics,
                "name": row["name"],
                "revoked_at": row["revoked_at"],
            }
        )

    days = []
    for row in day_rows:
        try:
            item = json.loads(row["item"])
        except (TypeError, ValueError) as exc:
            raise SeedError(
                f"Invalid health_days item JSON for {row['device_id']} {row['day']} {row['metric']}: {exc}"
            ) from None
        days.append(
            {
                "availability": item.get("availability"),
                "day": row["day"],
                "metric": row["metric"],
                "phone_id": row["device_id"],
                "timezone": item.get("timezone"),
                "value": item.get("value"),
            }
        )

    return {
        "health": {
            "days": days,
            "phones": phones,
            "read_audit_count": read_audit_count,
        },
        "schedule": schedule_items,
    }


def _future_fire_at(now: datetime, *, default_iso: str, fallback_hours: int) -> str:
    candidate = datetime.fromisoformat(default_iso)
    if candidate > now + timedelta(minutes=5):
        return candidate.isoformat()
    return (now + timedelta(hours=fallback_hours)).replace(microsecond=0).isoformat()


def run_seed(home: Path) -> dict[str, Any]:
    """Populate a stopped released 3.2.11 home using Avibe's released writers."""
    home = _assert_not_real_avibe_home(home)
    os.environ["AVIBE_HOME"] = str(home)
    os.environ.pop("VIBE_INTERNAL_DISPATCH_SOCKET", None)

    try:
        from config import paths
        from core import device_channel_release
        from storage import device_health_registry, device_registry, system_schedule_service
        from storage.db import get_cached_sqlite_engine
        from storage.importer import ensure_sqlite_state
        from storage.mobile_store import MobileStore
        from storage.sessions_service import SQLiteSessionsService
        from vibe import runtime
        from vibe.device_metadata import binding_key, describe, self_description
    except ImportError as exc:
        raise SeedError(
            f"Run seed with the released {RELEASED_VERSION} Avibe Python (import failed: {exc})"
        ) from None

    if getattr(device_channel_release, "SHIPS_V1", False):
        raise SeedError("Refusing to seed: this Python environment has SHIPS_V1=True")

    home.mkdir(parents=True, exist_ok=True)
    available, holder_pid = runtime.service_instance_lock_available(settle=False)
    if not available:
        raise SeedError(f"Avibe service is still running for {home} (pid={holder_pid}); stop it first")

    ensure_sqlite_state()
    registry = paths.get_sqlite_state_path()

    with closing(_connect_ro(registry)) as conn:
        tables = _table_names(conn)
        if not all(t in tables for t in _MAIN_RELEASED) or any(t in tables for t in _MAIN_MOVED):
            raise SeedError(f"Main database is not in released layout: {registry}")
        existing_ops = {
            row[0]
            for row in conn.execute(
                "SELECT operation_id FROM system_schedule_operations WHERE operation_id IN (?, ?)",
                (REHEARSAL_ALARM_ID, REHEARSAL_REMINDER_ID),
            ).fetchall()
        }
        if existing_ops:
            raise SeedError(
                f"Rehearsal schedule operations already exist ({', '.join(sorted(existing_ops))})"
            )

    identity = {
        "id": REHEARSAL_INSTANCE_ID,
        "name": "Rehearsal Instance",
        "owner": "rehearsal-owner@test.invalid",
        "owner_subject": "rehearsal-owner",
    }
    binding = binding_key(REHEARSAL_INSTANCE_ID, "rehearsal-seed-secret")

    store = MobileStore()
    if store.active_device() is not None:
        raise SeedError("Health store already has an active phone; use a fresh released home")

    now_dt = datetime.now(timezone.utc)
    now_ts = int(now_dt.timestamp())

    sid = "rehearsal-phone-" + secrets.token_hex(8)
    session_identity = {
        "browser_session_id": sid,
        "sub": identity["owner_subject"],
        "email": identity["owner"],
        "auth_time": now_ts,
        "exp": now_ts + 30 * 86400,
    }
    device_registry.record_session(
        binding,
        session_identity,
        "owner",
        describe({"User-Agent": "AvibeiOS/1.0.0 (iPhone)"}),
        expires_at=now_ts + 30 * 86400,
        now=now_ts,
        fresh=True,
    )
    report = self_description(
        {
            "kind": "iphone_app",
            "display_name": REHEARSAL_DEVICE_NAME,
            "installation_id": REHEARSAL_INSTALLATION_ID,
            "aliases": [{"source": "schedule", "id": REHEARSAL_SCHEDULE_ALIAS}],
            "app_version": "1.0.0",
            "system_version": "iOS 26.1",
        }
    )
    status = device_registry.describe_self(binding, identity["owner_subject"], sid, report, now_ts)
    if status != 200:
        raise SeedError(f"device_registry.describe_self returned unexpected status {status}")
    viewer = (binding, identity["owner_subject"], True, sid)

    with closing(SQLiteSessionsService(registry)) as sessions:
        session_id = sessions.reserve_standalone_agent_session(
            agent_backend="codex",
            session_anchor="rehearsal-device-schedule",
        )

    schedule_specs = (
        (
            REHEARSAL_ALARM_ID,
            "alarm",
            "Rehearsal Morning Alarm",
            _future_fire_at(now_dt, default_iso="2027-01-15T07:30:00+00:00", fallback_hours=24),
        ),
        (
            REHEARSAL_REMINDER_ID,
            "reminder",
            "Rehearsal Daily Reminder",
            _future_fire_at(now_dt, default_iso="2027-01-15T09:00:00+00:00", fallback_hours=26),
        ),
    )
    for op_id, kind, title, fire_at in schedule_specs:
        system_schedule_service.create_operation(
            session_id=session_id,
            instance_id=identity["id"],
            operation_id=op_id,
            kind=kind,
            title=title,
            fire_at=fire_at,
            time_zone="UTC",
            now=now_dt,
        )
        claim = system_schedule_service.claim_next(
            instance_id=identity["id"],
            device_id=REHEARSAL_SCHEDULE_ALIAS,
            device_viewer=viewer,
            now=now_dt,
        )
        if not claim or claim["request"]["operationId"] != op_id:
            raise SeedError(f"Failed to claim seeded schedule operation {op_id}")
        req_payload = claim["request"]
        system_schedule_service.record_receipt(
            instance_id=identity["id"],
            device_id=REHEARSAL_SCHEDULE_ALIAS,
            lease_token=claim["leaseToken"],
            receipt={
                "contract": 1,
                "requestId": req_payload["requestId"],
                "operationId": op_id,
                "kind": kind,
                "state": "scheduled",
                "systemIdentifier": f"rehearsal-ios-{op_id}",
                "fireAt": req_payload["fireAt"],
                "timeZone": req_payload["timeZone"],
                "authorization": "authorized",
                "error": None,
            },
            now=now_dt,
        )

    connect_req, _ = store.create_request(
        "health.connect",
        identity,
        names=["steps"],
        caller="rehearsal-seed",
    )
    if connect_req is None:
        raise SeedError("MobileStore.create_request returned no request")
    pairing = device_health_registry.issue_pairing(store, connect_req["id"], identity, viewer)
    paired = device_health_registry.pair(
        store,
        {
            "pairing_code": pairing["pairing_code"],
            "device_name": REHEARSAL_DEVICE_NAME,
            "platform": "ios",
            "app_version": "1.0.0",
            "metrics": ["steps"],
            "installation_id": REHEARSAL_INSTALLATION_ID,
        },
        identity,
    )
    device = store.authenticate(paired["credential"], identity)
    store.manifest(
        device,
        {
            "contract": 1,
            "app_version": "1.0.0",
            "os_version": "26.1",
            "timezone": "UTC",
            "metrics": ["steps"],
            "background_delivery": True,
            "push_wake": False,
        },
    )
    store.upload(
        device,
        {
            "stream": "recent",
            "device_seq": 1,
            "computed_at": f"{REHEARSAL_HEALTH_DAY}T12:00:00+00:00",
            "window": {
                "metrics": ["steps"],
                "from": REHEARSAL_HEALTH_DAY,
                "to": REHEARSAL_HEALTH_DAY,
            },
            "items": [
                {
                    "metric": "steps",
                    "day": REHEARSAL_HEALTH_DAY,
                    "timezone": "UTC",
                    "availability": "ok",
                    "value": {"count": REHEARSAL_STEPS_COUNT},
                    "latest_sample_end_at": f"{REHEARSAL_HEALTH_DAY}T11:55:00+00:00",
                    "queried_at": f"{REHEARSAL_HEALTH_DAY}T12:00:00+00:00",
                    "closed": True,
                }
            ],
            "failures": [],
        },
    )
    claimed = store.claim(device["id"], maximum=1, request_id=connect_req["id"])
    if not claimed["requests"]:
        raise SeedError("Failed to claim seeded health.connect request")
    store.result(
        device,
        connect_req["id"],
        {
            "claim_token": claimed["requests"][0]["claim_token"],
            "outcome": "succeeded",
            "result": {"metrics": {"steps": "ok"}},
        },
    )
    read_result = store.read(
        ["steps"],
        REHEARSAL_HEALTH_DAY,
        REHEARSAL_HEALTH_DAY,
        caller="rehearsal-seed",
    )
    items = read_result["metrics"]["steps"]["items"]
    if not items or items[0]["value"]["count"] != REHEARSAL_STEPS_COUNT:
        raise SeedError("Seeded Health day did not read back expected step count")

    get_cached_sqlite_engine().dispose()
    return build_summary(home)


def verify_pre_move_seed(home: Path) -> dict[str, Any]:
    """Read-only verification of a stopped pre-move released home with device data."""
    main_db = home / "state" / "vibe.sqlite"
    mobile_db = home / "state" / "mobile" / "mobile.sqlite3"
    if not main_db.is_file():
        raise SeedError(f"Missing main SQLite database: {main_db}")
    if not mobile_db.is_file() or mobile_db.stat().st_size == 0:
        raise SeedError(f"Missing or empty Health SQLite file: {mobile_db}")

    with closing(_connect_ro(main_db, immutable=True)) as conn:
        revisions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
        if revisions != [RELEASED_ALEMBIC_REVISION]:
            raise SeedError(f"Expected pre-move revision {RELEASED_ALEMBIC_REVISION}, got {revisions}")
        cut_count = int(
            conn.execute("SELECT COUNT(*) FROM state_meta WHERE key = 'device.storage.cut.v1'").fetchone()[0]
        )
        if cut_count != 0:
            raise SeedError("Expected device.storage.cut.v1 to be absent before upgrade")
        ops_count = int(conn.execute("SELECT COUNT(*) FROM system_schedule_operations").fetchone()[0])
        attempts_count = int(conn.execute("SELECT COUNT(*) FROM system_schedule_attempts").fetchone()[0])
        if (ops_count, attempts_count) != (2, 2):
            raise SeedError(f"Expected 2 schedule operations and 2 attempts, got {(ops_count, attempts_count)}")

    with closing(_connect_ro(mobile_db, immutable=True)) as mconn:
        device_count = int(mconn.execute("SELECT COUNT(*) FROM devices").fetchone()[0])
        day_count = int(mconn.execute("SELECT COUNT(*) FROM health_days").fetchone()[0])
        if (device_count, day_count) != (1, 1):
            raise SeedError(f"Expected 1 phone row and 1 health_days row, got {(device_count, day_count)}")

    summary = build_summary(home)
    phones = summary["health"]["phones"]
    days = summary["health"]["days"]
    if len(phones) != 1 or phones[0]["name"] != REHEARSAL_DEVICE_NAME or not phones[0]["linked"]:
        raise SeedError(f"Unexpected seeded phone summary: {phones}")
    if phones[0]["instance_id"] != REHEARSAL_INSTANCE_ID or phones[0]["revoked_at"] is not None:
        raise SeedError(f"Unexpected seeded phone identity/revocation: {phones}")
    if (
        len(days) != 1
        or days[0]["day"] != REHEARSAL_HEALTH_DAY
        or days[0]["metric"] != "steps"
        or days[0]["value"] != {"count": REHEARSAL_STEPS_COUNT}
        or days[0]["timezone"] != "UTC"
        or days[0]["availability"] != "ok"
    ):
        raise SeedError(f"Unexpected seeded Health day summary: {days}")
    if len(summary["schedule"]) != 2:
        raise SeedError(f"Unexpected seeded schedule count: {len(summary['schedule'])}")

    print(
        f"Verified pre-move seed: revision={revisions[0]}, cut_receipt=ABSENT, "
        f"schedule_rows=({ops_count},{attempts_count}), mobile_db_bytes={mobile_db.stat().st_size}, "
        f"phones={device_count}, health_days={day_count}, day={days[0]['day']} steps={REHEARSAL_STEPS_COUNT}",
        flush=True,
    )
    return summary


def verify_post_move_summary(
    home: Path,
    before_summary: dict[str, Any],
    *,
    expected_revision: str,
) -> dict[str, Any]:
    """Verify the moved layout at `expected_revision` and confirm seeded data still reads back identically."""
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise SeedError(f"Expected a non-empty expected_revision, got {expected_revision!r}")
    main_db = home / "state" / "vibe.sqlite"
    with closing(_connect_ro(main_db)) as conn:
        revisions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
        if revisions != [expected_revision]:
            raise SeedError(f"Expected moved revision {expected_revision}, got {revisions}")
        row = conn.execute("SELECT value_json FROM state_meta WHERE key = 'device.storage.cut.v1'").fetchone()
        if row is None:
            raise SeedError("Expected device.storage.cut.v1 receipt after move")
        receipt = json.loads(row[0])
        if receipt.get("phase") != "paired":
            raise SeedError(f"Expected device.storage.cut.v1 phase='paired', got {receipt.get('phase')!r}")
        main_tables = _table_names(conn)
        if not all(t in main_tables for t in _MAIN_MOVED) or any(t in main_tables for t in _MAIN_RELEASED):
            raise SeedError("Main database schedule tables were not moved cleanly")

    after_summary = build_summary(home)
    if after_summary["health"]["days"] != before_summary["health"]["days"]:
        raise SeedError(
            f"Health days changed across move: before={before_summary['health']['days']}, "
            f"after={after_summary['health']['days']}"
        )
    if after_summary["health"]["phones"] != before_summary["health"]["phones"]:
        raise SeedError(
            f"Phones changed across move: before={before_summary['health']['phones']}, "
            f"after={after_summary['health']['phones']}"
        )
    if after_summary["schedule"] != before_summary["schedule"]:
        raise SeedError("Schedule items changed across move")

    day = after_summary["health"]["days"][0]
    print(
        f"Verified post-move readback: revision={expected_revision}, phase=paired, "
        f"day={day['day']}, metric={day['metric']}, value={day['value']}, timezone={day['timezone']}",
        flush=True,
    )
    return after_summary


def _venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def seed_released_home(
    work_root: Path,
    avibe_home: Path,
    port: int,
    *,
    wheel: Path | None = None,
    seed_python: Path | None = None,
) -> dict[str, Any]:
    """Install released 3.2.11, start/stop once, seed device data, and verify."""
    work_root = _assert_not_real_avibe_home(work_root)
    avibe_home = _assert_not_real_avibe_home(avibe_home)
    work_root.mkdir(parents=True, exist_ok=True)
    avibe_home.mkdir(parents=True, exist_ok=True)

    scratch_home = work_root / "seed-user-home"
    scratch_home.mkdir(parents=True, exist_ok=True)
    uv_cache = work_root / "uvcache"

    base_env = {
        k: v
        for k, v in os.environ.items()
        if not (k.upper().startswith("PYTHON") if os.name == "nt" else k.startswith("PYTHON"))
    }
    base_env.update(
        HOME=str(scratch_home),
        AVIBE_HOME=str(avibe_home),
        UV_CACHE_DIR=str(uv_cache),
        PYTHONIOENCODING="utf-8",
    )
    if os.name == "nt":
        base_env["USERPROFILE"] = os.environ["USERPROFILE"]

    if seed_python is not None:
        # Disposable CI runner: use a direct (non-venv) Python 3.12 so released 3.2.11
        # does not hit the pre-#4898 Windows venv redirector bug during seed start.
        py = seed_python.resolve(strict=True)
    else:
        venv_dir = work_root / "released-venv"
        subprocess.run(
            ["uv", "venv", "--python", "3.12", str(venv_dir)],
            cwd=work_root,
            env=base_env,
            check=True,
            timeout=180,
        )
        py = _venv_python(venv_dir)
        if not py.is_file():
            raise SeedError(f"Released seed venv interpreter not found: {py}")

    spec = str(wheel.resolve(strict=True)) if wheel is not None else f"avibe-os=={RELEASED_VERSION}"
    subprocess.run(
        ["uv", "pip", "install", "--python", str(py), "--only-binary=avibe-os", spec],
        cwd=work_root,
        env=base_env,
        check=True,
        timeout=300,
    )

    version_out = subprocess.run(
        [str(py), "-I", "-c", "from importlib.metadata import version; print(version('avibe-os'))"],
        cwd=work_root,
        env=base_env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()
    if version_out != RELEASED_VERSION:
        raise SeedError(f"Expected released avibe-os {RELEASED_VERSION}, got {version_out!r}")

    subprocess.run(
        [
            str(py),
            "-I",
            "-c",
            (
                "import sys; from config.v2_config import V2Config; "
                "c = V2Config.default(); c.ui.setup_port = int(sys.argv[1]); "
                "c.setup_completed = True; c.save()"
            ),
            str(port),
        ],
        cwd=work_root,
        env=base_env,
        check=True,
        timeout=60,
    )

    subprocess.run(
        [str(py), "-I", "-m", "vibe", "start", "--no-open-browser"],
        cwd=work_root,
        env=base_env,
        check=True,
        timeout=180,
    )
    deadline = time.monotonic() + 90
    healthy = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                if resp.status == 200:
                    healthy = True
                    break
        except OSError:
            pass
        time.sleep(0.5)
    if not healthy:
        subprocess.run([str(py), "-I", "-m", "vibe", "stop"], cwd=work_root, env=base_env, check=False, timeout=60)
        raise SeedError("Released 3.2.11 service did not answer /health within 90s during seed")

    subprocess.run(
        [str(py), "-I", "-m", "vibe", "stop"],
        cwd=work_root,
        env=base_env,
        check=True,
        timeout=120,
    )

    lock_deadline = time.monotonic() + 30
    while time.monotonic() < lock_deadline:
        probe = subprocess.run(
            [
                str(py),
                "-I",
                "-c",
                "import json; from vibe.runtime import service_instance_lock_available; "
                "print(json.dumps(service_instance_lock_available(settle=False)))",
            ],
            cwd=work_root,
            env=base_env,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        free, _holder = json.loads(probe.stdout)
        if free:
            break
        time.sleep(0.5)
    else:
        raise SeedError("Released 3.2.11 service lock did not release after stop")

    subprocess.run(
        [str(py), "-I", str(Path(__file__).resolve()), "seed"],
        cwd=work_root,
        env=base_env,
        check=True,
        timeout=120,
    )
    return verify_pre_move_seed(avibe_home)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Seed a released 3.2.11 Avibe home with device data or inspect it read-only."
    )
    parser.add_argument("mode", choices=("seed", "summary", "verify"))
    args = parser.parse_args(argv)
    home = resolve_avibe_home()
    try:
        if args.mode == "seed":
            output = run_seed(home)
        elif args.mode == "summary":
            output = build_summary(home)
        else:
            output = verify_pre_move_seed(home)
    except SeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(output, sort_keys=True, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
