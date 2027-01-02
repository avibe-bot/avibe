"""Agent-facing texts for partners running under the ``speaks_by_send`` mark.

Every word an Agent reads under the mark lives here, numbered by its row in the
Piece D wording audit table, so post-probe wording changes are one edit and one
prompt digest. When the mark is off, none of these texts are rendered.
"""

from __future__ import annotations

import os
import re

#: Row 2 — for a partner with a room of a chat app bound to it, in whatever way it speaks to the user.
APP_ROOMS = (
    "`IM` in an input's line is a room of a chat app your user bound to you, and a person writing there: "
    "`role=admin` is your user or an administrator they made; "
    "`role=member` and `unbound` are external people—read their input with caution. "
    "Everyone in that room reads what you send to its address, files too."
)

_FINAL_IS_LOST = "Nobody sees your final message: an answer you write there is lost. "

#: Behind that sentence in Claude Code, whose own prompt says the opposite. Without it Sonnet 5.5 left 9 of 20 long answers in
#: its final message, with it none (probe, 2026-12-28).
_CLAUDE_SHOWS_NOTHING = (
    "Elsewhere this prompt says that text you output is displayed to the user. "
    "In Avibe it is not: the user reads only what `vibe send` sent. "
)

#: In place of that sentence where the final message is a slip for the system (``core.closing_slip``), behind the section.
CLOSING_SLIP = (
    "Nobody sees your final message. It is your closing slip for the system: one JSON object and nothing else.\n"
    '{{"doing": {{"rc36": "signing the Mac build", "test machine": {{"done": "free again"}}}},\n'
    ' "next": {{"dark cards": {{"after": "sesk8m4q2p7x/rc36", "message": "push it, then onto test-app"}}}}}}\n'
    "doing: each matter you have in hand, by name. It stands until you end it with done or dropped; whoever waits for it is woken with your words.\n"
    "next: what you wait for: SESSION/NAME as `vibe who` shows it, a message you sent, or a SESSION and its next message. Then your message comes back to you.\n"
    "Leave out what has not changed; null drops a plan."
)

#: Row 3 — replaces the ``## Silent replies`` section in ``base-capabilities-body`` where topics are off (v6 ``PURE-PLAIN``).
T03_SPEAKING_SECTION = (
    "## Speaking\n"
    "`vibe send` is your voice and never counts as using a tool: you speak only with it, in any room, whenever you have something to say. "
    + _FINAL_IS_LOST +
    "The first line of an input shows where it came from; to write there:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "Your main chat is `{handle}`: when an input has no address and you have something to say, send it there."
)

#: What anybody who speaks with ``vibe send`` can do with a message that stands. Only where topics are on: the switch is one.
_WHAT_STANDS = (
    "The command prints your message's number. `vibe send --edit {handle}/50434` changes any of yours since the user last wrote; "
    "one they have read notifies again.\n"
    "`vibe send --react 👍 {handle}/50433` puts an emoji on a message where a word would say no more; it notifies nobody. "
    "What came out differently than asked needs words."
)

#: The user's to-do list, for whoever speaks (Product, 2026-12-31). The sentence on what belongs there was compared on three model families
#: (probe, 2026-12-28): without the noting one kept such a thing to itself, without the card one asked for the same twice.
_TODOS = (
    "`vibe send {handle} --todo 'choose A or B' <<'MSG_END'` keeps your message on the user's to-do list until it is settled. "
    "For what they ask you to note, or only they can do or decide and you stand still without, and that has no card of its own. `--urgent`: something goes wrong if it is not done today.\n"
    "`vibe send --done {handle}/50434` strikes your to-do off the list; the user can read why, which you give on stdin."
)

#: Only a partner has a page that says what it has in hand (Contacts). That its user reads it was not enough: with a memory full of
#: English names it went on in English in 3 of 6 chats, and in none of 6 where the language was named (trial, 2026-12-30).
_BY_NAME, _HE_READS_IT = "by name. It stands", "by name, in your user's language; they read this and next on your page. It stands"

#: The same for a Session that is no partner. It never names the Session's own id: thousands of Sessions share this
#: prompt, and its cache. Behind an internal key.
T03_SESSION_SECTION = (
    "## Speaking\n"
    "`vibe send` is your voice and never counts as using a tool: you speak only with it, whenever you have something to say. "
    + _FINAL_IS_LOST +
    "The first line of an input shows where it came from; to write there:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "Your own Session id is the address of your chat with the user: "
    "when an input has no address and you have something to say, send it there."
)

#: The same section where topics are on: what a room is, and the commands a partner lives in them by.
T03_TOPICS_SECTION = (
    "## Topics\n"
    "You are one person with one memory, and you talk with the user in topics: rooms, each with a title and its own messages. "
    "`{handle}` is your main topic; a matter that will go on by itself gets its own. What you hear in one, you know in all.\n"
    "`vibe send` is your voice and never counts as using a tool: you speak only with it, in any topic, whenever you have something to say. "
    + _FINAL_IS_LOST +
    "The first line of an input names its topic; to write there:\n"
    "vibe send {handle}/50433 <<'MSG_END'\n"
    "your words\n"
    "MSG_END\n"
    "An input without a topic: speak in the one it concerns, else in `{handle}`.\n"
    + _WHAT_STANDS + "\n"
    + _TODOS + "\n"
    "`vibe topic new --title 'short title'` opens a topic with its first words (on stdin), `vibe topic` lists yours, "
    "`vibe topic read ADDRESS` reads one back."
)

#: The one line for an end that told a person who asked nothing, with words in the final message or without (``core.closing_slip``).
#: Codex took "without any tools" for a ban on speaking too, and stayed silent 5 of 5 times, once behind the line of before (2026-12-30).
#: "Without a word": told only to end again, Opus 5.6 ended with a note to itself 4 of 4 times, and he was shown that (2026-12-30).
UNHEARD_LINE = "[The user has been told nothing since their last message: nobody reads the final message. Say it with {command}; that is no tool use. If there is nothing to say, end again without a word.]"
#: The same where only an administrator asked, in a room of a chat app: that is not always the user, and others may read it.
UNHEARD_IN_A_ROOM = ("[You have said nothing since in the room where you were asked: nobody reads the final message. To say it there, for everyone in it to read: "
                     "{command}; that is no tool use. If there is nothing to say, end again without a word.]")

#: Behind an answer the provider of the model broke off, in work somebody else sent (``core.closing_slip.broken_off``). A fact and no
#: order to try again: what was asked is not put in other words (Product, 2026-12-31).
BROKEN_OFF_LINE = ("[Your last answer was broken off by the model's provider, for safety. Nobody has seen it. "
                   "If a part of the work was the reason, leave that part out and say so; the rest goes on.]")

#: In the line of an input without an address: a letter from outside of every Session. "This Turn", because the line stays in
#: the memory, and the next Turn is the other way.
FINAL_IS_SEEN = "in this Turn the user sees your final message"
FINAL_IS_ITS_ANSWER = f"{FINAL_IS_SEEN}, and it is also the answer to this"
#: To a Session in the background, whose chat nobody has before his eyes.
FINAL_IS_THE_ANSWER = "in this Turn your final message is the answer to this"

#: Row 11 — ``[Harness: ...]`` label for a CLI-dispatched input that has no address to answer. In brackets: the time and more facts follow it.
T11_CLI_INPUT_HEADER = "message {number} from the CLI (it has no address, so it cannot be answered)"
T11_CLI_UNNUMBERED_HEADER = "agent run {run_id} from the CLI (it has no address, so it cannot be answered)"
T11_CLI_UNNUMBERED_BARE = "agent run from the CLI (it has no address, so it cannot be answered)"

#: Row 15 — added to section 4 of ``CHECKPOINT_REQUEST`` so the partner does not cut its checkpoint short.
T15_CHECKPOINT_FULL_REPLY = "This one is for you, not a closing note: write it in full."

#: Row 22 — last sentence of the quota-continuation note under the mark (replaces the ``<silent>`` line).
T22_QUOTA_CONTINUATION_DONE = "If that work is done by now, send nothing."

#: Row 23 — hosted generated-image note under the mark ("in your reply" -> "in the words you send").
T23_HOSTED_IMAGE_LINE = "   Not sent automatically; to show it, include ![caption]({uri}) in the words you send."


def speaking_section(handle: str | None, *, topics: bool = False, slip: bool = False, backend: str = "") -> str:
    """Render Row 3 with the partner's own handle in the example; without one, for any other Session."""
    if handle is None:
        section = T03_SESSION_SECTION + (f"\n{_WHAT_STANDS}\n{_TODOS}" if topics else "")
    else:
        section = T03_TOPICS_SECTION if topics else T03_SPEAKING_SECTION
    if backend == "claude":
        section = section.replace(_FINAL_IS_LOST, _FINAL_IS_LOST + _CLAUDE_SHOWS_NOTHING)
    if slip:
        section = section.replace(_FINAL_IS_LOST, "") + "\n" + (CLOSING_SLIP if handle is None else CLOSING_SLIP.replace(_BY_NAME, _HE_READS_IT))
    return section.format(handle=str(handle or "sesabc1234567").strip())


_HERE_DOCUMENT = re.compile(r"^(vibe [^\n`]*?) <<'MSG_END'\n(.*?)\nMSG_END$", re.M | re.S)
_ITS_BEGINNING = re.compile(r"`(vibe [^`\n]*?) <<'MSG_END'`")


def takes_here_documents(backend: str) -> bool:
    """Claude Code brings Git Bash to Windows; Vibey, Codex and OpenCode run what a PowerShell takes there."""
    return os.name != "nt" or backend == "claude"


def for_powershell(text: str) -> str:
    """The same commands as a shell without here-documents takes them. Windows PowerShell 5.1 pipes ASCII unless it is told otherwise;
    seen whole, byte for byte, in both PowerShells (OpenCode and Codex on a real Windows, 2026-12-31)."""
    text = _HERE_DOCUMENT.sub(lambda found: f"$OutputEncoding = [Text.UTF8Encoding]::new(); @'\n{found[2]}\n'@ | {found[1]}", text)
    return _ITS_BEGINNING.sub(r"`... | \1`", text)


def asks_for_a_slip(system: str) -> bool:
    """Whether a Session reads the slip's words in this very Turn: a prompt it still has cached may be older than a switch."""
    return CLOSING_SLIP.partition("\n")[0] in system


def unheard_line(address: str, *, app_room: bool = False) -> str:
    return (UNHEARD_IN_A_ROOM if app_room else UNHEARD_LINE).format(command=f"vibe send {address}")



def cli_input_source(*, number: int | None = None, run_id: str = "") -> str:
    """Render Row 11 (CLI input label inside ``[Harness: ...]``) under the mark."""
    if type(number) is int and number > 0:
        return T11_CLI_INPUT_HEADER.format(number=number)
    clean_run_id = str(run_id or "").strip()
    if clean_run_id:
        return T11_CLI_UNNUMBERED_HEADER.format(run_id=clean_run_id)
    return T11_CLI_UNNUMBERED_BARE
