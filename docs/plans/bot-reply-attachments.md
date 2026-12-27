# Files in a Bot's room reply

## Background

A Bot answers a bound IM room with its `reply` tool
(`modules/agents/vibey/reply.py`). Until now the tool refused any reply with a
`file://` link, button block or secret request as `unsupported`, while an
Agent's final reply already uploads `file://` links as attachments
(`MessageDispatcher._upload_file_links`). That path checked only that the link
named a regular file outside the live SQLite databases, and dropped a file it
could not send with a log line.

## Goal

- A room reply can carry images and files; buttons and secret requests stay
  `unsupported`.
- One admission and one upload path for both senders, on every platform.
- No internal state, Vault storage or credential file leaves the machine
  through a link, whichever sender writes it, including through a symlink.
- The receipt says which file went, which did not and why; text is never sent
  twice because a file failed.

## Solution

`core/reply_attachments.py` owns admission and upload:

- `admit` decides from the link's name and `stat` only, so a refused file is
  never opened: a lexical check on the path as written, then `stat` (missing,
  directory, FIFO/socket/device), then the same check on the `realpath`, then
  the existing live-database guard, then the size limit.
- Refused places: the Avibe home's `config`, `state`, `run`, `runtime`, `logs`
  and `show-git` (for the current, default and legacy homes, both as written
  and resolved), `AVAULT_HOME`, any `.ssh` or `.gnupg` directory. Refused
  names: `machine.key`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, SSH private key
  names, `.env`, `.env.*`, `credentials`, `credentials.json`, `.netrc`,
  `_netrc`, `.pgpass`, `.git-credentials`. User content in the home
  (`attachments`, `bots`, `show`) and the generated or snapshotted images in
  `state/media/generated-images` and `state/agent_core/media` stay sendable;
  a link from there into the rest of `state` is still refused.
- The limit is the smaller of the client's `max_upload_bytes` (Discord and
  Slack reuse their existing transport caps; Telegram 50 MiB; Lark 30 MiB;
  WeChat states none) and `runtime.attachment_max_bytes` (default 100 MiB).
  Discord and Slack also enforce their cap while reading.
- `upload` is the final reply's former video/image/file selection, with the
  image-to-file fallback as a predicate. The reply tool falls back only after
  a definite rejection, so an image that may have arrived is not sent again.

The dispatcher keeps its behaviour for what it can send and skips what
admission refuses (WeChat still offers a download link for a file over the
limit). Discord's file upload now goes through the same exact-room target
check as its text (`_send_target`), so a file cannot reach a parent channel,
another DM recipient or a disabled guild.

The reply tool admits every file before sending anything
(`attachment_refused` / `attachments_unsupported` send nothing), sends the
text, then each file into the same room and thread, rechecking the binding,
the Bot and the transport before every part. Text keeps `message_id`, `parts`
and `parts_sent`; files are reported in `files` with `sent`, `failed`,
`uncertain`, `refused` or `not_sent`. A file-stage failure is `failed` (or
`uncertain` if any file is); the at-most-once claim keeps a retried call from
sending anything again, and the model sends only the failed files in a new
call.

## Decisions

- `logs` and `show-git` are refused with the state directories: logs can hold
  sensitive context. A user who wants a log file sent copies it out first.
- `*.key` and `*.pem` follow the requested rule even though Keynote files and
  certificates match; `id_*` is narrowed to SSH key names so `id_card.png` is
  sendable.
- Files are reported with the path as written; no reason carries content.

Scenario: `MESSAGE-DELIVERY-348` (`tests/scenarios/message_delivery/catalog.yaml`).

## Todo

- [x] Shared admission and upload, used by both senders
- [x] Reply tool files, receipt, docs (en/zh)
- [x] Tests: `tests/test_reply_attachments.py`, Discord and Slack reply cases in
  `tests/test_vibey_bot_reply.py`, dispatcher admission case
