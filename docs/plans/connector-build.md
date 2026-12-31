# Avibe Connector Build and Publication

## Overview

Avibe builds and distributes a smaller connector of our own, built from the
same source (`cloudflare/cloudflared`). Build qualification, signing,
publication, mirror ingestion, and consumer pin adoption are separate steps.

## Pinned Upstream Source and Toolchain

Source pins live in `packaging/connector/source.json`:

| Field | Value |
| --- | --- |
| Upstream repository | `https://github.com/cloudflare/cloudflared.git` |
| `upstream_version` | `2026.10.3` |
| `upstream_ref` (commit) | `de6376c5af4a67cbc65258682e5a01781827643d` |
| `upstream_tree` (Git tree) | `9abfeaf1da3a8fa672dd924ee2a26ebe0b6bce2f` |
| `version` | `2026.10.3-avibe.1` |
| `go_version` | `1.27.3` |
| Release tag | `connector-runtime-v2026.10.3-1` |

The release tag is bound 1:1 to `source.json`: `version` uses
`<upstream_version>-avibe.<N>` and the release tag uses
`connector-runtime-v<upstream_version>-<N>` (`N` positive integer, no leading
zero).

Go builds run hermetically on native runners with `CGO_ENABLED=0`,
`GOTOOLCHAIN=local`, `GOFLAGS=-mod=readonly`, `GOWORK=off`, `GOENV=off`,
`-tags=avibe`, `-trimpath`, and `-buildvcs=false`.

## Clean Patch Pre/Post Blob IDs (`packaging/connector/web.patch`)

`packaging/connector/build.py` verifies `HEAD`, `HEAD^{tree}`, a clean working
tree, and all 16 pre-image and post-image Git blob IDs with
`git apply --index --whitespace=error`, then copies non-colliding overlays into
`cmd/avibe`, `connection`, and `supervisor`.

| Upstream path | Pre-patch blob ID | Post-patch blob ID |
| --- | --- | --- |
| `connection/connection.go` | `24ae9b54c4758ae49ecb3618834d79d4883d86d4` | `106a2df0ad7fc7ce4f8686959b4abd9051a962a9` |
| `connection/control.go` | `a9f4f2a200defd5396fad411622733dce2b811f4` | `5ad2838abca086dbb4804ff94519b0a1da0486b2` |
| `connection/http2.go` | `c7e14c67625bf9dd4e67ddb88268c1393b15332a` | `f66d97e0e1c121e3e7dea954dd215e83cb3e46bd` |
| `connection/observer.go` | `eab712e3ec719a91a7d0cb9cce69b3e4e15c93a2` | `767edc219f149d3e60908d8793aaea695f2cb041` |
| `connection/quic_connection.go` | `b0a0ac2158bcb50396ce5659f663902484c1e09b` | `27f9bd78d9883425c7bf34b33cf6725b49152b34` |
| `connection/quic_datagram_v2.go` | `37b829a1ebe0e2afbb9fda6712d405df52289b4c` | `9421ab8e902693797e77543f1e8802a576e97771` |
| `connection/quic_datagram_v3.go` | `8bda4f8f4f42924b808fc17d675d1dc4f0cd4c5d` | `6ad044137364f2847141921f5085e29630084de2` |
| `edgediscovery/allregions/discovery.go` | `52699229b0c6c340f5bdd6522d9c5a5728292c09` | `32af91586e81541197b3e614962a11be24b01901` |
| `edgediscovery/edgediscovery.go` | `59091bc7e94e07c1d14ddd5066be0e0785b9a71b` | `cd3bdc9737969a84d6dc37430a04627f3b79b8ae` |
| `metrics/metrics.go` | `abc6250497006dbf98a92fb0e58b8f38444b20c3` | `8f41ca56269d8a45fc91f46b6f5b98f7e6623c73` |
| `quic/datagram.go` | `5f7dde6ecb2ef7101f4165036c25fc64428da586` | `021bab048e021b23a54e5e9c1281764b61257699` |
| `quic/datagramv2.go` | `a19ed45cd2a58401554bba57e15cd60550a43f6e` | `c1068e3674077bc458c8a76f486da8d5e8b49ebb` |
| `quic/param_unix.go` | `8e376925f74863b26d1aac30e163cd2724d3762e` | `272c5571e7d1c7a0c279d8ee5c9011b260bb990f` |
| `quic/param_windows.go` | `fc12bc566fc110e64f0b1e443d5e15bd079092ec` | `483d64ca196ef11591e185086eb21a303d4fca80` |
| `supervisor/supervisor.go` | `b2c19e79f28f507e63f73ecd20e6ac4126a52279` | `1f347a5e3a354f412626959a720daca66c0eabbe` |
| `supervisor/tunnel.go` | `3aaf97fdb878214696e7dcc400847cee5c084e65` | `08d8dfb55fce9076d3ee1e81e765f7b1f443ce9b` |

## Native Controls and Build Verification

`.github/workflows/connector-build.yml` runs a secret-free, hosted-only,
five-target native matrix (`max-parallel: 2`, `contents: read`,
`persist-credentials: false`, exact PR head checkout):

| Target | Hosted runner | Published asset | Manifest `bin_path` | Signing |
| --- | --- | --- | --- | --- |
| `linux-arm64` | `ubuntu-24.04-arm` | `cloudflared-linux-arm64` | `cloudflared` | SHA-256 digest only |
| `linux-x64` | `ubuntu-24.04` | `cloudflared-linux-x64` | `cloudflared` | SHA-256 digest only |
| `darwin-arm64` | `macos-26` | `cloudflared-darwin-arm64` | `cloudflared` | Developer ID + notarization |
| `darwin-x64` | `macos-26-intel` | `cloudflared-darwin-x64` | `cloudflared` | Developer ID + notarization |
| `win32-x64` | `windows-latest` | `cloudflared-win32-x64.exe` | `cloudflared.exe` | Authenticode (`certum-sign`) |

Native controls enforced before uploading each attempt-scoped artifact
(`avibe-connector-<target>-<sha>-attempt-<attempt>`):

1. **Upstream positive reference controls (`linux-x64`, pre-patch):** verifies
   the 6 reference tests across unmodified upstream packages
   (`./cmd/cloudflared/updater`, `./management`, `./ingress`, `./quic/v3`,
   `./orchestration`) before applying `web.patch`.
2. **Resolved package allowlist:** requires `go list -tags=avibe -deps ./cmd/avibe`
   to stay within the explicit 23-package allowlist.
3. **Native unit tests, module verification, and smoke:** runs
   `go test -tags=avibe -count=1 ./cmd/avibe`, `go mod verify`, native
   `<binary> --version` (`cloudflared version <version> (Avibe)`), and native
   size/`--version` timing comparison against the stock binary (`compare.py`).
4. **Output contract (`scripts/connector_release.py check-output`):** validates
   exact artifact layout, ELF/Mach-O/PE architecture (and unsigned PE on
   Windows), `.sha256` sidecar, Apache-2.0 `connector-notices.txt` header, and
   all required `metadata.json` fields including `upstream_ref`,
   `upstream_tree`, `source_sha`, `workflow_run_id`, `workflow_run_attempt`,
   `go_version`, and `tests_passed: true`.

## Published Assets and Release Separation

`.github/workflows/connector-release.yml` is `workflow_dispatch`-only on
`master` with `publish: false` (prepare-only) as the default:

1. **`prepare` (read-only, zero secrets):** proves master ancestry of
   `source_sha`, green full master backstop, immutable tag/release absence,
   exact non-inherited attempt artifacts across all 5 targets, identical
   `connector-notices.txt` bytes, and (when `publish: true`) the exact
   confirmation string `publish <tag> <source_sha> <run_id>/<attempt>`.
2. **Isolated signing (never executes target binaries):**
   - `sign-macos` (`macos-26`): signs both macOS Mach-O binaries with Developer
     ID (`--options runtime --timestamp --identifier bot.avibe.connector`),
     submits each in a temporary `.zip` for notarization, and verifies
     `status == "Accepted"`, empty issues, and exact `CDHash` + architecture in
     `ticketContents` (raw Mach-O binaries are not stapled).
   - `sign-windows` (`windows-latest`): re-proves the exact attempt artifact
     and `upstream_ref`/`upstream_tree`, signs via `./.github/actions/certum-sign`
     (`scripts/certum_signing.py sign-binary` with payload-unchanged PE checks),
     and verifies Authenticode via `scripts/verify-certum.ps1`.
3. **Unprivileged post-sign native smoke:** separate zero-secret jobs
   (`smoke-signed-darwin-arm64`, `smoke-signed-darwin-x64`,
   `smoke-signed-win32-x64`) verify signatures and run `--version`, emitting
   `smoked_sha256`.
4. **`publish` (`connector-release` environment):** depends on `prepare`, both
   signing jobs, and all three smoke jobs with no `always()` bypass; re-proves
   the unsigned build, enforces signed == smoked == downloaded SHA-256 and
   Windows PE payload integrity, creates the immutable tag and non-latest silent
   GitHub Release (`make_latest: "false"`, `prerelease: false`), uploads all 13
   release assets, independently reads back all public download URLs without
   authentication, and verifies `releases/latest` is unchanged.

Published assets under `connector-runtime-v<upstream_version>-<N>`:
- Five raw binaries (`cloudflared-<target>[.exe]`) and five `.sha256` sidecars
- `connector-notices.txt` and `connector-notices.txt.sha256`
- `connector-release.json` (provenance and signing record)

`scripts/release_mirror.py` mirrors `connector-runtime-v*` releases as
immutable object-only assets excluded from `index/releases.json` and `latest/`.
Workflow-only publication artifacts (`public-readback.json` and
`connector_runtime_manifest.proposal.json`) are uploaded for review and never
edit checked-in manifests.

### Pre-Release Guardrails and Publication Sequence

Before the first dispatch of `.github/workflows/connector-release.yml` — even
with `publish: false` (`prepare` only) — two repository protections must be
configured first:

1. Create and protect the `connector-release` GitHub Environment (required
   reviewers and `master`-only deployment policy). Do not dispatch the workflow
   before this environment exists and is protected.
2. Add a tag ruleset preventing `connector-runtime-v*` tag updates and deletion
   so published tags remain immutable.

Publication and mirroring rules:

- **Dedicated release window:** run connector signing and publication in a
  dedicated slot, never concurrently with an Avibe application publication.
- **Two-signer approval flow:** a `publish: true` run requires manual approval
  for both signing environments (`sign-macos` and `sign-windows`) together,
  followed by all three unprivileged native smoke jobs before `publish` runs.
- **Spent tag on upload failure:** `publish` creates the immutable tag before
  uploading release assets. If an upload fails partway through, that tag
  revision is spent and cannot be reused — a new revision, a fresh five-target
  build, and fresh signing approvals are required.
- **Manual mirror and public byte check:** after publication succeeds, the
  Release Lead manually starts `.github/workflows/release-mirror.yml` and
  checks the public `dl.avibe.bot` bytes and checksums before
  `connector_runtime_manifest.proposal.json` may be pinned in a separate
  consumer PR.

## Handover and local readings

The program uses the `cloudflared` (`cloudflared.exe` on Windows) filename,
registration ID and request counters. The launch specifies one loopback
endpoint for all web traffic. A local `/origin` reading describes one name,
not the entire configuration. Until the first delivery all names are closed.
A readable removal cancels that name's existing streams as well as closing
it to new requests. The other streams retain their existing lifetimes.

If a whole update cannot be read, a previous complete list for this pairing
and tunnel can be kept for 72 hours from the **first unreadable delivery**.
It is not used merely because the program has started. A readable list ends
the interval. The recorded end survives restarts; within a process a
monotonic deadline also applies. Across a reboot, a slow wall clock can delay
the end by its error. Without a usable previous list the names stay closed.

During an exchange, a second launch of this program must be confirmed in
Avibe's active process record within 120 seconds. The PID and launch ID must
both match. This is a bound on an unconfirmed trial, not on shutdown of a
previous version. A handover can finish bookkeeping on the next start.
If only one process receives a revision (not observed in service), the other
can pick up removals from the newer complete record on a delivery or the
next `/origin` reading, including the reading at the end of the exchange.
This cannot add names or count as delivery of that revision.

## Independent Stock Pin

The packaged stock manifest `vibe/cloudflared_runtime_manifest.json` remains
pinned strictly to upstream `cloudflare/cloudflared` releases and continues to
be mirrored under `PINNED_BY_MANIFEST["cloudflare/cloudflared"]`. Avibe's
smaller connector is built, released under `connector-runtime-v*`, and proposed
as `connector_runtime_manifest.proposal.json` completely independently of the
stock program and stock manifest.

## Maintenance Cadence

Ongoing upstream tracking follows
[docs/maintenance/upstream-dependency-maintenance.md](../maintenance/upstream-dependency-maintenance.md):
weekly checks (and on-demand runs for upstream security advisories) inspect
new `cloudflare/cloudflared` releases and advisories, rebase
`packaging/connector/web.patch` onto the new immutable commit and tree with
updated pre/post blob IDs and `packaging/connector/source.json` pins, refresh
native positive-control and five-target build evidence via
`.github/workflows/connector-build.yml`, and leave signing, publication, and
consumer manifest adoption as separate owner-held steps.
