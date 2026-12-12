# Computer Use: session display tools and tool-profile selection (#4849)

## Scope

Owner-approved batch 1 of #4849 (2026-12-04) proposed eight driver tools. This
change admits three, on macOS and Windows, with the pinned `cua-driver 0.31.0`:

| Tool | CLI | Effect |
|---|---|---|
| `set_agent_cursor_enabled` | `vibe computer cursor enabled` | Shows or hides the caller Session's overlay cursor. No input, no real pointer. |
| `set_agent_cursor_theme` | `vibe computer cursor theme` | Selects an already-installed theme for that overlay. |
| `get_session_state` | `vibe computer observe session` | Reads the caller Session's capture policy, effective scope, desktop capture authorization and escalation reason. |

The other five stay closed:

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
| `SessionDisplayV1` (current) | `policy-macos.yaml` + `tools-v0.31.0.json` (33) | `policy.yaml` + `tools-windows-v0.31.0.json` (32) |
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
3. Otherwise macOS reads `current` from `GET /api/version` once:
   `3.2.12rc1`–`rc9` → `MenuV1`; any version below 3.2.12 → `Legacy`; anything
   else, or a failed read → `Legacy` with a recorded reason. No tool is tried
   and no path or digest is taken from the Runtime.

A packaged shell adopts only its own Runtime and Runtimes without a Desktop
identity (CLI installs); it replaces other Desktops' Runtimes. The version
table therefore only applies to separately installed Runtimes.

| Separately installed Runtime | Approves | Selected |
|---|---|---|
| PyPI 3.2.7–3.2.11, gh 3.2.10rc*, 3.2.11rc* | 29 | `Legacy` |
| gh 3.2.12rc1–rc9 wheel | 29, 30 | `MenuV1` (macOS), `Legacy` (Windows) |
| 3.2.0–3.2.6 | older digests only | `Legacy`; does not work with any current shell (unchanged) |
| Unknown or unreadable version | — | `Legacy`, new tools off |

This also fixes the released rc shells writing `3fe24ebf`/`73bfd205` to a PyPI
stable Runtime, which rejects both digests.

A running Controller reloads the approved snapshot whenever the daemon
generation or snapshot changes, so a shell switching profiles is followed in
place. A profile change stops the old daemon before the new pair is published.

## Evidence

- Python: consumer tests through the public parser, a real local socket, role
  admission and the snapshot-backed server; same-server switching across the
  shipped 29/30/33 (macOS) and 29/32 (Windows) snapshots; packaging and release
  resource checks; capability forwarding of the exact marker only.
- Rust: profile selection, version table (each published version plus
  negatives) and profile switching in the shell lifecycle tests.
- Metadata: macOS definitions from the pinned SDK inventory checked against the
  helper's `dump-docs`; Windows snapshot regenerated from an actual packaging
  `tools/list` capture at the pinned patch.
- Driver: headless runs of the pinned cursor and session handlers with two named
  Sessions. Not native GUI or packaged acceptance.

Native packaged acceptance (installed Desktop, Windows host) is separate.
