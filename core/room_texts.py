"""The words a Bot reads for ``vibe room rewrite`` / ``vibe room withdraw``, as data.

Product owns every string; code only picks a key and fills the named slots. ``{ref}`` is
``ADDRESS/NUMBER`` (or legacy ``<message id>@<revision>``).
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
Change your latest message in a room until a person writes there after it.
  rewrite REF [--text-file PATH]   Replace it in place (reads standard input by default)
  withdraw REF                     Take its text off the chat
REF is the ADDRESS/NUMBER printed when you sent it (for example product/50434 or topk7m2x9qf4c/2); msg_...@N also works. A message sent to an IM app cannot be changed.
""",
    "rewrite": """\
usage: vibe room rewrite REF [--text-file PATH]
Replace your latest message in a room in place. The whole new text, buttons included, is read from standard input, or from PATH when --text-file is given ("-" also reads standard input). No notification is sent. Refused once a person writes after it.
Example:
vibe room rewrite product/50434 <<'MSG_END'
The new text.
MSG_END
""",
    "withdraw": """\
usage: vibe room withdraw REF
Take the text and buttons of your latest message in a room off the chat. The row stays and says when it was withdrawn. A notification already shown on a device keeps the old words. Refused once a person writes after it.
Example:
vibe room withdraw product/50434
""",
}

DONE = {
    "rewritten": "Rewritten ({ref}). The user's chat shows the new text in its place; no notification was sent. A final message of this Turn would still be added below it; <silent>...</silent> adds none.",
    "withdrawn": "Withdrawn ({ref}). Its text is off the user's chat; a notification already shown keeps the old words. A final message of this Turn would still be added; <silent>...</silent> adds none.",
}
REPLAYED = {
    "rewritten": "Already made ({ref}); this run changed nothing. A final message of this Turn would still be added below it; <silent>...</silent> adds none.",
    "withdrawn": "Already withdrawn ({ref}); this run changed nothing. A final message of this Turn would still be added; <silent>...</silent> adds none.",
}

REFUSED = {
    "not_partner": "Not changed. Only a partner's own Session can run vibe room.",
    "not_owner": "Not changed. This requires the instance owner's authority; a member's Turn cannot change a sent message.",
    "not_running": "Not changed. A partner can change a sent message only while its own Turn is running.",
    "not_yours": "Not changed. There is no message of yours at {ref}. Use the address/number printed when you sent it.",
    "frozen": "Not changed. A person has written in that room since, so that message can no longer be changed. What you write next is a new message.",
    "superseded": "Not changed. {ref} is no longer the latest changeable message in that room. What you write next is a new message.",
    "stale": "Not changed. {ref} is an older revision; the user's chat shows {current_ref}.",
    "disabled": "Not changed. Changing a sent message is turned off in this Avibe.",
    "im_not_editable": "Not changed. This Turn has, or may have, input from a chat app, so main-chat messages cannot be changed in it (topics still can). What you write next is a new message.",
    "unsupported_content": "Not changed. A message with an attachment, an image, a card or a Vault marker cannot be rewritten or withdrawn, and a new text cannot contain one (`![`, `file://` and `$<` count as one). The old text is still shown.",
    "invalid_text.empty": "Not changed. The new text has no words to show.",
    "invalid_text.too_long": "Not changed. The new text has {count} characters; the limit is {limit}.",
    "invalid_text.not_utf8": "Not changed. The new text is not valid UTF-8.",
    "invalid_request": "Not changed. Expected: vibe room rewrite ADDRESS/NUMBER <<'MSG_END' (or --text-file PATH), or vibe room withdraw ADDRESS/NUMBER.",
    "service_unavailable": "This call changed nothing: a fault inside Avibe. The same command may work on a second try; if it fails again, what you write next is a new message.",
    "execution_unknown": "It is not known whether the change was made. If nothing else changed the message since, running the same command again is safe.",
}
