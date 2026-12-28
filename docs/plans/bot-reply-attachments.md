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

## Review correction contract

The review corrections stay within attachment admission, the controller's
upload-limit projection, and native attachment delivery:

- A media directory symlink must never make another protected tree sendable,
  through either the link or its target. The existing symlink tests covered
  files inside a real media directory, not replacement of the directory itself.
  Relocated Avibe homes and state directories must still permit ordinary media.
- Relative and explicitly empty `AVAULT_HOME` values protect the store selected
  by the Vault launcher's cwd anchoring. Existing coverage used an absolute path.
- A saved upload limit survives V2 loading and controller projection, whether
  below or above the default, while respecting the transport cap. Existing tests
  supplied a synthetic `.runtime` that the controller does not receive.
- Filesystem traversal through a directory symlink followed by `..` must upload
  the requested file, with its actual size, rather than a lexical neighbour.
  Existing symlink tests did not include parent traversal.
- Telegram attachment-only replies carry both the requested message and topic
  in native multipart payloads, including image and video/file paths. Existing
  reply-target coverage exercised text and Slack attachments.
- Explicit Lark image/file upload and message API rejections are definite;
  image rejection permits file fallback, while transport failures stay uncertain
  and never retry. Existing fallback coverage used Discord HTTP exceptions.

The regressions live at shared admission/limit ownership and the reply tool's
real adapter boundary. The dispatcher test uses the real controller projection.

Validation of the review corrections:

- The final isolated-home run of the attachment/reply/system-block suites,
  related Telegram/Lark/config/controller suites, and service database reads
  passed all 583 tests.
- Against the original production modules from `dcd3c2300`, the regression
  selection produced 27 expected failures and 5 compatibility/uncertainty
  passes. Each reviewed defect fails for its intended reason.
- Ruff 0.4.9 on all changed Python files, `check_sqlite_results.py` on the
  changed core module, and `git diff --check` passed.

Windows path comparisons also normalize ordinary, extended-length (`\\?\`)
and device-prefixed (`\\.\`) drive/UNC spellings on both candidates and roots.
Case and separator normalization applies to protected homes, Vault, state/media
exceptions and credential components. Other device namespaces are refused
because they have no safe lexical filesystem equivalent. Stat and upload keep
the original path and its filesystem traversal semantics.

The owning-boundary regression is
`test_windows_attachment_policy_compares_equivalent_namespaces`: it uses
`ntpath` and `PureWindowsPath` behind module-local OS facades on Linux. Previous
coverage used only host-native POSIX spellings, missing Windows namespace
aliases. The test checks both protection and allowed media/ordinary files for
drive and UNC paths, with prefixes on either side, mixed separators and case,
and non-filesystem device namespaces.

The Windows correction passed the same 15-file isolated validation set (601
tests). All 18 new cases fail against `e795a9d0d` for the intended namespace or
device-path reason. Changed-file Ruff 0.4.9, the core SQLite result check and
the whitespace check passed. Native Windows host execution remains outside
this Linux validation.

Further review corrections preserve two invariants:

- Every containing state root enforces its own media exception independently.
  A custom state root relocated into another home's media directory must still
  protect its settings through either spelling. Previous relocation tests did
  not overlap two homes' state/media trees. The admission regression covers
  default and legacy homes, both media trees, aliases and direct paths, while
  keeping files inside the relocated root's own media directory sendable.
- Explicit attachment rejection remains definite through the full adapter
  path; timeouts and server failures remain uncertain. WeChat's three native
  attachment send methods preserve `SendRejected`. Its CDN facade preserves
  iLink preparation rejections and typed CDN HTTP errors, and `get_upload_url`
  identifies explicit protocol error codes. Previous tests stubbed the CDN
  facade and did not check reply receipts or safe image fallback through it.
  The reply regression covers image/file/video sends, preparation refusals,
  CDN 4xx/5xx, and send timeouts through the real adapter and CDN pipeline.

The adapter sweep also found Slack SDK binary-upload 4xx responses converted
to a generic `SlackRequestError`. The adapter recognizes only that SDK error
shape, returns a sanitized `SendRejected`, and leaves 5xx/unknown errors
uncertain. Its regression drives the real SDK's conversion and checks that
upload completion never runs and provider response bodies stay out of receipts.
Discord, Telegram, Lark and multi propagate their upload errors; base image and
video fallbacks delegate without catching them. No other root-relative positive
exceptions exist in the shared admission policy.

Validation: the previous 15-file isolated set plus WeChat bot/CDN/auth/download,
multi-platform runtime and Slack DM tests passed all 831 tests. Before fixes,
the new state/WeChat cases produced 16 intended failures and 6 uncertainty
passes; Slack produced one intended 4xx failure and one 5xx uncertainty pass.
Changed-file Ruff 0.4.9, the core SQLite result check and whitespace check passed.

The closing-net consumer counts confirmed text parts and sent file entries as
delivery even when the overall reply receipt reports attachment failure. It
does not request another model round just to repeat an already delivered answer.
The existing closing-slip IM regression now covers successful, partially sent,
uncertain, failed, refused and not-sent receipts; the two partial-delivery cases
fail before this consumer fix. Overall failure receipts remain unchanged.

Every test cited by `MESSAGE-DELIVERY-348` names that ID in its own docstring;
module docstrings and adjacent comments do not meet the catalog's evidence
contract. The catalog citations remain unchanged: the focused review
regressions stay uncited rather than expanding the scenario's evidence list.
