"""``vibe device``: the user's devices and what each can do.

Agent-facing text lives here and only here: help, output shapes, state names and
the ``next`` line. The service behind it (``core.handlers.devices``) owns storage,
delivery and callbacks.

A capability is one ``Capability`` entry: its help, its verbs, and the ``next``
texts that only it knows. Adding one adds an entry; nothing else here changes.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from textwrap import dedent, fill
from typing import Callable

STATES = ("waiting_for_device", "waiting_for_user", "done", "declined", "failed", "expired", "canceled")
FINAL_STATES = frozenset(STATES[2:])

#: Seconds a command that needs the user waits by default before it returns.
DEFAULT_WAIT = 20.0
MAX_WAIT = 300.0

_DEVICE_HELP = "Device id from `vibe device list`; needed only when several devices can do it"
_WAIT_HELP = f"Waits up to S seconds while Avibe is open on the device (default {DEFAULT_WAIT:g})"


def _text(value: str) -> str:
    return dedent(value).strip("\n")


def _para(value: str) -> str:
    """A description, wrapped as argparse would (raw formatting keeps epilog layout)."""

    return fill(" ".join(value.split()), width=79)


def _add_device(parser) -> None:
    parser.add_argument("--device", metavar="ID", help=_DEVICE_HELP)


def _add_wait(parser, *, default: float = DEFAULT_WAIT) -> None:
    parser.add_argument("--wait", type=float, default=default, metavar="S", help=_WAIT_HELP)


def _add_request_id(parser, help_text: str = "Request id, such as dreq_81c4") -> None:
    parser.add_argument("request_id", metavar="ID", help=help_text)


@dataclass(frozen=True)
class Capability:
    name: str
    #: One line in ``vibe device --help``.
    summary: str
    #: Top of ``vibe device <name> --help``.
    description: str
    #: Examples and what only this capability's output means.
    epilog: str
    add_verbs: Callable[[argparse._SubParsersAction], None]
    #: ``next`` for this capability's request states, over ``REQUEST_NEXT``; an
    #: ``"<action>:<state>"`` key applies to one action only, and ``"<state>+notified"``
    #: when the device was sent a notification.
    request_next: dict[str, str] = field(default_factory=dict)
    #: ``next`` for errors only this capability raises, over ``ERROR_NEXT``.
    error_next: dict[str, str] = field(default_factory=dict)


# --- alarm and reminder -----------------------------------------------------------


def _timed_item(noun: str, *, app: str, example: str, at_help: str, title_help: str):
    def add_verbs(verbs) -> None:
        create = verbs.add_parser(
            "create",
            help=f"Ask the device to set {_article(noun)} {noun}; the user confirms it there",
            description=f"Ask the device to set {_article(noun)} {noun}. The user confirms it on the device.",
            epilog=_text(
                f"""
                The output echoes the resolved time and zone ("at", "time_zone"): say the
                date when you confirm it to the user. The {noun} is set only when state
                is done. If it is not done when this returns, this Session is called back
                once when the request ends. The same create again while it is unfinished
                returns the same request.

                Example:
                  {example}
                """
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
            error_help_command=f"vibe device {noun} create --help",
        )
        create.add_argument("--title", required=True, help=title_help)
        create.add_argument("--at", required=True, metavar="TIME", help=at_help)
        create.add_argument(
            "--time-zone", metavar="ZONE", help="Read an --at without offset in this zone, e.g. Europe/London"
        )
        _add_device(create)
        _add_wait(create)

        listing = verbs.add_parser(
            "list",
            help=f"{noun.capitalize()}s Avibe set that are waiting or set, from any conversation",
            description=_para(
                f"{noun.capitalize()}s Avibe set on the device, from any conversation. state: pending (the user "
                "has not confirmed), set, canceling, or unknown (the device did not report back; do not "
                f"say it is set or gone). {noun.capitalize()}s set before Avibe recorded which device made "
                f"them are not listed; the user deletes those in {app} on the device."
            ),
            error_help_command=f"vibe device {noun} list --help",
        )
        _add_device(listing)

        cancel = verbs.add_parser(
            "cancel",
            help=f"Remove {_article(noun)} {noun} Avibe set, or withdraw it before it is confirmed",
            description=_para(
                f"Remove {_article(noun)} {noun} Avibe set, or withdraw it before the user confirms it. It is "
                "removed only when the state is done; until the device receives the cancel it stays set."
            ),
            error_help_command=f"vibe device {noun} cancel --help",
        )
        _add_request_id(cancel, f"Id from `vibe device {noun} list` or create, such as dreq_81c4")
        _add_wait(cancel)

    return add_verbs


def _article(noun: str) -> str:
    return "an" if noun[:1] in "aeiou" else "a"


_TIMED_REQUEST_NEXT = {
    "waiting_for_device": (
        "Ask the user to open Avibe on {device} and confirm. "
        "This Session is called back when it ends; it is not set yet."
    ),
    "waiting_for_device+notified": (
        "{device} was sent a notification; the user taps it and confirms. "
        "This Session is called back when it ends; it is not set yet."
    ),
    "waiting_for_user": "The user confirms on {device}. This Session is called back when it ends; it is not set yet.",
    "declined": "The user declined on {device}. Do not ask again unless they bring it up.",
    "cancel:waiting_for_device": (
        "It stays set until {device} receives the cancel. This Session is called back when it ends."
    ),
}

def _untracked(noun: str, app: str) -> str:
    return (
        f"Avibe has no record of that {noun}. Check `vibe device {noun} list`; if the one the user means is "
        f"not there, it was most likely set before Avibe could track it: say so plainly, and that they delete "
        f"it in {app} on their phone."
    )


ALARM = Capability(
    name="alarm",
    summary="Alarms that ring at a time",
    description=_para(
        "Alarms in the Clock app on the user's device. An alarm rings at a time; the user confirms each one."
    ),
    epilog=_text(
        """
        Something to do at a time is a reminder (vibe device reminder --help).

        Examples:
          vibe device alarm create --title 'Wake up' --at 2026-12-01T07:00
          vibe device alarm list
          vibe device alarm cancel dreq_81c4
        """
    ),
    add_verbs=_timed_item(
        "alarm",
        app="Clock",
        example="vibe device alarm create --title 'Wake up' --at 2026-12-01T07:00",
        at_help="When it rings: 2026-12-01T07:00 (device time) or 2026-12-01T07:00+08:00",
        title_help="Label shown when it rings",
    ),
    request_next=_TIMED_REQUEST_NEXT,
    error_next={"item_not_found": _untracked("alarm", "Clock")},
)

REMINDER = Capability(
    name="reminder",
    summary="Reminders: something to do, shown at a time",
    description=_para(
        "Reminders in the Reminders app on the user's device: something to do, shown at a time. "
        "The user confirms each one."
    ),
    epilog=_text(
        """
        Something that has to ring, such as waking up, is an alarm
        (vibe device alarm --help).

        Examples:
          vibe device reminder create --title 'Collect the parcel' --at 2026-12-01T19:00
          vibe device reminder list
          vibe device reminder cancel dreq_81c4
        """
    ),
    add_verbs=_timed_item(
        "reminder",
        app="Reminders",
        example="vibe device reminder create --title 'Collect the parcel' --at 2026-12-01T19:00",
        at_help="When it is due: 2026-12-01T19:00 (device time) or 2026-12-01T19:00+08:00",
        title_help="What to do, as the user will read it",
    ),
    request_next=_TIMED_REQUEST_NEXT,
    error_next={"item_not_found": _untracked("reminder", "Reminders")},
)


# --- health -----------------------------------------------------------------------

HEALTH_METRICS = ("steps", "activity", "workouts", "sleep", "heart_rate", "resting_heart_rate", "hrv")


def _health_verbs(verbs) -> None:
    verbs.add_parser(
        "status",
        help="Connection, allowed metrics, last sync and history reach",
        description=_para(
            "Whether Health is connected, which metrics the user allowed, when each last synced, and "
            "history: {from, complete}. Days before history.from are still arriving while complete is false; "
            "complete means the iPhone reached the oldest data Health gave it."
        ),
        error_help_command="vibe device health status --help",
    )

    read = verbs.add_parser(
        "read",
        help="Read daily data already synced to this instance",
        description=_para("Read Health data already synced to this instance. Days follow the iPhone's time zone."),
        epilog=_text(
            """
            Each day has an availability:
              ok          values present
              empty       no samples. Not zero and not a refusal: iOS hides refused
                          access, so do not ask again because data is empty.
              not_synced  nothing received for that day. reason history_pending:
                          still arriving. history_unreadable: the iPhone could
                          not read it and it will not come.
            A null value or sleep part is missing data, never zero. An empty day never
            replaces a stored day: if the user turns off read access in iOS, earlier
            days stay and new days are empty; a day deleted in Apple Health stays here
            until disconnect --erase.
            heart_rate: min_bpm, average_bpm, max_bpm. resting_heart_rate: bpm, the
            day's latest estimate. hrv: sdnn_ms, mean SDNN (not RMSSD). Without an
            Apple Watch, heart data is usually empty.
            Say how old the data is (queried_at).

            Examples:
              vibe device health read --metric sleep,steps --period last7d
              vibe device health read --metric steps --period today --refresh
              vibe device health read --metric resting_heart_rate --from 2026-01-01 --to 2026-11-29 --by month
            """
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe device health read --help",
    )
    read.add_argument(
        "--metric", default=",".join(HEALTH_METRICS), help="Comma-separated: " + ", ".join(HEALTH_METRICS)
    )
    window = read.add_mutually_exclusive_group()
    window.add_argument("--period", choices=("today", "yesterday", "last7d", "last30d"), help="Default today")
    window.add_argument("--from", dest="from_day", metavar="DAY", help="First day, 2026-11-01 (with --to)")
    read.add_argument("--to", dest="to_day", metavar="DAY", help="Last day, inclusive")
    read.add_argument(
        "--by",
        choices=("day", "week", "month"),
        help="Default: day up to 30 days, week up to 90, month beyond. Week and month give sum, mean, min, "
        "max and days with data; the output names the grouping",
    )
    read.add_argument("--max-age", metavar="AGE", help="Mark data older than this stale, e.g. 6h")
    read.add_argument("--refresh", action="store_true", help="Ask the iPhone for newer data first")
    read.add_argument(
        "--wait", type=float, default=DEFAULT_WAIT, metavar="S",
        help=f"With --refresh: waits up to S seconds while Avibe is open on the iPhone (default {DEFAULT_WAIT:g})",
    )

    connect = verbs.add_parser(
        "connect",
        help="Ask the user to connect Health on the iPhone",
        description=_para(
            "Ask the user to connect Health. They approve in Avibe on the iPhone, then choose in iOS "
            "which data to share. It covers every metric not yet connected; asking again while one is "
            "open returns that request."
        ),
        error_help_command="vibe device health connect --help",
    )
    _add_device(connect)
    _add_wait(connect)

    disconnect = verbs.add_parser(
        "disconnect",
        help="Stop syncing from the iPhone; the data stays",
        description=_para(
            "Stop syncing Health from the iPhone, the same as turning Health off for it in Settings > "
            "Devices. The data on this instance stays, with no age limit, across a new or signed-out iPhone."
        ),
        error_help_command="vibe device health disconnect --help",
    )
    _add_device(disconnect)
    disconnect.add_argument(
        "--erase",
        action="store_true",
        help="Instead stop every iPhone and delete the Health data stored on this instance (the Health app "
        "keeps its own). Only when the user asks to delete it or confirms that. Not with --device",
    )


HEALTH = Capability(
    name="health",
    summary="Health data synced from the iPhone",
    description=_para("Health data synced from the user's iPhone to this instance: " + ", ".join(HEALTH_METRICS) + "."),
    epilog=_text(
        """
        Reads use data already on this instance and do not wake the phone unless
        you pass --refresh.

        Examples:
          vibe device health status
          vibe device health read --metric sleep,steps --period last7d
          vibe device health connect
          vibe device health disconnect   # stops syncing; the data stays
        """
    ),
    add_verbs=_health_verbs,
    request_next={
        "waiting_for_user": (
            "The user approves on {device}, then chooses in iOS what to share. "
            "This Session is called back when it ends."
        ),
        "refresh:waiting_for_device": (
            "{device} has not sent newer data yet. Use the data returned and say how old it is (queried_at)."
        ),
    },
    error_next={
        "erase_is_all_devices": (
            "--erase stops every iPhone and deletes the Health data on this instance, so it takes no --device. "
            "To stop one iPhone and keep the data, run `vibe device health disconnect --device ID`."
        ),
        "health_read_changed": (
            "Run the same read again. If the user is waiting, say that Health history is still arriving on "
            "this instance; nothing failed."
        ),
        "not_connected": "Health is not connected. Run `vibe device health connect`; the user approves on the iPhone.",
        "confirmation_required": (
            "Some metrics are not connected yet. Run `vibe device health connect`; the others keep syncing."
        ),
        "owner_unverified": (
            "Avibe cannot verify the instance owner right now. Stored data is kept; try again later."
        ),
        "reconnect_required": (
            "Health has to be reconnected, which deletes the Health data on this instance. Ask the user first; "
            "if they agree, run `vibe device health disconnect --erase`, then `vibe device health connect`."
        ),
    },
)


#: Every capability, in the order ``vibe device --help`` lists them.
CAPABILITIES: tuple[Capability, ...] = (ALARM, REMINDER, HEALTH)


# --- shared next texts ------------------------------------------------------------

REQUEST_NEXT = {
    "waiting_for_device": (
        "{device} has not received it yet. This Session is called back when it ends; it has not happened yet."
    ),
    "waiting_for_user": "The user answers on {device}. This Session is called back when it ends.",
    "failed": "It did not happen ({reason}). Tell the user; do not try another device or a Task instead.",
    "expired": "Nobody answered in time. Tell the user; ask again only if they want.",
}

#: Why a signed-in iPhone cannot take requests yet (docs/plans/device-channel.md,
#: "Unlinked instance"): a device ``reason`` in ``vibe device list`` or an error code.
LINK_NEXT = {
    "device_not_linked": (
        "Ask the user to open this instance once in Avibe on {device} (and to update the App if it asks)."
    ),
    "link_exists": (
        "An older connection of {device} is still registered here. Ask the user to sign {device} out under "
        "Settings > Devices on this instance, then open this instance in Avibe on {device} again."
    ),
}

#: ``reason`` values whose ``next`` says more than the state's.
REASON_NEXT = {
    **LINK_NEXT,
    "app_update_required": "Tell the user to update the Avibe App on {device}, then ask again.",
    "update_required": "Tell the user to update the Avibe App on {device}.",
    "permission_denied": "iOS does not allow Avibe this on {device}. The user can allow it in iOS Settings > Avibe.",
}

ERROR_NEXT = {
    **LINK_NEXT,
    "device_required": "Several devices can do this: {candidates}. Ask the user which one, then add --device ID.",
    "device_unavailable": (
        "That device cannot do this. Run `vibe device list` and tell the user what it shows; do not pick "
        "another device yourself."
    ),
    "no_device": (
        "No device of the user can do this. To add an iPhone, the user installs the Avibe App and signs in "
        "to this instance."
    ),
    "capability_off": "It is switched off for {device} in Settings > Devices. Tell the user; only they can turn it on.",
    "device_not_found": "No device {device_id}. Run `vibe device list`.",
    "request_not_found": "No request {request_id}. Run `vibe device {capability} list`.",
    "invalid_time": "Use a time like 2026-12-01T07:00 (device time) or 2026-12-01T07:00+08:00.",
    "time_in_past": "{at} ({time_zone}) has passed. Check the date with the user.",
    "service_unavailable": "Avibe is not running, so nothing was sent. Tell the user.",
}


def next_for_request(capability: Capability | None, request: dict) -> str | None:
    """The ``next`` line for one request, or None when its state needs none."""

    state = request.get("state")
    reason = request.get("reason")
    own = capability.request_next if capability else {}
    action = str(request.get("operation", "")).rpartition(".")[2]
    template = (
        REASON_NEXT.get(reason)
        or own.get(f"{action}:{state}")
        or (request.get("notified") and own.get(f"{state}+notified"))
        or own.get(state)
        or REQUEST_NEXT.get(state)
    )
    if template is None:
        return None
    return template.format_map(_Fields(request))


def next_for_error(capability: Capability | None, code: str, fields: dict) -> str:
    own = capability.error_next if capability else {}
    template = own.get(code) or ERROR_NEXT.get(code) or "Run `vibe device list`."
    return template.format_map(_Fields(fields))


def refuse_combination(args) -> dict | None:
    """Refusals the parser cannot express with a useful ``next``; None when the arguments stand."""

    if getattr(args, "device_command", None) == "health" and getattr(args, "device_verb", None) == "disconnect":
        if args.erase and args.device:
            return error_payload("erase_is_all_devices", next_for_error(HEALTH, "erase_is_all_devices", {}))
    return None


def success_payload(kind: str, body: dict) -> dict:
    """The standard ``vibe`` envelope around one result."""

    return {"schema_version": 1, "ok": True, "kind": kind, **body}


def error_payload(code: str, next_text: str, **facts) -> dict:
    """The standard error envelope; ``next`` takes the place of a hint."""

    return {
        "schema_version": 1, "ok": False, "kind": "error", "code": code, "next": next_text,
        **{key: value for key, value in facts.items() if value is not None},
    }


class _Fields(dict):
    def __missing__(self, key):
        if key == "device":
            return "the device"
        if key == "candidates":
            return "see `vibe device list`"
        return key


# --- parser -----------------------------------------------------------------------

_ROOT_EPILOG = _text(
    """
    A command that needs the device returns a request. Its state goes from
    waiting_for_device and waiting_for_user to done, declined, failed, expired
    or canceled. Only done means it happened. If it has not ended when the
    command returns, this Session is called back once when it does. Every state
    that is not final, and every error, has "next": the command to run or what
    to tell the user. `vibe device alarm --help` (or reminder, health) explains
    that capability.

    Examples:
      vibe device list
      vibe device alarm list
      vibe device request show dreq_81c4
    """
)

_LIST_EPILOG = _text(
    """
    capabilities: ready; needs_permission (the user has to allow it on the
    device); not_connected (run the command in "next"); off (switched off in
    Settings > Devices; only the user can turn it on). A capability a device
    does not have is not listed.
    reach: live (Avibe is open there; a request arrives within a second), push
    (the user gets a notification), none (the user has to open Avibe there).
    """
)


def add_device_parser(subparsers) -> None:
    root = subparsers.add_parser(
        "device",
        help="The user's devices: alarms, reminders, health data",
        description="The user's devices and what each can do, as in Settings > Devices.",
        epilog=_ROOT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe device --help",
    )
    names = ("list", *(capability.name for capability in CAPABILITIES), "request")
    commands = root.add_subparsers(dest="device_command", metavar="{" + ",".join(names) + "}")
    commands.required = True
    commands.add_parser(
        "list",
        help="Devices and the state of each capability; start here",
        description="The user's devices and the state of each capability.",
        epilog=_LIST_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe device list --help",
    )
    for capability in CAPABILITIES:
        parser = commands.add_parser(
            capability.name,
            help=capability.summary,
            description=capability.description,
            epilog=capability.epilog,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            error_help_command=f"vibe device {capability.name} --help",
        )
        verbs = parser.add_subparsers(dest="device_verb", metavar="VERB")
        verbs.required = True
        capability.add_verbs(verbs)

    request = commands.add_parser(
        "request",
        help="Follow a request another command returned",
        description="Follow a request another command returned.",
        error_help_command="vibe device request --help",
    )
    verbs = request.add_subparsers(dest="device_verb", metavar="{show,wait,cancel}")
    verbs.required = True
    _add_request_id(verbs.add_parser("show", help="Show its current state"))
    wait = verbs.add_parser("wait", help="Wait for it to end")
    _add_request_id(wait)
    wait.add_argument("--wait", type=float, default=30.0, metavar="S", help="Seconds to wait (default 30)")
    _add_request_id(
        verbs.add_parser(
            "cancel",
            help="Withdraw it before it ends; a set alarm or reminder is removed with its own cancel",
        )
    )


def leaf_paths(parser_class) -> list[tuple[str, ...]]:
    """Every ``vibe device`` command path, for the CLI's role-floor table."""

    root = parser_class(add_help=False)
    add_device_parser(root.add_subparsers())
    paths = []

    def walk(parser, path):
        actions = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        if not actions:
            paths.append(path)
        for action in actions:
            for name, child in action.choices.items():
                walk(child, (*path, name))

    walk(root, ())
    return paths


# --- removed commands -------------------------------------------------------------

#: Removed in the release that added ``vibe device``; drop after one release.
_REMOVED = {
    "schedule": (
        "`vibe schedule` was removed. Use `vibe device alarm create --title 'Wake up' --at 2026-12-01T07:00` "
        "or `vibe device reminder create ...`; `vibe device alarm list` shows what is set."
    ),
    "mobile": (
        "`vibe mobile` was removed. Use `vibe device health read|status|connect|disconnect` (revoke is now "
        "`disconnect --erase`) and `vibe device request show|wait ID`."
    ),
}


def removed_command_error(argv: list[str]) -> dict | None:
    """The one-line error a removed top-level command prints, or None."""

    message = _REMOVED.get(argv[0]) if argv else None
    return None if message is None else error_payload("command_removed", message)
