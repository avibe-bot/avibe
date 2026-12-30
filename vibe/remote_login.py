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
        "On a computer that is already bound it changes nothing. Avibe is started if it is\n"
        "not running. It asks at the terminal, so it runs by hand only; an SSH session works."
    ),
    "not_interactive": (
        "This command asks who may own this computer's Avibe, so it runs by hand only:\n"
        "in a terminal on this computer; an SSH session works. It does not run from an\n"
        "Agent, a Task, a script or a pipe. Nothing changed.\n"
        "Ask the user to run it there:\n" + COMMAND
    ),
    "starting": "Starting Avibe, so that the address opens.",
    "start_failed": (
        "This computer is bound, but Avibe did not start, so the address does not open\n"
        "yet. Start it with:\n"
        "  vibe start"
    ),
    "no_key": (
        "You no longer need a pairing key. Bind this computer by signing in instead:\n" + COMMAND
    ),
    "key_prompt": "If avibe.bot gave you a key, paste it (input hidden). Press Enter to stop: ",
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
    code = remote_rebind._link(context, after_reset=False)
    if code or remote_rebind.read_state()[0] != "bound" or cli._runtime_process_was_running():
        return code
    print()
    print(TEXT["starting"], flush=True)
    if cli._start_from_cli():
        print(TEXT["start_failed"], file=sys.stderr)
        return 1
    return 0
