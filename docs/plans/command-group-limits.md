# Contain one command group

A shell can return success while descendants still multiply. A deadline or cleanup at normal exit cannot contain both that case and a live memory runaway. The controller may itself be stalled.

## Contract

- The already isolated Linux/macOS pipe wrapper samples its own session-leading process group independently of deadlines, EOF, output rate and controller progress. Exclude the wrapper and zombies. Count simultaneous processes, not threads. Check again while background members remain; never remove a member for outliving the shell. Preserve the shell exit status.
- Stop only on evidence over the machine-wide rule: max(768, 8 per logical CPU), at most half the macOS per-user process maximum; memory 75% of physical RAM or the lower Linux cgroup v2 ceiling. Linux uses anonymous RSS and swap to trigger a second reading, then charges proportional anonymous pages and proportional swap, not file RSS. On macOS only the largest individual physical footprint counts. Adding footprints charged a 200 MiB shared allocation three times across a parent and two readers. Neither platform adds different commands together.
- Check at startup and while output drains, then every 250 ms while quiet, tightening to 20 ms on process growth, at 32 processes, or above half the memory limit. On Linux, the PID allocator hint narrows the search between full scans, never proves emptiness, and can include threads; require each PID to be its own thread-group leader. Reconfirm births after gathering candidate charges so a replacement cannot be counted alongside its predecessor.
- Confirm the live group leader's number, birth and group at the point of action. Record which reading crossed which limit before immediate group SIGKILL. No kill from a stale PGID. The tool result, restart settlement, or existing job Watch must carry the cause. Late stops need a separate notice to the same Session without exposing private command text or creating a Watch per server.
- Keep the frozen script and helpers from one version. No new service or schema. Old jobs without these records still work. No change to Windows job objects, other groups/sessions, native CLI backends or commands run by the Task/Watch supervisor. Linux resource_governance governs a shared cgroup, not a command; it relies on application imports unavailable to the isolated wrapper.

## Limits of the boundary

A process that moves out of the wrapper's group is outside its observations and group signals. Native Codex and Claude Code commands are owned by those backends, not by this pipe host. Command Tasks and command Watches run through the command runner and retain their existing cancellation and timeout behavior; only an existing Watch following a pipe job receives the new result. This is not a sandbox. Multiple small workers can exhaust a Mac without one exceeding the threshold. A large single model can exceed it even on a machine that could keep working. Pages not represented in the OS readings, very fast growth between samples, and inaccessible processes can escape detection.

## Proof

The existing deadline, recovery and background tests cannot see a group overrunning either resource without a timeout. Check the wrapper and its consumers, including ordinary shell exit, a stalled host, bounded output, private jobs, missing evidence and shared pages. Compare the old and new wrappers only in disposable, independently capped guests. Measure sampling costs and overshoot, and a normal build on 4 GiB. Verify that two concurrent healthy jobs are not charged to one another. A sample is not a kernel reservation: rapid growth can overshoot, and two groups jointly can exhaust a host. Machine-pressure arbitration is separate work.
