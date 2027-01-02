# Release Download Mirror

## Background

Every Avibe download (desktop installers and updates, the managed runtimes
including tmux, the Show Runtime, the askill and avault binaries, and wheels
used by install scripts) comes from GitHub Release assets. Update discovery uses
`api.github.com`. In mainland China, GitHub downloads are often slow or stall,
and the 60 requests/hour unauthenticated API limit per IP has already surfaced
as update-check 403s.

`dl.avibe.bot` serves the Cloudflare R2 bucket `avibe` through a custom domain,
with no egress fees. This plan makes it a byte-identical mirror of the
published releases plus a static release index. Clients try the mirror first
and fall back to GitHub.

## Principles

- GitHub Releases remain the source of truth. The mirror serves copies of
  published bytes and never authenticates them. Clients keep verifying what
  they already verify, whatever the source: updater signatures, pinned
  sha256 values, and `SHA256SUMS`.
- A mirror miss is a fallback, not an error. Retention, lag, and outages
  degrade to today's GitHub path.

## Contract

### URLs

Each mirrored repository owns one bucket root:

| Repository | Root |
| --- | --- |
| `avibe-bot/avibe` | (the bucket root) |
| `avibe-bot/askill` | `askill/` |
| `avibe-bot/avault` | `avault/` |
| `tmux/tmux-builds` | `tmux/` |
| `BurntSushi/ripgrep` | `ripgrep/` |
| `cloudflare/cloudflared` | `cloudflared/` |
| `nodejs/node` (official distribution) | `node/` |

Node is the exception to GitHub discovery. `vibe/node_runtime_manifest.json`
pins the official distribution under `https://nodejs.org/dist/<tag>/`; the
mirror constructs the six platform filenames, refuses redirects and checks
size and SHA-256 before publishing to `node/releases/<tag>/`. Only the
current pin is indexed. Earlier objects stay in place. The client verifies
both the archive and executable, on mirror and upstream alike. To refresh,
verify `SHASUMS256.txt.asc` with the Node release keyring, match all six
archives, and measure the executable digests from those verified bytes.
Keep the distribution's `LICENSE` alongside the executable.

`tmux/tmux-builds` is third-party: the ISC-licensed tmux builds the managed
tmux runtime pins. Its releases are mirrored like Avibe's own, with their
`LICENSES.tar.gz`.

`BurntSushi/ripgrep` and `cloudflare/cloudflared` are third-party too, and
only the releases that `vibe/ripgrep_runtime_manifest.json` and
`vibe/cloudflared_runtime_manifest.json` pin or once pinned are mirrored. See
`docs/plans/ripgrep-runtime.md` and `docs/plans/cloudflared-runtime.md`.

- `https://dl.avibe.bot/<root>releases/<tag>/<asset>` is byte-identical to
  `https://github.com/<repository>/releases/download/<tag>/<asset>`.
  Clients derive the mirror URL only by substituting that prefix, which keeps
  percent-encoding identical (for example `+` as `%2B`). The bucket key is
  `<root>releases/<tag>/<asset>` with the decoded asset name.
- Release objects are immutable:
  `Cache-Control: public, max-age=31536000, immutable`. Published assets are
  upload-once (release workflows replace assets only on drafts), so a tag and
  asset name never change bytes. New versioned objects use `Content-Disposition:
  attachment`; their content type comes from the mirror's extension allowlist
  (otherwise `application/octet-stream`), not the GitHub upload headers.
- `https://dl.avibe.bot/<root>index/releases.json` is the repository's release
  index: `Cache-Control: public, max-age=60`. It is not signed; Avibe's own
  releases are also in `index/releases.signed.json`, with the core wheels alone,
  signed by the program layers' key as a document of its own kind. That list is
  what an installed Avibe and the install scripts read (`scripts/release_list.py`).
- `https://dl.avibe.bot/latest/Avibe_<target>.<ext>` is a stable download
  link for people, not clients:
  - Desktop installers: a copy of `Avibe_<version>_<target>.<ext>`
    (`.dmg` and `.exe` installers) from the highest-SemVer stable `vX.Y.Z`
    release that is visible in the index and ships all three supported
    installer names.
  - Android release APK: `https://dl.avibe.bot/latest/Avibe_android.apk`
    (`Content-Type: application/vnd.android.package-archive`) and
    `https://dl.avibe.bot/latest/Avibe_android.apk.sha256`
    (`Content-Type: text/plain`), copied from
    `releases/android-v<versionName>-<versionCode>/Avibe_<versionName>-<versionCode>_android.apk`
    and `.apk.sha256` of the highest published
    `android-v<versionName>-<versionCode>` release (ordered by semantic
    `versionName` then integer `versionCode`, independent of desktop `vX.Y.Z`
    releases) that ships both exact names.
  Extra installer-like or APK-like names never get aliases. Alias bytes change
  when the selected release changes, so they carry
  `Cache-Control: public, max-age=60` and
  `Content-Disposition: attachment; filename="<versioned asset name>"`.
  Only Avibe's root has `latest/`; clients keep using versioned URLs.
- Other top-level prefixes are reserved and never touched by the release
  mirror (for example a future `thirdparty/` for install-script dependencies).
  A new mirrored repository takes a new root.
- `https://dl.avibe.bot/index/model-hub-engine.json` is the signed Model Hub
  engine channel index (`docs/plans/model-hub-engine-channel.md`). It shares
  the bucket and the 60-second cache policy but not this job: its only writer
  is the channel workflow, and the release mirror refuses to write, copy over,
  or delete that key. Unlike the release index below, clients authenticate it
  against a key shipped in Avibe, so the mirror gains no say over which engine
  is adopted. The engine releases it lists are full releases, which the mirror
  already keeps.

### Release index, schema 1

```json
{
  "schema_version": 1,
  "repository": "avibe-bot/avibe",
  "releases": [
    {
      "tag": "gh-v3.1.2rc6",
      "prerelease": true,
      "published_at": "2026-09-29T07:35:48Z",
      "commit": "<40-hex commit the tag points to>",
      "assets": [{ "name": "<asset>", "size": 123, "sha256": "<64-hex>" }],
      "update_notification": "none"
    }
  ]
}
```

- Releases are ordered newest `published_at` first; assets by name.
- Avibe's installer/update index admits only canonical `vX.Y.Z` and
  `gh-vX.Y.ZrcN` tags. When written, every listed asset already exists in the
  bucket with those bytes.
  One transition exception protects Desktop 3.2.5's latest-release selector:
  Avibe `v3.2.6` is omitted until its signed updater sets (manifest, detached
  signature and payload) exist for macOS arm64, macOS x64 and Windows x64.
  Its core objects still mirror normally, and all other tags are unchanged.
  PyPI discovery is unaffected, but index-based installation fallback cannot
  resolve `v3.2.6` until then. The old app's GitHub fallback can still see the
  partial release. Remove this one-release gate after the 3.2.6 rollout.
- `sha256` is GitHub's asset digest, re-verified against the downloaded bytes
  before upload. `commit` is the peeled tag target.
- `update_notification` is present, as `"none"`, only when the release notes
  carry the silent-update marker (`docs/release.md`), read as
  `core/update_checker.py` reads it. Consumers treat a missing field as an
  announced release. The desktop updater's automatic checks skip a silent
  release; explicit checks still offer it.
- Producer: the release mirror workflow. Consumers: the desktop updater reads
  Avibe's index; the other repositories' have none yet.
  Planned: the CLI update checker, replacing its `api.github.com` discovery
  call. Runtime downloads use pinned release URLs and need no index.
- The index is unauthenticated metadata. A hostile index can at most withhold
  releases, mark them silent, or name copies that then fail the consumer's
  existing verification.

### Retention

- Avibe keeps canonical `model-hub-engine-vX.Y.Z-N`, `git-runtime-vX.Y.Z-N`,
  `direct-transport-vX.Y.Z-N` and `android-vX.Y.Z-N` releases as objects only
  (canonical `X.Y.Z` SemVer and positive build number / Android `versionCode`).
  None of them enter the release index, desktop/CLI update notifications, or
  desktop `latest/` aliases, or consume RC retention slots. Git and direct
  transport select archive URLs by packaged manifest and verify their hashes;
  engines use the signed channel and manifest; Android releases are published
  as silent prereleases by `.github/workflows/android-release.yml` (separate
  from the `android-release` signing job and `release-mirror` R2 credentials)
  and populate only `latest/Avibe_android.apk` and
  `latest/Avibe_android.apk.sha256`. Its optional `source_sha` names the proven
  master commit to build; the tools stay at master's head. If that commit's
  workflow files differ from master's, GitHub refuses the run's own token the
  release: sign with `publish=false`, run `scripts/android_release_publish.py
  publish` from master on the signed artifact, with a login that has the
  `workflow` scope and the SHA-256 of the artifact that was tested, then start
  `release-mirror`. A matching tag is not authorization to
  install a runtime.
- Other Avibe tags are named in a warning and skipped before asset validation.
  Previously published objects under now-ignored tags (including Iroh Apple,
  whose iOS build reads pinned GitHub URLs directly) are left in place, not
  refreshed or advertised. Other repositories retain their own selection policy.
- The newest 20 prereleases by `published_at` are kept. Older prereleases leave
  the mirror and the index; their downloads fall back to GitHub.
- Drafts are never mirrored.
- tmux-builds keeps no prereleases. Its `preview` prerelease is rebuilt in
  place, changing bytes under unchanged asset names, which the reconciler must
  treat as published bytes changing.
- ripgrep and cloudflared keep every release a manifest has pinned, and nothing
  else; their roots only grow. The mirror is those releases' backup. When GitHub no longer
  publishes a currently pinned archive with the manifest's size and digest, the
  run fails before planning. A release an earlier manifest pinned stays in the
  index and the bucket after the pin moves, because released Avibe versions
  still name it.
- At the time of writing Avibe is 89 releases and about 19 GB, most of it the
  desktop bundles in recent prereleases (about 0.7 GB each). askill adds 16
  releases and about 7 GB, avault 5 releases and 0.04 GB, tmux-builds 5
  releases and 0.02 GB.

## Reconciler

`.github/workflows/release-mirror.yml` runs `scripts/release_mirror.py`, which
reconciles each mirrored repository against its own root:

1. List published releases through the GitHub API and tag commits through
   `git ls-remote`. Refuse to continue if GitHub reports no published releases.
2. Before writing anything for this repository, compare GitHub's SHA-256 for
   each selected `(tag, asset name)` with the digest in the previous R2 index.
   For an existing object not yet indexed (e.g. a stable waiting for desktop),
   use the SHA-256 metadata the mirror wrote with the verified object. Never
   replace an existing object to learn its digest. Missing or malformed release
   digests, or existing objects with no trustworthy digest, fail closed.
3. A mismatch emits `<repository>: AssetDigestMismatch: <tag>/<name> <mirrored hex> <GitHub hex>`
   and leaves this root untouched, including its index and aliases. The lead
   investigates; the hourly job never heals a changed URL. Upload missing assets
   only after verifying downloaded size and SHA-256. New names may be attached
   later; release body edits still update the index's notification policy.
4. For Avibe, copy each `latest/` desktop installer and Android APK / `.sha256`
   whose recorded sha256 differs from its source inside the bucket, after the
   source is verified or uploaded.
5. Before removing the last record of an asset, preserve its digest in
   `<root>index/retired-asset-digests.json`. Recreating a release with the same
   tag and name still has to match, even if a run pruned its old object in
   between. The record is mirror-owned, not a client release listing.
6. Write the index if its bytes changed, then delete `<root>releases/` objects
   that left the selection and `latest/` installers the latest release no
   longer ships. Objects appear before the index names them and disappear only
   after it stops naming them.

### First publication of Desktop assets

`gh-v3.2.12rc3` is the last legacy RC. Starting with `gh-v3.2.12rc4`,
`v3.2.12`, and subsequent releases, a new Desktop asset needs the target's
extended `Avibe_<version>_<target>.SHA256SUMS` and its detached `.sig`.
The mirror verifies the exact checksum bytes and trusted filename with the
committed updater public key (`desktop/updater/public-key.txt`). The signed
list must cover the producer's exact installer, updater and evidence names.
It must also hash a `SOURCE.json` whose tag, source commit, Desktop version
and target match the release. The checksums and their signature authenticate
one another via signature verification, not self-referential checksum entries.

Missing or invalid evidence withholds new Desktop names without reserving them.
Core and independently verified targets still proceed. A post-cutover stable
stays out of the index and `latest/` until its complete Desktop set is present;
if incomplete, the job exits nonzero after the normal writes. RCs warn without
failing the run. On legacy canonical tags only already-pinned Desktop names
remain eligible; a newly attached installer is withheld. Existing mirror pins
still enforce the original SHA-256 and fail the root on replacement. The
mirror neither authenticates non-Desktop names nor frees a name on GitHub.

### First publication of Android release APKs

Before mirroring or promoting an unpinned `android-v<versionName>-<versionCode>`
release, the mirror authenticates the downloaded APK and sidecar bytes without
holding any signing secrets (`scripts/release_mirror_android.py`):

- The `.apk.sha256` sidecar's size, GitHub digest, and downloaded bytes must
  equal the exact canonical line `<apk_sha256>  Avibe_<versionName>-<versionCode>_android.apk\n`.
- The APK must pass `aapt dump badging` as non-debuggable `bot.avibe.android`
  with exact `(versionName, versionCode)` matching the tag, pass `zipalign -c -P 16 4`,
  and pass `apksigner verify --verbose --print-certs` with a single signer,
  APK Signature Scheme v2 verified, and certificate SHA-256 matching the
  committed public production release certificate pin
  (`scripts/android_apk_verify.py`).

Unverified, forged, or incomplete new, unpinned Android release candidates are
withheld before pinning or promotion, leaving `latest/Avibe_android.apk` and
`latest/Avibe_android.apk.sha256` unchanged while normal writes for other
releases proceed and the run exits nonzero. If an already-pinned Android
release later loses a required asset or leaves GitHub, the highest-complete
selector rolls `latest/Avibe_android.apk` and `.sha256` back to the next
highest complete Android release (or removes stale Android `latest/` aliases
when none remain), consistent with desktop `latest/` semantics, while retired
asset digests remain pinned. Never replace an asset on an already-mirrored
Android release (same immutability rule as engine releases: replacing mirrored
bytes halts the Avibe mirror until the original bytes are restored, blocking
desktop updates meanwhile); always raise `versionCode` for a new tag instead.
Extra unpinned filenames on `android-v*` tags are withheld with a warning.

Roots are disjoint, so a repository that fails does not stop the others; the
run fails after all of them were tried.

Triggers: completion of the release-publishing workflows (assets are uploaded
with `GITHUB_TOKEN`, which does not emit release events; for `Android release
APK`, only successful `workflow_dispatch` runs reconcile, skipping PR build
checks), an hourly schedule as the safety net and the only trigger for the
other repositories' releases, and manual dispatch with an optional dry run. A
dry run reports the plan without writing and still fails when published bytes
changed.

Credentials are the `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, and
`R2_SECRET_ACCESS_KEY` repository secrets. They can write and delete every
object, so the workflow has no `pull_request` trigger: only code already on the
default branch receives them.

## Zone configuration

Cloudflare configuration lives outside the repository. The expected state:

- `dl.avibe.bot` is the bucket's custom domain; the `r2.dev` URL stays off.
- One Cache Rule for `http.host eq "dl.avibe.bot"`: eligible for cache, edge
  and browser TTL respect the origin. The object headers above carry the
  policy; the rule exists because default caching skips extensions such as
  `.whl`, `.tgz`, `.json`, and `.sig`.
- The zone's Browser Integrity Check answers the `Python-urllib` User-Agent
  with 403 (error 1010). Clients name their own agent; curl, PowerShell, and
  Rust clients already pass.

## Client downloads

The managed git, tmux, ripgrep, and cloudflared runtimes, the model hub
engine, Show Runtime manifest archives, and the askill and avault binaries
download through
`core.dependency_network.fetch_to_path`:

- A mirrored repository's release URL without a query tries the mirror, then
  GitHub. Any other URL (legacy Show Runtime archives, manifest overrides)
  keeps its single source.
- Sources rotate, each with the download retry budget. A non-retryable failure,
  such as a mirror 404, drops that source.
- A failed or stalled attempt (the caller's socket timeout) keeps its bytes, and
  the next attempt asks for the rest with `Range`. A `200` restarts the file; a
  `206` must start at the current length. A body shorter than its
  `Content-Length` is incomplete, not finished.
- The source that last completed a download goes first for the rest of the
  process.
- The pinned `sha256` check after download is unchanged. askill and avault are
  pinned in `vibe/api.py` (version, and the sha256 and size of each platform's
  asset from GitHub's digests), so neither fetches a manifest or asks GitHub
  for its latest release. A newer askill or avault reaches users with the
  Avibe release that moves the pin. Updates keep an askill newer than the
  pin; an explicit repair installs the pin.

`probe_url` reports a release asset reachable when any of its sources answers.

## Rollout

1. Mirror and index (this change), then a full backfill by manual dispatch.
2. Cache Rule, then real-file tests from the three mainland carriers at the
   evening peak.
3. Clients, one at a time: desktop updater (done), then runtime and Show
   Runtime downloads (done), then askill, avault, and tmux (done). Each tries the
   mirror first, then GitHub, with a connect timeout and a stall watchdog,
   resumes with `Range` when switching source, and remembers the last source
   that worked. The references are the desktop shell's
   `avibe_runtime_host::download` (Rust) and Client downloads above (Python).
4. Install-script third-party dependencies (the uv installer and
   python-build-standalone). The install scripts fetch no Avibe release
   assets; their GitHub traffic is uv and the Python it installs. The uv
   installer tries Astral's CDN (`releases.astral.sh`) before GitHub, and so
   does uv 0.10.8 and later for Python. For earlier uv the scripts pass that
   CDN as `UV_PYTHON_INSTALL_MIRROR` to the install step only, and never when
   the user already chose a Python source: a configured mirror turns off newer
   uv's GitHub fallback. Mirror either into R2 only if step 2 shows
   `releases.astral.sh` is slow from mainland carriers. PyPI and npm keep
   using their existing mainland mirrors.
