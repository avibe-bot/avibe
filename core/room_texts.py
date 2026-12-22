"""The words a Bot reads for ``vibe room rewrite`` / ``vibe room withdraw``, as data.

Product owns every string; code only picks a key and fills the named slots. ``{ref}`` is
``<message id>@<revision>``. A replay has its own words: the first receipt says what that call
did, not what the chat shows now.
"""

OFFER = """\
[The user has not replied to your last message ({ref}). A message you send now is added below it and can notify them. Rewriting replaces your last message in place and does not notify them:
vibe room rewrite {ref} --text-file - <<'REWRITE_END'
(the whole new text, buttons included)
REWRITE_END
vibe room withdraw {ref} takes its text off the chat.]"""

HELP = {
    "room": """\
usage: vibe room {rewrite,withdraw} ...
Change the last message you sent in your chat with the user, until they reply to it.
  rewrite REF --text-file -   Replace it with a new text
  withdraw REF                Take its text off the chat
REF names one message and its revision (msg_...@3). Avibe gives it to you with an input when a change is possible, and again after each rewrite. A message sent to an IM app cannot be changed.
""",
    "rewrite": """\
usage: vibe room rewrite REF --text-file PATH
Replace your last message in place. The whole new text, buttons included, is read from PATH, or from standard input when PATH is "-". The user gets no notification. Refused once the user has replied.
Example:
vibe room rewrite msg_000648a1f3c2e0b19d4e7a2@3 --text-file - <<'REWRITE_END'
The new text.
REWRITE_END
""",
    "withdraw": """\
usage: vibe room withdraw REF
Take the text and buttons of your last message off the chat. The row stays and says when it was withdrawn. A notification already shown on a device keeps the old words. Refused once the user has replied.
""",
}

DONE = {
    "rewritten": "Rewritten; it is now {ref}. The user's chat shows the new text in its place; the rewrite sent no notification. A final message of this Turn would still be added below it; <silent>...</silent> adds none.",
    "withdrawn": "Withdrawn ({ref}). Its text is off the user's chat; a notification already shown keeps the old words. A final message of this Turn would still be added; <silent>...</silent> adds none.",
}
REPLAYED = {
    "rewritten": "An earlier run of this command already made the change, as {ref}. This run changed nothing. A final message of this Turn would still be added; <silent>...</silent> adds none.",
    "withdrawn": "An earlier run of this command already withdrew it ({ref}). This run changed nothing. A final message of this Turn would still be added; <silent>...</silent> adds none.",
}

REFUSED = {
    "frozen": "Not changed. The user has replied, so that message can no longer be changed. What you write next is a new message.",
    "superseded": "Not changed. {ref} can no longer be changed. What you write next is a new message.",
    "stale": "Not changed. {ref} is an older revision; the user's chat shows {current_ref}.",
    "inactive": "Not changed. This needs a running Turn of the Bot that sent {ref}, in its own chat with the user.",
    "disabled": "Not changed. Changing a sent message is turned off in this Avibe.",
    "im_not_editable": "Not changed. This Turn has, or may have, input from an IM room; such a Turn cannot change a message. What you write next is a new message.",
    "unsupported_content": "Not changed. A message with an attachment, an image, a card or a Vault marker cannot be rewritten or withdrawn, and a new text cannot contain one (`![`, `file://` and `$<` count as one). The old text is still shown.",
    "invalid_text.empty": "Not changed. The new text has no words to show.",
    "invalid_text.too_long": "Not changed. The new text has {count} characters; the limit is {limit}.",
    "invalid_text.not_utf8": "Not changed. The new text is not valid UTF-8.",
    "invalid_request": "Not changed. Expected: vibe room rewrite REF --text-file PATH, or vibe room withdraw REF.",
    "service_unavailable": "This call changed nothing: a fault inside Avibe. The same command may work on a second try; if it fails again, what you write next is a new message.",
    "execution_unknown": "It is not known whether the change was made. Running the same command again, with the same text, is safe: the change is made at most once, and the answer names the revision it made.",
}
