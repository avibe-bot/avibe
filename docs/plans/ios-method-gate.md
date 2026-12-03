# iOS method gate: trusted manual RC candidate and optional PR contract

This contract separates the XCTest proof from PR/master push CI and from how runners are allocated. A build means two test products exist; it does not mean an iPhone ran a test.

## Scope split: PR/master CI vs trusted `ios-gate`

- **PR, `merge_group`, and `master` push CI (`.github/workflows/lint.yml`)**: runs **no** iOS simulator jobs, no advisory iOS calls, and no skipped/no-op iOS placeholder jobs. GitHub ruleset `master-protection` (`26704151`) keeps `fast-gate` and `sensitive-proof` (integration `15368`) and all non-iOS checks (Linux floor, mobile UI bundle build, desktop, Windows, install/upgrade, browser, `manifest-consistency`/`actionlint`).
- **Trusted iOS workflow (`.github/workflows/ios-gate.yml`, `name: ios-gate`)**: runs **only** via `workflow_dispatch` from `refs/heads/master` with explicit `mode` and 40-hex `source_sha` (no `schedule`, no `workflow_call`, no automatic simulator runs anywhere in `.github/workflows/`):
  - `mode=rc` (`workflow_dispatch` only, `source_sha` required and verified ancestor of `master`): dispatched by the release lead for a release candidate. Runs the **checked-in RC candidate IDs** (currently **284** exact IDs under approved Slice A, plus any dormant methods restored when shipping flags turn on and any unreviewed active compiled methods) across 4 shards, fails closed on any red/skip/missing/duplicate/renamed method (zero retries), and emits the exact-attempt `ios-gate-rc-proof-<attempt>` (`candidate-proof.json`) artifact from Linux `ios-gate-verdict`.
  - `mode=optional-pr` (`workflow_dispatch` only, manually invoked by the iOS lead for a chosen 40-hex PR head `source_sha`): never required, never lets a PR self-certify as RC, uploads `ios-gate-optional-pr-proof-<attempt>`, and is **rejected** by release/TestFlight consumers even for the same SHA.
- **Non-RC iOS methods**: kept intact in `ios/ci/reviewed-tests.tsv`, `ios/ci/rc-candidate-set.tsv`, and `ios/ci/test-owners.tsv` and cross-verified against compiled catalogs during `method_gate prepare`. They are **not** auto-run on a schedule, **not** deleted, and **not** faked as passing.
- **Nightly browser regression (`.github/workflows/model-hub-ui-regression.yml`, display name `Nightly browser regression`)**: hosted Linux (`ubuntu-latest`) **only** at `37 19 * * *` UTC (`03:37` Beijing time next day), serialized into three `needs`-chained stages (`model-hub-ui` -> `pet-mini` `max-parallel: 2` -> `browser-nightly` `max-parallel: 2`) under one fixed workflow concurrency group (`nightly-browser-regression`, `cancel-in-progress: false`) so at most 2 hosted Linux runners are occupied at any moment; zero iOS jobs.

## What runs and provenance

`ios/ci/reviewed-tests.tsv` preserves the reviewed classification (625 remaining `GATING` rows after the 21 approved Slice A deletions, including the 12 restored HealthSync credential/upload and NavigationPolicy document-trust checks + `#4799` session-copy split; 1,016 `NIGHTLY` records = 1,015 live reviewed non-RC methods + 1 historical `retired` method with reviewed successor).

`ios/ci/rc-candidate-set.tsv` records the Product-approved Slice A (2026-12-03) disjoint partition of those 625 remaining `GATING` methods (206 exited RC, 26 joined RC, 21 genuinely deleted from XCTest source and manifests):

- `MAIN_PATH`: **8** methods
- `BOUNDARY_CONFIRMED`: **276** methods (zero unread `BOUNDARY_PRESUMED` rows remain)
- **RC candidate set total (current HEAD)**: **284** exact IDs (`282` `AvibeTests` + `2` `AvibeSheetFixtureTests`)
- `RETAIN_NOT_AUTOMATIC`: **341** methods (preserved in source and manifest and cross-verified against compiled targets; not auto-run, deleted, or faked as passing)
- **Deleted from source & manifests**: **21** methods (distinct from the 1 historical `retired` entry in `test-owners.tsv`)

`ios/ci/dormant-feature-rc.tsv` maps **19** dormant `RETAIN_NOT_AUTOMATIC` methods to their real Swift shipping flags, enforced on Linux by `tests/test_ios_method_gate.py::test_shipping_flags_require_dormant_rc_methods` and on candidate builds by `method_gate prepare`:

- `DeviceChannelRelease.shipsV1` (`ios/Avibe/DeviceLink.swift`): **18** methods (`11` `SystemScheduleTests` + `7` `SystemScheduleClaimsTests`). Turning `shipsV1 = true` requires all 18 methods to be promoted into `rc-candidate-set.tsv` in the same PR.
- `TurnActivityCoordinator.shipsLockScreenProgress` (`ios/Avibe/TurnActivityCoordinator.swift`): **1** method (`AvibeTests/NativePushCoordinatorTests/testLiveActivityRegistrationIsBoundToActiveAccountOriginAndGeneration`).
- Deleting any of the 19 methods while flags are `false`, or renaming/obfuscating either flag so parsing fails, fails closed.

`ios/scripts/method_gate_plan.py` cross-verifies `ios/ci/rc-candidate-set.tsv`, `ios/ci/reviewed-tests.tsv`, `ios/ci/test-owners.tsv`, `ios/ci/dormant-feature-rc.tsv`, and both compiled catalogs (`AvibeTests` and `AvibeSheetFixtureTests`) on **target/class/method**. Any renamed, missing, disabled, duplicate, unknown-bucket, or misassigned method fails planning closed. New unreviewed compiled methods run in `rc` until reviewed so nothing silently bypasses RC. Three retained App-level assembly checks stay non-RC in `test-owners.tsv`; one historical retired method (`AvibeTests/DirectPublicBackendTests/testOnlyPublicUnicastIPv4AddressesAreAllowed`) is explicitly listed in `retired` and never earns a passing receipt; four `external` methods belong to separate manual workflows (`ios-mobile-captures.yml` and `ios-direct-interop.yml`).

Both `rc` and `optional-pr` use four workers with longest-first assignment, a 0.1 s floor for rounded-zero samples, and 1 s for unmeasured methods. Estimates are **scheduling weights only**, never elapsed wall-clock measurements:

- `mode=rc` (284 current Slice A methods): 4 shards of **69 / 72 / 72 / 71** methods (scheduling weight sums `1,901 / 1,901 / 1,901 / 1,900` tenths; **0** shards require Node fixtures).

## Transport, Node fixture isolation, and verdict contract

1. **`prepare` (Linux)**: verifies `github.ref == 'refs/heads/master'`, `github.event_name == 'workflow_dispatch'`, valid `mode` (`rc` or `optional-pr`), and exact 40-hex `source_sha`, and proves `source_sha` is an ancestor of `master` for `rc`.
2. **`gate-build` (`xcode-27`)**: checks out exact `source_sha`, stages iroh, builds mobile UI with pinned Node `26.13.1`, generates licenses, builds both `Avibe` and `AvibeSheetFixture` Debug test schemes once into shared `AvibeDerivedData`, verifies copied `MobileApp` trees and linked iroh binary, enumerates both targets, and seals `gate-input/{plan.json,products.tgz}`. Only when one or more shards contain `AvibeTests/ShowShareForegroundTests/` or `AvibeSheetFixtureTests/ShowHomeScreenUITests/` does `prepare` seal a verified `gate-node-fixture/node-fixture.tgz` (pinned `v26.13.1` binary + `ui/node_modules`, bound by archive SHA-256 and `ui/package-lock.json` SHA-256 in `plan.json`).
3. **`gate-shard (0..3)` (`xcode-27`, `fail-fast: false`)**: checks out exact `source_sha`, downloads `gate-input` by immutable artifact ID, and runs `python3 -m ios.scripts.method_gate shard-node <index>`:
   - Non-consumer shards (`mode=none` — all 4 RC shards) skip Node completely.
   - Consumer shards (`mode=artifact` or `mode=setup`, if an unreviewed Show fixture test is added) verify exact pinned Node `v26.13.1`, `ui/package-lock.json` SHA-256, archive digest (when packaged), and `ui/node_modules/vite/package.json`, failing closed on missing/wrong Node version or missing package (never falling back to an arbitrary runner image Node).
   - Runs `test-without-building` once via `python3 -m ios.scripts.method_gate collect <index>` (no automatic stall retry) and uploads `ios-gate-evidence-<attempt>-<shard>` + `ios-gate-xcresult-<attempt>-<shard>`.
4. **`ios-gate-verdict` (Linux `ubuntu-latest`)**: checks out the **trusted `master` workflow revision (`workflow_sha`)**, requires scheduler `success` for `prepare`, `gate-build`, and `gate-shard`, downloads `gate-input` by artifact ID and only this attempt's `ios-gate-evidence-<attempt>-*`, recomputes assignments, verifies every target's tree, digest, and `Passed` state (zero skips/failures/expected failures/flaky/duplicates), writes `candidate-proof.json`, and uploads `ios-gate-<mode>-proof-<attempt>`.

## Shared release and TestFlight consumer

- **Shared release & TestFlight verifier (`scripts/ios_candidate_proof.py`)**: imported by both `scripts/ci_release_backstop.py` and `scripts/testflight_source_gate.py`. Post-cutover commits require **both** exact-SHA non-iOS `master-full-backstop` (`lint.yml`) **and** a passing trusted `ios-gate.yml` `mode=rc` `workflow_dispatch` run on `master` whose exact-attempt jobs (`gate-build`, `gate-shard (0..3)`, `ios-gate-verdict`) and `ios-gate-rc-proof-<attempt>` artifact bind `workflow_sha == run.head_sha`, `source_sha == candidate_sha`, `run_id`, `run_attempt`, `mode == rc`, and all assigned RC methods passed. Existing manual no-runner RC overrides (`--unverified-job` / `--unverified-from-notes`) apply only to a single unstarted non-iOS backstop job and can never substitute for the trusted iOS RC candidate proof.

## Standing rule: evidence for boundary tests

Applies to a change that touches a boundary test for sign-in, sessions, credentials, instance isolation or bridge authorization.

- **macOS and iOS tests.** A red needs a reproducible interleaving or an explanation read from that run's log. The exact head then needs one hosted green. Record the run ID and attempt, the actual final state of each affected method, and its duration, taken from that attempt's own `ios-gate-evidence-<attempt>-<shard>` / `ios-gate-xcresult-<attempt>-<shard>` artifacts. A method with no record in that attempt does not count.
- **Natural runs** keep verifying afterwards. When a second red of the same kind is found, however many days after the first, report it to Product within the same hour. Every red stays on record; a later green never replaces it.
- **Five consecutive hosted runs** apply only to cheap Linux tests whose red has no explained cause. They never apply to macOS or iOS, and no extra Mac runs are dispatched to reach a count.
- Release candidates keep priority over these runs. None of this replaces Codex review, the existing required CI or release authorization.
