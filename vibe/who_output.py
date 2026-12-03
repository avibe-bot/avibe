"""Text rendering of the same Who snapshot returned with --json."""

from datetime import datetime


def _age(seconds):
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 48 * 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _clock(value, fmt):
    if not value:
        return "—"
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime(fmt)


def _quote(text):
    if any("\u3400" <= c <= "\u9fff" for c in text):
        return f"「{text}」"
    return f'"{text}"'


def _state(row):
    return "queued" if row["state"] == "queued" else f"{row['state']} {_age(row['state_age_seconds'])}"


def _session(row, *, full=False):
    origin = f" · from {row['from']}" if row["from"] is not None else ""
    lines = [f"{row['ref']} {row['title']} · {_state(row)}{origin}"]
    own = row["own_line"]
    if own:
        n = own["turns_since"]
        note = f"set {_age(own['age_seconds'])} ago, {n}{'+' if own['more_turns'] else ''} Turn{'s' if n != 1 else ''} since"
    if own and not own["possibly_stale"]:
        lines.append(f"  doing: {_quote(row['doing'])} ({note})")
        if full and row["last"]:
            lines.append(f"  last: {_quote(row['last'])}")
    else:
        last = f" · last: {_quote(row['last'])}" if row["last"] else ""
        lines.append(f"  doing: {row['doing']} (goal){last}")
        if own:
            lines.append(f"  own line, possibly stale ({note}): {_quote(own['text'])}")
    if full or row["waits"]:
        lines.append("  waits: " + (" · ".join(row["waits"]) or "—"))
    if full:
        lines.append(
            f"  project: {row['project'] or '—'} · started {_clock(row['started_at'], '%m-%d %H:%M')}"
            f" · last active {_clock(row['last_active_at'], '%H:%M')}"
        )
    return lines


def _bot(row):
    # A Bot "works"; a Session "runs" (the decided text). JSON keeps one state vocabulary.
    shown = {**row, "state": "working" if row["state"] == "running" else row["state"]}
    return f"{row['ref']} {row['name']} · {_state(shown)}"


def render(snapshot):
    if "session" in snapshot:
        return "\n".join(_session(snapshot["session"], full=True))
    if "bot" in snapshot:
        bot = snapshot["bot"]
        lines = [_bot(bot)]
        if bot["matters"]:
            tail = f" · … (vibe who --bot {bot['handle']} --all)" if len(bot["matters"]) < bot["matter_count"] else ""
            lines.append(f"  matters ({bot['matter_count']}): {' · '.join(bot['matters'])}{tail}")
        if bot["dispatched"]:
            lines.append(
                f"  dispatched, still open ({bot['open_count']}{'+' if bot['open_count_is_lower_bound'] else ''}):"
            )
            for r in bot["dispatched"]:
                waits = " · waits: " + " · ".join(r["waits"]) if r["waits"] else ""
                lines.append(f"    {r['ref']} {r['title']} · {_state(r)}{waits}")
            if len(bot["dispatched"]) < bot["open_count"]:
                lines.append("    …")
        return "\n".join(lines)
    sections = []
    if snapshot["bots"]:
        lines = ["Bots"]
        for b in snapshot["bots"]:
            count = b["matter_count"]
            lines.append("  " + _bot(b) + (f" · {count} matter{'s' if count != 1 else ''}" if count else ""))
        sections.append("\n".join(lines))
    for group, title in [
        ("yours", "Yours (you dispatched it, it waits on you, or it is in your Project and active in the last hour)"),
        ("live", "Others, live"),
        ("recent", "Others, active in the last 24 h"),
    ]:
        if rows := snapshot["sessions"].get(group):
            sections.append("\n".join([title, *("  " + line for r in rows for line in _session(r))]))
    if snapshot["remaining"]:
        n = f"{snapshot['remaining']}{'+' if snapshot['remaining_is_lower_bound'] else ''}"
        more = ": vibe who --all" if snapshot["hours"] == 6 else ""
        sections.append(f"{n} more active in the last {snapshot['hours']} h{more}")
    elif not any(snapshot["sessions"].values()):
        sections.append(f"No Session is live or active in the last {snapshot['hours']} h.")
    return "\n\n".join(sections)
