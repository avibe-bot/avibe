# Standing Per-RC Performance Record

Each RC cut records one fixed, repeatable **60 s** realistic-load window on an isolated local Incus regression instance and compares it beside the previous RC's record.

**Rules:**
- **Records and compares; never blocks a cut.** `scripts/rc_perf_record.py compare` always exits `0` for valid records even when numbers regress.
- **No real model tokens.** The workload exercises the local UI server, controller dispatch bus, Show Page event stream, and Vite HMR using synthetic guest-only identities over loopback.
- **Run inside Incus only.** Never run synthetic load on the operator's live workstation.

## How the Release Lane Runs It

1. Bring up (or reuse) an isolated worktree regression instance at the RC commit (do not overwrite real Avibe Cloud pairing on `master`):

   ```bash
   python3 scripts/incus_regression.py up --target worktree --slug rc-perf --seed none
   ```

   On macOS/Lima, prefix commands with `INCUS_CMD="limactl shell avibe-incus-regression -- sudo incus"` as described in `docs/regression/README.md`.

2. Run the standing 60 s measurement and print the hand-over comparison table:

   ```bash
   python3 scripts/rc_perf_record.py record \
     --rc-tag gh-vX.Y.ZrcN \
     --target worktree \
     --slug rc-perf
   ```

   What `record` does:
   - Enforces `--target worktree` (refuses `--target master` because setup writes synthetic projects/sessions/remote config and restarts the service), verifies the frozen v3 harness SHA-256 digests in `scripts/rc_perf_harness/`, and enforces container loopback port `5123` (required by frozen `viewers.py`).
   - Takes `incus_regression.target_update_lock` for the full run, verifies any existing `--hold-owner`, establishes a temporary instance hold on an unheld worktree target, and traps `SIGTERM`/`SIGHUP` so cleanup runs on interruption.
   - Pushes the harness and read-only in-process probe into the guest, ensures the synthetic loopback remote fixture and 3 Show pages exist (refusing to overwrite a non-synthetic `remote_access` config), installs a temporary `avibe-regression.service` systemd drop-in, and restarts the service.
   - Runs a warm-up (default `30 s`), a `60 s` idle window, then `60 s` under load (`3` simulated remote Show + Workbench + HMR tabs and `30` absolute ticks at `2 s` spacing via frozen `workload.py` + `viewers.py`), checks event delivery and cross-page isolation with frozen `verify_delivery.py` plus Vite HMR participation, and runs read-only `EXPLAIN QUERY PLAN` over queries observed during the load window.
   - Always removes the temporary systemd drop-in, restarts `avibe-regression.service` clean, and releases any temporary hold it created (printing a loud warning and retaining the temporary hold if drop-in removal fails).
   - Writes the JSON record (keeping missing/empty-window/zero-SQL-under-load probe telemetry distinct from `0.00 /s` as `n/a` with a warning, alongside raw `opens_total` and `sql_count` counts) and prints the short markdown table against the previous RC record (auto-discovered, or passed with `--previous <path>`). Paste that table and the one-line callout directly into the RC hand-over.

3. Re-render a comparison table offline at any time:

   ```bash
   python3 scripts/rc_perf_record.py compare <this-rc.json> <previous-rc.json>
   ```

   Preview planned Incus commands without contacting the daemon using `--dry-run`.

## Where Records Are Kept

- **Default path:** `.runtime/incus-regression/rc-perf/<rc-tag>.json` under the shared git common root (already gitignored via `.runtime/` and shared across worktrees, matching `.runtime/incus-regression/worktrees.json`).
- **Override:** pass `--records-dir <dir>` (or set `AVIBE_RC_PERF_DIR`) to store records in an untracked local operator archive directory outside the repository, or `--out <path>` for a specific file.
- **Never commit** raw records, guest telemetry logs, or credentials into the public repository.

## What Each Number Means

| Row | Meaning (one line) |
| --- | --- |
| **UI CPU share (1 core)** | UI-server process CPU seconds divided by load-window wall time, as a percentage of one CPU core (`/proc/<pid>/stat`). |
| **Local `/health` p95** | 95th-percentile loopback `GET /health` response time in milliseconds sampled at `2 Hz` during the load window. |
| **File opens/s (idle / load)** | Total UI + controller `open()` audit events per second during the idle and load windows (separate `V2Config.load`, `config.json` open, and config parse counters are kept in the JSON record). |
| **SQLite `BEGIN IMMEDIATE`/s (idle / load)** | UI + controller SQLite `BEGIN IMMEDIATE` write transactions per second (SQLAlchemy and `MobileStore`) during the idle and load windows. |
| **Slowest SQL** | Highest single-statement SQL duration observed during the load window, with its normalized statement text (no parameter values). |
| **Growing-table full scans (`SCAN` / `TEMP B-TREE`)** | Count of distinct load-window queries whose read-only `EXPLAIN QUERY PLAN` shows a `SCAN` on a growing table or a `USE TEMP B-TREE` on a query touching a growing table (`agent_sessions`, `messages`, `agent_events`, `agent_runs`, `session_turns`, `run_definitions`, `show_pages`, `show_session_events`, `vault_audit`, `message_search_documents`). |

## Clearly-Worse Thresholds and Comparability

A row is named on the `Clearly worse:` line when it worsens by **at least both** the relative threshold (`+25%`, or any increase from `0`) and a minimum absolute floor (so small noise does not trigger):

- **UI CPU share (1 core):** `+25%` and `+2.0 pp`
- **Local `/health` p95:** `+25%` and `+2.0 ms`
- **File opens/s (idle / load):** `+25%` and `+1.0 /s` (idle) or `+2.0 /s` (load)
- **SQLite `BEGIN IMMEDIATE`/s (idle / load):** `+25%` and `+0.25 /s` (idle) or `+0.50 /s` (load)
- **Slowest SQL:** `+25%` and `+5.0 ms`
- **Growing-table full scans:** any increase of `+1` or more

**Window comparability:** the standing check uses **30 absolute ticks at 2 s spacing (60 s)**. All rate rows are normalized per second; never compare a 60 s run directly against a raw 120 s total. If two compared records differ in window length, tick count, spacing, or frozen harness digest, `compare` prints a warning line.

## Dependencies

All measurements use Python's standard library, Linux `/proc`, and packages already installed in the regression image (`websockets`, `SQLAlchemy`). Extra OS tools such as `strace` and `py-spy` are not required and not installed by this tool.
