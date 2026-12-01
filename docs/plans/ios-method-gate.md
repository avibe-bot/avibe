# iOS method gate: plan and evidence contract

This change does **not** switch any workflow, check name or release rule. It separates the XCTest proof from how runners are allocated. A build means two test products exist; it does not mean an iPhone ran a test.

## What runs

`ios/ci/reviewed-tests.tsv` preserves all rows, reasons and median seconds from the reviewed classification, with the owning test target added. The 634 GATING rows match revision D (original TSV SHA-256 `6df22a68e9225002c02edbebef2e4b634e8d688675b1186855e24fbd34fa5d97`). `test_versioned_rows_match_the_reviewed_inputs` checks both source projections independent of sort order. Do not regenerate policy from source names or timing alone.

Join on **target/class/method** against both compiled catalogs. Require every reviewed live ID in its target. The historical table has 1,024 NIGHTLY rows and three DELETE proposals. The three direct-relay counts are the only App-level assembly checks: `test-owners.tsv` retains them as NIGHTLY, never optional or deletable. One old NIGHTLY name was replaced in #4458; the independently reviewed successor is required, the absent old name never earns a result. Effective policy is 634 GATING and 1,027 NIGHTLY records (1,026 live reviewed nightly methods). New enabled methods run in the gate until reviewed. Duplicate, disabled or misassigned methods fail planning. The exact external and fixture method owners live in `test-owners.tsv`; siblings do not inherit exceptions.

PRs add the fixed native contracts and the verified synthetic-merge selector's required touched methods, including opt-in methods with their actual fixture. An ambiguous shared helper can require its target: do not turn this into a permanent broad gate or turn a non-passing result into a pass. The two sidecar interop and two dedicated mobile capture methods belong to separate workflows, not to this verdict. The cold real-bundle launch in the sheet fixture **does** belong to it.

Three gate workers (four for a full nightly) use longest-first assignment, with a 0.1 s floor for rounded-zero samples and 1 s for unmeasured methods. Estimates are weights, not elapsed measurements. For the base D rows alone, the three assignments have 211/212/211 methods and 271.9/271.8/271.8 seconds of historical medians. Actual PR and nightly execution counts must come from that run, not the classification table.

## Transport contract for the workflow cutover

1. In a single build job, stage iroh, build the mobile UI, generate licenses and build both Debug test schemes once to the shared `AvibeDerivedData` tree. Keep the pinned Xcode, SDK and simulator destination. `python3 -m ios.scripts.method_gate prepare` verifies both copied `MobileApp` trees and the linked binary, identifies both test specs by their bundle, enumerates without building, and seals **one** relocatable product archive. For PRs the producer needs both merge parents, parser dependencies and the Linux classifier's `NATIVE_PATH_RECEIPT`; a missing receipt is not permission to fall back to an empty diff.
2. Transfer the sealed plan digest as a job output; upload `gate-input` immutably and pass the Actions artifact ID to **all** consumers. Give each worker the same artifact by ID and set `PLAN_SHA`, `PRODUCTS_ID` and `IOS_TEST_SCOPE` (`gate` or `nightly`). Each `collect INDEX` authenticates the plan, attempt and toolchain, extracts the checked archive to a fresh directory, runs `test-without-building` with exact method filters, and exports the original xcresulttool test tree for each target. Preserve `gate-xcresults` (including first-run logs) for diagnosis and upload `gate-evidence/INDEX` even on failure. No automatic retry may erase a first red.
3. A Linux `always()` job must require scheduler results for the build and complete matrix. Download the producer plan and **only this attempt's** worker evidence into separate `gate-evidence/INDEX` directories; never merge colliding files, use a previous attempt, or treat no files as success. `verdict` recomputes the partition and checks every target's tree, digest and **Passed** case independently. A failed driver, missing proof, duplicate method, skip or failed repetition cannot be papered over. Rerun the complete workflow, not only failed jobs. Expected failures in opt-in or nightly suites remain distinguishable from passes; do not relax acceptance to make a rehearsal green.

## Remaining gates

- The Linux job must have a new unambiguous check name (`ios-shell / gate-verdict`), not `ios-shell / simulator`. Neither producer success nor a verdict-only receipt failure is a legacy simulator result. Release owners must verify consumers on the exact trusted workflow revision, without falling back to the historical topology.
- Wire PR/master only after the release window and review. Verify genuine fixture, toolchain, synthetic-merge inputs, per-method results, and wall/queue times on authorized hosted runs. The offline toy exercises the transport and rejection paths; it is not simulator validation.
- Nightly scheduling is separate. Before enabling it, demonstrate that a busy dispatch yields on Linux without allocating a Mac and an idle one completes all four shards. Recheck before allocating each Mac stage; a _trusted_ Linux watcher can preempt only its own nightly for a candidate. Unknown state is not idle; yielded/cancelled is not passed. Do not share a concurrency group that could displace a pending release or PR.

## Standing rule: five consecutive hosted passes for boundary tests

Any change that touches a boundary test for sign-in, sessions, credentials, instance isolation or bridge authorization needs **five consecutive, independent hosted runs on the same candidate commit** before merge.

- Record, for each run: run ID and attempt, the actual terminal state of every affected method, and its duration. Take them from the current workflow's own records for that attempt: the `ios-shell-xcresult` bundle and test log, and `ios-pr-result-<attempt>-<shard>` where the split workers ran. `gate-evidence` and `gate-xcresults` belong to the planned gate above, which is not wired in; do not cite them until it is. A method with no record in that attempt does not count. No separate harness is added.
- A skipped, cancelled, missing, failed or orphan-rerun-turned-green result is not a pass. A rerun of failed jobs only does not count; rerun the complete workflow.
- A new commit restarts the count. The first red on a commit stays on record and is never replaced by a later green.
- Runs are strictly serial and low-footprint. The release candidate has priority. Runs beyond the PR's ordinary hosted checks wait until the release lead confirms the candidate has yielded the Mac runners, or for an idle window. Never start a batch of Mac jobs unprompted, and never hide a failure behind a whole-suite rerun.
- This does not replace Codex review, the existing required CI or release authorization.
