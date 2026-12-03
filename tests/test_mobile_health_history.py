"""Synthetic-phone contracts beyond the shipped recent-only upload and daily read."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from core.mobile_health_contract import METRICS, MobileError
from storage import mobile_health_reads, mobile_store
from storage.mobile_store import MobileStore
from tests.test_mobile_health import clock, device_for, heart_manifest, paired_store, pair_device, upload_payload  # noqa: F401


@pytest.fixture
def store(tmp_path):
    return MobileStore(tmp_path / "private" / "mobile.sqlite3")


def window(start, days=1, *, seq=1, names=("steps", "sleep"), stream=None, complete=False, failed=None):
    first = datetime.fromisoformat(start)
    payload = upload_payload(day=start, seq=seq, names=names)
    dates = [(first + timedelta(days=i)).date().isoformat() for i in range(days)]
    payload["window"]["to"] = dates[-1]
    payload["items"] = [item for dt in dates for item in upload_payload(day=dt, names=names)["items"]
                        if item["metric"] != failed]
    if failed:
        payload["failures"] = [{"metric": failed, "at": payload["computed_at"], "code": "internal"}]
    if stream:
        payload["stream"] = stream
    if stream == "history":
        payload["complete"] = complete
    return payload


def test_recent_receipt_completes_connect_and_never_waits_for_or_loses_to_history(paired_store, monkeypatch):
    store = paired_store
    clock = [datetime(2026, 11, 18, tzinfo=timezone.utc)]
    monkeypatch.setattr(mobile_store, "_now", lambda: clock[0].isoformat())
    paired, request = pair_device(store)
    phone = device_for(store, paired)
    manifest = heart_manifest(["steps", "sleep"])
    assert store.manifest(phone, manifest)["health_history"] == {"version": 1, "from": None, "complete": False, "accepted_seq": 0}
    assert "history" not in store.status()
    # A legacy upload is still accepted, never used to infer a contiguous frontier.
    old = upload_payload(seq=1, day="2026-11-15", names=["sleep"], empty=True)
    assert set(store.upload(phone, old)) == {"received_at", "accepted_seq"}
    assert "history" not in store.read(["steps"], "2026-11-15", "2026-11-18", caller="test")
    claim, = store.claim(phone["id"], maximum=1)["requests"]
    result = {"outcome": "succeeded", "claim_token": claim["claim_token"], "result": {"metrics": {"steps": "ok", "sleep": "ok"}}}
    with pytest.raises(MobileError, match="incomplete_window"):
        store.result(phone, request["id"], result)
    store.upload(phone, window("2026-11-17", 2, seq=2, stream="recent"))
    assert store.result(phone, request["id"], result)["state"] == "succeeded"
    # History can promote a previously empty day to data.
    store.upload(phone, upload_payload(day="2026-11-15", names=["steps"], seq=3, empty=True))
    clock[0] += timedelta(seconds=2)
    refresh, _ = store.create_request("health.refresh", {"id": phone["instance_id"], "owner": phone["owner"]})
    claim, = store.claim(phone["id"], maximum=1)["requests"]
    result["claim_token"] = claim["claim_token"]
    upload = window("2026-11-15", 2, seq=99, stream="history", failed="sleep")
    ack = store.upload(phone, upload)
    assert ack["history"] == {"from": "2026-11-15", "complete": False}
    assert store.manifest(phone, manifest)["health_history"] == {"version": 1, "accepted_seq": 99, **ack["history"]}
    with pytest.raises(MobileError, match="stale_seq"):
        store.upload(phone, upload)
    with pytest.raises(MobileError, match="incomplete_window"):
        store.result(phone, refresh["id"], result)
    # History seq=99 must neither satisfy nor supersede foreground seq=4.
    correction = window("2026-11-16", 3, seq=4, stream="recent")
    correction["items"][0]["value"] = {"count": 4}
    before = store.read(["sleep", "steps"], "2026-11-14", "2026-11-16", caller="test")
    assert before["metrics"]["steps"]["items"][-1]["value"] == {"count": 987654321}
    assert [i.get("reason", i["availability"]) for i in before["metrics"]["sleep"]["items"]] == ["history_pending", "empty", "history_unreadable"]
    store.upload(phone, correction)
    assert store.result(phone, refresh["id"], result)["state"] == "succeeded"
    read = store.read(["steps"], "2026-11-15", "2026-11-16", caller="test")
    assert read["history"] == ack["history"]
    assert [i["value"] for i in read["metrics"]["steps"]["items"]] == [{"count": 987654321}, {"count": 4}]


def test_history_only_promotes_empty_rows_and_never_overwrites_existing_data(paired_store):
    store = paired_store
    phone = device_for(store, pair_device(store)[0])
    seed = window("2026-11-18", stream="recent")
    store.upload(phone, seed)
    recent = window("2026-11-15", 3, seq=2, stream="recent")
    for item in recent["items"]:
        if item["day"] == "2026-11-15":
            item.update(availability="empty", value=None)
        elif item["metric"] == "steps":
            item["value"] = {"count": 40}
    store.upload(phone, recent)
    older = window("2026-11-15", 3, stream="history")
    for item in older["items"]:
        if item["day"] == "2026-11-16":
            item.update(availability="empty", value=None)
        elif item["metric"] == "steps":
            item["value"] = {"count": 7}
    store.upload(phone, older)
    items = store.read(["steps"], "2026-11-15", "2026-11-17", caller="test")["metrics"]["steps"]["items"]
    assert [item["value"]["count"] for item in items] == [7, 40, 40]


def test_history_rejects_gaps_wrong_scope_and_locked_failures_without_advancing(paired_store):
    store = paired_store
    paired, _ = pair_device(store)
    phone = device_for(store, paired)
    with pytest.raises(MobileError, match="history_conflict"):
        store.upload(phone, window("2026-11-10", stream="history"))
    store.upload(phone, window("2026-11-11", 8, seq=1, stream="recent", failed="sleep"))
    assert "history" not in store.status()
    store.upload(phone, window("2026-11-11", 8, seq=2, stream="recent"))
    locked = window("2026-11-10", stream="history", failed="steps")
    locked["failures"][0]["code"] = "protected_data_unavailable"
    for payload, code in [
        (window("2026-11-10", 9, seq=3, stream="recent"), "invalid_payload"),
        (window("2026-10-11", 31, stream="history"), "invalid_payload"),
        (window("2026-11-09", stream="history"), "history_conflict"),
        (window("2026-11-10", stream="history", names=["steps"]), "unsupported_metric"),
        (locked, "invalid_payload"),
    ]:
        with pytest.raises(MobileError, match=code):
            store.upload(phone, payload)
    last = window("2026-10-12", 30, stream="history", complete=True, failed="sleep")
    assert store.upload(phone, last)["history"] == {"from": "2026-10-12", "complete": True}
    reply = store.read(["sleep"], "2026-10-11", "2026-11-11", caller="test", by="month")
    assert reply["history"] == store.status()["history"]
    october, november = reply["metrics"]["sleep"]["buckets"]
    assert (october["history_unreadable_days"], october["not_synced_days"], october["history_pending_days"]) == (20, 21, 0)
    assert november["history_unreadable_days"] == 10
    with pytest.raises(MobileError, match="history_conflict"):
        store.upload(phone, window("2026-10-11", seq=2, stream="history"))


def test_released_store_upgrade_completion_only_and_rollback_retire_cursor(store):
    paired, _ = pair_device(store)
    phone = device_for(store, paired)
    store.upload(phone, upload_payload())
    with store.transaction() as conn:
        conn.execute("DROP TRIGGER retire_health_history")
        conn.execute("DROP TABLE health_history_gaps")
        conn.execute("DROP TABLE health_history")
    upgraded = MobileStore(store.path)
    assert "history" not in upgraded.status()
    upgraded.upload(phone, window("2026-11-17", 2, seq=2, stream="recent"))
    done = {"stream": "history", "metrics": ["sleep", "steps"], "device_seq": 1, "complete": True}
    assert upgraded.upload(phone, done)["history"] == {"from": "2026-11-17", "complete": True}
    # Re-open with the released schema version, positional day writes, consent expansion and revoke SQL.
    with sqlite3.connect(store.path) as legacy:
        legacy.execute("PRAGMA foreign_keys=ON")
        assert legacy.execute("PRAGMA user_version").fetchone() == (2,)
        item = upload_payload(day="2026-11-01")["items"][0]
        legacy.execute("INSERT INTO health_days VALUES(?,?,?,?,?)", (phone["id"], "steps", item["day"], json.dumps(item), item["queried_at"]))
        legacy.execute("UPDATE devices SET metrics=? WHERE id=?", (json.dumps(list(METRICS)), phone["id"]))
    upgraded = MobileStore(store.path)
    assert "history" not in upgraded.status()
    assert upgraded.read(["steps"], item["day"], item["day"], caller="test")["metrics"]["steps"]["items"][0]["value"] == item["value"]
    # New cursor/gaps for the expanded scope. Rollback's ordinary end-link keeps
    # values but must remove metadata, even though it knows neither new table.
    phone = device_for(upgraded, paired)
    seed = window("2026-11-18", seq=3, names=METRICS, stream="recent")
    for value in seed["items"]:
        value.update(availability="empty", value=None)
    upgraded.upload(phone, seed)
    failed = window("2026-11-17", seq=1, names=METRICS, stream="history", failed="hrv")
    for value in failed["items"]:
        value.update(availability="empty", value=None)
    upgraded.upload(phone, failed)
    with sqlite3.connect(store.path) as legacy:
        legacy.execute("PRAGMA foreign_keys=ON")
        legacy.execute("UPDATE devices SET revoked_at=? WHERE id=?", (item["queried_at"], phone["id"]))
        assert legacy.execute("SELECT count(*) FROM health_history_gaps").fetchone() == (0,)
        assert legacy.execute("SELECT count(*) FROM health_history").fetchone() == (0,)
        assert legacy.execute("SELECT count(*) FROM health_days").fetchone()[0] > 0
    assert upgraded.revoke()["purged"]
    assert not upgraded.holds_health()


def test_summary_uses_one_snapshot_without_locking_reduction_or_auditing_refusal(paired_store, monkeypatch):
    store = paired_store
    phone = device_for(store, pair_device(store)[0])
    store.upload(phone, upload_payload())
    original = mobile_health_reads._bucket
    changes = iter([2, None, 3, 4, 5, "disconnect"])

    def concurrent_commit(*args):
        # A second SQLite connection, in the production journal mode: its commit
        # cannot complete here if the reducer still holds even a shared DB lock.
        change = next(changes)
        if change == "disconnect":
            store.revoke(device_id=phone["id"])
        elif change is not None:
            replacement = upload_payload(seq=change)
            replacement["items"][0]["value"] = {"count": change}
            store.upload(phone, replacement)
        return original(*args)

    monkeypatch.setattr(mobile_health_reads, "_bucket", concurrent_commit)
    args = (["steps"], "2026-11-01", "2026-11-18")
    fresh, = store.read(*args, by="month", caller="retried")["metrics"]["steps"]["buckets"]
    assert fresh["days_with_data"] == 1 and fresh["fields"]["count"]["sum"] == 2
    with pytest.raises(MobileError, match="health_read_changed"):
        store.read(*args, by="month", caller="overtaken_three_times")
    with pytest.raises(MobileError, match="not_connected"):
        store.read(*args, by="month", caller="refused")
    with store.transaction() as conn:
        assert [r[0] for r in conn.execute("SELECT caller FROM accesses WHERE operation='health.read' ORDER BY id")] == ["retried"]


def test_promotion_of_secondary_contributor_during_summary_cannot_release_or_audit_its_days(paired_store, monkeypatch, clock):
    store = paired_store
    first, req = pair_device(store, installation="legacy-a")
    old = device_for(store, first)
    store.upload(old, upload_payload())
    store.cancel_request(req["id"])
    clock[0] += timedelta(seconds=1)  # Active selection orders enrollments by creation time.
    second, _ = pair_device(store, installation="legacy-b", legacy_initial=True)
    assert store.active_device()["id"] == second["device_id"]
    args = (["steps"], "2026-11-18", "2026-11-18")
    assert store.read(*args, by="month", caller="before")["metrics"]["steps"]["buckets"][0]["fields"]["count"]["sum"] == 987654321
    reduce = mobile_health_reads._bucket

    def promote(*args):
        store.revoke_confirmed_pairing(old["id"], instance=old["instance_id"], owner=old["owner"],
                                       owner_subject="proven-subject", legacy_subject_proven=True)
        return reduce(*args)

    monkeypatch.setattr(mobile_health_reads, "_bucket", promote)
    with pytest.raises(MobileError, match="instance_eligibility_unavailable") as denied:
        store.read(*args, by="month", caller="after")
    assert denied.value.details == {"reason": "cloud_owner_subject_unsupported"}
    assert store.active_device()["id"] == second["device_id"]
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM accesses WHERE operation='health.read' AND caller='after'").fetchone()[0] == 0


def test_replacement_phone_progress_does_not_hide_retained_or_later_grouped_values(paired_store):
    store = paired_store
    paired, _ = pair_device(store)
    old = device_for(store, paired)
    store.upload(old, window("2025-12-31", stream="recent"))
    store.revoke(device_id=old["id"])
    phone = device_for(store, pair_device(store, installation="other")[0])
    assert "history" not in store.status()
    store.upload(phone, window("2026-01-02", stream="recent"))
    # The active phone's empty day loses to the old phone's populated day, in
    # both shapes; the winner selection must still use a bounded day range.
    store.upload(phone, upload_payload(seq=2, day="2025-12-31", empty=True))
    with store.transaction() as conn:
        # #4509 could store this original spelling alongside canonical days.
        item = upload_payload(day="2025-W52-3")["items"][0]
        conn.execute("INSERT INTO health_days VALUES(?,?,?,?,?)", (old["id"], "steps", item["day"], json.dumps(item), item["queried_at"]))
        plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + mobile_health_reads._WINNERS, (
            phone["id"], phone["instance_id"], phone["owner_subject"], phone["owner"], "steps", "2025-12-31", "2026-01-02"))]
        assert any("SEARCH h " in row and "device_id=? AND metric=? AND day>? AND day<?" in row for row in plan), plan
    args = (["steps"], "2025-12-31", "2026-01-02")
    read = store.read(*args, caller="test")
    assert read["history"] == {"from": "2026-01-02", "complete": False}
    assert [i.get("reason", i["availability"]) for i in read["metrics"]["steps"]["items"]] == ["ok", "history_pending", "ok"]
    bucket, = store.read(*args, caller="test", by="week")["metrics"]["steps"]["buckets"]
    assert (bucket["days_with_data"], bucket["history_pending_days"], bucket["fields"]["count"]["sum"]) == (2, 1, 1975308642)


def test_old_scope_history_arriving_during_consent_commit_cannot_advance_new_scope(paired_store, monkeypatch):
    from tests.test_mobile_health import IDENTITY

    store = paired_store
    paired, req = pair_device(store)
    phone = device_for(store, paired)
    store.upload(phone, window("2026-11-18", stream="recent"))
    store.cancel_request(req["id"])
    expansion, _ = store.create_request("health.connect", IDENTITY)
    pairing = store.issue_pairing(expansion["id"], IDENTITY)
    validated, finish = Event(), Event()
    validate = mobile_store.validate_upload

    def pause_after_validation(payload, **kwargs):
        result = validate(payload, **kwargs)
        validated.set()
        assert finish.wait(5)
        return result

    monkeypatch.setattr(mobile_store, "validate_upload", pause_after_validation)
    with ThreadPoolExecutor(max_workers=1) as pool:
        upload = pool.submit(store.upload, phone, window("2026-11-17", stream="history"))
        try:
            assert validated.wait(5)
            store.manifest(phone, heart_manifest(list(METRICS), request_id=expansion["id"], pairing_code=pairing["pairing_code"]))
        finally:
            finish.set()
        with pytest.raises(MobileError, match="unsupported_metric"):
            upload.result(timeout=5)
    assert "history" not in store.status()
    assert store.read(["steps"], "2026-11-17", "2026-11-17", caller="test")["metrics"]["steps"]["items"][0]["availability"] == "not_synced"


def test_actual_4509_store_roundtrip_when_release_source_is_available(tmp_path, monkeypatch):
    # Full-history acceptance check. Never fetch or use ambient installed code.
    # Shallow/source-only checkouts still run the SQL compatibility fixture above.
    repo = Path(__file__).resolve().parents[1]
    revision = "16539f2c85cee7fe51a89d62f4bac21616470746"
    if not (repo / ".git").exists() or not shutil.which("git") or subprocess.run(
        ["git", "cat-file", "-e", revision], cwd=repo, capture_output=True,
    ).returncode:
        pytest.skip("requires local #4509 Git object for released-code acceptance")

    def released(path):
        source = subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=repo)
        target = tmp_path / Path(path).name
        target.write_bytes(source)
        spec = importlib.util.spec_from_file_location(f"released_{target.stem}", target)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "core.mobile_health_contract", released("core/mobile_health_contract.py"))
        old_class = released("storage/mobile_store.py").MobileStore
    path = tmp_path / "private" / "mobile.sqlite3"
    old = old_class(path)
    paired, _ = pair_device(old)
    phone = device_for(old, paired)
    old.upload(phone, upload_payload(seq=1, day="2025-W52-3" if sys.version_info >= (3, 11) else "2025-12-24"))
    upgraded = MobileStore(path)
    upgraded.upload(phone, window("2026-01-02", seq=2, stream="recent"))
    upgraded.upload(phone, window("2026-01-01", stream="history", complete=True))
    old = old_class(path)
    args = (["steps"], "2025-12-31", "2026-01-01")
    assert old.read(*args, caller="test")["metrics"] == upgraded.read(*args, caller="test")["metrics"]
    old.upload(phone, upload_payload(seq=3, day="2026-01-01", empty=True))
    assert MobileStore(path).read(*args, caller="test")["metrics"]["steps"]["items"][-1]["availability"] == "empty"
    assert old.revoke()["purged"] and not MobileStore(path).holds_health()
    with upgraded.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM health_history").fetchone()


def test_year_summarizes_winning_days_not_missing_components_or_workout_samples(paired_store):
    store = paired_store
    paired, _ = pair_device(store, names=list(METRICS))
    phone = device_for(store, paired)
    payload = window("2024-02-28", 2, names=METRICS)
    for item in payload["items"]:
        leap = item["day"] == "2024-02-29"
        workout = {"activity": "walking", "duration_minutes": 15, "start_at": item["queried_at"], "end_at": item["queried_at"]}
        item["value"] = {
            "steps": {"count": 10 if leap else 0},
            "activity": {"exercise_minutes": 10, "active_energy_kcal": 70 if leap else 50},
            "workouts": {"workouts": [workout, workout] if leap else [workout]},
            "sleep": {"asleep_minutes": 120, "in_bed_minutes": 150 if leap else None,
                      "stages": None, "start_at": None, "end_at": None},
            "heart_rate": {"min_bpm": 60 if leap else 50, "average_bpm": 70 if leap else 80, "max_bpm": 90 if leap else 110},
            "resting_heart_rate": {"bpm": 50 if leap else 60}, "hrv": {"sdnn_ms": 40 if leap else 50},
        }[item["metric"]]
    store.upload(phone, payload)
    store.upload(phone, upload_payload(seq=2, day="2024-02-27", names=METRICS, empty=True))
    reply = store.read(list(METRICS), "2024-01-01", "2024-12-31", caller="summary-test", session_id="test", max_age=3600)
    assert reply["by"] == "month" and "history" not in reply
    february = {}
    for name, series in reply["metrics"].items():
        assert len(series["buckets"]) == 12 and "items" not in series and series["freshness"]["stale"]
        jan, feb = series["buckets"][:2]
        assert all(field["mean"] is None for field in jan["fields"].values())
        assert (feb["from"], feb["to"]) == ("2024-02-01", "2024-02-29")
        assert (feb["days_with_data"], feb["empty_days"], feb["not_synced_days"]) == (2, 1, 26)
        february[name] = feb["fields"]
    assert february["steps"]["count"] == {"sum": 10, "mean": 5, "min": 0, "max": 10, "days_with_data": 2}
    assert february["sleep"]["in_bed_minutes"] == {"sum": 150, "mean": 150, "min": 150, "max": 150, "days_with_data": 1}
    assert february["sleep"]["asleep_minutes"]["sum"] == 240
    assert february["workouts"]["duration_minutes"]["mean"] == 22.5 and february["workouts"]["count"]["sum"] == 3
    assert february["activity"]["active_energy_kcal"]["mean"] == 60 and february["activity"]["exercise_minutes"]["sum"] == 20
    assert february["heart_rate"]["bpm"] == {"mean": 75, "min": 50, "max": 110, "days_with_data": 2}
    assert february["resting_heart_rate"]["bpm"] == {"mean": 55, "min": 50, "max": 60, "days_with_data": 2}
    assert february["hrv"]["sdnn_ms"] == {"mean": 45, "min": 40, "max": 50, "days_with_data": 2}
    with store.transaction() as conn:
        [audit] = conn.execute("SELECT * FROM accesses WHERE caller='summary-test'").fetchall()
        assert (audit["operation"], audit["grouping"], audit["from_day"], audit["to_day"], audit["device_id"]) == (
            "health.read", "month", "2024-01-01", "2024-12-31", phone["id"])
        assert json.loads(audit["metrics"]) == list(METRICS) and "walking" not in str(dict(audit))
    weeks = store.read(["steps"], "2024-02-28", "2024-03-31", caller="test")
    assert weeks["by"] == "week"
    first = weeks["metrics"]["steps"]["buckets"][0]
    assert (first["from"], first["to"], first["fields"]["count"]["sum"]) == ("2024-02-28", "2024-03-03", 10)
    daily = store.read(["steps"], "2024-01-01", "2024-12-31", by="day", caller="test")
    assert daily["by"] == "day" and len(daily["metrics"]["steps"]["items"]) == 366
    for start, end, by in [("2024-01-01", "2025-01-01", "day"), ("2001-01-01", "2024-01-01", "month"),
                           ("2024-02-02", "2024-02-01", None), ("2024-02-02", "2024-02-02", "year")]:
        with pytest.raises(MobileError, match="invalid_period"):
            store.read(["steps"], start, end, by=by, caller="test")
