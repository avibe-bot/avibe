# Desktop Release Gate Automation (macOS Guest)

`scripts/desktop_gate/` automates the fixed, repeatable checks of the macOS Desktop release gate inside the macOS regression guest (invoked over SSH by the regression runner). The Agent only runs new release-specific checks, visual checks, and UI interactions that require real clicks or typing.

## Output Contract and Privacy Rules

Every check script in `scripts/desktop_gate/`:

- Emits one compact JSON object line per check to stdout:
  `{"check":"<name>","pass":true|false,"observed":...,"expected":...,"evidence":"..."}`
- Emits one short human-readable summary line at the end:
  `SUMMARY <script>: <passed>/<total> passed` (with failed check names when any check fails).
- Exits `0` only if every check passed; exits non-zero otherwise.
- Automatically redacts URLs, `.avibe.bot` hostnames, email addresses, bearer tokens, cookies, passwords, UUIDs, account/profile/instance/tunnel IDs, and IP addresses from `observed`, `expected`, and `evidence`.
- Never prints secrets, tokens, cookies, instance addresses, account IDs, or user data contents.
- Restores modified state on exit (`EXIT`/`INT`/`TERM` traps): `instance-client.json` in `check_record_absent.sh`, the guest `vibe` instance in `check_4496_unreachable.sh`, the direct-path setting in `check_direct_toggle.sh`, and private-network firewall rules in `check_link_recovery.sh`.

## Guest Prerequisites

Never run these scripts on a live desktop. Run them **inside the isolated macOS guest only**:

1. **Guest-only confirmation guard:** set `AVIBE_GATE_GUEST_CONFIRM=1` in the guest environment. `run_all.sh` and every check script refuse to run without it (printing one error line and exiting non-zero before quitting apps, moving records, or stopping services); only read-only `run_all.sh --list` and `--help` work without it.
2. **Shell and Python:** macOS system `/bin/bash` (GNU bash 3.2 compatible; no associative arrays) and `python3` (standard library only; override with `AVIBE_GATE_PYTHON`).
3. **Desktop app bundle:** target `Avibe.app` installed on the guest and pointed to by `AVIBE_GATE_APP_BUNDLE`.
4. **Signed-in remote instance precondition (for checks 1, 3, 4, 5, 6):** the Agent has signed in and opened the guest's paired remote instance so `instance-client.json` has `last_committed.kind == "remote"` and the guest `vibe` instance is running.
5. **Accessibility permission for Quit ("Keep Runtime"):** checks 1, 2, 3, and 6 drive `Cmd-Q` and click the `"Keep Runtime running"` (or `"保持运行时运行"`) dialog via `osascript` (System Events).
   - If the guest SSH session does not have macOS Accessibility permission (or `AVIBE_GATE_QUIT_MODE=manual`), the scripts fail cleanly with `accessibility_unavailable` instead of inventing a `kill`/`pkill` workaround; in that case the Quit ("Keep Runtime") dialog step stays with the Agent.
6. **Private-network block/lift hook (for check 5):** either `AVIBE_GATE_NET_BLOCK_CMD` and `AVIBE_GATE_NET_LIFT_CMD` (pointing to the guest's `pfctl` anchor helper), or `AVIBE_GATE_USE_PFCTL=1` with passwordless `sudo -n pfctl` permission for the configured anchor (`AVIBE_GATE_PF_ANCHOR`).

Check 5 assumes the default `~/.avibe/logs/vibe_ui.log` belongs to the guest's own instance. It records the selected family and scope, not the peer IP. Because `scope=local` can include a public peer on the same network, the built-in block also requires `ifconfig -a` to show at least one non-loopback prefix in that family and all such prefixes to fall wholly within the blocked ranges. For a different or copied log, mixed or public prefixes, or uncertain coverage, set both `AVIBE_GATE_NET_BLOCK_CMD` and `AVIBE_GATE_NET_LIFT_CMD` to block and restore the actual path.

## Environment Variables

No hostnames, IPs, account names, passwords, tunnel IDs, or team IDs live in the repository. Pass guest-specific paths and hooks through environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `AVIBE_GATE_GUEST_CONFIRM` | *(unset)* | Required (`1`) in the isolated macOS guest to authorize running `run_all.sh` or any check script. |
| `AVIBE_GATE_APP_BUNDLE` | `/Applications/Avibe.app` | Path to the `Avibe.app` bundle under test on the guest. |
| `AVIBE_GATE_RECORD_PATH` | `~/Library/Application Support/bot.avibe.desktop/instance-client.json` | Desktop connection record file path. |
| `AVIBE_GATE_WORK_DIR` | `/tmp/avibe-desktop-gate` | Temporary directory on the guest for timestamped stderr logs and record backups. |
| `AVIBE_GATE_PYTHON` | `python3` | Python 3 executable on the guest (stdlib only). |
| `AVIBE_GATE_INSTANCE_ENV` | *(empty)* | Optional shell file sourced in a subshell before invoking the guest instance CLI. |
| `AVIBE_GATE_VIBE_BIN` | `vibe` | Guest instance CLI executable name or path. |
| `AVIBE_GATE_INSTANCE_UI_LOG` | `~/.avibe/logs/vibe_ui.log` | Path to the guest instance `vibe_ui.log`. |
| `AVIBE_GATE_REMOTE_HEALTH_URL` | *(empty)* | Optional remote health URL polled in `#4496` to verify unreachable/reachable state (never printed). |
| `AVIBE_GATE_LOCAL_HEALTH_URL` | *(empty)* | Optional loopback health URL polled in `#4496` (never printed). |
| `AVIBE_GATE_DESKTOP_STDERR` | *(auto from last launch)* | Captured stderr log of the running Desktop process for checks 4 and 5. |
| `AVIBE_GATE_QUIT_MODE` | `osascript` | `osascript` to drive Quit ("Keep Runtime") via System Events, or `manual` to leave Quit to the Agent. |
| `AVIBE_GATE_NET_BLOCK_CMD` | *(empty)* | Guest command that blocks private-network paths (`pfctl` anchor helper). |
| `AVIBE_GATE_NET_LIFT_CMD` | *(empty)* | Guest command that lifts the private-network block (required when `AVIBE_GATE_NET_BLOCK_CMD` is set). |
| `AVIBE_GATE_USE_PFCTL` | `0` | Set to `1` to use the built-in `sudo -n pfctl -a <anchor>` private-network block/lift rules (keeps `lo0` and TCP port 22 open). |
| `AVIBE_GATE_PF_ANCHOR` | `com.apple/avibe-desktop-gate` | macOS `pf` anchor name used when `AVIBE_GATE_USE_PFCTL=1`. |
| `AVIBE_GATE_EXPECTED_VERSION` | *(empty)* | Expected `CFBundleShortVersionString` for `check_self_update.sh`. |
| `AVIBE_GATE_EXPECTED_TEAM_ID` | *(empty)* | Optional expected Apple Team Identifier for `check_self_update.sh` (value is never printed). |
| `AVIBE_GATE_RELAUNCH_ROUNDS` | `3` | Number of Quit/relaunch rounds in `check_relaunch.sh`. |
| `AVIBE_GATE_COLD_QUIT_DELAYS` | `1 2 4` | Space-separated early-quit delays (seconds) for `check_cold_start_quit.sh`. |
| `AVIBE_GATE_LINK_RECOVERY_ROUNDS` | `1` | Number of block/lift rounds in `check_link_recovery.sh`. |
| `AVIBE_GATE_LAUNCH_TIMEOUT_SEC` | `15` | Per-launch stderr capture window (seconds). |
| `AVIBE_GATE_DIRECT_START_MAX_SEC` | `10` | Maximum allowed seconds for `desktop direct: a session started` on relaunch. |
| `AVIBE_GATE_QUIT_TIMEOUT_SEC` | `45` | Timeout waiting for the Desktop process to exit after Quit. |
| `AVIBE_GATE_INSTANCE_TIMEOUT_SEC` | `120` | Timeout waiting for the guest instance to stop or become reachable again. |
| `AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC` | `30` | Timeout waiting for `vibe remote direct status` and log path transitions. |
| `AVIBE_GATE_BLOCK_DURATION_SEC` | `20` | Duration (seconds) private-network paths stay blocked in `check_link_recovery.sh`. |
| `AVIBE_GATE_RECOVERY_TIMEOUT_SEC` | `60` | Timeout waiting for the direct link to return after lifting the block. |

## Script Reference

Run the default automated suite inside the guest:

```bash
AVIBE_GATE_GUEST_CONFIRM=1 bash scripts/desktop_gate/run_all.sh
```

Select or exclude specific checks with `--only <csv>`, `--skip <csv>`, `--include <csv>`, or inspect all check IDs with `--list`.

| # | Script | `run_all.sh` ID | What It Checks | Hand-off / State Restoration |
| --- | --- | --- | --- | --- |
| 1 | `check_relaunch.sh` | `relaunch` | Quits (Keep Runtime) and relaunches via `open --stderr` 3 times. Verifies `last_committed.kind == "remote"` before and after, zero Rust panics, live process, zero `desktop account restore:` errors, and `desktop direct: a session started` within 10 s. | Requires Accessibility for `osascript` Quit; otherwise Quit stays with the Agent. |
| 2 | `check_record_absent.sh` | `record_absent` | Quits app, backs up and moves `instance-client.json` aside, launches app, verifies no crash/panic, no remote direct session started, and `last_committed.kind` becomes `local`. | Quits app and restores the backed-up `instance-client.json` (also guarded by `EXIT` trap). |
| 3 | `check_4496_unreachable.sh` | `4496_unreachable` / `4496_local_relaunch` | **Phase `--phase unreachable`:** stops guest instance (`vibe stop`), relaunches Desktop and verifies local fallback (`desktop account restore:` logged, no direct session) while `last_committed.kind` stays `remote`; restarts instance (`vibe start --no-open-browser`), relaunches Desktop and verifies remote instance reopens automatically. **Phase `--phase local-relaunch`:** after the Agent clicks "This computer" from the instance list, verifies `last_committed.kind == "local"`, relaunches, and verifies it stays `local`. | Restarts guest instance on `EXIT` trap if interrupted while stopped. The instance-list click stays with the Agent. |
| 4 | `check_direct_toggle.sh` | `direct_toggle` | Runs `vibe remote direct off`, times `vibe remote direct status` reaching `disabled` and contemporaneous logs showing tunnel fallback (`client=desktop` `phase=close`, `direct rendezvous ... outcome=refused`, or Desktop stderr session ended; buffered historical `rendezvous path_use` summaries are excluded); runs `vibe remote direct on`, times status reaching `running` and `client=desktop` `vibe_ui.log` returning to `selected=ipv4|ipv6`. | Restores initial direct setting on `EXIT` trap. |
| 5 | `check_link_recovery.sh` | `link_recovery` | Confirms active `client=desktop` `ipv4`/`ipv6` selection (and `scope=local` when using built-in `pfctl` private-network rules), blocks private-network paths for 20 s, lifts the block, verifies `client=desktop` experienced path disruption (`phase=close` or `selected=relay|unknown`) before returning to the initial selected path in `vibe_ui.log`, and verifies native Desktop PID continuity and captured stderr health (requiring `AVIBE_GATE_DESKTOP_STDERR` or a prior scripted launch). | Always lifts the block on `EXIT`/`INT`/`TERM` trap (retaining the cleanup flag if lifting fails). WebView document no-reload and composer draft verification stay with the Agent. |
| 6 | `check_cold_start_quit.sh` | `cold_start_quit` | Launches Desktop and quits (Keep Runtime) at ~1, ~2, and ~4 s after `open`, relaunches, and verifies `last_committed.kind` stays `remote` throughout and the remote instance reopens with zero panics. | Requires Accessibility for `osascript` Quit; otherwise stays with the Agent. |
| 7 | `check_account_record.sh` | `account_signed_in` / `account_signed_out` | Strictly read-only inspection of `instance-client.json`: `--expect signed-out` verifies `"account_id"` is present with value JSON `null` and `last_committed.kind == "local"`; `--expect signed-in` verifies `"account_id"` is a non-empty string (value redacted). | Email-code sign-in and sign-out clicks stay with the Agent. |
| 8 | `check_self_update.sh` | `self_update` | Read-only bundle verification run after the Agent clicks `"Update this app"`: checks `CFBundleShortVersionString`, `codesign -v --strict`, zero `com.apple.quarantine` attributes, and `codesign -dvv` `TeamIdentifier` present (and matching `AVIBE_GATE_EXPECTED_TEAM_ID` if set). | Panel click ("Update this app") stays with the Agent. |

## What Stays With the Agent

The following checks remain Agent-driven (over guest Screen Sharing / visual inspection or new-feature verification) and are intentionally **not** scripted here:

- **Typing without a click** in fresh Terminal, Editor, and Show windows (and recording timing/first-character behavior).
- **App Lock** (enabling, locking, unlocking via Cmd-Tab or reopen, and verifying no key reaches any page behind the lock).
- **Desktop Mini** (summoning via shortcut/tray/pet, first-letter typing checks, and remote-window Mini settings verification).
- **The starting card** (confirming no `127.0.0.1` appears during startup).
- **Screenshots and any visual judgment** (page content, layout, error banners, and WebView document no-reload / composer draft text remaining visible during link recovery — `view.reload()` does not restart the native Desktop process or emit an unconditional log line).
- **Show routes** (Dock / App Library entry, Show Pages list, chat header `Visualize -> New window`, deep link `avibe://show/<session id>`).
- **Panel and menu clicks:** selecting `"This computer"` from the instance list (before `check_4496_unreachable.sh --phase local-relaunch`), email-code sign-in and `"Sign out on this device"` (before `check_account_record.sh`), clicking `"Update this app"` for self-update (before `check_self_update.sh`), and clicking the Quit `"Keep Runtime running"` dialog if the guest does not have Accessibility permission enabled for `osascript`.

## Local Pure Validation

Validate syntax and pure parsers locally without starting any VM or display:

```bash
bash scripts/desktop_gate/tests/run_tests.sh
```
