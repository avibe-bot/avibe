# Device run credential foundation (#4510 P1-A, §4.3)

This slice issues credentials and binds their input provenance. It does not
change any device command, remote link or existing invocation policy.

- Workbench admission is the only current producer of `here`. It resolves the
  logical registry ID from the active signed SID, binding and account, in the
  input reservation transaction. Avibe records it in the private Delivery
  admission history, not user metadata or the transcript. No trusted input
  evidence means no `here`; differing inputs in an initial batch also yield no
  `here`. Steering never changes an already issued credential.
- The controller creates an opaque bearer after the Turn wins the runtime gate,
  or when a claimed shell Task starts executing. Its server-side record binds
  the Session (if any), Run, Turn, admitted invocation and `here`. Neither the
  CLI's legacy environment nor a client-provided identifier creates this record.
- Each execution gets a fresh bearer. Terminal gate release and command
  completion revoke it; service restart loses the registry. Chain identity
  outlives an execution for a bounded quiet period or a controller-armed
  continuation. A continuation gets a new bearer; a fresh Task/sub-Agent
  dispatch never becomes a continuation by naming a Session or parent.
  The registry provides the arm/resume contract, verified with a fixture; no
  shipped callback can arm it until a device operation consumes verified run
  authority. Existing callbacks remain independent.
- `AVIBE_DEVICE_RUN_TOKEN` is an optional process-local transport, not a public
  flag, discovery file or durable caller snapshot. Keep it out of logs, prompts,
  callback payloads and generic caller-context copying. Existing non-device
  flows retain their environment contract. This is a provenance and lifetime
  boundary, not protection against same-OS-user theft of a live bearer.

No SQLite schema migration; existing Delivery history readers ignore the
optional fact and the compatibility epoch stays unchanged. Before the next
slice may enforce credentials, prove delivery on both cold and reused backend
runtimes, the in-process tools, shell/Agent Tasks and Harness child Agents.

## Evidence and cutover gates

| Route | Readback in this slice |
| --- | --- |
| Workbench input | HTTP admission with authenticated identity fixtures → durable Delivery → native input consumer and controller credential. Registry `here` is separate from display hints. |
| Vibey | Real local tool job observes only its current credential, verified by digest; job metadata excludes the bearer. No provider call. |
| Shell Task | Real claimed Task and supervisor subprocess, with an inherited stale value replaced. The credential is inactive on return. |
| Agent Task / Harness child Agent | Dispatch-gate tests with separate Harness Run identities and real Vibey job readback; scheduler-to-closed-loop evidence is still needed for these rows. |
| Claude | Not delivered: session-stable SDK startup environment. |
| Codex | Not delivered: the existing Bash environment script is rewritten at the Session path and is not a per-Turn secret transport. |
| OpenCode | Not delivered: the plugin's current environment handoff is a file-backed, native-Session binding. |

No device CLI cutover until the missing routes have fresh, isolated runtime
readback. Missing evidence is not permission to fall back to legacy environment
authority for device operations.
