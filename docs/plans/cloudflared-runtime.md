# Managed cloudflared Runtime

## Background

Remote access runs cloudflared as its tunnel connector. Released versions
downloaded `releases/latest` into `~/.avibe/bin/cloudflared` the first time
remote access was enabled, without verifying it, and never refreshed it, or
used a cloudflared found on PATH. An install therefore froze on whatever was
latest that day. 2026.8.0 and 2026.8.1 both carry "Do not use this version"
warnings, and installs from that window stayed on them.

## Design

- `vibe/cloudflared_runtime_manifest.json` pins one cloudflared release
  (`release_tag`) for every platform: version, URL, size, archive sha256, and
  the sha256 of the binary. Archive digests come from the GitHub asset
  `digest`. For the darwin `.tgz` assets, the release notes' checksum is the
  extracted binary's, not the archive's.
- `core.cloudflared_runtime.CloudflaredRuntimeManager` installs it through the
  shared managed-runtime core into
  `~/.avibe/runtime/cloudflared/versions/<version>/<platform>/<fingerprint>/`,
  mirror first, verified. Linux and Windows assets are the executable itself:
  a manifest archive's optional `format` is `tar.gz` (the default) or
  `binary`, which `stage_archive()` dispatches on. An unknown format fails the
  manifest instead of being treated as `tar.gz`.
- Platforms: darwin and linux on arm64 and x64, and Windows x64. Cloudflare
  ships no windows-arm64 build, so win32-arm64 installs the x64 executable,
  which Windows 11 on ARM runs under emulation. Windows 10 on ARM emulates
  only 32-bit x86, so there the connector fails to start and remote access
  reports the start error.
- The runtime never resolves `releases/latest`; the pin moves with Avibe
  releases.
- `vibe runtime prepare` installs it while remote access is enabled and no
  explicit `cloudflared_path` resolves, and
  `vibe runtime clean` reclaims superseded versions.

## Binary precedence

1. An explicit `remote_access.vibe_cloud.cloudflared_path`.
2. A verified managed pin: the packaged one, or an earlier one until the
   packaged one installs.
3. The binary recorded for the tracked connector, while it is still an
   executable file.

Nothing searches PATH, so a Homebrew cloudflared is replaced by the pinned
copy. One ensure-pinned step runs before the connector lifecycle lock on every
start and every automatic restart: unless an explicit path is set, it installs
the packaged pin when that pin is missing. The lifecycle lock never waits on a
download.

A failed download never breaks a running tunnel. That is a property of the
tracked connector, not of a location: the connector's state record holds the
binary it runs, so status, settings changes, route recovery, and restarts keep
resolving it, whether it came from the unpinned `~/.avibe/bin/cloudflared`,
Homebrew, or an explicit path since cleared. `stop()` and the cleanup of an
exited connector's records clear that record, and from then on only a pin
serves. A stopped install whose download fails therefore gets the install
error, exactly like a fresh install, and the monitor's restart backoff keeps
retrying the download for a requested connector. The unpinned
`~/.avibe/bin/cloudflared` is removed once the connector runs from another
binary.

## Managed macOS launch

`connector_policy.ENABLED` is one build-wide decision for all managed macOS
launches. With it off, restore replaces a policy-aware generation and its
spares using the ordinary launch path. It does not offer local reconnect or
run delivery comparisons. Switching back retries protection on restore;
ordinary launches never erase or earn protected history. Inspect the actual
serving slots after each change, not just the build or requested settings.
Retirement checks the identity of a policy-aware process against its original
launch, not the current UI port, policy revision or a possibly pruned pin.
Ordinary slots retain the existing command and home checks.

For a connected tunnel, `vibe remote status` summarizes the live slots. A
single verified ordinary participant means network access is not limited;
only a fully verified set of confined processes is reported as limited. An
unknown result, explicit executable or disabled build gets no such line.
The page does not display the kind of connector.

The managed connector receives its token, transport, IP family, optional source
address and Avibe process-home stamp, not the parent environment or `HOME`.
Do not rely on inherited `TUNNEL_REGION` or a per-user
`~/.cloudflared/config.yml`. An explicit executable keeps its existing launch
contract.

The network profile permits TCP to the UI port on this computer, including
its own interface addresses. That includes a different application listening
on that port here, not the same port on another computer. It permits a
loopback TCP metrics listener. Source binds can use fixed or ephemeral TCP
ports; binding is not permission to listen. UDP bind and inbound are not
port-restricted.
Outbound TCP/UDP 53 includes loopback. TCP 853 and TCP/UDP 7844 exclude
loopback, except for the UI's own TCP grant. These are port grants, not peer
checks: they include LAN services and still apply if the UI uses that number.

Before the first confirmed delivery on a macOS version, compare an ordinary
startup after a reaped launcher failure, three consecutive pre-listener exits,
two minutes of observed non-registration, or evidence of a delivery failure
on a registered line at least two minutes old. All four require an up
non-loopback, non-link-local address. This is not an Internet test: VPNs
and virtual bridges can keep addresses while offline. Before signalling the
live line or permitting an ordinary child, save the boot ID, a unique attempt
ID and the monotonic start time. Read the reservation back, even when replacing
a malformed record or a start in the future. Return only an unused reservation
if admission changes before either action.

Registration, including a positive `/ready` response, only describes the
transport. To remember success, the UI's existing public health probe must
receive a fresh response from this UI through the confined connector. Verify
the accepted connection against that process and recheck the active slot and
launch identity before recording the stock version and policy number. An
unrelated 200, a cached response or a reply through a different process is
not proof. On a registered line each attempt in a full window must return
502, 504 or 520–530 with a `CF-Ray` marker, with fast local control replies
covering the same window. Check registration at dispatch and again at the
decision. A pre-registration error cannot retire a newly registered line.
A slow UI, its own 503, setup errors and response timeouts are inconclusive.
A visitor's request on this launch's actual socket preserves the line even
if this computer cannot reach its own public address. It does not establish
that the visitor received a reply. If neither observation is possible, a
registered but inaccessible line may remain so: first restore access to
the public name from this computer. There is no per-instance policy switch.
Neither a pin nor a rule change resets the history. An unreadable success
record is not evidence of a new installation.

Check the connector's own `/config` before retiring a registered line.
Require the public hostname to point to this UI, with other services limited
to the same origin or an HTTP status. Version -1 is not a configured route.
The comparison uses the configured transport. Publish its pending status
before exec, poll for the origin every 200 ms and reject a mismatched route
immediately. Require registration within two minutes and a matching route
within five seconds of observing registration. Resolve missing observations
by polling within the original deadlines, including at the final locked check.
Never extend either deadline or carry a good sample across a failed read.
Only a delivery comparison also needs a public round trip, through that
ordinary launch. It cannot earn a protected success. These are startup
checks, not continuous monitoring.

A verdict belongs only to the macOS release, stock connector version and
policy version tested. A wrong destination, an expired check or the ordinary
process exiting counts as a failure. Stop only the verified generation and
resume confined starts. Do not compare that combination again this boot.
On success, prefer ordinary starts for that combination for 30 days. Report
`tried_unreachable` and never extend the interval on reuse. Expiry takes
effect on the next launch, not by cutting a serving connection.

A spare can serve traffic before promotion. It must start confined unless
this exact binary has a current preference and the verified active process
is already using that preference. Check again before permitting exec. The
same floor applies to rollback. A legacy or personally recovered process
cannot pass on an exception. Refusal leaves the active line serving; renewal
backs off without declaring the new connector ready.

If the preference expires or the combination changes, start confined again
unless that combination has its own preference. Switching access off, changing
the pairing, pausing the binding, losing Avibe or failing to save the result
can interrupt a comparison without a verdict. A new comparison always needs
fresh qualifying evidence and, within one boot, at least ten minutes since
the previous comparison **started**, even across combinations. Reclaim an
unfinished launch on restart; no independent supervisor remains if all of
Avibe exits. A late worker cannot change another attempt or a saved verdict.

### Local reconnect after a successful delivery

A later primary can report definite local unavailability before exec (`U`).
After the parent has reaped that child, a paired, enabled, requested and
positively stopped instance with a valid delivery history and an up interface
can offer `local_reconnect_available`. Owners and managers see the instruction
remotely too, but it is read-only there. It never authorizes an action. A
broken handshake, early exit, traffic loss, rejection, an ambiguous process,
a spare or a transport retry does not qualify. In these cases Off and On
retry protection and remote access may remain unavailable. A usable
interface does not prove Internet reachability.

The existing Off and On actions each check for the person at this computer:
a direct same-origin owner request with a confirmed local connection and peer,
or the same interactive local terminal outside Avibe. Delegated calls cannot
authorize either half. The runtime binds the interruptible sequence to the
pairing, request, boot, UI lifetime and launch inputs. Consume Off before
attempting On. That On uses the already verified failure; it does not need
a second refusal. Publish and verify the ordinary process through the same exec
barrier, rechecking the caller and admission before permission. A local program
that deliberately impersonates its own user is outside this guarantee.

Only a new public round trip through that ordinary generation can earn reuse
for the same uninterrupted request and binding. UI startup and credential
wake can overlap. Each holds its own reservation during installation; only
the matching launch can spend that receipt, even after it exits. On UI startup
try protection first, even if an ordinary generation survived. Consume the prior receipt before
trying: another definite failure can use it once. Recheck delivery on the
protected retry even at the same pin. Neither ordinary path writes protected
history. The optional local record is separate from the first-use comparison,
its cooldown and its preference. Older readers can ignore it.

### Changing the shipped pair

Before the next pin or policy change, ship the immediately preceding pair
as well. After three unsuccessful attempts with the new pair, retry **only**
a previously confirmed adjacent pair, still confined. Verify the binary
against the shipped digest; use policy text from the package, never from
local state. Do not restore a revoked binary. Allow the prior policy with
the new binary only if approved. Unknown identifiers, failed verification
or failure of the prior pair must never authorize an unprotected start.
Exercise these cases and the next-start retry before changing either pin.

## Upgrade

The binary path is part of the connector's runtime signature, so after an
upgrade the connector moves to the pinned binary once, during the reconcile at
UI start: `start()` stops the old connector and starts the pinned one. The
restart supervisor keeps the connector alive across a UI restart, so this is
one short disconnect per pin change (up to `stop_pid`'s 8 s plus
registration). Make-before-break through a candidate is not used for it: the
candidate path needs readiness waits and promotion inside start(), which holds
the connector lock throughout, for a change that happens once per release.

## Availability

Avibe cannot republish a third-party release, so the download mirror is the
backup, as for ripgrep: `scripts/release_mirror.py` mirrors only releases a
manifest pins under `cloudflared/`, fails the run when GitHub's assets diverge
from the manifest, and keeps earlier pinned releases.

## Maintenance

- A maintainer checks upstream monthly and opens a bump PR for a security
  fix, a bug on a path Avibe uses, or when the pin is six months old.
  Cloudflare supports a release for one year.
- Cloudflare stops publishing darwin-amd64 builds in 2027. From then on
  darwin-x64 stays on its last build while the other platforms move on, which
  needs per-platform release tags in the manifest schema.
- Do not add `--no-prechecks`: with DNS unavailable at start, 2026.3.0 and
  2026.10.0 both exit in about a second, and the pre-checks only add an early
  exit when DNS works but port 7844 is blocked for UDP and TCP.
