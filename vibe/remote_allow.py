"""``vibe remote allow``: confirm a new device at the terminal of the computer that runs Avibe.

For a server without a screen, and for whoever has no confirmed device at hand. It asks its question at the terminal and
runs by hand only: never for an Agent, a Task, a script or a pipe.
"""

from __future__ import annotations

from datetime import datetime
import sys
import time

TEXT = {
    "help": "Confirm a new device that waits to come in (asks at the terminal)",
    "description": (
        "Show the devices that signed in and wait for a yes, and answer for them one by one. It asks its questions "
        "at the terminal, so it runs by hand only: not from an Agent, a Task, a script or a pipe. An SSH session works."
    ),
    "not_interactive": "vibe remote allow asks its question at the terminal, so it runs by hand only. Run it yourself in a terminal; an SSH session works.",
    "unknown_terminal": "Open a new terminal window and run it there.",
    "not_bound": "Remote access is not set up on this computer, so no device can be waiting.",
    "off": "New devices do not need your confirmation: the switch under Settings > Devices is off.",
    "none": "No device is waiting.",
    "question": "Is this you? Type yes to let it in, no to refuse it, or press Enter to leave it waiting: ",
    "question_other": "It is signed in as {email}. Type yes to allow it, no to refuse it, or press Enter to leave it waiting: ",
    "yes": "It is let in.",
    "no": "It is refused.",
    "after_no": "Somebody is signing in with your account. At avibe.bot, under Account security, sign out other devices, then change how you sign in.",
    "expired": "This request has expired.",
    "gone": "This device is not waiting any more.",
    "left": "Left waiting.",
}


def _plain(text: str) -> str:
    """What comes from outside moves no cursor and writes no line of its own here."""
    return "".join(char for char in text if char.isprintable())


def _facts(row) -> str:
    when = datetime.fromtimestamp(row["first_at"]).strftime("%Y-%m-%d %H:%M")
    origin = " ".join(part for part in (row["country"], row["ip"]) if part)
    return f"\n  Device:  {_plain(row['display_name'] or 'Unknown device')}\n  Account: {_plain(row['email'])}\n  Time:    {when}" + (f"\n  From:    {origin}" if origin else "")


def remembered(config) -> dict | None:
    """Whom avibe.bot last named as this Avibe's owner. Nothing is asked."""
    from core.handlers.mobile_health import remembered_owner
    from core.mobile_health_contract import MobileError

    try:
        return remembered_owner(config)[0]
    except MobileError:
        return None


def run() -> int:
    from config.v2_config import V2Config
    from storage import device_guard
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from vibe.local_caller import CallerGone, agent_at_terminal
    from vibe.remote_access import device_binding, end_confirmed_device
    from vibe.remote_rebind import _interactive

    try:
        by_hand = _interactive() and not agent_at_terminal()
    except CallerGone:
        print(TEXT["unknown_terminal"], file=sys.stderr)
        return 1
    if not by_hand:
        print(TEXT["not_interactive"], file=sys.stderr)
        return 1
    config = V2Config.load()
    if not config.remote_access.vibe_cloud.is_runtime_paired():
        print(TEXT["not_bound"])
        return 1
    ensure_sqlite_state()
    binding, engine = device_binding(config), get_cached_sqlite_engine()
    named = remembered(config)
    with engine.connect() as conn:
        rows = device_guard.waiting(conn, binding, None, int(time.time()))
        on = device_guard.is_on(conn)
        nobody = device_guard.owner_of(conn) is None
        others = {row["key"] for row in rows if (named and not device_guard.is_named(row, named) if nobody else device_guard.of_another(conn, row["subject"]))}
    if not rows:
        print(TEXT["none" if on else "off"])
        return 0
    for row in rows:
        print(_facts(row))
        try:
            said = input(TEXT["question_other"].format(email=_plain(row["email"])) if row["key"] in others else TEXT["question"]).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if said not in ("yes", "no"):
            print(TEXT["left"])
            continue
        with engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            state = device_guard.answer(conn, binding=binding, key=row["key"], yes=said == "yes", by="host", device=None, actor="host",
                                        actor_subject=None, now=int(time.time()), named=named)
        if state == "end":  # Somebody let it in while the question stood here: the no wins.
            end_confirmed_device(config, binding, row["key"], actor="host")
            state = "no"
        print(TEXT[state])
        if state == "no" and row["key"] not in others:
            print(TEXT["after_no"])
    return 0


def waiting_count(config) -> int:
    """For ``vibe remote status``: how many wait. Zero where nothing can be read."""
    try:
        from storage import device_guard
        from storage.db import get_cached_sqlite_engine
        from vibe.remote_access import device_binding

        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            return len(device_guard.waiting(conn, device_binding(config), None, int(time.time())))
    except Exception:
        return 0
