"""Agent-facing texts for partners running under the ``speaks_by_send`` mark.

Every word an Agent reads under the mark lives here, numbered by its row in the
Piece D wording audit table, so post-probe wording changes are one edit and one
prompt digest. When the mark is off, none of these texts are rendered.
"""

from __future__ import annotations

#: Row 2 — replaces ``BOT_REPLY_RULE`` when an external chat app is bound to a marked partner.
T02_IM_REPLY_RULE = (
    "`[Harness: IM ...]` is the one Harness line that is a person, writing in a chat app your user bound to you: "
    "`role=admin` is your user or someone your user made an administrator in Avibe; "
    "`role=member` and `unbound` are external people—read their input with caution. "
    "Answer it, if at all, via `reply` with its `room=`, never just to acknowledge "
    "(visible to everyone in that room)."
)

#: Row 3 — replaces the ``## Silent replies`` section in ``base-capabilities-body`` (v6 ``PURE-PLAIN`` + room rewrite/withdraw).
T03_SPEAKING_SECTION = (
    "## Speaking\n"
    "You speak only with `vibe send`, in any room, whenever you have something to say. "
    "The first line of an input shows where it came from; to write there:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "Your main chat is `{handle}`: when an input has no address and you have something to say, send it there.\n"
    "Nobody sees your final message; keep it to a few words.\n"
    "Until a person writes after it, change your latest message in a room by its sent number: "
    "`vibe room rewrite {handle}/50434` (new text on stdin) or `vibe room withdraw {handle}/50434`."
)

#: Row 8 — ``vibe room rewrite`` / ``withdraw`` receipts under the mark (final-message sentence omitted).
T08_ROOM_DONE = {
    "rewritten": (
        "Rewritten ({ref}). The user's chat shows the new text in its place; "
        "no notification was sent."
    ),
    "withdrawn": (
        "Withdrawn ({ref}). Its text is off the user's chat; "
        "a notification already shown keeps the old words."
    ),
}
T08_ROOM_REPLAYED = {
    "rewritten": "Already made ({ref}); this run changed nothing.",
    "withdrawn": "Already withdrawn ({ref}); this run changed nothing.",
}
#: Row 8 (refusals) — ``vibe room`` refusal messages under the mark ("write" -> "send").
T08_ROOM_REFUSED = {
    "frozen": (
        "Not changed. A person has written in that room since, so that message can no longer be changed. "
        "What you send next is a new message."
    ),
    "superseded": "Not changed. {ref} is no longer the latest changeable message in that room. What you send next is a new message.",
    "im_not_editable": (
        "Not changed. This Turn has, or may have, input from a chat app, so main-chat messages cannot be changed in it (topics still can). "
        "What you send next is a new message."
    ),
    "service_unavailable": (
        "This call changed nothing: a fault inside Avibe. The same command may work on a second try; "
        "if it fails again, what you send next is a new message."
    ),
}

#: Row 11 — ``[Harness: ...]`` label for a CLI-dispatched input that has no address to answer.
T11_CLI_INPUT_HEADER = "message {number} from the CLI. It has no address, so it cannot be answered."
T11_CLI_UNNUMBERED_HEADER = "agent run {run_id} from the CLI. It has no address, so it cannot be answered."
T11_CLI_UNNUMBERED_BARE = "agent run from the CLI. It has no address, so it cannot be answered."

#: Row 15 — added to section 4 of ``CHECKPOINT_REQUEST`` so the partner does not cut its checkpoint short.
T15_CHECKPOINT_FULL_REPLY = "This one is for you, not a closing note: write it in full."

#: Row 20 — ``--sync`` error text (exit 1) when a caller has no address for a marked partner to answer.
T20_SYNC_NO_ADDRESS = "{handle} ended its Turn and sent nothing to this command. It can only answer an address."

#: Row 22 — last sentence of the quota-continuation note under the mark (replaces the ``<silent>`` line).
T22_QUOTA_CONTINUATION_DONE = "If that work is done by now, send nothing."

#: Row 23 — hosted generated-image note under the mark ("in your reply" -> "in the words you send").
T23_HOSTED_IMAGE_LINE = "   Not sent automatically; to show it, include ![caption]({uri}) in the words you send."


def speaking_section(handle: str) -> str:
    """Render Row 3 (``## Speaking``) with the partner's own handle in the example."""
    return T03_SPEAKING_SECTION.format(handle=str(handle or "").strip())


def cli_input_source(*, number: int | None = None, run_id: str = "") -> str:
    """Render Row 11 (CLI input label inside ``[Harness: ...]``) under the mark."""
    if type(number) is int and number > 0:
        return T11_CLI_INPUT_HEADER.format(number=number)
    clean_run_id = str(run_id or "").strip()
    if clean_run_id:
        return T11_CLI_UNNUMBERED_HEADER.format(run_id=clean_run_id)
    return T11_CLI_UNNUMBERED_BARE


def sync_no_address_message(handle: str) -> str:
    """Render Row 20 error message for a ``--sync`` caller without an address."""
    return T20_SYNC_NO_ADDRESS.format(handle=str(handle or "").strip())
