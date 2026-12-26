# A folder that stops answering

A filesystem call can wait indefinitely for a device or a permission dialog. Timing out a default-executor future neither releases its worker nor lets the process exit. With enough Turns this also stops admission, steering, Stop and recovery, which use the same workers.

## Contract

- The controller and UI have separate, process-local registries. Key by absolute spelling, never a preliminary stat. Use `read_folder` for a short filesystem operation, `read_folder_sync` only off the loop. Shared Skill and instruction roots take their own slot on the same worker. Do not hold a database transaction, process-wide lock or borrowed event-loop object across the operation.
- A worker owns its slot until the operation returns. The first missed deadline releases callers, not that slot. Cancellation is not a missed deadline. Queue time behind healthy readers is not evidence against a folder. Four silent child branches limit further starts below their parent; do not infer that the home folder, its ancestors or the Mac's mount parent are silent. Simultaneous starts in distinct roots and aliases are not a strict global thread bound.
- File tools give each `fsync` up to 30 seconds before calling the disk silent. The close of a rewritten Windows target shares that last flush's allowance. At the end of a live flush the normal three-second step and publication clocks resume. The temporary copy still cannot be published after its deadline; an existing Windows file already being rewritten must finish even if its caller stops waiting.
- A Turn queued behind writeback in the same process may use its matching saved folder inputs after three seconds. Without a match, wait for the writer rather than dropping Project rules; this also applies to native starts. Stop can abandon the prompt wait without interrupting the writer. Defer scheduled starts rather than occupying a shared start lane for the whole flush. None of these waits reports an outage.
- Timeout after a write has started is an unknown outcome. A caller owns late-result cleanup and ordering. File tools and native session launch must not infer that a timed-out operation failed or that replay is safe.
- Existing Session lookup is lexical. Vibey prepares folder content separately from durable state. A silent read reuses the last matching Session prefix's folder components, never another caller's identity. The optional snapshot provenance does not change the prefix revision. Native startup failure does not retire a healthy transport or blame the model. Workbench keeps prewrite input for explicit retry. A human input on an IM surface can be retired only after delivery of its resend notice is proven; an unproven send leaves it to the existing recovery path.

## Project routes

- Validate a proposed Project folder before the write transaction. Recheck access when committing. A late filesystem result has no database handle and cannot create, revive or change a Project.
- Run Project Skill discovery and fingerprints off the HTTP loop. The command supervisor, not the Web process, enters the Project. On command timeout signal the tree, bound the drain and probe the folder once: only a silent probe warrants a folder error. Never replay the command.
- Use the file browser's worker and publication checks for `AGENTS.md` and the optional `CLAUDE.md` link. The shared HTTP 423 contract distinguishes reads, changes not started and changes whose outcome is unknown. A refused write behind a still-pending expired writer is also uncertain.
- Avibe's own home is taken as answering. Project MCP has its own pool; a stalled operation there may still delay other MCP work.

## Verification and remaining work

The tests block real prompt reads behind an event, check independent Turns, steer and Stop, exercise old and new snapshots, and verify exit with a parked worker. The service-level check stops a private userspace mount server, observes an outstanding kernel request, drives 20 Sessions and an independent Session through an isolated local model, thaws the mount and checks shutdown after refreezing.

Native Turns discover Skill candidates and project MCP blocks on the same bounded workers. Catalog selection, prompt assembly, private rule publication and OpenCode binding writes remain outside them. The OpenCode binding computes its tool PATH before publication so an abandoned initialization cannot later publish stale state. File tools, terminal, browsing and active health notifications consume the common boundary independently. A real macOS permission dialog requires a guest with privacy enforcement enabled.
