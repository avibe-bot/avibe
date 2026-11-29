"""Read the owner's winning calendar days, then reduce them locally without retaining raw workout lists."""

from calendar import monthrange
from datetime import datetime, timedelta
import json
import math

from core.mobile_health_contract import MobileError


def grouping(by, length):
    selected = ("day" if length <= 30 else "week" if length <= 90 else "month") if by is None else by
    if selected not in ("day", "week", "month") or not 1 <= length <= (366 if selected == "day" else 3660):
        raise MobileError("invalid_period")
    return selected


_FIELDS = {
    "steps": ("count",), "workouts": ("count", "duration_minutes"),
    "activity": ("exercise_minutes", "active_energy_kcal"), "sleep": ("asleep_minutes", "in_bed_minutes"),
    "heart_rate": ("bpm",), "resting_heart_rate": ("bpm",), "hrv": ("sdnn_ms",),
}
_ADDITIVE = {"steps", "activity", "workouts", "sleep"}


def _bucket(name, dates, items):
    # At most one month's scalar contributions, no samples or timestamps in the result.
    values = {key: [] for key in _FIELDS[name]}
    counts = dict(days_with_data=0, empty_days=0, not_synced_days=0, history_pending_days=0, history_unreadable_days=0)
    for item in items:
        availability = item["availability"]
        if availability != "ok":
            counts[f"{availability}_days"] += 1
            if reason := item.get("reason"):
                counts[f"{reason}_days"] += 1
            continue
        counts["days_with_data"] += 1
        value = item["value"]
        if name == "workouts":
            workouts = value["workouts"]
            value = {"count": len(workouts), "duration_minutes": sum(w["duration_minutes"] for w in workouts)}
        for key, daily in values.items():
            if name == "heart_rate":
                daily.append((value["min_bpm"], value["average_bpm"], value["max_bpm"]))
            elif value[key] is not None:
                daily.append((value[key], value[key], value[key]))
    fields = {}
    for key, daily in values.items():
        count = len(daily)
        low, means, high = zip(*daily) if daily else ((), (), ())
        try:
            # Divide before adding for rates: their sum need not fit in a float.
            mean = math.fsum(v / count for v in means) if daily else None
            stats = {"days_with_data": count, "mean": mean, "min": min(low, default=None), "max": max(high, default=None)}
            if name in _ADDITIVE:
                stats["sum"] = sum(means) if daily else None
            if any(isinstance(v, float) and not math.isfinite(v) for v in stats.values()):
                raise OverflowError
        except OverflowError:
            raise MobileError("summary_overflow") from None
        fields[key] = stats
    return {"from": dates[0].isoformat(), "to": dates[-1].isoformat(), **counts, "fields": fields}


def read_metric(conn, device, name, first, last, by, history, max_age, now):
    # Rank only rowids, not health JSON, in the SQLite sorter. Read the winning
    # payloads once in date order; don't materialize a decade of workouts in RAM.
    rows = iter(conn.execute(
        "WITH ranked AS (SELECT h.rowid AS rid,h.day,ROW_NUMBER() OVER (PARTITION BY h.day "
        "ORDER BY h.device_id=? DESC,h.received_at DESC,h.device_id) AS rank "
        "FROM devices d JOIN health_days h ON h.device_id=d.id "
        "WHERE d.instance_id=? AND d.owner_subject IS ? AND (d.owner_subject IS NOT NULL OR d.owner=?) "
        "AND h.metric=? AND h.day BETWEEN ? AND ?) "
        "SELECT day,rid FROM ranked WHERE rank=1 ORDER BY day",
        (device["id"], device["instance_id"], device["owner_subject"], device["owner"], name, first.isoformat(), last.isoformat()),
    ))
    row = next(rows, None)
    confirmed = name in json.loads(device["metrics"])
    zone = json.loads(device["manifest"] or "{}").get("timezone")
    gaps = {r[0] for r in conn.execute("SELECT day FROM health_history_gaps WHERE device_id=? AND metric=? "
                                       "AND day BETWEEN ? AND ?", (device["id"], name, first.isoformat(), last.isoformat()))} if history else set()
    oldest = oldest_text = None
    missing = False

    def item_for(dt):
        nonlocal row, oldest, oldest_text, missing
        key = dt.isoformat()
        if row and row[0] == key:
            raw, received = conn.execute("SELECT item,received_at FROM health_days WHERE rowid=?", (row[1],)).fetchone()
            item = {**json.loads(raw), "received_at": received}
            row = next(rows, None)
            stamp = datetime.fromisoformat(item["queried_at"].replace("Z", "+00:00"))
            if oldest is None or stamp < oldest:
                oldest, oldest_text = stamp, item["queried_at"]
            return item
        missing = True
        item = {"day": key, "timezone": zone, "availability": "not_synced", "closed": False, "value": None,
                "latest_sample_end_at": None, "queried_at": None, "received_at": None}
        if key in gaps:
            item["reason"] = "history_unreadable"
        elif history and confirmed and not history["complete"] and key < history["from"]:
            item["reason"] = "history_pending"
        return item

    length = (last - first).days + 1
    if by == "day":
        result = {"items": [item_for(first + timedelta(days=i)) for i in range(length)]}
    else:
        buckets = []
        offset = 0
        while offset < length:
            start = first + timedelta(days=offset)
            remaining = 7 - start.weekday() if by == "week" else monthrange(start.year, start.month)[1] - start.day + 1
            dates = [start + timedelta(days=i) for i in range(min(remaining, length - offset))]
            buckets.append(_bucket(name, dates, map(item_for, dates)))
            offset += len(dates)
        result = {"buckets": buckets}
    freshness = {"queried_at": oldest_text}
    if max_age is not None:
        freshness["stale"] = missing or oldest is None or (now - oldest).total_seconds() > max_age
    return {**result, "freshness": freshness, "confirmation_required": not confirmed}
