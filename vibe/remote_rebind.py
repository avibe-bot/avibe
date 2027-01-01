"""`vibe remote rebind`: bind this computer's remote access again, at a terminal.

This is the terminal adapter only. It reads the local binding state, explains
the browser path, and calls the two entry points the backend hands to an
interactive caller: ``binding_reset.reset_interactively`` and
``personal_claims.run_link``. Those functions own every admission check; this
module adds no authority and no alternate route to either of them.

Nothing here prints or logs an installation id, a device key, a callback
proof or the reset confirmation. The only remote values shown are the link to
open and the account and domain avibe.bot reports for the person to accept.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
import re
import sys
import time
from textwrap import indent
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from vibe.personal_claims import SameAvibeSource

COMMAND = "  vibe remote rebind"
#: The link step leaves an unbound computer: its way on is the command that binds one.
LOGIN = "  vibe remote login"

TEXT = {
    "not_interactive": (
        "This command asks questions and changes which Avibe this computer is bound to.\n"
        "It does not run from an Agent, a Task, a script or a pipe.\n"
        "An Agent tells its user what he can do himself:\n"
        "  - at this computer: open Avibe and go to Devices\n"
        "  - run the same command by hand in a terminal on this computer; an SSH session works\n"
        "Nothing changed."
    ),
    "heading": "Remote access on this computer",
    "line_domain": "  Address: {url}",
    "line_binding": "  Binding: {state}",
    "line_tunnel_running": "  Tunnel:  running",
    "line_tunnel_stopped": "  Tunnel:  stopped",
    "rejected_note": (
        "avibe.bot has refused this computer's binding at least twice in a row.\n"
        "This Avibe may have been deleted on avibe.bot, or bound again from another\n"
        "computer. This computer cannot tell why."
    ),
    "rejected_tunnel_note": "The tunnel is still running. That does not mean the binding is accepted.",
    "config_unreadable": (
        "Avibe could not read its settings file cleanly, and will not change the\n"
        "binding on top of that. Nothing changed.\n"
        "Run this, fix what it reports, then run vibe remote rebind again:\n"
        "  vibe doctor"
    ),
    "two_ways": "There are two ways to bind this computer again.",
    "way_browser_title": "1. Bind remote access again",
    "way_browser_body": (
        "For the Avibe this computer is bound to now. It is done in a browser that\n"
        "opens Avibe at this computer's own address, on the Devices page.\n"
        "On a server with no browser, forward the port from your own computer:\n"
        "    ssh -L {port}:127.0.0.1:{port} <user>@<this-server>\n"
        "then open http://127.0.0.1:{port} there and go to Devices."
    ),
    "way_login_title": "1. Sign in again",
    "way_login_body": (
        "For the Avibe this computer is bound to now. The address, who can open it, the\n"
        "workspace and the chats stay. Phones and browsers have to sign in once more:\n"
        "  vibe remote login"
    ),
    "way_login_refused_body": (
        "This says first what clearing the old binding costs here, and asks. If the Avibe still\n"
        "exists, you can use its address on this computer again:\n"
        "  vibe remote login"
    ),
    "way_browser_effects": (
        "After binding again, devices that are signed in reconnect by themselves.\n"
        "Pages open on this computer are not affected.\n"
        "It does not change the tunnel credential."
    ),
    # Product's sentences. Keep the wording: this one where binding again is
    # explained, ``copied_warning_reset`` where the reset is confirmed.
    "copied_warning": (
        "If someone may have copied this computer's Avibe data as a whole, delete this\n"
        "Avibe at avibe.bot, bind it again, then take your name back."
    ),
    "copied_warning_reset": (
        "If someone may have copied this computer's Avibe data as a whole, also delete\n"
        "the old Avibe at avibe.bot: until then, whoever holds the copy can still use it."
    ),
    "way_new_title": "2. Bind as a new computer",
    "damaged_note": (
        "The record of this computer's binding is damaged, so it cannot be bound again\n"
        "as it is. It can be bound as a new computer."
    ),
    "needs_reentry_again": (
        "The saved binding of this computer is damaged or missing. To get the same Avibe back, do\n"
        "not go on here: press Enter at the question below, then run\n"
        "  vibe remote login\n"
        "\n"
        "Go on here only if you cannot sign in to the account that owns it, or if that Avibe was\n"
        "deleted. This computer is then bound as a new one."
    ),
    "again_other": (
        "What was confirmed at avibe.bot is not the Avibe this computer had, so nothing on this\n"
        "computer changed. If you made a new Avibe there, it stays there without a computer.\n"
        "To try again, sign in with the account that owns the old one:\n"
        "  vibe remote login\n"
        "If the old Avibe no longer exists, bind this computer as a new one:\n"
        "  vibe remote rebind"
    ),
    "again_other_account": (
        "The Avibe this computer had is not under {email}. Nothing changed. Sign in with the\n"
        "account that owns it:\n"
        "  vibe remote login"
    ),
    "held_replaces": (
        "avibe.bot lists the computer at this address as {computer}. If that is a different\n"
        "computer, it can no longer be opened remotely once you accept.\n"
    ),
    "held_confirm": (
        "avibe.bot reports that this request was approved by:\n"
        "  Account: {email}\n"
        "  Address: {host}\n"
        "{more}This account owns this computer's Avibe and can open everything in it from\n"
        "anywhere. If the account or the address is not what you expect, answer no."
    ),
    "held_link_question": "Sign this computer in again with this account? [y/N] ",
    "held_unchanged": "Nothing changed. This computer stays bound as it was.",
    "held_unfinished": (
        "Not finished. The earlier sign-in is still open, and until it is finished this\n"
        "computer's address may not open. To finish it:\n" + LOGIN
    ),
    "sign_in_unavailable": "avibe.bot does not offer this sign-in at the moment. Nothing changed on this computer.",
    "held_stopped_after_accept": (
        "Stopped after you accepted, so this computer's address may not open. To see where it\n"
        "stands, and to go on:\n" + LOGIN
    ),
    "held_reply_lost": (
        "The reply from avibe.bot did not arrive whole after you accepted. This computer's\n"
        "address may not open until you sign in once more:\n" + LOGIN
    ),
    "again_health": (
        "On your iPhone, connect Health once more. The Health data already on this computer stays."
    ),
    "stale_attempt_note": "Binding as a new computer clears that record.",
    "reset_title": "Bind as a new computer",
    "reset_intro": (
        "This computer forgets the Avibe it is bound to. After that it can be bound as a\n"
        "new computer, to any account."
    ),
    "reset_intro_unbound": (
        "This computer is not bound now. It forgets what is left on it from earlier\n"
        "bindings, and can then be bound as a new computer, to any account."
    ),
    "reset_lose_way_back": (
        "  - If this computer was bound to an Avibe before, its address and the people with\n"
        "    access to it do not come back by themselves. If that Avibe still exists, its owner\n"
        "    can choose its address again through the link that follows."
    ),
    "reset_lose_heading": "You lose:",
    "reset_lose_access": "  - Remote access through {host} stops at once.",
    "reset_lose_devices": (
        "  - Every device signed in from elsewhere is signed out, and notifications to\n"
        "    those devices stop."
    ),
    "reset_lose_people": (
        "  - Everyone you gave access to can no longer open this computer. If you take the old\n"
        "    address back in the next step, they can again. A new address starts with its owner\n"
        "    only."
    ),
    "reset_lose_links": "  - Every link already sent (Show Pages, files) stops working.",
    "reset_lose_health": "  - Health data already synced is deleted; connect Health again on the iPhone.",
    "reset_lose_mail": (
        "  - Every mailbox on this Avibe closes, and friends have to be added again.\n"
        "    Letters already here stay; those still on their way to it are lost."
    ),
    "reset_lose_name": (
        "  - {host} no longer opens this computer. How to take the address back is shown\n"
        "    after this step."
    ),
    "current_domain": "the current domain",
    "reset_keep": (
        "You keep:\n"
        "  - Everything on this computer: sessions, files, Agents and settings.\n"
        "    Pages open on this computer keep working."
    ),
    "reset_unchanged": (
        "This does not change:\n"
        "  - The Avibe on avibe.bot is not deleted. If it still exists it keeps its\n"
        "    name, and it can no longer reach this computer. If it belongs to another\n"
        "    account, that account is not told.\n"
        "  - No credential is changed: not the tunnel credential, not model keys, not\n"
        "    the Vault."
    ),
    "reset_unchanged_unbound": (
        "This does not change:\n"
        "  - Nothing on avibe.bot is deleted. An Avibe this computer was bound to\n"
        "    before keeps its name, and its account is not told.\n"
        "  - No credential is changed: not the tunnel credential, not model keys, not\n"
        "    the Vault."
    ),
    "reset_irreversible": "This cannot be undone.",
    "reset_question": "Type yes to bind as a new computer. Press Enter to leave everything as it is: ",
    "reset_declined": "Nothing changed. This computer's binding is as it was.",
    "reset_done": "Done. This computer is no longer bound to any Avibe. Everything on it is as it was.",
    "reset_changed": (
        "This computer's binding changed while you were answering, so nothing was reset.\n"
        "To see where it stands now:\n" + COMMAND
    ),
    "busy": (
        "Another change to this computer's binding or domain is running. Nothing changed.\n"
        "When it has finished, run:\n" + COMMAND
    ),
    "reset_unfinished": (
        "The reset started and did not finish. Remote access on this computer stays off\n"
        "until it does. To continue it:\n" + COMMAND
    ),
    "reset_failed": (
        "The reset could not start. Nothing changed. To try again:\n" + COMMAND + "\n"
        "(code: {code})"
    ),
    "recovery_required": (
        "The last attempt may have completed on avibe.bot, but this computer has not\n"
        "finished saving it. Do not start another one.\n"
        "To continue that same attempt:\n" + COMMAND
    ),
    "link_intro": (
        "Connect this computer to your avibe.bot account (\"bind\" it), so that you can\n"
        "open its Avibe from your phone or another computer.\n"
        "\n"
        "You will get a link. Open it on any device, sign in and choose a name. Then come\n"
        "back here: this terminal shows the account and the address and asks you to confirm.\n"
        "Nothing is bound before that."
    ),
    "link_show": (
        "Open this link on your phone or any other device, within 15 minutes:\n"
        "  {url}\n"
        "If you type it, keep the capital letters.\n"
        "Waiting for you to finish there. Ctrl+C stops."
    ),
    "link_confirm": (
        "avibe.bot reports that this request was approved by:\n"
        "  Account: {email}\n"
        "  Address: {host}\n"
        "{more}"
        "This account becomes the owner of this computer's Avibe and can open\n"
        "everything in it from anywhere. If the account or the address is not what you\n"
        "expect, answer no."
    ),
    "link_organization": (
        "  Organization: {organization}\n"
        "Administrators of the organization see this Avibe in the Console and can delete\n"
        "it. They can open it only if you give access to them or to a group: they decide\n"
        "who is in a group.\n"
    ),
    "link_replaces": (
        "This address opens {computer} now. Once this computer is bound, {computer}\n"
        "can no longer be opened remotely. Its conversations and files stay on it.\n"
    ),
    "link_replaces_perhaps": (
        "This address opens a computer named {computer} now, and this one has the same name. If\n"
        "that is a different computer, it can no longer be opened remotely once this one is\n"
        "bound. Its conversations and files stay on it.\n"
    ),
    "link_shared": (
        "Other people can already open this Avibe. They will be able to open this computer\n"
        "and see what is in it.\n"
    ),
    "link_question": "Bind this computer to this account at this address? [y/N] ",
    "link_accepted": (
        "Binding this computer and starting the tunnel. The first time, this also\n"
        "downloads the tunnel program."
    ),
    "bound": "Bound. This computer's Avibe is at https://{host}, owned by {email}.",
    "bound_sign_in": "Sign in at that address on your other devices.",
    "tunnel_wait": "Checking the connection, up to 20 seconds.",
    "address_wait": "Waiting for your address to answer, up to 45 seconds.",
    "address_soon": (
        "This computer is connected, but its address has not answered from here yet. That can\n"
        "take a minute or two. If you see an error page there, wait a little and load it again."
    ),
    "avibe_not_running": (
        "This computer is bound, but Avibe is not running yet, so the address does not\n"
        "open. Start it with:\n"
        "  vibe start"
    ),
    "avibe_not_answering": (
        "This computer is bound and Avibe is running, but it has not answered yet, so the\n"
        "address may not open. To look again, run:\n"
        "  vibe remote status"
    ),
    "tunnel_not_running": (
        "This computer is bound, but its tunnel is not running, so the address does not open.\n"
        "Start it with:\n"
        "  vibe remote start"
    ),
    "tunnel_not_connected": (
        "This computer is bound, but its address does not open yet: it has no connection to\n"
        "Cloudflare, the service that leads visitors to it. It keeps trying. To look again, run:\n"
        "  vibe remote status\n"
        "If this lasts more than a few minutes, a firewall may be blocking outgoing port 7844\n"
        "(TCP and UDP)."
    ),
    "remote_disabled": "Remote access is disabled in this computer's settings and stays disabled.",
    "link_declined": "Not bound: the answer was not yes, so nothing was bound. To try again:\n" + LOGIN,
    "link_stopped": "Stopped. Nothing was bound; this computer is not bound. To continue:\n" + LOGIN,
    "link_stopped_after_accept": (
        "Stopped after you accepted. This computer is not bound. avibe.bot may have\n"
        "recorded the request. Run this and approve once more:\n" + LOGIN
    ),
    "link_expired": "The link expired before it was approved. Nothing was bound. For a new link:\n" + LOGIN,
    "already_bound": "This computer is already bound. Nothing changed.",
    "name_back": (
        "Taking the old address back\n"
        "\n"
        "If the old Avibe still exists on avibe.bot, you can use {old} on this\n"
        "computer. Open the link below, signed in with the account that owns that Avibe. Do not\n"
        "type a new name: below the name field, choose to use an address you already have. The\n"
        "people with access to it keep it. If the address opens another computer now, that\n"
        "computer can no longer be opened remotely once this one is bound.\n"
        "If the old Avibe was deleted, its name is kept for 30 days for the account that had it.\n"
        "Choose it when avibe.bot asks for a name; it is not guaranteed."
    ),
    "old_name": "the old address",
    "name_back_pointer": "Had another address before? See \"Taking the old address back\" in: vibe remote rebind --help",
    "refused_active": (
        "avibe.bot refused: that Avibe is running on another computer that was active in\n"
        "the last 15 minutes. Nothing was bound.\n"
        "To use its address on this computer: quit Avibe on that computer, wait 15 minutes\n"
        "and try again.\n"
        "If you cannot reach that computer, run vibe remote login here and choose to use\n"
        "an address you already have. The people with access keep it."
    ),
    "refused_loopback": (
        "avibe.bot refused: this computer has been bound before, and a computer like\n"
        "that is bound from a browser at its own address, not through a link.\n"
        "Nothing was bound.\n"
        "Use the browser on this computer, or from another computer through SSH port\n"
        "forwarding:\n"
        "    ssh -L {port}:127.0.0.1:{port} <user>@<this-server>\n"
        "then open http://127.0.0.1:{port} there, go to Devices and turn on remote\n"
        "access."
    ),
    "offer_new": "If you cannot do that, this computer can be bound as a new computer instead.",
    "new_elsewhere": (
        "If you cannot do that, this computer can be bound as a new computer. This shows\n"
        "what that costs, and asks first:\n" + COMMAND
    ),
    "bound_stopped": (
        "Stopped before Avibe and its tunnel were started, so the address may not open\n"
        "yet. Start them with:\n"
        "  vibe start\n"
        "  vibe remote start"
    ),
    "unreachable": (
        "avibe.bot could not be reached, so nothing was bound. Check this computer's\n"
        "network, then run:\n" + LOGIN
    ),
    "rate_limited": (
        "avibe.bot asked this computer to wait, so nothing was bound. Wait {seconds}\n"
        "seconds, then run:\n" + LOGIN
    ),
    "reply_lost": (
        "The reply from avibe.bot was lost after you accepted, and it cannot be asked\n"
        "for again. This computer is not bound. Run this and approve once more:\n" + LOGIN
    ),
    "claim_in_progress": (
        "Another request to bind this computer is already open, in Avibe on this\n"
        "computer or in another terminal. Finish or cancel that one first.\n"
        "A link that an Agent asked for ends with: vibe remote login --cancel\n"
        "Nothing was bound here."
    ),
    "name_taken": (
        "This name is already registered. Nothing was bound.\n"
        "Run this and choose another:\n" + LOGIN
    ),
    # The address is the account that confirmed the refusal at avibe.bot, never the Owner's.
    # A computer that was bound before takes a claim only from a browser at its own address
    # (the way out of refused_loopback); a link would be refused again. No reset is offered.
    "refused_other_account": (
        "The Avibe this computer used is not under {email}. Sign in to avibe.bot with the\n"
        "account that owns it.\n"
        "Use the browser on this computer, or from another computer through SSH port\n"
        "forwarding:\n"
        "    ssh -L {port}:127.0.0.1:{port} <user>@<this-server>\n"
        "then open http://127.0.0.1:{port} there, go to Devices and turn on remote\n"
        "access."
    ),
    "refused_unexplained": (
        "avibe.bot refused this request and gave no reason. Nothing was bound.\n"
        "To try again:\n" + LOGIN
    ),
    "binding_changed": (
        "This computer's binding changed while this was running. Nothing more was done\n"
        "here. To see where it stands now:\n" + COMMAND
    ),
    "link_failed": (
        "avibe.bot did not complete this request. Nothing was bound. To try again:\n" + LOGIN + "\n"
        "(code: {code})"
    ),
    "continue_attempt": (
        "An earlier attempt to bind this computer may have completed on avibe.bot.\n"
        "Continuing that same attempt now; no new one is started."
    ),
    "continue_finished": "Finished. This computer is bound: {url}",
    "continue_nothing_left": (
        "Nothing is left to continue: that work is no longer saved on this computer,\n"
        "and this command did not complete it. Where this computer stands now:"
    ),
    "continue_unfinished": (
        "It has not finished: avibe.bot could not be reached or has not answered yet.\n"
        "Nothing new was started. To try again:\n" + COMMAND
    ),
    "continue_busy": (
        "Avibe is working on it right now. Nothing new was started. In a moment, run:\n" + COMMAND
    ),
    "reset_continue": (
        "A reset of this computer's binding was started and has not finished.\n"
        "Finishing it now."
    ),
    "reset_still_unfinished": (
        "It could not finish yet. Remote access on this computer stays off until it\n"
        "does. To try again:\n" + COMMAND
    ),
    "state_unknown": (
        "Avibe could not tell what state this computer's binding is in. Nothing changed.\n"
        "To look again:\n" + COMMAND + "\n"
        "(code: {code})"
    ),
    "attempt_refused": (
        "avibe.bot has refused an earlier attempt to bind this computer, for good.\n"
        "It is not tried again. It may still have taken effect on avibe.bot. If remote\n"
        "access stops working, bind again."
    ),
    "attempt_unusable": (
        "The record of that attempt cannot be used on this computer. It is not\n"
        "continued or retried, and Avibe will not guess whether it completed."
    ),
    # Why an earlier reset cannot be continued: a category, never an identifier.
    "repair_record_damaged": "its record on this computer is damaged.",
    "repair_binding_changed": "this computer's binding changed after it was started.",
    "repair_files_changed": "this computer's binding files changed after it was started.",
    "repair_mismatch": "its record no longer matches this computer.",
    "repair_note": (
        "A reset of this computer was started earlier and cannot be continued:\n"
        "{category}\n"
        "What follows is a new reset of this computer as it is now."
    ),
    # Product's text for the one state with two unfinished records (November 22).
    "keep_head": (
        "Two unfinished things are on this computer:\n"
        "  - a binding that was approved earlier and can still be completed"
    ),
    "keep_domain": "      Address: {host}",
    "keep_domain_unknown": "      Its address is shown when it has finished.",
    "keep_body": (
        "  - a reset that was started and cannot be continued: {category}\n"
        "\n"
        "Answer yes to complete the binding and drop the reset. Remote access may\n"
        "still be off afterwards; the command to turn it on is shown then.\n"
        "Anything else leaves both as they are, with remote access off."
    ),
    "keep_question": "Complete the binding and drop the reset? [y/N] ",
    "keep_declined": "Nothing changed. Both are as they were, with remote access off.",
    "keep_withdrawn": "The reset was dropped.",
    "keep_stopped": (
        "Stopped. Nothing was done: both are still there, with remote access off.\n"
        "To look again:\n" + COMMAND
    ),
    "repair_declined": (
        "Nothing changed. The earlier reset is still unfinished, and remote access on\n"
        "this computer stays off."
    ),
    "keep_changed": (
        "This computer changed while you were answering, so nothing was done.\n"
        "To look again:\n" + COMMAND
    ),
    "repair_stuck": (
        "A reset of this computer was started, and it can neither be finished nor\n"
        "replaced by a new one safely from here. Nothing more was changed: remote\n"
        "access stays off, and your data on this computer is not affected.\n"
        "For help, see https://docs.avibe.bot/troubleshoot/common-issues or ask an\n"
        "Agent in Avibe to report this to Avibe."
    ),
}

STATE_LABELS = {
    "unpaired": "not bound",
    "bound": "bound",
    "binding_rejected": "refused by avibe.bot",
    "pairing_recovery_required": "an earlier attempt is unfinished",
    "resetting": "a reset is unfinished",
    "reset_repair_required": "a reset cannot finish",
    "damaged": "the binding record on this computer is damaged",
    "needs_reentry": "the saved binding on this computer is damaged or missing",
}

# Each link-step refusal maps to one sentence. Codes are the local allowlist
# ``personal_claims`` projects; an unknown one gets the generic sentence.
LINK_REFUSALS = {
    "active_pairing_recent": "refused_active",
    "control_plane_unreachable": "unreachable",
    "rate_limited": "rate_limited",
    "pairing_recovery_required": "recovery_required",
    "expired": "link_expired",
    "fresh_claim_required": "reply_lost",
    "claim_in_progress": "claim_in_progress",
    "operation_in_progress": "busy",
    "name_taken": "name_taken",
    "local_binding_changed": "binding_changed",
    "binding_unavailable": "refused_unexplained",
    "sign_in_unavailable": "sign_in_unavailable",
}
# After this proved refusal a computer with no browser cannot be bound as it is.
# The reset that may follow is a separate choice made at this terminal, never a
# permission the refusal grants: ``reset_interactively`` admits or refuses it on
# its own checks. An unexplained ``binding_unavailable`` gets no such offer: the
# installation identity exists from the first bind request, so this computer
# cannot tell an earlier binding from a request made seconds ago, and a reset
# would only lead back to the same refusal.
OFFER_NEW_AFTER = {
    "paired_installation_loopback_required": ("refused_loopback", "offer_new"),
}
DAMAGED_CODES = frozenset({
    "local_binding_unavailable", "local_instance_conflict", "local_identity_unavailable",
    "local_enrollment_unavailable",
})
# Why a started reset cannot be continued: a category only, never an identifier.
REPAIR_CATEGORIES = {
    "reset_record_damaged": "repair_record_damaged",
    "binding_changed": "repair_binding_changed",
    "files_changed": "repair_files_changed",
}

_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True)
class _Context:
    url: str
    host: str
    port: int
    bound: bool = False
    organization: bool = False


RESET_COMMAND = "  vibe remote reset"

# Deleting on avibe.bot before binding as new, and the local-only `vibe remote reset`
# (_tmp copy decided by the lead; sections 1-4).
TEXT.update({
    "local_reset_help": "Clear this computer's binding, here only (asks at the terminal)",
    "local_reset_description": (
        "Clear the remote-access binding saved on this computer. Nothing is deleted on\n"
        "avibe.bot, and a request this computer already sent there is not taken back. It\n"
        "asks first, and runs by hand only: not from an Agent, a Task, a script or a\n"
        "pipe. An SSH session works. To bind the computer again afterwards, run\n"
        "vibe remote login."
    ),
    "local_reset_title": "Clear this computer's binding",
    "local_reset_intro": "This clears the binding saved on this computer, and nothing else.",
    "local_reset_lose_people": "  - Everyone you gave access to can no longer reach this computer.",
    "local_reset_unchanged": (
        "This does not change:\n"
        "  - Nothing is deleted on avibe.bot by this command. If {host} still exists, it\n"
        "    keeps its name and its access list.\n"
        "  - No credential is changed: not the tunnel credential, not model keys, not\n"
        "    the Vault."
    ),
    "local_reset_received": (
        "  - avibe.bot has already received this computer's request to delete {host}.\n"
        "    It is not taken back: avibe.bot may still delete it."
    ),
    "local_reset_maybe_sent": (
        "  - A request to delete {host} may already have been sent to avibe.bot. If\n"
        "    it was, it is not taken back: avibe.bot may still delete it."
    ),
    "local_reset_question": "Type yes to clear this computer's binding. Press Enter to leave everything as it is: ",
    "local_reset_again": "To bind it again:\n" + LOGIN,
    "local_reset_nothing": "This computer is not bound. Nothing changed.",
    "local_reset_busy": (
        "Another change to this computer's binding or domain is running. Nothing changed.\n"
        "When it has finished, run:\n" + RESET_COMMAND
    ),
    "local_reset_unfinished": (
        "The reset started and did not finish. Remote access on this computer stays off\n"
        "until it does. To continue it:\n" + RESET_COMMAND
    ),
    "unbind_intro": (
        "This computer is bound to {host}.\n"
        "\n"
        "This deletes {host} on avibe.bot first. Its name stays with the account that owns\n"
        "it for 30 days. {owner}\n"
        "Then this computer's binding is cleared, and it is bound as a new computer, to\n"
        "the account you sign in with next."
    ),
    "unbind_owner_unknown": (
        "{host} may belong to another account than the one you use. If it\n"
        "does, that account loses it."
    ),
    "unbind_owner_hint": "It belongs to the account {hint}.",
    "unbind_lose_access": (
        "  - {host} is deleted on avibe.bot, with its access list. Remote access through\n"
        "    it stops at once."
    ),
    "unbind_lose_name": (
        "  - {host} no longer opens this computer. For 30 days, only the account that\n"
        "    owns it can take the name back."
    ),
    "unbind_unchanged": (
        "This does not change:\n"
        "  - No credential is changed: not the tunnel credential, not model keys, not\n"
        "    the Vault."
    ),
    "unbind_question": (
        "Type yes to delete {host} and bind this computer as a new one. Press Enter to leave everything as it is: "
    ),
    "unbind_removed": "This computer's binding was removed.",
    "unbind_pending": (
        "avibe.bot has not finished. The request is kept and sent again while Avibe runs.\n"
        "Remote access on this computer stays off.\n"
        "To look again:\n" + COMMAND
    ),
    "unbind_ineligible": (
        "avibe.bot refused: this computer is not allowed to delete {host}. Nothing changed,\n"
        "and remote access is as it was.\n"
        "To clear this computer's binding here only:\n" + RESET_COMMAND
    ),
    "unbind_needs_local": (
        "avibe.bot gave an answer this computer cannot act on safely, so nothing more is\n"
        "sent. Remote access stays off; your data on this computer is not affected.\n"
        "To clear this computer's binding here only:\n" + RESET_COMMAND
    ),
    "name_back_deleted": (
        "Taking the old address back\n"
        "\n"
        "A name that is given up is kept for the account that had it for 30 days;\n"
        "during that time nobody else can claim it.\n"
        "To use {old} again, choose it when avibe.bot asks you to name this computer's\n"
        "Avibe, signed in as the account that had it. avibe.bot decides whether the name\n"
        "can be taken; it is not guaranteed."
    ),
    "refusal_head": (
        "avibe.bot did not delete {host}: it no longer accepts this computer's key.\n"
        "That does not say whether {host} still exists, or whose it is now.\n"
        "Nothing changed on this computer.\n"
        "\n"
        "This computer can still clear its binding here only, and then be bound as a new\n"
        "one. Nothing on avibe.bot is deleted that way: if {host} still exists, it keeps\n"
        "its name and its access list. On this computer, remote access, signed-in\n"
        "devices and synced Health data go, as listed above."
    ),
    "refusal_question": (
        "Type yes to clear this computer's binding and bind it as a new one. Press Enter to leave everything as it is: "
    ),
    "refusal_declined": (
        "Nothing changed. This computer's binding is as it was, and avibe.bot no longer\n"
        "accepts it, so remote access does not work with it.\n"
        "To look again:\n" + COMMAND
    ),
})


def _say(key: str, **values) -> None:
    print(TEXT[key].format(**values))


def _interactive() -> bool:
    """Whether a person sits here. A terminal alone does not tell, an Agent can open one and leave its marks out of it."""
    from core.caller_context import started_by_avibe
    from vibe.authorization import current_invocation_authority
    from vibe.cli import _cli_invocation_authority
    from vibe.local_caller import an_agent_runs_this

    return (current_invocation_authority() is None and _cli_invocation_authority() is None and not started_by_avibe()
            and sys.stdin.isatty() and sys.stdout.isatty() and not an_agent_runs_this())


def _context() -> _Context:
    """Display values only: the saved domain and this computer's Avibe port."""
    try:
        from config.v2_config import V2Config

        config = V2Config.load()
        cloud = config.remote_access.vibe_cloud
        url = str(cloud.public_url or "")
        port = int(config.ui.setup_port)
        bound = bool(cloud.instance_id and cloud.has_credential('instance_secret'))
        organization = cloud.instance_kind == "organization"
    except Exception:
        return _Context("", "", 5123)
    host = ""
    if url.isascii() and url.isprintable():
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
    return _Context(url if host else "", host, port if 0 < port < 65536 else 5123, bound, organization)


def read_state() -> tuple[str, bool, str | None]:
    """The local binding state, whether the tunnel process runs, and a reason. Read-only."""
    from vibe.desktop_local_instance import LocalInstanceError
    from vibe.personal_claim_client import ClaimError
    from vibe.personal_claims import rebind_claims

    try:
        view = rebind_claims.overview()
    except LocalInstanceError as exc:
        # An unreadable settings file blocks every writer; other local damage is
        # what the explicit reset exists to clear.
        return ("config_unreadable" if exc.code == "local_binding_unavailable" else "damaged"), False, None
    except ClaimError:
        return "damaged", False, None
    except (OSError, ValueError):
        return "config_unreadable", False, None
    state = view.get("binding_state")
    reason = view.get("reason_code")
    if state not in STATE_LABELS:
        state = state if isinstance(state, str) and _CODE.fullmatch(state) else "unknown"
    return state, bool(view.get("connector_still_running")), reason if reason == "issuer_replay_refused" else None


def what_keeps_it_closed() -> str | None:
    """Why the address of this bound computer does not open, as a key of TEXT. None once Avibe answers here and
    Cloudflare has a connection to it."""
    from vibe.remote_access import avibe_state, connector_connects, connector_requested

    def look(*, avibe: float, connection: float) -> str | None:
        end = time.monotonic() + connection
        state, tunnel = avibe_state(within=avibe), read_state()[1]
        if state == "not_running" and (tunnel or connector_requested()):
            return "avibe_not_running"  # Its start brings a tunnel up that was asked for.
        if not tunnel:
            return "tunnel_not_running"
        if state != "running":
            return "avibe_not_answering"
        if connector_connects(within=max(1.0, end - time.monotonic())):
            return None
        # One that has ended meanwhile does not go on trying.
        return "tunnel_not_connected" if read_state()[1] else "tunnel_not_running"

    closed = look(avibe=0, connection=1)
    if closed not in ("avibe_not_answering", "tunnel_not_connected"):
        return closed
    print(TEXT["tunnel_wait"], flush=True)
    try:
        return look(avibe=10, connection=20)
    except KeyboardInterrupt:  # He need not wait: the binding stands.
        print()
        return closed


def until_it_opens() -> bool:
    """Once nothing keeps the address closed: waits until it answers, and says so where it does not at once. False is no
    failure, and Ctrl+C ends the wait."""
    from vibe.remote_access import address_opens

    try:
        opens = address_opens(within=0)
        if not opens:
            print(TEXT["address_wait"], flush=True)
            opens = address_opens()
    except KeyboardInterrupt:
        print()
        opens = False
    if not opens:
        print(TEXT["address_soon"])
    return opens


def _print_state(state: str, tunnel: bool, ctx: _Context, reason: str | None = None) -> None:
    _say("heading")
    if ctx.url:
        _say("line_domain", url=ctx.url)
    if state in STATE_LABELS:
        _say("line_binding", state=STATE_LABELS[state])
    _say("line_tunnel_running" if tunnel else "line_tunnel_stopped")
    if state == "binding_rejected":
        print()
        _say("rejected_note")
        if tunnel:
            _say("rejected_tunnel_note")
    if reason == "issuer_replay_refused":
        # Said once, here. The refused request no longer holds the binding in
        # recovery, so what follows is the ordinary flow for the state shown.
        print()
        _say("attempt_refused")


def _print_two_ways(ctx: _Context, *, refused: bool = False) -> None:
    print()
    _say("two_ways")
    print()
    # avibe.bot does not take an organization's Avibe from that page.
    _say("way_login_title" if ctx.organization else "way_browser_title")
    for key in (("way_login_refused_body" if refused else "way_login_body",) if ctx.organization else ("way_browser_body", "way_browser_effects")) + ("copied_warning",):
        print(indent(TEXT[key].format(port=ctx.port), "   "))
        print()
    _say("way_new_title")


def _health_data_present() -> bool:
    try:
        from storage.mobile_store import mobile_store_path

        return os.path.lexists(mobile_store_path())
    except Exception:
        return True  # Never under-warn about a deletion.


def _print_reset_disclosure(ctx: _Context, intro: str | None, *, bound: bool) -> None:
    """Everything the reset discards and keeps, printed before the one question."""
    from core.mail_names import has_open_mailbox

    host = ctx.host or TEXT["current_domain"]
    if intro is not None:  # Otherwise the list of the two ways has just named it.
        print()
        print(intro)
        print()
        _say("reset_title")
    print()
    _say("reset_intro" if bound else "reset_intro_unbound")
    print()
    _say("reset_lose_heading")
    if bound:
        _say("reset_lose_access", host=host)
        _say("reset_lose_devices")
        _say("reset_lose_people")
        _say("reset_lose_links")
    else:
        _say("reset_lose_way_back")
    if _health_data_present():
        _say("reset_lose_health")
    if has_open_mailbox():
        _say("reset_lose_mail")
    if bound:
        _say("reset_lose_name", host=ctx.host or TEXT["current_domain"].capitalize())
    print()
    _say("reset_keep")
    print()
    _say("reset_unchanged" if bound else "reset_unchanged_unbound")
    print()
    _say("copied_warning_reset")
    print()
    _say("reset_irreversible")


def _offer_reset(ctx: _Context, *, intro: str | None = None, bound: bool = True, repair: bool = False,
                 disclose: Callable[[], str] | None = None) -> str:
    """Ask, then reset through the backend's interactive entry point.

    Returns ``reset`` (this computer is now unbound), ``declined``, ``nothing``
    (nothing on this computer to reset), ``live_attempt`` (an earlier attempt
    must be continued instead) or ``stopped`` (a sentence was printed).
    ``repair`` asks for a new reset in place of one whose record no longer
    matches. The backend decides before the question whether that is safe, and
    it never accepts this answer in place of completing a recoverable binding.
    ``disclose`` prints other words for the same reset and returns its question.
    """
    from vibe import binding_reset
    from vibe.binding_admission import OperationBusy, reset_in_progress
    from vibe.desktop_local_instance import LocalInstanceError
    from vibe.personal_claim_client import ClaimError

    asked = False

    def confirm() -> bool:
        nonlocal asked
        asked = True
        if disclose is None:
            _print_reset_disclosure(ctx, intro, bound=bound)
        question = TEXT["reset_question"] if disclose is None else disclose()
        try:
            answer = input(question)
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        return answer.strip().lower() == "yes"

    def failed(code: str) -> str:
        print()
        if code == "local_operator_required":
            _say("not_interactive")
        elif code == "config_unreadable":
            _say("config_unreadable")
        elif code == "local_binding_changed" and (repair or not reset_in_progress()):
            _say("reset_changed")
        elif repair:
            # ``operation_in_progress`` before the question: the record is usable after all.
            _say("reset_still_unfinished" if code == "operation_in_progress" and not asked else "repair_stuck")
        elif asked and reset_in_progress():
            # Once the reset is sealed its marker owns the outcome, whatever stopped it.
            _say("reset_unfinished")
        elif code == "operation_in_progress":
            _say("reset_unfinished" if reset_in_progress() else "busy")
        else:
            _say("reset_failed", code=code if _CODE.fullmatch(code) else "unknown")
        return "stopped"

    try:
        result = binding_reset.reset_interactively(confirm=confirm, **({"repair": True} if repair else {}))
    except KeyboardInterrupt:
        print()
        # Ctrl+C at the question is a decline and never arrives here. Once asked,
        # the answer was yes: a reset is sealed (or, for a new reset in place of an
        # old one, being sealed) and the same command continues it.
        if asked and (repair or reset_in_progress()):
            _say("reset_unfinished")
            return "stopped"
        _say("repair_declined" if repair else "reset_declined")
        return "declined"
    except OperationBusy:
        return failed("operation_in_progress")
    except ClaimError as exc:
        if exc.code == "not_bound" and not asked:
            return "nothing"
        if exc.code == "pairing_recovery_required" and not asked:
            return "live_attempt"
        return failed(exc.code)
    except LocalInstanceError as exc:
        return failed("config_unreadable" if exc.code == "local_binding_unavailable" else exc.code)
    except Exception:
        # Exception text may carry local paths or record contents; print neither.
        return failed("local_failure")
    print()
    state = result.get("state") if isinstance(result, dict) else None
    if state == "unpaired":
        _say("reset_done")
        return "reset"
    if state == "declined":
        _say("repair_declined" if repair else "reset_declined")
        return "declined"
    # Sealed and not run to the end, whatever stopped it: the same command continues.
    _say("reset_unfinished")
    return "stopped"


def _ask(key: str, **values) -> bool:
    try:
        answer = input(TEXT[key].format(**values))
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() == "yes"


def _print_unbind_disclosure(ctx: _Context, hint: str | None = None) -> None:
    """What deleting first discards and keeps; the two-ways list has just named it."""
    from core.mail_names import has_open_mailbox

    host = ctx.host or TEXT["current_domain"]
    owner = TEXT["unbind_owner_hint"].format(hint=hint) if hint else TEXT["unbind_owner_unknown"].format(host=host)
    print()
    _say("unbind_intro", host=host, owner=owner)
    print()
    _say("reset_lose_heading")
    _say("unbind_lose_access", host=host)
    _say("reset_lose_devices")
    _say("reset_lose_links")
    if _health_data_present():
        _say("reset_lose_health")
    if has_open_mailbox():
        _say("reset_lose_mail")
    _say("unbind_lose_name", host=host)
    print()
    _say("reset_keep")
    print()
    _say("unbind_unchanged")
    print()
    _say("reset_irreversible")


def _offer_after_refusal(ctx: _Context, operation: object) -> str:
    """This run's exact "not applied": its own question; the first yes does not count."""
    from vibe import binding_reset
    from vibe.binding_admission import OperationBusy
    from vibe.personal_claim_client import ClaimError

    host = ctx.host or TEXT["current_domain"]
    print()
    _say("refusal_head", host=host)
    print()
    try:
        result = binding_reset.reset_after_refusal_interactively(
            operation, confirm=lambda: _ask("refusal_question"))
    except KeyboardInterrupt:
        print()
        result = {"state": "declined"}
    except OperationBusy:
        print()
        _say("busy")
        return "stopped"
    except ClaimError as exc:
        print()
        code = exc.code
        _say("reset_changed") if code == "local_binding_changed" else _say(
            "reset_failed", code=code if _CODE.fullmatch(code) else "unknown")
        return "stopped"
    print()
    state = result.get("state") if isinstance(result, dict) else None
    if state == "unpaired":
        _say("reset_done")
        return "reset"
    if state == "declined":
        _say("refusal_declined")
        return "refused"
    _say("reset_unfinished")
    return "stopped"


def _unbind_outcome(ctx: _Context, view: dict) -> str:
    host = ctx.host or TEXT["current_domain"]
    state = view.get("state")
    if state == "unpaired":
        _say("unbind_removed")
        _say("reset_done")
        return "deleted"
    if state == "unbinding":
        _say("unbind_pending")
        return "stopped"
    if state == "resetting":
        _say("reset_unfinished")
        return "stopped"
    if state == "not_unbound":
        if view.get("reason_code") == "ineligible":
            _say("unbind_ineligible", host=host)
            return "stopped"
        return _offer_after_refusal(ctx, view.get("operation"))
    _say("unbind_needs_local")
    return "stopped"


def _offer_unbind(ctx: _Context) -> str:
    """Bind as a new computer on a bound computer: delete it on avibe.bot first.

    A computer with nothing avibe.bot could delete (refused key, no complete
    binding, another issuer) keeps the local-only question (D1).
    """
    from vibe import binding_reset
    from vibe.binding_admission import OperationBusy, reset_in_progress
    from vibe.desktop_local_instance import LocalInstanceError
    from vibe.personal_claim_client import ClaimError

    host = ctx.host or TEXT["current_domain"]
    asked = False

    def confirm() -> bool:
        nonlocal asked
        asked = True
        _print_unbind_disclosure(ctx)
        return _ask("unbind_question", host=host)

    try:
        view = binding_reset.unbind_interactively(confirm=confirm)
    except KeyboardInterrupt:
        print()
        if asked and reset_in_progress():
            _say("unbind_pending")
            return "stopped"
        _say("reset_declined")
        return "declined"
    except OperationBusy:
        print()
        _say("busy")
        return "stopped"
    except ClaimError as exc:
        if not asked and exc.code in ("binding_rejected", "not_bound"):
            return _offer_reset(ctx)
        print()
        if exc.code == "local_operator_required":
            _say("not_interactive")
        elif reset_in_progress():
            _say("unbind_pending")
        elif exc.code == "local_binding_changed":
            _say("reset_changed")
        elif exc.code == "operation_in_progress":
            _say("busy")
        else:
            _say("reset_failed", code=exc.code if _CODE.fullmatch(exc.code) else "unknown")
        return "stopped"
    except LocalInstanceError:
        print()
        _say("config_unreadable")
        return "stopped"
    except Exception:
        # Exception text may carry local paths or record contents; print neither.
        print()
        _say("unbind_pending") if reset_in_progress() else _say("reset_failed", code="local_failure")
        return "stopped"
    print()
    if view.get("state") == "declined":
        _say("reset_declined")
        return "declined"
    return _unbind_outcome(ctx, view)


def run_reset() -> int:
    """`vibe remote reset`: clear the binding saved here; never a request to avibe.bot."""
    from core.mail_names import has_open_mailbox
    from vibe import binding_reset
    from vibe.binding_admission import OperationBusy, reset_in_progress
    from vibe.desktop_local_instance import LocalInstanceError
    from vibe.personal_claim_client import ClaimError

    if not _interactive():
        print(TEXT["not_interactive"], file=sys.stderr)
        return 1
    ctx = _context()
    host = ctx.host or TEXT["current_domain"]

    def confirm() -> bool:
        evidence = binding_reset.dispatch_evidence()  # After the snapshot: later changes refuse.
        print()
        _say("local_reset_title")
        print()
        _say("local_reset_intro")
        print()
        _say("reset_lose_heading")
        _say("reset_lose_access", host=host)
        _say("reset_lose_devices")
        _say("local_reset_lose_people")
        _say("reset_lose_links")
        if _health_data_present():
            _say("reset_lose_health")
        if has_open_mailbox():
            _say("reset_lose_mail")
        print()
        _say("reset_keep")
        print()
        _say("local_reset_unchanged", host=host)
        if evidence == "received":
            _say("local_reset_received", host=host)
        elif evidence == "maybe_sent":
            _say("local_reset_maybe_sent", host=host)
        print()
        _say("reset_irreversible")
        return _ask("local_reset_question")

    try:
        result = binding_reset.reset_local_only_interactively(confirm=confirm)
    except KeyboardInterrupt:
        print()
        _say("local_reset_unfinished") if reset_in_progress() else _say("reset_declined")
        return 1
    except OperationBusy:
        print()
        _say("local_reset_unfinished" if reset_in_progress() else "local_reset_busy")
        return 1
    except ClaimError as exc:
        print()
        if exc.code == "not_bound":
            _say("local_reset_nothing")
            return 0
        if exc.code == "local_operator_required":
            _say("not_interactive")
        elif exc.code == "local_binding_changed":
            _say("reset_changed")
        elif reset_in_progress():
            _say("local_reset_unfinished")
        elif exc.code == "operation_in_progress":
            _say("local_reset_busy")
        else:
            _say("reset_failed", code=exc.code if _CODE.fullmatch(exc.code) else "unknown")
        return 1
    except LocalInstanceError:
        print()
        _say("config_unreadable")
        return 1
    print()
    state = result.get("state") if isinstance(result, dict) else None
    if state == "unpaired":
        _say("reset_done")
        _say("local_reset_again")
        return 0
    if state == "declined":
        _say("reset_declined")
        return 0
    _say("local_reset_unfinished")
    return 1


def _resume(**confirmation) -> dict:
    """One bounded step of the operation that was already under way.

    ``binding_recovery.resume_interactively()`` advances only a protected
    operation that exists when called. It creates no claim and no reset, does
    not start the service, and reports ``idle`` when there was nothing to
    continue, which is not success.
    """
    from vibe import binding_recovery
    from vibe.binding_admission import OperationBusy
    from vibe.desktop_local_instance import LocalInstanceError
    from vibe.personal_claim_client import ClaimError

    try:
        view = binding_recovery.resume_interactively(**confirmation)
    except OperationBusy:
        return {"state": "operation_in_progress"}
    except ClaimError as exc:
        return {"state": exc.code}
    except LocalInstanceError:
        return {"state": "config_unreadable"}
    return view if isinstance(view, dict) else {"state": "idle"}


def _repair_category(reason_code: object) -> str:
    return TEXT[REPAIR_CATEGORIES.get(reason_code if isinstance(reason_code, str) else "", "repair_mismatch")]


def _offer_keep_binding(view: dict) -> dict | None:
    """A recoverable binding next to a reset that cannot continue: complete the binding?

    This is never the reset question. Declining leaves both records as they are.
    Returns the backend's view after a yes, or None when the person declined.
    The domain shown is handed back, so no other target can be confirmed.
    """
    host = view.get("hostname") if isinstance(view.get("hostname"), str) else None
    answered = False

    def confirm() -> bool:
        nonlocal answered
        print()
        _say("keep_head")
        if host:
            _say("keep_domain", host=host)
        else:
            _say("keep_domain_unknown")
        _say("keep_body", category=_repair_category(view.get("reason_code")))
        print()
        try:
            answer = input(TEXT["keep_question"])
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        answered = answer.strip().lower() in ("y", "yes")
        return answered

    try:
        result = _resume(confirm_pairing=confirm, **({"expected_hostname": host} if host else {}))
    except KeyboardInterrupt:
        print()
        result = {"state": "interrupted"}
    print()
    if not answered:
        _say("keep_declined")
        return None
    return result


def _where_held() -> str:
    """What stands on a computer that has an Avibe when signing in again came to nothing, as a key of TEXT."""
    return "held_unfinished" if read_state()[0] == "pairing_recovery_required" else "held_unchanged"


def _link(ctx: _Context, *, after_reset: bool, may_offer_reset: bool = True, deleted: bool = False,
          finish: Callable[[str, str], int] | None = None, own: type[SameAvibeSource] | None = None) -> int:
    """``own``: signing in again for the Avibe this computer has or had; what is asked is said by the caller."""
    import socket

    from vibe import personal_claims

    accepted = False
    held = own is not None and not own.damaged  # Whatever goes wrong: it is bound now.

    def show(url: str) -> None:
        print()
        _say("link_show", url=url)

    def confirm(email: str, hostname: str, organization: str = "", shared: bool = False, replaces: str = "") -> bool:
        nonlocal accepted
        print()
        # Names of servers repeat, and nobody here can tell whether one of the same name is this very computer.
        leaves = "held_replaces" if held else "link_replaces_perhaps" if replaces == socket.gethostname() else "link_replaces"
        more = "".join((TEXT[leaves].format(computer=replaces) if replaces else "",
                        TEXT["link_organization"].format(organization=organization) if organization else "",
                        TEXT["link_shared"] if shared else ""))
        _say("held_confirm" if held else "link_confirm", email=email, host=hostname, more=more)
        try:
            answer = input(TEXT["held_link_question" if held else "link_question"])
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        accepted = answer.strip().lower() in ("y", "yes")
        if accepted:
            print()
            print(TEXT["link_accepted"], flush=True)
        return accepted

    print()
    if after_reset:
        _say("name_back_deleted" if deleted else "name_back", old=ctx.host or TEXT["old_name"])
        print()
    if own is None:
        _say("link_intro")
    try:
        view = personal_claims.run_link(show_link=show, confirm=confirm, locale="en", **({"own": own} if own else {}))
    except KeyboardInterrupt:
        print()
        state = read_state()[0]
        if held:
            _say("held_stopped_after_accept" if accepted else _where_held())
        elif state == "pairing_recovery_required":
            _say("recovery_required")
        elif state in ("bound", "binding_rejected"):
            _say("continue_finished", url=_context().url)
            if finish is None:
                return 0
            print()
            _say("bound_stopped")
        else:
            _say("link_stopped_after_accept" if accepted else "link_stopped")
        return 1
    print()
    state, code = view.get("state"), str(view.get("code") or "")
    if state == "bound":
        _say("bound", host=view["hostname"], email=view["account"]["email"])
        if finish is not None:
            ended = finish(view["hostname"], view["account"]["email"])
            if view.get("health_reconnect"):
                print()
                _say("again_health")  # Last: on the iPhone it needs the address to open.
            return ended
        if closed := what_keeps_it_closed():
            _say(closed)
        else:
            until_it_opens()
            _say("bound_sign_in")
        if not after_reset:
            print()
            _say("name_back_pointer")
        return 0
    if state == "declined":
        _say("again_other" if code == "other_avibe" else _where_held() if held else "link_declined")
        return 1
    if code == "already_bound":
        _say("already_bound")
        return 0
    if code == "other_account":
        from vibe.personal_claim_client import confirming_email

        email = confirming_email(view.get("confirming_account_email"))
        if own and email:
            _say("again_other_account", email=email)
            return 1
        _say("refused_other_account", email=email, port=ctx.port) if email else _say("refused_unexplained")
        return 1
    if held:
        if code == "fresh_claim_required":
            _say("held_reply_lost")
            return 1
        seconds = view.get("retry_after_seconds")
        _say(LINK_REFUSALS.get(code) or OFFER_NEW_AFTER.get(code, ("link_failed",))[0], port=ctx.port,
             seconds=seconds if type(seconds) is int and seconds > 0 else 60, code=code if _CODE.fullmatch(code) else "unknown")
        stands = _where_held()
        if code != "local_binding_changed" and (code, stands) != ("sign_in_unavailable", "held_unchanged"):  # Both say so themselves.
            print()
            _say(stands)
        return 1
    if code in LINK_REFUSALS:
        seconds = view.get("retry_after_seconds")
        _say(LINK_REFUSALS[code], seconds=seconds if type(seconds) is int and seconds > 0 else 60)
        return 1
    if code in OFFER_NEW_AFTER:
        refusal, offer = OFFER_NEW_AFTER[code]
        _say(refusal, port=ctx.port)
        intro = TEXT[offer]
    elif code in DAMAGED_CODES:
        intro = TEXT["damaged_note"]
    else:
        _say("link_failed", code=code if _CODE.fullmatch(code) else "unknown")
        return 1
    if not may_offer_reset:
        if code in DAMAGED_CODES:
            _say("link_failed", code=code)
        elif finish is not None:
            print()
            _say("new_elsewhere")
        return 1
    outcome = _offer_reset(ctx, intro=intro, bound=False)
    if outcome == "reset":
        return _link(ctx, after_reset=True, may_offer_reset=False)
    if outcome == "live_attempt":
        _say("recovery_required")
    elif outcome == "nothing" and code in DAMAGED_CODES:
        _say("link_failed", code=code)
    return 1


def _after_reset_offer(ctx: _Context, outcome: str, *, live_attempt: str = "recovery_required") -> int:
    """What follows the reset question: bind as new, or stop where the answer left it."""
    if outcome == "live_attempt":
        _say(live_attempt)
    if outcome not in ("reset", "nothing", "deleted"):
        return 0 if outcome == "declined" else 1
    return _link(ctx, after_reset=outcome in ("reset", "deleted"), deleted=outcome == "deleted")


def _say_bound_now() -> None:
    _say("continue_finished", url=_context().url)
    if read_state()[1]:
        return
    # Completing a binding does not turn remote access back on. Name the command
    # that does, or the setting that `vibe remote start` would refuse.
    if _remote_access_disabled():
        from vibe.cli import _remote_disabled_lines

        _say("remote_disabled")
        print("\n".join(_remote_disabled_lines()))
    else:
        _say("tunnel_not_running")


def _remote_access_disabled() -> bool:
    try:
        from config.v2_config import V2Config

        return V2Config.load().remote_access.vibe_cloud.enabled is False
    except Exception:
        return False


def _continue_unfinished(ctx: _Context, started_as: str) -> int:
    """An attempt or a reset was already under way: continue it, never start beside it."""
    if started_as != "reset_repair_required":
        print()
        _say("reset_continue" if started_as == "resetting" else "continue_attempt")
    view = _resume()
    if view.get("state") == "reset_repair_required" and view.get("next_action") == "confirm_resume_pairing":
        kept = _offer_keep_binding(view)
        if kept is None:
            return 0
        if kept.get("state") == "interrupted":
            # Stopped after the answer: the reset may already be dropped and the
            # binding under way. Say where the computer stands, not what was meant.
            now = read_state()[0]
            if now in ("bound", "binding_rejected"):
                _say("keep_withdrawn")
                _say_bound_now()
                return 0
            if now == "pairing_recovery_required":
                _say("keep_withdrawn")
                _say("continue_unfinished")
            else:
                _say("keep_stopped")
            return 1
        if kept.get("state") == "reset_repair_required":
            _say("keep_changed")
            return 1
        _say("keep_withdrawn")
        view = kept
    state, reason = view.get("state"), view.get("reason_code")
    if state == "idle":
        # Nothing was there to continue, which is not the same as it having
        # completed: say so, show where the computer stands and go on from there.
        _say("continue_nothing_left")
        print()
        return _from_state(_context(), *read_state(), may_continue=False)
    if state == "operation_in_progress":
        _say("continue_busy")
        return 1
    if state == "config_unreadable":
        _say("config_unreadable")
        return 1
    if state == "local_operator_required":
        _say("not_interactive")
        return 1
    if state == "resetting":
        _say("reset_still_unfinished")
        return 1
    if state == "reset_repair_required":
        return _after_reset_offer(ctx, _offer_reset(
            ctx, intro=TEXT["repair_note"].format(category=_repair_category(reason)),
            bound=_context().bound, repair=True))
    if state == "pairing_recovery_required":
        if reason == "issuer_replay_refused":
            print()
            _say("attempt_refused")
            if _context().bound:
                _print_two_ways(ctx)
                return _after_reset_offer(ctx, _offer_reset(ctx))
            return _link(ctx, after_reset=False)
        if reason == "pairing_record_unusable":
            _say("attempt_unusable")
            # Such a record is cleared only by the explicit reset, and a live one
            # still makes ``reset_interactively`` refuse before it asks.
            return _after_reset_offer(
                ctx, _offer_reset(ctx, intro=TEXT["stale_attempt_note"], bound=_context().bound),
                live_attempt="continue_unfinished")
        _say("continue_unfinished")
        return 1
    if state in ("bound", "binding_rejected"):
        _say_bound_now()
        return 0
    if state == "unpaired":
        _say("reset_done")
        return _link(ctx, after_reset=True)
    if state in ("unbinding", "not_unbound"):
        return _after_reset_offer(ctx, _unbind_outcome(ctx, view))
    _say("state_unknown", code=state if isinstance(state, str) and _CODE.fullmatch(state) else "unknown")
    return 1


def _from_state(ctx: _Context, state: str, tunnel: bool, reason: str | None, *, may_continue: bool = True) -> int:
    """Print where this computer stands, then do what that state calls for."""
    _print_state(state, tunnel, ctx, reason)
    if state == "config_unreadable":
        print()
        _say("config_unreadable")
        return 1
    if state in ("resetting", "pairing_recovery_required", "reset_repair_required"):
        if may_continue:
            return _continue_unfinished(ctx, state)
        print()
        _say("continue_busy")  # It reappeared under another writer; never a second step here.
        return 1
    if state in ("bound", "binding_rejected"):
        _print_two_ways(ctx, refused=state == "binding_rejected")
        # A refused key cannot delete anything: that computer keeps the local-only question.
        return _after_reset_offer(ctx, _offer_unbind(ctx) if state == "bound" else _offer_reset(ctx))
    if state == "damaged":
        return _after_reset_offer(ctx, _offer_reset(ctx, intro=TEXT["damaged_note"], bound=ctx.bound))
    if state == "needs_reentry":
        return _after_reset_offer(ctx, _offer_reset(ctx, intro=TEXT["needs_reentry_again"]))
    if state == "unpaired":
        return _link(ctx, after_reset=False)
    # A state this command does not know is not a reason to reset or to bind.
    print()
    _say("state_unknown", code=state if _CODE.fullmatch(state) else "unknown")
    return 1


def run() -> int:
    if not _interactive():
        print(TEXT["not_interactive"], file=sys.stderr)
        return 1
    return _from_state(_context(), *read_state())
