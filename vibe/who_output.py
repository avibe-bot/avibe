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


LINE_CUT = 240


def _clean(text, size=LINE_CUT):
    text = "".join(c if c.isprintable() else " " for c in str(text))
    text = " ".join(text.split())
    return text if len(text) <= size else text[: size - 1].rstrip() + "…"


def _say(text, size=100):
    return _quote(_clean(text, size).replace('"', "'").replace("「", "'").replace("」", "'"))


def _doing(row):
    own = row["own_line"]
    if own and not own["possibly_stale"]:
        return f"doing: {_quote(row['doing'])}"
    return f"doing: {row['doing']} (goal)"


def _brief(row, *, lead=None, facts=None):
    """One line about one Session: what the system knows first, what the Session says last."""
    parts = [f"{row['ref']} {row['title']}", _state(row)]
    if facts:
        parts.append(facts)
    if lead:
        return " · ".join([*parts, lead])
    parts.append(_doing(row))
    return " · ".join(parts)


def _session(row, *, full=False, show_waits=True):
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
    if show_waits and (full or row["waits"]):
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


def _sessions(n, lower=False):
    return "Session" if n == 1 and not lower else "Sessions"


def _more(n, lower):
    return f"+{n}{'+' if lower else ''} more {_sessions(n, lower)}"


def _tree(snapshot):
    hours = snapshot["hours"]
    sections = ["\n".join(_session(snapshot["you"], show_waits=False))]
    waiting = snapshot["waiting_on_you"]
    if waiting:
        total = len(waiting) + snapshot["waiting_on_you_more"]
        lines = [f"Waiting on you ({total}{'+' if snapshot['waiting_on_you_is_lower_bound'] else ''})"]
        for r in waiting:
            ask = r["ask"]
            said = f": {_say(ask['text'])}" if ask["text"] else ""
            lines.append("  " + _brief(r, lead=f"asked {_age(ask['age_seconds'])} ago{said}"))
        if snapshot["waiting_on_you_more"]:
            lines.append("  …")
        sections.append("\n".join(lines))
    else:
        sections.append("Waiting on you: nothing")
    dispatched = snapshot["dispatched"]
    if dispatched:
        lines = [f"You dispatched (live, or active in the last {hours} h)"]
        lines.extend("  " + _brief(r) for r in dispatched)
        if snapshot["dispatched_more"]:
            lines.append("  " + _more(snapshot["dispatched_more"], snapshot["dispatched_is_lower_bound"]))
        sections.append("\n".join(lines))
    else:
        sections.append(f"You dispatched: nothing live or active in the last {hours} h")
    waits = snapshot["waiting_on"]["waits"]
    sections.append("You wait on: " + (" · ".join(waits) if waits else "nothing"))
    return sections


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
                lines.append("    " + _brief(r, facts="waits: " + " · ".join(r["waits"]) if r["waits"] else None))
            if len(bot["dispatched"]) < bot["open_count"]:
                lines.append("    …")
        return "\n".join(lines)
    sections = []
    if "you" in snapshot:
        sections.extend(_tree(snapshot))
        if snapshot.get("others"):
            sections.append(
                f"{snapshot['others']} other {_sessions(snapshot['others'])} live or active in the last {snapshot['hours']} h: "
                "vibe who --all"
            )
    if "bots" in snapshot:
        lines = ["Bots"]
        for b in snapshot["bots"]:
            count = b["matter_count"]
            lines.append("  " + _bot(b) + (f" · {count} matter{'s' if count != 1 else ''}" if count else ""))
        sections.append("\n".join(lines))
    if "sessions" in snapshot:
        if "you" in snapshot:
            titles = [("yours", "In your Project, active in the last hour")]
        else:
            titles = [
                (
                    "yours",
                    "Yours (you dispatched it, it waits on you, or it is in your Project and active in the last hour)",
                )
            ]
        titles += [("live", "Others, live"), ("recent", "Others, active in the last 24 h")]
        for group, title in titles:
            if rows := snapshot["sessions"].get(group):
                sections.append("\n".join([title, *("  " + line for r in rows for line in _session(r))]))
        if snapshot["remaining"]:
            n = f"{snapshot['remaining']}{'+' if snapshot['remaining_is_lower_bound'] else ''}"
            more = ": vibe who --all" if snapshot["hours"] == 6 else ""
            sections.append(f"{n} more active in the last {snapshot['hours']} h{more}")
        elif "you" not in snapshot and not any(snapshot["sessions"].values()):
            sections.append(f"No Session is live or active in the last {snapshot['hours']} h.")
    return "\n\n".join(sections)
