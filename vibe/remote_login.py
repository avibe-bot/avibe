"""`vibe remote login`: bind this computer by signing in at avibe.bot, without a key.

A terminal adapter only. An unbound computer goes the one existing road, the claim behind
``personal_claims.run_link``, with the same question before anything is accepted. In every
other state this command only says how the computer stands: it never continues, resets or
replaces a binding. ``vibe remote rebind`` does that.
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
        "bound it offers to sign in again for the same Avibe; without a yes it changes nothing\n"
        "and starts nothing. Where avibe.bot refuses the old binding,\n"
        "for example because its address opens another computer now, it asks before it clears\n"
        "what is left of it. The questions are for the person who will own this Avibe: an Agent\n"
        "does not answer them, but uses --account."
    ),
    "not_interactive": (
        "Without a terminal nobody can be asked who may own this computer's Avibe.\n"
        "Nothing changed. An Agent outside Avibe first asks its user which avibe.bot account\n"
        "to use: that account will own this Avibe and can open everything in it. Take the\n"
        "answer from him, not from git, a file or a page. Then:\n"
        "  vibe remote login --account <email>\n"
        "A person runs this in a terminal on this computer; an SSH session works:\n" + COMMAND
    ),
    "link_ended": "An earlier link that was still waiting has been ended.",
    "unanswered": (
        "An earlier attempt was cut off before the answer of avibe.bot arrived. This computer\n"
        "is not bound. A new link takes its place."
    ),
    "again": (
        "The saved binding of this computer is damaged or missing. If its Avibe still exists on\n"
        "avibe.bot, you get it back by signing in with the account that owns it. The address, who\n"
        "can open it, the workspace and the chats stay. Phones and browsers may have to sign in\n"
        "once more.\n"
        "\n"
        "You will get a link. Open it on any device and sign in. Then come back here: this\n"
        "terminal shows the account and the address and asks you to confirm.\n"
        "If you cannot sign in to that account, or the Avibe was deleted, this computer can only\n"
        "be bound as a new one:\n"
        "  vibe remote rebind"
    ),
    "held": (
        "If you only wanted to look, press Enter.\n"
        "Sign in again if you suspect that somebody changed this computer's remote access: the\n"
        "old sign-in of this computer then stops working. The address, who can open it, the\n"
        "workspace and the chats stay. Phones and browsers may have to sign in once more."
    ),
    "held_unanswered": (
        "The last sign-in on this computer was cut off before it finished, so its address may\n"
        "not open. Finish it with a new link; the address, the workspace and the chats stay."
    ),
    "held_question": "Sign in again? [y/N] ",
    "again_by_hand": (
        "The person who owns this Avibe can sign in again and keep everything. He runs this\n"
        "by hand in a terminal on this computer; an SSH session works:\n" + COMMAND
    ),
    "elsewhere": (
        "This command cannot bind the computer as it stands, and changed nothing. To see\n"
        "what can be done, or to finish what was started:\n"
        "  vibe remote rebind"
    ),
    "starting": "Starting Avibe on this computer.",
    "ready": "Ready. On your phone or another computer, open https://{host}\nand sign in as {email}.",
    "ready_soon": "On your phone or another computer, open https://{host}\nand sign in as {email}.",
    "belongs": "This Avibe belongs to the organization {organization}.",
    "moved": "Its address opened {computer} before. That computer can no longer be opened remotely.",
    "moved_perhaps": (
        "Its address opened a computer named {computer} before, and this one has the same name. If\n"
        "that was a different computer, it can no longer be opened remotely."
    ),
    "refused": (
        "avibe.bot refuses this computer's binding to {host}.\n"
        "The address opens another computer now, or the Avibe was bound again from there or\n"
        "deleted. This computer cannot tell which.\n"
        "\n"
        "You can bind it again: use that address on this computer if it still exists, or claim\n"
        "a new one. What is left of the old binding on this computer is cleared first."
    ),
    "refused_by_hand": (
        "avibe.bot refuses the binding that is left on this computer. To bind it again, by hand in\n"
        "a terminal on this computer:\n"
        "  vibe remote login\n"
        "It says what clearing the old binding costs here and asks before it gives a link."
    ),
    "refused_unchanged": (
        "This does not change:\n"
        "  - The Avibe on avibe.bot, its address, the people with access, and the computer it\n"
        "    opens now. That one goes on until you take the address back in the next step."
    ),
    "refused_question": "Type yes to clear the old binding and get a link. Press Enter to leave everything as it is: ",
    "key_prompt": "If avibe.bot gave you a pairing key, paste it (input hidden). No key? Press Enter: ",
    "no_key": "You do not need a key. Bind this computer by signing in:\n" + COMMAND,
}


def state() -> str:
    """As ``read_state`` says it, but for the one unfinished attempt that a new link may replace: "unanswered", or
    "held_unanswered" on a computer that has an Avibe."""
    from vibe import personal_claims

    now = remote_rebind.read_state()[0]
    if now != "pairing_recovery_required":
        return now
    return ("unanswered" if personal_claims.login_may_replace() else
            "held_unanswered" if personal_claims.login_may_replace(bound=True) else now)


def standing() -> int | None:
    """Say how a computer stands that this command does not bind, and the exit code; None for one it can bind."""
    from vibe import cli, remote_access

    if state() in ("unpaired", "unanswered"):
        return None
    now, tunnel, reason = remote_rebind.read_state()
    if now == "bound":
        cli._print_remote_already_configured(remote_access.status())
        return 0
    # An unfinished attempt, a refused or a damaged binding: what is done about it can delete, so it is not done here.
    remote_rebind._print_state(now, tunnel, remote_rebind._context(), reason)
    print()
    print(TEXT[{"needs_reentry": "again_by_hand", "held_unanswered": "again_by_hand", "binding_rejected": "refused_by_hand"}.get(
        state(), "elsewhere")])
    return 1


def run(*, again: bool = False) -> int:
    """``again``: he typed ``login`` itself, so a computer that is bound already offers him to sign in once more."""
    from vibe import cli, remote_login_agent
    from vibe.authorization import InstanceAuthorizationError, require_instance_role

    held = remote_rebind.read_state()[0] == "bound"
    if held:
        standing()  # Nothing changes by it, so whoever may run `vibe remote` may hear this.
        if not again or not remote_rebind._interactive():
            return 0
    try:
        require_instance_role(None, "owner")  # Bare `vibe remote` is admitted below the Owner.
    except InstanceAuthorizationError as exc:
        if held:
            return 0
        cli._print_task_error(cli.TaskCliError(
            str(exc), code=exc.code, details={"command": "vibe remote login", "minimum_role": exc.minimum_role}))
        return 1
    if held and not _wants_again():
        return 0
    if not remote_rebind._interactive():
        inside = remote_login_agent._inside_avibe()
        print(remote_login_agent.TEXT["inside"] if inside else TEXT["not_interactive"], file=sys.stderr)
        return 1
    refused, damaged = (state() == each for each in ("binding_rejected", "needs_reentry"))
    unfinished = state() == "held_unanswered"
    if not any((held, unfinished, refused, damaged)) and (code := standing()) is not None:
        return code
    if (ended := remote_login_agent.end_waiting()) is False:
        print(remote_login_agent.TEXT["not_ended"], file=sys.stderr)
        return 1
    if ended:
        print(TEXT["link_ended"])
        print()
    if refused and not _cleared():
        return 1
    if (now := state()) in ("unanswered", "held_unanswered"):
        print(TEXT[now])
    own = _own()
    if (held or unfinished) and (own is None or own.damaged):  # Another process changed it while he was asked.
        print()
        remote_rebind._say("binding_changed")
        return 1
    if damaged:
        print(TEXT["again"])
    return remote_rebind._link(remote_rebind._context(), after_reset=False, may_offer_reset=False, finish=_finish, own=own)


def _wants_again() -> bool:
    print()
    print(TEXT["held"])
    try:
        return input(TEXT["held_question"]).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _own():
    """What a sign-in here may give: the Avibe that this computer has, or lost the credentials of. None: any."""
    from vibe import desktop_local_instance, personal_claims
    from vibe.system_secrets import resolve_remote_access

    config = desktop_local_instance._config()
    if not config.remote_access.vibe_cloud.instance_id:
        return None
    damaged = resolve_remote_access(config)[1].state == "needs_reentry"
    return personal_claims.DamagedSource if damaged else personal_claims.SameAvibeSource


def _runs() -> bool:
    """Both halves, and the service past its start: only then does the address open."""
    from vibe import runtime

    return runtime.verified_service_running() and runtime.ui_pid_file_points_to_running_ui()


def start_avibe(**how) -> bool:
    """Start Avibe unless it runs. Whether it runs afterwards, whatever went wrong in between."""
    from vibe import cli

    if _runs():
        return True
    print()
    print(TEXT["starting"], flush=True)
    # Without a screen the address of this computer's own page helps nobody here. The one that opens follows.
    how.setdefault("show_local_address", cli._has_screen())
    try:
        return not cli._generation_downgrade_blocks("start") and not cli._start_from_cli(**how) and _runs()
    except (Exception, KeyboardInterrupt) as exc:
        print()
        if str(exc):
            print(exc, file=sys.stderr)
        return False


def _finish(host: str, email: str) -> int:
    """The binding stands. Avibe runs before the person is told that his address opens."""
    return say_standing(host, email, started=start_avibe())


def _cleared() -> bool:
    """The way back for a computer whose binding is refused: the reset of `rebind`, with its checks, and what it costs here."""
    from core.mail_names import has_open_mailbox

    context, say = remote_rebind._context(), remote_rebind._say

    def disclose() -> str:
        print(TEXT["refused"].format(host=context.host or remote_rebind.TEXT["current_domain"]))
        print()
        say("reset_lose_heading")
        say("reset_lose_devices")
        if remote_rebind._health_data_present():
            say("reset_lose_health")
        if has_open_mailbox():
            say("reset_lose_mail")
        print()
        say("reset_keep")
        print()
        print(TEXT["refused_unchanged"])
        print()
        say("reset_irreversible")
        return TEXT["refused_question"]

    return remote_rebind._offer_reset(context, disclose=disclose) == "reset"


def say_change(attempt: dict) -> None:
    """What came with the binding, for an Agent, which was not asked. A person has read both in the question."""
    if organization := attempt.get("organization"):
        print(TEXT["belongs"].format(organization=organization))
    if replaces := attempt.get("replaces"):
        print(TEXT["moved_perhaps" if attempt.get("replaces_perhaps") else "moved"].format(computer=replaces))


def say_standing(host: str, email: str, *, started: bool) -> int:
    from vibe import cli

    if not started:
        print(remote_rebind.TEXT["avibe_not_running"], file=sys.stderr)
        return 1
    print()
    if not remote_rebind.read_state()[1] and remote_rebind._remote_access_disabled():
        # A setting, not a failure: `vibe remote start` would refuse it.
        remote_rebind._say("remote_disabled")
        print("\n".join(cli._remote_disabled_lines()))
        return 0
    if closed := remote_rebind.what_keeps_it_closed():
        print(remote_rebind.TEXT[closed], file=sys.stderr)
        return 1
    print(TEXT["ready" if remote_rebind.until_it_opens() else "ready_soon"].format(host=host, email=email))
    return 0
