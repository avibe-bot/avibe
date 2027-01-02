# Avibe Release Workflow

This document contains the release-specific details that are too operational
for `AGENTS.md`. The workflows are the source of truth for the final commands.

## Select the release commit

`master` never closes. Once a PR is green on its exact head, Codex-clean,
reviewed, and has its required approvals, the author merges it at once rather
than holding it for a release. Work that is not ready for users—or depends on a
server change that is not live yet—merges behind an off-by-default switch.

An RC (`gh-vX.Y.ZrcN`) takes the newest `master` commit whose own full backstop
passed: it follows no PR list and waits for no PR. Cut one roughly every three
hours while new commits are eligible, or immediately on the owner's request. A
stable release (`vX.Y.Z`) uses the exact commit of the RC the owner accepts;
stable-only evidence decides when stable ships, never what an RC includes.

Fetch `origin/master` and pin the candidate's exact SHA for all release-only
validation and tag creation; do not switch it silently while checks run.

`release_ai.yml`, `publish.yml`, `desktop-release.yml`, and
`direct-transport-release.yml` (`scripts/direct_transport_release.py`) each
require the release gate, `scripts/ci_release_backstop.py`, before any build,
signing, or publication path (and `ios-testflight.yml` runs the matching check
via `scripts/testflight_source_gate.py`). It resolves the tag or exact source
SHA and requires proof about that exact SHA. The proof depends on the tag.

### Stable and every other tag: the full master backstop and trusted iOS RC candidate proof

Require **both**:

1. A successful **full master backstop at the exact candidate SHA** (`lint.yml`
   on `master`, `push` or `workflow_dispatch`, `master-full-backstop` green).
   `lint.yml` runs the non-iOS full pass after master pushes, including desktop,
   browser, installer, web-fetch, and Windows checks. A running pass finishes;
   only the newest pending master pass waits. See
   [CI scope and routing](plans/ci-affected-routing.md).
2. A passing **trusted iOS RC candidate proof** from `.github/workflows/ios-gate.yml`
   (`name: ios-gate`, `run-name: ios-gate rc <proof_sha>`, `workflow_dispatch`
   only) on `refs/heads/master`, verified by the shared checker
   (`scripts/ios_candidate_proof.py`, imported by both
   `scripts/ci_release_backstop.py`—which is also invoked by
   `scripts/direct_transport_release.py`—and `scripts/testflight_source_gate.py`).
   **Exact-SHA proof (`proof_sha == source_sha`) remains the library and CLI
   default (`allow_ancestor=False`).** Only the trusted wheel/Desktop release
   workflows `release_ai.yml` (including dry runs), `publish.yml` and
   `desktop-release.yml` explicitly pass `--allow-ancestor` for RC and stable
   candidates. A stable tag on the same RC commit can reuse that proof if it
   still qualifies. Never derive the switch from the environment, PR content,
   release notes or dispatch inputs. TestFlight and direct-transport remain
   strictly exact-SHA only.

   Each publisher runs the backstop again from the pinned workflow revision
   for **both** proof modes. It resolves the tag again, requires the same
   source SHA as preflight and verifies current evidence before GitHub draft,
   notes and asset writes, RC and official release finalization, each PyPI
   upload, Desktop attachment and stable announcement. An earlier green
   result cannot cover a moved tag, expired ancestor proof or new blocking
   run. Record the proof actually used at publication.

   With that opt-in, any exact RC run found for `source_sha` requires exact
   verification; a missing or invalid proof cannot fall back. **Exact-mode
   limit:** the verifier can still accept an existing green exact proof alongside
   a new in-flight run on the same SHA. It does not re-read the selected exact
   run after downloading evidence, so a rerun starting during that check may
   also go unnoticed. Neither case authorizes ancestor fallback.

   When there is no exact run, the checker selects the nearest strict ancestor
   on `master` with a green run
   created and completed within 7 days (smallest `ahead_by`, then highest run
   ID). It never skips past a failed check on that ancestor. Reuse requires
   schema v2, at most 50 commits and fewer than 300 files, zero audited Scheme
   A1 input changes (checking both `filename` and `previous_filename` without
   regard to case), and no non-green or unfinished RC run in `(proof_sha, source_sha]`.
   On `proof_sha` itself, unfinished runs and newer failures also block reuse;
   earlier completed failures stay in the receipt. The checker requires identical
   `.github/workflows/ios-gate.yml` (`source_sha` vs `workflow_sha`) and
   `ios/ci/dormant-feature-rc.tsv` (`source_sha` vs `proof_sha`) blobs, a matching
   `rc_set_sha256` at `source_sha`, the pinned Xcode/SDK toolchain on all four
   shards, and completion within 7 days for `gate-build`, all four producing
   shards and `ios-gate-verdict`.

   `head_sha` identifies the workflow checkout, not necessarily the candidate.
   The checker searches all ages and statuses for the source head and, before
   reuse, every head through the proof commit, including both endpoints. It
   also checks the latest 200 master runs by evaluated title. For reuse it
   additionally checks all master runs created since UTC midnight 31 days ago,
   covering the 30-day GitHub Actions rerun window plus a one-day buffer. A
   truncated window or head search fails closed. Older, no longer rerunnable
   dispatches on other heads can fall outside these searches; require an exact
   proof if such a run is in question. After downloading the evidence for
   ancestor reuse, the checker repeats the recent sample, cross-head window
   and inclusive per-head searches. A malformed page, unclassifiable row or
   changed RC history in the range blocks reuse. It then re-reads the selected
   ancestor run to confirm the same attempt is still green.
   The proof verifies server-side workflow path `.github/workflows/ios-gate.yml`,
   `workflow_dispatch` event, exact server-side
   `run.display_title == "ios-gate rc <proof_sha>"` (no fallback to `run.name`,
   automatically rejecting non-publishable `ios-gate drill <sha>` runs
   across all attempts; `prepare` rejects uppercase or whitespace-padded
   `source_sha` before Mac runner allocation),
   independent protected-`master` ancestry for **both** `workflow_sha`
   (`run.head_sha`) and `proof_sha`/`source_sha`, exact `run_id` + `run_attempt`, server-side
   multi-attempt resolution of `gate-build`, all four `gate-shard (0..3)` jobs
   (reusing attempt-1 `gate-build` products and GitHub-cloned green shards across
   failed-jobs reruns while failing closed if any shard re-ran and concluded
   non-success or lacks fresh evidence), and `ios-gate-verdict`, independently
   re-verifying all four `ios-gate-evidence-<producing_attempt>-<shard>` zips
   (including any immediate in-shard 1x isolated retry per failed method and
   preserving prior-attempt failure history; historical schema-v1 `#4817` proofs
   remain strictly checked under exact-attempt v1 rules and are never accepted
   in ancestor mode), and
   independently recomputing `rc_set_sha256` from GitHub's
   `ios/ci/rc-candidate-set.tsv` at exact `source_sha` (314 exact IDs, including
   the 18 `shipsV1` dormant methods now in the set, plus any dormant methods restored when
   `DeviceChannelRelease.shipsV1` or `TurnActivityCoordinator.shipsLockScreenProgress`
   turns on, all ending `Passed` with zero skips, duplicates, or missing
   methods). On RC tags (`gh-vX.Y.ZrcN`) and TestFlight builds, any candidate
   that used an in-shard retry or cross-attempt shard rerun loudly prints each
   retried method, its real `xcresult` first-failure reason, mixed-attempt shard
   provenance, and any consecutive-RC recurrence flag (read the 90-day
   distinct-SHA ledger via
   `python3 scripts/ios_rc_stall_ledger.py --repo avibe-bot/avibe`; a method
   retried in 2 consecutive distinct RC candidates escalates to the iOS lead to
   fix or explicitly bound with verification before the 3rd candidate ships, and
   missing/expired prior proofs are explicitly marked unknown rather than no
   recurrence). Stable
   releases (`vX.Y.Z`) are cut from a commit whose RC passed, emit no separate
   retry notice, and add no separate stable retry. Both release and
   TestFlight proof lines print `rc_set_sha256=<digest>` and surface any
   earlier non-green RC runs on record for the tested `proof_sha` (earlier red
   runs are never erased by a later green). `scripts/ci_release_backstop.py`
   prints and exports `ios_gate_proof_mode` (`exact` or `ancestor`),
   `ios_gate_proof_sha`, `ios_gate_compared_files_count`, and
   `ios_gate_trigger_list_sha256` to stdout, `GITHUB_OUTPUT`, and (for ancestor
   proofs) `GITHUB_STEP_SUMMARY`; `release_ai.yml` does not automate shadow
   dispatches or release-notes edits. The **release operator** records
   `proof_mode` (`exact` or `ancestor`) and `proof_sha` in both the release
   receipt and internal release notes. Manually count the **first two real
   candidates tagged on an ancestor proof**. For each, dispatch a non-blocking
   exact-SHA `ios-gate` shadow **only after** Stage 1, PyPI (`publish.yml`)
   and Stage 2 (`desktop-release.yml`, including `announce-stable`) have all
   finished for the tag. There is no automatic counter or dispatch. Escalate
   any disagreement to Product and turn ancestor mode off until explained.
   Manual optional PR runs live in a physically separate workflow
   (`.github/workflows/ios-optional-pr.yml`) and are never queried or accepted
   as RC proof; a green non-iOS `master-full-backstop` without an `ios-gate.yml`
   RC proof never certifies a release candidate.

A green PR head, another SHA's full non-iOS backstop, or a missing/coalesced
non-iOS backstop is not proof. Select a master SHA whose non-iOS
`master-full-backstop` is green. Unless the trusted pre-tag check below proves
eligible ancestor reuse, dispatch `ios-gate.yml` from `master` with
`source_sha=<40-hex>` and wait for exact proof before cutting the tag.
Historical pre-cutover commits without `.github/workflows/ios-gate.yml`
must prove a known legacy `.github/workflows/ios-shell.yml` topology and an
actual unique `completed/success` `ios-shell / simulator` job in that exact
`lint.yml` run; commits carrying neither `ios-gate.yml` nor a valid legacy
`ios-shell.yml` fail closed.

This is the gate for every release tag, stable `v*` and GitHub-only
`gh-vX.Y.ZrcN` alike, in Stage 1, Stage 2 and `Publish to PyPI` as defined on
current `master` (older commits' Stage 1 still accepts the RC pull-request gate;
see below). An RC is cut
only from a SHA whose own full `lint` run on `master` (a push run, or a manual
full run at that exact SHA) completed green. A parent's or a later SHA's green
run does not count. If the SHA's run is red or cancelled, rerun that same run or
fix forward; if it never started (coalesced away) and `master` has moved on, a
run dispatched now would prove a different SHA, so select another candidate
whose own full run is green instead.

Ordinary pull requests no longer run the native and browser legs, so a green
pull request is not full proof and the pipeline does not accept one for an RC.
A tag-push run uses the workflow files at the tagged commit, so a tag on a
commit from before this rule would still run the older, PR-gate Stage 1. The
pre-tag check below is therefore mandatory for every tag, not a convenience
(the one RC exception below replaces it with the operator's hand check, but
only for tags on commits that carry this rule; an older commit's tag-push
Stage 1 still accepts the PR gate, so it always needs the full check):

```bash
GH_TOKEN="$(gh auth token)" python3 scripts/ci_release_backstop.py \
  --repository avibe-bot/avibe --source-sha <sha>
```

For a wheel/Desktop candidate whose release workflows support reuse, append
`--allow-ancestor` to that trusted `--source-sha` check. An exact run that
is already queued or in progress blocks reuse; do not start the rollout
shadow until the ancestor-backed publication checks have finished.

### Independent full master channel for a selected RC candidate

Ordinary `master` pushes, pull requests, merge groups, and manual `lint.yml`
dispatches without `rc_candidate_sha` continue to use their existing
concurrency groups (so routine merges still batch pending full `master` runs).

When the release lead selects the current `master` tip `<40-hex-sha>` as an RC
candidate, use the idempotent entry point instead of dispatching `lint.yml` by
hand:

```bash
GH_TOKEN="$(gh auth token)" python3 scripts/ci_rc_candidate_full.py \
  --repository avibe-bot/avibe --sha <40-hex-sha> --wait \
  --json-out _tmp/rc-candidate-<sha>.json
```

Only the trusted release controller pinned in CODEOWNERS-protected
`.github/rc-candidate-controllers.json` may enter the independent per-SHA
channel (`lint-rc-candidate-<sha>`), and only for the current `master` tip
(one candidate SHA at a time). Both the entry point and `lint.yml` bind
`rc_candidate_sha` to GitHub's server-side `refs/heads/master` ref,
`run.head_sha`, and the real git checkout, rejecting head movement or
unauthorized callers before any heavy job runs.

Before dispatching, `scripts/ci_rc_candidate_full.py` performs a read-only
check at that exact SHA:

- An existing verified green full backstop is reused (reporting confirmation
  latency separately from historical execution).
- An existing natural full run that has actually started (determined from
  exact-attempt jobs, never from `run.status` or `run_started_at` alone because
  concurrency-queued runs can report `in_progress` with zero jobs) is followed
  without dispatching a second run.
- An already-dispatched same-SHA candidate run is followed without dispatching
  a duplicate.
- An actually failed run is refused rather than re-dispatched (note: GitHub's
  pre-existing UI "Re-run failed jobs" on a red run can still produce a green
  later attempt; consumers bind to the exact producing `run_attempt` and the
  telemetry records any earlier non-green attempts).
- If a zero-job pending natural `push` run wakes up after the pre-dispatch
  query and starts while the candidate run is also running, **both runs are
  allowed to finish without cancelling each other** (an accepted cost
  trade-off—roughly one extra full pass, around 6–7 runner-hours based on
  observed samples, not a fixed cap—so `lint.yml` needs no extra write
  permissions, locks, or interference with natural `master` runs).

Both `scripts/ci_release_backstop.py` and `scripts/testflight_source_gate.py`
continue to verify the exact producing `run_id`, `run_attempt`, `head_sha`,
workflow path, event, conclusion, and unique `master-full-backstop` at that
exact SHA, together with the trusted 4-shard `ios-gate.yml` RC proof under the
rule above (exact-SHA by default in `ci_release_backstop.py`; exact-SHA only
in `testflight_source_gate.py`).

**The one RC exception (Product's plain override).** It is an accepted risk,
not evidence. When exactly one non-iOS `master-full-backstop` job never got a
runner, an RC may still ship with Product's go. This existing override covers
only a single unstarted non-iOS backstop job; it can **never** substitute for
the trusted `ios-gate` `mode=rc` candidate proof:

1. Before using it, the operator confirms by hand, on the tag SHA's own full
   run, that the named job is the only one not green and that it never started
   (queued with no runner, or cancelled before a runner took it). The script
   does not prove this; the operator attests it.
2. Dispatch `Release (AI Notes)` for the RC tag with `unverified_job` (the one
   job name), `unverified_reason` and `unverified_go` (Product's go, quoted;
   the operator attests that the quote is hers). All three are required
   together, each one plain line without backticks or angle brackets. A
   stable tag or PyPI never
   accepts them.
3. The gate still reads the backstop and prints its full report in the run
   summary (green included), but the attestation replaces its verdict. The run summary and the
   RC's notes print
   `` not verified in this RC: `<job>` — `<reason>` (go: `<quote>`) ``, every
   field in a code span so it renders literally. In the notes it is its own
   paragraph ahead of the generated text, followed by a hidden marker that
   binds the line to the tag's source.
4. Desktop Stage 2 ignores dispatch inputs for this. When the full backstop is
   not green on an RC, it honours an exception only if this exact tag's
   published notes carry that one line with Stage 1's marker for the same
   source and line digest. Prose that merely quotes the format does not count.
   The marker guards against accidental prose, not against people who can
   edit release notes: they can also dispatch Stage 1, so they are trusted as
   release operators.

Publication rechecks the proof with the same exception rules. The attestation
still replaces only the non-iOS verdict: if the named job later runs and fails,
fix it forward in the next RC.

`ci_release_backstop.py` still has an `--rc-pull-request-gate` option
(`prove_rc_pull_request`), which reports whether an RC tag's merged pull
request passed `master`'s required checks (and still requires the trusted
`ios-gate.yml` RC proof on post-cutover commits). No release workflow on
current `master` passes `--rc-pull-request-gate`; Stage 1 as defined on commits
before this rule still does, which the mandatory pre-tag check above covers.

### Before pushing the tag

Fetch `origin/master` again and keep the pinned, validated candidate SHA. An RC
moves to a newer eligible commit only by re-selecting it and repeating its gates;
a stable tag stays on the accepted RC's exact commit. Require the owner's
release authorization before pushing the tag; the stable-release E2E below and
asset-complete publication gates remain mandatory.

- **Predecessor compatibility:** A revision that the previous release's service
  cannot run on is never shipped as an ordinary additive revision; the pre-tag
  predecessor proof on the cut SHA decides this via the `OPENER_NEEDS_NOTHING`
  vs `OPENER_REQUIRES_REFUSAL` classification in
  `scripts/sqlite_predecessor_contract.py`.
- **Pre-tag release-job rehearsal:** Whenever a release-lane file
  (`.github/workflows/release_ai.yml`, a release script such as
  `scripts/sqlite_predecessor_contract.py` or `scripts/sqlite_proof_capacity.py`,
  or a lane test under `tests/` that the release job runs) changed since the
  last published tag, no tag is pushed unless a green dry run on that exact
  commit exists, because the workflow and its tests come from the tagged commit
  and a tag cannot be moved. Dispatch the dry run with:

  ```bash
  gh workflow run release_ai.yml \
    --ref <ref-at-candidate-commit> \
    -f tag=<gh-vX.Y.ZrcN> \
    -f dry_run_sha=<40-hex-sha>
  ```

  For **Windows gate wiring only**, add `-f windows_gate_dry_run=true` on a
  branch whose tip is `dry_run_sha`. This runs two read-only Windows rehearsals
  on an inert artifact (green → local copy, forced-red → skipped). Require both
  job summaries on the exact head. This is not the pre-tag build proof: it skips
  the normal release graph entirely and does not install or test a real app.
  The fixture exists only in this branch-dispatch path, never in Stage 2.

  The normal dry run refuses:
  - a `dry_run_sha` that is not a full 40-character SHA or is not the dispatch
    ref's own commit (dispatch from `master` while the candidate is its tip,
    otherwise from a temporary branch created at the candidate);
  - a `tag` that is not a `gh-v` candidate tag;
  - a tag name that already exists as a git ref or a published release;
  - a commit that is not on `master`, or lacks the exact-SHA full master
    backstop proof, or lacks a verified `ios-gate` RC proof under the unified
    rule in
    [Stable and every other tag](#stable-and-every-other-tag-the-full-master-backstop-and-trusted-ios-rc-candidate-proof)
    (exact or eligible ancestor; no unverified-job override is accepted).

  The dry run passes `--allow-ancestor` with `--source-sha` and `--unpublished-tag`.
  If exact proof is needed, finish `ios-gate` before the dry run, not beside
  it. The backstop reports `ios_gate_proof_mode`
  and `ios_gate_proof_sha` in stdout and step outputs. Record both in the
  release receipt and internal release notes. A green dry run means the notes
  provider probe and the build and verification jobs (`release-backstop`, Show
  Runtime resolution/build, and `build-assets`) pass, the `release` job shows as
  skipped, the run summary's first line is `DRY RUN: nothing published.`, and the
  `Reconcile the release mirror` job in `release-mirror.yml` that follows the
  run is skipped.

  Notes-only rehearsal: on an eligible dry-run SHA, add
  `-f notes_range=v3.2.12..master` (here `master` means that exact SHA) or
  `-f notes_range=v3.2.11..v3.2.12` to exercise the 406-commit range. Leave
  `max_commits` empty. Both ends must follow the proven commit's history.
  This uses the real notes provider and full commit subjects (no optional PR
  enrichment) and fails closed like stable. On success, expand **Generated
  release notes** below the counts in the Actions step summary to review both
  languages. A marker flags previews shortened to fit the 1 MiB summary limit.
  This skips the asset jobs and uploads only the 3-day plain-text artifact
  `dry-run-notes-rehearsal-<attempt>` (`rehearsal-notes.txt` with the counts
  and full bilingual body), which can be fetched without a browser via
  `gh run download <run-id> -n dry-run-notes-rehearsal-<attempt> -D <dir>`.
  It is **not** a build rehearsal; leave `notes_range` empty for the regular
  pre-tag build rehearsal above.

  Limits: a draft release of that name is not visible to the check; a stable
  `v*` tag has no dry run here (it is cut from a commit a candidate already
  built).

## Tags and notifications

- Tags advance the latest version number, for example `v1.0.1` to `v1.0.2`.
- Every stable `vX.Y.Z` publishes **silent**. By default (including a
  lightweight tag), Stage 2 announces it only after all three signed Desktop
  sets are attached and verified. No opt-in flag is needed. To keep it silent
  permanently, put `<!-- avibe:update-notification=none -->` in the annotated
  tag. A silent release is not offered or installed automatically.
- A GitHub-only RC (`gh-vX.Y.ZrcN`) is **silent by default**. It announces
  itself only when its annotated tag carries the explicit flag
  `<!-- avibe:update-notification=default -->` on a line by itself; the release
  Session adds it to
  every RC it cuts for testers. Without the flag (including a lightweight tag),
  the RC still builds and publishes, but its notes get the silent marker, so no
  automatic updater offers it. A silent marker in the annotation wins over the
  flag. Tags pushed on older commits follow those commits' notification rules;
  put `<!-- avibe:update-notification=none -->` in the annotation to keep one silent.
- On the Runtime, the periodic check neither notifies about nor automatically
  installs a silent release. It skips releases the mirror index marks silent
  and still finds the newest announced release below them. A release the index
  does not list yet (a stable release is indexed once its assets are mirrored)
  counts as announced only after its release notes are read without the
  marker; until then the check waits. The unattended install takes exactly
  the release the check found. An admin's own action (`vibe check-update`,
  `vibe upgrade`, a manager's check in the Web update panel or in the desktop
  app's panel for the instance, an update notification's button) still sees
  a silent release. Unprompted version reads (`GET /api/version`, which the
  Web badge and those panels poll) offer only releases the mirror index lists
  as announced, and nothing while the index cannot be read. A check's offer
  stays on screen until the next check, a newer announced offer, a channel
  change, or a version change, and Update installs exactly the version shown.
- The marker also silences the desktop app: its automatic checks (the startup
  check, the auto-update tick, and the hourly look while automatic updates are
  off, which only offers) skip a silent release, so they neither offer nor
  install it, while still finding any newer announced release. An explicit
  check, a channel switch, or a remote check still finds and offers it, and a
  remote install request that names it installs it. The shell reads the
  marker from the mirror index's `update_notification` field, or from the
  release notes when it falls back to the GitHub API. Desktop apps built
  before this rule still offer, and with automatic updates on install, a
  silent release.
- Let the workflows create the release. Never pre-create one or edit a
  published release manually.
- Keep the previous published release's tag and wheel: the predecessor proof
  downloads them (`gh-v3.2.12rc9` and its wheel must stay; in general, never
  delete a release tag or wheel that a later release proof names as a
  predecessor or middle release).
- The workflow emits both current and legacy `vibe-remote` update markers for
  installed-client compatibility.

## Completing a stable release

Before pushing a stable tag, check on its RC's exact commit without publishing:

- **Notes:** Require a green `Release (AI Notes)` [dry run](#before-pushing-the-tag)
  even if the lane did not change. The probe sends one authenticated model
  lookup (no generation), so it checks the Actions secret `OPENAI_API_KEY`
  and the model at the configured provider. Repository variables
  `RELEASE_NOTES_API_BASE_URL` and `RELEASE_NOTES_MODEL` default when unset or
  empty to `https://api.openai.com/v1` and `gpt-5.6-sol`. Leave the dispatch
  `model` blank to check the same model the tag push will use. Use only an HTTPS
  relay you trust with the bearer key and commit data; never put credentials in
  variables. A relay must support Chat Completions and enforce bearer
  authentication on its model lookup; a public lookup cannot detect a revoked
  key. Leave `max_commits` blank for the whole range; a cap that would cut the range is
  refused for stable, and marks generated RC notes partial.
- **Installer rehearsal:** Require the full RC build dry run (no `notes_range`)
  at this SHA. `release_ai.yml` → `release-backstop` compares both local Git
  blobs with the raw GitHub URLs at the verified candidate SHA as stand-ins
  for the two public URLs. Neither the rehearsal nor RC publication reads or
  moves `install-stable`.
- **Before raising `requires-python`:** The public stable installer at
  `https://avibe.bot/install.sh` must already support `--restart` from a
  previous stable release before publishing a release that raises
  `requires-python`. Verify the published script and receipt against the
  current `install-stable` pointer before raising the floor; never move
  `install-stable` for an RC.
- **PyPI:** In GitHub Settings → Environments and the two PyPI projects'
  publishing settings, verify the `pypi` (`avibe-os`) and `pypi-vibe-remote`
  (`vibe-remote`) trusted publishers match this repo, `publish.yml`, and their
  respective environments and tag access. No PyPI API-token secret is used;
  do not run a publish job to test the binding.
- **npm:** After a stable reaches PyPI, `publish.yml` dispatches
  `publish_npm.yml`, which publishes the `@avibe/cli` launcher at the latest
  official release's version, without a separate approval. The `npm` environment
  admits only `master`; never admit tags, because old ones carry a workflow that
  publishes any ref. npm's trusted publisher names this repo, `publish_npm.yml`,
  `npm` and direct `npm publish`. A failure leaves the previous launcher, which
  still installs the latest stable: run `publish_npm.yml` on `master` again.
- **Desktop signing:** Check `DESKTOP_UPDATER_STABLE=true` and
  `DESKTOP_UPDATER_PUBLIC_KEY` against `desktop/updater/public-key.txt`. In
  GitHub Settings check that `desktop-updater` has `TAURI_SIGNING_PRIVATE_KEY`,
  `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`, `APPLE_CERTIFICATE`,
  `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY`, `APPLE_TEAM_ID`,
  `APPLE_API_KEY`, `APPLE_API_ISSUER`, `APPLE_API_PRIVATE_KEY`, and
  `APPLE_PROVISIONING_PROFILE`; `windows-signing` has `CERTUM_USERNAME` and
  `CERTUM_TOTP_SEED`. Confirm environment approvals/tag access, review the RC's
  signed Desktop evidence, and check Apple certificate/profile expiry in the
  signing account. Settings confirm presence, not credential validity or the
  stable-only Intel signing path; the notes dry run does not test signing or PyPI.

**Authorized draft notes recovery only:** List all release pages. Stop unless
there is one match by tag or draft title, still a draft with the correct
`tag_name`. PATCH `/releases/<that-id>` (the asset holder if uploaded) with
`tag_name` and `body`, keeping silent and producer markers. Recheck ID, tag
and uniqueness.

A stable `v*` release is done only when every surface has it. The release
Session reports it complete only after all of these hold:

- Before the stable tag was pushed on its RC's exact commit, every Desktop gate
  passed on that RC's builds, the guest gate (the Desktop app run in a macOS
  guest) included.
- **First action after Stage 1 publishes the silent stable:** the release lead,
  using the repo-admin ruleset bypass, moves the **lightweight** `install-stable`
  tag to the verified `vX.Y.Z` commit (not an annotated tag object or the tip
  of `master`). Never move it for an RC. Read back that ref and **both** pairs
  of SHA-256 hashes, after redirects, with
  `python3 -I scripts/ci_install_pointer.py --stable <40-hex-stable-commit>`
  from current master. Record the matching results for `https://avibe.bot/install.sh`
  and `https://avibe.bot/install.ps1`. A matching hash alone does not prove a
  tag move when scripts haven't changed.
- **Stage 2:** `verify-install-pointer` polls for up to 30 minutes alongside
  Desktop signing. On timeout, verify the current stable, move the pointer if
  still stale, confirm both hashes and rerun failed Stage 2 jobs once. Escalate
  a second failure. Do not roll the pointer back for a superseded run.
  `announce-stable` requires the proof and signed Desktop readback (36 assets
  with signed checksums), checks both URLs again, then revalidates the release
  backstop before removing the two leading silent markers. Failure or
  cancellation before announcement leaves public core silent. A tag marked
  `none` or disabled stable Desktop builds keep it silent too. Fix a failed
  Stage 2 immediately; never hand-edit notes or rerun `Release (AI Notes)`
  to repair Desktop. Replaying Stage 2 does not re-announce a release.
- Core and both PyPI packages (Stage 1) and the complete signed Desktop set
  (Stage 2) have published from the same stable tag. The mirror index lists
  the release with all its assets, and the `latest/` installer links point at it.
- **The iPhone App ships in the same step.** The iOS coordinator moves the
  latest TestFlight build to the public group when the stable is published,
  with no waiting day. Only a build that Product has held back by its number is
  left out; the public group then gets the newest build that is not held. The
  stable does not wait for either.

## Workflow ownership and artifacts

The desktop packaging cache is intentionally separate from release correctness.
`desktop-package.yml` has one writer: the unsigned `master` warm-up. It builds
all three targets, caches only third-party Cargo output, and keys Rust entries
by `Cargo.lock` checksums, rustc, Apple SDK, and target. First-party crates,
version stamping, the private Runtime, final packaging, signing, notarization,
and verification are rebuilt; release jobs restore only an exact key and visibly
warn before rebuilding on a miss. The Cua Driver cache remains provenance- and
input-verified. PR desktop-shell jobs are restore-only, and maintenance keeps
one newest release entry per target, removes superseded entries and retired PR
caches, reports total usage/headroom against the 10 GB repository budget, and
retries a failed master warm-up once. The existing master warm-up remains the
cache writer for changed desktop inputs and its existing schedule; no additional
five-day warm-up was added. Instead, `desktop-cache-keepalive.yml` is the
retention mechanism and runs lookup-only on master pushes and every five days.
A missing, unreadable, or unrefreshed entry emits an explicit instruction to run
the next warm-up; it never silently dispatches one.

A TEST RC deliberately builds Apple silicon macOS and Windows only. Stable
still requires Apple silicon, Intel macOS, and Windows with the complete signed
set. The unsigned master warm-up is the early Intel signal for desktop source,
locked dependency, and release-helper changes plus its existing schedule; it
catches Intel compile/SDK/smoke/DMG failures before stable. Intel-specific
Developer ID signing, notarization, stapling, Gatekeeper, and updater-signature
failures still first appear on the stable path. The keepalive's lookup-only
behavior is an observation with warnings, not a release correctness gate.

The official workflows stage notes and release assets in one immutable tag/release.
`Release (AI Notes)` alone creates the draft, serialized per tag. It publishes
GitHub-only pre-releases. For official tags `Publish to PyPI` verifies exact-source
notes before uploading assets and again before finalizing the same release.
Each publisher dispatches `Desktop Release (Stage 2)` only
after publishing the core assets. Starting at `gh-v3.2.15rc6` for RCs and
`v3.3.0` for stable, Stage 2 pins the tag's published `avibe_os` wheel by its
GitHub asset SHA-256.
Each target verifies those bytes, package version, bundled Workbench and matching
Show Runtime manifest before installation. Publication checks every Runtime
manifest against the live wheel again. Missing or mismatched proof stops the
release; there is no local rebuild fallback. Only bootstrap/account assets are
built separately for the shell. Earlier tags replay with their original builder
and a local Workbench build. Untagged builds still build their own wheel.
Desktop takes the digest-verified Show Runtime
manifest from that same tag and checks its bytes inside the final `runtime.zip`;
a missing or different manifest fails packaging rather than falling back to an
older release. Untagged builds use the ordinary local wheel's latest stable
manifest. Replaying a tag that predates this contract still runs its original
builder with its original pin. For stable tags, `stage-macos` reconciles the
complete macOS set independently. For RCs, the signed macOS build stays a
workflow run artifact until the selected Windows finalizer
(`finalize-inner-windows` for inner-signing tags, or `windows-updater-finalize`
for legacy tags) clears the final `desktop-updater` approval and succeeds;
`stage-rc-macos` then attaches it independently of `windows-uia`. On an earlier
failure, keep the run artifact, fix the failure, and rerun failed jobs rather
than bypassing the gate. A legacy RC with the updater disabled has no finalizer
and cannot attach; current inner-signing RCs still run `finalize-inner-windows`
with the updater off. Windows requires a fresh hosted `windows-uia` job on the
signed installer, without signing credentials. Check its six named results, SHA-256
and wall minutes. `stage-desktop` independently hashes the same artifact by ID,
then reconciles the full release including the Windows updater. A skipped or
failed pass, absent proof or digest mismatch cannot publish Windows assets,
announce stable or dispatch the Stage 2 mirror.

On a blocked release check `windows-withheld`: it reads GitHub assets, the public
mirror index and the signed manifest of the newest complete Windows update for
that channel. A missing readback (including cancellation) is not proof. Investigate
any mismatch; never remove or replace immutable assets from a previous run.
The scheduled mirror may still see macOS; it has no new Windows set to ingest.

**Desktop assets per target.** `P` is `Avibe_<desktop-version>_<target>`.

| Release asset | What it covers |
| --- | --- |
| `P.dmg` (macOS) or `P.exe` (Windows) | Manual installer |
| `P.runtime-manifest.json`, `P.SOURCE.json`, `P.SIGNATURE` | Runtime metadata, source identity (`tag`, `version`, `target`, `source_sha`), and OS-signing **label**, respectively |
| `P.SHA256SUMS` | Sorted SHA-256 entries for the installer and its three metadata files. When the updater is enabled, also covers the updater payload, `desktop-update-<target>.json`, and its `.json.sig`; the Windows EXE appears only once. |
| `P.SHA256SUMS.sig` (updater enabled) | Tauri/minisign signature of the exact checksum file bytes; authenticates the filename as well |
| `desktop-update-<target>.json` and `.json.sig` (updater enabled) | Existing signed updater manifest; identifies and authenticates `P.app.tar.gz` on macOS or `P.exe` on Windows |

For updater-enabled builds Stage 2 checks the compiled-in repository variable
against `desktop/updater/public-key.txt` and verifies the checksum signature
with that pin. The signed listing is written after the updater files are final:
seven distinct files on macOS, six on Windows. Neither the checksum file nor
its detached signature is listed; those two are verified directly. Stage 2
uploads missing files only, rejects changed existing bytes,
then downloads and compares the complete set, including each `.SHA256SUMS.sig`.
Do not regenerate signatures to repair a partial upload: retry with the same
verified artifacts. The signed comment is `timestamp:<seconds><TAB>file:P.SHA256SUMS`.
The installer is bound to the release through the signed digest of `P.SOURCE.json`.

An updater-disabled RC still publishes its manual Desktop set to GitHub, with
**no** `.SHA256SUMS.sig` and no updater signing secret in the producer. An absent
signature is expected *only* for that build mode, never as a fallback when one
target of a signed release is incomplete. Such unsigned sets are GitHub-only
under signed mirror admission: not eligible for the bucket, index or `latest/`.
Historical releases are not re-signed.

Both `release_ai.yml` (including build dry runs) and `publish.yml` read
`scripts/show_runtime_source_pin.json` at the Avibe commit verified by the
release backstop, not the branch selected for dispatch. To bump Show Runtime,
update `commit` (the full `avibe-bot/vibe-show-runtime` commit SHA) and
`lock_sha256` (SHA-256 of the raw `package-lock.json` at that commit) in one
code-owner-reviewed PR. A missing pin or mismatched lock stops the release
before reuse or build; there is no branch fallback.

The two release workflows may reuse a canonical Show Runtime bundle set from a
previous successful release run when every identity field matches: trusted
producer workflow/run, resolved `package-lock.json` digest, Node/npm toolchain,
platform, external Runtime ref, exported router digest, and archive digest. A
missing or mismatched identity falls back to a native rebuild and publishes a
new canonical set. This applies only to the unsigned Show Runtime archives and
router; release-versioned wheels, private Desktop Runtimes, and signed assets are
never reused across tags.

For GitHub-only RCs, canonical discovery inspects the newest successful runs
first and stops at the newest complete set. Only same-repository `push` and
`workflow_dispatch` producers are trusted; a PR/fork run cannot supply release
bytes even if it uploads matching names and identity records. One Linux job downloads and verifies
all six platforms against the pinned native Node/npm versions; it does not run
foreign binaries. Any missing or invalid member sends all platforms through the
native build matrix. Stable `publish.yml` retains its native matrix path.

Core packaging may reuse `ui-dist-linux` only when the gate already supplied a
successful full master backstop proof for this exact source. The consumer binds
the artifact to that run/attempt's successful build job and verifies the ZIP's
GitHub SHA256 digest before extraction. No proof means no artifact-discovery
request; missing, expired or mismatched bytes use the normal local UI build.
A partial CI rerun that inherits an earlier attempt's successful UI build or
certificate also falls back: the producer job must have actually started in the
proven attempt, not merely carry its relabelled attempt number.
This optional optimization only reuses a build; the full backstop at the exact SHA remains the gate.

The final wheel/sdist are still built with the release version and activated
predecessor compatibility. All distribution assertions remain: the three fresh
full-dependency installation checks run concurrently in separate processes,
temporary homes and virtual environments, not shared installed environments.

The RC publisher starts only after `build-assets` has finished successfully; queued builds do not occupy a publishing runner or start an artifact-wait timer. It then prepares notes, verifies the producer and immutable artifact in the **same workflow run and attempt**, and rechecks the remote tag. A failed, cancelled, missing or inherited build cannot publish. Stable notes still run when the RC-only build is skipped. Only the publisher has write permissions; Stage 2 already waits for its desktop build and signing jobs by dependency.

When retrying a failed release run, always re-run the whole run, never "failed
jobs only": Show Runtime artifacts are named per run attempt, so a partial
rerun leaves the build job unable to find them (`Expected exactly one Show Runtime ref`).
An unauthenticated GitHub API 403 rate-limit error in the build job is
transient: one full re-run is sufficient.

**Stage 2 signing window:** Desktop signing and notarization can run 20–70
minutes after `release-backstop` without an intermediate proof check. A signed
or notarized artifact is not publication authorization. `stage-macos`,
`stage-rc-macos`, and `stage-desktop` each recheck before attachment; a failure
blocks that upload.
`announce-stable` checks again before lifting the silent marker. A failure there
leaves already attached assets in place but does not announce the release.

Stage 2 environment approvals (`desktop-updater`, and `windows-signing` twice)
are for the release lead's own run only. Poll the run's pending deployments
until the run completes; a gate can appear an hour after the previous one.

GitHub-only pre-releases use the `gh-vX.Y.ZrcN` format, such as
`gh-v2.2.8rc2`, so they remain distinct from PyPI-triggering `v*` tags. They
must include an installable wheel containing `ui/dist` and
`vibe/show_runtime/*.tgz`, plus the source distribution.

## Direct-transport sidecar artifacts

`direct-transport-v<VERSION>-<N>` tags are auxiliary five-platform sidecar
releases, not Avibe application updates or Apple XCFramework releases. The
[publication contract](plans/direct-transport-publication.md) owns exact-source
qualification, redistribution notices, explicit non-latest publication, public
byte readback and separate consumer-pin promotion. Only the guarded manual
workflow publishes; merging its code does not authorize dispatch or enablement.

## Python dependency artifacts

Every new release ships `dependency-constraints.txt` as a GitHub asset and the
same content as `vibe/dependency_constraints.txt` inside its wheel and sdist.
Regenerate it after updating `uv.lock` with
`python scripts/release_dependency_constraints.py`; `--check` verifies freshness.

Release builds retain exact transitive pins in distribution metadata, including
platform/Python markers, so older installers such as 3.2.5 also obey the release
graph. Source/editable development keeps its declared ranges.

The shell installer and `vibe upgrade` inspect the target wheel before installing
and pass its own constraints, not those of the running release. The shell's
stdlib resolver is generated from `vibe/release_dependencies.py`; after changing
it run `python scripts/sync_install_dependencies.py` (`--check` detects drift).
Explicit old stable artifacts through 3.2.5 remain installable without a lock.

Exported hashes are provided for verification, but uv tool installation does
**not** enforce dependency hashes from constraints. Exact versions do not remove
trust in the selected package index or pin source-build dependencies. The default
installer no longer silently retries a third-party Python index or Git HEAD.
Avibe's release mirror can provide the core wheel; it does not mirror the full
Python dependency graph. Where PyPI is unreachable, configure a trusted HTTPS
proxy or explicitly select an index whose artifacts you trust. See the change
contract in [release dependency locks](plans/release-dependency-locks.md).

## Python distribution descriptions

The existing Hatch hook generates the PyPI description from `README.md`, making
relative images and file links absolute without changing the repository README.
Both release build workflows pass their resolved tag as `AVIBE_BUILD_TAG` alongside
the package-version override. The hook checks that tag against the package version
and uses it for version-frozen image and file URLs, including `gh-v*` previews.
An exact matching local Git tag also works; other development builds use `master`.
The sdist keeps the original `README.md` and archives the resolved description in
its static project metadata, so rebuilding a wheel without Git or release
environment preserves the same description. No extra build dependency is needed.

## Activate a release on a machine

Install a release, RC or stable, only from the published GitHub Release, never
from a workflow artifact or a Draft. The wheel's Show Runtime manifest points at
that tag's release assets, and an unpublished release serves them to nobody, so
the new service fails to download its runtime and Show pages fall back. Before
installing, require that the release reports `isDraft=false` and that a runtime
archive downloads without authentication, for example
`curl -fsSL -o /dev/null https://github.com/avibe-bot/avibe/releases/download/<tag>/vibe-show-runtime-node-darwin-arm64.tgz`.
An authenticated `gh release download` is not proof: it also reads Drafts.

Install through the tagged `install.sh` with `AVIBE_INSTALL_PACKAGE_SPEC` set to
the published wheel, and do not skip its Show Runtime preparation. After the
restart, open an existing Show page and require real page content: an
`X-Avibe-Show-Recovery` header means the fallback answered, even with HTTP 200.

```bash
curl -fsS -D - -o /dev/null "$BASE/show/$SESSION/" |
  python3 -c 'import sys; h=sys.stdin.read().lower(); assert "x-avibe-show-recovery:" not in h, h'
```

Then load that page's HTML and its scripts, not a redirect or a login page.

## Release E2E

Pull-request CI does not run the hermetic Model Hub E2E (`-m e2e_model_hub`).
`Model Hub release E2E` runs it nightly and on demand on clean runners, with
the pinned engine and the latest agent CLIs. Before tagging a stable `v*`
release, dispatch it on the release commit and require a green run at that
exact SHA; a strict `xfail` names a known, tracked gap, not a pass to ignore.

The run shares the selection out over two shard jobs, and its `model-hub-e2e`
job is the verdict. That job passes only when both shards succeeded in the
same run attempt at the release commit, against the same agent CLI versions
and the engine that commit pins; when together they ran every case of
`-m e2e_model_hub tests/e2e` exactly once; and when every case a covered
scenario row cites passed. Shards from different attempts do not join: after
a failure, re-run all jobs, not only the failed one.

## Model Hub engine channel

The engine channel lets an installed Avibe adopt a newer Model Hub engine
without an Avibe release. Its design, trust chain and client rules are in
`docs/plans/model-hub-engine-channel.md`. This section is the release side.

Engine qualification is split by delivery target:

- **Bundled-pin adoption (`vibe/model_hub_runtime/cliproxyapi_manifest.json`)**:
  run `.github/workflows/model-hub-engine-bundled-qualification.yml`
  (`Qualify Model Hub engine candidate (bundled pin)`). It runs the
  deterministic six-platform rebuild, all six native `platform-smoke` health
  checks, and—in parallel with `platform-smoke`—the loopback hosted-tool
  passthrough comparison against `master`'s packaged pin plus the native
  Responses loopback suite. Its `bundled_pin_rehearsal` result
  (`channel_eligible: false`, artifact `model-hub-engine-bundled-rehearsal`)
  is **structurally ineligible** for dynamic-channel promotion and is rejected
  at the GitHub Actions API workflow-path check by channel preflight.
- **Dynamic-channel promotion (`patches/model-hub-engine-channel.json`)**:
  run `.github/workflows/model-hub-engine-qualification.yml`
  (`Qualify Model Hub engine candidate`). It additionally runs paired
  `released-avibe-e2e` against published stable wheels, with `hosted-wire`
  running in parallel via `resolve-context`. Authoritative channel verification
  requires every mandatory job to finish with `conclusion == "success"` (never
  `skipped`), clean evidence, and zero unresolved `observations`.

Avibe 3.2.8 and 3.2.9rc6 shipped without a channel key and make no channel
requests. Builds that include `vibe/model_hub_runtime/engine_channel_roots.json`
from this change can check the index against `model-hub-channel-2026`, starting
at sequence 1. The signer proved custody by signing a separate statement, not
an index. The bundled engine does not depend on the channel.

### Publishing the current manifest

Shipping the public key alone publishes nothing. Without a manifest on `master`,
the workflow skips signing and uploading. Never put a private key or an export
of the signing store in Git.

For signer setup, use avault 0.1.11 or newer (required to generate secp256k1 keys) and run `scripts/model_hub_engine_signing_key.py` from a trusted checkout with `python3 -I`; use `--dry-run` to exercise the steps without changing GitHub (discard its public key). Run it alone: no one else writes this secret meanwhile. GitHub’s environment-secret API can create or update, not atomically create only. Use a repository admin login with classic `repo` scope or fine-grained **Environments: write**, not `admin:org`. A lost or leaked key needs a new key, a new key ID and a new Avibe release. If an index has already been published, stop before replacing the bundle: the writer cannot verify the old index with the new root, so the origin transition needs separate review first. Old installations keep trusting the old root until they upgrade; there is no overlap between roots.

After commissioning, merging **one file**, `patches/model-hub-engine-channel.json`, to
protected `master` authorizes an update. Its `payload` is a complete channel payload:
repository, channel, sequence, fixed `issued_at`, installable releases (each with its
minimum Avibe version and exact manifest bytes), and permanent withdrawals. The signed
bytes are the ASCII JSON encoding of `payload` with sorted keys and compact separators,
without a trailing newline. Changed bytes require a higher sequence, even if a previous
upload never completed. Formatting the outer file does not change the signed payload.

For a new promotion set `rehearsals[asset_release_tag]` to `{"run": <id>, "attempt": <n>}`.
The read-only preflight checks the hosted attempt and the original report, not the PR body.

A withdrawal needs a second release in the list to go back to. List that one from the start, else a bad engine can
neither be withdrawn nor unlisted before another one has been qualified. An older engine lacks what the newest Avibe's
own tests ask for, so it cannot pass a rehearsal again; name the stable Avibe that ships it instead:
`rehearsals[asset_release_tag]` is `{"shipped_in": "3.2.14"}`. The preflight reads the engine from that release's
published wheel, compares every byte, and accepts it only beside a newer release for the same Avibe versions, or as the
target of a withdrawal, with the bytes of its record on `master` and no lower minimum. Clients take the newest release
they may, so nobody moves to the older one by himself.

Every published list has its withdrawal ready as a closed PR whose branch stays (reopening runs its checks anew, and its
first line says how and who may): the next sequence, the newest engine in `revoked`, the older
one left in `releases`. Make it anew whenever the list changes. To take the engine back it is merged as it is, without a
new head; `issued_at` is only a record. An Avibe that is running reads the list every 4 to 6 minutes (3.3.0 and older: every
12 to 18), lets answers finish for at most 5 minutes, and fetches the older engine if it did not bring it along.

To stop offering an engine without taking it back, leave it out of `releases` and record it in `unlisted`, beside `payload`:
`{"<asset_release_tag>": {"min_avibe_version": "...", "manifest_sha256": "..."}}`. Who has it keeps it, nobody else fetches
it, and it can be withdrawn or listed again later. The record stays until then. Never raise the minimum of an engine that was
listed, not even when it returns: every client that knows it refuses the whole list (`release_mutated`) and learns of no
withdrawal either.

A new engine is offered only to Avibe 3.3.1 and later (`FETCHES_BESIDE`; the preflight refuses a lower minimum). Older ones
hold up every new message while they fetch one: 47 seconds at 10 Mbit/s, and about six minutes again and again where a
download stands still. Only the way back of a withdrawal may reach them.

One entry that an Avibe cannot read makes it refuse the whole list, so it would not learn of a withdrawal either. Before
the merge, and again right before the signature, the published wheel of the oldest Avibe served (`OLDEST_READER`, 3.2.12)
therefore reads the whole list with its own code. An engine whose manifest it cannot read needs another way.

There is one reviewed producer revision at a time: commit the workflow, its tools and
candidate record first; pin that revision in the later caller and its CI data checkout.
The validator computes the expected digest from the pinned Git blobs (including the
workflow), checks the attempt ran that revision, and compares candidate identity,
released-wheel context and baselines. The record from the hosted rehearsal is not
a signature on an index and cannot publish anything. The separate asset-release workflow
still requires owner approval before it publishes immutable release assets.

An entry in the merged master manifest must retain its identity or be explicitly withdrawn,
even if its upload was interrupted. On withdrawal,
remove it from `releases`, retain a permanent record in `revoked` and name a listed,
compatible rollback target. All offered packages, including that fallback, must verify
at both download sources; a withdrawn archive need not be available. The asset guard
backs up the packaged engine and current installable releases, not retired non-bundled
archives. Offline clients learn of a withdrawal when they next receive the index.

The master workflow checks installable bytes before signing. Other merges may land while it
waits for the signature: signer and writer stop only if `master` has another list, trust root
or publishing code (`RESTS_ON`) by then. The signer and writer run on separate hosted runners. Only the signer can use the channel signing key; only the
writer upload step gets mirror credentials. The writer authenticates the origin, rejects
stale or conflicting payloads, and replaces the object only if its ETag still matches
(or the object is absent). An identical payload only needs readback, never another PUT.
If origin and public bytes differ, publication is **pending**, not successful. Retry the
workflow on master; it uses the current manifest, not a past PR or Actions run.

## Managed-runtime manifests

Published managed-runtime manifests are availability contracts. Keep their
release URLs under the scheduled manifest-verified backup/recovery guard.
Publish replacement assets before changing a pinned manifest so the guard never
restores bytes from a different release. A manifest that pins a third-party
release that Avibe cannot republish (ripgrep, cloudflared) relies on the download mirror as
that guard: the mirror holds the pinned release, verified against the manifest.

## Download mirror

`Mirror releases to dl.avibe.bot` copies published release assets to
`https://dl.avibe.bot/releases/<tag>/<asset>` and writes the release index at
`https://dl.avibe.bot/index/releases.json`. It follows `Publish to PyPI` and
`Release (AI Notes)` via `workflow_run`. `Desktop Release (Stage 2)` explicitly
dispatches the mirror on `master` with `dry_run=false` after successfully
attaching its verified assets; this does not depend on a downstream event from
the token-dispatched desktop workflow. Verified assets are mirrored even if
announcement failed and the stable is still silent. If mirror dispatch fails,
Stage 2 logs a warning and does not roll back an announcement. The hourly
mirror (minute 41) reconciles missed dispatches, or
run `gh workflow run release-mirror.yml --ref master -f dry_run=false` to
reconcile sooner without rebuilding installers. Dispatch acceptance
is not mirror completion: require the mirror run to succeed and verify the
published download URLs. Either stage can reconcile the same release without
overwriting immutable bytes. It also keeps
version-less links to the newest stable desktop installers, such as
`https://dl.avibe.bot/latest/Avibe_aarch64-apple-darwin.dmg`. The contract and retention rules are in
`docs/plans/release-download-mirror.md`.

After every mirror run the same workflow signs `index/releases.signed.json`, the
list that installed Avibes update from: the releases of `releases.json` whose
core wheel the signer downloaded from the mirror and found to be the one GitHub
published. Nobody starts it, and it is signed again whenever a release, its
silence or a withdrawal changes. Before a release is published that reads a
new form of this list, read the published one with that release's own code.

- A release is listed only if its commit is on `master` and a release workflow
  attached its wheel. Once signed, its digest never changes: the run stops.
- To take a release back, once both reviewers of the release have agreed:
  `gh workflow run release-mirror.yml --ref master -f withdraw=gh-vX.Y.ZrcN`.
  Installed Avibes are then offered the newest release still listed. Nothing
  can be added or pointed at by hand. Turn the GitHub release back into a draft
  as well, so that it cannot be listed again; a stable also has to be yanked on
  PyPI.
- The signer reads the last list from its public address. If `publish-list`
  ends with `would forget a withdrawal`, that address served an older list than
  the mirror holds. Stop and ask whoever guards the signing keys; do not work
  around it.
- With each stable, raise `OLDEST_FIRST_INSTALL` in
  `vibe/release_dependencies.py` and run `scripts/sync_install_dependencies.py`.
