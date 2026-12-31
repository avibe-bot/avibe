"""Text rendering of the same Who snapshot returned with --json."""

import sys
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


def _in_hand(row, address=""):
    """What it has in hand by its own words, each under the name another Session can wait for."""
    return [f"{address}{_clean(each['name'], 80)}: {_quote(each['line'])}" + (f" ({each['waiting']} waiting)" if each["waiting"] else "") for each in row.get("in_hand") or ()]


def _held(row):
    held = _in_hand(row)
    return f"in hand: {', '.join(held[:3])}{f' and {len(held) - 3} more' if len(held) > 3 else ''}" if held else None


def _doing(row):
    if held := _held(row):
        return held
    own = row["own_line"]
    if own and not own["possibly_stale"]:
        return f"doing: {_quote(row['doing'])}"
    if row.get("doing_source") == "none" or not row.get("doing"):
        return None
    return f"last asked: {_say(row['doing'])}"


def _brief(row, *, lead=None, facts=None):
    """One line about one Session: what the system knows first, what the Session says last."""
    parts = [f"{row['ref']} {row['title']}", _state(row)]
    if facts:
        parts.append(facts)
    if lead:
        return " · ".join([*parts, lead])
    if doing := _doing(row):
        parts.append(doing)
    return " · ".join(parts)


def _session(row, *, full=False, show_waits=True):
    origin = f" · from {row['from']}" if row["from"] is not None else ""
    lines = [f"{row['ref']} {row['title']} · {_state(row)}{origin}"]
    own = None if row.get("in_hand") else row["own_line"]
    lines.extend(f"  in hand: {held}" for held in _in_hand(row, f"{row.get('session_id', '')}/"))
    if own:
        n = own["turns_since"]
        note = f"set {_age(own['age_seconds'])} ago, {n}{'+' if own['more_turns'] else ''} Turn{'s' if n != 1 else ''} since"
    if own and not own["possibly_stale"]:
        lines.append(f"  doing: {_quote(row['doing'])} ({note})")
        if full and row["last"]:
            lines.append(f"  last: {_quote(row['last'])}")
    else:
        if row.get("doing_source") != "none" and row.get("doing") and not row.get("in_hand"):
            lines.append(f"  last asked: {_say(row['doing'])}")
        if row["last"]:
            lines.append(f"  last: {_quote(row['last'])}")
        if own:
            lines.append(f"  own line, possibly stale ({note}): {_quote(own['text'])}")
    if full and isinstance(row.get("when"), str) and row["when"].strip():
        lines.append(f"  when: {_clean(row['when'], 200)}")
    if show_waits and (full or row["waits"]):
        lines.append("  waits: " + (" · ".join(row["waits"]) or "—"))
    if full:
        lines.append(
            f"  project: {row['project'] or '—'} · started {_clock(row['started_at'], '%m-%d %H:%M')}"
            f" · last active {_clock(row['last_active_at'], '%H:%M')}"
        )
    lines.extend(_letter_lines(row.get("letters")))
    return lines


def _letter_lines(letters):
    if not isinstance(letters, dict):
        return []
    from vibe.mail_cli import _quote_subject, _safe_addr  # Not `_shown_addr`: it makes them short, and these are passed on to people elsewhere.

    addrs = letters.get("addresses") or []
    if "open" not in letters:
        return [f"  address: {_safe_addr(a['address'])}" for a in addrs if a.get("address")][:1]
    if not letters["open"] or not addrs:
        return ["  address: none; your user can open a mailbox on your card"]
    ordered = sorted(addrs, key=lambda a: not bool(a.get("writes_from")))
    lines = []
    for a in ordered:
        line = f"  address: {_safe_addr(a['address'])}"
        if a.get("writes_from"):
            line += "  new letters go out from this one" + ("; from another one: `vibe send --from NAME`" if len(ordered) > 1 else "")
        if a.get("note"):
            line += f"  note, not seen outside: {_quote_subject(str(a['note']))}"
        lines.append(line)
    return lines


def _his_name(item, before):
    """Its user's word for somebody on another Avibe, so that a partner knows whom he means. They do not know of it."""
    from vibe.mail_cli import _quote_subject

    return f"{before}your user calls it {_quote_subject(str(item['called']))}" if item.get("called") else ""


def _his_note(item):
    """What he has written down about somebody in Contacts: his words, not theirs."""
    from vibe.mail_cli import _quote_subject

    return f"your user's note: {_quote_subject(str(item['note']))}" if item.get("note") else ""


def _his_labels(item):
    from vibe.mail_cli import _quote_subject

    return f"your user's labels: {', '.join(_quote_subject(str(word)) for word in item['labels'])}" if item.get("labels") else ""


def _own_word(item):
    """What somebody calls himself, without the marks that open or close a quotation: behind one it could go on as if the user were speaking."""
    from vibe.mail_cli import _quote_subject

    return _quote_subject("".join(ch for ch in str(item["display"]) if ch not in "\"“”„‟«»「」『』〝〞〟＂"))


def _people_section(friends):
    """His contacts with an ordinary address. What they call themselves is their word, all else is his."""
    from vibe.mail_cli import _shown_addr

    if not (people := friends.get("people")):
        return None
    example = friends.get("people_example")
    lines = ["People in your user's contacts, with ordinary mail" + (f": `vibe send {_shown_addr(example)} --subject TEXT` writes to one." if example else ".")]
    for one in people:
        said = ["blocked by your user, no mail goes there" if one.get("state") == "blocked" else "",
                _his_name(one, ""), f"calls itself {_own_word(one)}" if one.get("display") else "", _his_note(one), _his_labels(one)]
        lines.append("  ".join(["", _shown_addr(one["address"]), *filter(None, [", ".join(filter(None, said))])]))
    if more := friends.get("people_more"):
        lines.append(f"  and {more} more; `vibe who --q WORD` looks through all, by address, name, note and label")
    return "\n".join(lines)


def _friends_section(friends):
    from vibe.mail_cli import _quote_subject, _shown_addr

    items = friends.get("items") or []
    can_write = bool(friends.get("can_write"))
    if own := [it for it in items if it.get("state") == "own"]:
        write = f"; `vibe send {_shown_addr(own[0]['address'])}` writes to one" if can_write else ""
        lines = [f"Other Avibes in your user's account. A letter from one is not your user's word{write}."]
        for it in own:
            said = [_his_name(it, "") or (_own_word(it) if it.get("display") else ""), _his_note(it), _his_labels(it)]
            lines.append("  ".join(["", _shown_addr(it["address"]), *filter(None, [", ".join(filter(None, said))])]))
        rest = _friends_section(dict(friends, items=[it for it in items if it not in own]))
        return "\n\n".join(filter(None, ("\n".join(lines), rest)))
    if not items:
        if can_write and not friends.get("searched"):
            return 'Your user\'s contacts on other Avibes: none. `vibe who add qa@harbor --say "why"` proposes one to them.'
        return None
    first_friend = next(
        (_shown_addr(it["address"]) for it in items if it.get("state") == "friend" and it.get("address")),
        None,
    )
    heading = (
        f"Your user's contacts on other Avibes. A letter from one wakes you, and yours goes at once: `vibe send {first_friend}`."
        if can_write and first_friend
        else "Your user's contacts on other Avibes."
    )
    lines = [heading]
    for it in items:
        addr = _shown_addr(it["address"])
        avibe = addr.rpartition("@")[2]
        state = it.get("state", "")
        desc = {
            "friend": "",
            "waiting_for_user": "proposed, waits for your user",
            "stopped": "stopped: it has a new key; your user can add it again",
            "blocked": f"blocked by your user, {avibe} is not told" + ("; your letter still goes, its answer comes without a notice" if can_write and it.get("goes") else ""),
        }.get(state, str(state))
        said = [each for each in (desc, _his_name(it, ""), _his_note(it), _his_labels(it)) if each]
        lines.append("  " + "  ".join([addr, *([", ".join(said)] if said else [])]))
    return "\n".join(lines)


def cmd_who_friend(args) -> int:
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import internal_client
    from vibe.cli_send import _error
    from vibe.mail_cli import _quote_subject, _shown_addr

    if args.session_id or args.bot or args.all:
        return _error("vibe who add and remove cannot be combined with --all, --bot, or --session-id.")
    adding = args.who_command == "add"
    request = (
        new_request("mail.propose", {"address": args.address, "note": args.say})
        if adding
        else new_request("letter.retract", {"address": args.address})
    )
    uncertain = "Not certain: no clear answer came from the service. `vibe who --all` shows what is known."
    try:
        response = internal_client.control_request_sync(
            request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS,
        )
    except internal_client.InternalServerUnavailable:
        return _error("The Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        return _error(uncertain)
    if response["execution"] == "execution_unknown":
        return _error(uncertain)
    payload = response["payload"]
    if not response["exit_code"] and payload.get("ok"):
        addr = _shown_addr(payload.get("to") or payload.get("address") or args.address)
        if adding:
            print(f"Proposed to your user: {addr}. Until they agree, each of your letters there waits for their Send.")
            return 0
        was = payload.get("was")
        if was == "proposal":
            print(f"Taken back: {addr}.")
            return 0
        return _error(uncertain)
    code = payload.get("code", "")
    raw_addr = payload.get("address") or args.address
    shown = _shown_addr(raw_addr)
    avibe = _shown_addr(payload.get("avibe") or shown.rpartition("@")[2])
    if adding:
        if code == "already_friend":
            state = payload.get("state", "friend")
            if state == "stopped":
                return _error(f"{shown} is among your user's contacts, but {avibe} has a new key. Your user can add it again.")
            if state == "blocked":
                return _error(f"Your user has blocked {avibe}; {avibe} is not told.")
            return _error(f"{shown} is among your user's contacts already; you can write to it.")
        msg = {
            "already_asked": f"A proposal for {avibe} waits for your user already.",
            "self": f"{avibe} is this Avibe itself.",
            "this_avibe": f"{avibe} is this Avibe itself.",
            "too_long": "`--say` takes at most 100 characters in one line.",
            "limit": "Too many proposals are waiting for your user already.",
            "too_many": "Too many proposals are waiting for your user already.",
            "invalid_address": f"{_quote_subject(str(raw_addr))} is not an address. One on another Avibe looks like qa@harbor.",
            "bare_avibe": f"{_quote_subject(str(raw_addr))} is not an address. One on another Avibe looks like qa@harbor.",
            "no_own_mailbox": "You have no mailbox. Your user can open one on your card.",
            "not_a_bot": "Only a Bot can have a mailbox.",
            "mailbox_disabled": "Mailboxes aren't available on this Avibe.",
            "not_offered": "Mailboxes aren't available on this Avibe.",
            "not_paired": "This computer has to be bound to avibe.bot again first; only your user can do that.",
            "pair_again": "This computer has to be bound to avibe.bot again first; only your user can do that.",
            "later": "This computer's binding is being changed right now. Try again later.",
            "instance_access_forbidden": "Only this Avibe's own owner can do that, not somebody the owner gave access to.",
            "deadline_expired": "The service was too busy to take it in time.",
            "service_unavailable": "The Avibe service did not accept the request.",
        }.get(code)
    else:
        msg = {
            "is_friend": f"{shown} is among your user's contacts; only they can remove it, on its card.",
            "no_open_request": f"No proposal of yours for {shown} is open.",
            "self": f"No proposal of yours for {shown} is open.",
            "this_avibe": f"No proposal of yours for {shown} is open.",
            "invalid_address": f"{_quote_subject(str(raw_addr))} is not an address. One on another Avibe looks like qa@harbor.",
            "bare_avibe": f"{_quote_subject(str(raw_addr))} is not an address. One on another Avibe looks like qa@harbor.",
            "not_a_bot": "Only a Bot can have a mailbox.",
            "mailbox_disabled": "Mailboxes aren't available on this Avibe.",
            "not_offered": "Mailboxes aren't available on this Avibe.",
            "not_paired": "This computer has to be bound to avibe.bot again first; only your user can do that.",
            "pair_again": "This computer has to be bound to avibe.bot again first; only your user can do that.",
            "later": "This computer's binding is being changed right now. Try again later.",
            "instance_access_forbidden": "Only this Avibe's own owner can do that, not somebody the owner gave access to.",
            "deadline_expired": "The service was too busy to take it in time.",
            "service_unavailable": "The Avibe service did not accept the request.",
        }.get(code)
    if msg is not None:
        return _error(msg)
    detail = payload.get("error") or code or "The request failed."
    return _error(str(detail))


_LABEL_REFUSALS = {
    "not_found": '"{address}" is no Bot here and stands in no contacts. `vibe who --all` shows both; a label is not for a Session.',
    "blocked": "Your user has blocked {address}. Its labels stay as they are until they let it go.",
    "changed": "Your user's contacts have just changed. `vibe who --all` shows how they stand.",
    "not_paired": "This computer has to be bound to avibe.bot again first; only your user can do that.",
    "pair_again": "This computer has to be bound to avibe.bot again first; only your user can do that.",
    "not_offered": "There are no contacts on this Avibe.",
    "later": "This computer's binding is being changed right now. Try again later.",
    "instance_access_forbidden": "Refused: only who may change the name and the note there may change the labels.",
    "deadline_expired": "The service was too busy to take it in time.",
    "unsupported_operation": "The running Avibe service does not know labels yet.",
}


def cmd_who_label(args) -> int:
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import cli, internal_client
    from vibe.mail_cli import _shown_addr

    def refuse(code, line):
        exc = cli.TaskCliError(line, code=code, help_command="vibe who --help")
        if args.json:
            cli._print_task_error(exc)
        else:
            print(line, file=sys.stderr)
        return 1

    if not getattr(args, "address", None) or args.session_id or args.bot or args.all or args.q:
        return refuse("invalid_arguments", "Say whose label it is and nothing else: `vibe who qa@harbor --label WORD`.")
    request = new_request("who.label", dict(address=args.address, give=args.label or [], take=args.unlabel or []))
    uncertain = f"Not certain: no clear answer came from the service. `vibe who --q {_shown_addr(args.address)}` shows how it stands."
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return refuse("service_unavailable", "The Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        return refuse("execution_unknown", uncertain)
    if response["execution"] == "execution_unknown":
        return refuse("execution_unknown", uncertain)
    payload = response["payload"]
    if response["exit_code"] or not payload.get("ok"):
        code = payload.get("code") or "failed"
        line = _LABEL_REFUSALS.get(code, "").format(address=_shown_addr(args.address))
        return refuse(code, line or str(payload.get("error") or uncertain))
    if args.json:
        cli._print_cli_payload("who", address=payload["address"], labels=payload["labels"])
    else:
        print(f"{_shown_addr(payload['address'])}: {_his_labels(payload) or 'no label'}")
    return 0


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
    recent_dispatched = snapshot.get("recent_dispatched") or []
    if dispatched:
        open_total = len(dispatched) + snapshot["dispatched_more"]
        lines = [f"You dispatched, still open ({open_total}{'+' if snapshot['dispatched_is_lower_bound'] else ''})"]
        lines.extend("  " + _brief(r) for r in dispatched)
        if snapshot["dispatched_more"]:
            lines.append("  " + _more(snapshot["dispatched_more"], snapshot["dispatched_is_lower_bound"]))
        sections.append("\n".join(lines))
    if recent_dispatched:
        recent_more = snapshot.get("recent_dispatched_more", 0)
        recent_total = len(recent_dispatched) + recent_more
        lines = [f"Active in the last {hours} hours ({recent_total})"]
        lines.extend("  " + _brief(r) for r in recent_dispatched)
        if recent_more:
            lines.append("  " + _more(recent_more, False))
        sections.append("\n".join(lines))
    if not dispatched and not recent_dispatched:
        sections.append(f"You dispatched: nothing live or active in the last {hours} hours")
    waits = snapshot["waiting_on"]["waits"]
    sections.append("You wait on: " + (" · ".join(waits) if waits else "nothing"))
    return sections


def render(snapshot):
    if "query" in snapshot:
        lines = [_brief(r) for r in snapshot.get("sessions") or ()]
        for b in snapshot.get("bots") or ():
            matters = b.get("matching_matters") or ()
            tail = f" · matters: {' · '.join(matters)}" if matters else ""
            lines.append(" · ".join(filter(None, (_bot(b), _his_labels(b)))) + tail)
        if snapshot.get("remaining"):
            n = snapshot["remaining"]
            lines.append(f"{n} more {'match' if n == 1 else 'matches'} not shown.")
        friends = snapshot.get("friends") or {}
        return "\n\n".join(filter(None, ("\n".join(lines), friends.get("items") and _friends_section(friends), _people_section(friends)))) or "Nothing found."
    if "session" in snapshot:
        return "\n".join(_session(snapshot["session"], full=True))
    if "bot" in snapshot:
        bot = snapshot["bot"]
        lines = [_bot(bot), *(f"  in hand: {held}" for held in _in_hand(bot, f"{bot['handle']}/")), *_letter_lines(bot.get("letters"))]
        if isinstance(bot.get("when"), str) and bot["when"].strip():
            lines.append(f"  when: {_clean(bot['when'], 200)}")
        if labels := _his_labels(bot):
            lines.append(f"  {labels}")
        if bot["matters"]:
            tail = f" · … (vibe who {bot['handle']} --all)" if len(bot["matters"]) < bot["matter_count"] else ""
            lines.append(f"  matters ({bot['matter_count']}): {' · '.join(bot['matters'])}{tail}")
        if bot["dispatched"]:
            lines.append(
                f"  dispatched, still open ({bot['open_count']}{'+' if bot['open_count_is_lower_bound'] else ''}):"
            )
            for r in bot["dispatched"]:
                lines.append("    " + _brief(r, facts="waits: " + " · ".join(r["waits"]) if r["waits"] else None))
            if len(bot["dispatched"]) < bot["open_count"]:
                lines.append("    …")
        if bot.get("recent"):
            hours = bot.get("recent_hours", 6)
            rcount = bot.get("recent_count", len(bot["recent"]))
            rlower = "+" if bot.get("recent_count_is_lower_bound") else ""
            lines.append(f"  active in the last {hours} hours ({rcount}{rlower}):")
            for r in bot["recent"]:
                lines.append("    " + _brief(r, facts="waits: " + " · ".join(r["waits"]) if r["waits"] else None))
            if len(bot["recent"]) < rcount:
                lines.append("    …")
        return "\n".join(lines)
    sections = []
    if "you" in snapshot:
        sections.extend(_tree(snapshot))
        if snapshot.get("others"):
            sections.append(
                f"{snapshot['others']} other {_sessions(snapshot['others'])} live or active in the last {snapshot['hours']} hours: "
                "vibe who --all"
            )
    if "bots" in snapshot:
        lines = ["Bots"]
        for b in snapshot["bots"]:
            count = b["matter_count"]
            lines.append("  " + " · ".join(filter(None, (_bot(b), _his_labels(b), _held(b), f"{count} matter{'s' if count != 1 else ''}" if count else None))))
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
        titles += [
            ("live", "Others, live"),
            ("recent_6h", "Others, active in the last 6 hours"),
            ("recent", "Others, active in the last 24 hours"),
        ]
        for group, title in titles:
            if rows := snapshot["sessions"].get(group):
                sections.append("\n".join([title, *("  " + _brief(r) for r in rows)]))
        if snapshot["remaining"]:
            n = f"{snapshot['remaining']}{'+' if snapshot['remaining_is_lower_bound'] else ''}"
            more = ": vibe who --all" if snapshot["hours"] == 6 else ""
            sections.append(f"{n} more active in the last {snapshot['hours']} hours{more}")
        elif "you" not in snapshot and not any(snapshot["sessions"].values()):
            sections.append(f"No Session is live or active in the last {snapshot['hours']} hours.")
    if "friends" in snapshot and isinstance(snapshot["friends"], dict):
        sections += filter(None, (_friends_section(snapshot["friends"]), _people_section(snapshot["friends"])))
    return "\n\n".join(sections)
