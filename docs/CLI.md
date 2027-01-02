# Avibe CLI Reference

## Quick Start

```bash
vibe              # Alias for vibe start
vibe start        # Start Avibe if needed (opens web UI)
vibe start --no-open-browser  # Start/reuse Avibe without opening a browser
vibe status       # Check service status
vibe restart      # Restart all services (use --delay-seconds when agent-triggered)
vibe remote       # Bind this computer and turn on remote access
vibe screenshot   # Capture a local desktop screenshot
vibe stop         # Stop all services
```

## Commands

The `vibe` CLI is mostly called by Agents, so every command follows one grammar
and one output rule.

### Grammar

- **Naming a Session.** `--session-id <id>` is the only way to name a Session.
  A command that acts on one Session (`vibe session get`, `update`, `send-now`,
  `queue list`, `queue remove`, the `vibe show` commands) defaults to the caller
  Session from `AVIBE_SESSION_ID`, as the [Session-owned lists](#session-owned-lists)
  do. Outside an Avibe Agent shell there is no default, and the command fails
  with `missing_caller_session`.
- **Creating a Show Page.** Run `vibe show new --title 'Family budget'` from an
  Avibe Agent shell to create a private Show Page in its own background Session.
  It uses the calling Session's Agent, working directory, and project without
  starting an Agent turn. Edit the returned `path` and pass the returned
  `session_id` to later `vibe show` commands for that page.
- **Naming anything else.** Agent names, run, task, watch, and Vault secret
  ids, and a queued message id are positional:
  `vibe session queue remove <message-id> --session-id <id>`.
- **Message text.** `--message-file - <<'MSG_END'`, the text on the lines below and
  `MSG_END` last, on every command that sends or stores a message: inside double
  quotes the shell runs backticks and `$`, a quoted heredoc does not.
  `--message '<line>'` is for a line without quotes, backticks or `$`;
  `--message-file PATH` reads a file.
- **Visibility.** `--visible` makes a new or forked Session from `vibe agent run`
  user-facing (new delegated Sessions are background by default).
  `vibe session update` takes `--visible` or `--hidden`.
- **One spelling.** There are no aliases, hidden compatibility flags, or
  deprecated commands; a removed spelling fails as an unknown argument.

### Output

- **Agent-facing commands** (`agent`, `runs`, `harness`, `session`, `task`,
  `watch`, `show`, `vault`, `data query`, `data skill-usage`, `skill list`, and
  `status`) print one JSON object on stdout:
  `{"schema_version": 1, "ok": true, "kind": "<kind>", ...fields}`. They accept
  `--json`, which changes nothing. `vibe data query --format text` prints rows
  as readable records instead.
- **Failures** of those commands, and every argument error, print the same
  envelope on stderr with `"ok": false`, `"kind": "error"`, a stable `code`, the
  `error` text, and when useful a `hint`, `help_command`, and `details`. The exit
  status is nonzero.
- **Content commands** print the content itself: `vibe skill load` prints Skill
  text, `vibe computer` prints its compact observation format (`--json` returns
  the raw driver payload), `vibe vault run` passes through the output of the
  command it runs, and `vibe debug prompt export` prints its export document.
- **Operator commands** for a person at a terminal print text. `version`,
  `check-update`, `doctor`, `runtime`, `remote` and `autostart` subcommands,
  `screenshot`, and `data retention` print the JSON envelope with `--json`. The service lifecycle
  commands `start`, `stop`, `restart`, `upgrade`, `vibe remote` and `vibe remote login`
  only print progress text and take no `--json`.
- **Language.** CLI help, errors, hints, and notices are English, whatever the
  configured UI language. IM, the Web UI, and notifications follow the
  configured language; the Web doctor panel shows the same diagnostics as
  `vibe doctor` in that language.

### Bounded list output

Agent-facing collection commands share one pagination contract: `vibe agent list`,
`vibe agent models`, `vibe models list`, `vibe models sources`, `vibe runs list`, `vibe session list`,
`vibe session queue list`, Vault list/find/tags, Show Page list/marks,
`vibe data query`, `vibe task list`, and `vibe watch list`. They return 20 rows
by default (`vibe models list --type image` and `vibe models sources` return 100) and accept `--page` and `--limit`. A page holds at most 100 rows: a
larger `--limit` reads 100, and `pagination.limit` reports the limit used. A
`--limit` or `--page` below 1 is an `invalid_pagination` error. There is no
unpaginated `--all` bypass. Follow `pagination.next_command` for the next page
and use the corresponding `show` or `get` command for full record detail.
`vibe skill list` pages the same Skill catalog the system prompt shows, so it
takes `--page` only.

List rows carry only what is needed to decide the next step and omit null,
empty, and zero-valued fields, so an absent field means unset. A Show Page row
is its `session_id`, `visibility`, `active_url` (the URL to share), `path` (the
workspace to edit), and `updated_at`. An Agent row is its `name`, `backend`,
`model`, `reasoning_effort`, `source`, and `updated_at`; a disabled Agent adds
`enabled: false`. A Vault row, the same from `vibe vault list` and
`vibe vault find`, is the secret's `name`, `kind`, `protection`, `fields` (a
multi-field secret adds `default_field`, the field `NAME` alone selects),
`tags`, `description`, `policy`, a keypair's `signing_curve` and
`signing_addresses`, and the current signing state: `always_ask: true` means each
signature needs user approval, while a keypair's `agent_signable: true` only
means an Agent can call `vibe vault sign`. They are independent states; the row
never holds a value. `vibe task show`, `vibe watch show`, `vibe runs show`,
`vibe session get`, `vibe agent show`, and `vibe show status` print the full
record; add `--brief` to print exactly the row the matching list command
prints. A removed Task or Watch shows `lifecycle_state: "removed"` and
`removed_at`, and none of the live fields (`enabled`, health, next fire, or
waiter state) it no longer has.

### Session-owned lists

`vibe harness status`, `vibe runs list`, `vibe task list`, `vibe watch list`,
and `vibe show list` read records that belong to an Agent Session, and share one
scope grammar:

```bash
vibe watch list                          # the caller Session (AVIBE_SESSION_ID)
vibe watch list --session-id sesk8m4q2p7x   # another Session
vibe watch list --global                 # every Session
```

Inside an Avibe Agent shell the caller Session is the default. Outside one there
is no default: pass `--session-id` or `--global`, otherwise the command fails
with `missing_caller_session`. The two flags cannot be combined. Each response
reports the scope it read as `session_id` and `global`, and
`pagination.next_command` repeats the scope flags you passed.

A Session's Runs are the Runs it ran, dispatched from its Agent, or receives a
result from, so delegated work stays visible to the Session that delegated it.
Its Watches are the Watches that follow up in it, its Tasks the Tasks it created
(or that run in it when the creator is unknown or gone), and its Show Page the
page with its id; Watches and Tasks match the Workbench's "this Session" filter.
`vibe harness status` keeps controller faults and any working-directory conflict
that involves the Session.

### Who is doing what: `vibe who`

`vibe who` shows the caller's own tree: what waits on it (Sessions that sent it
a request and wait for the answer, with what they asked), the Sessions it
dispatched that are live or were active in the last 6 hours (one line each), and
what it waits on (its Watches, Tasks and open dispatches). Sessions and Bots are
written as `#<session-id>` and `@<bot:handle>`, which the Web and IM show as
linked titles and names. Without a caller Session (a person at a terminal) it
shows the Bots and every live Session, as before.

```bash
vibe who                      # your tree: what waits on you, open dispatches, active in the last 6 hours, what you wait on
vibe who product              # one Bot: what it has in hand, its matters, open dispatches, and peers active in the last 6 hours
vibe who product --all        # same Bot card with up to 100 matters and 24 hours of recent peers
vibe who ses3eqbd6mtfe        # one Session with every field
vibe who --q quota            # search visible Bots and Sessions active in the last 24 hours matching any word
vibe who --all                # the tree, then Bots and every other Session (one line each, split by 6h / 24h)
vibe who --json               # the same rows as data
vibe who qa@harbor --label Client --unlabel Friend   # give a contact one label and take another off; a Bot (product) the same way
```

A Session's `doing:` is its own line, made of what stands under `doing` in the closing
slip that ends its Turn, when it has written one recently. Otherwise it
shows `last asked:` (one quoted, cut line of the message that started the Session
or last redirected it, omitted when no message backs it). An own line is current until the Session has done three
more Turns or two more hours of activity. After that `last asked:` is shown again
and the line is marked `possibly stale`. `last` is the first sentence of the
latest reply. `waits` lists the Session's armed Watches and Tasks and the Sessions
it dispatched that are still open. Text from conversations is redacted as in the
transcript. An unnamed message Task shows a short preview instead of its ID. A
permanent Bot Session has no `from`: a message to a Bot does not start its Session.

`--bot HANDLE` and `--session-id ID` remain accepted as aliases for positional
`ADDRESS` (an existing Session id shadows a Bot handle of the same spelling).
A Bot card separates open/live dispatches (`dispatched, still open`) from idle
peers active in the last 6 hours (24 with `--all`). Matters come from the Bot’s
open-matters index in `AGENTS.md`; one bullet can list several `name: target`
entries separated by semicolons. `ADDRESS/NUMBER` drops `/NUMBER`. `--q WORDS`
searches strictly the caller's visible projection across Bots and all Sessions
active in the last 24 hours (title, `doing:`, `last asked:`, project, and Bot
matters) — never latest replies, raw message history, or private topics.

`--json` for the default view returns `you`, `waiting_on_you`, `dispatched`,
`recent_dispatched`, `waiting_on` and `others`; `bots` and `sessions` (with
`yours`, `live`, `recent_6h`, `recent`) come with `--all` or when there is no
caller Session. Each Session row carries `backend`.

Like the other Bot commands, `vibe who` is available to whoever manages the instance.
`vibe who set` is gone: it changes nothing and says where the line comes from now.

For a Bot with a mailbox on an Avibe where letters are enabled, `vibe who` also
lists its own addresses (with the writing address first), `vibe who --bot HANDLE`
shows another Bot's writing address when open, and `vibe who --all` adds the
contacts at the end, on other Avibes and with an ordinary address, each with your
user's own name, note and labels for them; `vibe who --q WORD` looks through all of them.
`vibe who ADDRESS --label WORD` gives a Bot or a contact a label of your user's, a
known one or a new one of at most 16 characters, and `--unlabel WORD` takes it off;
both may be repeated. Labels group the list on the Contacts page. They stay on this
Avibe: the Bots here see them, the other side does not. A contact's labels can be
changed by whoever may change its name and note, a Bot's by whoever may rename it.
`vibe who add ADDRESS --say TEXT` proposes a
contact on another Avibe to your user (at most 100 characters in one line), and
`vibe who remove ADDRESS` takes back somebody you proposed for the contacts.

### Changes run in the service

`vibe send`, `vibe inbox`, `vibe outbox`, `vibe agent run`, `vibe task add|update|pause|resume|run|remove`,
`vibe watch add|update|pause|resume|remove`, `vibe session update|send-now`,
`vibe session queue remove`, and `vibe runs cancel` hand the parsed command to
the running Avibe service, which checks the caller and applies it. Reading
commands (`list`, `show`, `get`, `queue list`) still read state directly.

- These commands need a running Avibe service that supports them. They never
  write offline or start the service. `execution: not_executed` means nothing
  was applied: `service_unavailable` when no service answered, and
  `unsupported_operation` from a running service too old for the command. Start
  or update the service explicitly, then try again. `vibe send`, `vibe topic`,
  `vibe inbox`, and `vibe outbox` print plain text instead.
- `execution_unknown` means the change may have been applied, but its answer
  was lost. Inspect the result first (`vibe runs list`, `vibe task show`,
  `vibe watch show`, `vibe session get`); do not retry blindly.
- The CLI reads `--message-file` itself, including stdin (`-`) and shell
  process-substitution descriptors, before the service checks the request, so
  even a request the service then refuses reads (and may wait for) that input.
  Relative paths, a leading `~`, and default directories (`--cwd`, a command
  task's directory) mean your shell's directory and home.
- `vibe watch add` waits for the new Watch's first cycle as before. That wait is
  bounded by the service, which allows longer when many waiters are recovering,
  so the CLI sets no response deadline of its own for it.

## Remote Web UI Access

By default, the Web UI binds to `127.0.0.1:5123` on the machine where Avibe is running.

If you want to open the Web UI from another device, or you installed Avibe on a remote server, bind this computer to your avibe.bot account:

```bash
vibe remote login
```

The command prints a link. Open it on any device, sign in and choose a name; the terminal then shows the account and the address and asks you to confirm. After that it starts the secure tunnel, and Avibe if it is not running.


### `vibe`

Alias for `vibe start`.

```bash
vibe
```

**Behavior:**
- Starts Avibe if needed
- Reuses already-running processes
- Opens the web UI in your browser
- Only warns when it runs an install older than the last activated one: bare `vibe` is also the systemd and launchd entry, so it never refuses to start

### `vibe start`

Start Avibe if needed. Opens the web UI in your browser unless you suppress it.

```bash
vibe start
vibe start --no-open-browser
vibe start --allow-downgrade
```

**Behavior:**
- Reuses the main service and Web UI if they are already running
- Opens the setup wizard at `http://127.0.0.1:5123`
- With `--no-open-browser`, keeps the service/UI lifecycle the same but does not launch a system browser window
- **Preserves running processes** — Use `vibe restart` when you need an explicit restart
- Refuses to run an install older than the last activated one, for example an old `vibe` earlier on `PATH`. The error names both versions and the launcher to run instead; `--allow-downgrade` runs the older build on purpose. The desktop app only warns.
- On macOS and Linux, `vibe start` and `vibe restart` give Avibe, and so every Agent Session, the `PATH` of your login shell when the caller's `PATH` lacks any of its entries, as it does over non-interactive SSH or from cron. A caller that already has every entry, such as a terminal, keeps its own `PATH` unchanged, and entries the caller put ahead of the system ones, such as a service unit's virtualenv, stay first. The login shell runs once per start as `$SHELL -l -i -c`, only `PATH` is read, and when it does not answer within 10 seconds Avibe starts with the caller's `PATH` and says so.
- Started by the desktop app, reuses or replaces only a service and Web UI of that app's own Runtime. If another Avibe is running here, it exits with status 3, says so, and leaves that Avibe running.

### `vibe stop`

Fully stop all Avibe services.

```bash
vibe stop
```

**Behavior:**
- Stops the main service
- Stops the web UI server
- **Terminates OpenCode server** — Use this when you need to restart OpenCode
- Refuses, and stops nothing, when this Avibe is managed by the desktop app. Stop it from the system tray or menu bar. The refusal explains why and exits with status 3.
- Refuses with exit status 3 when run from a shell that belongs to an Agent Session of this same Avibe home, and stops nothing.

### `vibe restart`

Restart Avibe (main service + Web UI). The OpenCode server is terminated as part of the restart.

```bash
vibe restart
vibe restart --delay-seconds 60
vibe restart --allow-downgrade
```

**Behavior:**
- Stops the main service and Web UI, then re-starts them
- Terminates the OpenCode server
- With `--delay-seconds N`, schedules the restart `N` seconds in the future so an active conversation can receive its reply before the restart lands. Prefer this form when an agent is triggering the restart from inside Slack, Discord, Telegram, Lark/Feishu, or WeChat.
- Refuses, like `vibe start`, to restart onto an install older than the last activated one unless you pass `--allow-downgrade`
- Run from inside a desktop app's Runtime, restarts only that Runtime; otherwise it stops nothing, explains why, and exits with status 3. A restart from the Web UI shows the same refusal instead of restarting.
- When an installed Avibe Desktop manages the running Avibe, refuses to restart from an older `vibe` installation: restarts nothing, names the command to use instead, and exits with status 3. The restart job checks again before it stops anything; if it refuses then, the command has already exited, and `vibe status` shows the reason.
- On macOS, Avibe runs in the login session of whatever started it, and only your desktop session reaches the Keychain. A restart requested from outside that session, for example over SSH, is therefore carried out by the running Avibe when it is inside the desktop session: the command prints the job ID and says that the running Avibe performs the restart, and Avibe comes back in the desktop session with the environment it already had. The running Avibe restarts with its own launcher: the caller names no path, and its environment is not applied; to change either, restart from a terminal on the Mac's desktop.
- When no Avibe inside the desktop session can do that (none is running, the running one is itself outside the desktop session, it predates this behavior, or the caller's `vibe` is not the install it restarts with, such as a virtualenv or a source checkout), the restart still runs from the caller, and a warning says that Avibe will run outside the desktop session: credentials kept in the Keychain (GitHub CLI, Vault) are unavailable until you run `vibe restart` from a terminal on the Mac's desktop. `vibe start` prints the same warning when it starts Avibe from outside the desktop session. A Runtime managed by the desktop app is not affected.

### `vibe status`

Display current service status.

```bash
vibe status
```

**Output:**
```json
{
  "schema_version": 1,
  "ok": true,
  "kind": "service_status",
  "state": "running",
  "running": true,
  "pid": 12345
}
```

When the running service is older than the last activated install, the output
also contains a `generation_downgrade` object with the running `version` and
`generation`, the `activated_version` and `activated_generation`, and the
`launcher` that selects the newer install. Restart through that launcher to run
the new version.

### `vibe autostart`

Start Avibe at each desktop login on macOS. Off by default; for CLI installs.

```bash
vibe autostart on
vibe autostart status
vibe autostart off
```

**Behavior:**
- `on` writes one per-user LaunchAgent, `~/Library/LaunchAgents/bot.avibe.autostart.plist`, and loads it into your desktop session. Loading runs it once, as a login does. Run over SSH, it still loads into your desktop session when you have one; with no desktop session open, it takes effect at the next desktop login. The file is the setting: there is no config key.
- At each desktop login the agent runs once and exits:
  - no Avibe is running: it starts Avibe as `vibe start --no-open-browser` does;
  - Avibe already runs in this desktop session: it does nothing;
  - Avibe outlived its login session or runs in another one (after a log-out and log-in, or a start over SSH): it restarts Avibe, which then runs in the desktop session and reaches the Keychain again;
  - it cannot tell which session Avibe runs in, or the running Avibe belongs to the desktop app: it does nothing and writes the reason to `~/.avibe/logs/autostart.log`.
- Nothing runs between logins. An Avibe you stopped with `vibe stop` stays stopped until the next desktop login, and nothing restarts an Avibe that exits.
- launchd starts the agent with a minimal environment. Avibe still gets the `PATH` of your login shell, as described under `vibe start`; other variables your shell profile exports are not applied.
- The agent runs the `vibe` launcher that upgrades keep on the current install, so `vibe upgrade` does not change it.
- `off` unloads and removes that LaunchAgent and nothing else. A running Avibe keeps running. Uninstalling Avibe with the installer removes it too.
- `status` reports whether launch at login is on, whether the agent is loaded in your desktop session, the launcher it runs, and the interpreter macOS attributes it to.
- **Privacy permissions.** An Avibe started at login is not started by your terminal, so it has none of the permissions you granted the terminal, such as Full Disk Access. macOS attributes it to the Python interpreter that runs `vibe`. When workspaces are in protected folders (Desktop, Documents, Downloads) or on external volumes, add the interpreter that `vibe autostart status` names under System Settings > Privacy & Security > Full Disk Access. An upgrade that moves Avibe to another Python version changes that path; check `status` again afterwards.
- Refused, with nothing changed: on Linux and Windows; inside a Runtime the desktop app manages, which has its own launch-at-login setting; when `AVIBE_HOME` names another home, because the agent starts the default home; and when `vibe` runs from inside an install generation or a virtual environment, which an upgrade replaces.

Use `--json` on these subcommands for the JSON envelope.

### `vibe skill`

Avibe gives Claude, Codex, and OpenCode one managed Skill catalog and suppresses
their native Skill catalogs on Avibe-dispatched Turns.

```bash
vibe skill list [--page N]
vibe skill load -- <name> [<name> ...]
```

`list` returns the currently available names and descriptions in stable order
as `skills`, with a `pagination` object. Page 1 is also included in the Agent's
system prompt; follow `pagination.next_command` when more Skills are available.
`load` prints each named Skill body inside its own `skill_content` element, in
the order given. Its `directory` attribute is an absolute path so the Agent can
read references and run scripts stored beside `SKILL.md`. An unknown name still
prints the Skills that loaded, then fails with a `skill_not_found` error that
lists the `missing` and `loaded` names.

Avibe discovers existing Skills without moving them:

- project Skills under `.agents/skills`, `.codex/skills`, `.claude/skills`, or
  `.opencode/skills`, from the working directory up to the Session's bound Avibe
  project base. This boundary can sit above a nested Git checkout. Standalone
  commands without a bound project use the first Git root instead;
- global Skills under `~/.agents/skills`, the configured Codex and Claude Skill
  directories, and the OpenCode directory under `XDG_CONFIG_HOME`; and
- Avibe built-ins plus Codex's bundled system Skills.

Built-ins win name conflicts, then project Skills, then global Skills. Within a
project the nearer directory wins; at the same depth the order is `.agents`,
`.codex`, `.claude`, then `.opencode`. User Skills win over Codex bundled
defaults. Claude plugin Skills are not part of the static catalog. New global installs should use
`~/.agents/skills/<name>`; project installs should use
`<project>/.agents/skills/<name>`.

Every command resolves from disk, and every new Avibe-dispatched Turn rebuilds
the Catalog. Adding, editing, or deleting a Skill is therefore visible in an
existing Session without restarting Avibe or creating a new Session. Existing
conversation history is not rewritten.

#### Local Skill statistics and privacy

Skill statistics are **enabled by default**, including after an upgrade when
`runtime.skill_observability_enabled` is absent from the configuration. Avibe
records catalog offers and load outcomes locally for future Harness optimization;
an offer or load does not prove that the Agent followed a Skill or completed a task.

The records include Skill names (including private project/global Skills), source
categories, SHA-256 identity/descriptor/content-version hashes, timestamps,
load results, durations, body byte counts, and available Session/project/Turn,
backend/platform, and Avibe-version associations. Names and Session links remain
identifiable: hashing does not make these statistics anonymous. Unknown execution
attribution stays unknown. Statistics are stored in the local SQLite database,
using `agent_events` and `skill_usage_daily`; there is no statistics dashboard or
cloud upload. This feature adds no stored copies of Skill bodies, descriptions,
prompts, credentials, or plaintext filesystem paths. Normal delivery of a loaded
Skill to your configured Agent/model is unchanged.

To stop new recording, set `runtime.skill_observability_enabled` to JSON `false`
in the active `config/config.json` under the Avibe state root. That root is
`$AVIBE_HOME` when explicitly configured, otherwise `$HOME/.avibe` (or the
legacy `$HOME/.vibe_remote` when the new root is absent). Merge this field into
the existing configuration; do not replace the whole file with this fragment:

```json
{
  "runtime": {
    "skill_observability_enabled": false
  }
}
```

The recorder rereads this setting before writing, so a restart is not required.
Disabling statistics does not disable Skill discovery/loading or delete history.
If you do not want future records or retained history, disable first, then clear.

### `vibe computer`

Computer Use is available to an Avibe Agent only from its active Turn. The CLI
binds the request to the caller's injected Avibe Session; the Controller checks
that Session against its own live active-Turn registry. Turn IDs are not
exported to the subprocess, accepted in the IPC request, or used as driver
authority. Callers cannot provide a Session ID, Turn ID, or driver `session`
value.

```bash
vibe computer observe apps
vibe computer observe windows
vibe computer observe window --arg pid=123 --arg window_id=456 --output /tmp/window.png
vibe computer zoom --arg pid=123 --arg window_id=456 --arg x1=0 --arg y1=0 --arg x2=800 --arg y2=600 --output /tmp/zoom.png
vibe computer activate --arg pid=123 --arg window_id=456
vibe computer click --arg pid=123 --arg window_id=456 --arg x=120 --arg y=80
vibe computer type --arg pid=123 --arg window_id=456 --arg text="hello"
vibe computer key --arg key=return --arg pid=123 --arg window_id=456
vibe computer hotkey --arg keys='["cmd","c"]' --arg pid=123 --arg window_id=456
vibe computer scroll --arg direction=down --arg pid=123 --arg window_id=456
vibe computer drag --arg from_x=10 --arg from_y=10 --arg to_x=100 --arg to_y=100 --arg pid=123 --arg window_id=456
vibe computer set-value --arg pid=123 --arg value=enabled --arg element_token=el_1
vibe computer clipboard read
vibe computer clipboard write --arg text="copied text"
vibe computer launch --arg bundle_id=com.example.App
vibe computer force-quit --arg pid=123
```

Every leaf also accepts `--args-json OBJECT` or `--args-json @FILE`,
repeatable `--arg NAME=VALUE`, and `--json`. `--output PATH` is supported by
`observe window` and `zoom`; it writes or confirms the caller-selected PNG and
prints the resulting path. Human output for observations includes the
accessibility state and element tokens when the driver returns them.

Machine-readable output keeps the structured driver object in
`result.structuredContent` and retains the legacy text content. `force-quit`
uses the driver's SIGKILL operation; unsaved application state can be lost.
`activate` brings one exact window to the front and leaves it there. Input
commands accept `--arg delivery_mode=foreground`, which briefly fronts the
exact window for that action and then restores the previous frontmost window.

The command reaches the running Controller over local control IPC, so the
existing observe-first, exact-window, target-scoped lock, desktop state, and
driver admission checks remain in the same enforcement path. A missing active Turn, `off`, `needs_permission`,
`needs_runtime`, `starting`, `error`, `unavailable`, or `target_busy` result is
reported to the caller; the CLI does not retry it automatically. The driver
session and observation state are keyed by Avibe Session and are retired when
the Session is explicitly ended or archived, rather than at every Turn
boundary.

On macOS or Windows with **Allow full desktop control** enabled, any active Turn can use
`vibe computer observe desktop --json` and `vibe computer desktop-input` for
verified clicks, pointer movement, drags (including across windows and
displays), and keyboard input. The window-scoped `vibe computer drag` command
above is unchanged.

### `vibe data query`

Run one guarded read-only SQL statement against the local SQLite state database.
Results return 20 rows per page by default and at most 100. It is how an Agent
recalls earlier work in this Session or any other.

```bash
vibe data query --sql "select session_id, title, excerpt(text, 'tax') from digests where text like '%tax%' order by last_active_at desc" --format text
vibe data query --sql "select session_id, at, excerpt(text, 'watch list') from transcript where session_id = 'sesk8m4q2p7x' and text like '%watch list%' order by at desc" --format text
vibe data query --sql "select session_id, at, role, text from transcript where number = 50431" --format text
vibe data query --sql "select started_at, input, reply from turns where session_id = 'sesk8m4q2p7x' order by started_at" --format text
vibe data query --sql "select session_id, title from sessions where parent_session_id = 'sesk8m4q2p7x'"
vibe data query --sql "select group_concat(name, ', ') as tables from pragma_table_list where schema = 'main'"
vibe data query --sql "select group_concat(name, ', ') as columns from pragma_table_info('run_definitions')"
vibe data query --sql "PRAGMA table_info(run_definitions)" --limit 100   # with types and keys
vibe data query --sql "select id, status, created_at from agent_runs order by created_at desc"
vibe data query --sql-file query.sql --limit 50
```

Four history views give every query a stable way into conversation history; the raw
tables stay queryable. Start from `digests` to recognize a Session, then read
its details in `transcript` or `turns`. Cache diagnostics add two connection-local
views described below; they do not create database tables:

| View | Columns | Meaning |
| --- | --- | --- |
| `digests` | `session_id`, `title`, `agent_name`, `last_active_at`, `parent_session_id`, `digest_at`, `mind`, `memo`, `now`, `text`, `backend` | One row per Session that has something to say: what it is about and where it stands. For a Vibey Session that has written a checkpoint, the latest checkpoint's memory, written at `digest_at`: `mind` (for whom and why, goals, key decisions, lessons), `memo` (the user's own words it keeps), and `now` (progress and next steps); `text` holds all three. Otherwise `text` is the Session's first input and latest reply. For a Bot's topic, `agent_name` and `backend` come from the answering Bot. |
| `sessions` | `session_id`, `title`, `agent_name`, `backend`, `model`, `status`, `workdir`, `created_at`, `last_active_at`, `parent_session_id` | One row per Session. `parent_session_id` is the Session whose Agent started it with `vibe agent run`. For a Bot's topic, `agent_name` and `backend` come from the answering Bot. |
| `transcript` | `session_id`, `at`, `topic`, `role`, `kind`, `text`, `turn_id`, `message_id`, `number`, `context_seq` | Every message with text, in delivery time `at`. A Bot's `session_id` covers its main topic and all others; `topic` says where: `top...`, or its handle for the main one, and `NULL` in an ordinary Session. A topic's own id also works as `session_id`. `role` is `user`, `agent`, or `harness` (input Avibe delivered: another Agent's brief, a callback, a Watch or Task); `kind` is the message type, such as `result` for an Agent's reply; `number` is the message number as in `product/50431`, `NULL` where there is none; `context_seq` is the place of an input or reply in the Session's context. |
| `turns` | `session_id`, `turn_id`, `started_at`, `ended_at`, `outcome`, `input`, `reply` | One row per recorded Agent Turn: the text it was given and its final reply. Older history without Turn records is in `transcript`. |
| `tool_results` | The columns of `agent_events` | One row per tool result in a Session's context, with the full result in `content_json`. Search here, not in `agent_events`, which keeps only a few fields (such as tool name and call id) of some older results. For each call's name, arguments and status, use `tool_calls`. |
| `_cache_rows` | Internal source view for cache diagnostics | Response, attempt, and fork-turn rows normalized before `cache_requests`; use `cache_requests` for a stable public shape. |
| `request_uploads` | `request_id`, `session_id`, `turn_id`, `at`, `purpose`, `successful_wires` | Completed Vibey adapter POSTs, including sessionless calls. Expand the JSON array for measured body bytes and serving Source; `NULL` means unknown. Receipt-only rows do not enter cache statistics. |
| `cache_requests` | `request_id`, `session_id`, `turn_id`, `at`, `started_at`, `provider`, `protocol`, `model`, `purpose`, classification/facts, valuation | Per-request Vibey cache facts and a current-list cost valuation. Rows with no `cache` object are explicitly `timestamp_inferred`; `valuation` is JSON and may be a lower bound or have no USD value. |

Two functions help with long text. `excerpt(text, 'term')` returns about 300
characters of `text` around the first case-insensitive match of `term` (pass a
third argument for another width); without a match it returns the opening.
`text REGEXP 'pattern'` matches a Python regular expression, such as
`'(?i)PR ?#?2868'`. Every text value longer than `--max-chars` (default 2000)
is cut and ends `…[+N chars]`; the response says how many values were cut, and
`--max-chars 0` keeps values whole.

`--format text` prints each row as a record for reading long text such as a
transcript or a message body: a `-[ RECORD n ]` line, then one `column: value`
line per column. Values are printed as stored, with real newlines; a multi-line
value starts on the line after its column name, indented two spaces, and SQL
`NULL` prints as `(null)`. A page holds 20 rows unless `--limit` says
otherwise (at most 100). When more rows match, one line says which rows were
shown and ends with the next page's command, which keeps `--format text`. In
JSON, `message` says which rows were shown, and the command stays in
`pagination.next_command`. JSON stays the default, and errors are the JSON
error envelope on stderr in both formats.

The connection is read-only: writes, schema changes, `ATTACH`, and transactions
are refused. The schema PRAGMAs `table_list`, `table_info`, `table_xinfo`,
`index_list`, `index_info`, and `foreign_key_list` run as statements or as
`pragma_*` table-valued functions; every other PRAGMA is refused. A
`no such table` or `no such column` error carries a `hint` with the closest
names and the table list, or the referenced tables' columns. Tasks and Watches
are rows of `run_definitions` (`definition_type` is `scheduled` or `watch`).

### `vibe data cache`

Summarize Vibey cache behavior for the last seven days, or an explicit UTC time
range. This command is read-only and requires the Member-level diagnostic access
needed to inspect `agent_events`.

```bash
vibe data cache
vibe data cache --since 30d --until 2026-10-31T00:00:00Z
vibe data cache --session-id sesk8m4q2p7x --model claude-opus-5-5
```

The default window is by request **start** and may read the full history. For a bounded report, count requests by the **creation** time of their response or audit row instead:

```bash
vibe data cache --creation-window --since 24h --lookback-hours 1
window_sql=$(vibe data cache --creation-window --since 24h --print-sql)
vibe data query --sql "SELECT temperature, count(*) AS requests FROM ($window_sql) GROUP BY temperature"
```

The creation window includes `--since` and excludes `--until`. A slow request belongs to the window where its row was written, not necessarily where it started. Idle, temperature and classification still use request-start facts. Legacy rows compare with the preceding request in the same Session/provider/model among rows created before the end of the window, including the lookback (default: one hour). Without a predecessor there, their classification is `unknown` and `missed_prefix_tokens` is NULL. `--print-sql` does not read the database. Filtering `cache_requests.at` in an outer query, even with `LIMIT`, does **not** bound its history comparison.

The report groups request facts by served route and includes idle bands,
active/passive/provider-miss/estimated-miss classes, causes, TTL write buckets, prompt freshness
by tier, and lifetime what-if estimates where the route supports an override.
Cost values use the cached local standard price list, including any local alias or
default rate; they are not historical provider bills or subscription charges.
Missing usage, unknown TTLs, inferred legacy timestamps, aliases, default rates,
and unavailable fast-mode information remain labeled in the JSON result. Valuation
also reports the concrete price key, per-token rate multipliers, and whether cache
rates are listed or defaulted, with an explicit flag when the read discount is
unknown. What-if
figures keep active breaks and provider misses as misses, recover only passive
expiry, and reprice all known writes at the candidate lifetime's rate (Claude's
static tools/system prefix stays at one hour). Requests with unknown TTL writes or
an unreported aggregate write count are excluded from what-ifs, not reassigned.

### `vibe data retention`

```bash
vibe data retention --json          # Inspect the trace-retention plan
vibe data retention --run           # Delete eligible traces in bounded batches, online
# From a separate terminal, when you intend to take Avibe offline:
vibe stop
vibe data retention --compact       # Also reclaim disk space with VACUUM
vibe start
```

`--compact` implies `--run` and refuses before retention changes anything if the
service or Web UI is running or starting. It never stops either automatically.
Keep both stopped for the operation: service/UI startup is excluded through the
rewrite, final checkpoint, and database cleanup. Disk-space and checkpoint safety
checks still apply, so compaction can be skipped or deferred. Without `--compact`,
manual and automatic retention remain online; they do not run `VACUUM`.

### `vibe data archive restore` / `vibe data archive rehydrate-all`

Offline local commands for recovering or returning older archived conversation
history (`archive.sqlite`). Both require Avibe to be stopped first and never
create a missing home or run schema migrations.

```bash
vibe stop
vibe data archive restore ~/.avibe/state/backups/daily/2027-01-03.archive.sqlite
# Or return every archived conversation back into vibe.sqlite:
vibe data archive rehydrate-all
vibe start
```

- `vibe data archive restore <source>` accepts a backup `archive.sqlite`, a daily
  `<date>.archive.sqlite`, or a backup directory containing `archive.sqlite`. It
  deep-verifies the companion against every live pointer in `vibe.sqlite`,
  moves any existing `archive.sqlite` into `state/replaced-archive-<id>/`, and
  replaces only `archive.sqlite` — never modifying `vibe.sqlite` or device
  state. Pass `--json` for the structured envelope (including `uncleaned_purges`
  if an older backup lacked any permanently deleted conversation).
- `vibe data archive rehydrate-all` returns every archived conversation back into
  `vibe.sqlite` in per-conversation order while keeping newer messages and
  leaving `archive.sqlite` in place. Pass `--json` for counts by table.

### `vibe data skill-usage`

Instance Owner-only local maintenance; these commands return JSON diagnostics,
not a Skill popularity ranking. The same owner boundary applies to reading these
statistics through `vibe data query`.

```bash
vibe data skill-usage --json
vibe data skill-usage --clear --yes --json
```

The first command reports `enabled`, raw-event and daily-row counts, retention
windows, the first-observation marker, and `cleared_through`. After opting out,
confirm `enabled` is `false`. The clear command requires both `--clear` and
`--yes`; it deletes only Skill statistics, leaves conversations and other event
types intact, and reports deleted row counts. A clear watermark rejects delayed
pre-clear observations. Clearing does not disable collection: new activity can
immediately create new records while the setting remains enabled.

Raw Skill events have a 90-day retention window; daily statistics retain 365 UTC
dates including today. Daily rows are still Session-associated, not anonymous
global totals. Cleanup runs in bounded background batches while the controller
runs, so expired rows can remain until maintenance catches up. These windows
apply independently of the Skill-collection and tool-trace-retention switches.
Archiving a Session does not delete its statistics; physically purging the
Session removes its associated Skill events and daily rows.

Clear and retention are logical deletion, not secure erasure or guaranteed disk
space reclamation: old data may remain in SQLite WAL/free pages or backups.
Restoring a database backup also restores its historical statistics and clear
watermark; clear again after a restore when needed. No historical conversation
scan or backfill is performed by this feature.

### `vibe doctor`

Run diagnostic checks on your configuration.

```bash
vibe doctor
vibe doctor --json
```

Run safe first-phase repairs explicitly:

```bash
vibe doctor repair --dry-run
vibe doctor repair home-migration --yes
vibe doctor repair duplicate-service-processes --yes
vibe doctor repair stale-install-runtime --yes
vibe doctor repair stable-launchers --yes
vibe doctor repair stale-restart-state --yes
vibe doctor repair askill --yes
vibe doctor repair avault --yes
vibe doctor repair git-runtime --yes
vibe doctor repair model-hub-engine --yes
vibe doctor repair show-runtime --yes
vibe doctor repair tmux --yes
```

Repairing Git Runtime also enables Show Page checkpointing in the running
service for subsequent turns.

**Checks:**
- Configuration file validity
- Slack token configuration
- CLI availability for enabled native Agent backends
- `uv` availability and architecture for Avibe CLI installations updated through `uv tool`
- Runtime home migration state
- Runtime process, install, and restart metadata state
- Stable `vibe` launchers that select different installed versions (fails with both paths and versions; `stable-launchers` points them all at the newest one, and changes nothing when two installs tie as the last activation)
- A running service older than the last activated install (warns)
- askill, avault, Git Runtime, Model Hub engine (CPA), Show Runtime, tmux, and Node.js readiness through one dependency diagnostic group (on supported `x64`/`arm64` macOS, Windows, and Linux `glibc >= 2.28` hosts using the default packaged Show manifest, Node.js 22.24.0 is downloaded privately into `runtime/node` for Show only on first Show Page use or explicit `vibe runtime prepare`, with no `PATH` change or `npm` requirement; see [SHOW_PAGES.md](SHOW_PAGES.md#managed-nodejs-runtime) and [Node.js LICENSE](https://github.com/nodejs/node/blob/v22.24.0/LICENSE))
- avault's one-time macOS Keychain authorization (warns; Doctor never authorizes, see `vibe vault key authorize`)
- `vibe doctor --deep` also probes missing dependencies without downloading their bodies
- managed downloads retry transient HTTP, DNS, timeout, and connection failures with bounded backoff

### `vibe vault fetch`

Make a credentialed HTTP request through avault without returning the secret:

```bash
vibe vault fetch --auth GITHUB_API.token --url https://api.github.com/user
```

The CLI is a thin client of the running Avibe service; it opens no SQLite
connection. The calling process reads `--data-file`, validates/writes `--output`,
and prints the upstream body. Non-2xx responses still print their body and exit 1.
Existing host policies, protected approvals, one-shot grants and audits apply.

A missing service or one without the control endpoint returns `service_unavailable`;
a service with that endpoint but without Vault fetch support returns
`unsupported_operation`. Both carry `execution: not_executed`.
Start/update it explicitly; there is no offline
fallback or automatic start. A lost or malformed post-send response is
`execution_unknown`, never a reason to retry automatically. Approval waits use
the existing callback arbitration; an approval-completion response lost before
the next fetch may leave neither an automatic fetch nor a callback. Inspect the
request/upstream state rather than re-arming that continuation.

For Show `api/*.ts` handlers, the `use-show-pages` Skill documents the Node-only
server adapter, which avoids starting a CLI process for each request. Existing
pages are not rewritten automatically.

### `vibe vault sign`: Solana approval lifetime

For Solana transactions needing approval—standard `always_ask`, the selected HD
account's `always_ask`, or protected—build with a **durable nonce** before requesting
signatures. A recent blockhash may expire while the owner decides. Standard keys
without ask-first can still sign inline.

The Agent uses caller-owned tooling and authorized funds to create/initialize and
fund a nonce account; Avibe never holds SOL, provisions accounts, or broadcasts.
Use the stored nonce as `recent_blockhash` and exact System `AdvanceNonceAccount`
as instruction **0**, before transfers or compute-budget instructions. All required
signers sign the same message. Bootstrap itself needs approval/submission: arrange
prompt approval or an existing owner-provisioned account, never disable approval.
See the [tested recipe and offline builder](../skills/use-avibe-vault/references/solana-durable-nonce.md).

```bash
vibe vault sign SOLANA_KEY --scheme ed25519 --message-hex "$MESSAGE_HEX"
# Protected: add matching --signing-context-json
# '{"kind":"solana-transaction-v1","messageHex":"<the exact MESSAGE_HEX>"}'
# Standard HD: use --chain solana --account N instead of --scheme.
```

`MESSAGE_HEX` is the complete serialized message, not a hash or signed transaction.
Pending Solana request objects include `solana_lifetime_hint`:
“If this message uses a recent blockhash, it may expire while awaiting approval.
Use a durable nonce for delayed submission.” It is conditional advice for every
pending Ed25519 sign request, including durable-nonce and raw messages, not parsing
or a claim of expiry/validity. It is absent on resolved requests and other schemes.

Wait for the existing callback; retrieve its result and submit the same saved
bytes. With `--no-callback`, read `vibe vault await REQUEST_ID`. A request made by
mistake can be withdrawn while still pending with `vibe vault withdraw REQUEST_ID`
(only by the Session it belongs to, the one whose conversation shows its card; its
card leaves and a later approval is refused). Never rerun a pending
`sign` or refresh a blockhash under old approval. Serialize operations per nonce
account, recheck nonce/authority before submission, and reconcile signature status
and nonce state after uncertain broadcast before preparing another payment. Even
failed execution can consume nonce and fees. Changed bytes need fresh approval;
durable nonces do not extend Avibe request expiry or guarantee execution.

### `vibe vault key authorize`

Authorize avault, once, to read the Vault key in this Mac's Keychain.

```bash
vibe vault key authorize
```

avault 0.1.8 and later are Developer ID signed, and macOS asks once before a newly
signed avault may read a Vault key that an earlier avault created. Until then every
Vault use fails with `avault_authorization_required`, and the Vault page, Settings →
Dependencies, and `vibe doctor` say so. Authorize with **Authorize avault** on the
Vault page, or run this command in Terminal on the Mac's desktop. Either way the macOS
dialog appears on the Mac running Avibe, not in a browser: enter that Mac's login
password and choose **Always Allow**. Later signed avault updates read the key without
asking again.

- A denied or cancelled dialog is not shown again for about 2 minutes.
- Over SSH no dialog can appear; use the Vault page instead.
- Agents never run it: a Vault command that hits this error tells the Agent to ask you.

### `vibe remote`

Bind this computer to an avibe.bot account and turn on remote access.

```bash
vibe remote login
```

`vibe remote` alone does the same on a computer that is not bound yet; on a bound one it shows the address and the state of the tunnel. `vibe remote login` on a bound computer then asks whether to sign in again: `y` signs this computer in again for the same Avibe and ends its old sign-in; phones and browsers may have to sign in once more; Enter changes nothing.

The remote Workbench uses the same Instance role and Project/Agent/Show Page ACLs
as the local UI. Viewers can read permitted resources, Editors can use runtime
surfaces where their Project and Agent access allows it, and Owners can manage
the Instance. Connection, Origin/CSRF, approval, and path-safety checks still
apply independently.

**Flow:**
- The command prints a link. Open it on any device, sign in to avibe.bot (or create an account) and choose a name.
- Back in the terminal, check the account and the address it shows, and confirm. Nothing is bound before that.
- Avibe then saves the binding, starts the tunnel, and starts Avibe if it is not running. The first time this also downloads the tunnel program.
- The command shows your address. When you open it, sign in with the same avibe.bot account.

It asks who may own this computer's Avibe, so it runs by hand in a terminal (an SSH session works).

An Agent outside Avibe, such as Claude Code in a terminal on a new server, names its user's account instead. It first asks the user which account to use; that account will own this Avibe:

```bash
vibe remote login --account you@example.com
vibe remote login --wait
```

The first command prints the link and returns at once. Only that account can then bind the computer: if another one confirms, nothing is bound. The second waits for it and says how it ended; `--cancel` ends the link. The account can also be given by its id. Afterwards the main chat says to whom the computer belongs and how to undo it. An Agent inside Avibe cannot bind the computer: turn on remote access in Devices, or run the command by hand.

If avibe.bot refuses the binding that is left on this computer, for example because its address opens another computer now, `vibe remote login` says so, lists what clearing it costs on this computer, and asks for a typed `yes` before it prints a link. If the old Avibe still exists, you can take its address back through that link.

There is no pairing key to copy. If avibe.bot already gave you one, `vibe remote pair <key>` takes it.

Useful follow-up commands:

```bash
vibe remote status
vibe remote start
vibe remote stop
```

Use `--json` on these subcommands for the JSON envelope. When pairing hands off a tunnel start, its exit code is 0 and the result includes `pairing.ok: true` and `start.pending: true`. Check `vibe remote status --json` for download progress and whether the tunnel is running; its `tunnel_connected` says whether Cloudflare has a connection of it, and is absent where that is unknown. On a bound computer with remote access on, `avibe` is `running`, `not_answering` or `not_running`: a connected tunnel opens only an Avibe that runs. A foreground start failure still returns a nonzero exit code and includes the successful pairing and failed start in the result. Any immediate binding notice is written to stderr in JSON mode.

To bind a computer again, run this by hand in a terminal on that computer (an SSH session works):

```bash
vibe remote rebind
```

It shows which Avibe the computer is bound to and what state the binding is in. Binding the same Avibe again is done in a browser at the computer's own address, on the Devices page, or with `vibe remote login` if the Avibe belongs to an organization; the command explains how, including SSH port forwarding for a server with no browser. The command itself offers "Bind as a new computer": it lists what is lost and kept, asks for a typed `yes`, deletes the computer's Avibe on avibe.bot (its name stays with the owning account for 30 days), then prints a link, waits for it to be approved on avibe.bot, and asks you to accept the account and the address it shows. It does not run from an Agent, a Task, a script or a pipe. When `vibe remote status` prints a `Binding:` line, this is the command it points at.

When "New devices need my confirmation" is on (Settings › Devices) and no confirmed device is at hand, let a new device in at the computer itself. On its screen, open Avibe and tap "It's me". Without a screen, run this by hand in its terminal (an SSH session works):

```bash
vibe remote allow
```

It shows each device that waits, with its account, the time and where it came from, and asks for `yes` or `no`. It does not run from an Agent, a Task, a script or a pipe. `vibe remote status` says how many devices wait.

### `vibe screenshot`

Capture the local desktop as a PNG file.

```bash
vibe screenshot
vibe screenshot --output /tmp/screen.png
vibe screenshot --json
```

**Behavior:**
- Saves to `~/.vibe_remote/screenshots/` by default
- Prints the saved file path, or the JSON envelope with `--json`
- Stays at the CLI layer only; it does not add IM commands, bot buttons, or agent prompt injection

### `vibe session`

List, inspect, update, and drive Agent sessions. `list`, `get`, and `models`
are read-only; `update` changes the title, visibility, scope, model, reasoning
effort, or speed. Archived sessions are soft-deleted and never surfaced.

```bash
vibe session list                       # active sessions, 20 per page by default, newest activity first
vibe session list --type slack          # filter by platform (avibe = Web/Workbench)
vibe session list --q "Release"         # filter by title (case-insensitive substring), including readable Bot topics
vibe session list --mine                # inside an Agent shell, Sessions exchanged with the caller
vibe session list --project "Release"  # active Sessions and readable Bot topics in a Project by display name or id
vibe session list --page 2 --limit 50   # request page 2 with 50 rows (at most 100)
vibe session get                        # inside an Avibe Agent shell, the caller Session
vibe session get --session-id sesk8m4q2p7x                   # full detail for another Session
vibe session update --title 'Release review'                 # inside an Avibe Agent shell
vibe session update --title 'Release review' --if-untitled   # keep a title a user or Agent set
vibe session update --title - <<'MSG_END'                     # read the title from stdin
Release review: `vibe stop` fix
MSG_END
vibe session update --session-id sesk8m4q2p7x --title ''     # clear the title
vibe session update --session-id sesk8m4q2p7x --hidden       # background-only; --visible promotes it
vibe session models --session-id sesk8m4q2p7x                # current model, effort, speed, and what it can switch to
vibe session update --session-id sesk8m4q2p7x --model gpt-6.1-sol --reasoning-effort high
vibe session update --session-id sesk8m4q2p7x --speed fast   # or --speed standard
vibe session queue list --session-id sesk8m4q2p7x            # queued messages in FIFO order
vibe session queue remove msg_queued123 --session-id sesk8m4q2p7x
vibe session send-now --session-id sesk8m4q2p7x              # promote the exact queue head
vibe session condense                                        # an Agent turns its own conversation into memory
```

Session list rows are lean and include `id`, title/project/agent fields when
present, recent activity, and a one-line `status` when the Session has a
current digest `now` block or latest result reply. Status is collapsed to one
line and capped at 200 characters. `--mine` requires the injected caller
Session and includes Sessions connected by real Agent runs in either direction
(including result callbacks and background workers), while excluding archived
Sessions, runtime-owned system Sessions, and Harness-only callback plumbing.
`--mine` and `--project` are mutually exclusive; either may be combined with
`--type` or `--q`. `--q TITLE` filters by a case-insensitive title substring.
With `--project` or `--q` (unless `--mine` is set), active Bot topics the caller
may read under topic-list rules are included alongside Sessions; `--mine` stays
unchanged. Project targets accept a stable id or an exact display name after
normalizing input whitespace; duplicate names resolve by creation order.
Disabled Projects are rejected, but a working directory is not required to list
Sessions in a registered Project.

Every command except `list` acts on one Session: `--session-id`, or the caller
Session inside an Avibe Agent shell (see [Grammar](#grammar)). With `--if-untitled`,
`update --title` writes only when no user or Agent has titled the Session; an
automatic title still counts as untitled. The check and the write are one
transaction, so a concurrent rename is never overwritten, and `updated: false`
reports that the existing title was kept. `--type` accepts
a platform id: `avibe` (Web/Workbench), `slack`, `discord`, `telegram`, `lark`,
`wechat`. For richer filtering — by agent, time range, message content, or
cross-table joins — use `vibe data query`.

#### A Session's model, effort, and speed

`vibe session models` shows what the Web model picker shows for one Session.
`current` holds its model, reasoning effort, and speed (`fast` or `standard`),
where the model and effort come from (`session` when set on it, `agent` when
inherited from its Agent), and `turn_running`. `models` lists what it can
switch to: each model's `reasoning_efforts`, and `fast` (`offered`, or
`unconfirmed` when the last fast response did not run at the fast tier) on a
model with a fast tier. In Hub mode the menu is Model Hub's live answer.
In Direct mode, Codex shows the last non-empty list the local CLI returned
for the current configuration, including the effort levels each model offers.
Avibe refreshes it in the background and uses the public catalog until the
first successful refresh. A relay may not serve every model its CLI lists.
Direct Claude Code and Codex offer no fast mode.
`vibe agent models <agent>` lists the same menu for an Agent.
`changeable: false` with a `reason` says the caller may not change it.

In Hub mode, when one API-key Source (not a cross-Source union) discovers two
or more non-retired IDs with distinct effort suffixes (`minimal`, `low`,
`medium`, `high`, `xhigh`, `max`), its bare ID is offered (not auto-saved) with
those `reasoning_efforts`. On automatic routes, and on manual routes whose
saved hop targets that bare ID, any bare menu ID picks the matching sibling, or
a listed bare ID for unset or unmatched efforts; without one, unset effort uses
`medium`, `high`, or effort order, and unsupported efforts skip that Source.
Explicit suffixed menu IDs, explicit suffixed manual hops (always pinned),
unrelated manual mappings, OpenCode, and subscriptions stay literal and
unchanged.

`vibe session update --model`, `--reasoning-effort`, and `--speed` make the same
change as the Web picker. The reply adds `applies_from`, `turn_running`, and
any `notes`:

- `applies_from: "next_request"` on a Vibey Session. A running Turn takes the
  change at its next model request, so there is no need to wait for the Turn
  or stop it. The Turn keeps its tool list and system prompt until it ends.
- `applies_from: "next_turn"` on a Claude Code, Codex, OpenCode, or Antigravity Session. A
  running Turn keeps its settings, and so does a message that joins it, so
  send the next message with `vibe send <id> --when next`, or
  stop the Turn with `vibe runs cancel <run-id>` first.

Like the Web picker, a new model whose
efforts do not include the current one clears it (the Agent's default then
applies), and fast stays set across a model without a fast tier, which runs at
the standard tier. The CLI never changes the remembered fast default for new
Web Sessions. Refusals:

| Code | When |
| --- | --- |
| `model_family_unsupported` | A Claude Code Session asked for a non-Claude model, or a Codex Session for a non-GPT one. Start a new Session on an Agent that runs it, or switch the Session's Agent in the Web UI. |
| `session_model_unavailable` | The model is not on a Model Hub or Vibey menu. A Direct Claude Code or Codex catalog can lag a release, so there a same-family model it does not list is a note instead. |
| `session_effort_unavailable` | The model does not offer that effort. |
| `fast_unavailable` | `--speed fast` on a model without a fast tier. |
| `bot_model_is_users` | Another Agent or Bot changing a Bot's Session. A Bot's model is its user's: only the user (a terminal with no calling Agent Session) or that Bot itself changes it. |

### `vibe runs`

List and inspect Agent run records.

```bash
vibe runs list                         # inside an Avibe Agent shell, the caller Session's runs
vibe runs list --global --definition-id <task-or-watch-id>   # every fire, across per-run Sessions
vibe runs show run_abc123
vibe runs show main/57                 # the Run of a message, by what `vibe send` printed
vibe runs show run_abc123 --brief      # status, timing, error, and callback fields only
vibe runs show                         # inside an Avibe Agent shell, show the caller Run
```

`vibe runs list` follows the [Session-owned list](#session-owned-lists) scope
grammar. `vibe runs show` can omit the run id inside an
Avibe-injected Agent run and defaults to `AVIBE_RUN_ID`. It prints the full
record once: status and timing, `error`, the callback fields, the text sent to
the Agent as `message`, the reply as `result_text`, and where the Run ran and
came from (Agent, Session, `source_kind`, `source_session_id`,
`parent_run_id`). `result_withheld_reason` is `person_input` when a person's
accepted input makes the reply private, `unknown` when the CLI cannot yet prove
the reply safe to show, and `null` when no result is withheld. Reply text
delivered beside the final reply, such as a
message sent mid-turn, is `other_outputs`; delivery bookkeeping, turn and
process ids, and copies of other fields are not printed. `--brief` prints the
same compact row as `vibe runs list`, for status checks.

### `vibe models`

The CLI view of Model Hub: which models you can use and where they come from,
how requests are routed, hosted tool settings, subscription quota, token usage
and engine status, plus `image` to generate and edit images. Everything except
`image` is read-only; change settings in the Web UI. Every subcommand needs the
`member` role, like the matching Web pages, and prints JSON without secrets
(credentials, keys and raw provider messages are never included).

| Command | Shows |
| --- | --- |
| `vibe models list` | The models you can use (chat or image) |
| `vibe models image` | Generates or edits images and saves them locally |
| `vibe models sources` | Sources, their health, and per-model issues |
| `vibe models routes` | A backend's source order and routing chains |
| `vibe models tools` | `web_search`, `x_search`, `web_fetch` and `image_generate` (the setting behind `vibe models image`) settings and status |
| `vibe models quota` | Subscription quota windows, and what is left on API-key sources |
| `vibe models usage` | Token usage and API-equivalent USD cost |
| `vibe models status` | Engine and runtime status, and recent events |

```bash
vibe models list                       # chat models and their reasoning efforts, for the default (vibey) backend
vibe models list --agent my-agent      # what one Agent can use (or --backend codex)
vibe models list --type image          # image-generation models, for `vibe models image --model`
vibe models list --type image --model gpt-image-2
```

`--type chat` (the default) prints the same live menu as `vibe agent models`
(`--agent`, `--backend`, `--provider`, `--model`, and the same pagination). It is
the menu the Web model picker shows, not a list of every model a provider has.

`--type image` lists the image models `vibe models image` can use. Each
row has its `model_id`, `source_id` and `source_name`, `is_default`, the optional
`params` (`size`, `images`, `n`) and `size_forms` (`pixels`, `ratio`) it takes
(`null` when an older Model Hub does not report them), `price` (a unit price and
its basis, or `null` when unknown), `billing`, and a `description` when it says
more than the ID. A row for a model family with well-known provider options also
has `example_options`, the option names worth trying with `vibe models image
--option` (for example `quality` and `background` for OpenAI models). It is a
hint, not a validated list: it never blocks a call, and other options may work.
The top level adds `enabled` (whether image generation is on),
`default` (the model a call without `model` uses now), and `configured_default`
(the saved choice, with `available: false` when it no longer resolves). The
filters are `--model` and pagination: `--agent`, `--backend`, and `--provider`
are chat-only and refused with `--type image`. An image page defaults to 100
rows instead of 20. Pass a listed `model_id` as `--model` of `vibe models image`.

#### `vibe models image`

Generates an image from a prompt, or edits reference images, through a Model Hub
image model. It runs one image request directly, without an Agent turn, and
saves the result on this machine. Every Agent reaches image generation through
this command; Vibey no longer has a separate image tool. It uses the Model Hub's
image model inventory, metering and the `image_generate` on/off setting (Settings
› Models › Tools): when image generation is turned off there, the command fails
with `tool_not_enabled`.

| Flag | Meaning |
| --- | --- |
| `--prompt TEXT` or `--prompt-file PATH` | The prompt (exactly one is required). A file is UTF-8, up to 64 KiB |
| `--model ID` | A `model_id` from `vibe models list --type image`; omitted: the Model Hub's current default |
| `--image PATH` | A local reference image (JPEG, PNG, GIF or WebP) to edit or build on. Repeat for up to 8 |
| `--size SIZE` | Pixels (`1024x1024`) or an aspect ratio (`16:9`), for models that take a size |
| `--n COUNT` | How many images, 1 to 4 (default 1) |
| `--out PATH` | A file path for one image, or a directory: an existing directory, a path ending in `/`, or any path with `--n` above 1 (files are named `image-1`, `image-2` and so on). Default: `state/media/generated-images/` under the Avibe home, with generated names. A file path whose suffix names a different image format than the one delivered (`.png` for JPEG bytes) is saved with the right suffix (`hero.jpg`); `.jpg` and `.jpeg` are the same format. Read the real path from `files[].path` |
| `--option KEY=VALUE` | A provider-specific option, repeatable. `VALUE` is read as JSON when it parses (`true`, `3`, `["a","b"]`), else as text |
| `--options-json JSON` | Provider options as one JSON object, repeatable; merged with `--option` |

Provider options pass through to the image provider and are separate from the
fields above. They accept up to 16 keys with scalar values or short lists (4096
bytes in all), cannot repeat a key with a different value, cannot reuse a
reserved key (the flags above, plus `aspect_ratio`, `image`, `images`, `stream`, `response_format` and `user`) and cannot
carry URLs or data URIs. A rejected option is an immediate error, and a failed image call never changes
Source health, so the model is not put into cooldown. With `background=transparent` and no `output_format`,
the request switches to PNG so transparency survives.

```bash
vibe models image --prompt 'a lighthouse at dusk, watercolor'
vibe models image --prompt-file brief.txt --model gpt-image-2 --size 1536x1024 --option output_format=png --out hero.png
vibe models image --prompt 'make the sky pink' --image photo.png --option output_format=png --out edited.png
vibe models image --prompt 'a flat app icon' --option background=transparent --out icon.png
vibe models image --prompt 'three logo ideas' --n 3 --option quality=high --out logos/
```

The command prints `kind: "generated_images"` with `model_id`, `source_id`,
`source_name`, `revised_prompt` (or `null`), `cost` (`usd`, `basis`, `billing`)
and `files`: one object per image with the absolute `path`, `mime_type`, `width`,
`height` and `bytes`. Files are written atomically. The CLI decodes every
returned image before it writes any file, so a provider reply that is not a valid
JPEG, PNG, GIF or WebP fails with `provider_image_unusable` and leaves no
partial or broken files. Failures print a stable `code` such as `invalid_arguments`,
`image_reference_unreadable`, `image_model_unavailable`, `image_param_unsupported`
or `model_hub_unavailable`.

```bash
vibe models sources                    # every source: state, retry_at, model_count, model_issues
vibe models sources --source <id>
vibe models routes                     # the vibey backend (or --backend codex, --agent my-agent, --model <id>)
vibe models tools --tool image_generate
vibe models quota                      # cached subscription quota, and balances (--source <id> prints one source)
vibe models quota --refresh            # refresh every subscription first, then print
vibe models usage --window 7d          # 24h, 7d, 30d or 60d; or --days N; neither: the last 30 days
vibe models status --events-limit 50   # default 20, at most 100
```

`sources` prints each source's `state` (`status`, `retry_at`) and `model_count`.
`model_issues` lists the visible models that have a recorded health state (the
same state fields, including a cooldown's `retry_at`); models with none are
omitted, so an empty list means no recorded issue. It is `null` when an older
Model Hub does not report it.
`--source` selects one source; the output is paginated (`--page`, `--limit`).

`routes` follows `--backend` (default `vibey`; `opencode`, `claude`, `codex` and
`antigravity` are also accepted) or `--agent <name>`, which uses that Agent's
backend. The two cannot be combined. `mode` is `hub` (with `source_order` and one
`chains` row per model: `current`, each hop's `health`, `runnable`, `recovery`
and `retry_at`, and any `manual_override`) or `direct`, which has no Model Hub
chains. Antigravity is always `direct`. `--model` keeps one model's chain.

`tools` prints each tool's `enabled` flag, source and executor order, default
model, and `status` (`latest_ok`, `refused`, `verified`). `--tool` keeps one.

`quota` prints per-source plan and `windows` (`used_pct`, `window_seconds`,
`resets_at`). `--refresh` is the same live refresh the Web quota panel runs and
covers all subscriptions; `--source` only filters what is printed. `pending`
names sources whose reading is still being fetched. `balances` lists what is left
on API-key sources whose provider or relay tells it, one entry per account:
`balances` (`amount`, `currency`, and `days_left` once a day of readings shows a
fall) or per-source `limits`. Amounts in different entries may be one wallet's; do
not add them up. `--refresh` does not re-read balances. `null` means Model Hub
could not report them.

`usage` prints `totals`, `sources` (with per-model rows) and `services`:
requests, input, cached-input and output tokens, and `api_cost_usd` (what the
same tokens would cost at API prices; not a bill). `--window` and `--days` are
mutually exclusive; without either, `usage` covers the last 30 days.

`status` prints `engine` (state and releases), `runtime` (health of the
installed engine) and the latest `events`. A failed read reports
`model_hub_unavailable` instead of a transport error.

### `vibe model-requests`

Inspect the model requests Vibey kept because they did not succeed: the exact
bytes sent, with the outcome and the raw response read.

```bash
vibe model-requests list                       # newest first; --session-id and --state narrow it, --page and --limit page it
vibe model-requests show mr_20261031T140102Z_0a1b2c3d4e5f
vibe model-requests export mr_20261031T140102Z_0a1b2c3d4e5f --to ~/private/requests
```

`list` and `show` print metadata only, never a request or response body.
`export` copies one request's files into a new private directory `<dir>/<id>/`.
The files can hold prompts and tool output. See
[Model request artifacts](model-request-artifacts.md) for what is kept, for how
long, and why these are the bytes sent to the local Model Hub rather than the
provider's.

### `vibe task`

Create, inspect, update, run, pause, resume, or remove scheduled tasks.

```bash
vibe task add --session-id sesk8m4q2p7x --cron '0 * * * *' --message 'Share the hourly summary.'
vibe task add --cron '0 * * * *' --message-file - <<'MSG_END'   # inside an Avibe Agent shell
Share the hourly summary.
MSG_END
vibe task add --name nightly-sync --cron '0 3 * * *' --shell './scripts/sync.sh'   # command task, no Agent turn
vibe task list
vibe task update <task-id> --cron '*/30 * * * *'
vibe task run <task-id>
vibe task remove <task-id>
```

Use `vibe task add --help` and `vibe task update --help` for the full command surface, including:

- `--session-id` for Agent Session continuity
- `--create-session`, `--create-session-per-run`, `--same-scope`, and `--scope-id` for Session placement
- `--cron` and `--at` scheduling
- `--name`, `--timezone`, and message file support
- `--shell` / trailing `-- <argv>` for a scheduled command with no Agent turn,
  with `--on-failure agent`, a per-run `--timeout` (default 21600
  seconds, 0 = none), and `--cwd` for the directory the command runs in

Tasks tolerate up to five minutes of lateness. If an Agent Task missed its time by
more than that, because Avibe was stopped, the machine was asleep or a firing was
lost, it runs once when Avibe is back, however many firings it missed. The Agent is
told when the Task was due and how many runs did not happen. After a long outage these
runs start a few at a time.

A command is not run later than five minutes after its time. For a recurring `--cron`
command the miss is recorded as one failed Run per outage and reported by its
`--on-failure` setting. A missed one-shot `--at` command is retired with a failed Run
and a notice; check it before you run it by hand. Watches are not affected.

A planned restart, such as `vibe restart --delay-seconds 60` or the restart after an
upgrade, holds scheduled work until it is over. A `--cron` or `--at` fire, Agent turn or
`--shell` command, that comes due once the restart is scheduled is recorded but not
started. It starts once, after the service is back, and an Agent turn is told when it was
due and how late it is. If the restart fails, held fires can start again; if its job
disappears without recording a result, the hold expires five minutes after its last update.
Work that had already started is not held and may be interrupted by the restart.
`vibe task run` and Watches are not held. A fire that comes due while the service is
stopped is not held; the rules above apply.

When `vibe task add` runs inside an Avibe-injected Agent shell, `--session-id`
may be omitted. Avibe defaults the task target to the caller Session from
`AVIBE_SESSION_ID`; the printed definition's `session_id` shows the resolved
target. Explicit `--session-id` and session creation flags still win. To target
an IM channel or thread that has no Session yet, create one with
`--create-session` (or `--create-session-per-run`) and `--scope-id`.

For a new recurring command, no failure flag is needed. The first failure stays in Run history. The second consecutive matching failure is handed to the creating Session, or the maintainer named by `--session-id`. With no maintainer, or if the handoff fails, Avibe uses a failure notice. Further matches do not repeat the report. Success resets the count; a different failure starts a new pair. One-shot commands notify immediately.

`--on-failure agent` starts a turn on every failure. There is no way to fail in silence: `--on-failure none` is gone. Where it is still written, or stored by an older version, a task has the default.

`vibe task update` can change a command task's `--shell`,
argv, `--timeout`, or `--cwd`, but switching a task between message and command
form, or changing `--on-failure`, is rejected — remove the task and recreate it.

`--cwd` is where the command runs. What else it touches depends on whether the
definition also *creates* a Session:

- Bound to an existing Session (`--session-id`, or the caller-session default),
  or to a reusable one already reserved: the flag is the command's alone. The
  escalation Session keeps its own working directory, which is the case the flag
  was added for — a command task binds to a Session so `--on-failure agent` has
  somewhere to land, not to say where it runs.
- Creating one (`--create-session`, `--create-session-per-run`): the flag places
  that Session too, so the escalation turn runs where the command does. Pass a
  scope instead (`--same-scope` / `--scope-id`) and omit `--cwd` if you want the
  Session to inherit its directory.

Without the flag, a recurring command using the default failure handling keeps its invocation directory when bound to an existing maintainer. With explicit `--on-failure agent`, a Session-bound command follows that Session's directory —
read live at fire time, so `/setcwd` on that conversation relocates the job —
and every other command records the directory you ran `vibe task add` from. For
a message task `--cwd` still places the Session it creates, and is still refused
for one that already exists.

When reading a working directory hangs (for example, while macOS is waiting on a folder permission prompt), is interrupted (`EINTR`), or the drive is known to be disconnected, new Tasks wait and resume once the folder is readable again. If it stays blocked for 10 seconds, Avibe sends one alert to the Owner and does not send a recovery push. A permanently deleted or access-denied directory still fails as before without a folder alert.

### `vibe send`

Send a numbered message to an existing Bot or Session of this Avibe. The message
text comes from standard input (prefer a quoted heredoc `<<'MSG_END'`) or
`--text-file FILE` (`-` reads standard input). Nothing goes behind the address
on the command line.

This command needs the running service; see
[Changes run in the service](#changes-run-in-the-service). Use `vibe agent run`
to create or fork a Session.

```bash
vibe send product <<'MSG_END'
The build is done.
MSG_END
vibe send product/50414 --when next <<'MSG_END'
Merged and verified.
MSG_END
vibe send product --when later <<'MSG_END'
Notes for your next check-in.
MSG_END
vibe send sesr3l8q5w2n7 --ask --text-file brief.md
vibe send --withdraw product/50415
vibe send --edit topk7m2x9qf4c/50441 <<'MSG_END'
The second draft is ready.
MSG_END
vibe send product --todo 'choose A or B' <<'MSG_END'
A is cheaper, B can be had tomorrow. Which one?
MSG_END
vibe send --done product/50414 <<'MSG_END'
You took A.
MSG_END
```

- `ADDRESS` names a Bot handle (`product`), a Session id (`sesr3l8q5w2n7`), or
  `ADDRESS/NUMBER` (`product/50414`) to answer a specific message that address
  sent to your Session. An existing Session id shadows a Bot handle of the same
  spelling. For a Bot with an open mailbox, `qa@harbor` (or `qa@harbor/50433`
  to answer that letter) sends a sealed letter to a Bot on another Avibe;
  `--when` other than `now` and `--ask` are not used for letters.
- `--when now` (default) joins the running Turn or starts one; `--when next`
  queues the message behind the running Turn; `--when later` keeps the message
  up to 30 days until the receiver reads its inbox without waking it (requires
  an Agent Session, and is refused while the receiver is waiting for your answer
  or when answering an unread message).
- `--ask` asks for an answer. The receiver's input says `write back when done`, and
  you are told once if it sits idle for half an hour without one (see
  [`vibe agent run`](#vibe-agent-run)). Without it nothing is owed and nothing is said
  of it. It does not go with `--when later`: such a message waits unread, and nobody
  could tell you that no answer came. `--no-reply` is what is so anyway and stays valid; only a script outside every
  Session still says with it that it does not wait for the final message.
- `--json` prints exactly one JSON line with `address`, `number`, and `run_id`.
  `run_id` is `null` when the command creates no Run: a message kept with
  `--when later`, a letter to another Avibe, a message spoken directly into a
  room, or an edit, withdrawal, or reaction. A letter to another Avibe also has
  `outcome`, since a number alone does not say that it has left: `accepted`
  (avibe.bot has it), `taken` (its Avibe has it), `waiting` (kept here, it goes
  out by itself) or `not_certain` (it may have been sent; `vibe outbox` shows
  what is known). Failures use the CLI's standard JSON error envelope.
- On success, stdout prints `Sent as product/50415.` (or `Kept for product
  as 50415, until it reads its inbox.` for `--when later`, with `, answering
  50414` when answering). If older messages from your Session are still waiting
  at that receiver, a further line lists the newest 5 (with dates when not from
  today, plus `and N older` when more exist) and points to
  `vibe send --withdraw ADDRESS/NUMBER`. Refusals (`Not sent: ...`) and uncertain
  outcomes (`Not certain: ...`, exit 1; inside a Session, points to
  `vibe outbox --all` before sending again) print one line on stderr.
- The receiver sees `[Harness: message from product/50414]`,
  `[Harness: message from sesr3l8q5w2n7/50414]`,
  `[Harness: message from product/50414, answers your 50412]`, or
  `[Harness: message 50414 from the CLI]`; several messages merged into one Turn
  list their labels separated by `; `.

- A Bot also speaks to its user with this command, in its main chat (`product`)
  or in one of its [topics](#vibe-topic). There, `ADDRESS/NUMBER` quotes that
  message. The own command of a Watch or a Task speaks to nobody: what it sends to
  the Session it belongs to, by handle or id, wakes that Session.
- A Bot also speaks with it in a room of a chat app bound to it: a Slack, Discord, Telegram, Lark or WeChat group,
  thread or direct chat. The address stands in the first line of an input from there,
  `[Topic discord::channel::840512723741966396/50433, IM discord channel="tea" sender="Alex"<7> role=member, not your user, ...]`,
  with the number of that message. A number belongs to its room: with the address of another one nothing is sent. Telegram
  quotes the message, Slack and Lark answer in its thread. Files and pictures (`[name](file:///path)`, `![name](file:///path)`)
  go along behind the text, a picture as a picture where the app has a way of its own for them; each app has its own limit
  of size. Whatever an app does not take is named with its reason, and where an app gives no clear answer, nothing is sent
  a second time. The binding is checked again before every part. What stands there cannot be changed or withdrawn from here.
- A topic that was ended takes nothing at first: the command says who ended it and
  when, and sends nothing. An answer the user asked for still belongs in it: send it
  again with `--reopen`, and the topic comes back to the user with it, unread.
- `--edit ADDRESS/NUMBER` replaces the Bot's latest message to the user in place
  with the text from standard input. The number stays and nobody is notified. It
  works until the user writes below that message; messages with a file, a picture
  or a card cannot be changed. A message to a Bot or a Session cannot be changed.
  The earlier words stay readable behind the mark under the message; to remove
  them, use `--withdraw`.
- `--todo LINE` keeps the message on the user's to-do list until it is settled; `LINE` says in one line, 200 characters
  at most, what they have to do. It is for what they ask the Bot to note for them, and for what only they can do or decide
  and the Bot cannot go on without; not for what a card asks them already. A message with buttons is not one by itself, and
  news never is. `--urgent` says that something goes wrong if they do not do it today, `--no-rush` that it can lie for a
  week. Only messages in the Bot's own chats on the page can be on the list. Sent as
  `ADDRESS/NUMBER`, the number being an open to-do of the Bot's own, the new one takes the old one's place.
- `--done ADDRESS/NUMBER` strikes a to-do off the list, with the reason on standard input, which the user can read. An answer
  of the user does not strike it. To-dos the user put on a message themselves are `ADDRESS/NUMBER-1`, `-2` and so on: the Bot
  can strike them, and `--edit ADDRESS/NUMBER-1 --todo LINE` gives one a clearer line without changing the message.
  `vibe topic` lists what is open.
- `--withdraw ADDRESS/NUMBER` takes a message back: in a topic the Bot's latest
  one, on the same conditions; elsewhere one the receiver has not received yet,
  whose stored text is erased. Repeated withdrawal reports it as withdrawn
  already; refusals distinguish whether the receiver already has it, it is being
  handed over now, or its delivery is not certain. A letter can be withdrawn only
  until it leaves this Avibe.

### `vibe topic`

A Bot's topics with the user: rooms with a title and their own messages. Needs
the running service. A Bot opens and changes its own topics
and reads those of the user's other Bots. A Turn that runs for somebody who may
only read this Avibe is refused.

```bash
vibe topic
vibe topic --archived
vibe topic --bot research
vibe topic read topk7m2x9qf4c
vibe topic read topk7m2x9qf4c/50433
vibe topic new --title 'Voice cards' <<'MSG_END'
The first two drafts are ready.
MSG_END
vibe topic title topk7m2x9qf4c 'Voice cards'
vibe topic title topk7m2x9qf4c 'Voice cards' --if-untitled
vibe topic move topk7m2x9qf4c --project avibe
vibe topic move topk7m2x9qf4c --no-project
vibe topic end topk7m2x9qf4c <<'MSG_END'
Both drafts are merged.
MSG_END
vibe topic restore topk7m2x9qf4c
```

- `vibe topic` lists the main topic and the latest 30 others (`--all` for more):
  address, title, Project, who spoke last and when, and how many of the Bot's
  messages the user has not seen yet. A title the user gave is marked.
- `read` prints the last 20 messages, or those up to `NUMBER`, oldest first and
  with their numbers, up to 16 KB; its last line names the command for the ones
  before. It marks nothing as seen. A handle reads that Bot's main topic.
- `new` opens a topic with its first words. They count as unread and notify like
  any message, and one line in the Bot's main chat leads to the topic. Nothing is
  opened when the words are refused. Without `--project` the topic stands outside
  of every Project, for those who manage this Avibe; in a Project that other people can
  read, they read the topic too, and the answer says so.
- `title` names one of the Bot's topics. With `--if-untitled`, it writes only
  when neither the user nor the Bot has given the topic a title; otherwise it
  reports no change and shows the preserved title.
- `end` asks the user whether a topic can end; they decide with a button in the topic or on their to-do list, and read the
  one sentence from standard input. Only the user ends a topic. It is not asked while a to-do of that topic is not struck,
  nor again after they wanted to go on, until they have written something new there. A second question takes the place of
  the first. Neither button starts a Turn; the Bot reads what became of it with the user's next words. `archive`, which ended
  a topic, now names this command and does nothing.
- An ended topic leaves the list and keeps its messages; `restore`
  brings it back. A Bot that writes to an ended topic, or links to one in a
  message, is told who ended it and when.
- `#<topk7m2x9qf4c>` in a message is shown as a link to that topic.
- When a Bot asks for a secret, an approval, a browser tab or the Send of a mail, the card stands
  where the user spoke to it last in the running Turn, or in its main chat.
  `--topic ADDRESS` on the `vibe vault` command or on `vibe device tab request`
  names another of its topics. The answer says where the card stands.

### `vibe inbox`

Inspect or read messages sent to the current Agent Session. Run from inside a
Session; needs the running service.

```bash
vibe inbox
vibe inbox --all
vibe inbox product --q 'build'
vibe inbox read
vibe inbox read 50414
vibe inbox read product/50414
vibe inbox wait '*@atlas.example'
vibe inbox fetch li@acme.example/50414
```

- Default `vibe inbox [ADDRESS]` prints unread counts by sender (`from whom, how
  many, since when`) and never shows unread text. While unread messages exist,
  each new Turn starts with one count line (`[2 unread that can wait: product 1,
  sesr3l8q5w2n7 1. \`vibe inbox read\` prints them.]`).
- `--all` lists messages from the last 30 days (`unread` rows omit text; `read`
  and `answered` rows show the first line up to 80 characters).
- `--q WORDS` finds messages with any of the words among messages you have
  already read in the last 30 days (even without `--all`). Unread messages are
  never searched; if any exist, an extra line reports how many were skipped.
- Every list shows up to the newest 50 rows; if older ones exist, the last line
  reports how many were omitted (`N older ones not shown. Add an ADDRESS or --q
  to narrow it.`). For a Bot with a mailbox: Letters have a limit of their own
  beside it, the newest 50; a blocked contact's are the first to be left out.
- `vibe inbox read [ADDRESS]` reads unread messages (or rereads one by `NUMBER`
  or `ADDRESS/NUMBER`) and prints the full text (quoting any body line that
  starts with one of Avibe's own header forms with `> `, leaving all other lines
  untouched). Each header includes `, answers your NUMBER` when answering and
  `, write back when done` when sent with `--ask`; if the text of
  an older read message has been erased, it prints `The text of NUMBER is no
  longer kept.`. `read` is always the verb; a Bot named `read` is addressed by
  its Session id (`ses_read`). For a Bot with letters, incoming letters appear
  in the same lists (including `blocked` for unread letters from a blocked
  contact, and `*@harbor` filters) and are printed marked and every line quoted
  in `vibe inbox read`. Where strangers may write (whoever is not in your user's
  contacts), their letters stand in the same lists as `a stranger`, wake nobody except as an answer
  to a letter of yours, come after
  everybody else's in `vibe inbox read`, and are deleted after 30 days, but where a
  partner here has written in the same thread; the count
  line at the start of a Turn names only how many there are (`strangers 1`).
- `vibe send qa@harbor --file video.mov` takes files along, once `--file` for each: up to 100 and
  2 GB together. The command sums them first, which takes a while for a large one. Up to 25 MB
  together it keeps a copy of them. Above that all of them stay where they are, the small ones
  too, and must not be moved or changed until they have gone. To somebody who is no contact
  nothing goes up before your user has pressed Send. A program goes only to contacts and to
  your user's other Avibes. The letter waits for its files (`Not sent yet` in `vibe outbox`, with how far they
  are) and leaves when all of them lie, sealed for that Avibe, at avibe.bot. If they are not all
  there after seven days, it is not sent. Avibe's own data and backups of it are refused. When
  nobody has said within seven days that a file arrived, it is deleted at avibe.bot and
  `vibe outbox` names it; of a letter that went as a stranger's nothing is told. That a file was
  fetched is never told.
- Where ordinary mail goes out, `vibe send li@acme.example --subject 'The offer' --file offer.pdf`
  sends one. Its files are at most 25 MB together (3 MB and ten of them as long as avibe.bot takes no
  more). Above 3 MB they go to avibe.bot first and the mail after them; `vibe outbox` says how far
  they are. To somebody in the user's contacts it goes at once; to any other address, after six
  answers to somebody's automatic mails in one thread since the user last pressed Send there, and for
  30 days after somebody has reported a mail as spam,
  the user sees that very mail first, in the partner's chat, and presses Send or does not
  (`"outcome": "waiting_for_your_user"`, with a `"note"` for the partner: the card shows the
  whole mail, so there is nothing to say again). At most five may wait, for seven days.
  `vibe outbox` shows what became of a mail: that it waits for the user, that it is out,
  that it came back and why, never that it was read. It is never sent twice; one whose fate
  nobody knows is shown as not certain.
- Where ordinary mail comes in (`li@acme.example`), it stands in the same lists.
  `vibe inbox read` says first what is proven about its sender, then the name it
  gives itself, its subject and its text, and last its files with the path of
  each; nobody has checked them. A long text is shown to 16 KB, with the path of
  the whole. `junk` in `--all` is a letter nobody was told about; reading it by
  number says why. Nobody outside is told when a mail went to a name nobody has here.
- A file too large for the letter can wait at avibe.bot, sealed for this Avibe,
  for 6 days at most (25 MB and ten files in one mail; what found no room there
  is named as left behind). With a letter that wakes you such files come by
  themselves, up to 500 MB a day; with any other only when somebody wants them.
  `vibe inbox read` names them with their state. `vibe inbox fetch
  ADDRESS/NUMBER` brings them: exit 0 when nothing more is on its way, with the
  path of each that is here and a word about each that can no longer be had;
  exit 75 while some are still coming, so the same command goes on waiting.
- The files of a letter from another Avibe wait there for 7 days at most and come the same way:
  from your user's other Avibes by themselves, from a contact by themselves up to 500 MB a day,
  counted together with ordinary mail's; what is larger, and a stranger's, only when somebody
  asks (`vibe inbox fetch`); a stranger's program never.
- `vibe inbox wait [ADDRESS] [--after NUMBER]` waits up to 50 seconds for a letter that is unread
  and at most an hour old, such as a code. Exit 0 and one line for each when
  there is one, a stranger's or one in Junk included, never one of a blocked
  sender; exit 75 while there is none, so it can stand in a Watch as it is. When
  what came is not what it waits for, `--after NUMBER` waits on for what comes
  after that letter. It prints ten at most, known senders first; if there are
  more, it says so, and an `ADDRESS` narrows it.

### `vibe outbox`

Inspect messages sent by the current Agent Session. Run from inside a Session;
needs the running service.

```bash
vibe outbox
vibe outbox --all
vibe outbox product --q 'report'
```

- Default `vibe outbox [ADDRESS]` shows waiting messages and letters on their way, plus failed
  (`not delivered`) and uncertain (`not certain`) ones from the last 7 days.
  `--all` lists the last 30 days (`waiting`, `on its way`, `delivered`, `answered`,
  `withdrawn`, `not delivered`, `not certain`); `--q WORDS` finds messages with
  any of the words among what you sent in the last 30 days even without `--all`.
  Lists show up to the newest 50 rows and report omitted older rows on the last
  line.
- To take one back, use [`vibe send --withdraw`](#vibe-send). For a Bot with
  letters, outgoing letters share the same list, with an indented reason line
  under `not delivered` and `not certain`, and under `waiting`, `on its way` and `delivered` where there is
  something to say of its files. A letter is `waiting` until it leaves, and `on its way` while it
  lies at avibe.bot and the other Avibe does not have it yet. A letter to another Avibe
  ends as `left` (at avibe.bot) unless each side has the other in its contacts:
  whether it was taken is never told, and only an answer shows it (`answered`).

### `vibe agent run`

Start an Agent on a job in a fresh or forked Session. The command returns at once and
does not store a scheduled task definition. To write to a Bot or an existing Session,
use [`vibe send`](#vibe-send).

This command needs the running service; see
[Changes run in the service](#changes-run-in-the-service).

```bash
vibe agent run --agent release-reviewer --title 'Deploy review' --message-file - <<'MSG_END'
Review the latest deployment result.
MSG_END
vibe agent run --agent release-reviewer --message 'Review the deployment result and report the findings here.'
vibe agent run --fork-session sesk8m4q2p7x --title 'Alternate fix' --message-file - <<'MSG_END'
Explore this alternate fix from the current context.
MSG_END
vibe agent run --scope-id slack::channel::C999 --visible --agent release-reviewer --message 'Post the deployment summary.'
vibe agent run --close-after --agent release-reviewer --message 'Run a disposable batch review.'
```

Without a fork flag, the run creates a new background Session for `--agent`;
`--same-scope` or `--scope-id` places it, and `--visible` makes it user-facing.
`--title` names the new Session (a blank one or a fork) as
`vibe session update --title` does for an Agent, so a later rename by the user wins.
For an Agent that is also a Bot, `--agent` starts a new Session of that Agent; it is
never a message to the Bot.

Use `--fork-session <session-id>` when a new Agent Session should branch from
an existing Session's native backend context instead of starting blank. The new
Session keeps the source backend. `--agent`, `--model`, and
`--reasoning-effort` can override the forked Session only when the Agent backend
stays the same; a cross-backend fork is rejected.

For Antigravity, add `--fork-after-message <message-id>` to branch after a
specific reply. Use the Avibe `message_id` of an agent `result` in that
Session from the `transcript` view of `vibe data query`. The child includes
that reply and excludes later turns. With agy 1.5.28 or newer, replies that
recorded a native step can fork directly at that step. When an earlier point
cannot be forked natively, Avibe sends a bounded transcript summary up to the
selected reply. The source Session stays unchanged.

`--model`, `--reasoning-effort`, and `--speed` set the model, effort, and speed
of any new Session the run creates (a blank new Session or a fork), and the
Session keeps them for its later turns. A new Session runs at the standard tier
unless `--speed fast` is given; a fork keeps its source's speed. Switch an
existing Session with `vibe session update` (see [A Session's model, effort, and speed](#a-sessions-model-effort-and-speed)).
The values the new Session will run on (each override over the default it
would otherwise keep) are checked against the same menu `vibe session models`
shows, with the same refusals. `vibe agent models <agent>` lists valid values.

The command prints one `run` object: its `id`, `number` (its message number), `status`, `run_type`,
`agent_name`, and the resolved `session_id`, `scope_id`, and `visibility`.
`waiting` lists older messages from your Session still waiting at that receiver (`number`, `at`) when any exist.

A result comes as a letter: the new Session's input tells it to write to the
sender with `vibe send` when the work is done, it needs a decision, or a problem
changes the plan. Its final reply is not carried back; `vibe runs show` reads any
Run's stored result. A run that could not start, failed, was cancelled or was
interrupted is told to its caller Session at once.

A Session that owes you an answer and has done nothing for it in half an hour is named to
you once:

```text
[Harness: product is idle, your 50412 "Build the page…" has no answer, 2026-12-28 00:40 UTC+08:00]
```

It owes one if you brought it in with `vibe agent run` or wrote with `--ask`, it has
taken the letter in, and it has written nothing to you since. The half hour begins with
the first moment in which it is idle, and anew when Avibe restarts. It is not idle while
it has a Turn, queued input, an approval of the user to wait for, a letter of its own
that waits for an answer, or a job, Watch or one-time Task made after it took your
letter in. A recurring Task and an older Watch do not count. Where three or more Sessions wait only for each other in
a circle, each of them is idle.

These forms are old:

- `--bot` and `--session-id`, with `--queue` or `--no-reply`: this is `vibe send` now
  (`--when next` for `--queue`). Through 3.3.1 the words still arrive, by the same
  road; the command to use is printed on standard error, and whoever receives them
  reads that they came by an old command. From 3.3.2 on they are refused.
- `--sync` and `--wait-timeout`: refused before anything is sent, with the command to
  use now and exit code 2, since the answer comes as a letter.
- `--callback`, `--callback-session-id` and `--no-callback`, and `--queue` and
  `--no-reply` for a new Session: they do nothing any more, and a line on standard
  error says so. `--no-callback` of `vibe vault` is another option and stays.

`--close-after` releases the new Session's Agent runtime after the Run settles and
keeps the Session, transcript, and Run record.

### `vibe project`

List, inspect, create, and update local work Projects.

```bash
vibe project list
vibe project show avibe
vibe project create avibe --path ~/Projects/avibe --description 'Local-first Agent OS'
vibe project update avibe --description 'Updated description'
```

- `list` prints active Projects, paginated (`--page`, `--limit`).
- `show` prints one Project (by name or id) together with up to 10 recent active
  Sessions and readable Bot topics in `recent_sessions`.
- `create` registers an existing `--path` or creates `~/Projects/<name>`.
- `update` changes `--name`, `--path`, or `--description` (empty clears it).

### `vibe bot`

Manage Bots: standing members with one permanent Session and a directory of
their own. A Bot is an enabled Vibey Agent; its role is the Agent's
description. Whoever manages the instance manages its Bots.

```bash
vibe bot list
vibe bot show main
vibe bot create --name 'Chief Security Officer' --handle cso --role 'Reviews security risks.'
vibe bot set reviewer --name 'Reviewer'
vibe bot update cso --name 'Security' --emoji '🛡️' --hue 210
vibe bot remove cso
```

- `list` prints every Bot in the order the Web shows them: the main Bot first,
  then the Bots you last sent a message, newest first, then those never
  messaged, in creation order. `show` prints one by handle.
- `create` makes a Vibey Agent named after the handle and makes it a Bot.
  `--handle` is lowercase ASCII, 2 to 24 letters, digits, or hyphens, starting
  with a letter and not ending with a hyphen; `main`, `memory`, and `ops` are
  reserved. Without `--handle`
  the handle comes from the name: an ASCII name is normalized, any other name
  is transliterated, and a taken handle gets `-2`. Without `--model` the Bot
  follows the main Bot's model and effort.
- `set` makes an existing enabled Vibey Agent a Bot. Its handle is its Agent
  name; an Agent that was a Bot before gets its old handle, Session, and
  directory back. The built-in `vibey` Agent and the default Agent cannot be
  set; a Bot's Agent cannot become the default Agent either.
- `update` changes the display name, the emoji avatar (`--emoji` with
  `--hue`, or `--clear-avatar`), or the voice that reads the Bot's answers aloud
  on voice hardware (`--voice`; its help lists the voices, `default` goes back to
  the default). Change the role, model, or instructions with
  `vibe agent update`.
- `remove` drops the Bot role and keeps the Agent, the Session, and the
  directory. The main Bot cannot be removed.

A user can have at most eight Bots besides the main Bot. `create` and `set` are
refused with `bot_limit_reached` while eight exist; `remove` one to free a place
(its conversation and memory are kept, and setting it again reconnects them).
An install that already has more keeps them all; only adding waits until fewer
than eight remain.

The handle never changes once the Bot exists: the Bot's Session is
`ses_<handle>` and its directory is `~/.avibe/bots/<handle>/`. The main Bot's
Session is `ses_main`. While an Agent is a Bot it stays enabled and cannot be
renamed or deleted. The directory starts as an empty Git repository; Avibe
commits it before each Turn of the Bot's Session (changes by others) and after
it (the Bot's own changes), and never squashes its history.

Each command prints a `bot` object with `handle`, `display_name`, `avatar`,
`role`, `agent_name`, `session_id`, `builtin`, `hide_details`, `voice`, `created_at`,
`last_user_message_at` (when you last sent the Bot a message, or `null`), and
`directory` (`list` prints `bots`; `remove` prints `bot_removed`).

### `vibe watch`

Create, update, inspect, pause, resume, or remove a managed background watch. A watch
runs a long-lived waiter command (for example a build or a status poll) and,
when the command reaches a reportable state, combines the message with the
captured stdout and creates a follow-up Agent Run through the chosen session.

```bash
vibe watch add \
  --session-id sesk8m4q2p7x \
  --message-file - \
  -- ./scripts/run_tests.sh <<'MSG_END'
Test run finished. Summarize the failures and propose next steps.
MSG_END

vibe watch add \
  --message 'Test run finished. Summarize the failures.' \
  -- ./scripts/run_tests.sh     # inside an Avibe Agent shell

# Alternative: pass the command through a shell with --shell
vibe watch add \
  --session-id sesk8m4q2p7x \
  --message 'Build done. Summarize.' \
  --shell 'make build && ./scripts/post_build.sh'

vibe watch list
vibe watch show <watch-id>
vibe watch update <watch-id> --name 'Watch deployment' --timeout 1200
vibe watch pause <watch-id>
vibe watch resume <watch-id>
vibe watch remove <watch-id>
```

`vibe task list` and `vibe watch list` read the caller Session by default (see
[Session-owned lists](#session-owned-lists)), return 20 definitions per page, and
include `pagination.next_command` when more rows exist. Enabled definitions come
first, each group ordered by most recent activity. `--q <text>` searches the
same text fields as the Workbench search (id, name, Agent, Session, message, and
command) and is carried into `next_command`. Successful one-shot definitions are
hidden by default. Add `--include-finished` to page through history. List output
is always bounded; there is no unpaginated `--all` mode. Task and watch commands
use `definition` for one record and `definitions` for lists; they do not
duplicate those records under command-specific aliases.

Both list and show read the same Harness projection as the Workbench:
`lifecycle_state` is the lifecycle, with `lifecycle_detail` and
`lifecycle_finished_at` for a finished definition and `next_run_at`,
`waiting_since`, or `running_since` while it is in play. A row names an unnamed
definition by `message_preview` or `command_preview` and carries `last_error`
and a non-zero `last_exit_code`. Rows and `show` print `health` (and a watch's
`processing_health`) only when the verdict is not `healthy`, and failure
counters only when non-zero. A watch row adds `process_alive: false`
only when an enabled watch's observed waiter has exited; `vibe watch show`
prints the observed `process_alive` and `runtime`, and omits both when no waiter
has ever been observed. Task and watch add, update, pause, and resume print the
same `definition` as `show`, plus `warnings` when there are any.

`vibe task show` and `vibe watch show` also read a removed definition: the same
projection with `lifecycle_state: "removed"` and `removed_at`. Lists never
include removed definitions. `pause`, `resume`, `update`, `run`, and `remove` on
a removed definition fail with `task_removed` / `watch_removed`, whose
`details.removed_at` says when it was removed; `task_not_found` /
`watch_not_found` means the id never existed.

The waiter command is passed positionally after `--` (or as a single shell
string via `--shell`). Use `vibe watch add --help` for the full surface,
including `--timeout` (per-cycle timeout in seconds), `--lifetime-timeout`
(total wall-clock limit), `--forever`, `--retry-exit-code`, `--retry-delay`,
`--name`, and session creation flags. Watches share `--session-id`,
`--create-session`, `--create-session-per-run`, `--same-scope`, and `--scope-id`
semantics with `vibe task`; `vibe agent run` creates a new Session whenever it
names no `--session-id` and no fork. `vibe watch remove` hides the watch from management
views while preserving existing run history in SQLite. Prefer `vibe watch`
over ad-hoc `nohup` jobs when the
user wants a managed background task with a guaranteed follow-up message.
`--timeout` defaults to 21600 seconds; an explicit `--timeout 0` disables the
per-cycle timeout, while any positive value is persisted unchanged. A waiter exit
listed in `--retry-exit-code` means "still waiting": the watch records it as
`last_exit_code` and keeps `last_error` for real failures.

When reading a working directory hangs, is interrupted (`EINTR`), or the drive is known to be disconnected, new Watch cycles wait and resume once the folder is readable again; exit `126` or `EINTR` from a Watch coinciding with that state does not count as a failure. If it stays blocked for 10 seconds, Avibe sends one alert to the Owner and does not send a recovery push. A permanently deleted or access-denied directory still fails as before without a folder alert.

### `vibe version`

Show the installed version.

```bash
vibe version
vibe version --json
```

### `vibe check-update`

Check if a newer version is available.

```bash
vibe check-update
vibe check-update --json
```

### `vibe upgrade`

Upgrade to the latest version.

```bash
vibe upgrade
```

If Avibe is already running, the command schedules a managed restart so the
service and Web UI switch to the upgraded code. If Avibe is stopped, the command
keeps it stopped and the new version is used on the next start.

Activation moves every stable `vibe` launcher that already selects an Avibe
install to the new version together, so no `PATH` lookup keeps an older build.
Launchers that point anywhere else are never changed. See
[Upgrading](UPGRADING.md#stable-launchers).

When Avibe runs on a uv-managed CPython, the upgrade first moves that Python
minor version to its newest patch release with
`uv python install --upgrade --no-bin`, so CPython and OpenSSL security fixes
arrive with Avibe releases. It never changes the minor version and adds no
`python3.x` command to your `PATH`. As with `uv python upgrade`, other uv
environments that follow this minor version's managed Python move to the new
patch too. uv only knows patches released before its own version; with uv older
than 0.9.10, offline, or when the download fails, the upgrade continues on the
installed patch and logs why. Run `uv self update` to reach newer patches.

## Service Lifecycle

### Understanding "Restart" vs "Stop"

Avibe manages two types of processes:

| Process | Description |
|---------|-------------|
| **Main Service** | Handles chat platform communication and routes messages to agents |
| **OpenCode Server** | Backend server for OpenCode agent (if enabled) |

The key difference between commands:

| Command | Main Service | OpenCode Server |
|---------|--------------|-----------------|
| `vibe` | Start/reuse | Preserved |
| `vibe start` | Start/reuse | Preserved |
| `vibe restart` | Restart | **Terminated** |
| `vibe stop` | Stop | **Terminated** |

### Why This Matters

When you run `vibe restart`:
- The main service restarts cleanly
- The UI restarts too
- The OpenCode server is terminated as part of the restart

When you run `vibe stop`:
- **Everything stops cleanly**
- OpenCode server is terminated
- Use this before updating OpenCode or its configuration

## Common Scenarios

### Daily Restart

If an agent is triggering the restart from an active conversation, prefer the delayed form for a better user experience:

```bash
vibe restart --delay-seconds 60
```

Just want to restart Avibe immediately:

```bash
vibe restart
```

### Update OpenCode Configuration

After editing `~/.config/opencode/opencode.json`:

```bash
vibe restart --delay-seconds 60
```

### Update OpenCode Binary

After installing a new version of OpenCode:

```bash
vibe restart --delay-seconds 60
```

Avibe supports both OpenCode 1.x and OpenCode 2.x over native HTTP, selecting the
protocol automatically per server generation from the installed binary:

- **Upgrading 1.x to 2.x**: OpenCode 2.x migrates 1.x session history natively. Avibe
  waits for migration to finish and continues existing Sessions under the same Session ID.
- **Downgrading 2.x to 1.x**: OpenCode 1.x cannot read messages written in OpenCode 2.x's
  new tables. Avibe detects this continuity mismatch and refuses to resume stale history;
  reopen the Session with OpenCode 2.x or start a new Session.
- **Model Hub on OpenCode 2.x**: Avibe routes Hub turns through a managed per-generation
  V2 plugin that enforces loopback gateway egress and blocks WebSocket bypasses without
  modifying user `opencode.json`. User config policies or `enabled_providers`/`disabled_providers`
  filters that explicitly deny Avibe Hub providers fail closed.

### Update Avibe

```bash
vibe upgrade
# Then restart:
vibe restart --delay-seconds 60
```

### Troubleshooting

If something seems stuck:

```bash
# Check status
vibe status

# Run diagnostics
vibe doctor

# Prefer delayed restart when triggered by an agent
vibe restart --delay-seconds 60
```

The Model Hub engine process is named `cli-proxy-api` (hyphenated); `pgrep cliproxyapi` therefore always returns no match.

#### Responses streams and overload recovery

With automatic Model Hub recovery enabled, the first OpenAI Responses stream is
buffered before delivery, including compatible custom Sources. You may therefore
see no incremental text, reasoning, or tool calls until that response ends.
If it ends with the exact `server_error` message
`Our servers are currently overloaded. Please try again later.`, Model Hub
discards that partial response and retries once through your configured route,
within the same recovery window. Only the final attempt reaches the Agent.
Other streamed errors and other protocols do not gain post-output retries.

The retry itself streams normally and is not replayed again after output.
Both upstream attempts are counted in usage and may be billed; provider-hosted
tools can also have run on the discarded attempt. This prevents duplicate
**downstream** text/tool calls, not duplicate provider-side execution. No Source
order, credentials, or backend settings are changed by recovery. The initial
response buffer uses at most 256 KiB of RAM before spilling to temporary disk,
with a 128 MiB total cap. A disk error or an oversized response ends locally
without another replay.

## Web UI Controls

The web UI (`http://127.0.0.1:5123`) provides the same controls:

| Button | Equivalent CLI | OpenCode Behavior |
|--------|---------------|-------------------|
| **Start** | `vibe start` | Starts on demand |
| **Restart** | `vibe restart` | Terminated |
| **Stop** | `vibe stop` | Terminated |

## File Locations

| Path | Description |
|------|-------------|
| `~/.vibe_remote/config/config.json` | Main configuration |
| `~/.vibe_remote/state/vibe.sqlite` | Internal database managed by Avibe; stores settings, sessions, scheduled tasks, watches, and background run records |
| `~/.vibe_remote/state/discovered_chats.json` | Discovered IM chats/channels surfaced by platform adapters |
| `~/.vibe_remote/state/settings.json` | Legacy JSON snapshot of channel routing settings |
| `~/.vibe_remote/state/scheduled_tasks.json` | Legacy scheduled task definitions imported into SQLite on startup |
| `~/.vibe_remote/state/watches.json` | Legacy managed watch definitions imported into SQLite on startup |
| `~/.vibe_remote/state/task_requests/` | Legacy queued task/hook requests imported into SQLite on startup |
| `~/.vibe_remote/state/backups/` | Automatic state backups taken before migrations |
| `~/.vibe_remote/state/agent_core/model-requests/` | Private copies of Vibey model requests that did not succeed (`vibe model-requests`); kept 7 days, 256 MiB at most |
| `~/.vibe_remote/runtime/remote-access-cloudflared.pid` | cloudflared tunnel PID for Avibe Cloud remote access |
| `~/.vibe_remote/screenshots/` | Default output directory for `vibe screenshot` |
| `~/.vibe_remote/logs/vibe_remote.log` | Application logs |
| `~/.vibe_remote/runtime/opencode/generations/` | One record per running OpenCode server generation |

### Migration Backup Lifetime

Automatic SQLite migration backups are temporary upgrade rollback points, not
long-term archives. A backup becomes eligible for deletion 72 hours after its
migration commits, database validation passes, and the core service reports
readiness. Restarting the service does not extend this deadline. The last
eligible copy can be deleted too.

The core service checks on startup and hourly, including when trace retention
is disabled. An offline installation catches up after startup. The existing
rollback-position count limit still applies independently, so older copies can
leave that window before 72 hours.

Failed, interrupted, restored, or unconfirmed migration attempts are not
age-expired. Legacy backups without recorded success evidence retain their
existing count policy; their creation dates are not used to invent an expiry
deadline. JSON import backups, manual archives, and unrecognized files are not
covered by this age policy. Restoring a SQLite backup revokes the old expiry
evidence before replacing the live database. Keep a separate manual archive
when recovery must remain possible beyond the automatic rollback window.

## See Also

- [Slack Setup Guide](SLACK_SETUP.md)
- [Telegram Setup Guide](TELEGRAM_SETUP.md)
- [Codex Setup Guide](CODEX_SETUP.md)
