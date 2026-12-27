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

#: Row 3 — replaces the ``## Silent replies`` section in ``base-capabilities-body`` where topics are off (v6 ``PURE-PLAIN``).
T03_SPEAKING_SECTION = (
    "## Speaking\n"
    "You speak only with `vibe send`, in any room, whenever you have something to say. "
    "Nobody sees your final message: an answer you write there is lost. "
    "The first line of an input shows where it came from; to write there:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "Your main chat is `{handle}`: when an input has no address and you have something to say, send it there."
)

#: The same section where topics are on: what a room is, and the commands a partner lives in them by.
T03_TOPICS_SECTION = (
    "## Topics\n"
    "You are one person with one memory, and you talk with the user in topics: rooms, each with a title and its own messages. "
    "`{handle}` is your main topic; a matter that will go on by itself gets its own. What you hear in one, you know in all.\n"
    "You speak only with `vibe send`, in any topic, whenever you have something to say. "
    "Nobody sees your final message: an answer you write there is lost. "
    "The first line of an input names its topic; to write there:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "An input without a topic: speak in the one it concerns, else in `{handle}`.\n"
    "The command prints your message's number. `vibe send --edit {handle}/50434` changes it until the user writes below it "
    "and notifies nobody, so a result is a new message.\n"
    "`vibe topic new --title 'short title'` opens a topic with its first words (on stdin), `vibe topic` lists yours, "
    "`vibe topic read ADDRESS` reads one back."
)

#: The one line for words a Session left in its final message although nobody was told (``core.closing_slip``).
UNHEARD_LINE = "[Nobody reads the final message. To say this to the user: vibe send {address}]"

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


def speaking_section(handle: str, *, topics: bool = False) -> str:
    """Render Row 3 with the partner's own handle in the example."""
    return (T03_TOPICS_SECTION if topics else T03_SPEAKING_SECTION).format(handle=str(handle or "").strip())


def unheard_line(address: str) -> str:
    return UNHEARD_LINE.format(address=address)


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
