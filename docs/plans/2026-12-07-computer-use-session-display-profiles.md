# Computer Use: session display tools and tool-profile selection (#4849)

## Scope

Owner-approved batch 1 of #4849 (2026-12-04) proposed eight driver tools. This
change admits two, on macOS and Windows, with the pinned `cua-driver 0.31.0`:

| Tool | CLI | Effect |
|---|---|---|
| `set_agent_cursor_theme` | `vibe computer cursor theme` | Selects an already-installed theme for that overlay. |
| `get_session_state` | `vibe computer observe session` | Reads the caller Session's capture policy, effective scope, desktop capture authorization and escalation reason. |

Six tools stay closed:

- `set_agent_cursor_enabled`: only the person at the computer should decide
  whether the Agent cursor is visible. The switch is absent from the CLI and
  all managed pairs. The server also excludes it from discovery and dispatch.
- `set_agent_cursor_motion`, `get_agent_cursor_state`: for a named Session that
  has no render entry, the driver reads the live shared `default` slot. Tests
  found no read of another Session's overrides and no write to that slot, but
  the fallback visual state changes with the host clock, and no evidence shows
  that every reachable default-configuration path stays fixed.
- `start_recording`, `stop_recording`, `get_recording_state`: the recorder is a
  daemon-wide singleton (a new start replaces the current owner; stop and status
  ignore ownership), the caller chooses the output directory, trajectory mode
  still samples the real OS pointer, and optional video captures a display or
  the Windows virtual desktop rather than an authorized window.

The CLI is the only new entry point. The commands take the Session from the
admitted active Turn, reject `session` and reserved driver fields, use the
existing Member floor of the other `vibe computer` leaves, and are not available
to Computer Use scripts. This inherits the documented same-OS-user cooperative
trust boundary; it does not authenticate the calling process.

## Tool profiles

A Desktop shell writes a policy and a tool snapshot; the Runtime only serves a
snapshot whose digest it approves. A released Runtime approves only the pairs
that existed when it shipped, so a newer shell must keep writing one of those
pairs for it.

| Profile | macOS pair | Windows pair |
|---|---|---|
| `SessionDisplayV1` (current) | `policy-macos.yaml` + `tools-v0.31.0.json` (32) | `policy.yaml` + `tools-windows-v0.31.0.json` (31) |
| `MenuV1` | `menu/policy.yaml` + `menu/tools-v0.31.0.json` (30, `3fe24ebf…`) | n/a |
| `Legacy` | `legacy/policy.yaml` + `legacy/tools-v0.31.0.json` (29, `45e30d82…`) | `legacy/policy.yaml` + `legacy/tools-windows-v0.31.0.json` (29, `20bfe2c6…`) |

The released pairs are frozen bytes; packaging rejects any change.

Selection, after the existing capability eligibility check:

1. `computer_use_tool_profile == "session-display-v1"` → `SessionDisplayV1`.
   The Runtime bundled with the same Desktop (`Presence::Mine`, matched by the
   bundle's archive digest) always advertises it.
2. Otherwise Windows → `Legacy`. Every released Windows Runtime approves
   `20bfe2c6`; its 29 definitions are byte-identical to `73bfd205`, which differs
   only in the `patch_sha256` field.
3. Otherwise macOS reads `current` from `GET /api/version` and caches the
   answer for that Controller. The menu-approved versions below select `MenuV1`.
   Unknown versions and exhausted transient retries select `Legacy` with a
   recorded reason. The shell waits for this decision before launching the
   driver. While waiting, non-ready records name the frozen new snapshot so
   older Controllers cannot cache a provisional selection. No tool is tried
   and no path or digest is taken from the Runtime.

A packaged shell adopts only its own Runtime and Runtimes without a Desktop
identity (CLI installs); it replaces other Desktops' Runtimes. The version
table therefore only applies to separately installed Runtimes.

| Separately installed Runtime | Approves | Selected |
|---|---|---|
| PyPI 3.2.7–3.2.11, gh 3.2.10rc*, 3.2.11rc* | 29 | `Legacy` |
| gh 3.2.12rc1–rc15, v3.2.12, gh 3.2.13rc1–rc8 | 29, 30 | `MenuV1` (macOS), `Legacy` (Windows) |
| 3.2.0–3.2.6 | older digests only | `Legacy`; does not work with any current shell (unchanged) |
| Unknown or unreadable version | — | `Legacy`, new tools off |

This avoids writing `3fe24ebf`/`73bfd205` to standalone 3.2.7–3.2.11
Runtimes, which reject both digests. The version table is based on approved
snapshot bytes at each tag, not an assumption about future versions.

A running Controller reloads the approved snapshot whenever the daemon
generation or snapshot changes, so a shell switching profiles is followed in
place. A profile change or an in-place Controller replacement retires the
old daemon before publishing the replacement as ready.

## Evidence

- Python: consumer tests through the public parser, a real local socket, role
  admission and the snapshot-backed server; same-server switching across the
  shipped 29/30/32 (macOS) and 29/31 (Windows) snapshots; packaging and release
  resource checks; capability forwarding of the exact marker only.
- Rust: profile selection, version table (each published version plus
  negatives) and profile switching in the shell lifecycle tests.
- Metadata: macOS definitions from the pinned SDK inventory checked against the
  helper's `dump-docs`; Windows snapshot regenerated from an actual packaging
  `tools/list` capture at the pinned patch.
- Driver: headless runs of the pinned cursor and session handlers with two named
  Sessions. Not native GUI or packaged acceptance.

Native packaged acceptance (installed Desktop, Windows host) is separate.
