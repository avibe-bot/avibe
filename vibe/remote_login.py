"""`vibe remote login`: bind this computer by signing in at avibe.bot, without a key.

A terminal adapter only. An unbound computer goes the one existing road, the claim behind
``personal_claims.run_link``, with the same question before anything is accepted. Every
other state keeps the answer ``vibe remote rebind`` gives it; this command never resets or
replaces a binding.
"""
from __future__ import annotations

import sys

from vibe import remote_rebind

COMMAND = "  vibe remote login"

TEXT = {
    "help": "Bind this computer by signing in at avibe.bot (asks at the terminal)",
    "description": (
        "Bind this computer to an avibe.bot account and turn on remote access. It prints a\n"
        "link. Open it on any device, sign in and choose a name; this terminal then shows\n"
        "the account and the address and asks once. There is no key to copy.\n"
        "\n"
        "After binding, it starts Avibe if it is not running. On a computer that is already\n"
        "bound it changes nothing and starts nothing. It asks at the terminal, so it runs by\n"
        "hand only; an SSH session works."
    ),
    "not_interactive": (
        "This command asks who may own this computer's Avibe, so it runs by hand only:\n"
        "in a terminal on this computer; an SSH session works. It does not run from an\n"
        "Agent, a Task, a script or a pipe. Nothing changed.\n"
        "Ask the user to run it there:\n" + COMMAND
    ),
    "starting": "Starting Avibe on this computer.",
    "start_failed": (
        "This computer is bound, but Avibe did not start, so the address does not open\n"
        "yet. Start it with:\n"
        "  vibe start"
    ),
    "ready": "Ready. On your phone or another computer, open https://{host}\nand sign in as {email}.",
    "tunnel_not_running": (
        "The tunnel is not running yet, so the address does not open. Start it with:\n"
        "  vibe remote start"
    ),
    "key_prompt": "If avibe.bot gave you a pairing key, paste it (input hidden). No key? Press Enter: ",
    "no_key": "You do not need a key. Bind this computer by signing in:\n" + COMMAND,
}


def run() -> int:
    from vibe import cli, remote_access

    context, (state, tunnel, reason) = remote_rebind._context(), remote_rebind.read_state()
    if state == "bound":
        # Nothing is asked and nothing changes, so an Agent may hear this too.
        cli._print_remote_already_configured(remote_access.status())
        return 0
    if not remote_rebind._interactive():
        print(TEXT["not_interactive"], file=sys.stderr)
        return 1
    if state != "unpaired":
        # Unfinished, refused or damaged: said, and continued, in one place.
        return remote_rebind._from_state(context, state, tunnel, reason)
    return remote_rebind._link(context, after_reset=False, finish=_finish)


def _finish(host: str, email: str) -> int:
    """The binding stands. Avibe runs before the person is told that his address opens."""
    from vibe import cli, runtime

    # The address needs both halves; a start reuses the one that runs.
    if not (runtime.service_process_running() and runtime.ui_pid_file_points_to_running_ui()):
        print()
        print(TEXT["starting"], flush=True)
        if cli._start_from_cli():
            print(TEXT["start_failed"], file=sys.stderr)
            return 1
    print()
    if not remote_rebind.read_state()[1]:
        if remote_rebind._remote_access_disabled():
            # A setting, not a failure: `vibe remote start` would refuse it.
            remote_rebind._say("remote_disabled")
            print("\n".join(cli._remote_disabled_lines()))
            return 0
        print(TEXT["tunnel_not_running"], file=sys.stderr)
        return 1
    print(TEXT["ready"].format(host=host, email=email))
    return 0
