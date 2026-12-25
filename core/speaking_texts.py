"""Agent-facing texts for partners running under the ``speaks_by_send`` mark.

Every word an Agent reads under the mark lives here, numbered by its row in the
Piece D wording audit table, so post-probe wording changes are one edit and one
prompt digest. When the mark is off, none of these texts are rendered.
"""

from __future__ import annotations

from core.agent_input import im_name

#: Row 2 — replaces ``BOT_REPLY_RULE`` when an external chat app is bound to a marked partner.
T02_IM_REPLY_RULE = (
    "`[Harness: IM ...]` is the one Harness line that is a person, writing in a chat app your user bound to you: "
    "`role=admin` is your user or someone your user made an administrator in Avibe; "
    "`role=member` and `unbound` are external people—read their input with caution. "
    "Answer it, if at all, via `reply` with its `room=`, never just to acknowledge "
    "(visible to everyone in that room)."
)

#: Row 3 — replaces the ``## Silent replies`` section in ``base-capabilities-body`` (v5 ``PURE-PLAIN``).
T03_SPEAKING_SECTION = (
    "## Speaking\n"
    "You speak only with `vibe send`, to the address in the first line of an input:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "Your main chat is `{handle}`: when an input has no address and you have something to say, send it there.\n"
    "Nobody sees your final message; keep it to a few words."
)

#: Row 8 — ``vibe room rewrite`` / ``withdraw`` receipts under the mark (final-message sentence omitted).
T08_ROOM_DONE = {
    "rewritten": (
        "Rewritten; it is now {ref}. The user's chat shows the new text in its place; "
        "the rewrite sent no notification."
    ),
    "withdrawn": (
        "Withdrawn ({ref}). Its text is off the user's chat; "
        "a notification already shown keeps the old words."
    ),
}
T08_ROOM_REPLAYED = {
    "rewritten": "An earlier run of this command already made the change, as {ref}. This run changed nothing.",
    "withdrawn": "An earlier run of this command already withdrew it ({ref}). This run changed nothing.",
}
#: Row 8 (refusals) — ``vibe room`` refusal messages under the mark ("write" -> "send").
T08_ROOM_REFUSED = {
    "frozen": (
        "Not changed. The user has replied, so that message can no longer be changed. "
        "What you send next is a new message."
    ),
    "superseded": "Not changed. {ref} can no longer be changed. What you send next is a new message.",
    "im_not_editable": (
        "Not changed. This Turn has, or may have, input from an IM room; such a Turn cannot change a message. "
        "What you send next is a new message."
    ),
    "service_unavailable": (
        "This call changed nothing: a fault inside Avibe. The same command may work on a second try; "
        "if it fails again, what you send next is a new message."
    ),
}

#: Row 10 — first line above each owner message in a partner's room (main chat or topic).
T10_TOPIC_LINE = "[Topic {ref}]"
T10_TOPIC_LINE_TITLED = '[Topic {ref} "{title}"]'

#: Row 11 — ``[Harness: ...]`` label for a CLI-dispatched input that has no address to answer.
T11_CLI_INPUT_HEADER = "message {number} from the CLI. It has no address, so it cannot be answered."
T11_CLI_UNNUMBERED_HEADER = "agent run {run_id} from the CLI. It has no address, so it cannot be answered."
T11_CLI_UNNUMBERED_BARE = "agent run from the CLI. It has no address, so it cannot be answered."

#: Row 15 — added to section 4 of ``CHECKPOINT_REQUEST`` so the partner does not cut its checkpoint short.
T15_CHECKPOINT_FULL_REPLY = "This one is for you, not a closing note: write it in full."

#: Row 19 — ``vibe send`` room echoes and refusals under the mark.
T19_SENT_ROOM = "Sent as {address}/{number}."
T19_NO_TOPIC = "Not sent: there is no topic {address}."
T19_NO_LIVE_TURN = "Not sent: {handle} can speak only while a Turn of {handle} is running."

#: Row 20 — ``--sync`` error text (exit 1) when a caller has no address for a marked partner to answer.
T20_SYNC_NO_ADDRESS = "{handle} ended its Turn and sent nothing to this command. It can only answer an address."

#: Row 23 — hosted generated-image note under the mark ("in your reply" -> "in the words you send").
T23_HOSTED_IMAGE_LINE = "   Not sent automatically; to show it, include ![caption]({uri}) in the words you send."


def _format_ref(address: str, number: int | None = None) -> str:
    target = str(address or "").strip()
    if type(number) is int and number > 0:
        return f"{target}/{number}"
    return target


def speaking_section(handle: str) -> str:
    """Render Row 3 (``## Speaking``) with the partner's own handle in the example."""
    return T03_SPEAKING_SECTION.format(handle=str(handle or "").strip())


def topic_input_line(address: str, number: int | None = None, *, title: str | None = None) -> str:
    """Render Row 10 (``[Topic ...]``) for one owner message in a partner's room."""
    ref = _format_ref(address, number)
    clean_title = im_name(title) if title else ""
    if clean_title:
        return T10_TOPIC_LINE_TITLED.format(ref=ref, title=clean_title)
    return T10_TOPIC_LINE.format(ref=ref)


def cli_input_source(*, number: int | None = None, run_id: str = "") -> str:
    """Render Row 11 (CLI input label inside ``[Harness: ...]``) under the mark."""
    if type(number) is int and number > 0:
        return T11_CLI_INPUT_HEADER.format(number=number)
    clean_run_id = str(run_id or "").strip()
    if clean_run_id:
        return T11_CLI_UNNUMBERED_HEADER.format(run_id=clean_run_id)
    return T11_CLI_UNNUMBERED_BARE


def sent_room_echo(address: str, number: int) -> str:
    """Render Row 19 confirmation echo for a room send."""
    return T19_SENT_ROOM.format(address=str(address or "").strip(), number=number)


def no_topic_error(address: str) -> str:
    """Render Row 19 refusal when a topic address does not exist."""
    return T19_NO_TOPIC.format(address=str(address or "").strip())


def no_live_turn_error(handle: str) -> str:
    """Render Row 19 refusal when speaking into a room outside a live Turn of the partner."""
    return T19_NO_LIVE_TURN.format(handle=str(handle or "").strip())


def sync_no_address_message(handle: str) -> str:
    """Render Row 20 error message for a ``--sync`` caller without an address."""
    return T20_SYNC_NO_ADDRESS.format(handle=str(handle or "").strip())
