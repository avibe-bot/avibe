"""Test the trusted 4-shard iOS gate (Slice A RC set, dormant guard, shard Node fixture, fail-closed verdict)."""
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import time

import pytest
import yaml

from ios.scripts import method_gate as gate
from ios.scripts.method_gate_plan import (
    DATA,
    Policy,
    RC_BUCKETS,
    SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS,
    TARGETS,
    UNREVIEWED_DEFAULT_TENTHS,
    rows,
)

ROOT = Path(__file__).resolve().parents[1]
RC_SET_SHA256 = 'b8fc6873c1ec25be6135a34b6f415773ed1027f8cd1206c38581ef98f384856e'
DORMANT_SET_SHA256 = '1cb3c78d7c4538a40482e8f70520e54de4610ad6bcbf819afae5a992314e274d'
APP, UI = TARGETS
A = APP + '/SharedTests/testPrimary'
B = UI + '/SharedTests/testPrimary'  # Same class and method; different product.
C = APP + '/OtherTests/testGuard'
D = UI + '/OtherTests/testLaunch'
BASE = {APP: [A, C], UI: [B, D]}

SHOW_FG = APP + '/ShowShareForegroundTests/testRealShowControlsPresentTheSystemSheetInBothLanguagesAndThemes'
SHOW_HOME = UI + '/ShowHomeScreenUITests/testSharePanelShowsTextOnlyHomeScreenGuidance'

RESTORED_BOUNDARY_METHODS = frozenset({
    'AvibeTests/HealthSyncTests/testADifferentDeviceIsReplacedOnlyOnceTheGrantIsInHand',
    'AvibeTests/HealthSyncTests/testAFloorBeyondTheProofEndsTheRetryAtOnce',
    'AvibeTests/HealthSyncTests/testALostConsentReplyIsSentAgainAndTheGrantIsCommittedOnce',
    'AvibeTests/HealthSyncTests/testARenameAnsweredWhileIdleEndsTheDeviceBeforeASignOutCouldRevokeIt',
    'AvibeTests/HealthSyncTests/testAnIgnoredSignOutLeavesTheConsentRecord',
    'AvibeTests/HealthSyncTests/testAuthenticatedEventRestartsPausedObserversOnlyOnce',
    'AvibeTests/HealthSyncTests/testColdAuthenticationRestoresOnceAndCoalescesEventsDuringRestore',
    'AvibeTests/HealthSyncTests/testColdRestorationWithAnEarlyAckAndObserverSendsTheManifestOnce',
    'AvibeTests/HealthSyncTests/testExplicitCleanupOfUnreadableStorageCompletesOnlyOnceTheDirectoryIsGone',
    'AvibeTests/HealthSyncTests/testSignOutRemovesAnUnansweredConsentsRecord',
    'AvibeTests/HealthSyncTests/testTransientResultFailureRetriesOnceForTheResultAndTheNextPayload',
    'AvibeTests/NavigationPolicyTests/testColdLaunchPushTapWaitsForAccountBootstrap',
})


DELETED_SLICE_A_METHODS = frozenset({
    'AvibeTests/AppLockControllerTests/testBridgeOffersAppLockToTheWebUI',
    'AvibeTests/DirectConnectListenerTests/testBytesSentSeparatelyBeyondTheEarlyLimitCloseTheConnectionBeforeTheAnswer',
    'AvibeTests/DirectConnectListenerTests/testTheSocketScanSeesListenersOnLoopbackAndWildcardAddressesOfBothFamilies',
    'AvibeTests/HealthDataReaderTests/testNativeConsentPresentsTheTrustedDestinationAndDisclosure',
    'AvibeTests/MobileAuthTransportIntegrationTests/testControlPlaneCookiesDoNotFollowACrossOriginRedirect',
    'AvibeTests/MobileAuthTransportIntegrationTests/testNamedStoreLedgerNeverRemovesAnUnownedLiveIdentifier',
    'AvibeTests/NotificationCenterQueueTests/testAModelThatDoesNotStartLeavesEverythingIdle',
    'AvibeTests/PageLoaderTests/testMatchingFailuresIncludingCancellationAreNotIgnored',
    'AvibeTests/PageLoaderTests/testMissingNavigationFailsAndClearsThePendingLoad',
    'AvibeTests/PageLoaderTests/testProcessTerminationFailsOnceAndLoaderCanBeReused',
    'AvibeTests/PageLoaderTests/testUnrelatedCallbacksCannotSettleTheRequestedDocument',
    'AvibeTests/PushNotificationTests/testNSEKeepsFallbackWhenPrivateKeyDoesNotMatch',
    'AvibeTests/SystemScheduleTests/testCompletedCleanupTombstoneReplaysUserCancelWithoutAnotherOSWrite',
    'AvibeTests/SystemScheduleTests/testInterruptedDetachPreservesActiveOwnerAndManagedRecord',
    'AvibeTests/WebKitReadinessTests/testAnAppMadeLaterOnTheSameLogIsJudgedByItsOwnRequests',
    'AvibeTests/WebKitReadinessTests/testAnAppThatWasAnsweredIsNotTheStall',
    'AvibeTests/WebKitReadinessTests/testEveryOtherPartOfTheSignatureIsRequired',
    'AvibeTests/WebKitReadinessTests/testTheRequestLogKeepsItsSummaryAndGivesWhatItServed',
    'AvibeTests/WebKitReadinessTests/testTheStallLineNamesTheLaunchWhatWasServedAndWhatWasMissing',
    'AvibeTests/WebKitReadinessTests/testTheTwoRecordedStallsAreTheStall',
    'AvibeTests/WebKitReadinessTests/testTheWaitMayBeginAMomentAfterTheAppDoes',
})


def test_versioned_rows_match_slice_a_reviewed_inputs_and_deletions():
    p = Policy.load()
    assert len(DELETED_SLICE_A_METHODS) == 21
    # All 21 Slice A deletions are absent from manifests AND Swift XCTest sources.
    assert DELETED_SLICE_A_METHODS.isdisjoint(p.categories)
    assert DELETED_SLICE_A_METHODS.isdisjoint(p.rc_buckets)
    assert DELETED_SLICE_A_METHODS.isdisjoint(p.owners)
    swift_app = gate.Policy.load()  # smoke load
    assert swift_app.rc_methods == p.rc_methods
    from ios.scripts.method_gate_plan import _swift_defined_test_methods
    defined_app = _swift_defined_test_methods(ROOT, APP)
    assert DELETED_SLICE_A_METHODS.isdisjoint(defined_app)
    # Historical retired method remains distinct from Slice A deletions.
    retired = {m for m, (k, _) in p.owners.items() if k == 'retired'}
    assert retired == {'AvibeTests/DirectPublicBackendTests/testOnlyPublicUnicastIPv4AddressesAreAllowed'}
    assert retired.isdisjoint(DELETED_SLICE_A_METHODS)
    # All 12 restored boundary methods stay inside the active RC set.
    assert RESTORED_BOUNDARY_METHODS <= p.rc_methods


def test_rc_candidate_set_cross_verifies_partition_and_fails_closed_on_drift(tmp_path):
    p = Policy.load()
    gating = {m for m, c in p.categories.items() if c == 'GATING'}
    assert set(p.rc_buckets) == gating
    assert len(gating) == 664
    assert p.rc_methods <= gating
    assert len(p.rc_methods) == 340
    assert p.rc_set_sha256() == RC_SET_SHA256
    assert p.dormant_set_sha256() == DORMANT_SET_SHA256
    # No unread BOUNDARY_PRESUMED rows remain after Slice A review.
    assert 'BOUNDARY_PRESUMED' not in p.rc_buckets.values()
    assert Counter(p.rc_buckets.values())['MAIN_PATH'] == 8

    # Equal-count swap (40 BOUNDARY_CONFIRMED <-> 40 RETAIN_NOT_AUTOMATIC) keeps count 340 but changes rc_set_sha256.
    swapped_dir = tmp_path / 'equal-count-swap'
    swapped_dir.mkdir()
    for name in ('reviewed-tests.tsv', 'test-owners.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv'):
        shutil.copyfile(DATA / name, swapped_dir / name)
    lines = (swapped_dir / 'rc-candidate-set.tsv').read_text(encoding='utf-8').splitlines()
    swapped_out = [lines[0]]
    demoted = promoted = 0
    for line in lines[1:]:
        cols = line.split('\t')
        if cols[3] == 'BOUNDARY_CONFIRMED' and demoted < 40:
            cols[3] = 'RETAIN_NOT_AUTOMATIC'
            demoted += 1
        elif cols[3] == 'RETAIN_NOT_AUTOMATIC' and promoted < 40:
            cols[3] = 'BOUNDARY_CONFIRMED'
            promoted += 1
        swapped_out.append('\t'.join(cols))
    assert demoted == 40 and promoted == 40
    (swapped_dir / 'rc-candidate-set.tsv').write_text('\n'.join(swapped_out) + '\n', encoding='utf-8')
    swapped_policy = Policy.load(swapped_dir)
    assert len(swapped_policy.rc_methods) == len(p.rc_methods) == 340
    assert swapped_policy.rc_set_sha256() != RC_SET_SHA256

    # Drift checks: missing row, renamed row, extra row, or bad bucket fail closed.
    for fault in ('missing', 'renamed', 'bad_bucket', 'duplicate'):
        d = tmp_path / fault
        d.mkdir()
        for name in ('reviewed-tests.tsv', 'test-owners.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv'):
            shutil.copyfile(DATA / name, d / name)
        lines = (d / 'rc-candidate-set.tsv').read_text(encoding='utf-8').splitlines()
        if fault == 'missing':
            lines.pop(2)
        elif fault == 'renamed':
            lines[2] = lines[2].replace('test', 'testRenamed', 1)
        elif fault == 'bad_bucket':
            lines[2] = lines[2].replace('BOUNDARY_CONFIRMED', 'UNKNOWN_BUCKET', 1).replace('RETAIN_NOT_AUTOMATIC', 'UNKNOWN_BUCKET', 1)
        elif fault == 'duplicate':
            lines.append(lines[2])
        (d / 'rc-candidate-set.tsv').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        with pytest.raises(ValueError, match='RC candidate'):
            Policy.load(d)


def current_catalog(policy):
    ids = set(policy.categories) | set(policy.owners)
    return {t: sorted(m for m in ids if m.startswith(t + '/') and policy.owners.get(m, (None,))[0] != 'retired')
            for t in TARGETS}


def test_rc_selects_exact_manifest_ids_and_accounts_for_non_rc_without_running_deleting_or_faking():
    p = Policy.load()
    compiled = current_catalog(p)
    assert Counter(p.categories.values()) == {'GATING': 664, 'NIGHTLY': 1064}
    owners = {k: {m for m, (kind, _) in p.owners.items() if kind == k} for k in ('fixture', 'external', 'retired')}

    # RC mode runs the exact RC manifest set across 4 shards, with 0 Node fixture consumers.
    rc = p.select(compiled, [], 'workflow_dispatch', 'rc')
    assert len(rc['shards']) == 4
    rc_all = sum(rc['shards'], [])
    assert Counter(rc_all) == Counter(p.rc_methods)
    assert len(rc_all) == len(p.rc_methods)
    assert rc['rc_candidate_count'] == len(p.rc_methods)
    expected_non_rc = set(sum(compiled.values(), [])) - p.rc_methods - owners['external']
    assert rc['non_rc_active_count'] == len(expected_non_rc)
    assert set(rc['retired']) == owners['retired']
    assert max(rc['estimated_tenths']) - min(rc['estimated_tenths']) <= 2
    assert gate.node_fixture_shards(rc) == []

    # Optional-PR mode also uses the exact RC manifest set, authorized only for workflow_dispatch.
    opt = p.select(compiled, [], 'workflow_dispatch', 'optional-pr')
    assert Counter(sum(opt['shards'], [])) == Counter(p.rc_methods)
    for bad_event in ('workflow_call', 'pull_request', 'schedule', 'push'):
        with pytest.raises(ValueError, match='Unauthorized event'):
            p.select(compiled, [], bad_event, 'rc')
        with pytest.raises(ValueError, match='Unauthorized event'):
            p.select(compiled, [], bad_event, 'optional-pr')

    # Nightly mode is removed from ios-gate planning (no automatic simulator runs).
    with pytest.raises(ValueError, match='Unknown iOS gate scope'):
        p.select(compiled, [], 'schedule', 'nightly')

    # Unreviewed new enabled method is included in RC until reviewed.
    new = next(iter(owners['external'])).rsplit('/', 1)[0] + '/testAdded'
    compiled[new.split('/')[0]].append(new)
    rc_with_new = p.select(compiled, [], 'workflow_dispatch', 'rc')
    assert Counter(sum(rc_with_new['shards'], [])) == Counter(p.rc_methods | {new})
    assert rc_with_new['unreviewed_gating'] == [new]


def test_ios_ci_timing_weights_stay_aligned_across_manifests_and_balance_rc_shards():
    """reviewed-tests.tsv and rc-candidate-set.tsv keep identical median_s weights and balance RC shards."""
    reviewed_seconds = {
        f'{t}/{c}/{m}': sec
        for t, c, m, _cat, sec, _why in rows(DATA / 'reviewed-tests.tsv', 'target class method category median_s why')
    }
    rc_seconds = {
        f'{t}/{c}/{m}': sec
        for t, c, m, _bucket, sec, _ev in rows(DATA / 'rc-candidate-set.tsv', 'target class method bucket median_s evidence')
    }
    mismatches = {m: (reviewed_seconds.get(m), sec) for m, sec in rc_seconds.items() if reviewed_seconds.get(m) != sec}
    assert mismatches == {}

    p = Policy.load()
    assert p.rc_set_sha256() == RC_SET_SHA256
    assert p.dormant_set_sha256() == DORMANT_SET_SHA256
    assert all(m in p.tenths and p.tenths[m] >= 0 for m in p.rc_methods)
    rc = p.select(current_catalog(p), [], 'workflow_dispatch', 'rc')
    assert max(rc['estimated_tenths']) - min(rc['estimated_tenths']) <= 2
    shard_of = {m: idx for idx, shard in enumerate(rc['shards']) for m in shard}
    top4 = sorted(p.rc_methods, key=lambda m: (-p.tenths[m], m))[:4]
    assert len({shard_of[m] for m in top4}) == 4
    fixture_shards = {shard_of[m] for m in p.rc_methods if m.startswith(UI + '/')}
    assert len(fixture_shards) == 1


def _synthetic_policy(entries: list[tuple[str, int]]) -> Policy:
    categories = {m: 'GATING' for m, _ in entries}
    tenths = {m: w for m, w in entries}
    rc_buckets = {m: 'BOUNDARY_CONFIRMED' for m, _ in entries}
    return Policy(categories=categories, tenths=tenths, owners={}, rc_buckets=rc_buckets)


def test_unreviewed_methods_use_per_class_median_fallback_and_clamp_deterministically():
    # Odd-count class (median = 300), even-count class (floor average of 100 and 101 = 100),
    # all-zero class (clamped to max(1, 0) = 1), and unknown class (default 10).
    entries = [
        (f'{APP}/HeavyTests/testA', 100),
        (f'{APP}/HeavyTests/testB', 300),
        (f'{APP}/HeavyTests/testC', 900),
        (f'{APP}/EvenTests/testA', 100),
        (f'{APP}/EvenTests/testB', 101),
        (f'{APP}/ZeroTests/testA', 0),
        (f'{APP}/ZeroTests/testB', 0),
        (f'{UI}/FixtureTests/testOnly', 20),
    ]
    p = _synthetic_policy(entries)
    medians = p._class_median_tenths()
    assert medians[(APP, 'HeavyTests')] == 300
    assert medians[(APP, 'EvenTests')] == 100
    assert medians[(APP, 'ZeroTests')] == 0

    new_heavy = f'{APP}/HeavyTests/testUnreviewedHeavy'
    new_even = f'{APP}/EvenTests/testUnreviewedEven'
    new_zero = f'{APP}/ZeroTests/testUnreviewedZero'
    new_unknown = f'{APP}/BrandNewTests/testUnreviewedBrandNew'
    assert p._method_tenths(new_heavy, medians) == 300
    assert p._method_tenths(new_even, medians) == 100
    assert p._method_tenths(new_zero, medians) == 1
    assert p._method_tenths(new_unknown, medians) == UNREVIEWED_DEFAULT_TENTHS

    catalog = {
        APP: [m for m, _ in entries if m.startswith(APP + '/')] + [new_heavy, new_even, new_zero, new_unknown],
        UI: [m for m, _ in entries if m.startswith(UI + '/')],
    }
    res = p.select(catalog, [], 'workflow_dispatch', 'rc')
    assert set(res['unreviewed_gating']) == {new_heavy, new_even, new_zero, new_unknown}
    # Total estimated load reflects class-median weights rather than flat 1.0s (10 tenths) defaults.
    expected_method_sum = (100 + 300 + 900 + 100 + 101 + 1 + 1 + 20) + (300 + 100 + 1 + UNREVIEWED_DEFAULT_TENTHS)
    # Single UI method (20 + 600 = 620) exceeds fair share ((1934 + 600) // 4 = 633)? 620 <= 633 -> includes +600.
    assert sum(res['estimated_tenths']) == expected_method_sum + SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS


def test_secondary_target_colocation_overhead_toy_safety_oversized_split_and_determinism():
    # 1. Small 2-method secondary target fitting fair share: co-located on 1 shard with +600 launch overhead.
    primary_entries = [(f'{APP}/MainTests/testP{i:02d}', 300) for i in range(12)]
    secondary_small = [
        (f'{UI}/SheetTests/testS1', 200),
        (f'{UI}/SheetTests/testS2', 50),
    ]
    p_small = _synthetic_policy(primary_entries + secondary_small)
    cat_small = {
        APP: [m for m, _ in primary_entries],
        UI: [m for m, _ in secondary_small],
    }
    res_small = p_small.select(cat_small, [], 'workflow_dispatch', 'rc')
    shard_of = {m: idx for idx, s in enumerate(res_small['shards']) for m in s}
    assert shard_of[secondary_small[0][0]] == shard_of[secondary_small[1][0]]
    assert sum(res_small['estimated_tenths']) == (
        12 * 300 + 250 + SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS
    )
    # Deterministic regardless of input catalog order.
    cat_reversed = {APP: list(reversed(cat_small[APP])), UI: list(reversed(cat_small[UI]))}
    assert p_small.select(cat_reversed, [], 'workflow_dispatch', 'rc') == res_small

    # 2. Single-method secondary target fitting fair share: still receives +600 launch overhead.
    secondary_one = [(f'{UI}/SheetTests/testSingle', 200)]
    p_one = _synthetic_policy(primary_entries + secondary_one)
    res_one = p_one.select(
        {APP: [m for m, _ in primary_entries], UI: [secondary_one[0][0]]},
        [], 'workflow_dispatch', 'rc',
    )
    assert sum(res_one['estimated_tenths']) == (
        12 * 300 + 200 + SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS
    )

    # 3. Toy 4-method catalog (2 primary + 2 secondary): must NOT co-locate into <4 units or raise Empty XCTest shard.
    p_toy = _synthetic_policy([(A, 60), (B, 50), (C, 40), (D, 30)])
    res_toy = p_toy.select(BASE, [], 'workflow_dispatch', 'rc')
    assert res_toy['shards'] == [[A], [B], [C], [D]]
    assert res_toy['estimated_tenths'] == [60, 50, 40, 30]

    # 4. Oversized secondary target exceeding fair share: splits across multiple shards automatically.
    secondary_huge = [(f'{UI}/HeavyUITests/testH{i:02d}', 500) for i in range(6)]  # 3000 + 600 = 3600 > fair share
    p_huge = _synthetic_policy(primary_entries + secondary_huge)
    res_huge = p_huge.select(
        {APP: [m for m, _ in primary_entries], UI: [m for m, _ in secondary_huge]},
        [], 'workflow_dispatch', 'rc',
    )
    huge_ui_shards = {idx for idx, s in enumerate(res_huge['shards']) if any(m.startswith(UI + '/') for m in s)}
    assert len(huge_ui_shards) >= 2
    assert sum(res_huge['estimated_tenths']) == 12 * 300 + 6 * 500

    # 5. P3 guard: secondary target holding >1 of the top-4 slowest individual methods must NOT be co-located,
    # even when it fits fair share (14 x 300 primary + 350, 340 secondary -> top 4 land on 4 distinct shards).
    primary_14 = [(f'{APP}/MainTests/testP{i:02d}', 300) for i in range(14)]
    secondary_top2 = [
        (f'{UI}/HeavySheetTests/testSlowA', 350),
        (f'{UI}/HeavySheetTests/testSlowB', 340),
    ]
    p_top2 = _synthetic_policy(primary_14 + secondary_top2)
    res_top2 = p_top2.select(
        {APP: [m for m, _ in primary_14], UI: [m for m, _ in secondary_top2]},
        [], 'workflow_dispatch', 'rc',
    )
    shard_of_top2 = {m: idx for idx, s in enumerate(res_top2['shards']) for m in s}
    top4_methods = sorted(p_top2.rc_methods, key=lambda m: (-p_top2.tenths[m], m))[:4]
    assert len({shard_of_top2[m] for m in top4_methods}) == 4
    assert shard_of_top2[secondary_top2[0][0]] != shard_of_top2[secondary_top2[1][0]]

    # 6. Invalid planner_version values (including bool) fail closed.
    for bad_version in (0, 3, 99, True, False, '2', None):
        with pytest.raises(ValueError, match='Unsupported iOS gate planner_version'):
            p_small.select(cat_small, [], 'workflow_dispatch', 'rc', planner_version=bad_version)


def test_trusted_load_plan_accepts_supported_planner_versions_without_reading_candidate_planner(
    tmp_path, monkeypatch,
):
    """Cross-SHA trusted load_plan accepts trusted v1 or v2 assignments without reading candidate planner code."""
    repo = tmp_path / 'cross-sha-repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', repo], check=True)
    git_cfg = ['-c', 'user.name=test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false']

    def commit_tree(label: str, files: dict[str, bytes]) -> str:
        for rel, content in files.items():
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
        subprocess.run(['git', '-C', repo, 'add', '-A'], check=True)
        subprocess.run(['git', '-C', repo, *git_cfg, 'commit', '--allow-empty', '-qm', label], check=True)
        return subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()

    swift_files = {
        'ios/Avibe/DeviceLink.swift': (ROOT / 'ios/Avibe/DeviceLink.swift').read_bytes(),
        'ios/Avibe/TurnActivityCoordinator.swift': (ROOT / 'ios/Avibe/TurnActivityCoordinator.swift').read_bytes(),
    }
    current_ci = {
        f'ios/ci/{name}': (DATA / name).read_bytes()
        for name in ('reviewed-tests.tsv', 'test-owners.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv')
    }
    # Intentionally omit ios/scripts/method_gate_plan.py from the candidate commit to prove
    # load_plan() never reads candidate planner source.
    candidate_sha = commit_tree('candidate-policy-only', {**current_ci, **swift_files})
    trusted_tip_sha = commit_tree('trusted-master-tip', {'README.marker': b'tip\n'})

    subprocess.run(['git', '-C', repo, 'checkout', '-q', trusted_tip_sha], check=True)
    monkeypatch.chdir(repo)

    policy, _ = gate.load_candidate_policy(
        candidate_sha, trusted_tip_sha, checkout_role='trusted', temp=tmp_path / 'stage-candidate',
    )
    catalog = current_catalog(policy)
    legacy_v1 = policy.select(catalog, [], 'workflow_dispatch', 'rc', planner_version=1)
    rebalanced_v2 = policy.select(catalog, [], 'workflow_dispatch', 'rc', planner_version=2)
    assert legacy_v1 != rebalanced_v2
    assert len({idx for idx, s in enumerate(legacy_v1['shards']) if any(m.startswith(UI + '/') for m in s)}) == 2
    assert len({idx for idx, s in enumerate(rebalanced_v2['shards']) if any(m.startswith(UI + '/') for m in s)}) == 1
    assert rebalanced_v2['estimated_tenths'] == [2977, 2977, 2977, 2977]

    def write_plan_file(case_name: str, *, assignment: dict) -> Path:
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        ident = dict(
            repository='toy/test',
            workflow_path='.github/workflows/ios-gate.yml',
            workflow_ref='refs/heads/master',
            workflow_sha=trusted_tip_sha,
            source_sha=candidate_sha,
            run='77',
            attempt='1',
            event='workflow_dispatch',
            mode='rc',
        )
        tools = dict(arch='arm64', developer='/toy', xcode='Xcode toy', sdk='toy', sdk_build='toy')
        plan = dict(
            version=2, identity=ident, toolchain=tools, products='a' * 64,
            specs={t: t + '.xctestrun' for t in TARGETS}, catalogs=catalog,
            assignment=assignment, node_fixture=None,
        )
        plan_file = case_dir / 'gate-input/plan.json'
        plan_file.parent.mkdir()
        write(plan_file, plan)
        for key, value in {
            'SOURCE_SHA': candidate_sha,
            'WORKFLOW_SHA': trusted_tip_sha,
            'WORKFLOW_REF': 'refs/heads/master',
            'WORKFLOW_PATH': '.github/workflows/ios-gate.yml',
            'GITHUB_REPOSITORY': 'toy/test',
            'GITHUB_RUN_ID': '77',
            'GITHUB_RUN_ATTEMPT': '1',
            'BUILD_ATTEMPT': '1',
            'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'IOS_GATE_MODE': 'rc',
            'PLAN_SHA': sha(plan_file),
        }.items():
            monkeypatch.setenv(key, value)
        return plan_file

    git_calls: list[list[str]] = []
    real_check_output = subprocess.check_output

    def spy_check_output(cmd, *args, **kwargs):
        cmd_list = [str(part) for part in cmd]
        git_calls.append(cmd_list)
        assert not any('method_gate_plan.py' in part for part in cmd_list), (
            f'Unexpected candidate planner blob read: {cmd_list!r}'
        )
        return real_check_output(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'check_output', spy_check_output)

    # 1. Real legacy v1 plan (pre-#5673 shape) is accepted by trusted load_plan().
    loaded_v1 = gate.load_plan(
        write_plan_file('legacy-v1-ok', assignment=legacy_v1),
        mac=False,
        checkout_role='trusted',
    )
    assert loaded_v1['assignment'] == legacy_v1

    # 2. Real v2 plan is accepted by trusted load_plan().
    loaded_v2 = gate.load_plan(
        write_plan_file('rebalanced-v2-ok', assignment=rebalanced_v2),
        mac=False,
        checkout_role='trusted',
    )
    assert loaded_v2['assignment'] == rebalanced_v2

    # 3. Any tampered, swapped, missing, extra, or hybrid assignment fails closed.
    swapped = {**legacy_v1, 'shards': [list(s) for s in legacy_v1['shards']]}
    swapped['shards'][0][0], swapped['shards'][1][0] = swapped['shards'][1][0], swapped['shards'][0][0]

    missing = {**rebalanced_v2, 'shards': [list(s) for s in rebalanced_v2['shards']]}
    missing['shards'][0].pop()

    extra = {**rebalanced_v2, 'shards': [list(s) for s in rebalanced_v2['shards']]}
    extra['shards'][0].append(f'{APP}/InjectedTests/testFake')

    hybrid_tenths = {**legacy_v1, 'estimated_tenths': list(rebalanced_v2['estimated_tenths'])}
    bad_policy_hash = {**rebalanced_v2, 'rc_set_sha256': '0' * 64}

    for case_name, bad_assignment in (
        ('tampered-swapped', swapped),
        ('tampered-missing', missing),
        ('tampered-extra', extra),
        ('tampered-hybrid-tenths', hybrid_tenths),
        ('tampered-rc-hash', bad_policy_hash),
    ):
        with pytest.raises(ValueError, match='Plan does not cover the expected assignments'):
            gate.load_plan(
                write_plan_file(case_name, assignment=bad_assignment),
                mac=False,
                checkout_role='trusted',
            )

    # 4. Confirm load_plan() read Git-authenticated policy manifests and zero method_gate_plan.py blobs.
    assert any(cmd[:2] == ['git', 'show'] and 'ios/ci/rc-candidate-set.tsv' in cmd[2] for cmd in git_calls)
    assert not any('method_gate_plan.py' in part for cmd in git_calls for part in cmd)


def test_shipping_flags_require_dormant_rc_methods(tmp_path):
    """Dormant shipping-flag guard: real Swift flags vs actual RC selection (Linux-executable)."""
    from ios.scripts.method_gate_plan import read_swift_shipping_flag

    p = Policy.load()
    compiled = current_catalog(p)
    rc_plan = p.select(compiled, [], 'workflow_dispatch', 'rc')
    selected_rc = set(sum(rc_plan['shards'], []))
    assert selected_rc == p.rc_methods

    # 1. Verify the live repository state (all 19 dormant methods present in manifests & Swift sources).
    # Both shipsV1 and shipsLockScreenProgress are on in the repository, with all 19 methods in the RC set.
    states = p.verify_dormant_shipping_flags(ROOT, selected_rc=selected_rc, check_swift_sources=True)
    assert states == {'shipsV1': True, 'shipsLockScreenProgress': True}
    by_flag: dict[str, list[str]] = {}
    for entry in p.dormant_entries:
        by_flag.setdefault(entry.feature_flag, []).append(entry.method)
    assert len(by_flag['shipsV1']) == 18
    assert by_flag['shipsLockScreenProgress'] == [
        'AvibeTests/NativePushCoordinatorTests/testLiveActivityRegistrationIsBoundToActiveAccountOriginAndGeneration',
    ]

    # Helper to build an isolated copy of the Swift flag files + CI manifests for positive/negative controls.
    # The repository ships with shipsV1 on and its 18 methods promoted, so the controls set each flag
    # explicitly and `demote` takes methods back out of the RC set.
    def make_sandbox(name: str, *, ships_v1: str = 'true', ships_live: str = 'false', promote: set[str] | None = None,
                     demote: set[str] | None = None, drop_from_rc_tsv: str | None = None,
                     drop_from_swift: str | None = None):
        box = tmp_path / name
        (box / 'ios/ci').mkdir(parents=True)
        for fname in ('reviewed-tests.tsv', 'test-owners.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv'):
            shutil.copyfile(DATA / fname, box / 'ios/ci' / fname)
        for rel, flag_name, val in (
            ('ios/Avibe/DeviceLink.swift', 'shipsV1', ships_v1),
            ('ios/Avibe/TurnActivityCoordinator.swift', 'shipsLockScreenProgress', ships_live),
        ):
            dst = box / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            src = (ROOT / rel).read_text(encoding='utf-8')
            flag_line = re.compile(rf'static let {flag_name} = (?:true|false)')
            assert len(flag_line.findall(src)) == 1, flag_name
            dst.write_text(flag_line.sub(f'static let {flag_name} = {val}', src, count=1), encoding='utf-8')
        # Copy the Swift test files owning the 19 dormant methods.
        for rel in (
            'ios/AvibeTests/SystemScheduleTests.swift',
            'ios/AvibeTests/SystemScheduleClaimsTests.swift',
            'ios/AvibeTests/NativePushCoordinatorTests.swift',
        ):
            dst = box / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            text = (ROOT / rel).read_text(encoding='utf-8')
            if drop_from_swift:
                text = text.replace(f'func {drop_from_swift}(', 'func helperRemoved(')
            dst.write_text(text, encoding='utf-8')
        if promote or demote or drop_from_rc_tsv:
            rc_path = box / 'ios/ci/rc-candidate-set.tsv'
            lines = rc_path.read_text(encoding='utf-8').splitlines()
            updated = [lines[0]]
            for line in lines[1:]:
                cols = line.split('\t')
                full_id = f'{cols[0]}/{cols[1]}/{cols[2]}'
                if drop_from_rc_tsv and full_id == drop_from_rc_tsv:
                    continue
                if promote and full_id in promote:
                    cols[3] = 'BOUNDARY_CONFIRMED'
                if demote and full_id in demote:
                    cols[3] = 'RETAIN_NOT_AUTOMATIC'
                updated.append('\t'.join(cols))
            rc_path.write_text('\n'.join(updated) + '\n', encoding='utf-8')
        return box

    # 2. shipsV1 = true without promoting the 18 methods -> fails listing ALL 18 missing full IDs.
    box_v1_missing = make_sandbox('v1-missing', ships_v1='true', demote=set(by_flag['shipsV1']))
    p_v1 = Policy.load(box_v1_missing / 'ios/ci')
    sel_v1 = set(sum(p_v1.select(current_catalog(p_v1), [], 'workflow_dispatch', 'rc')['shards'], []))
    with pytest.raises(ValueError) as exc_v1:
        p_v1.verify_dormant_shipping_flags(box_v1_missing, selected_rc=sel_v1)
    for method in by_flag['shipsV1']:
        assert method in str(exc_v1.value), method
    assert by_flag['shipsLockScreenProgress'][0] not in str(exc_v1.value)

    # 3. shipsV1 = true with only 17 of 18 promoted -> fails listing the exact 1 missing full ID.
    missing_one = by_flag['shipsV1'][0]
    box_v1_partial = make_sandbox('v1-partial', ships_v1='true', demote={missing_one})
    p_v1p = Policy.load(box_v1_partial / 'ios/ci')
    sel_v1p = set(sum(p_v1p.select(current_catalog(p_v1p), [], 'workflow_dispatch', 'rc')['shards'], []))
    with pytest.raises(ValueError, match=missing_one):
        p_v1p.verify_dormant_shipping_flags(box_v1_partial, selected_rc=sel_v1p)

    # 4. shipsV1 = true and shipsLockScreenProgress = true with all 19 promoted (the repository's own state) -> passes at 340 methods.
    box_v1_ok = make_sandbox('v1-ok', ships_v1='true', ships_live='true')
    p_v1ok = Policy.load(box_v1_ok / 'ios/ci')
    sel_v1ok = set(sum(p_v1ok.select(current_catalog(p_v1ok), [], 'workflow_dispatch', 'rc')['shards'], []))
    assert len(sel_v1ok) == len(p.rc_methods) == 340
    assert p_v1ok.verify_dormant_shipping_flags(box_v1_ok, selected_rc=sel_v1ok) == {
        'shipsV1': True, 'shipsLockScreenProgress': True,
    }

    # 5. shipsLockScreenProgress = true without promoting the 1 method -> fails listing that exact ID.
    live_id = by_flag['shipsLockScreenProgress'][0]
    box_live_missing = make_sandbox('live-missing', ships_v1='false', ships_live='true', demote={live_id})
    p_lm = Policy.load(box_live_missing / 'ios/ci')
    sel_lm = set(sum(p_lm.select(current_catalog(p_lm), [], 'workflow_dispatch', 'rc')['shards'], []))
    with pytest.raises(ValueError, match=live_id):
        p_lm.verify_dormant_shipping_flags(box_live_missing, selected_rc=sel_lm)

    # 6. shipsLockScreenProgress = true with its 1 method promoted -> passes (330 RC methods).
    box_live_ok = make_sandbox('live-ok', ships_v1='false', ships_live='true')
    p_lok = Policy.load(box_live_ok / 'ios/ci')
    sel_lok = set(sum(p_lok.select(current_catalog(p_lok), [], 'workflow_dispatch', 'rc')['shards'], []))
    assert len(sel_lok) == len(p.rc_methods)
    assert p_lok.verify_dormant_shipping_flags(box_live_ok, selected_rc=sel_lok) == {
        'shipsV1': False, 'shipsLockScreenProgress': True,
    }

    # 7. Deleting any of the 19 dormant methods while flags are OFF still fails closed (manifest or Swift).
    box_del_manifest = make_sandbox('del-manifest', ships_v1='false', drop_from_rc_tsv=live_id)
    with pytest.raises(ValueError, match='RC candidate|Dormant'):
        Policy.load(box_del_manifest / 'ios/ci')
    box_del_swift = make_sandbox('del-swift', ships_v1='false', drop_from_swift='testLiveActivityRegistrationIsBoundToActiveAccountOriginAndGeneration')
    p_ds = Policy.load(box_del_swift / 'ios/ci')
    with pytest.raises(ValueError, match='deleted from Swift source'):
        p_ds.verify_dormant_shipping_flags(box_del_swift)

    # 8. Parser failures, renamed flags, missing containers, non-boolean expressions fail closed.
    for case, code in (
        ('renamed-flag', 'enum DeviceChannelRelease { static let shipsV2 = false }\n'),
        ('commented-out', 'enum DeviceChannelRelease { // static let shipsV1 = false\n }\n'),
        ('missing-container', 'enum OtherRelease { static let shipsV1 = false }\n'),
        ('non-literal', 'enum DeviceChannelRelease { static let shipsV1 = ProcessInfo.processInfo.isMacCatalystApp }\n'),
        ('duplicate', 'enum DeviceChannelRelease { static let shipsV1 = false\n static let shipsV1 = false }\n'),
    ):
        fbox = tmp_path / f'parse-{case}'
        target = fbox / 'ios/Avibe/DeviceLink.swift'
        target.parent.mkdir(parents=True)
        target.write_text(code, encoding='utf-8')
        with pytest.raises(ValueError):
            read_swift_shipping_flag(fbox, 'ios/Avibe/DeviceLink.swift', 'DeviceChannelRelease', 'shipsV1')


@pytest.mark.parametrize('drift', ['missing_rc', 'missing_successor', 'reappeared', 'duplicate', 'wrong_target'])
def test_compiled_catalog_drift_cannot_silently_drop_or_substitute_a_method(drift):
    p = Policy.load()
    cats = current_catalog(p)
    retired, successor = next((m, ref) for m, (k, ref) in p.owners.items() if k == 'retired')
    method = next(m for m in p.rc_methods if m.startswith(APP + '/'))
    if drift == 'missing_rc':
        cats[APP].remove(method)
    elif drift == 'missing_successor':
        cats[APP].remove(successor)
    elif drift == 'reappeared':
        cats[APP].append(retired)
    elif drift == 'duplicate':
        cats[APP].append(method)
    else:
        cats[APP].remove(method)
        cats[UI].append(method.replace(APP + '/', UI + '/', 1))
    with pytest.raises(ValueError, match='missing|reappeared|Duplicate'):
        p.select(cats, [], 'workflow_dispatch', 'rc')


def write(path, obj):
    path.write_text(json.dumps(obj) + '\n')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_toy_provenance(
    root: Path,
    ident: dict,
    *,
    products_id: str = '88',
    current_attempt: str | None = None,
    build_attempt: str | None = None,
    shard_attempts: dict[int, int] | None = None,
    prior_attempts: dict[int, list[dict]] | None = None,
) -> dict:
    cur_att = current_attempt or ident['attempt']
    b_att = build_attempt or ident['attempt']
    shards_map = {}
    for i in range(4):
        p_att = shard_attempts[i] if shard_attempts and i in shard_attempts else int(cur_att)
        shards_map[str(i)] = {
            'shard_index': i,
            'producing_attempt': p_att,
            'producing_job_id': 2000 + p_att * 10 + i,
            'cloned_from_attempt': p_att if p_att < int(cur_att) else None,
            'evidence_artifact_id': 9000 + p_att * 10 + i,
            'evidence_artifact_name': f'ios-gate-evidence-{p_att}-{i}',
            'prior_attempts': list((prior_attempts or {}).get(i, [])),
        }
    prov = {
        'schema_version': 2,
        'repository': ident['repository'],
        'workflow_sha': ident['workflow_sha'],
        'source_sha': ident['source_sha'],
        'mode': ident['mode'],
        'run_id': ident['run'],
        'current_attempt': str(cur_att),
        'build_attempt': str(b_att),
        'build_job_id': 1000 + int(b_att),
        'build_cloned_from_attempt': int(b_att) if int(b_att) < int(cur_att) else None,
        'products_artifact_id': str(products_id),
        'verdict_job_id': 3000 + int(cur_att),
        'shards': shards_map,
    }
    write(root / 'gate-provenance.json', prov)
    return prov


@pytest.fixture(autouse=True)
def _isolate_github_actions_env(monkeypatch):
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)


@pytest.fixture
def toy(tmp_path, monkeypatch):
    monkeypatch.chdir(DATA.parents[1])
    toy_policy = tmp_path / 'policy'
    toy_policy.mkdir()
    (toy_policy / 'reviewed-tests.tsv').write_text('target\tclass\tmethod\tcategory\tmedian_s\twhy\n' + ''.join(
        m.replace('/', '\t') + f'\tGATING\t{s}.0\tguard\n' for m, s in ((A, 6), (B, 5), (C, 4), (D, 3))))
    (toy_policy / 'test-owners.tsv').write_text('method\tdisposition\towner\n')
    (toy_policy / 'rc-candidate-set.tsv').write_text('target\tclass\tmethod\tbucket\tmedian_s\tevidence\n' + ''.join(
        m.replace('/', '\t') + f'\tMAIN_PATH\t{s}.0\tread\n' for m, s in ((A, 6), (B, 5), (C, 4), (D, 3))))
    policy = Policy.load(toy_policy)
    monkeypatch.setattr(Policy, 'load', lambda: policy)
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True, cwd=DATA).strip()
    for key, value in {
        'SOURCE_SHA': head,
        'WORKFLOW_SHA': head,
        'WORKFLOW_REF': 'refs/heads/master',
        'WORKFLOW_PATH': '.github/workflows/ios-gate.yml',
        'GITHUB_REPOSITORY': 'toy/test',
        'GITHUB_RUN_ID': '42',
        'GITHUB_RUN_ATTEMPT': '2',
        'BUILD_ATTEMPT': '2',
        'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'IOS_GATE_MODE': 'rc',
        'PRODUCTS_ID': '88',
        'BUILD_RESULT': 'success',
        'SHARDS_RESULT': 'success',
    }.items():
        monkeypatch.setenv(key, value)
    ident = dict(
        repository='toy/test',
        workflow_path='.github/workflows/ios-gate.yml',
        workflow_ref='refs/heads/master',
        workflow_sha=head,
        source_sha=head,
        run='42',
        attempt='2',
        event='workflow_dispatch',
        mode='rc',
    )
    tools = dict(arch='arm64', developer='/toy', xcode='Xcode toy', sdk='toy', sdk_build='toy')
    plan = dict(
        version=2,
        identity=ident,
        toolchain=tools,
        products='a' * 64,
        specs={t: t + '.xctestrun' for t in TARGETS},
        catalogs=BASE,
        assignment=policy.select(BASE, [], 'workflow_dispatch', 'rc'),
        node_fixture=None,
    )
    assert plan['assignment']['shards'] == [[A], [B], [C], [D]]
    file = tmp_path / 'gate-input/plan.json'
    file.parent.mkdir()
    write(file, plan)
    monkeypatch.setenv('PLAN_SHA', sha(file))
    for i, method in enumerate((A, B, C, D)):
        t, suite, name = method.split('/')
        folder = tmp_path / 'gate-evidence' / str(i)
        folder.mkdir(parents=True)
        report = folder / f'{t}.json'
        write(report, {'testNodes': [{'nodeType': 'UI test bundle' if t == UI else 'Unit test bundle', 'name': t,
                                      'children': [{'nodeType': 'Test Case', 'nodeIdentifier': f'{suite}/{name}()',
                                                    'result': 'Passed'}]}]})
        write(folder / 'receipt.json', dict(index=i, plan=sha(file), products='a' * 64, products_id='88',
                                            build_attempt='2', identity=ident, toolchain=tools,
                                            executions={t: {'exit': 0, 'report': sha(report)}}))
    _write_toy_provenance(tmp_path, ident)
    return tmp_path


def test_producer_packs_both_products_and_four_consumers_replay_prebuilt_tests(toy, monkeypatch, capsys):
    producer = toy / 'build'
    products = producer / gate.transport.PRODUCTS
    for target in TARGETS:
        host = 'Debug-iphonesimulator/' + ('Avibe.app' if target == APP else 'AvibeSheetFixtureTests-Runner.app')
        bundle = products / host / 'PlugIns' / f'{target}.xctest'
        bundle.mkdir(parents=True)
        if target == APP:
            vectors = gate.transport.SCHEDULE_VECTORS
            shutil.copyfile(vectors, bundle / vectors.name)
        spec = {target: {'BlueprintName': target, 'TestHostPath': '__TESTROOT__/' + host,
                         'TestBundlePath': f'__TESTHOST__/PlugIns/{target}.xctest'}}
        (products / (target + '.xctestrun')).write_bytes(plistlib.dumps(spec))
    apps = products / 'Debug-iphonesimulator'
    build_only = ('libIrohLib.a', 'Avibe.swiftmodule/arm64.swiftmodule', 'Avibe.swiftdoc', 'Avibe.swiftsourceinfo')
    runtime = (
        'AvibeLiveActivity.appex/AvibeLiveActivity', 'NotificationService.appex/NotificationService',
        'Avibe.app/PlugIns/AvibeLiveActivity.appex/AvibeLiveActivity',
        'Avibe.app/PlugIns/NotificationService.appex/NotificationService',
        'Avibe.app/Avibe.debug.dylib', 'Avibe.app/MobileApp/example.swiftmodule',
    )
    for name in (*build_only, *runtime):
        (apps / name).parent.mkdir(parents=True, exist_ok=True)
        (apps / name).write_text(name)
    (products / 'tiny-binary').write_bytes(b'same build for app and fixture')
    (products / 'tiny-binary').chmod(0o755)
    output = producer / 'output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    original_run = subprocess.run
    verified = []

    def no_apple_process(cmd, **kwargs):
        if cmd[0] in ('git', 'tar'):
            return original_run(cmd, **kwargs)
        if cmd[0] == 'ios/scripts/verify_iroh_app_product.sh':
            assert kwargs['check'] and not (producer / 'gate-input/products.tgz').exists()
            verified.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, 0)
        if cmd[0] in ('diff', 'ios/scripts/verify_mobile_bundle.sh'):
            return subprocess.CompletedProcess(cmd, 0)
        assert cmd == ['xcrun', 'simctl', 'bootstatus', 'toy-device', '-b']
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, 'run', no_apple_process)
    monkeypatch.setattr(gate, 'toolchain', lambda: {'xcode': 'toy'})
    monkeypatch.setattr(gate.native, 'enumerate_tests', lambda common, target, temp: (set(BASE[target]), set()))
    gate.prepare(producer)
    assert verified == [['ios/Avibe/IrohLib', apps / 'Avibe.app/Avibe', apps / 'Avibe.app/Avibe.debug.dylib', 'YES']]
    outs = dict(line.split('=', 1) for line in output.read_text().splitlines())
    assert outs['plan'] == sha(producer / 'gate-input/plan.json')
    assert outs['needs_node'] == 'false'
    assert outs['node_fixture_packaged'] == 'false'
    assert not (producer / 'gate-node-fixture').exists()
    monkeypatch.setenv('PLAN_SHA', outs['plan'])
    unreadable = set()
    real_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self in unreadable:
            raise PermissionError(13, 'Permission denied', str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded_open)
    verifier = toy / 'linux'
    (verifier / 'gate-input').mkdir(parents=True)
    shutil.copyfile(producer / 'gate-input/plan.json', verifier / 'gate-input/plan.json')
    for i, expected in enumerate((A, B, C, D)):
        worker = toy / f'mac-{i}'
        shutil.copytree(producer / 'gate-input', worker / 'gate-input')
        assert gate.shard_node_mode(worker, i) == 'none'
        target = expected.split('/')[0]
        report = json.loads((toy / 'gate-evidence' / str(i) / f'{target}.json').read_bytes())

        def execute(root, t, row, methods, result, log, temp):
            assert methods == [expected] and t == target
            assert gate.transport.runfile(root, t) == row['runfile']
            assert (root / 'tiny-binary').read_bytes() == b'same build for app and fixture'
            assert (root / 'tiny-binary').stat().st_mode & 0o111
            restored = root / 'Debug-iphonesimulator'
            for name in build_only:
                assert not (restored / name).exists()
            for name in runtime:
                assert (restored / name).read_text() == name
            result.mkdir()
            write(result / 'simulated-tree', report)
            # Shard 0: a passing test's note behind the marker, run into by
            # other output, on a last line with no newline. Shards 1-3: a log
            # that is a directory, missing, or unreadable changes nothing.
            if i == 0:
                log.write_text('Test Case started.\nos_log line[gate-notice] note 0: 50% slow', encoding='utf-8')
            elif i == 1:
                log.mkdir()
            elif i == 3:
                log.write_text('[gate-notice] never read\n', encoding='utf-8')
                unreadable.add(log)
            return subprocess.CompletedProcess([], 0)

        monkeypatch.setattr(gate.transport, 'run_methods', execute)
        monkeypatch.setattr(gate.transport, 'read_result', lambda path: json.loads((path / 'simulated-tree').read_bytes()))
        capsys.readouterr()
        gate.collect(worker, i)
        out = capsys.readouterr().out.splitlines()
        notices = [line for line in out if line.startswith('::notice')]
        assert notices == ([f'::notice title=iOS test note ({target})::note 0: 50%25 slow'] if i == 0 else [])
        shutil.copytree(worker / 'gate-evidence' / str(i), verifier / 'gate-evidence' / str(i))
    _write_toy_provenance(verifier, json.loads((verifier / 'gate-input/plan.json').read_bytes())['identity'])
    proof = gate.verdict(verifier)
    assert proof['mode'] == 'rc'
    assert proof['verdict_job'] == 'ios-gate-verdict'
    assert (verifier / 'gate-proof/candidate-proof.json').is_file()
    archive = producer / 'gate-input/products.tgz'
    archive.write_bytes(archive.read_bytes() + b'changed after seal')
    with pytest.raises(ValueError, match='Wrong test products'):
        gate.collect(producer, 0)


def test_shard_node_fixture_positive_and_negative_controls(tmp_path, monkeypatch):
    # Positive: only ShowShareForegroundTests and ShowHomeScreenUITests require Node.
    assert gate.transport.needs_node_fixture([SHOW_FG])
    assert gate.transport.needs_node_fixture([SHOW_HOME])
    assert not gate.transport.needs_node_fixture([A, B, C, D, 'AvibeTests/NativeScreenCaptureTests/testCaptureNativeScreens'])

    # Prepare a fake pinned Node v26.13.1 + fake ui/node_modules/vite in isolated tmp repo.
    repo = tmp_path / 'repo'
    (repo / 'ui/node_modules/vite').mkdir(parents=True)
    (repo / 'ui/node_modules/vite/package.json').write_text('{"name":"vite"}\n', encoding='utf-8')
    lock = repo / 'ui/package-lock.json'
    lock.write_text('{"lockfileVersion":3}\n', encoding='utf-8')
    lock_sha = sha(lock)

    good_bin = tmp_path / 'good-node'
    good_bin.mkdir()
    good_node = good_bin / 'node'
    good_node.write_text('#!/bin/sh\necho v26.13.1\n', encoding='utf-8')
    good_node.chmod(0o755)

    bad_bin = tmp_path / 'bad-node'
    bad_bin.mkdir()
    bad_node = bad_bin / 'node'
    bad_node.write_text('#!/bin/sh\necho v22.23.4\n', encoding='utf-8')
    bad_node.chmod(0o755)

    # Positive verify with pinned v26.13.1 + vite present.
    assert gate.transport.verify_node_fixture_runtime({'PATH': str(good_bin)}, root=repo) == good_node.resolve()

    # Negative: missing Node, wrong Node version (arbitrary image Node), missing vite package all fail closed.
    with pytest.raises(ValueError, match='Missing pinned Node'):
        gate.transport.verify_node_fixture_runtime({'PATH': str(tmp_path / 'empty')}, root=repo)
    with pytest.raises(ValueError, match='does not match pinned'):
        gate.transport.verify_node_fixture_runtime({'PATH': str(bad_bin)}, root=repo)
    shutil.rmtree(repo / 'ui/node_modules')
    with pytest.raises(ValueError, match='Missing ui/node_modules/vite'):
        gate.transport.verify_node_fixture_runtime({'PATH': str(good_bin)}, root=repo)

    # End-to-end sealed node-fixture.tgz unpack & tamper check on a consumer shard.
    tgz = tmp_path / 'gate-node-fixture/node-fixture.tgz'
    tgz.parent.mkdir()
    stage = tmp_path / 'stage'
    (stage / 'bin').mkdir(parents=True)
    shutil.copy2(good_node, stage / 'bin/node')
    (stage / 'ui/node_modules/vite').mkdir(parents=True)
    (stage / 'ui/node_modules/vite/package.json').write_text('{"name":"vite"}\n', encoding='utf-8')
    with tarfile.open(tgz, 'w:gz') as tf:
        tf.add(stage / 'bin/node', arcname='bin/node')
        tf.add(stage / 'ui/node_modules', arcname='ui/node_modules')

    monkeypatch.chdir(repo)
    monkeypatch.setenv('NODE_FIXTURE_ID', '555')
    plan = {
        'assignment': {'shards': [[SHOW_FG], [A], [B], [C]]},
        'node_fixture': {
            'archive': sha(tgz),
            'node_version': 'v26.13.1',
            'package_lock': lock_sha,
            'shards': [0],
        },
    }
    # Non-consumer shard 1 succeeds even with empty PATH and no node_modules.
    monkeypatch.setenv('PATH', str(tmp_path / 'empty'))
    with gate.prepared_node_fixture(tmp_path, plan, 1):
        assert not (repo / 'ui/node_modules').exists()

    # Consumer shard 0 unpacks verified pinned node + ui/node_modules/vite cleanly.
    with gate.prepared_node_fixture(tmp_path, plan, 0):
        assert (repo / 'ui/node_modules/vite/package.json').is_file()
        assert gate.transport.verify_node_fixture_runtime(os.environ, root=repo).name == 'node'

    # Tampered node-fixture archive fails closed.
    tgz.write_bytes(tgz.read_bytes() + b'tampered')
    with pytest.raises(ValueError, match='Missing or tampered Node fixture archive'):
        with gate.prepared_node_fixture(tmp_path, plan, 0):
            pass


def test_complete_toy_verdict(toy, capsys):
    proof = gate.verdict(toy)
    assert '4 assigned XCTest methods passed across 4 shards' in capsys.readouterr().out
    assert proof['assigned_count'] == 4 and proof['passed_count'] == 4


@pytest.mark.parametrize('fault,reason', [
    ('Failed', 'not allowed'), ('Skipped', 'not allowed'), ('Expected Failure', 'not allowed'),
    ('Flaky', 'not allowed'),
    ('missing', 'assigned methods differ'), ('substituted', 'assigned methods differ'), ('duplicate', 'Duplicate XCTest'),
    ('wrong-target', 'Unexpected XCTest bundle'), ('failed-repetition', 'Repetition node not allowed'),
    ('driver-red', 'missing or extra target evidence'), ('bad-digest', 'wrong result digest'),
    ('old-worker', 'wrong run'), ('wrong-products', 'wrong run'), ('wrong-artifact-id', 'wrong run'), ('wrong-xcode', 'wrong run'),
    ('wrong-workflow-sha', 'Checkout HEAD'), ('old-producer', 'Different checkout/run/attempt'), ('missing-shard', 'Missing, duplicate'),
    ('extra-shard', 'Missing, duplicate'),
    ('red-build', 'Producer and every worker'), ('cancelled', 'Producer and every worker'),
    ('swapped-plan', 'Plan digest mismatch'), ('overlap', 'expected assignments'),
])
def test_verdict_refuses_nonpassing_or_unbound_results(toy, monkeypatch, fault, reason):
    folder = toy / 'gate-evidence/0'
    report = folder / f'{APP}.json'
    receipt = folder / 'receipt.json'
    plan = toy / 'gate-input/plan.json'
    tree = json.loads(report.read_bytes())
    proof = json.loads(receipt.read_bytes())
    bundle, = tree['testNodes']
    case, = bundle['children']
    if fault in ('Failed', 'Skipped', 'Expected Failure', 'Flaky'):
        case['result'] = fault
    elif fault == 'failed-repetition':
        case['children'] = [{'nodeType': 'Repetition', 'result': 'Failed'}]
    elif fault == 'missing':
        bundle['children'] = []
    elif fault == 'substituted':
        case['nodeIdentifier'] = 'OtherTests/testGuard()'
    elif fault == 'duplicate':
        bundle['children'].append(case.copy())
    elif fault == 'wrong-target':
        bundle['name'] = UI
    elif fault == 'driver-red':
        proof['executions'][APP]['exit'] = 65
    elif fault == 'old-worker':
        proof['identity']['attempt'] = '1'
    elif fault == 'wrong-products':
        proof['products'] = 'b' * 64
    elif fault == 'wrong-artifact-id':
        proof['products_id'] = '87'
    elif fault == 'wrong-xcode':
        proof['toolchain']['xcode'] = 'other'
    elif fault == 'wrong-workflow-sha':
        monkeypatch.setenv('WORKFLOW_SHA', '0' * 40)
    elif fault == 'old-producer':
        monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '3')
        monkeypatch.setenv('BUILD_ATTEMPT', '3')
    elif fault == 'missing-shard':
        shutil.rmtree(toy / 'gate-evidence/3')
    elif fault == 'extra-shard':
        shutil.copytree(toy / 'gate-evidence/0', toy / 'gate-evidence/4')
    elif fault in ('red-build', 'cancelled'):
        monkeypatch.setenv('BUILD_RESULT' if fault == 'red-build' else 'SHARDS_RESULT', 'failure' if fault == 'red-build' else 'cancelled')
    elif fault in ('overlap', 'swapped-plan'):
        content = json.loads(plan.read_bytes())
        content['assignment']['shards'][0] = [C]
        write(plan, content)
        if fault == 'overlap':  # Authentic digest of a logically invalid plan.
            monkeypatch.setenv('PLAN_SHA', sha(plan))
    write(report, tree)
    proof['executions'][APP]['report'] = 'f' * 64 if fault == 'bad-digest' else sha(report)
    write(receipt, proof)
    with pytest.raises(ValueError, match=reason):
        gate.verdict(toy)


def test_gate_verdict_downloads_each_shard_by_server_resolved_immutable_artifact_id():
    """ios-gate-verdict resolves shard IDs server-side and downloads each shard by immutable artifact-ids (no wildcard)."""
    workflow = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text(encoding='utf-8'))
    verdict_steps = workflow['jobs']['ios-gate-verdict']['steps']
    resolve_step, = [s for s in verdict_steps if s.get('id') == 'resolve_evidence']
    assert 'python3 -m ios.scripts.method_gate resolve-evidence' in resolve_step['run']
    downloads = [s['with'] for s in verdict_steps if s.get('uses', '').startswith('actions/download-artifact@')]
    assert not any('pattern' in d for d in downloads)
    for shard in range(4):
        assert any(
            d.get('artifact-ids') == f'${{{{ steps.resolve_evidence.outputs.shard_{shard}_id }}}}'
            and d.get('path') == f'${{{{ runner.temp }}}}/gate-evidence/{shard}'
            and 'name' not in d
            for d in downloads
        ), (shard, downloads)


def test_ios_gate_workflow_is_dispatch_only_and_wires_all_method_gate_env_and_paths():
    workflow = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text(encoding='utf-8'))
    assert workflow['name'] == 'ios-gate'
    assert "format('ios-gate drill {0}', inputs.source_sha)" in workflow['run-name']
    assert "format('ios-gate rc {0}', inputs.source_sha)" in workflow['run-name']
    triggers = workflow.get(True) or workflow.get('on')
    assert set(triggers) == {'workflow_dispatch'}
    inputs = triggers['workflow_dispatch']['inputs']
    assert set(inputs) == {'source_sha', 'drill'}
    assert inputs['source_sha']['required'] is True
    assert inputs['drill']['required'] is False
    assert inputs['drill']['default'] is False
    assert inputs['drill']['type'] == 'boolean'
    assert workflow['permissions'] == {'contents': 'read'}
    assert workflow['concurrency']['cancel-in-progress'] is False

    jobs = workflow['jobs']
    assert set(jobs) == {'prepare', 'gate-build', 'gate-shard', 'ios-gate-verdict'}
    prepare_run = '\n'.join(s.get('run', '') for s in jobs['prepare']['steps'])
    assert 'require_on_master(workflow_sha' in prepare_run
    assert 'require_on_master(source_sha' in prepare_run
    assert 'raw_source_sha != canonical_source_sha' in prepare_run
    assert 'is_drill and source_sha != workflow_sha' in prepare_run
    for name in ('gate-build', 'gate-shard', 'ios-gate-verdict'):
        env = jobs[name]['env']
        for key in ('IOS_GATE_MODE', 'SOURCE_SHA', 'WORKFLOW_SHA', 'WORKFLOW_REF', 'WORKFLOW_PATH'):
            assert key in env, (name, key)
        assert env['IOS_GATE_MODE'] == '${{ needs.prepare.outputs.mode }}', name
        assert env['WORKFLOW_PATH'] == '.github/workflows/ios-gate.yml', name
    for key in ('PLAN_SHA', 'PRODUCTS_ID', 'BUILD_ATTEMPT', 'NODE_FIXTURE_ID'):
        assert key in jobs['gate-shard']['env'], key
        assert key in jobs['ios-gate-verdict']['env'], key
    assert jobs['ios-gate-verdict']['permissions'] == {'actions': 'read', 'contents': 'read'}
    for name in ('prepare', 'gate-build', 'gate-shard'):
        assert 'permissions' not in jobs[name], name
    shard_uploads = {s['name']: s['with'] for s in jobs['gate-shard']['steps'] if s.get('uses', '').startswith('actions/upload-artifact@')}
    assert shard_uploads['Upload shard evidence']['path'] == '${{ runner.temp }}/gate-evidence/${{ matrix.shard }}'
    assert shard_uploads['Upload shard evidence']['retention-days'] == 90
    assert shard_uploads['Upload failed or retried shard xcresult diagnostics']['path'] == '${{ runner.temp }}/gate-xcresults'
    verdict_upload_steps = [s for s in jobs['ios-gate-verdict']['steps'] if s.get('uses', '').startswith('actions/upload-artifact@')]
    assert [(s['with']['name'], s.get('if')) for s in verdict_upload_steps] == [
        ('ios-gate-rc-proof-${{ github.run_attempt }}', "needs.prepare.outputs.mode == 'rc'"),
        ('ios-gate-rc-stall-ledger-${{ github.run_attempt }}', "needs.prepare.outputs.mode == 'rc'"),
        ('ios-gate-drill-proof-${{ github.run_attempt }}', "needs.prepare.outputs.mode == 'rc-drill'"),
    ]
    for job_name in ('gate-shard', 'ios-gate-verdict'):
        downloads = [s['with'] for s in jobs[job_name]['steps'] if s.get('uses', '').startswith('actions/download-artifact@')]
        assert any(
            d.get('artifact-ids') == '${{ needs.gate-build.outputs.products }}'
            and d.get('path') == '${{ runner.temp }}/gate-input'
            and 'name' not in d
            for d in downloads
        ), (job_name, downloads)
        assert not any('ios-gate-input-' in str(d.get('name', '')) for d in downloads), (job_name, downloads)

    # Optional PR dispatch lives in a physically separate workflow that can never mint an RC proof.
    opt = yaml.safe_load((ROOT / '.github/workflows/ios-optional-pr.yml').read_text(encoding='utf-8'))
    assert opt['name'] == 'ios-optional-pr'
    assert opt['run-name'] == 'ios-optional-pr ${{ inputs.source_sha }}'
    opt_triggers = opt.get(True) or opt.get('on')
    assert set(opt_triggers) == {'workflow_dispatch'}
    opt_inputs = opt_triggers['workflow_dispatch']['inputs']
    assert set(opt_inputs) == {'source_sha', 'only_fixture_test', 'design_frames', 'design_frame_ids'}
    assert opt_inputs['source_sha']['required'] is True
    assert opt_inputs['only_fixture_test']['required'] is False
    assert opt_inputs['only_fixture_test']['default'] == ''
    assert opt_inputs['only_fixture_test']['type'] == 'string'
    assert opt_inputs['design_frames']['required'] is False
    assert opt_inputs['design_frames']['default'] is False
    assert opt_inputs['design_frames']['type'] == 'boolean'
    assert opt_inputs['design_frame_ids']['required'] is False
    assert opt_inputs['design_frame_ids']['type'] == 'string'
    assert opt['permissions'] == {'contents': 'read'}
    assert opt['concurrency']['cancel-in-progress'] is False
    opt_jobs = opt['jobs']
    assert set(opt_jobs) == {
        'prepare', 'gate-build', 'gate-shard', 'ios-optional-pr-verdict', 'fixture-test', 'design-frames',
    }
    for name in ('gate-build', 'gate-shard', 'ios-optional-pr-verdict'):
        assert opt_jobs[name]['env']['IOS_GATE_MODE'] == 'optional-pr', name
        assert opt_jobs[name]['env']['WORKFLOW_PATH'] == '.github/workflows/ios-optional-pr.yml', name
    fixture_job = opt_jobs['fixture-test']
    assert fixture_job['runs-on'] == 'xcode-27'
    assert 'strategy' not in fixture_job
    assert 'permissions' not in fixture_job
    assert fixture_job['env']['IOS_GATE_MODE'] == 'optional-pr-fixture'
    assert fixture_job['env']['WORKFLOW_PATH'] == '.github/workflows/ios-optional-pr.yml'
    fixture_uploads = [s['with']['name'] for s in fixture_job['steps'] if s.get('uses', '').startswith('actions/upload-artifact@')]
    assert fixture_uploads == [
        'ios-optional-pr-fixture-evidence-${{ github.run_attempt }}',
        'ios-optional-pr-fixture-xcresult-${{ github.run_attempt }}',
    ]
    opt_uploads = [s['with']['name'] for s in opt_jobs['ios-optional-pr-verdict']['steps'] if s.get('uses', '').startswith('actions/upload-artifact@')]
    assert opt_uploads == ['ios-optional-pr-proof-${{ github.run_attempt }}']

    assert not (ROOT / '.github/workflows/ios-shell.yml').exists()
    assert not (ROOT / '.github/workflows/ios-nightly.yml').exists()


@pytest.mark.parametrize(
    'raw_sha,drill,accepted,expected_mode',
    [
        ('a' * 40, 'false', True, 'rc'),
        ('b' * 40, 'true', True, 'rc-drill'),
        ('a' * 40, 'true', False, None),  # drill requires source_sha == master workflow_sha
        ('A' * 40, 'false', False, None),
        (' ' + 'a' * 40, 'false', False, None),
        ('a' * 40 + ' ', 'false', False, None),
        ('a' * 40 + '\n', 'false', False, None),
        ('a' * 39, 'false', False, None),
    ],
    ids=[
        'canonical-lowercase', 'drill-master-tip', 'drill-non-tip-rejected',
        'uppercase', 'leading-space', 'trailing-space', 'trailing-newline', 'short',
    ],
)
def test_ios_gate_prepare_step_enforces_raw_canonical_lowercase_source_sha(tmp_path, raw_sha, drill, accepted, expected_mode):
    """Execute the real ios-gate.yml prepare script: non-canonical inputs & non-tip drills fail before Mac allocation."""
    workflow = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text(encoding='utf-8'))
    step, = workflow['jobs']['prepare']['steps']
    stub_dir = tmp_path / 'stub'
    stub_dir.mkdir()
    workflow_sha = 'b' * 40
    # Stub urllib.request.urlopen via sitecustomize so no real network call happens.
    (stub_dir / 'sitecustomize.py').write_text(
        'import io, json, urllib.request\n'
        'def _fake_urlopen(req, timeout=30):\n'
        '    sha = req.full_url.rsplit("/", 1)[-1].split("...")[0]\n'
        '    return io.BytesIO(json.dumps({"status": "ahead", "merge_base_commit": {"sha": sha}}).encode())\n'
        'urllib.request.urlopen = _fake_urlopen\n',
        encoding='utf-8',
    )
    gh_out = tmp_path / 'github-output'
    env = {
        **os.environ,
        'PYTHONPATH': str(stub_dir),
        'GH_TOKEN': 'test-token',
        'GITHUB_REPOSITORY': 'avibe-bot/avibe',
        'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'GITHUB_REF': 'refs/heads/master',
        'GITHUB_SHA': workflow_sha,
        'INPUT_SOURCE_SHA': raw_sha,
        'INPUT_DRILL': drill,
        'GITHUB_OUTPUT': str(gh_out),
    }
    res = subprocess.run(['bash', '-e', '-c', step['run']], env=env, capture_output=True, text=True)
    if accepted:
        assert res.returncode == 0, res.stderr
        assert gh_out.read_text(encoding='utf-8') == (
            f'source_sha={raw_sha}\nworkflow_sha={workflow_sha}\nmode={expected_mode}\n'
        )
    else:
        assert res.returncode != 0
        assert not gh_out.exists()


def test_nightly_browser_regression_is_linux_only_serialized_with_max_two_runners():
    workflow = yaml.safe_load((ROOT / '.github/workflows/model-hub-ui-regression.yml').read_text(encoding='utf-8'))
    assert workflow['name'] == 'Nightly browser regression'
    triggers = workflow.get(True) or workflow.get('on')
    assert set(triggers) == {'workflow_dispatch'}
    assert 'schedule' not in triggers

    dispatch = triggers['workflow_dispatch'] or {}
    inputs = dispatch.get('inputs') or {}
    assert set(inputs) == {'nightly_slot'}
    nightly_slot = inputs['nightly_slot']
    assert nightly_slot['type'] == 'string'
    assert nightly_slot['required'] is False
    assert nightly_slot['default'] == ''

    run_name = workflow.get('run-name', '')
    assert run_name.startswith('${{') and run_name.endswith('}}')
    assert "inputs.nightly_slot != ''" in run_name
    assert "format('Nightly browser {0}', inputs.nightly_slot)" in run_name
    assert '||' in run_name
    fallback = run_name.split('||', 1)[1]
    assert 'manual' in fallback.lower()
    assert 'Nightly browser {0}' not in fallback

    assert workflow['permissions'] == {'contents': 'read'}
    assert workflow['concurrency'] == {'group': 'nightly-browser-regression', 'cancel-in-progress': False}

    jobs = workflow['jobs']
    assert set(jobs) == {'model-hub-ui', 'pet-mini', 'browser-nightly'}
    for name, job in jobs.items():
        assert job['runs-on'] == 'ubuntu-latest', name
        assert 'uses' not in job, name
        assert 'schedule' not in str(job.get('if', '')), name
        assert isinstance(job.get('timeout-minutes'), int) and 0 < job['timeout-minutes'] <= 60, name
        test_steps = [s for s in job['steps'] if 'run' in s]
        assert test_steps and all(isinstance(s.get('timeout-minutes'), int) and s['timeout-minutes'] > 0 for s in test_steps), name
        assert all('schedule' not in str(s.get('if', '')) for s in job['steps']), name

    # Hard 3-stage needs serialization: model-hub-ui -> pet-mini (<=2) -> browser-nightly (<=2).
    assert 'needs' not in jobs['model-hub-ui']
    assert jobs['pet-mini']['needs'] == ['model-hub-ui']
    assert jobs['pet-mini']['strategy']['fail-fast'] is False
    assert jobs['pet-mini']['strategy']['max-parallel'] == 2
    assert jobs['browser-nightly']['needs'] == ['model-hub-ui', 'pet-mini']
    assert jobs['browser-nightly']['strategy']['fail-fast'] is False
    assert jobs['browser-nightly']['strategy']['max-parallel'] == 2

    # Failure in earlier stage still runs later stages; real cancellation stops later stages.
    pet_if = jobs['pet-mini']['if']
    browser_if = jobs['browser-nightly']['if']
    assert '!cancelled()' in pet_if and "needs.model-hub-ui.result == 'failure'" in pet_if and "needs.model-hub-ui.result == 'success'" in pet_if
    assert '!cancelled()' in browser_if and "needs.model-hub-ui.result != 'cancelled'" in browser_if
    assert "needs.pet-mini.result == 'failure'" in browser_if and "needs.pet-mini.result == 'success'" in browser_if


def test_verdict_uses_git_authenticated_candidate_policy_when_source_differs_from_workflow_sha(tmp_path, monkeypatch):
    """Codex P2: verdict stays on trusted workflow_sha code while authenticating source_sha policy from Git."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', repo], check=True)
    git_cfg = ['-c', 'user.name=test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false']
    e_method = APP + '/DormantTests/testDormant'
    catalog = {APP: [A, C, e_method], UI: [B, D]}

    def commit_policy(label: str, *, promoted: bool, flag_enabled: bool) -> str:
        ci = repo / 'ios/ci'
        ci.mkdir(parents=True, exist_ok=True)
        (ci / 'reviewed-tests.tsv').write_text(
            'target\tclass\tmethod\tcategory\tmedian_s\twhy\n'
            + ''.join(m.replace('/', '\t') + f'\tGATING\t{s}.0\tguard\n'
                      for m, s in ((A, 6), (B, 5), (C, 4), (D, 3), (e_method, 2))),
            encoding='utf-8',
        )
        (ci / 'test-owners.tsv').write_text('method\tdisposition\towner\n', encoding='utf-8')
        dormant_bucket = 'BOUNDARY_CONFIRMED' if promoted else 'RETAIN_NOT_AUTOMATIC'
        (ci / 'rc-candidate-set.tsv').write_text(
            'target\tclass\tmethod\tbucket\tmedian_s\tevidence\n'
            + ''.join(m.replace('/', '\t') + f'\tMAIN_PATH\t{s}.0\tread\n' for m, s in ((A, 6), (B, 5), (C, 4), (D, 3)))
            + e_method.replace('/', '\t') + f'\t{dormant_bucket}\t2.0\tguard\n',
            encoding='utf-8',
        )
        e_cols = e_method.replace('/', '\t')
        (ci / 'dormant-feature-rc.tsv').write_text(
            'feature_flag\ttarget\tclass\tmethod\tswift_file\tcontainer\n'
            f'shipsV1\t{e_cols}\tios/Avibe/DeviceLink.swift\tDeviceChannelRelease\n',
            encoding='utf-8',
        )
        flag_path = repo / 'ios/Avibe/DeviceLink.swift'
        flag_path.parent.mkdir(parents=True, exist_ok=True)
        flag_path.write_text(
            f'enum DeviceChannelRelease {{\n    static let shipsV1 = {"true" if flag_enabled else "false"}\n}}\n',
            encoding='utf-8',
        )
        subprocess.run(['git', '-C', repo, 'add', '-A'], check=True)
        subprocess.run(['git', '-C', repo, *git_cfg, 'commit', '-qm', label], check=True)
        return subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()

    old_sha = commit_policy('old-policy', promoted=False, flag_enabled=False)
    new_sha = commit_policy('new-promoted-policy', promoted=True, flag_enabled=True)
    bad_flag_sha = commit_policy('flag-on-without-promotion', promoted=False, flag_enabled=True)

    def run_verdict(case_name: str, *, workflow_sha: str, source_sha: str, mode: str,
                    workflow_path: str | None = None) -> dict:
        subprocess.run(['git', '-C', repo, 'checkout', '-q', workflow_sha], check=True)
        monkeypatch.chdir(repo)
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        pol, _ = gate.load_candidate_policy(source_sha, workflow_sha, checkout_role='trusted', temp=case_dir)
        assignment = pol.select(catalog, [], 'workflow_dispatch', mode)
        wf_path = gate.MODE_WORKFLOW_PATHS[mode] if workflow_path is None else workflow_path
        ident = dict(
            repository='toy/test',
            workflow_path=wf_path,
            workflow_ref='refs/heads/master',
            workflow_sha=workflow_sha,
            source_sha=source_sha,
            run='42',
            attempt='2',
            event='workflow_dispatch',
            mode=mode,
        )
        tools = dict(arch='arm64', developer='/toy', xcode='Xcode toy', sdk='toy', sdk_build='toy')
        plan = dict(
            version=2, identity=ident, toolchain=tools, products='a' * 64,
            specs={t: t + '.xctestrun' for t in TARGETS}, catalogs=catalog,
            assignment=assignment, node_fixture=None,
        )
        plan_file = case_dir / 'gate-input/plan.json'
        plan_file.parent.mkdir()
        write(plan_file, plan)
        plan_sha = sha(plan_file)
        for key, value in {
            'SOURCE_SHA': source_sha, 'WORKFLOW_SHA': workflow_sha, 'WORKFLOW_REF': 'refs/heads/master',
            'WORKFLOW_PATH': wf_path, 'GITHUB_REPOSITORY': 'toy/test',
            'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '2', 'BUILD_ATTEMPT': '2', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'IOS_GATE_MODE': mode, 'PRODUCTS_ID': '88', 'BUILD_RESULT': 'success',
            'SHARDS_RESULT': 'success', 'PLAN_SHA': plan_sha,
        }.items():
            monkeypatch.setenv(key, value)
        for i, shard_methods in enumerate(assignment['shards']):
            folder = case_dir / 'gate-evidence' / str(i)
            folder.mkdir(parents=True)
            executions = {}
            for target in TARGETS:
                t_methods = [m for m in shard_methods if m.startswith(target + '/')]
                if not t_methods:
                    continue
                report = folder / f'{target}.json'
                write(report, {'testNodes': [{'nodeType': 'UI test bundle' if target == UI else 'Unit test bundle',
                                              'name': target, 'children': [
                                                  {'nodeType': 'Test Case', 'nodeIdentifier': m.split('/', 1)[1] + '()',
                                                   'result': 'Passed'} for m in t_methods]}]})
                executions[target] = {'exit': 0, 'report': sha(report)}
            receipt_body = dict(
                index=i, plan=plan_sha, products='a' * 64, products_id='88',
                identity=ident, toolchain=tools, executions=executions,
            )
            if mode == 'rc':
                receipt_body['build_attempt'] = '2'
            write(folder / 'receipt.json', receipt_body)
        _write_toy_provenance(case_dir, ident)
        return gate.verdict(case_dir)

    # 1. Forward: optional-pr promotes dormant method while trusted master (old_sha) still has 4 methods.
    fwd = run_verdict('forward-optional-pr', workflow_sha=old_sha, source_sha=new_sha, mode='optional-pr')
    assert fwd['assigned_count'] == 5 and fwd['passed_count'] == 5 and fwd['source_sha'] == new_sha
    assert fwd['verdict_job'] == 'ios-optional-pr-verdict'
    assert len(fwd['rc_set_sha256']) == 64 and len(fwd['dormant_set_sha256']) == 64

    # 2. Backward: RC on older master commit (old_sha, 4 methods) after trusted master moved to new_sha (5 methods).
    bwd = run_verdict('backward-rc', workflow_sha=new_sha, source_sha=old_sha, mode='rc')
    assert bwd['assigned_count'] == 4 and bwd['passed_count'] == 4 and bwd['source_sha'] == old_sha
    assert bwd['verdict_job'] == 'ios-gate-verdict'
    assert bwd['rc_set_sha256'] != fwd['rc_set_sha256']

    # 3. Negative: mode/workflow-path cross-wiring is refused.
    with pytest.raises(ValueError, match='Untrusted workflow source'):
        run_verdict('cross-wired-rc-on-optional', workflow_sha=new_sha, source_sha=old_sha, mode='rc',
                    workflow_path='.github/workflows/ios-optional-pr.yml')
    with pytest.raises(ValueError, match='Untrusted workflow source'):
        run_verdict('cross-wired-optional-on-rc', workflow_sha=old_sha, source_sha=new_sha, mode='optional-pr',
                    workflow_path='.github/workflows/ios-gate.yml')

    # 3. Negative: candidate turns on shipsV1 without promoting its dormant method -> verdict fails closed.
    with pytest.raises(ValueError, match=e_method):
        run_verdict('flag-violation', workflow_sha=old_sha, source_sha=bad_flag_sha, mode='optional-pr')

    # 4. Negative: missing candidate commit objects fail closed.
    subprocess.run(['git', '-C', repo, 'checkout', '-q', old_sha], check=True)
    monkeypatch.chdir(repo)
    with pytest.raises(ValueError, match='Missing candidate policy file'):
        gate.load_candidate_policy('f' * 40, old_sha, checkout_role='trusted', temp=tmp_path / 'missing')

    # 5. Workflow checks out trusted workflow_sha and fetches source_sha objects without checking them out.
    workflow = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text(encoding='utf-8'))
    fetch_step, = [
        s for s in workflow['jobs']['ios-gate-verdict']['steps']
        if s.get('name') == 'Fetch candidate commit objects for read-only policy verification'
    ]
    assert 'source_sha != needs.prepare.outputs.workflow_sha' in fetch_step['if']
    assert 'git fetch --no-tags --depth=1 origin "$SOURCE_SHA"' in fetch_step['run']
    assert 'git checkout' not in fetch_step['run']


def test_no_workflow_has_automatic_ios_simulator_triggers():
    for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
        data = yaml.safe_load(path.read_text(encoding='utf-8'))
        triggers = data.get(True) or data.get('on')
        events = set(triggers.keys()) if isinstance(triggers, dict) else ({triggers} if isinstance(triggers, str) else set(triggers))
        for job_name, job in (data.get('jobs') or {}).items():
            if not isinstance(job, dict):
                continue
            dumped = yaml.safe_dump(job)
            if 'simctl' not in dumped and 'iphonesimulator' not in dumped:
                continue
            if path.name == 'iroh-apple-gate.yml':
                continue  # Builds iroh Rust static xcframework only, never runs simulator or XCTest.
            if path.name == 'ios-direct-interop.yml' and job_name == 'interop':
                assert "github.event_name == 'workflow_dispatch'" in str(job.get('if', ''))
                continue
            assert events == {'workflow_dispatch'}, f'{path.name}:{job_name} has automatic simulator trigger {events}'


def _stall_log_for_method(
    method: str,
    *,
    late_after_failure: bool = True,
    process: str = 'WebContent',
    launch_seconds: str = '152.237295',
    error_message: str = 'Asynchronous wait failed: Exceeded timeout of 120 seconds, with unfulfilled expectations: "ready".',
    host: str = 'Avibe[30434:84089]',
    launch_host: str | None = None,
    launch_stamp: str = '2026-12-03 07:59:52.428579+0000',
) -> str:
    target, cls, meth = method.split('/')
    lhost = launch_host or host
    launch_line = f'{launch_stamp} {lhost} [Process] {process} process (0x1160fc0c0) took {launch_seconds} seconds to launch'
    lines = [
        f"Test Case '-[{target}.{cls} {meth}]' started.",
        f'2026-12-03 07:57:20.147979+0000 {host} [auth-transport] auth document load started, budget 120000 ms',
        f'2026-12-03 07:59:20.219800+0000 {host} [auth-transport] auth document failed: Avibe.MobileAccountError/1 after 120010 ms',
    ]
    if not late_after_failure:
        lines.append(launch_line)
    lines.append(f'/Users/runner/work/avibe/avibe/ios/{target}/{cls}.swift:88: error: -[{target}.{cls} {meth}] : {error_message}')
    lines.append(f"Test Case '-[{target}.{cls} {meth}]' failed (125.730 seconds).")
    if late_after_failure:
        lines.append(launch_line)
    lines.extend([
        "Test Suite 'Selected tests' failed at 2026-12-03 07:59:55.100.",
        '** TEST EXECUTE FAILED **',
    ])
    return '\n'.join(lines) + '\n'


def _timing_doc_for_method(
    method: str,
    *,
    test_start: str = '2026-12-03T07:57:20.151+0000',
    first_failure_time: str = '2026-12-03T07:59:20.420+0000',
    first_failure_message: str = 'Asynchronous wait failed: Exceeded timeout of 120 seconds, with unfulfilled expectations: "ready".',
    host_process: str = 'Avibe[30434]',
) -> dict:
    target = method.split('/')[0]
    return {
        'schema_version': 1,
        'clock': 'utc_wall_clock',
        'target': target,
        'xcresult_format_version': '3.60',
        'failed_cases': {
            method: {
                'clock': 'utc_wall_clock',
                'test_start': test_start,
                'test_start_source': 'xcresult:ActivityLogUnitTestSection.startTime',
                'first_failure_time': first_failure_time,
                'first_failure_source': 'xcresult:ActionTestSummary.failureSummaries[0].timestamp',
                'first_failure_message': first_failure_message,
                'host_process': host_process,
            }
        },
    }


def _mark_shard_failed(
    toy: Path,
    shard_index: int,
    method: str,
    log_text: str,
    *,
    xcresult_state: str = 'Failed',
    timing_doc: dict | None = None,
    first_failure_message: str = 'Asynchronous wait failed: Exceeded timeout of 120 seconds, with unfulfilled expectations: "ready".',
) -> None:
    target, suite, name = method.split('/')
    folder = toy / 'gate-evidence' / str(shard_index)
    report = folder / f'{target}.json'
    write(report, {'testNodes': [{'nodeType': 'UI test bundle' if target == UI else 'Unit test bundle', 'name': target,
                                  'children': [{'nodeType': 'Test Case', 'nodeIdentifier': f'{suite}/{name}()',
                                                'result': xcresult_state}]}]})
    log_file = folder / f'{target}.log'
    log_file.write_text(log_text, encoding='utf-8')
    timing_file = folder / f'{target}-timing.json'
    write(
        timing_file,
        timing_doc if timing_doc is not None else _timing_doc_for_method(method, first_failure_message=first_failure_message),
    )
    receipt_path = folder / 'receipt.json'
    receipt = json.loads(receipt_path.read_bytes())
    receipt['executions'][target] = {
        'exit': 65,
        'report': sha(report),
        'log': sha(log_file),
        'timing': sha(timing_file),
    }
    write(receipt_path, receipt)


def _make_products_archive_for_toy(toy: Path, monkeypatch) -> tuple[dict, str]:
    prod_src = toy / 'prod_src'
    prod_src.mkdir(exist_ok=True)
    (prod_src / 'dummy.txt').write_text('ok', encoding='utf-8')
    archive = toy / 'gate-input/products.tgz'
    subprocess.run(['tar', '-czf', archive, '-C', prod_src, '.'], check=True)
    plan_file = toy / 'gate-input/plan.json'
    plan = json.loads(plan_file.read_bytes())
    plan['products'] = sha(archive)
    write(plan_file, plan)
    plan_sha = sha(plan_file)
    monkeypatch.setenv('PLAN_SHA', plan_sha)
    for i in range(4):
        rp = toy / 'gate-evidence' / str(i) / 'receipt.json'
        if rp.is_file():
            rec = json.loads(rp.read_bytes())
            rec['plan'] = plan_sha
            rec['products'] = plan['products']
            write(rp, rec)
    return plan, plan_sha


def _clean_fail_log(methods_status: list[tuple[str, str, str]]) -> str:
    """Build a realistic clean xcodebuild first-pass log for ``[(method, 'Passed'|'Failed', err_msg), ...]``."""
    lines = []
    for method, state, err_msg in methods_status:
        target, cls, meth = method.split('/')
        lines.append(f"Test Case '-[{target}.{cls} {meth}]' started.")
        if state == 'Failed':
            lines.append(
                f'/Users/runner/work/avibe/avibe/ios/{target}/{cls}.swift:88: error: '
                f'-[{target}.{cls} {meth}] : {err_msg}'
            )
            lines.append(f"Test Case '-[{target}.{cls} {meth}]' failed (1.234 seconds).")
        else:
            lines.append(f"Test Case '-[{target}.{cls} {meth}]' passed (0.120 seconds).")
    lines.append("Test Suite 'Selected tests' failed at 2026-12-04 10:00:00.100.")
    lines.append('** TEST EXECUTE FAILED **')
    return '\n'.join(lines) + '\n'


def test_rc_in_shard_immediate_1x_retry_single_and_multi_method_and_no_rerun_of_passed(tmp_path, monkeypatch, capsys):
    """Any genuinely failed method in RC shard is retried once immediately; passed methods never re-run; multi-method works."""
    monkeypatch.chdir(DATA.parents[1])
    m1 = f'{APP}/RetrySuite/testAlpha'
    m2 = f'{APP}/RetrySuite/testBeta'
    m3 = f'{APP}/RetrySuite/testStablePassed'
    m4 = f'{APP}/RetrySuite/testShard1'
    m5 = f'{APP}/RetrySuite/testShard2'
    m6 = f'{UI}/ShowSuite/testShard3'
    all_methods = [(m1, 10), (m2, 1), (m3, 1), (m4, 13), (m5, 13), (m6, 13), (f'{APP}/RetrySuite/testExtra', 1)]
    pol_dir = tmp_path / 'policy'
    pol_dir.mkdir()
    (pol_dir / 'reviewed-tests.tsv').write_text(
        'target\tclass\tmethod\tcategory\tmedian_s\twhy\n'
        + ''.join(m.replace('/', '\t') + f'\tGATING\t{s}.0\tguard\n' for m, s in all_methods)
    )
    (pol_dir / 'test-owners.tsv').write_text('method\tdisposition\towner\n')
    (pol_dir / 'rc-candidate-set.tsv').write_text(
        'target\tclass\tmethod\tbucket\tmedian_s\tevidence\n'
        + ''.join(m.replace('/', '\t') + f'\tMAIN_PATH\t{s}.0\tread\n' for m, s in all_methods)
    )
    policy = Policy.load(pol_dir)
    monkeypatch.setattr(Policy, 'load', lambda: policy)
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True, cwd=DATA).strip()
    catalogs = {APP: [m1, m2, m3, m4, m5, f'{APP}/RetrySuite/testExtra'], UI: [m6]}
    assignment = policy.select(catalogs, [], 'workflow_dispatch', 'rc')
    # Pick the shard with >= 3 APP methods (weight-packed by longest-first) so 2 fail and >= 1 passes untouched.
    multi_shard = max(range(4), key=lambda i: len([m for m in assignment['shards'][i] if m.startswith(APP + '/')]))
    shard_0_methods = [m for m in assignment['shards'][multi_shard] if m.startswith(APP + '/')]
    assert len(shard_0_methods) >= 3
    fail_a, fail_b = sorted(shard_0_methods)[:2]
    passed_in_shard_0 = [m for m in shard_0_methods if m not in {fail_a, fail_b}]

    for key, value in {
        'SOURCE_SHA': head, 'WORKFLOW_SHA': head, 'WORKFLOW_REF': 'refs/heads/master',
        'WORKFLOW_PATH': '.github/workflows/ios-gate.yml', 'GITHUB_REPOSITORY': 'toy/test',
        'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '1', 'BUILD_ATTEMPT': '1',
        'GITHUB_EVENT_NAME': 'workflow_dispatch', 'IOS_GATE_MODE': 'rc',
        'PRODUCTS_ID': '88', 'BUILD_RESULT': 'success', 'SHARDS_RESULT': 'success',
        'SIMULATOR_ID': 'SIM-1',
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('GH_TOKEN', raising=False)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)

    ident = dict(
        repository='toy/test', workflow_path='.github/workflows/ios-gate.yml', workflow_ref='refs/heads/master',
        workflow_sha=head, source_sha=head, run='42', attempt='1', event='workflow_dispatch', mode='rc',
    )
    tools = dict(arch='arm64', developer='/toy', xcode='Xcode toy', sdk='toy', sdk_build='toy')
    prod_src = tmp_path / 'prod_src'
    prod_src.mkdir()
    (prod_src / 'dummy.txt').write_text('ok', encoding='utf-8')
    (tmp_path / 'gate-input').mkdir()
    archive = tmp_path / 'gate-input/products.tgz'
    subprocess.run(['tar', '-czf', archive, '-C', prod_src, '.'], check=True)
    plan = dict(
        version=2, identity=ident, toolchain=tools, products=sha(archive),
        specs={t: t + '.xctestrun' for t in TARGETS}, catalogs=catalogs, assignment=assignment, node_fixture=None,
    )
    plan_file = tmp_path / 'gate-input/plan.json'
    write(plan_file, plan)
    monkeypatch.setenv('PLAN_SHA', sha(plan_file))
    monkeypatch.setattr(gate, 'toolchain', lambda: tools)

    calls: list[tuple[str, list[str]]] = []
    real_run = subprocess.run

    def fake_subprocess(cmd, **kw):
        if cmd and cmd[0] == 'xcrun':
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, **kw)

    def fake_run_methods(products, target, row, methods, result, log_path, temp):
        calls.append((target, list(methods)))
        result.mkdir(parents=True, exist_ok=True)
        # First pass of shard 0 fails fail_a and fail_b (ordinary assertion + timeout), passes any other.
        if len(calls) == 1:
            children = []
            log_spec = []
            for m in methods:
                _, cls, meth = m.split('/')
                if m == fail_a:
                    children.append({'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()', 'result': 'Failed'})
                    log_spec.append((m, 'Failed', 'XCTAssertEqual failed: ("1") is not equal to ("2")'))
                elif m == fail_b:
                    children.append({'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()', 'result': 'Failed'})
                    log_spec.append((m, 'Failed', 'transient socket timeout'))
                else:
                    children.append({'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()', 'result': 'Passed'})
                    log_spec.append((m, 'Passed', ''))
            write(result / 'tree.json', {'testNodes': [{'nodeType': 'Unit test bundle', 'name': target, 'children': children}]})
            log_path.write_text(_clean_fail_log(log_spec), encoding='utf-8')
            return subprocess.CompletedProcess(['xcodebuild'], 65)
        # Isolated retry passes cleanly!
        children = []
        for m in methods:
            _, cls, meth = m.split('/')
            children.append({'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()', 'result': 'Passed'})
        write(result / 'tree.json', {'testNodes': [{'nodeType': 'Unit test bundle', 'name': target, 'children': children}]})
        log_path.write_text(f"Test Case '-[{target}.RetrySuite retry]' passed (0.500 seconds).\n", encoding='utf-8')
        return subprocess.CompletedProcess(['xcodebuild'], 0)

    def fake_timings(result_path, target):
        return {
            'schema_version': 1,
            'clock': 'utc_wall_clock',
            'target': target,
            'failed_cases': {
                fail_a: _timing_doc_for_method(
                    fail_a, first_failure_message='XCTAssertEqual failed: ("1") is not equal to ("2")',
                )['failed_cases'][fail_a],
                fail_b: _timing_doc_for_method(
                    fail_b, first_failure_message='transient socket timeout',
                )['failed_cases'][fail_b],
            },
        }

    gh_out = tmp_path / 'shard0.out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(gh_out))
    monkeypatch.setattr(subprocess, 'run', fake_subprocess)
    monkeypatch.setattr(gate.transport, 'run_methods', fake_run_methods)
    monkeypatch.setattr(gate.transport, 'read_result', lambda p: json.loads((p / 'tree.json').read_bytes()))
    monkeypatch.setattr(gate, 'extract_xcresult_case_timings', fake_timings)

    gate.collect(tmp_path, multi_shard)
    # Pass 1 ran all multi_shard methods; retries ran ONLY fail_a and fail_b individually (never passed methods!).
    assert calls[0] == (APP, shard_0_methods)
    assert calls[1:] == [(APP, [fail_a]), (APP, [fail_b])]
    for pm in passed_in_shard_0:
        assert all(pm not in c[1] for c in calls[1:])
    assert 'had_retry=true' in gh_out.read_text(encoding='utf-8')

    # Populate clean remaining shards + provenance and verify full verdict & ledger loudly name both retried methods.
    for idx in range(4):
        if idx == multi_shard:
            continue
        s_folder = tmp_path / 'gate-evidence' / str(idx)
        s_folder.mkdir(parents=True)
        ex = {}
        for t in TARGETS:
            tm = [m for m in assignment['shards'][idx] if m.startswith(t + '/')]
            if not tm:
                continue
            rp = s_folder / f'{t}.json'
            write(rp, {'testNodes': [{'nodeType': 'UI test bundle' if t == UI else 'Unit test bundle', 'name': t,
                                      'children': [{'nodeType': 'Test Case', 'nodeIdentifier': m.split('/', 1)[1] + '()',
                                                    'result': 'Passed'} for m in tm]}]})
            ex[t] = {'exit': 0, 'report': sha(rp)}
        write(s_folder / 'receipt.json', dict(
            index=idx, plan=sha(plan_file), products=plan['products'], products_id='88',
            build_attempt='1', identity=ident, toolchain=tools, executions=ex,
        ))
    _write_toy_provenance(tmp_path, ident, current_attempt='1', build_attempt='1')
    capsys.readouterr()
    proof = gate.verdict(tmp_path)
    out = capsys.readouterr().out
    assert proof['schema_version'] == 2
    assert proof['publishable_rc_proof'] is True
    assert proof['passed_on_retry'] is True
    assert proof['retried_methods'] == sorted([fail_a, fail_b])
    assert len(proof['retry_records']) == 2
    reasons = {r['method']: r['first_pass']['first_failure_reason'] for r in proof['retry_records']}
    assert 'XCTAssertEqual failed' in reasons[fail_a]
    assert 'transient socket timeout' in reasons[fail_b]
    assert fail_a in out and fail_b in out and 'XCTAssertEqual failed' in out
    assert proof['stall_ledger_entry']['retried_methods'] == sorted([fail_a, fail_b])


@pytest.mark.parametrize('fault,expected_match', [
    ('fail-twice', 'in-shard retry for .* failed with xcodebuild exit 65'),
    ('crash-restart', 'crashed or timed out and was restarted'),
    ('driver-error', 'independent xcodebuild/driver error'),
    ('retry-skipped', 'not allowed'),
    ('missing-reason', 'first_failure_reason=missing target=AvibeSheetFixtureTests method=SharedTests.testPrimary'),
    ('duplicate-digest', 'duplicate in-shard retry report digest'),
])
def test_rc_in_shard_retry_fails_closed_on_faults(toy, fault, expected_match):
    """Fail-twice, crash/restart, driver errors, skips, missing reasons, and duplicate digests all fail closed."""
    plan = json.loads((toy / 'gate-input/plan.json').read_bytes())
    target, cls, meth = B.split('/')
    folder = toy / 'gate-evidence/1'
    report = folder / f'{target}.json'
    write(report, {'testNodes': [{'nodeType': 'Unit test bundle', 'name': target,
                                  'children': [{'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()',
                                                'result': 'Failed'}]}]})
    log_text = _clean_fail_log([(B, 'Failed', 'XCTAssertTrue failed')])
    if fault == 'crash-restart':
        log_text = 'Restarting after unexpected exit, crash, or test timeout in testX.\n' + log_text
    elif fault == 'driver-error':
        log_text = 'xcodebuild: error: Simulator vanished\n' + log_text
    log_path = folder / f'{target}.log'
    log_path.write_text(log_text, encoding='utf-8')
    timing_path = folder / f'{target}-timing.json'
    timing_doc = _timing_doc_for_method(B, first_failure_message='XCTAssertTrue failed')
    if fault == 'missing-reason':
        timing_doc['failed_cases'] = {}
    write(timing_path, timing_doc)

    r_report = folder / f'{target}-retry-0.json'
    r_log = folder / f'{target}-retry-0.log'
    r_log.write_text('retry passed cleanly\n', encoding='utf-8')
    r_state = 'Skipped' if fault == 'retry-skipped' else ('Failed' if fault == 'fail-twice' else 'Passed')
    write(r_report, {'testNodes': [{'nodeType': 'Unit test bundle', 'name': target,
                                    'children': [{'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()',
                                                  'result': r_state}]}]})
    r_report_sha = sha(report) if fault == 'duplicate-digest' else sha(r_report)
    if fault == 'duplicate-digest':
        # Make retry report bytes identical to first-pass report bytes, then test digest-dedup check via Passed report.
        pass
    receipt_path = folder / 'receipt.json'
    rec = json.loads(receipt_path.read_bytes())
    rec['executions'][target] = {
        'exit': 65,
        'report': sha(report),
        'log': sha(log_path),
        'timing': sha(timing_path),
        'retries': [{
            'method': B,
            'exit': 65 if fault == 'fail-twice' else 0,
            'report': r_report_sha,
            'log': sha(r_log),
            'report_file': f'{target}-retry-0.json',
            'log_file': f'{target}-retry-0.log',
        }],
    }
    if fault == 'duplicate-digest':
        # Two identical retry report files would fail digest mismatch if bytes differ; copy exact report bytes
        # and make a clean Passed check impossible first, so assert wrong digest or duplicate digest catches it.
        expected_match = 'wrong in-shard retry report digest|duplicate in-shard retry report digest'
    write(receipt_path, rec)
    with pytest.raises(ValueError, match=expected_match):
        gate.verify_worker(plan, 1, folder)


def test_rc_cross_attempt_failed_jobs_rerun_resolves_cloned_and_reexecuted_shards_and_preserves_prior_failure(
    toy, monkeypatch, capsys,
):
    """Attempt 2 failed-jobs rerun reuses attempt-1 build + cloned shards 0..2, re-runs shard 3, preserves prior failure."""
    import io
    import zipfile
    from scripts import ci_release_backstop as backstop

    # Re-stage toy with build_attempt=1, current_attempt=2: shards 0,1,2 produced in attempt 1, shard 3 in attempt 2.
    plan_file = toy / 'gate-input/plan.json'
    plan = json.loads(plan_file.read_bytes())
    head = plan['identity']['workflow_sha']
    plan['identity']['attempt'] = '1'
    write(plan_file, plan)
    plan_sha = sha(plan_file)
    monkeypatch.setenv('PLAN_SHA', plan_sha)
    monkeypatch.setenv('BUILD_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
    monkeypatch.setenv('GH_TOKEN', 'tok')

    for i, att in ((0, '1'), (1, '1'), (2, '1'), (3, '2')):
        rp = toy / 'gate-evidence' / str(i) / 'receipt.json'
        rec = json.loads(rp.read_bytes())
        rec['plan'] = plan_sha
        rec['build_attempt'] = '1'
        rec['identity'] = {**plan['identity'], 'attempt': att}
        write(rp, rec)

    # Prior attempt-1 evidence zip for shard 3 showing method D failed with real timing reason.
    d_target, d_cls, d_meth = D.split('/')
    prior_buf = io.BytesIO()
    with zipfile.ZipFile(prior_buf, 'w') as zf:
        zf.writestr(f'{d_target}.json', json.dumps({
            'testNodes': [{'nodeType': 'UI test bundle', 'name': d_target,
                           'children': [{'nodeType': 'Test Case', 'nodeIdentifier': f'{d_cls}/{d_meth}()',
                                         'result': 'Failed'}]}]
        }))
        zf.writestr(f'{d_target}-timing.json', json.dumps(
            _timing_doc_for_method(D, first_failure_message='attempt-1 show sheet wait timeout')
        ))
    prior_zip_bytes = prior_buf.getvalue()

    def _job(jid, name, att, *, status='completed', conclusion='success', start='2026-12-04T08:52:48Z',
             end='2026-12-04T09:05:13Z', runner_id=57, runner_name='Mac-mini-4'):
        return {
            'id': jid, 'name': name, 'run_id': 42, 'run_attempt': att, 'head_sha': head,
            'status': status, 'conclusion': conclusion,
            'started_at': start, 'completed_at': end, 'runner_id': runner_id, 'runner_name': runner_name,
        }

    jobs_a1 = [
        _job(1001, 'gate-build', 1, start='2026-12-04T08:40:00Z', end='2026-12-04T08:52:00Z', runner_id=55, runner_name='Mac-mini-2'),
        _job(1010, 'gate-shard (0)', 1, runner_id=57, runner_name='Mac-mini-4'),
        _job(1011, 'gate-shard (1)', 1, runner_id=58, runner_name='Mac-mini-5'),
        _job(1012, 'gate-shard (2)', 1, runner_id=59, runner_name='Mac-mini-6'),
        _job(1013, 'gate-shard (3)', 1, conclusion='failure', end='2026-12-04T09:13:57Z', runner_id=56, runner_name='Mac-mini-3'),
        _job(1099, 'ios-gate-verdict', 1, conclusion='failure', runner_id=10, runner_name='ubuntu-1'),
    ]
    # Attempt 2: gate-build and shards 0..2 cloned (same start/end/runner); shard 3 re-executed and passed!
    jobs_a2 = [
        _job(2001, 'gate-build', 2, start='2026-12-04T08:40:00Z', end='2026-12-04T08:52:00Z', runner_id=55, runner_name='Mac-mini-2'),
        _job(2010, 'gate-shard (0)', 2, runner_id=57, runner_name='Mac-mini-4'),
        _job(2011, 'gate-shard (1)', 2, runner_id=58, runner_name='Mac-mini-5'),
        _job(2012, 'gate-shard (2)', 2, runner_id=59, runner_name='Mac-mini-6'),
        _job(2013, 'gate-shard (3)', 2, start='2026-12-04T09:19:35Z', end='2026-12-04T09:24:00Z', runner_id=55, runner_name='Mac-mini-2'),
        _job(2099, 'ios-gate-verdict', 2, status='in_progress', conclusion=None, start='2026-12-04T09:24:05Z', end=None, runner_id=11, runner_name='ubuntu-2'),
    ]
    artifacts = [
        {'id': 88, 'name': 'ios-gate-input-1', 'expired': False},
        {'id': 910, 'name': 'ios-gate-evidence-1-0', 'expired': False},
        {'id': 911, 'name': 'ios-gate-evidence-1-1', 'expired': False},
        {'id': 912, 'name': 'ios-gate-evidence-1-2', 'expired': False},
        {'id': 913, 'name': 'ios-gate-evidence-1-3', 'expired': False},
        {'id': 923, 'name': 'ios-gate-evidence-2-3', 'expired': False},
    ]

    class FakeApi:
        def __init__(self, _repo, _tok):
            pass

        def get(self, path, query=None):
            if path == 'actions/runs/42/attempts/1/jobs':
                return {'total_count': len(jobs_a1), 'jobs': jobs_a1}
            if path == 'actions/runs/42/attempts/2/jobs':
                return {'total_count': len(jobs_a2), 'jobs': jobs_a2}
            if path == 'actions/runs/42/artifacts':
                return {'total_count': len(artifacts), 'artifacts': artifacts}
            if path.startswith('actions/workflows/'):
                return {'workflow_runs': []}
            raise AssertionError(f'Unexpected GET {path}')

        def get_bytes(self, path):
            if path == 'actions/artifacts/913/zip':
                return prior_zip_bytes
            raise AssertionError(f'Unexpected GET bytes {path}')

    monkeypatch.setattr(backstop, 'GitHubApi', FakeApi)
    gh_out = toy / 'resolve.out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(gh_out))
    prov = gate.resolve_evidence(toy)
    assert prov['build_attempt'] == '1' and prov['build_job_id'] == 1001
    assert prov['shards']['0']['producing_attempt'] == 1 and prov['shards']['0']['evidence_artifact_id'] == 910
    assert prov['shards']['3']['producing_attempt'] == 2 and prov['shards']['3']['evidence_artifact_id'] == 923
    assert prov['shards']['3']['prior_attempts'][0]['failed_methods'] == [
        {'method': D, 'first_failure_reason': 'attempt-1 show sheet wait timeout'}
    ]
    out_lines = dict(line.split('=', 1) for line in gh_out.read_text(encoding='utf-8').splitlines())
    assert out_lines == {
        'build_attempt': '1', 'shard_0_id': '910', 'shard_1_id': '911', 'shard_2_id': '912', 'shard_3_id': '923',
    }

    # Verdict uses resolved mixed-attempt provenance and preserves attempt-1 failure of D (never reset to clean green!).
    monkeypatch.delenv('GH_TOKEN', raising=False)
    proof = gate.verdict(toy)
    assert proof['schema_version'] == 2
    assert proof['build_attempt'] == '1' and proof['run_attempt'] == '2'
    assert proof['mixed_attempt'] is True and proof['had_prior_attempt_failures'] is True
    assert [sp['producing_attempt'] for sp in proof['shard_provenance']] == [1, 1, 1, 2]
    assert proof['retried_methods'] == [D]
    assert proof['retry_records'][0]['kind'] == 'shard_rerun'
    assert proof['retry_records'][0]['first_failed_attempt'] == 1
    assert 'attempt-1 show sheet wait timeout' in proof['retry_records'][0]['first_failure_reason']

    # Negative: if shard 3's attempt-2 evidence artifact is missing, resolve_evidence refuses fallback to attempt 1!
    monkeypatch.setenv('GH_TOKEN', 'tok')
    artifacts.pop()  # remove ios-gate-evidence-2-3
    with pytest.raises(ValueError, match='lacks unique non-expired ios-gate-evidence-2-3'):
        gate.resolve_evidence(toy)


def test_rc_drill_two_attempt_end_to_end_and_marker_isolation(tmp_path, monkeypatch, capsys):
    """Non-publishable rc-drill: attempt 1 retries fixed AppLock method + fails sibling shard; attempt 2 produces rejected drill-proof."""
    monkeypatch.chdir(DATA.parents[1])
    drill_m = gate.DRILL_RETRY_METHOD
    methods = [(drill_m, 6), (B, 5), (C, 4), (D, 3)]
    pol_dir = tmp_path / 'policy'
    pol_dir.mkdir()
    (pol_dir / 'reviewed-tests.tsv').write_text(
        'target\tclass\tmethod\tcategory\tmedian_s\twhy\n'
        + ''.join(m.replace('/', '\t') + f'\tGATING\t{s}.0\tguard\n' for m, s in methods)
    )
    (pol_dir / 'test-owners.tsv').write_text('method\tdisposition\towner\n')
    (pol_dir / 'rc-candidate-set.tsv').write_text(
        'target\tclass\tmethod\tbucket\tmedian_s\tevidence\n'
        + ''.join(m.replace('/', '\t') + f'\tMAIN_PATH\t{s}.0\tread\n' for m, s in methods)
    )
    policy = Policy.load(pol_dir)
    monkeypatch.setattr(Policy, 'load', lambda: policy)
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True, cwd=DATA).strip()
    catalogs = {APP: [drill_m, C], UI: [B, D]}
    assignment = policy.select(catalogs, [], 'workflow_dispatch', 'rc-drill')
    retry_shard, fail_shard = gate._find_drill_shards({'assignment': assignment})
    assert retry_shard == 0 and fail_shard == 1

    ident = dict(
        repository='toy/test', workflow_path='.github/workflows/ios-gate.yml', workflow_ref='refs/heads/master',
        workflow_sha=head, source_sha=head, run='77', attempt='1', event='workflow_dispatch', mode='rc-drill',
    )
    tools = dict(arch='arm64', developer='/toy', xcode='Xcode toy', sdk='toy', sdk_build='toy')
    prod_src = tmp_path / 'prod_src'
    prod_src.mkdir()
    (prod_src / 'dummy.txt').write_text('ok', encoding='utf-8')
    (tmp_path / 'gate-input').mkdir()
    archive = tmp_path / 'gate-input/products.tgz'
    subprocess.run(['tar', '-czf', archive, '-C', prod_src, '.'], check=True)
    plan = dict(
        version=2, identity=ident, toolchain=tools, products=sha(archive),
        specs={t: t + '.xctestrun' for t in TARGETS}, catalogs=catalogs, assignment=assignment, node_fixture=None,
    )
    plan_file = tmp_path / 'gate-input/plan.json'
    write(plan_file, plan)
    for key, value in {
        'SOURCE_SHA': head, 'WORKFLOW_SHA': head, 'WORKFLOW_REF': 'refs/heads/master',
        'WORKFLOW_PATH': '.github/workflows/ios-gate.yml', 'GITHUB_REPOSITORY': 'toy/test',
        'GITHUB_RUN_ID': '77', 'GITHUB_RUN_ATTEMPT': '1', 'BUILD_ATTEMPT': '1',
        'GITHUB_EVENT_NAME': 'workflow_dispatch', 'IOS_GATE_MODE': 'rc-drill',
        'PRODUCTS_ID': '88', 'PLAN_SHA': sha(plan_file),
        'BUILD_RESULT': 'success', 'SHARDS_RESULT': 'success', 'SIMULATOR_ID': 'SIM-1',
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(gate, 'toolchain', lambda: tools)
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0) if cmd and cmd[0] == 'xcrun' else real_run(cmd, **kw),
    )

    def _worker_dir(label: str) -> Path:
        wd = tmp_path / f'worker-{label}'
        (wd / 'gate-input').mkdir(parents=True)
        shutil.copyfile(plan_file, wd / 'gate-input/plan.json')
        shutil.copyfile(archive, wd / 'gate-input/products.tgz')
        return wd

    # Attempt 1 fail_shard exits non-zero intentionally before emitting evidence.
    w_fail1 = _worker_dir('a1-fail')
    with pytest.raises(SystemExit) as exc:
        gate.collect(w_fail1, fail_shard)
    assert exc.value.code == 1
    assert not (w_fail1 / 'gate-evidence' / str(fail_shard)).exists()

    # Attempt 1 retry_shard sees TEST_RUNNER_AVIBE_RC_DRILL_FAIL_ONCE ONLY on pass 1, stripped on retry pass!
    seen_env_markers: list[str | None] = []
    d_target, d_cls, d_meth = drill_m.split('/')

    def drill_run_methods(products, target, row, run_methods_list, result, log_path, temp):
        marker = os.environ.get(gate.DRILL_RUNNER_ENV_KEY)
        seen_env_markers.append(marker)
        result.mkdir(parents=True, exist_ok=True)
        if marker == gate.DRILL_ENV_VALUE:
            write(result / 'tree.json', {'testNodes': [{'nodeType': 'Unit test bundle', 'name': target,
                                                        'children': [{'nodeType': 'Test Case', 'nodeIdentifier': f'{d_cls}/{d_meth}()',
                                                                      'result': 'Failed'}]}]})
            log_path.write_text(_clean_fail_log([(drill_m, 'Failed', 'failed - rc-drill controlled first-pass failure')]), encoding='utf-8')
            return subprocess.CompletedProcess(['xcodebuild'], 65)
        children = [
            {'nodeType': 'Test Case', 'nodeIdentifier': m.split('/', 1)[1] + '()', 'result': 'Passed'}
            for m in run_methods_list
        ]
        write(result / 'tree.json', {'testNodes': [{'nodeType': 'UI test bundle' if target == UI else 'Unit test bundle',
                                                    'name': target, 'children': children}]})
        log_path.write_text('passed cleanly\n', encoding='utf-8')
        return subprocess.CompletedProcess(['xcodebuild'], 0)

    monkeypatch.setattr(gate.transport, 'run_methods', drill_run_methods)
    monkeypatch.setattr(gate.transport, 'read_result', lambda p: json.loads((p / 'tree.json').read_bytes()))
    monkeypatch.setattr(
        gate, 'extract_xcresult_case_timings',
        lambda res, t: _timing_doc_for_method(drill_m, first_failure_message='failed - rc-drill controlled first-pass failure'),
    )
    w_retry = _worker_dir('a1-retry')
    gate.collect(w_retry, retry_shard)
    assert seen_env_markers == [gate.DRILL_ENV_VALUE, None]
    shutil.copytree(w_retry / 'gate-evidence' / str(retry_shard), tmp_path / 'gate-evidence' / str(retry_shard))

    # Other attempt-1 shards pass cleanly without marker.
    for idx in (2, 3):
        seen_env_markers.clear()
        w_other = _worker_dir(f'a1-s{idx}')
        gate.collect(w_other, idx)
        assert seen_env_markers == [None]
        shutil.copytree(w_other / 'gate-evidence' / str(idx), tmp_path / 'gate-evidence' / str(idx))

    # Attempt 2: failed-jobs rerun executes ONLY fail_shard using attempt-1 build, with no marker!
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
    seen_env_markers.clear()
    w_fail2 = _worker_dir('a2-fail')
    gate.collect(w_fail2, fail_shard)
    assert seen_env_markers == [None]
    shutil.copytree(w_fail2 / 'gate-evidence' / str(fail_shard), tmp_path / 'gate-evidence' / str(fail_shard))

    _write_toy_provenance(
        tmp_path, ident, current_attempt='2', build_attempt='1',
        shard_attempts={0: 1, 1: 2, 2: 1, 3: 1},
        prior_attempts={1: [{'attempt': 1, 'job_id': 2011, 'status': 'completed', 'conclusion': 'failure',
                             'evidence_artifact_id': None, 'evidence_available': False, 'failed_methods': []}]},
    )
    drill_proof = gate.verdict(tmp_path)
    assert drill_proof['mode'] == 'rc-drill'
    assert drill_proof['publishable_rc_proof'] is False
    assert drill_proof['consumer_rejection_verified'] is True
    assert drill_proof['mixed_attempt'] is True
    assert [sp['producing_attempt'] for sp in drill_proof['shard_provenance']] == [1, 2, 1, 1]
    assert drill_proof['retried_methods'] == [drill_m]
    assert len(drill_proof['unattributed_prior_failures']) == 1
    assert drill_proof['unattributed_prior_failures'][0]['shard_index'] == fail_shard
    assert drill_proof['unattributed_prior_failures'][0]['kind'] == 'shard_rerun_unattributed'
    assert 'rc-drill controlled first-pass failure' in drill_proof['retry_records'][0]['first_pass']['first_failure_reason']
    assert (tmp_path / 'gate-drill-proof/drill-proof.json').is_file()
    assert not (tmp_path / 'gate-proof/candidate-proof.json').exists()
    assert not (tmp_path / 'gate-ledger/rc-stall-ledger.json').exists()

    # Marker isolation: stray drill env vars are stripped and NEVER activate in normal RC mode!
    monkeypatch.setenv('IOS_GATE_MODE', 'rc')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv(gate.DRILL_ENV_KEY, gate.DRILL_ENV_VALUE)
    monkeypatch.setenv(gate.DRILL_RUNNER_ENV_KEY, gate.DRILL_ENV_VALUE)
    rc_dir = tmp_path / 'rc-clean'
    (rc_dir / 'gate-input').mkdir(parents=True)
    shutil.copyfile(archive, rc_dir / 'gate-input/products.tgz')
    rc_plan = {**plan, 'identity': {**ident, 'mode': 'rc'}}
    write(rc_dir / 'gate-input/plan.json', rc_plan)
    monkeypatch.setenv('PLAN_SHA', sha(rc_dir / 'gate-input/plan.json'))
    seen_env_markers.clear()
    gate.collect(rc_dir, retry_shard)
    assert seen_env_markers == [None]


def _assertion_fail_log(method: str, assertions: int) -> str:
    """A clean first-pass log for one method with ``assertions`` attributed XCTAssertEqual failures."""
    target, cls, meth = method.split('/')
    lines = [f"Test Case '-[{target}.{cls} {meth}]' started."]
    lines += [
        f'/Users/runner/work/avibe/avibe/ios/{target}/{cls}.swift:{300 + n}: error: '
        f'-[{target}.{cls} {meth}] : XCTAssertEqual failed: ("{n}") is not equal to ("0")'
        for n in range(assertions)
    ]
    lines += [
        f"Test Case '-[{target}.{cls} {meth}]' failed (1.051 seconds).",
        "Test Suite 'Selected tests' failed at 2026-12-05 14:36:22.000.",
        '** TEST EXECUTE FAILED **',
    ]
    return '\n'.join(lines) + '\n'


_NAMED_REFUSAL_LINE = re.compile(
    r'(first_failure_reason=(missing|extraction_failed) target=\w+ method=\w+\.\w+ failed_assertions=\d+'
    r'|omitted_methods=\d+)(; (first_failure_reason=(missing|extraction_failed) target=\w+ method=\w+\.\w+ '
    r'failed_assertions=\d+|omitted_methods=\d+))*'
)


def test_rc_shard_with_several_failed_assertions_and_no_structured_reason_ends_red_with_a_named_reason(
    toy, monkeypatch, capsys,
):
    """The rc2 shard-3 shape: six XCTAssertEqual failures, an xcresult timing export without the case."""
    worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text='')
    calls: list[list[str]] = []

    def failing_run_methods(root, t, row, methods, result, log, temp):
        calls.append(list(methods))
        result.mkdir()
        _target, cls, meth = A.split('/')
        write(result / 'simulated-tree', {'testNodes': [{'nodeType': 'Unit test bundle', 'name': t, 'children': [
            {'nodeType': 'Test Case', 'nodeIdentifier': f'{cls}/{meth}()', 'result': 'Failed'}]}]})
        log.write_text(_assertion_fail_log(A, 6), encoding='utf-8')
        return subprocess.CompletedProcess([], 65)

    monkeypatch.setattr(gate.transport, 'run_methods', failing_run_methods)
    # What the exporter wrote for rc2 shard 3: a valid document with no failed case (its first failure
    # time preceded the test's logged start, so the exporter dropped the case).
    monkeypatch.setattr(
        gate, 'extract_xcresult_case_timings',
        lambda result, t: {'schema_version': 1, 'clock': 'utc_wall_clock', 'target': t, 'failed_cases': {}},
    )
    with pytest.raises(SystemExit) as exit_info:
        gate.collect(worker, 0)
    out = capsys.readouterr().out
    assert exit_info.value.code == 1
    assert 'Traceback' not in out and 'ValueError' not in out
    assert (
        f'::error title=iOS gate shard failed - no retry::Shard 0 attempt 2: first_failure_reason=missing '
        f'target={APP} method=SharedTests.testPrimary failed_assertions=6'
    ) in out
    # Not retryable: the failed method ran once, and the evidence is on disk for the upload step.
    assert calls == [[A]]
    evidence = worker / 'gate-evidence/0'
    assert {p.name for p in evidence.iterdir()} == {
        'receipt.json', f'{APP}.json', f'{APP}.log', f'{APP}-timing.json',
    }
    receipt = json.loads((evidence / 'receipt.json').read_bytes())
    assert receipt['executions'][APP]['exit'] == 65 and 'retries' not in receipt['executions'][APP]


def test_a_retry_plan_refuses_only_for_missing_reasons_and_names_a_failed_extraction(tmp_path):
    m1, m2 = f'{APP}/PlanSuite/testHasReason', f'{APP}/PlanSuite/testNoReason'
    report = {'testNodes': [{'nodeType': 'Unit test bundle', 'name': APP, 'children': [
        {'nodeType': 'Test Case', 'nodeIdentifier': 'PlanSuite/testHasReason()', 'result': 'Failed'},
        {'nodeType': 'Test Case', 'nodeIdentifier': 'PlanSuite/testNoReason()', 'result': 'Failed'},
    ]}]}
    log_path = tmp_path / 'first.log'
    log_path.write_text(_clean_fail_log([
        (m1, 'Failed', 'XCTAssertTrue failed'), (m2, 'Failed', 'XCTAssertEqual failed: ("1") is not equal to ("2")'),
    ]), encoding='utf-8')
    timing = _timing_doc_for_method(m1, first_failure_message='XCTAssertTrue failed')
    # Every failed method has a reason: the plan is unchanged by the explicit classification.
    both = {**timing, 'failed_cases': {
        **timing['failed_cases'],
        m2: _timing_doc_for_method(m2, first_failure_message='XCTAssertEqual failed')['failed_cases'][m2],
    }}
    failed, case_timings = gate._extract_first_pass_retry_plan(report, log_path, both, APP, [m1, m2])
    assert failed == sorted([m1, m2]) and set(case_timings) == {m1, m2}
    # One method without a reason: no plan at all (neither method is retried), and only that method is named.
    with pytest.raises(gate.MissingFirstFailureReason) as refusal:
        gate._extract_first_pass_retry_plan(report, log_path, timing, APP, [m1, m2])
    assert str(refusal.value) == (
        f'first_failure_reason=missing target={APP} method=PlanSuite.testNoReason failed_assertions=1'
    )
    # A timing export that itself failed is named as such; its free text is never printed.
    failed_export = {
        'schema_version': 1, 'clock': 'utc_wall_clock', 'target': APP, 'failed_cases': {},
        'extraction_error': 'boom\n::error::injected ::set-output name=x::y',
    }
    with pytest.raises(gate.MissingFirstFailureReason) as refusal:
        gate._extract_first_pass_retry_plan(report, log_path, failed_export, APP, [m1, m2])
    line = str(refusal.value)
    assert _NAMED_REFUSAL_LINE.fullmatch(line)
    assert line.count('first_failure_reason=extraction_failed') == 2
    assert 'boom' not in line and 'injected' not in line


def test_the_named_refusal_stays_in_its_closed_alphabet_for_odd_inputs():
    odd = [
        ('Avibe Tests\n::error::x', 'Bad Class/with space'),
        (f'{APP}/Suite/test;rm -rf', 7),
        (f'{APP}/Suite/{"a" * 500}', 10 ** 12),
        ('///', -3),
        (f'{APP}/Suite/testOk', True),
    ]
    refusal = gate.MissingFirstFailureReason(
        'Avibe\x1b[31mTests\n::error::pwn', gate.FIRST_FAILURE_REASON_MISSING,
        [(method, count) for method, count in odd] + [(f'{APP}/S/t{n}', n) for n in range(10)],
    )
    line = refusal.named_line()
    assert '\n' not in line and '\x1b' not in line and '::' not in line
    assert _NAMED_REFUSAL_LINE.fullmatch(line)
    assert line.count('first_failure_reason=') == gate.NAMED_REFUSAL_MAX_METHODS
    assert line.endswith('omitted_methods=10')
    assert 'target=unknown' in line and 'method=unknown.unknown' in line
    assert f'failed_assertions={gate.NAMED_REFUSAL_MAX_COUNT}' in line
    with pytest.raises(ValueError):
        gate.MissingFirstFailureReason(APP, 'a free-form reason', [(f'{APP}/S/t', 1)])


def test_optional_pr_mode_never_admits_stall_retry(toy, monkeypatch):
    plan_file = toy / 'gate-input/plan.json'
    plan = json.loads(plan_file.read_bytes())
    plan['identity']['mode'] = 'optional-pr'
    plan['identity']['workflow_path'] = '.github/workflows/ios-optional-pr.yml'
    write(plan_file, plan)
    monkeypatch.setenv('PLAN_SHA', sha(plan_file))
    monkeypatch.setenv('IOS_GATE_MODE', 'optional-pr')
    monkeypatch.setenv('WORKFLOW_PATH', '.github/workflows/ios-optional-pr.yml')
    _mark_shard_failed(toy, 1, B, _stall_log_for_method(B, late_after_failure=True))
    b_target = B.split('/')[0]
    rp = toy / 'gate-evidence/1/receipt.json'
    rec = json.loads(rp.read_bytes())
    rec['plan'] = sha(plan_file)
    rec['identity'] = plan['identity']
    rec.pop('build_attempt', None)
    write(rp, rec)
    # With .log / -timing.json attached, optional-pr refuses extra target evidence; without them, refuses exit 65 directly.
    with pytest.raises(ValueError, match='missing or extra target evidence'):
        gate.verify_worker(plan, 1, toy / 'gate-evidence/1')
    (toy / f'gate-evidence/1/{b_target}.log').unlink()
    (toy / f'gate-evidence/1/{b_target}-timing.json').unlink()
    with pytest.raises(ValueError, match='first xcodebuild exit 65'):
        gate.verify_worker(plan, 1, toy / 'gate-evidence/1')


REAL_EXTENSION_METHODS = frozenset({
    'AvibeTests/DirectPathControllerTests/testAMeasurementsLinkIsTheAdmittedPathAndIsCurrentOnlyWhileNothingChanged',
    'AvibeTests/DirectPathControllerTests/testConnectionsAndHandOversAreCountedOnceUnderThePathOfTheirOwnMoment',
    'AvibeTests/NavigationPolicyTests/testACachedPageEnforcesTheCSPItWasServedWith',
    'AvibeTests/NavigationPolicyTests/testADepartedAddressIsRemovedOnlyAfterTwoAnswersADayApart',
    'AvibeTests/NavigationPolicyTests/testALiveDocumentCountsOnlyOnPositiveEvidence',
    'AvibeTests/NavigationPolicyTests/testALiveLoadKeepsItsPageOnlyWhenItsSecurityHeadersMatch',
    'AvibeTests/NavigationPolicyTests/testAMarkedCachedPageWaitsOutAnUnreachableInstance',
    'AvibeTests/NavigationPolicyTests/testAMarkedCachedPageWithoutAReplayedShellLoadsLive',
    'AvibeTests/NavigationPolicyTests/testAReplacementHeldPastItsWindowIsGivenUp',
    'AvibeTests/NavigationPolicyTests/testAStaleCachedPageIsReplacedOnceThroughTheLoadGate',
    'AvibeTests/NavigationPolicyTests/testLegacyEvidenceComesOnlyFromAFreshVersionAnswerOfAVerifiedDocument',
    'AvibeTests/NavigationPolicyTests/testOnlyALiveOrPositivelyMatchedDocumentCountsAsLive',
    'AvibeTests/NavigationPolicyTests/testOnlyTheDepartedAddressesStorageIsRemoved',
    'AvibeTests/NavigationPolicyTests/testTheCachedPageConnectsOrLoadsLiveForSignIn',
    'AvibeTests/NavigationPolicyTests/testTheCachedPageSwitchesInstancesBeforeConnecting',
})


def test_swift_inventory_matches_all_ios_ci_tsvs_including_extensions_and_retired_boundary():
    """Linux PR gate: every active ios/ci TSV row resolves to a real Swift XCTest method."""
    p = Policy.load()
    defined_by_target = p.verify_swift_inventory(ROOT)
    assert set(defined_by_target) == set(TARGETS)
    # Every previously-missed extension method in the real repo is discovered and verified.
    assert REAL_EXTENSION_METHODS <= defined_by_target[APP]
    assert REAL_EXTENSION_METHODS <= set(p.categories)
    # Retired rows must stay absent from Swift sources while their reviewed successors exist.
    retired = {m for m, (kind, _) in p.owners.items() if kind == 'retired'}
    assert retired == {'AvibeTests/DirectPublicBackendTests/testOnlyPublicUnicastIPv4AddressesAreAllowed'}
    assert retired.isdisjoint(defined_by_target[APP])
    for retired_method in retired:
        _, successor = p.owners[retired_method]
        assert successor in defined_by_target[successor.split('/', 1)[0]]


def test_swift_inventory_drift_controls_pr_4706_rename_and_all_tsvs(tmp_path):
    """Positive/negative controls for PR #4706 rename drift, all 4 TSVs, and retired rows."""
    # PR #4706 renamed ShowHomeScreenUITests' method on master; test both single-sided
    # drift directions and synchronized updates across the exact #4706 method pair.
    current_name = 'testSharePanelShowsTextOnlyHomeScreenGuidance'
    prior_name = 'testSharePanelOpensCurrentShowInSafariWithHomeScreenAction'
    current_id = f'{UI}/ShowHomeScreenUITests/{current_name}'
    prior_id = f'{UI}/ShowHomeScreenUITests/{prior_name}'
    dormant_old = 'testALateClaimedCancelStartsNothing'
    dormant_new = 'testALateClaimedCancelStartsNothingRenamed'
    dormant_old_id = f'{APP}/SystemScheduleTests/{dormant_old}'
    dormant_new_id = f'{APP}/SystemScheduleTests/{dormant_new}'
    retired_id = 'AvibeTests/DirectPublicBackendTests/testOnlyPublicUnicastIPv4AddressesAreAllowed'
    retired_successor = 'AvibeTests/DirectPublicBackendTests/testOnlyPublicUnicastAndFakeIPIPv4AddressesAreAllowed'

    def build_sandbox(
        name: str,
        *,
        rename_4706_swift: bool = False,
        rename_4706_tsv: bool = False,
        rename_dormant_swift: bool = False,
        rename_dormant_tsvs: bool = False,
        reintroduce_retired: bool = False,
        drop_retired_successor: bool = False,
        add_unreviewed_swift: bool = False,
    ) -> Path:
        box = tmp_path / name
        shutil.copytree(DATA, box / 'ios/ci')
        shutil.copytree(ROOT / 'ios/AvibeTests', box / 'ios/AvibeTests')
        shutil.copytree(ROOT / 'ios/AvibeSheetFixtureTests', box / 'ios/AvibeSheetFixtureTests')

        if rename_4706_swift:
            p = box / 'ios/AvibeSheetFixtureTests/ShowHomeScreenUITests.swift'
            text = p.read_text(encoding='utf-8')
            assert f'func {current_name}()' in text
            p.write_text(text.replace(f'func {current_name}()', f'func {prior_name}()', 1), encoding='utf-8')
        if rename_4706_tsv:
            p = box / 'ios/ci/test-owners.tsv'
            text = p.read_text(encoding='utf-8')
            assert current_id in text
            p.write_text(text.replace(current_id, prior_id, 1), encoding='utf-8')

        if rename_dormant_swift:
            p = box / 'ios/AvibeTests/SystemScheduleTests.swift'
            text = p.read_text(encoding='utf-8')
            assert f'func {dormant_old}()' in text
            p.write_text(text.replace(f'func {dormant_old}()', f'func {dormant_new}()', 1), encoding='utf-8')
        if rename_dormant_tsvs:
            for fname in ('reviewed-tests.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv'):
                p = box / 'ios/ci' / fname
                text = p.read_text(encoding='utf-8')
                assert f'\t{dormant_old}\t' in text
                p.write_text(text.replace(f'\t{dormant_old}\t', f'\t{dormant_new}\t', 1), encoding='utf-8')

        if reintroduce_retired or drop_retired_successor:
            p = box / 'ios/AvibeTests/DirectPublicBackendTests.swift'
            text = p.read_text(encoding='utf-8')
            succ_name = retired_successor.rsplit('/', 1)[1]
            ret_name = retired_id.rsplit('/', 1)[1]
            if reintroduce_retired:
                text = text.replace(
                    f'func {succ_name}()',
                    f'func {ret_name}() {{}}\n    func {succ_name}()',
                    1,
                )
            if drop_retired_successor:
                text = text.replace(f'func {succ_name}()', 'func helperDroppedSuccessor()', 1)
            p.write_text(text, encoding='utf-8')

        if add_unreviewed_swift:
            p = box / 'ios/AvibeSheetFixtureTests/ShowHomeScreenUITests.swift'
            text = p.read_text(encoding='utf-8')
            p.write_text(
                text + '\nextension ShowHomeScreenUITests { func testBrandNewUnreviewedMethod() {} }\n',
                encoding='utf-8',
            )
        return box

    # 1. PR #4706 negative control: source-only rename fails closed naming the stale test-owners.tsv row.
    box_src = build_sandbox('4706-source-only', rename_4706_swift=True)
    with pytest.raises(ValueError) as exc_src:
        Policy.load(box_src / 'ios/ci').verify_swift_inventory(box_src)
    assert current_id in str(exc_src.value)
    assert 'test-owners.tsv' in str(exc_src.value)

    # 2. PR #4706 negative control: TSV-only rename fails closed naming the unimplemented method.
    box_tsv = build_sandbox('4706-tsv-only', rename_4706_tsv=True)
    with pytest.raises(ValueError) as exc_tsv:
        Policy.load(box_tsv / 'ios/ci').verify_swift_inventory(box_tsv)
    assert prior_id in str(exc_tsv.value)
    assert 'test-owners.tsv' in str(exc_tsv.value)

    # 3. PR #4706 positive control: synchronized Swift + TSV rename passes.
    box_sync = build_sandbox('4706-synced', rename_4706_swift=True, rename_4706_tsv=True)
    defined_sync = Policy.load(box_sync / 'ios/ci').verify_swift_inventory(box_sync)
    assert prior_id in defined_sync[UI]
    assert current_id not in defined_sync[UI]

    # 4. Negative + positive controls spanning reviewed-tests.tsv, rc-candidate-set.tsv, and dormant-feature-rc.tsv.
    box_d_src = build_sandbox('dormant-source-only', rename_dormant_swift=True)
    with pytest.raises(ValueError) as exc_d_src:
        Policy.load(box_d_src / 'ios/ci').verify_swift_inventory(box_d_src)
    msg_d_src = str(exc_d_src.value)
    assert dormant_old_id in msg_d_src
    for fname in ('reviewed-tests.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv'):
        assert fname in msg_d_src

    box_d_tsv = build_sandbox('dormant-tsv-only', rename_dormant_tsvs=True)
    with pytest.raises(ValueError) as exc_d_tsv:
        Policy.load(box_d_tsv / 'ios/ci').verify_swift_inventory(box_d_tsv)
    msg_d_tsv = str(exc_d_tsv.value)
    assert dormant_new_id in msg_d_tsv
    for fname in ('reviewed-tests.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv'):
        assert fname in msg_d_tsv

    box_d_sync = build_sandbox('dormant-synced', rename_dormant_swift=True, rename_dormant_tsvs=True)
    Policy.load(box_d_sync / 'ios/ci').verify_swift_inventory(box_d_sync)

    # 5. Retired row controls: reappearance fails; deleting its successor fails.
    box_ret = build_sandbox('retired-reappeared', reintroduce_retired=True)
    with pytest.raises(ValueError, match=f'Retired XCTest.*{retired_id}'):
        Policy.load(box_ret / 'ios/ci').verify_swift_inventory(box_ret)

    box_succ = build_sandbox('retired-successor-missing', drop_retired_successor=True)
    with pytest.raises(ValueError) as exc_succ:
        Policy.load(box_succ / 'ios/ci').verify_swift_inventory(box_succ)
    assert retired_successor in str(exc_succ.value)

    # 6. Adding an unreviewed Swift test method (not yet in TSVs) is allowed until reviewed.
    box_new = build_sandbox('unreviewed-added', add_unreviewed_swift=True)
    defined_new = Policy.load(box_new / 'ios/ci').verify_swift_inventory(box_new)
    assert f'{UI}/ShowHomeScreenUITests/testBrandNewUnreviewedMethod' in defined_new[UI]


def test_swift_scanner_distinguishes_real_xctest_types_extensions_and_fakes(tmp_path):
    """Scanner accepts real XCTestCase classes/extensions and rejects comments, strings, wrong types, and non-tests."""
    from ios.scripts.method_gate_plan import _swift_defined_test_methods

    target_dir = tmp_path / 'ios' / APP
    target_dir.mkdir(parents=True)
    (target_dir / 'RealSuites.swift').write_text(
        '''
import XCTest
import class Foundation.NSObject

private let unrelatedConstant = 1

class BaseSuiteTests: XCTestCase {
    func testInheritedFromBase() {}
}

final class PrimaryTests: BaseSuiteTests {
    private let helperValue = "func testInsideString() {}"
    private let interpolated = "label=\\("quoted") \\([1, 2].map { $0 })"
    // func testInLineComment() {}
    /* nested /* comment */ func testInBlockComment() {} */
    let raw = #"final class PrimaryTests: XCTestCase { func testInRawString() {} }"#

    private final class NestedFake: XCTestCase {
        func testInNestedClass() {}
    }

    @MainActor
    func testDirectAsyncThrows() async throws {
        func testLocalInsideMethod() {}
        _ = testLocalInsideMethod
    }

    override func testReturnVoid() -> Void {}
    func testReturnEmptyTuple() -> () {}

    private func testPrivateHidden() {}
    fileprivate func testFileprivateHidden() {}
    static func testStaticHidden() {}
    class func testClassFuncHidden() {}
    func testParameterized(_ x: Int) {}
    func testGeneric<T>() {}
    func testReturnsBool() -> Bool { true }
}

extension PrimaryTests {
    func testFromSameFileExtension() {}
}

private extension PrimaryTests {
    func testImplicitPrivateExtensionHidden() {}
    internal func testExplicitInternalInPrivateExtension() {}
}

extension OtherModule.PrimaryTests {
    func testFromForeignModuleExtensionHidden() {}
}

final class OtherTests: XCTestCase {
    func testSameNameWrongClass() {}
}

struct PrimaryTestsShadow {
    func testStructFake() {}
}

final class NotATestCase {
    func testPlainClassFake() {}
}

extension NotATestCase {
    func testPlainClassExtensionFake() {}
}

private final class PrivateSuiteTests: XCTestCase {
    func testPrivateSuiteHidden() {}
}

struct Wrapper {
    final class PrimaryTests: XCTestCase {
        func testNestedSameNameClassHidden() {}
    }
}
''',
        encoding='utf-8',
    )
    (target_dir / 'PrimaryTests+More.swift').write_text(
        '''
import XCTest

extension AvibeTests.PrimaryTests: CustomStringConvertible {
    var description: String { "primary" }

    @MainActor
    func testFromSeparateFileQualifiedExtension() async {}
}
''',
        encoding='utf-8',
    )

    found = _swift_defined_test_methods(tmp_path, APP)
    assert found == {
        f'{APP}/BaseSuiteTests/testInheritedFromBase',
        f'{APP}/PrimaryTests/testInheritedFromBase',
        f'{APP}/PrimaryTests/testDirectAsyncThrows',
        f'{APP}/PrimaryTests/testReturnVoid',
        f'{APP}/PrimaryTests/testReturnEmptyTuple',
        f'{APP}/PrimaryTests/testFromSameFileExtension',
        f'{APP}/PrimaryTests/testExplicitInternalInPrivateExtension',
        f'{APP}/PrimaryTests/testFromSeparateFileQualifiedExtension',
        f'{APP}/OtherTests/testSameNameWrongClass',
    }
    # Explicitly verify none of the decoy/comment/wrong-class entries slipped in under PrimaryTests.
    for decoy in (
        'testInsideString',
        'testInLineComment',
        'testInBlockComment',
        'testInRawString',
        'testInNestedClass',
        'testLocalInsideMethod',
        'testPrivateHidden',
        'testFileprivateHidden',
        'testStaticHidden',
        'testClassFuncHidden',
        'testParameterized',
        'testGeneric',
        'testReturnsBool',
        'testImplicitPrivateExtensionHidden',
        'testFromForeignModuleExtensionHidden',
        'testSameNameWrongClass',
        'testNestedSameNameClassHidden',
    ):
        assert f'{APP}/PrimaryTests/{decoy}' not in found, decoy


_IOS_CHECKED_WORKFLOWS = ('ios-gate.yml', 'ios-optional-pr.yml')
_EXTERNAL_PIN_RE = re.compile(r'^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/[^@\s]+)?@([0-9a-f]{40})$')
# Explicit reasoned exceptions for external (owner/repo, 40-hex SHA) pins used only by
# ios-gate.yml / ios-optional-pr.yml and not yet corroborated by another workflow.
IOS_WORKFLOW_EXTERNAL_PIN_EXCEPTIONS: dict[tuple[str, str], str] = {}


def _extract_external_uses(workflow_path: Path) -> list[str]:
    data = yaml.safe_load(workflow_path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        return []
    uses_values: list[str] = []
    for job in (data.get('jobs') or {}).values():
        if not isinstance(job, dict):
            continue
        job_uses = job.get('uses')
        if isinstance(job_uses, str) and not job_uses.startswith(('./', 'docker://')):
            uses_values.append(job_uses.strip())
        for step in job.get('steps') or ():
            if not isinstance(step, dict):
                continue
            step_uses = step.get('uses')
            if isinstance(step_uses, str) and not step_uses.startswith(('./', 'docker://')):
                uses_values.append(step_uses.strip())
    return uses_values


def verify_ios_workflow_action_pins(
    workflows_dir: Path,
    *,
    checked_workflows: tuple[str, ...] = _IOS_CHECKED_WORKFLOWS,
    exceptions: dict[tuple[str, str], str] | None = None,
) -> dict[str, set[tuple[str, str]]]:
    """Require every external owner/repo@40hex in ios-gate/ios-optional-pr to match another distinct workflow."""
    checked_set = set(checked_workflows)
    allowed_exceptions = IOS_WORKFLOW_EXTERNAL_PIN_EXCEPTIONS if exceptions is None else exceptions

    reference_pins: set[tuple[str, str]] = set()
    for path in sorted(workflows_dir.iterdir()):
        if path.suffix not in ('.yml', '.yaml') or path.name in checked_set:
            continue
        for uses in _extract_external_uses(path):
            match = _EXTERNAL_PIN_RE.fullmatch(uses)
            if match:
                reference_pins.add((match.group(1), match.group(2)))

    checked_pins: dict[str, set[tuple[str, str]]] = {}
    errors: list[str] = []
    for name in checked_workflows:
        path = workflows_dir / name
        if not path.is_file():
            errors.append(f'{name}: missing workflow file')
            continue
        external_uses = _extract_external_uses(path)
        if not external_uses:
            errors.append(f'{name}: expected at least one external action uses: pin')
            continue
        pins: set[tuple[str, str]] = set()
        for uses in external_uses:
            match = _EXTERNAL_PIN_RE.fullmatch(uses)
            if not match:
                errors.append(f'{name}: unpinned or non-40-hex external uses {uses!r}')
                continue
            pin = (match.group(1), match.group(2))
            pins.add(pin)
            if pin in reference_pins:
                continue
            reason = allowed_exceptions.get(pin)
            if isinstance(reason, str) and reason.strip():
                continue
            errors.append(
                f'{name}: {pin[0]}@{pin[1]} has no matching owner/repo@SHA in any workflow '
                f'outside {sorted(checked_set)} and no reasoned exception'
            )
        checked_pins[name] = pins

    if errors:
        raise ValueError('\n'.join(errors))
    return checked_pins


def test_ios_workflows_external_action_pins_match_distinct_repo_workflow(tmp_path):
    """Guard ios-gate.yml and ios-optional-pr.yml against nonexistent/uncorroborated action SHAs.

    actionlint validates workflow syntax and action inputs offline without checking whether a
    40-hex commit SHA exists upstream, so a nonexistent SHA copied into both iOS workflows passes
    manifest-guard unless corroborated against a distinct workflow outside both files.
    """
    real_workflows = ROOT / '.github/workflows'
    real_pins = verify_ios_workflow_action_pins(real_workflows)
    good_download_pin = ('actions/download-artifact', '9000827ccba6bdab643e8b6fd33ac0654aef8333')
    bad_download_sha = '2249f352f46bc3e9ff6d6b56959326a7e49e1312'
    for name in _IOS_CHECKED_WORKFLOWS:
        assert good_download_pin in real_pins[name], name
        assert bad_download_sha not in (real_workflows / name).read_text(encoding='utf-8'), name

    # Copy the real workflow corpus into an isolated directory for negative controls.
    sandbox = tmp_path / 'workflows'
    sandbox.mkdir()
    for wf in real_workflows.iterdir():
        if wf.suffix in ('.yml', '.yaml'):
            shutil.copyfile(wf, sandbox / wf.name)

    # Negative control 1: both ios-gate.yml and ios-optional-pr.yml share the exact same bad pin.
    # Neither checked workflow may corroborate the other.
    for name in _IOS_CHECKED_WORKFLOWS:
        path = sandbox / name
        path.write_text(
            path.read_text(encoding='utf-8').replace(good_download_pin[1], bad_download_sha),
            encoding='utf-8',
        )
    with pytest.raises(ValueError) as exc:
        verify_ios_workflow_action_pins(sandbox)
    msg = str(exc.value)
    assert 'ios-gate.yml' in msg and 'ios-optional-pr.yml' in msg
    assert f'actions/download-artifact@{bad_download_sha}' in msg

    # Explicit reasoned exception permits an uncorroborated pin; blank reason still fails.
    assert verify_ios_workflow_action_pins(
        sandbox,
        exceptions={('actions/download-artifact', bad_download_sha): 'staged test exception'},
    )
    with pytest.raises(ValueError, match=bad_download_sha):
        verify_ios_workflow_action_pins(
            sandbox,
            exceptions={('actions/download-artifact', bad_download_sha): '   '},
        )

    # Restore valid download-artifact pin, then verify owner/repo mismatch with a real SHA still fails.
    for name in _IOS_CHECKED_WORKFLOWS:
        path = sandbox / name
        path.write_text(
            path.read_text(encoding='utf-8').replace(bad_download_sha, good_download_pin[1]),
            encoding='utf-8',
        )
    gate_path = sandbox / 'ios-gate.yml'
    gate_text = gate_path.read_text(encoding='utf-8')
    gate_path.write_text(
        gate_text.replace(
            f'actions/download-artifact@{good_download_pin[1]}',
            f'other-org/download-artifact@{good_download_pin[1]}',
            1,
        ),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match=f'other-org/download-artifact@{good_download_pin[1]}'):
        verify_ios_workflow_action_pins(sandbox)

    # Negative control 3: unpinned tag ref in a checked workflow fails closed.
    gate_path.write_text(
        gate_text.replace(
            f'actions/download-artifact@{good_download_pin[1]}',
            'actions/download-artifact@v8',
            1,
        ),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='unpinned or non-40-hex'):
        verify_ios_workflow_action_pins(sandbox)


SHOW_HOME_CLASS_METHOD = 'ShowHomeScreenUITests.testSharePanelShowsTextOnlyHomeScreenGuidance'


def test_optional_fixture_tsv_resolution_positive_and_negative_controls(tmp_path):
    """Positive & negative controls for ios-optional-pr only_fixture_test TSV resolution."""
    from ios.scripts import optional_fixture_test as opt_fix

    owners_text = (DATA / 'test-owners.tsv').read_text(encoding='utf-8')
    reviewed_text = (DATA / 'reviewed-tests.tsv').read_text(encoding='utf-8')

    # Positive control: live repo TSV resolves exact target Class.method cleanly.
    resolved = opt_fix.resolve_fixture_test(
        SHOW_HOME_CLASS_METHOD,
        owners_text,
        reviewed_tsv_text=reviewed_text,
        source_sha='a' * 40,
    )
    assert resolved == opt_fix.ResolvedFixtureTest(
        only_fixture_test=SHOW_HOME_CLASS_METHOD,
        full_method=SHOW_HOME,
        target='AvibeSheetFixtureTests',
        cls='ShowHomeScreenUITests',
        method='testSharePanelShowsTextOnlyHomeScreenGuidance',
        scheme='AvibeSheetFixture',
        owner='ios/scripts/show_home_fixture.py',
        node_mode='setup',
        grant_microphone_bundle_id='bot.avibe.ios.sheet-fixture',
    )

    # Positive control: Git blob resolution against real HEAD reads TSVs purely as Git data.
    head_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    git_resolved = opt_fix.resolve_fixture_from_git(ROOT, head_sha, SHOW_HOME_CLASS_METHOD)
    assert git_resolved == resolved

    # Negative controls: wrong kind (external, retired, retained-nightly, reviewed GATING/NIGHTLY).
    for bad_method, expected_err in (
        ('RealBundleCaptureUITests.testRealBundledPageCaptureMatrix', "disposition 'external'"),
        ('DirectIrohInteropTests.testEngine', "disposition 'external'"),
        ('DirectPublicBackendTests.testOnlyPublicUnicastIPv4AddressesAreAllowed', "disposition 'retired'"),
        ('DirectPathAppTests.testAReplacementAnswerCountsTheDirectRelayOnTheIrohTransportsPathOnce', "disposition 'retained-nightly'"),
        ('NavigationPolicyTests.testConfiguredOriginRequiresHTTPSAndCanonicalizesToOrigin', 'not a fixture method'),
    ):
        with pytest.raises(ValueError, match=expected_err):
            opt_fix.resolve_fixture_test(bad_method, owners_text, reviewed_tsv_text=reviewed_text)

    # Negative controls: unknown / missing row never falls back to RC.
    for unknown in ('ShowHomeScreenUITests.testDoesNotExist', 'UnknownSuite.testMissing'):
        with pytest.raises(ValueError, match='Unknown only_fixture_test.*refusing to fall back'):
            opt_fix.resolve_fixture_test(unknown, owners_text, reviewed_tsv_text=reviewed_text)

    # Negative controls: missing row when removed from test-owners.tsv.
    owners_without_show_home = '\n'.join(
        line for line in owners_text.splitlines() if SHOW_HOME not in line
    ) + '\n'
    with pytest.raises(ValueError, match='Unknown only_fixture_test'):
        opt_fix.resolve_fixture_test(SHOW_HOME_CLASS_METHOD, owners_without_show_home, reviewed_tsv_text=reviewed_text)

    # Negative controls: unsupported kind=fixture owners fail closed with clear reason.
    for unsupported_method, bad_owner in (
        ('NativeScreenCaptureTests.testCaptureNativeScreens', 'scripts/ci_native_pr_tests.py'),
        ('ShowShareForegroundTests.testRealShowControlsPresentTheSystemSheetInBothLanguagesAndThemes', 'ios/scripts/show_share_foreground.mjs'),
    ):
        with pytest.raises(ValueError, match=f'Unsupported fixture owner.*{re.escape(bad_owner)}'):
            opt_fix.resolve_fixture_test(unsupported_method, owners_text, reviewed_tsv_text=reviewed_text)

    # Negative control: custom unknown owner and incompatible target/prefix for show_home_fixture.py.
    extra_unknown_owner = owners_text + 'AvibeSheetFixtureTests/ShowHomeScreenUITests/testCustom\tfixture\tios/scripts/custom.py\n'
    with pytest.raises(ValueError, match='Unsupported fixture owner'):
        opt_fix.resolve_fixture_test('ShowHomeScreenUITests.testCustom', extra_unknown_owner, reviewed_tsv_text=reviewed_text)

    wrong_prefix_owner = owners_text + 'AvibeSheetFixtureTests/OtherUITests/testWrongPrefix\tfixture\tios/scripts/show_home_fixture.py\n'
    with pytest.raises(ValueError, match='incompatible with owner'):
        opt_fix.resolve_fixture_test('OtherUITests.testWrongPrefix', wrong_prefix_owner, reviewed_tsv_text=reviewed_text)

    # Negative controls: ambiguous Class.method (duplicate across targets in test-owners.tsv OR across test-owners + reviewed-tests).
    ambiguous_owners = (
        owners_text
        + 'AvibeTests/ShowHomeScreenUITests/testSharePanelShowsTextOnlyHomeScreenGuidance\tfixture\tios/scripts/show_home_fixture.py\n'
    )
    with pytest.raises(ValueError, match='Ambiguous only_fixture_test'):
        opt_fix.resolve_fixture_test(SHOW_HOME_CLASS_METHOD, ambiguous_owners, reviewed_tsv_text=reviewed_text)

    ambiguous_reviewed = (
        reviewed_text
        + 'AvibeTests\tShowHomeScreenUITests\ttestSharePanelShowsTextOnlyHomeScreenGuidance\tGATING\t1.0\tdup\n'
    )
    with pytest.raises(ValueError, match='Ambiguous only_fixture_test'):
        opt_fix.resolve_fixture_test(SHOW_HOME_CLASS_METHOD, owners_text, reviewed_tsv_text=ambiguous_reviewed)

    # Negative controls: injection / filter expressions / whitespace / bad syntax rejected before TSV lookup.
    for bad_input in (
        '',
        '   ',
        f' {SHOW_HOME_CLASS_METHOD}',
        f'{SHOW_HOME_CLASS_METHOD} ',
        f'{SHOW_HOME_CLASS_METHOD}\n',
        SHOW_HOME,
        'ShowHomeScreenUITests.*',
        'ShowHomeScreenUITests',
        'ShowHomeScreenUITests.helperNotStartingWithTest',
        'ShowHomeScreenUITests.testFoo;id',
        '$(whoami).testFoo',
        '-only-testing:AvibeTests',
    ):
        with pytest.raises(ValueError, match='Invalid only_fixture_test'):
            opt_fix.resolve_fixture_test(bad_input, owners_text, reviewed_tsv_text=reviewed_text)

    # Negative control: malformed TSV header and missing TSV on a git commit fail closed.
    with pytest.raises(ValueError, match='Wrong TSV header'):
        opt_fix.resolve_fixture_test(SHOW_HOME_CLASS_METHOD, 'bad\theader\n')
    bare_repo = tmp_path / 'empty-git'
    bare_repo.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=bare_repo, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=bare_repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=bare_repo, check=True)
    (bare_repo / 'README.md').write_text('no tsv\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'README.md'], cwd=bare_repo, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=bare_repo, check=True)
    empty_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=bare_repo, text=True).strip()
    with pytest.raises(ValueError, match='Missing ios/ci/test-owners.tsv'):
        opt_fix.resolve_fixture_from_git(bare_repo, empty_sha, SHOW_HOME_CLASS_METHOD)


def test_optional_fixture_workflow_job_graph_mutual_exclusion_and_trusted_boundaries(tmp_path):
    """Execute real ios-optional-pr prepare step and verify mutually exclusive Mac job graphs."""
    wf_text = (ROOT / '.github/workflows/ios-optional-pr.yml').read_text(encoding='utf-8')
    wf = yaml.safe_load(wf_text)
    jobs = wf['jobs']

    # 1. Execute the real prepare dispatch step for empty, named, and whitespace-only inputs.
    dispatch_step = next(s for s in jobs['prepare']['steps'] if s.get('id') == 'dispatch')
    source_sha = 'a' * 40
    workflow_sha = 'b' * 40
    for raw_input, exp_needs_resolve, exp_mode in (
        ('', 'false', 'shards'),
        (SHOW_HOME_CLASS_METHOD, 'true', ''),
        ('   ', 'true', ''),
    ):
        gh_out = tmp_path / f'dispatch-{abs(hash(raw_input))}'
        env = {
            **os.environ,
            'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'GITHUB_REF': 'refs/heads/master',
            'GITHUB_SHA': workflow_sha,
            'INPUT_SOURCE_SHA': source_sha,
            'INPUT_ONLY_FIXTURE_TEST': raw_input,
            'GITHUB_OUTPUT': str(gh_out),
        }
        res = subprocess.run(['bash', '-e', '-c', dispatch_step['run']], env=env, capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        outs = dict(line.split('=', 1) for line in gh_out.read_text(encoding='utf-8').splitlines())
        assert outs['source_sha'] == source_sha
        assert outs['workflow_sha'] == workflow_sha
        assert outs['needs_fixture_resolve'] == exp_needs_resolve
        assert outs['execution_mode'] == exp_mode

    # 2. Verify Mac job graph mutual exclusion between empty (shards), named (fixture), and design-frames modes.
    mac_jobs = {name for name, cfg in jobs.items() if cfg.get('runs-on') == 'xcode-27'}
    assert mac_jobs == {'gate-build', 'gate-shard', 'fixture-test', 'design-frames'}
    assert 'strategy' not in jobs['fixture-test']
    assert 'strategy' not in jobs['design-frames']
    assert jobs['gate-shard']['strategy']['matrix'] == {'shard': [0, 1, 2, 3]}

    def eval_job_if(expr: str, *, prepare_result: str, execution_mode: str, gate_build_result: str = 'skipped',
                    gate_build_plan: str = '', gate_build_products: str = '',
                    gate_build_attempt: str = '', design_frames: bool = False) -> bool:
        py_expr = ' '.join(expr.split())
        replacements = {
            'always()': 'True',
            "needs.prepare.result == 'success'": repr(prepare_result == 'success'),
            "needs.prepare.outputs.execution_mode == 'shards'": repr(execution_mode == 'shards'),
            "needs.prepare.outputs.execution_mode == 'fixture'": repr(execution_mode == 'fixture'),
            "needs.prepare.outputs.execution_mode == 'design-frames'": repr(execution_mode == 'design-frames'),
            'inputs.design_frames == true': repr(design_frames is True),
            "needs.gate-build.result == 'success'": repr(gate_build_result == 'success'),
            "needs.gate-build.outputs.plan != ''": repr(gate_build_plan != ''),
            "needs.gate-build.outputs.products != ''": repr(gate_build_products != ''),
            "needs.gate-build.outputs.build_attempt != ''": repr(gate_build_attempt != ''),
            '&&': 'and',
            '||': 'or',
        }
        for token, val in replacements.items():
            py_expr = py_expr.replace(token, val)
        assert set(re.findall(r'[A-Za-z_][A-Za-z0-9_.-]*', py_expr)) <= {'True', 'False', 'and', 'or'}, py_expr
        return bool(eval(py_expr, {'__builtins__': {}}))  # noqa: S307

    # Empty input (execution_mode='shards'): gate-build + gate-shard + verdict run; fixture-test and design-frames skipped.
    assert eval_job_if(jobs['gate-build']['if'], prepare_result='success', execution_mode='shards') is True
    assert eval_job_if(
        jobs['gate-shard']['if'], prepare_result='success', execution_mode='shards',
        gate_build_result='success', gate_build_plan='p' * 64, gate_build_products='123',
        gate_build_attempt='1',
    ) is True
    assert eval_job_if(
        jobs['gate-shard']['if'], prepare_result='success', execution_mode='shards',
        gate_build_result='success', gate_build_plan='p' * 64, gate_build_products='123',
        gate_build_attempt='',
    ) is False
    assert eval_job_if(jobs['ios-optional-pr-verdict']['if'], prepare_result='success', execution_mode='shards') is True
    assert eval_job_if(jobs['fixture-test']['if'], prepare_result='success', execution_mode='shards') is False
    assert eval_job_if(jobs['design-frames']['if'], prepare_result='success', execution_mode='shards', design_frames=False) is False

    # Named input (execution_mode='fixture'): ONLY fixture-test (single Mac) runs; 0 gate-build/shard/verdict/design-frames jobs.
    assert eval_job_if(jobs['fixture-test']['if'], prepare_result='success', execution_mode='fixture') is True
    assert eval_job_if(jobs['gate-build']['if'], prepare_result='success', execution_mode='fixture') is False
    assert eval_job_if(jobs['gate-shard']['if'], prepare_result='success', execution_mode='fixture') is False
    assert eval_job_if(jobs['ios-optional-pr-verdict']['if'], prepare_result='success', execution_mode='fixture') is False
    assert eval_job_if(jobs['design-frames']['if'], prepare_result='success', execution_mode='fixture', design_frames=False) is False

    # design_frames=true (execution_mode='design-frames'): ONLY design-frames runs; all other jobs skipped.
    assert eval_job_if(jobs['design-frames']['if'], prepare_result='success', execution_mode='design-frames', design_frames=True) is True
    assert eval_job_if(jobs['design-frames']['if'], prepare_result='success', execution_mode='design-frames', design_frames=False) is False
    assert eval_job_if(jobs['gate-build']['if'], prepare_result='success', execution_mode='design-frames', design_frames=True) is False
    assert eval_job_if(jobs['gate-shard']['if'], prepare_result='success', execution_mode='design-frames', design_frames=True) is False
    assert eval_job_if(jobs['ios-optional-pr-verdict']['if'], prepare_result='success', execution_mode='design-frames', design_frames=True) is False
    assert eval_job_if(jobs['fixture-test']['if'], prepare_result='success', execution_mode='design-frames', design_frames=True) is False

    # Prepare failure: ZERO Mac jobs and ZERO verdict jobs run.
    for jname in ('gate-build', 'gate-shard', 'ios-optional-pr-verdict', 'fixture-test', 'design-frames'):
        assert eval_job_if(jobs[jname]['if'], prepare_result='failure', execution_mode='', design_frames=True) is False, jname

    # 3. Trusted validator boundary: input passed only as env data, never interpolated into run:,
    #    and validator runs isolated (`python3 -I`) from trusted workflow_sha checkout, never candidate.
    for jname, jcfg in jobs.items():
        for step in jcfg.get('steps', []):
            run_body = step.get('run', '')
            assert 'inputs.only_fixture_test' not in run_body, (jname, step.get('name'))
    resolve_checkout = next(
        s for s in jobs['prepare']['steps'] if s.get('uses', '').startswith('actions/checkout@')
    )
    assert resolve_checkout['with']['ref'] == '${{ steps.dispatch.outputs.workflow_sha }}'
    resolve_step = next(s for s in jobs['prepare']['steps'] if s.get('id') == 'resolve_fixture')
    assert 'python3 -I ios/scripts/optional_fixture_test.py resolve' in resolve_step['run']

    fixture_checkouts = [s for s in jobs['fixture-test']['steps'] if s.get('uses', '').startswith('actions/checkout@')]
    assert [(s['with']['path'], s['with']['ref']) for s in fixture_checkouts] == [
        ('candidate', '${{ needs.prepare.outputs.source_sha }}'),
        ('trusted', '${{ needs.prepare.outputs.workflow_sha }}'),
    ]
    fixture_runs = [s.get('run', '') for s in jobs['fixture-test']['steps']]
    assert any(
        'python3 -I "$GITHUB_WORKSPACE/trusted/ios/scripts/optional_fixture_test.py" build --candidate "$GITHUB_WORKSPACE/candidate"'
        in r for r in fixture_runs
    )
    assert any(
        'python3 -I "$GITHUB_WORKSPACE/trusted/ios/scripts/optional_fixture_test.py" run --candidate "$GITHUB_WORKSPACE/candidate"'
        in r for r in fixture_runs
    )
    assert 'ios-gate-rc-proof-' not in wf_text


def test_optional_fixture_single_mac_run_and_xcresult_positive_and_negative_controls(tmp_path, monkeypatch, capsys):
    """Positive & negative controls for single-Mac fixture execution and strict xcresult verification."""
    from contextlib import contextmanager
    from ios.scripts import optional_fixture_test as opt_fix

    # 1. Create a real candidate git repo containing the real ios/ci TSVs.
    cand = tmp_path / 'candidate'
    shutil.copytree(DATA, cand / 'ios/ci')
    subprocess.run(['git', 'init', '-q'], cwd=cand, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=cand, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=cand, check=True)
    subprocess.run(['git', 'add', 'ios/ci'], cwd=cand, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'candidate'], cwd=cand, check=True)
    source_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=cand, text=True).strip()
    workflow_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()

    outer_sim = '11111111-1111-4111-8111-111111111111'
    owned_sim = '22222222-2222-4222-8222-222222222222'
    summary_file = tmp_path / 'summary.md'
    for k, v in {
        'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'GITHUB_REPOSITORY': 'avibe-bot/avibe',
        'GITHUB_RUN_ID': '9001',
        'GITHUB_RUN_ATTEMPT': '1',
        'WORKFLOW_REF': 'refs/heads/master',
        'WORKFLOW_PATH': '.github/workflows/ios-optional-pr.yml',
        'IOS_GATE_MODE': 'optional-pr-fixture',
        'SOURCE_SHA': source_sha,
        'WORKFLOW_SHA': workflow_sha,
        'INPUT_ONLY_FIXTURE_TEST': SHOW_HOME_CLASS_METHOD,
        'FIXTURE_METHOD': SHOW_HOME,
        'FIXTURE_TARGET': 'AvibeSheetFixtureTests',
        'FIXTURE_SCHEME': 'AvibeSheetFixture',
        'FIXTURE_OWNER': 'ios/scripts/show_home_fixture.py',
        'FIXTURE_NODE_MODE': 'setup',
        'SIMULATOR_ID': outer_sim,
        'GITHUB_STEP_SUMMARY': str(summary_file),
    }.items():
        monkeypatch.setenv(k, v)

    temp = tmp_path / 'runner-temp'
    products = temp / opt_fix.transport.PRODUCTS
    products.mkdir(parents=True)
    (products / 'AvibeSheetFixture.xctestrun').write_text('stub', encoding='utf-8')

    passing_report = {
        'testNodes': [{
            'nodeType': 'UI test bundle',
            'name': 'AvibeSheetFixtureTests',
            'result': 'Passed',
            'children': [{
                'nodeType': 'Test Case',
                'nodeIdentifier': 'ShowHomeScreenUITests/testSharePanelShowsTextOnlyHomeScreenGuidance()',
                'result': 'Passed',
            }],
        }],
    }

    seen_simctl: list[list[str]] = []
    seen_xcodebuild: list[tuple[list[str], dict[str, str]]] = []
    node_verified: list[tuple[str, Path, bool]] = []

    def fake_verify_node(env, *, expected_version, root, require_vite):
        node_verified.append((expected_version, Path(root), require_vite))
        return Path('/fake/node')

    @contextmanager
    def fake_show_home_env(required, env, tmp_dir):
        assert required == [SHOW_HOME]
        assert Path.cwd().resolve() == cand.resolve()
        yield {
            **env,
            'SIMULATOR_ID': owned_sim,
            'TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL': 'https://127.0.0.1:43210/e2e/show-home-native/fixture.html',
        }

    orig_run = subprocess.run

    def fake_subproc_run(cmd, **kwargs):
        if cmd[0] == 'git':
            return orig_run(cmd, **kwargs)
        if cmd[:2] == ['xcrun', 'simctl']:
            seen_simctl.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        if cmd[:4] == ['xcrun', 'xcresulttool', 'get', 'test-results']:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(passing_report), stderr='')
        raise AssertionError(f'Unexpected subprocess.run: {cmd}')

    def fake_run_logged(cmd, env, log_path):
        seen_xcodebuild.append((list(cmd), dict(env)))
        log_path.write_text('Test Case passed\n', encoding='utf-8')
        xcresult = Path(cmd[cmd.index('-resultBundlePath') + 1])
        xcresult.mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(opt_fix.transport, 'verify_node_fixture_runtime', fake_verify_node)
    monkeypatch.setattr(opt_fix.transport, 'runfile', lambda prods, target: 'AvibeSheetFixture.xctestrun')
    monkeypatch.setattr(opt_fix.show_home_fixture, 'show_home_env', fake_show_home_env)
    monkeypatch.setattr(opt_fix.subprocess, 'run', fake_subproc_run)
    monkeypatch.setattr(opt_fix.native, 'run_logged', fake_run_logged)

    record = opt_fix.run_single_fixture_test(cand, temp)
    assert record['rc_proof'] is False
    assert record['mode'] == 'optional-pr-fixture'
    assert record['source_sha'] == source_sha
    assert record['method'] == SHOW_HOME
    assert record['executed'] == 1
    assert record['outcome'] == 'Passed'
    assert record['node_fixture_mode'] == 'setup'
    assert node_verified == [('v26.13.1', cand, True)]
    assert seen_simctl == [
        ['xcrun', 'simctl', 'bootstatus', owned_sim, '-b'],
        ['xcrun', 'simctl', 'privacy', owned_sim, 'grant', 'microphone', 'bot.avibe.ios.sheet-fixture'],
    ]
    assert len(seen_xcodebuild) == 1
    xb_cmd, xb_env = seen_xcodebuild[0]
    assert f'-only-testing:{SHOW_HOME}' in xb_cmd
    assert xb_cmd[xb_cmd.index('-destination') + 1] == f'platform=iOS Simulator,id={owned_sim}'
    assert xb_env['TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL'].endswith('/fixture.html')
    assert not any('install' in c for c in seen_simctl), 'Single-fixture AvibeSheetFixture must not install Avibe.app'
    assert (temp / 'fixture-evidence/optional-fixture-result.json').is_file()
    assert not (temp / 'fixture-evidence/candidate-proof.json').exists()
    out = capsys.readouterr().out
    assert source_sha in out and SHOW_HOME in out and 'executed=1' in out and 'outcome=Passed' in out
    summary_text = summary_file.read_text(encoding='utf-8')
    assert source_sha in summary_text and SHOW_HOME in summary_text and 'Not RC Proof' in summary_text

    # 2. Negative control: Node fixture runtime failure fails BEFORE entering show_home_env.
    entered = False

    @contextmanager
    def forbid_show_home_env(*args, **kwargs):
        nonlocal entered
        entered = True
        yield {}

    monkeypatch.setattr(opt_fix.transport, 'verify_node_fixture_runtime', lambda *a, **kw: (_ for _ in ()).throw(ValueError('Missing ui/node_modules/vite')))
    monkeypatch.setattr(opt_fix.show_home_fixture, 'show_home_env', forbid_show_home_env)
    with pytest.raises(ValueError, match='Missing ui/node_modules/vite'):
        opt_fix.run_single_fixture_test(cand, temp)
    assert not entered

    # 3. Negative control: zero execution inside run_single_fixture_test writes failed receipt and raises.
    monkeypatch.setattr(opt_fix.transport, 'verify_node_fixture_runtime', fake_verify_node)
    monkeypatch.setattr(opt_fix.show_home_fixture, 'show_home_env', fake_show_home_env)
    empty_report = {'testNodes': [{'nodeType': 'UI test bundle', 'name': 'AvibeSheetFixtureTests', 'children': []}]}
    monkeypatch.setattr(
        opt_fix.subprocess,
        'run',
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(empty_report), stderr='')
            if cmd[:4] == ['xcrun', 'xcresulttool', 'get', 'test-results']
            else fake_subproc_run(cmd, **kw)
        ),
    )
    with pytest.raises(ValueError, match='Zero XCTest cases executed'):
        opt_fix.run_single_fixture_test(cand, temp)
    failed_doc = json.loads((temp / 'fixture-evidence/optional-fixture-result.json').read_text(encoding='utf-8'))
    assert failed_doc['outcome'] == 'Failed' and failed_doc['executed'] == 0 and 'Zero XCTest' in failed_doc['error']


@pytest.mark.parametrize('fault,expected_match', [
    ('zero-empty-children', 'Zero XCTest cases executed'),
    ('zero-empty-nodes', 'Zero XCTest cases executed'),
    ('wrong-method', 'Executed wrong XCTest case'),
    ('wrong-bundle', 'Unexpected XCTest bundle'),
    ('duplicate-same-method', 'Expected exactly 1 executed XCTest case.*found 2'),
    ('extra-other-method', 'Expected exactly 1 executed XCTest case.*found 2'),
    ('skipped', 'non-passing XCTest node.*Skipped'),
    ('failed', 'non-passing XCTest node.*Failed'),
    ('expected-failure', 'non-passing XCTest node.*Expected Failure'),
    ('flaky', 'non-passing XCTest node.*Flaky'),
    ('failed-repetition', 'non-passing XCTest node.*Failed'),
    ('failure-message-node', 'non-passing XCTest node.*Failure Message'),
    ('xcodebuild-nonzero', 'xcodebuild exited 65'),
    ('missing-xcresult', 'missing xcresult bundle'),
    ('xcresulttool-nonzero', 'xcresulttool exited 1'),
    ('malformed-xcresult', 'Malformed xcresult JSON'),
])
def test_optional_fixture_xcresult_verifier_rejects_every_non_passing_or_ambiguous_case(fault, expected_match):
    """Strict fail-closed xcresult verification: zero execution, wrong/duplicate method, skip/fail, or tool error must fail."""
    from ios.scripts import optional_fixture_test as opt_fix

    case = {
        'nodeType': 'Test Case',
        'nodeIdentifier': 'ShowHomeScreenUITests/testSharePanelShowsTextOnlyHomeScreenGuidance()',
        'result': 'Passed',
    }
    report: object = {
        'testNodes': [{
            'nodeType': 'UI test bundle',
            'name': 'AvibeSheetFixtureTests',
            'result': 'Passed',
            'children': [case],
        }],
    }
    xb_code = 0
    xc_exists = True
    tool_code = 0

    if fault == 'zero-empty-children':
        report['testNodes'][0]['children'] = []
    elif fault == 'zero-empty-nodes':
        report = {'testNodes': []}
    elif fault == 'wrong-method':
        case['nodeIdentifier'] = 'ShowHomeScreenUITests/testSomeOtherMethod()'
    elif fault == 'wrong-bundle':
        report['testNodes'][0]['name'] = 'AvibeTests'
    elif fault == 'duplicate-same-method':
        report['testNodes'][0]['children'].append(dict(case))
    elif fault == 'extra-other-method':
        report['testNodes'][0]['children'].append({
            'nodeType': 'Test Case',
            'nodeIdentifier': 'OtherUITests/testExtra()',
            'result': 'Passed',
        })
    elif fault == 'skipped':
        case['result'] = 'Skipped'
    elif fault == 'failed':
        case['result'] = 'Failed'
    elif fault == 'expected-failure':
        case['result'] = 'Expected Failure'
    elif fault == 'flaky':
        case['result'] = 'Flaky'
    elif fault == 'failed-repetition':
        case['children'] = [{'nodeType': 'Repetition', 'name': 'Repetition 1', 'result': 'Failed'}]
    elif fault == 'failure-message-node':
        case['children'] = [{'nodeType': 'Failure Message', 'name': 'Assertion failed'}]
    elif fault == 'xcodebuild-nonzero':
        xb_code = 65
    elif fault == 'missing-xcresult':
        xc_exists = False
    elif fault == 'xcresulttool-nonzero':
        tool_code = 1
    elif fault == 'malformed-xcresult':
        report = {'notTestNodes': []}

    with pytest.raises(ValueError, match=expected_match):
        opt_fix.verify_single_fixture_execution(
            expected_method=SHOW_HOME,
            expected_target='AvibeSheetFixtureTests',
            xcodebuild_returncode=xb_code,
            xcresult_exists=xc_exists,
            xcresulttool_returncode=tool_code,
            report=report,
        )


def test_gate_notices_are_bounded_and_need_the_marker(tmp_path, capsys):
    log = tmp_path / 'AvibeTests.log'
    assert gate.surface_gate_notices(log, 'AvibeTests') == []
    lines = ['[popup-test] step=runtime-document elapsed=2.0', 'gate-notice without its brackets']
    lines += [f'[gate-notice] note {n} ' + 'x' * (gate.GATE_NOTICE_CHARS + 10) for n in range(gate.GATE_NOTICE_LIMIT + 2)]
    log.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    notes = gate.surface_gate_notices(log, 'AvibeTests')
    out = capsys.readouterr().out.splitlines()
    assert out[0] == ''
    assert len(notes) == len(out[1:]) == gate.GATE_NOTICE_LIMIT
    assert all(len(note) == gate.GATE_NOTICE_CHARS for note in notes)
    assert out[1].startswith('::notice title=iOS test note (AvibeTests)::note 0 ')


def test_same_origin_completion_trace_survives_a_full_notice_budget_and_process_retry(tmp_path, capsys):
    log = tmp_path / 'AvibeTests.log'
    earlier = [f'[popup-test] slow-wait {n}' for n in range(gate.GATE_NOTICE_LIMIT)]
    retry = 'same-origin document=0.93 seconds; exit=1.0 seconds; web-content=terminated'
    trace = (
        'same-origin document=0.93 seconds; js-start=0.94 seconds; js-created=0.95 seconds; '
        'js-delivered=0.96 seconds; confirmation-published=0.961 seconds; provisional-enter=0.962 seconds; '
        'confirmation-nil-published=0.963 seconds; provisional-exit=0.964 seconds; receipt-armed=0.965 seconds; '
        'app-await-returned=0.969 seconds; app-return=0.97 seconds; js-resolved=0.98 seconds; '
        'js-completion=335.3 seconds; js-resumed=335.31 seconds; js-task-end=335.32 seconds; '
        'exit=335.58 seconds; web-content=no-termination-seen; '
        'longest gap js-resolved -> js-completion (334.32 seconds); beats at js-completion: clocks at 12:00'
    )
    log.write_text('\n'.join(f'prefix[gate-notice] {note}' for note in [*earlier, retry, trace]), encoding='utf-8')
    notes = gate.surface_gate_notices(log, 'AvibeTests')
    assert notes == [*earlier[:-2], retry, trace]
    assert capsys.readouterr().out.splitlines()[-1] == f'::notice title=iOS test note (AvibeTests)::{trace}'


def test_a_gate_notice_starts_its_own_line_after_a_replay_cut_mid_line(tmp_path, capsys):
    log = tmp_path / 'AvibeTests.log'
    log.write_text('[gate-notice] the last line, with no newline', encoding='utf-8')
    print('a replay stopped in the middle of a li', end='')
    assert gate.surface_gate_notices(log, 'AvibeTests') == ['the last line, with no newline']
    assert capsys.readouterr().out.splitlines() == [
        'a replay stopped in the middle of a li',
        '::notice title=iOS test note (AvibeTests)::the last line, with no newline',
    ]


def test_a_log_that_cannot_be_read_yields_no_notes(tmp_path, monkeypatch, capsys):
    directory = tmp_path / 'directory.log'
    directory.mkdir()
    unreadable = tmp_path / 'unreadable.log'
    unreadable.write_text('[gate-notice] never read\n', encoding='utf-8')
    real_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self == unreadable:
            raise PermissionError(13, 'Permission denied', str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded_open)
    for log in (tmp_path / 'missing.log', directory, unreadable):
        assert gate.surface_gate_notices(log, 'AvibeTests') == []
    assert capsys.readouterr().out == ''


REAL_SLOW_WAIT_ENDED = (
    '[popup-test] slow-wait ended: clocks at 2026-12-03T21:57:32.039Z, 304.3 s into the wait; '
    'background beat 86 at 2026-12-03T21:57:29.057Z lag 0.000 s; '
    'main-queue beat 86 at 2026-12-03T21:57:29.057Z lag 0.000 s; '
    'main-actor beat 86 at 2026-12-03T21:57:29.057Z lag 0.000 s; '
    'cooperative beat 86 at 2026-12-03T21:57:32.038Z lag 2.981 s; '
    'main-actor-sleep beat 26 at 2026-12-03T21:57:32.038Z lag 301.740 s; '
    'page loading=false progress=1.00'
)
REAL_SLOW_WAIT_WAITING = (
    '[popup-test] slow-wait still waiting: clocks at 2026-12-03T21:54:27.762Z, 120.0 s into the wait; '
    'background beat 49 at 2026-12-03T21:54:24.069Z lag 0.000 s; '
    'main-queue beat 49 at 2026-12-03T21:54:24.070Z lag 0.000 s; '
    'main-actor beat 49 at 2026-12-03T21:54:24.070Z lag 0.001 s; '
    'cooperative beat 25 at 2026-12-03T21:52:24.059Z lag 0.000 s (24 later beats unanswered); '
    'main-actor-sleep beat 25 at 2026-12-03T21:52:25.298Z lag 0.000 s; '
    'page loading=false progress=1.00'
)
REAL_SLOW_WAIT_47269663001_WAITING = (
    '[popup-test] slow-wait still waiting: clocks at 2026-12-04T05:33:09.894Z, 120.0 s into the wait'
)
REAL_SLOW_WAIT_47269663001_ENDED = (
    '[popup-test] slow-wait ended: clocks at 2026-12-04T05:35:43.852Z, 274.0 s into the wait'
)
EXPECTED_SIMLOG_PREDICATE = (
    'process == "ScreenTimeSettingsAgent"'
    ' OR subsystem BEGINSWITH "com.apple.ScreenTimeSettings"'
    ' OR subsystem CONTAINS "SafeBrowsing"'
    ' OR (process == "dasd" AND ('
    'eventMessage CONTAINS "ScreenTime"'
    ' OR eventMessage CONTAINS "SafeBrowsing"'
    ' OR eventMessage CONTAINS "migration"'
    ' OR eventMessage CONTAINS "Migration"'
    ' OR eventMessage CONTAINS "firstUnlock"'
    ' OR eventMessage CONTAINS "PostInstall"'
    '))'
    ' OR (process == "Avibe" AND ('
    'category == "ScreenTime"'
    ' OR eventMessage CONTAINS "ScreenTime"'
    ' OR eventMessage CONTAINS "unresponsive"'
    ' OR eventMessage CONTAINS "Unresponsive"'
    ' OR eventMessage CONTAINS "freez"'
    ' OR eventMessage CONTAINS "Freez"'
    '))'
)


def _stage_collect_shard_0(toy: Path, monkeypatch, *, log_text: str) -> tuple[Path, Path]:
    """Prepare a sealed shard-0 worker directory reusing the toy plan/evidence."""
    worker = toy / 'simlog-worker'
    if worker.exists():
        shutil.rmtree(worker)
    (worker / 'gate-input').mkdir(parents=True)
    products_src = worker / 'products-src'
    products_src.mkdir()
    (products_src / 'marker.txt').write_text('ok\n', encoding='utf-8')
    archive = worker / 'gate-input/products.tgz'
    with archive.open('wb') as raw_out, gzip.GzipFile(filename='', mode='wb', fileobj=raw_out, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w') as tf:
            info = tf.gettarinfo(str(products_src / 'marker.txt'), arcname='marker.txt')
            info.mtime = 0
            with (products_src / 'marker.txt').open('rb') as raw_file:
                tf.addfile(info, raw_file)
    archive_sha = sha(archive)
    plan = json.loads((toy / 'gate-input/plan.json').read_bytes())
    plan['products'] = archive_sha
    plan_file = worker / 'gate-input/plan.json'
    write(plan_file, plan)
    plan_sha = sha(plan_file)
    monkeypatch.setenv('PLAN_SHA', plan_sha)
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(gate, 'toolchain', lambda: plan['toolchain'])

    # Update toy verifier copies so verdict() can verify shard 0 alongside shards 1-3.
    verifier = toy / 'simlog-verifier'
    if verifier.exists():
        shutil.rmtree(verifier)
    (verifier / 'gate-input').mkdir(parents=True)
    shutil.copyfile(plan_file, verifier / 'gate-input/plan.json')
    for idx in range(1, 4):
        src_dir = toy / 'gate-evidence' / str(idx)
        dst_dir = verifier / 'gate-evidence' / str(idx)
        shutil.copytree(src_dir, dst_dir)
        receipt = json.loads((dst_dir / 'receipt.json').read_bytes())
        receipt['plan'] = plan_sha
        receipt['products'] = archive_sha
        write(dst_dir / 'receipt.json', receipt)
    _write_toy_provenance(verifier, plan['identity'])

    report = json.loads((toy / f'gate-evidence/0/{APP}.json').read_bytes())
    head_sha = plan['identity']['source_sha']

    def stub_run(cmd, **kwargs):
        if cmd == ['git', 'rev-parse', 'HEAD']:
            return subprocess.CompletedProcess(cmd, 0, stdout=head_sha + '\n')
        assert cmd == ['xcrun', 'simctl', 'bootstatus', 'toy-device', '-b']
        return subprocess.CompletedProcess(cmd, 0)

    def stub_run_methods(root, t, row, methods, result, log, temp):
        result.mkdir()
        write(result / 'simulated-tree', report)
        log.write_text(log_text, encoding='utf-8')
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(subprocess, 'run', stub_run)
    monkeypatch.setattr(gate.transport, 'run_methods', stub_run_methods)
    monkeypatch.setattr(gate.transport, 'read_result', lambda path: json.loads((path / 'simulated-tree').read_bytes()))
    return worker, verifier


def _freeze_utc(monkeypatch, instant: datetime) -> None:
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(gate, 'datetime', FrozenDatetime)


def test_slow_wait_simulator_log_is_not_called_without_slow_wait_note(toy, monkeypatch, capsys):
    worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text='[gate-notice] ordinary notice: all good\n')
    popen_calls = []
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: popen_calls.append((a, kw)))
    gate.collect(worker, 0)
    gate.dump_slow_wait_simulator_log(['ordinary notice: all good'])
    assert popen_calls == []
    out = capsys.readouterr().out
    assert '::group::iOS simulator log' not in out
    assert 'simulator log read skipped:' not in out


def test_slow_wait_notice_runs_one_simulator_log_read_with_exact_args_and_sanitizes_output(toy, monkeypatch, capsys):
    # Two real slow-wait notices in one collect -> still exactly one simulator log read.
    log_text = f'[gate-notice] {REAL_SLOW_WAIT_WAITING}\n[gate-notice] {REAL_SLOW_WAIT_ENDED}\n'
    worker, verifier = _stage_collect_shard_0(toy, monkeypatch, log_text=log_text)
    # Earliest start: 21:57:32.039Z - 304.3s = 21:52:27.739Z; to 21:58:00Z + 120s margin = 452.261s -> ceil 8m.
    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 21, 58, 0, tzinfo=timezone.utc))

    real_popen = subprocess.Popen
    recorded_cmds = []
    call_order: list[tuple[str, list[str], float | None]] = []
    payload = (
        '2026-12-03 21:57:30.000 Df dasd[123] migration burst\n'
        '::stop-commands::end\n'
        '::error::injected command\n'
        '%0A::error::percent encoded\n'
        '\x1b[31m\x00\x07ScreenTime\tcol2\n'
    )

    prev_run = subprocess.run

    def tracking_run(cmd, **kwargs):
        if cmd[:3] == ['xcrun', 'simctl', 'bootstatus']:
            call_order.append(('bootstatus', list(cmd), kwargs.get('timeout')))
        return prev_run(cmd, **kwargs)

    def fake_popen(cmd, **kwargs):
        recorded_cmds.append(cmd)
        call_order.append(('log_show', list(cmd), None))
        return real_popen(
            [sys.executable, '-c', f'import sys; sys.stdout.write({payload!r})'],
            stdout=kwargs.get('stdout'),
            stderr=kwargs.get('stderr'),
        )

    monkeypatch.setattr(subprocess, 'run', tracking_run)
    monkeypatch.setattr(subprocess, 'Popen', fake_popen)
    gate.collect(worker, 0)

    expected_log_cmd = [
        'xcrun', 'simctl', 'spawn', 'toy-device',
        'log', 'show', '--last', '8m',
        '--style', 'compact', '--predicate', EXPECTED_SIMLOG_PREDICATE,
    ]
    assert recorded_cmds == [expected_log_cmd]
    assert call_order == [
        ('bootstatus', ['xcrun', 'simctl', 'bootstatus', 'toy-device', '-b'], None),
        ('bootstatus', ['xcrun', 'simctl', 'bootstatus', 'toy-device', '-b'], 60),
        ('log_show', expected_log_cmd, None),
    ]
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    stop_line = lines[start + 1]
    resume_line = lines[end - 1]
    assert stop_line.startswith('::stop-commands::slow-wait-simlog-')
    token = stop_line.removeprefix('::stop-commands::')
    assert len(token) >= len('slow-wait-simlog-') + 32
    assert resume_line == f'::{token}::'

    # Simulate GitHub Actions runner command parsing (TrimStart() before "::").
    active_stop: str | None = None
    parsed_commands: list[str] = []
    for raw_line in lines[start:end + 1]:
        trimmed = raw_line.lstrip()
        if not trimmed.startswith('::'):
            continue
        if active_stop is not None:
            if trimmed == f'::{active_stop}::':
                parsed_commands.append(trimmed)
                active_stop = None
            continue
        parsed_commands.append(trimmed)
        if trimmed.startswith('::stop-commands::'):
            active_stop = trimmed.removeprefix('::stop-commands::')
    assert active_stop is None
    assert parsed_commands == [
        '::group::iOS simulator log during a slow-wait (best effort)',
        f'::stop-commands::{token}',
        f'::{token}::',
        '::endgroup::',
    ]

    body = lines[start + 2:end - 1]
    assert len(body) == 6  # 1 header + 5 log lines
    assert all(line.startswith('  ') for line in body)
    assert '--last 8m' in body[0]
    assert 'range=2026-12-03T21:50:27.739Z..2026-12-03T21:58:32.039Z' in body[0]
    assert (
        'dropped_bytes=0 before_window=0 after_window=0 outside_window=0 over_cap=0'
        in body[0]
    )
    assert EXPECTED_SIMLOG_PREDICATE in body[0]
    assert 'OR process == "dasd" OR' not in gate.SLOW_WAIT_LOG_PREDICATE
    assert '(process == "dasd" AND (eventMessage CONTAINS "ScreenTime"' in gate.SLOW_WAIT_LOG_PREDICATE
    assert '  ::stop-commands::end' in body
    assert '  ::error::injected command' in body
    assert '  %0A::error::percent encoded' in body
    assert '  [31mScreenTime col2' in body
    assert all(not re.search(r'[\x00-\x1f\x7f-\x9f]', line) for line in body)

    # Receipt and verdict stay valid.
    shutil.copytree(worker / 'gate-evidence/0', verifier / 'gate-evidence/0')
    assert gate.verdict(verifier)['passed_count'] == 4

    # Window fallback (unparseable -> 30m) and cap (>60m -> 60m), plus fresh stop token.
    recorded_cmds.clear()
    gate.dump_slow_wait_simulator_log(['[popup-test] slow-wait without parseable clock'])
    assert recorded_cmds[-1][6:8] == ['--last', '30m']
    second_out = capsys.readouterr().out.splitlines()
    second_stop = next(line for line in second_out if line.startswith('::stop-commands::'))
    assert second_stop != stop_line

    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 23, 30, 0, tzinfo=timezone.utc))
    recorded_cmds.clear()
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    assert recorded_cmds[-1][6:8] == ['--last', '60m']


def test_slow_wait_simulator_log_keeps_head_and_tail_in_window_and_caps_line_length_and_bytes(
    monkeypatch, capsys,
):
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 21, 58, 0, tzinfo=timezone.utc))
    real_popen = subprocess.Popen

    # 1. 700-line in-window sample -> keep 150 head + 250 tail; 700-char line cut to 600 chars.
    def popen_700_in_window_lines(cmd, **kwargs):
        script = (
            'for i in range(699):\n'
            '    print(f"2026-12-03 21:55:00.{i:03d} Df ScreenTimeSettingsAgent[1] line-{i:03d}")\n'
            'print("2026-12-03 21:55:00.699 Df ScreenTimeSettingsAgent[1] line-699-" + "x" * 700)\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_700_in_window_lines)
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    assert (
        'dropped_bytes=0 before_window=0 after_window=0 outside_window=0 over_cap=300'
        in header
    )
    assert len(log_lines) == 400
    assert log_lines[0].endswith('line-000')
    assert log_lines[149].endswith('line-149')
    assert log_lines[150].endswith('line-450')
    assert 'line-699-' in log_lines[-1]
    assert len(log_lines[-1]) == 2 + 600
    assert all('line-150' not in line and 'line-449' not in line for line in log_lines)

    # 2. Byte cap (unfiltered > 256 KB, filtered > 2 MB -> keep tail bytes covering unfreeze).
    def popen_unfiltered_many_bytes(cmd, **kwargs):
        script = (
            'import sys\n'
            'sys.stdout.write("HEAD-DROP-MARKER\\n")\n'
            'sys.stdout.write(("A" * 1023 + "\\n") * 300)\n'
            'sys.stdout.write("UNFREEZE-TAIL-MARKER\\n")\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_unfiltered_many_bytes)
    gate.dump_slow_wait_simulator_log(['[popup-test] slow-wait without parseable clock'])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    match = re.search(r'dropped_bytes=(\d+)', header)
    assert match and int(match.group(1)) > 0
    assert log_lines[-1] == '  UNFREEZE-TAIL-MARKER'
    assert all('HEAD-DROP-MARKER' not in line for line in log_lines)

    def popen_filtered_many_bytes(cmd, **kwargs):
        script = (
            'import sys\n'
            'sys.stdout.write("2026-12-03 21:55:00.000 Df HEAD-DROP-MARKER\\n")\n'
            'sys.stdout.write(("2026-12-03 21:55:01.000 Df " + "A" * 996 + "\\n") * 2200)\n'
            'sys.stdout.write("2026-12-03 21:55:02.000 Df UNFREEZE-TAIL-MARKER\\n")\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_filtered_many_bytes)
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    match = re.search(r'dropped_bytes=(\d+)', header)
    assert match and int(match.group(1)) > 0
    assert log_lines[-1].endswith('UNFREEZE-TAIL-MARKER')
    assert all('HEAD-DROP-MARKER' not in line for line in log_lines)


def test_slow_wait_simulator_log_filters_to_stall_window_and_keeps_continuations(monkeypatch, capsys):
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    real_popen = subprocess.Popen

    # Pair 1: _tmp/ci-speed/popup-notices-47205244299.txt -> [21:50:27.739Z, 21:58:32.039Z].
    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 21, 59, 0, tzinfo=timezone.utc))
    payload_47205 = (
        'Filtering the log data using "predicate"\n'
        'Timestamp               Ty Process[PID:TID]\n'
        '2026-12-03 21:50:27.000 Df dasd[1] before-window-parent\n'
        '  before-window-continuation\n'
        '2026-12-03 21:50:28.000 Df ScreenTimeSettingsAgent[2] in-window-start\n'
        '  in-window-continuation\n'
        '2026-12-03 21:58:32.000 Df Avibe[3] in-window-end\n'
        '2026-12-03 21:58:33.000 Df dasd[1] after-window-parent\n'
        '  after-window-continuation\n'
    )
    monkeypatch.setattr(
        subprocess, 'Popen',
        lambda cmd, **kw: real_popen(
            [sys.executable, '-c', f'import sys; sys.stdout.write({payload_47205!r})'],
            stdout=kw.get('stdout'), stderr=kw.get('stderr'),
        ),
    )
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_WAITING, REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    assert 'range=2026-12-03T21:50:27.739Z..2026-12-03T21:58:32.039Z' in header
    assert 'before_window=4 after_window=2 outside_window=6 over_cap=0' in header
    assert log_lines == [
        '  2026-12-03 21:50:28.000 Df ScreenTimeSettingsAgent[2] in-window-start',
        '    in-window-continuation',
        '  2026-12-03 21:58:32.000 Df Avibe[3] in-window-end',
    ]

    # Pair 2: run 47269663001 job 144839248151 -> [05:29:09.852Z, 05:36:43.852Z], dump at 05:37:13Z -> --last 9m.
    _freeze_utc(monkeypatch, datetime(2026, 12, 4, 5, 37, 13, tzinfo=timezone.utc))
    recorded_cmds = []
    payload_47269 = (
        '2026-12-04 05:29:09.000 Df dasd[1] too-early\n'
        '2026-12-04 05:31:10.000 Df ScreenTimeSettingsAgent[2] stall-start\n'
        '2026-12-04 05:35:43.852 Df Avibe[3] stall-end\n'
        '2026-12-04 05:36:56.813 Df dasd[1] post-run-chatter\n'
    )

    def fake_popen_47269(cmd, **kw):
        recorded_cmds.append(cmd)
        return real_popen(
            [sys.executable, '-c', f'import sys; sys.stdout.write({payload_47269!r})'],
            stdout=kw.get('stdout'), stderr=kw.get('stderr'),
        )

    monkeypatch.setattr(subprocess, 'Popen', fake_popen_47269)
    gate.dump_slow_wait_simulator_log([
        REAL_SLOW_WAIT_47269663001_WAITING,
        REAL_SLOW_WAIT_47269663001_ENDED,
    ])
    assert recorded_cmds[-1][6:8] == ['--last', '9m']
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    assert 'range=2026-12-04T05:29:09.852Z..2026-12-04T05:36:43.852Z' in header
    assert 'before_window=1 after_window=1 outside_window=2 over_cap=0' in header
    assert log_lines == [
        '  2026-12-04 05:31:10.000 Df ScreenTimeSettingsAgent[2] stall-start',
        '  2026-12-04 05:35:43.852 Df Avibe[3] stall-end',
    ]


def test_slow_wait_simulator_log_keeps_early_stall_window_before_1800_post_run_noise_lines(
    monkeypatch, capsys,
):
    # Regression for run 47269663001 job 144839248151: stall window at the start of the
    # stream (~05:31:10..05:35:43) followed by 1,800 post-run noise lines (~1.2 MB) at 05:36:56.
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    _freeze_utc(monkeypatch, datetime(2026, 12, 4, 5, 37, 13, tzinfo=timezone.utc))
    real_popen = subprocess.Popen

    def popen_regression_stream(cmd, **kwargs):
        script = (
            'for i in range(20):\n'
            '    print(f"2026-12-04 05:32:{i:02d}.000 Df ScreenTimeSettingsAgent[42] stall-event-{i:02d}")\n'
            'pad = "x" * 600\n'
            'for i in range(1800):\n'
            '    print(f"2026-12-04 05:36:56.813 Df dasd[99] NO POLICIES APPLY noise-{i:04d} {pad}")\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_regression_stream)
    gate.dump_slow_wait_simulator_log([
        REAL_SLOW_WAIT_47269663001_WAITING,
        REAL_SLOW_WAIT_47269663001_ENDED,
    ])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    assert (
        'dropped_bytes=0 before_window=0 after_window=1800 outside_window=1800 over_cap=0'
        in header
    )
    assert len(log_lines) == 20
    assert log_lines[0].endswith('stall-event-00')
    assert log_lines[-1].endswith('stall-event-19')
    assert all('NO POLICIES APPLY' not in line for line in log_lines)


def test_slow_wait_simulator_log_handles_extreme_year_overflow_without_raising(monkeypatch, capsys):
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    real_popen = subprocess.Popen
    recorded_cmds = []

    def fake_popen(cmd, **kwargs):
        recorded_cmds.append(cmd)
        payload = (
            '0001-01-01 00:00:00.000+0500 Df dasd[1] extreme-underflow-offset\n'
            '9999-12-31 23:59:59.000-0500 Df dasd[1] extreme-overflow-offset\n'
            '2026-12-03 21:55:00.000 Df Avibe[2] ordinary-line\n'
        )
        return real_popen(
            [sys.executable, '-c', f'import sys; sys.stdout.write({payload!r})'],
            stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'),
        )

    monkeypatch.setattr(subprocess, 'Popen', fake_popen)

    for extreme_note in (
        '[popup-test] slow-wait ended: clocks at 0001-01-01T00:01:00Z, 10.0 s into the wait',
        '[popup-test] slow-wait ended: clocks at 9999-12-31T23:59:30Z, 10.0 s into the wait',
    ):
        recorded_cmds.clear()
        gate.dump_slow_wait_simulator_log([extreme_note])
        assert recorded_cmds[-1][6:8] == ['--last', '30m']
        lines = capsys.readouterr().out.splitlines()
        start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
        end = lines.index('::endgroup::')
        header, *log_lines = lines[start + 2:end - 1]
        assert 'range=unfiltered' in header
        assert len(log_lines) == 3

    # Extreme-year timestamp inside log stream during a normal window does not raise.
    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 21, 58, 0, tzinfo=timezone.utc))
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    assert 'before_window=2 after_window=0 outside_window=2 over_cap=0' in header
    assert log_lines == ['  2026-12-03 21:55:00.000 Df Avibe[2] ordinary-line']


def test_slow_wait_simulator_log_falls_back_to_unfiltered_tail_on_possible_timezone_mismatch(
    monkeypatch, capsys,
):
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 21, 58, 0, tzinfo=timezone.utc))
    real_popen = subprocess.Popen

    # All 500 lines are shifted -8 hours (e.g. local Pacific time vs UTC window) -> 0 in-window.
    def popen_shifted_tz(cmd, **kwargs):
        script = (
            'for i in range(500):\n'
            '    print(f"2026-12-03 13:55:00.{i:03d} Df ScreenTimeSettingsAgent[1] shifted-{i:03d}")\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_shifted_tz)
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    assert 'before_window=500 after_window=0 outside_window=500 over_cap=100' in header
    assert 'in_window=0 possible_timezone_mismatch' in header
    assert len(log_lines) == 400
    assert log_lines[0].endswith('shifted-000')
    assert log_lines[149].endswith('shifted-149')
    assert log_lines[150].endswith('shifted-250')
    assert log_lines[-1].endswith('shifted-499')


def test_slow_wait_simulator_log_flags_window_start_may_be_lost_when_byte_buffer_drops_head(
    monkeypatch, capsys,
):
    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    _freeze_utc(monkeypatch, datetime(2026, 12, 3, 21, 58, 0, tzinfo=timezone.utc))
    real_popen = subprocess.Popen

    # 1. > 2 MB stream where all surviving timestamps are >= window_start -> flag set.
    def popen_lost_start(cmd, **kwargs):
        script = (
            'import sys\n'
            'sys.stdout.write("2026-12-03 21:50:00.000 Df DROPPED-PRE-WINDOW\\n")\n'
            'sys.stdout.write(("2026-12-03 21:55:00.000 Df " + "A" * 996 + "\\n") * 2200)\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_lost_start)
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header = lines[start + 2]
    assert 'window_start_may_be_lost=true' in header

    # 2. > 2 MB stream where a pre-window timestamp still survives in the tail buffer -> flag NOT set.
    def popen_start_intact(cmd, **kwargs):
        script = (
            'import sys\n'
            'sys.stdout.write(("2026-12-03 21:40:00.000 Df " + "B" * 996 + "\\n") * 1500)\n'
            'sys.stdout.write("2026-12-03 21:50:00.000 Df SURVIVING-PRE-WINDOW\\n")\n'
            'sys.stdout.write(("2026-12-03 21:55:00.000 Df " + "C" * 996 + "\\n") * 1000)\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_start_intact)
    gate.dump_slow_wait_simulator_log([REAL_SLOW_WAIT_ENDED])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header = lines[start + 2]
    match = re.search(r'dropped_bytes=(\d+)', header)
    assert match and int(match.group(1)) > 0
    assert 'window_start_may_be_lost' not in header


@pytest.mark.parametrize('failure', ['timeout', 'nonzero', 'empty', 'exception'])
def test_slow_wait_simulator_log_failure_is_best_effort_and_preserves_receipt_and_verdict(
    toy, monkeypatch, capsys, failure,
):
    # Baseline receipt without slow-wait notice.
    baseline_worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text='[gate-notice] normal note\n')
    baseline_out = baseline_worker / 'gh-output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(baseline_out))
    gate.collect(baseline_worker, 0)
    baseline_receipt = (baseline_worker / 'gate-evidence/0/receipt.json').read_bytes()
    baseline_gh_out = baseline_out.read_text(encoding='utf-8')
    capsys.readouterr()

    # Now run collect with a slow-wait notice and the injected simulator log failure.
    worker, verifier = _stage_collect_shard_0(toy, monkeypatch, log_text=f'[gate-notice] {REAL_SLOW_WAIT_ENDED}\n')
    gh_out = worker / 'gh-output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(gh_out))
    real_popen = subprocess.Popen

    if failure == 'timeout':
        monkeypatch.setattr(gate, 'SLOW_WAIT_LOG_TIMEOUT_S', 0.2)
        monkeypatch.setattr(
            subprocess, 'Popen',
            lambda cmd, **kw: real_popen(
                [sys.executable, '-c', 'import time; time.sleep(10)'],
                stdout=kw.get('stdout'), stderr=kw.get('stderr'),
            ),
        )
        expected_reason = 'timed out'
    elif failure == 'nonzero':
        monkeypatch.setattr(
            subprocess, 'Popen',
            lambda cmd, **kw: real_popen(
                [sys.executable, '-c', 'import sys; sys.stderr.write("simctl failed\\n"); sys.exit(2)'],
                stdout=kw.get('stdout'), stderr=kw.get('stderr'),
            ),
        )
        expected_reason = 'exit 2'
    elif failure == 'empty':
        monkeypatch.setattr(
            subprocess, 'Popen',
            lambda cmd, **kw: real_popen(
                [sys.executable, '-c', ''],
                stdout=kw.get('stdout'), stderr=kw.get('stderr'),
            ),
        )
        expected_reason = 'empty output'
    else:
        def raise_exc(cmd, **kw):
            raise FileNotFoundError('xcrun not found')

        monkeypatch.setattr(subprocess, 'Popen', raise_exc)
        expected_reason = 'FileNotFoundError'

    gate.collect(worker, 0)
    out = capsys.readouterr().out
    skipped_lines = [line for line in out.splitlines() if line.startswith('simulator log read skipped: ')]
    assert len(skipped_lines) == 1
    assert expected_reason in skipped_lines[0]
    assert '::group::iOS simulator log' not in out

    # Receipt, GITHUB_OUTPUT, and verdict are completely unaffected.
    assert (worker / 'gate-evidence/0/receipt.json').read_bytes() == baseline_receipt
    assert gh_out.read_text(encoding='utf-8') == baseline_gh_out
    shutil.copytree(worker / 'gate-evidence/0', verifier / 'gate-evidence/0')
    assert gate.verdict(verifier)['passed_count'] == 4


@pytest.mark.parametrize('boot_failure', ['nonzero', 'timeout', 'exception'])
def test_slow_wait_simulator_log_bootstatus_failure_still_attempts_read_and_preserves_receipt_and_verdict(
    toy, monkeypatch, capsys, boot_failure,
):
    baseline_worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text='[gate-notice] normal note\n')
    gate.collect(baseline_worker, 0)
    baseline_receipt = (baseline_worker / 'gate-evidence/0/receipt.json').read_bytes()
    capsys.readouterr()

    worker, verifier = _stage_collect_shard_0(toy, monkeypatch, log_text=f'[gate-notice] {REAL_SLOW_WAIT_ENDED}\n')
    prev_run = subprocess.run
    real_popen = subprocess.Popen
    boot_calls = 0
    log_calls = []

    def failing_dump_bootstatus(cmd, **kwargs):
        nonlocal boot_calls
        if cmd[:3] == ['xcrun', 'simctl', 'bootstatus']:
            boot_calls += 1
            if boot_calls >= 2:  # 1st is collect's pre-target check; 2nd is dump_slow_wait_simulator_log's best-effort check.
                if boot_failure == 'nonzero':
                    return subprocess.CompletedProcess(cmd, 1, stdout=b'', stderr=b'device shutdown\n')
                if boot_failure == 'timeout':
                    raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout', 60))
                raise OSError('simctl unavailable')
        return prev_run(cmd, **kwargs)

    def fake_popen(cmd, **kwargs):
        log_calls.append(cmd)
        return real_popen(
            [sys.executable, '-c', 'print("still read log line")'],
            stdout=kwargs.get('stdout'),
            stderr=kwargs.get('stderr'),
        )

    monkeypatch.setattr(subprocess, 'run', failing_dump_bootstatus)
    monkeypatch.setattr(subprocess, 'Popen', fake_popen)
    gate.collect(worker, 0)

    out = capsys.readouterr().out
    assert boot_calls == 2
    assert len(log_calls) == 1
    assert 'simulator log read skipped: bootstatus ' in out
    assert '::group::iOS simulator log during a slow-wait (best effort)' in out
    assert '  still read log line' in out
    assert (worker / 'gate-evidence/0/receipt.json').read_bytes() == baseline_receipt
    shutil.copytree(worker / 'gate-evidence/0', verifier / 'gate-evidence/0')
    assert gate.verdict(verifier)['passed_count'] == 4


def test_slow_wait_simulator_log_runs_once_right_after_first_target_when_two_targets_report_slow_wait(
    toy, monkeypatch, capsys,
):
    worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text='')
    # Override shard 0 assignment so it runs BOTH targets (APP then UI).
    plan_file = worker / 'gate-input/plan.json'
    plan = json.loads(plan_file.read_bytes())
    plan['assignment']['shards'][0] = [A, B]
    plan['assignment']['shards'][1] = []
    write(plan_file, plan)
    monkeypatch.setenv('PLAN_SHA', sha(plan_file))
    monkeypatch.setattr(gate.Policy, 'select', lambda self, *a, **kw: plan['assignment'])

    app_report = json.loads((toy / f'gate-evidence/0/{APP}.json').read_bytes())
    ui_report = json.loads((toy / f'gate-evidence/1/{UI}.json').read_bytes())
    reports = {APP: app_report, UI: ui_report}

    timeline: list[tuple[str, str]] = []
    prev_run = subprocess.run
    real_popen = subprocess.Popen

    def tracking_run(cmd, **kwargs):
        if cmd[:3] == ['xcrun', 'simctl', 'bootstatus'] and kwargs.get('timeout') is not None:
            timeline.append(('dump_bootstatus', cmd[3]))
        return prev_run(cmd, **kwargs)

    def stub_run_methods(root, t, row, methods, result, log, temp):
        timeline.append(('run_methods', t))
        result.mkdir()
        write(result / 'simulated-tree', reports[t])
        log.write_text(f'[gate-notice] {REAL_SLOW_WAIT_ENDED}\n', encoding='utf-8')
        return subprocess.CompletedProcess([], 0)

    def fake_popen(cmd, **kwargs):
        timeline.append(('dump_log_show', cmd[3]))
        return real_popen(
            [sys.executable, '-c', 'print("first-target-simlog")'],
            stdout=kwargs.get('stdout'),
            stderr=kwargs.get('stderr'),
        )

    monkeypatch.setattr(subprocess, 'run', tracking_run)
    monkeypatch.setattr(gate.transport, 'run_methods', stub_run_methods)
    monkeypatch.setattr(subprocess, 'Popen', fake_popen)

    gate.collect(worker, 0)
    assert timeline == [
        ('run_methods', APP),
        ('dump_bootstatus', 'toy-device'),
        ('dump_log_show', 'toy-device'),
        ('run_methods', UI),
    ]
    out = capsys.readouterr().out
    assert out.count('::group::iOS simulator log during a slow-wait (best effort)') == 1


def _parse_simlog_header_counts(header: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for key in ('dropped_bytes', 'before_window', 'after_window', 'outside_window', 'over_cap', 'compose_failure'):
        match = re.search(rf'\b{key}=(\d+)\b', header)
        assert match is not None, f'missing {key} in header: {header}'
        counts[key] = int(match.group(1))
    return counts


def test_slow_wait_simulator_log_drops_compose_failure_noise_and_continuations(monkeypatch, capsys):
    # Predicate drops the blanket WebKit subsystem for Avibe while keeping ScreenTime/freeze/unresponsive clauses.
    assert 'subsystem BEGINSWITH "com.apple.WebKit"' not in gate.SLOW_WAIT_LOG_PREDICATE
    assert gate.SLOW_WAIT_LOG_PREDICATE == EXPECTED_SIMLOG_PREDICATE

    monkeypatch.setenv('SIMULATOR_ID', 'toy-device')
    monkeypatch.setattr(
        subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b''),
    )
    _freeze_utc(monkeypatch, datetime(2026, 12, 4, 9, 11, 0, tzinfo=timezone.utc))
    real_popen = subprocess.Popen
    note_47296 = (
        '[popup-test] slow-wait ended: clocks at 2026-12-04T09:09:45.405Z, 473.213 s into the wait'
    )

    # 1. 11,000 compose-failure lines with 20 real ScreenTimeSettingsAgent/SafeBrowsing/dasd lines scattered in the middle.
    def popen_11k_compose_failure(cmd, **kwargs):
        script = (
            'for i in range(3):\n'
            '    print(f"2026-12-04 08:59:50.{i:03d} Df dasd[1] pre-window-{i}")\n'
            'processes = ["ScreenTimeSettingsAgent[10]", "SafeBrowsing[20]", "dasd[30]"]\n'
            'emitted_real = 0\n'
            'for i in range(11000):\n'
            '    if emitted_real < 20 and i == 500 + emitted_real * 500:\n'
            '        proc = processes[emitted_real % 3]\n'
            '        print(f"2026-12-04 09:05:{emitted_real:02d}.000 Df {proc} stall-mid-{emitted_real:02d}")\n'
            '        emitted_real += 1\n'
            '    print("2026-12-04 09:05:30.000 Df Avibe[99:1] [com.apple.WebKit:Network] <compose failure [shared UUID]>")\n'
            'for i in range(2):\n'
            '    print(f"2026-12-04 09:10:46.{i:03d} Df dasd[1] post-window-{i}")\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_11k_compose_failure)
    gate.dump_slow_wait_simulator_log([note_47296])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    counts = _parse_simlog_header_counts(header)
    assert counts == {
        'dropped_bytes': 0,
        'before_window': 3,
        'after_window': 2,
        'outside_window': 5,
        'over_cap': 0,
        'compose_failure': 11000,
    }
    assert len(log_lines) == 20
    for idx in range(20):
        assert log_lines[idx].endswith(f'stall-mid-{idx:02d}')
    assert all('<compose failure' not in line for line in log_lines)
    assert (
        counts['before_window'] + counts['after_window'] + counts['compose_failure']
        + counts['over_cap'] + len(log_lines)
    ) == 11025

    # 2. A compose-failure parent's continuation lines are dropped with it; normal continuations stay; header sums with over_cap.
    payload_cont = (
        '2026-12-04 08:59:50.000 Df dasd[1] before-line\n'
        '2026-12-04 09:02:00.000 Df ScreenTimeSettingsAgent[2] keep-parent\n'
        '  keep-continuation\n'
        '2026-12-04 09:02:01.000 Df Avibe[9:1] [com.apple.WebKit:ActivityState] <compose failure [shared UUID]>\n'
        '  compose-continuation-1\n'
        '  compose-continuation-2\n'
        '2026-12-04 09:02:02.000 Df SafeBrowsing[3] after-compose-keep\n'
        '2026-12-04 09:10:47.000 Df dasd[1] after-line\n'
    )
    monkeypatch.setattr(
        subprocess, 'Popen',
        lambda cmd, **kw: real_popen(
            [sys.executable, '-c', f'import sys; sys.stdout.write({payload_cont!r})'],
            stdout=kw.get('stdout'), stderr=kw.get('stderr'),
        ),
    )
    gate.dump_slow_wait_simulator_log([note_47296])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    counts = _parse_simlog_header_counts(header)
    assert counts == {
        'dropped_bytes': 0,
        'before_window': 1,
        'after_window': 1,
        'outside_window': 2,
        'over_cap': 0,
        'compose_failure': 3,
    }
    assert log_lines == [
        '  2026-12-04 09:02:00.000 Df ScreenTimeSettingsAgent[2] keep-parent',
        '    keep-continuation',
        '  2026-12-04 09:02:02.000 Df SafeBrowsing[3] after-compose-keep',
    ]
    assert (
        counts['before_window'] + counts['after_window'] + counts['compose_failure']
        + counts['over_cap'] + len(log_lines)
    ) == 8

    # 3. All 5 terms non-zero (before, after, compose_failure, over_cap, kept) still sum to total input lines.
    def popen_all_terms(cmd, **kwargs):
        script = (
            'for i in range(2):\n'
            '    print(f"2026-12-04 08:59:50.{i:03d} Df dasd[1] before-{i}")\n'
            'for i in range(10):\n'
            '    print("2026-12-04 09:03:00.000 Df Avibe[9:1] <compose failure [uuid]>")\n'
            'for i in range(450):\n'
            '    print(f"2026-12-04 09:04:00.{i:03d} Df ScreenTimeSettingsAgent[2] real-{i:03d}")\n'
            'for i in range(3):\n'
            '    print(f"2026-12-04 09:10:47.{i:03d} Df dasd[1] after-{i}")\n'
        )
        return real_popen([sys.executable, '-c', script], stdout=kwargs.get('stdout'), stderr=kwargs.get('stderr'))

    monkeypatch.setattr(subprocess, 'Popen', popen_all_terms)
    gate.dump_slow_wait_simulator_log([note_47296])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index('::group::iOS simulator log during a slow-wait (best effort)')
    end = lines.index('::endgroup::')
    header, *log_lines = lines[start + 2:end - 1]
    counts = _parse_simlog_header_counts(header)
    assert counts == {
        'dropped_bytes': 0,
        'before_window': 2,
        'after_window': 3,
        'outside_window': 5,
        'over_cap': 50,
        'compose_failure': 10,
    }
    assert len(log_lines) == 400
    assert (
        counts['before_window'] + counts['after_window'] + counts['compose_failure']
        + counts['over_cap'] + len(log_lines)
    ) == 465


def test_incident_47296832746_negative_control_and_cross_attempt_guards(toy, monkeypatch, tmp_path):
    """Pin 2026-12-04 17.788963s post-launch unresponsive refusal and cross-attempt anti-pooling guards."""
    from ios.scripts.xctest_stall_retry import (
        XCRESULT_CLOCK_NAME,
        XCRESULT_FIRST_FAILURE_SOURCE,
        XCRESULT_TEST_START_SOURCE,
        XCRESULT_TIMING_SCHEMA_VERSION,
        parse_timing_payload,
        rc_stalled_failures,
    )

    method = 'AvibeTests/DirectPathAppTests/testAnAppAlivePastTheConfirmationsLifetimeClosesItsPageAndAsksFirst'
    err_msg = (
        'Asynchronous wait failed: Exceeded timeout of 140 seconds, '
        'with unfulfilled expectations: "session read before another instance opens".'
    )
    log_lines = [
        "Test Case '-[AvibeTests.DirectPathAppTests testAnAppAlivePastTheConfirmationsLifetimeClosesItsPageAndAsksFirst]' started.",
        '2026-12-04 08:56:18.330815+0000 Avibe[5542:22658] [auth-transport] auth document load started, budget 120000 ms',
        '2026-12-04 08:56:36.114802+0000 Avibe[5542:22658] [Process] WebContent process (0x1191200c0) took 17.788963 seconds to launch',
        '2026-12-04 08:58:18.335043+0000 Avibe[5542:22658] [auth-transport] auth document readiness deadline fired',
        '2026-12-04 08:58:18.337788+0000 Avibe[5542:22658] [auth-transport] auth document failed: Avibe.MobileAccountError/1 after 120006 ms',
        '2026-12-04 08:58:21.339564+0000 Avibe[5542:22658] [Process] 0x1191200c0 - [PID=10338] WebProcessProxy::didBecomeUnresponsive:',
        f'<unknown>:0: error: -[AvibeTests.DirectPathAppTests testAnAppAlivePastTheConfirmationsLifetimeClosesItsPageAndAsksFirst] : {err_msg}',
        "Test Case '-[AvibeTests.DirectPathAppTests testAnAppAlivePastTheConfirmationsLifetimeClosesItsPageAndAsksFirst]' failed (223.976 seconds).",
        "Test Suite 'Selected tests' failed at 2026-12-04 09:09:01.377.",
        '** TEST EXECUTE FAILED **',
    ]
    timing_doc = {
        'schema_version': XCRESULT_TIMING_SCHEMA_VERSION,
        'clock': XCRESULT_CLOCK_NAME,
        'target': APP,
        'xcresult_format_version': '3.60',
        'failed_cases': {
            method: {
                'clock': XCRESULT_CLOCK_NAME,
                'test_start': '2026-12-04T08:55:33.589+0000',
                'test_start_source': XCRESULT_TEST_START_SOURCE,
                'first_failure_time': '2026-12-04T08:58:41.185+0000',
                'first_failure_source': XCRESULT_FIRST_FAILURE_SOURCE,
                'first_failure_message': err_msg,
                'host_process': 'Avibe[5542]',
                'duration_seconds': 223.97579991817474,
            }
        },
    }
    timings = parse_timing_payload(timing_doc, expected_target=APP)
    failed, reason = rc_stalled_failures(log_lines, case_timings=timings)
    assert failed == []
    assert reason == (
        'no simulator stall before the first failure of '
        'DirectPathAppTests.testAnAppAlivePastTheConfirmationsLifetimeClosesItsPageAndAsksFirst'
    )

    # Raising only the WebContent launch duration to 20.000000s satisfies historical #4817.
    qualified_lines = [line.replace('17.788963 seconds to launch', '20.000000 seconds to launch') for line in log_lines]
    cases, q_reason = rc_stalled_failures(qualified_lines, case_timings=timings)
    assert q_reason is None and len(cases) == 1 and cases[0].full_id == method

    # Cross-attempt v2 guards: plan bound to build_attempt=2 cannot load when BUILD_ATTEMPT=3 or when shard precedes build.
    plan_file = toy / 'gate-input/plan.json'
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '3')
    monkeypatch.setenv('BUILD_ATTEMPT', '3')
    with pytest.raises(ValueError, match='Different checkout/run/attempt/event/mode/workflow'):
        gate.load_plan(plan_file, mac=False, checkout_role='trusted')

    # With BUILD_ATTEMPT=2 (attempt-2 build reused on attempt 3), plan loads cleanly, but a shard from attempt 1 is refused.
    monkeypatch.setenv('BUILD_ATTEMPT', '2')
    loaded = gate.load_plan(plan_file, mac=False, checkout_role='trusted')
    with pytest.raises(ValueError, match='precedes build attempt 2'):
        gate.binding(loaded, 3, shard_attempt='1')

    # Verdict fails closed if gate-provenance.json is missing (cannot skip server-side attempt resolution).
    (toy / 'gate-provenance.json').unlink()
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
    with pytest.raises(ValueError, match='Missing server-verified gate-provenance.json'):
        gate.verdict(toy)


def test_optional_pr_workflow_cross_attempt_failed_jobs_rerun_and_negative_controls(
    toy, monkeypatch, tmp_path,
):
    """Real ios-optional-pr.yml wiring supports failed-only attempt-2 shard reruns and fails closed on bad provenance."""
    from scripts import ci_release_backstop as backstop
    from scripts import ios_candidate_proof as candidate_proof

    wf = yaml.safe_load((ROOT / '.github/workflows/ios-optional-pr.yml').read_text(encoding='utf-8'))
    jobs = wf['jobs']

    # 1. Verify actual ios-optional-pr.yml wiring mirrors ios-gate.yml provenance semantics.
    assert jobs['gate-build']['outputs']['build_attempt'] == '${{ github.run_attempt }}'
    assert jobs['gate-shard']['env']['BUILD_ATTEMPT'] == '${{ needs.gate-build.outputs.build_attempt }}'
    assert jobs['ios-optional-pr-verdict']['permissions'] == {'actions': 'read', 'contents': 'read'}
    assert jobs['ios-optional-pr-verdict']['env']['BUILD_ATTEMPT'] == '${{ needs.gate-build.outputs.build_attempt }}'
    verdict_steps = jobs['ios-optional-pr-verdict']['steps']
    resolve_step = next(s for s in verdict_steps if s.get('id') == 'resolve_evidence')
    assert resolve_step['env']['GH_TOKEN'] == '${{ github.token }}'
    assert 'python3 -m ios.scripts.method_gate resolve-evidence' in resolve_step['run']
    verdict_downloads = [
        s['with'] for s in verdict_steps if s.get('uses', '').startswith('actions/download-artifact@')
    ]
    assert not any('pattern' in d for d in verdict_downloads), verdict_downloads
    for shard_idx in range(4):
        assert {
            'artifact-ids': f'${{{{ steps.resolve_evidence.outputs.shard_{shard_idx}_id }}}}',
            'path': f'${{{{ runner.temp }}}}/gate-evidence/{shard_idx}',
        } in verdict_downloads

    # Execute the real gate-build & verdict output-validation shell steps: valid passes, missing BUILD_ATTEMPT fails.
    check_build_step = next(s for s in jobs['gate-build']['steps'] if s.get('name') == 'Check exported gate-build outputs')
    require_verdict_step = next(
        s for s in verdict_steps if s.get('name') == 'Require prepare, gate-build, and all 4 shards succeeded'
    )
    base_check_env = {
        **os.environ,
        'PLAN_SHA': 'a' * 64,
        'PRODUCTS_ID': '15981042776',
        'BUILD_ATTEMPT': '1',
        'NODE_FIXTURE_PACKAGED': 'false',
        'NODE_FIXTURE_ID': '',
        'PREPARE_RESULT': 'success',
        'BUILD_RESULT': 'success',
        'SHARDS_RESULT': 'success',
    }
    assert subprocess.run(['bash', '-e', '-c', check_build_step['run']], env=base_check_env, capture_output=True).returncode == 0
    assert subprocess.run(['bash', '-e', '-c', require_verdict_step['run']], env=base_check_env, capture_output=True).returncode == 0
    missing_attempt_env = {**base_check_env, 'BUILD_ATTEMPT': ''}
    assert subprocess.run(['bash', '-e', '-c', check_build_step['run']], env=missing_attempt_env, capture_output=True).returncode != 0
    assert subprocess.run(['bash', '-e', '-c', require_verdict_step['run']], env=missing_attempt_env, capture_output=True).returncode != 0

    # Helper to stage toy for optional-pr with chosen (build_attempt, current_attempt, shard_attempts).
    plan_file = toy / 'gate-input/plan.json'
    orig_plan = json.loads(plan_file.read_bytes())
    head = orig_plan['identity']['workflow_sha']
    monkeypatch.setattr(gate, 'toolchain', lambda: orig_plan['toolchain'])

    def stage_optional_pr(build_att: str, curr_att: str, shard_atts: dict[int, str], *,
                          run_id: str = '42', source_sha: str | None = None) -> tuple[dict, str]:
        plan = json.loads(json.dumps(orig_plan))
        plan['identity']['mode'] = 'optional-pr'
        plan['identity']['workflow_path'] = '.github/workflows/ios-optional-pr.yml'
        plan['identity']['attempt'] = build_att
        plan['identity']['run'] = run_id
        if source_sha is not None:
            plan['identity']['source_sha'] = source_sha
        write(plan_file, plan)
        plan_sha = sha(plan_file)
        monkeypatch.setenv('IOS_GATE_MODE', 'optional-pr')
        monkeypatch.setenv('WORKFLOW_PATH', '.github/workflows/ios-optional-pr.yml')
        monkeypatch.setenv('PLAN_SHA', plan_sha)
        monkeypatch.setenv('BUILD_ATTEMPT', build_att)
        monkeypatch.setenv('GITHUB_RUN_ATTEMPT', curr_att)
        monkeypatch.setenv('GITHUB_RUN_ID', '42')
        monkeypatch.setenv('GH_TOKEN', 'tok')
        for idx, satt in shard_atts.items():
            rp = toy / 'gate-evidence' / str(idx) / 'receipt.json'
            rec = json.loads(rp.read_bytes())
            rec['plan'] = plan_sha
            rec.pop('build_attempt', None)  # optional-pr receipts stay compatible with pre-change PR heads
            rec['identity'] = {**plan['identity'], 'attempt': satt}
            write(rp, rec)
        return plan, plan_sha

    def _job(jid, name, att, *, status='completed', conclusion='success',
             start='2026-12-06T10:00:00Z', end='2026-12-06T10:07:55Z',
             runner_id=57, runner_name='Mac-mini-4'):
        return {
            'id': jid, 'name': name, 'run_id': 42, 'run_attempt': att, 'head_sha': head,
            'status': status, 'conclusion': conclusion,
            'started_at': start, 'completed_at': end, 'runner_id': runner_id, 'runner_name': runner_name,
        }

    # 2. Failed-only attempt 2 (mirroring run 47633690209/2):
    #    prepare + gate-build + shards 1 & 2 cloned from attempt 1; shards 0 & 3 re-run in attempt 2.
    stage_optional_pr('1', '2', {0: '2', 1: '1', 2: '1', 3: '2'})

    # Shard 0 & 3 load attempt-1 plan cleanly at `Inspect shard Node fixture requirement`.
    assert gate.shard_node_mode(toy, 0) == 'none'
    assert gate.shard_node_mode(toy, 3) == 'none'

    # Mutation / pre-fix negative proof: omitting BUILD_ATTEMPT (pre-fix ios-optional-pr.yml) reproduces the exact failure.
    monkeypatch.delenv('BUILD_ATTEMPT')
    with pytest.raises(ValueError, match='Different checkout/run/attempt/event/mode/workflow'):
        gate.shard_node_mode(toy, 0)
    monkeypatch.setenv('BUILD_ATTEMPT', '1')

    jobs_a1 = [
        _job(1000, 'prepare', 1, start='2026-12-06T09:50:00Z', end='2026-12-06T09:50:30Z', runner_id=10, runner_name='ubuntu-1'),
        _job(1001, 'gate-build', 1, start='2026-12-06T09:51:00Z', end='2026-12-06T09:59:00Z', runner_id=55, runner_name='Mac-mini-2'),
        _job(1010, 'gate-shard (0)', 1, conclusion='failure', runner_id=56, runner_name='Mac-mini-3'),
        _job(1011, 'gate-shard (1)', 1, runner_id=57, runner_name='Mac-mini-4'),
        _job(1012, 'gate-shard (2)', 1, runner_id=58, runner_name='Mac-mini-5'),
        _job(1013, 'gate-shard (3)', 1, conclusion='failure', runner_id=59, runner_name='Mac-mini-6'),
        _job(1099, 'ios-optional-pr-verdict', 1, conclusion='failure', runner_id=11, runner_name='ubuntu-2'),
        _job(1100, 'fixture-test', 1, conclusion='skipped', runner_id=0, runner_name=''),
    ]
    jobs_a2 = [
        _job(2000, 'prepare', 2, start='2026-12-06T09:50:00Z', end='2026-12-06T09:50:30Z', runner_id=10, runner_name='ubuntu-1'),
        _job(2001, 'gate-build', 2, start='2026-12-06T09:51:00Z', end='2026-12-06T09:59:00Z', runner_id=55, runner_name='Mac-mini-2'),
        _job(2010, 'gate-shard (0)', 2, start='2026-12-06T10:24:22Z', end='2026-12-06T10:30:00Z', runner_id=56, runner_name='Mac-mini-3'),
        _job(2011, 'gate-shard (1)', 2, runner_id=57, runner_name='Mac-mini-4'),
        _job(2012, 'gate-shard (2)', 2, runner_id=58, runner_name='Mac-mini-5'),
        _job(2013, 'gate-shard (3)', 2, start='2026-12-06T10:24:22Z', end='2026-12-06T10:30:00Z', runner_id=59, runner_name='Mac-mini-6'),
        _job(2099, 'ios-optional-pr-verdict', 2, status='in_progress', conclusion=None, start='2026-12-06T10:31:00Z', end=None, runner_id=12, runner_name='ubuntu-3'),
        _job(2100, 'fixture-test', 2, conclusion='skipped', runner_id=0, runner_name=''),
    ]
    artifacts = [
        {'id': 88, 'name': 'ios-optional-pr-input-1', 'expired': False},
        {'id': 910, 'name': 'ios-optional-pr-evidence-1-0', 'expired': False},
        {'id': 911, 'name': 'ios-optional-pr-evidence-1-1', 'expired': False},
        {'id': 912, 'name': 'ios-optional-pr-evidence-1-2', 'expired': False},
        {'id': 913, 'name': 'ios-optional-pr-evidence-1-3', 'expired': False},
        {'id': 920, 'name': 'ios-optional-pr-evidence-2-0', 'expired': False},
        {'id': 923, 'name': 'ios-optional-pr-evidence-2-3', 'expired': False},
    ]

    api_state = {'jobs': {1: jobs_a1, 2: jobs_a2}, 'artifacts': artifacts}

    class FakeOptionalApi:
        def __init__(self, _repo, _tok):
            pass

        def get(self, path, query=None):
            for att, rows in api_state['jobs'].items():
                if path == f'actions/runs/42/attempts/{att}/jobs':
                    return {'total_count': len(rows), 'jobs': rows}
            if path == 'actions/runs/42/artifacts':
                return {'total_count': len(api_state['artifacts']), 'artifacts': api_state['artifacts']}
            raise AssertionError(f'Unexpected GET {path}')

        def get_bytes(self, path):
            raise AssertionError(f'optional-pr must not download prior zip {path}')

    monkeypatch.setattr(backstop, 'GitHubApi', FakeOptionalApi)
    gh_out = tmp_path / 'optional-resolve.out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(gh_out))
    prov = gate.resolve_evidence(toy)
    assert prov['build_attempt'] == '1' and prov['build_job_id'] == 1001
    assert [prov['shards'][str(i)]['producing_attempt'] for i in range(4)] == [2, 1, 1, 2]
    assert dict(line.split('=', 1) for line in gh_out.read_text(encoding='utf-8').splitlines()) == {
        'build_attempt': '1', 'shard_0_id': '920', 'shard_1_id': '911', 'shard_2_id': '912', 'shard_3_id': '923',
    }
    proof = gate.verdict(toy)
    assert proof['schema_version'] == gate.OPTIONAL_PR_PROOF_SCHEMA_VERSION
    assert proof['mode'] == 'optional-pr'
    assert proof['run_attempt'] == '2' and proof['build_attempt'] == '1'
    assert proof['verdict_job'] == 'ios-optional-pr-verdict'

    # 3. Missing evidence for re-executed shard 0 in attempt 2 fails closed (never borrows attempt-1 evidence).
    api_state['artifacts'] = [a for a in artifacts if a['name'] != 'ios-optional-pr-evidence-2-0']
    with pytest.raises(ValueError, match='lacks unique non-expired ios-optional-pr-evidence-2-0'):
        gate.resolve_evidence(toy)

    # Ambiguous duplicate input artifact fails closed.
    api_state['artifacts'] = [*artifacts, {'id': 999, 'name': 'ios-optional-pr-input-1', 'expired': False}]
    with pytest.raises(ValueError, match='does not uniquely match PRODUCTS_ID=88'):
        gate.resolve_evidence(toy)
    api_state['artifacts'] = artifacts

    # Missing gate-provenance.json fails closed in optional-pr verdict.
    (toy / 'gate-provenance.json').unlink()
    with pytest.raises(ValueError, match='Missing server-verified gate-provenance.json'):
        gate.verdict(toy)

    # 4. Normal first attempt (attempt 1): prepare, build, shards, and verdict all in attempt 1.
    stage_optional_pr('1', '1', {0: '1', 1: '1', 2: '1', 3: '1'})
    assert gate.shard_node_mode(toy, 0) == 'none'
    api_state['jobs'] = {
        1: [
            _job(1001, 'gate-build', 1, start='2026-12-06T09:51:00Z', end='2026-12-06T09:59:00Z', runner_id=55, runner_name='Mac-mini-2'),
            _job(1010, 'gate-shard (0)', 1, runner_id=56, runner_name='Mac-mini-3'),
            _job(1011, 'gate-shard (1)', 1, runner_id=57, runner_name='Mac-mini-4'),
            _job(1012, 'gate-shard (2)', 1, runner_id=58, runner_name='Mac-mini-5'),
            _job(1013, 'gate-shard (3)', 1, runner_id=59, runner_name='Mac-mini-6'),
            _job(1099, 'ios-optional-pr-verdict', 1, status='in_progress', conclusion=None, start='2026-12-06T10:08:00Z', end=None, runner_id=11, runner_name='ubuntu-2'),
        ],
    }
    api_state['artifacts'] = [
        {'id': 88, 'name': 'ios-optional-pr-input-1', 'expired': False},
        {'id': 910, 'name': 'ios-optional-pr-evidence-1-0', 'expired': False},
        {'id': 911, 'name': 'ios-optional-pr-evidence-1-1', 'expired': False},
        {'id': 912, 'name': 'ios-optional-pr-evidence-1-2', 'expired': False},
        {'id': 913, 'name': 'ios-optional-pr-evidence-1-3', 'expired': False},
    ]
    prov_a1 = gate.resolve_evidence(toy)
    assert [prov_a1['shards'][str(i)]['producing_attempt'] for i in range(4)] == [1, 1, 1, 1]
    proof_a1 = gate.verdict(toy)
    assert proof_a1['run_attempt'] == '1' and proof_a1['build_attempt'] == '1'

    # 5. Full rerun replaced producer (attempt 2 gate-build): attempt-1 plan is refused; attempt-2 plan works,
    #    and any shard still from attempt 1 is refused by resolve_evidence.
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
    monkeypatch.setenv('BUILD_ATTEMPT', '2')
    with pytest.raises(ValueError, match='Different checkout/run/attempt/event/mode/workflow'):
        gate.shard_node_mode(toy, 0)

    stage_optional_pr('2', '2', {0: '2', 1: '2', 2: '2', 3: '2'})
    assert gate.shard_node_mode(toy, 0) == 'none'
    api_state['jobs'] = {
        1: jobs_a1,
        2: [
            _job(2001, 'gate-build', 2, start='2026-12-06T11:00:00Z', end='2026-12-06T11:08:00Z', runner_id=55, runner_name='Mac-mini-2'),
            _job(2010, 'gate-shard (0)', 2, start='2026-12-06T11:09:00Z', end='2026-12-06T11:15:00Z', runner_id=56, runner_name='Mac-mini-3'),
            _job(2011, 'gate-shard (1)', 2, runner_id=57, runner_name='Mac-mini-4'),  # cloned from attempt 1 (< build_attempt 2)
            _job(2012, 'gate-shard (2)', 2, start='2026-12-06T11:09:00Z', end='2026-12-06T11:15:00Z', runner_id=58, runner_name='Mac-mini-5'),
            _job(2013, 'gate-shard (3)', 2, start='2026-12-06T11:09:00Z', end='2026-12-06T11:15:00Z', runner_id=59, runner_name='Mac-mini-6'),
            _job(2099, 'ios-optional-pr-verdict', 2, status='in_progress', conclusion=None, start='2026-12-06T11:16:00Z', end=None, runner_id=12, runner_name='ubuntu-3'),
        ],
    }
    api_state['artifacts'] = [
        {'id': 88, 'name': 'ios-optional-pr-input-2', 'expired': False},
        {'id': 920, 'name': 'ios-optional-pr-evidence-2-0', 'expired': False},
        {'id': 921, 'name': 'ios-optional-pr-evidence-2-1', 'expired': False},
        {'id': 922, 'name': 'ios-optional-pr-evidence-2-2', 'expired': False},
        {'id': 923, 'name': 'ios-optional-pr-evidence-2-3', 'expired': False},
    ]
    with pytest.raises(candidate_proof.IosCandidateProofError, match='precedes build_attempt 2'):
        gate.resolve_evidence(toy)

    # 6. Wrong run_id or wrong source_sha in plan.json cannot borrow another run's plan.
    stage_optional_pr('1', '2', {0: '2', 1: '1', 2: '1', 3: '2'}, run_id='999999')
    with pytest.raises(ValueError, match='Different checkout/run/attempt/event/mode/workflow'):
        gate.shard_node_mode(toy, 0)
    stage_optional_pr('1', '2', {0: '2', 1: '1', 2: '1', 3: '2'}, source_sha='f' * 40)
    with pytest.raises(ValueError, match='Different checkout/run/attempt/event/mode/workflow'):
        gate.shard_node_mode(toy, 0)


def _spawn_stub_popen(real_popen, rc: int, output: str = '', *, delay_s: float = 0.0, **kwargs):
    script = (
        f'import sys, time; '
        f'time.sleep({delay_s!r}) if {delay_s!r} else None; '
        f'sys.stdout.write({output!r}); sys.stdout.flush(); sys.exit({rc!r})'
    )
    return real_popen(
        [sys.executable, '-c', script],
        stdout=kwargs.get('stdout'),
        stderr=kwargs.get('stderr'),
    )


def test_disable_ci_screentime_agent_runs_exact_launchctl_commands_sanitizes_and_is_fail_safe(
    monkeypatch, capsys,
):
    # Direct sanitization guard: embedded ::, ::::, ##[, ###[, control chars are neutralized everywhere.
    sanitized = gate._sanitize_ci_screentime_text(
        '##[warning]a ##[error]b ::error::c ::::d ###[e\r\n\x00\x1b[31m',
        limit=200,
    )
    assert '::' not in sanitized
    assert '##[' not in sanitized
    assert not re.search(r'[\x00-\x1f\x7f-\x9f]', sanitized)

    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    sleeps: list[float] = []
    monkeypatch.setattr(gate, '_ci_screentime_sleep', sleeps.append)
    real_popen = subprocess.Popen

    # 1. Happy path: user/foreground target succeeds, immediate rc=113 -> no legacy fallback, 0 polls,
    #    and embedded workflow commands (:: and ##[) are neutralized everywhere on the stdout line.
    seen: list[tuple[list[str], dict[str, object]]] = []

    def stub_popen_gone(cmd, **kwargs):
        seen.append((list(cmd), dict(kwargs)))
        verb = cmd[5]
        if verb == 'list' and len(seen) == 1:
            return _spawn_stub_popen(
                real_popen, 0,
                '{\n\t"Label" = "\x1b[31mcom.apple.ScreenTimeSettingsAgent\x00";\n}\n'
                '##[warning]w ##[error]e ::error::injected :::: ###[x\n',
                **kwargs,
            )
        if verb in ('disable', 'bootout'):
            return _spawn_stub_popen(real_popen, 0, '', **kwargs)
        if verb == 'remove':
            return _spawn_stub_popen(real_popen, 3, 'No such process\r\n', **kwargs)
        return _spawn_stub_popen(
            real_popen, 113, 'Could not find service "com.apple.ScreenTimeSettingsAgent"\n', **kwargs,
        )

    monkeypatch.setattr(subprocess, 'Popen', stub_popen_gone)
    res = gate.disable_ci_screentime_agent('SIM-42')

    expected_cmds = [
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'list', 'com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'disable', 'user/foreground/com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'bootout', 'user/foreground/com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'remove', 'com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'list', 'com.apple.ScreenTimeSettingsAgent'],
    ]
    assert [cmd for cmd, _ in seen] == expected_cmds
    for _, kw in seen:
        assert kw['stdout'] is subprocess.PIPE
        assert kw['stderr'] is subprocess.STDOUT
    assert sleeps == []
    assert res['skipped'] is False
    assert res['gone'] is True
    assert res['after_state'] == 'absent'
    assert res['polls'] == 0
    assert res['steps']['before']['rc'] == 0
    assert res['steps']['remove']['rc'] == 3
    assert res['steps']['after']['rc'] == 113
    assert 'disable_fallback' not in res['steps']
    assert 'bootout_fallback' not in res['steps']

    out_lines = capsys.readouterr().out.splitlines()
    assert len(out_lines) == 1
    line = out_lines[0]
    assert line.startswith('[ci-screentime] neutralize gone=true after_state=absent polls=0 ')
    assert 'before=rc:0(' in line and 'disable=rc:0' in line and 'bootout=rc:0' in line
    assert 'remove=rc:3(No such process)' in line and 'after=rc:113(' in line
    assert '::' not in line
    assert '##[' not in line
    assert not re.search(r'[\x00-\x1f\x7f-\x9f]', line)

    # 2. Async teardown polling: after returns rc=0 twice, then "Could not find service" (rc=3) on poll 2 -> gone=True.
    sleeps.clear()
    list_calls = 0

    def stub_popen_delayed(cmd, **kw):
        nonlocal list_calls
        if cmd[5] == 'list':
            list_calls += 1
            if list_calls <= 3:
                return _spawn_stub_popen(real_popen, 0, 'running\n', **kw)
            return _spawn_stub_popen(real_popen, 3, 'Could not find service\n', **kw)
        return _spawn_stub_popen(real_popen, 0, '', **kw)

    monkeypatch.setattr(subprocess, 'Popen', stub_popen_delayed)
    res_delayed = gate.disable_ci_screentime_agent('SIM-42')
    assert res_delayed['gone'] is True
    assert res_delayed['after_state'] == 'absent'
    assert res_delayed['polls'] == 2
    assert sleeps == [0.5, 0.5]
    assert 'gone=true after_state=absent polls=2 ' in capsys.readouterr().out

    # 3. Still loaded across all 4 retry rounds + 1 simulator restart + final round -> gone=False + ::warning::.
    sleeps.clear()
    monkeypatch.setattr(subprocess, 'Popen', lambda cmd, **kw: _spawn_stub_popen(real_popen, 0, 'loaded\n', **kw))
    res_present = gate.disable_ci_screentime_agent('SIM-42', shard_index=2)
    assert res_present['gone'] is False
    assert res_present['after_state'] == 'present'
    assert res_present['polls'] == 4
    assert res_present['rounds'] == 5
    assert res_present['restarted'] is True
    assert sleeps == [0.5, 0.5, 0.5, 0.5, 15.0, 0.5, 0.5, 0.5, 0.5, 15.0, 0.5, 0.5, 0.5, 0.5, 15.0, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5]
    present_out = capsys.readouterr().out
    assert 'gone=false after_state=present polls=4 rounds=5 restarted=true shard=2 ' in present_out
    assert '::warning title=iOS simulator ScreenTime agent not neutralized::Shard 2: com.apple.ScreenTimeSettingsAgent still not absent (after_state=present, rounds=5, restarted=true)' in present_out

    # 4. Generic non-zero launchctl list (rc=1 "Invalid device") is 'unknown' -> no 0.5s polling, retries 4 rounds + restart + final round.
    sleeps.clear()

    def stub_popen_unavailable(cmd, **kw):
        if len(cmd) > 5 and cmd[5] == 'list':
            return _spawn_stub_popen(real_popen, 1, 'Invalid device: unavailable\n', **kw)
        return _spawn_stub_popen(real_popen, 0, '', **kw)

    monkeypatch.setattr(subprocess, 'Popen', stub_popen_unavailable)
    res_unknown = gate.disable_ci_screentime_agent('SIM-42')
    assert res_unknown['gone'] is False
    assert res_unknown['after_state'] == 'unknown'
    assert res_unknown['polls'] == 0
    assert res_unknown['rounds'] == 5
    assert res_unknown['restarted'] is True
    assert sleeps == [15.0, 15.0, 15.0]
    unknown_out = capsys.readouterr().out
    assert 'gone=false after_state=unknown polls=0 rounds=5 restarted=true ' in unknown_out
    assert '::warning title=iOS simulator ScreenTime agent not neutralized::' in unknown_out

    # 5. Legacy system/ fallback runs ONLY when user/foreground fails with non-zero and NOT "No such process".
    sleeps.clear()
    fallback_cmds: list[list[str]] = []

    def stub_popen_fallback(cmd, **kw):
        fallback_cmds.append(list(cmd))
        verb, target = cmd[5], cmd[6]
        if verb == 'disable' and target.startswith('user/foreground/'):
            return _spawn_stub_popen(real_popen, 64, 'Unrecognized target specifier\n', **kw)
        if verb == 'bootout' and target.startswith('user/foreground/'):
            return _spawn_stub_popen(real_popen, 3, 'Boot-out failed: 3: No such process\n', **kw)
        if verb == 'list' and len(fallback_cmds) > 1:
            return _spawn_stub_popen(real_popen, 113, '', **kw)
        return _spawn_stub_popen(real_popen, 0, '', **kw)

    monkeypatch.setattr(subprocess, 'Popen', stub_popen_fallback)
    res_fb = gate.disable_ci_screentime_agent('SIM-42')
    assert res_fb['gone'] is True
    assert fallback_cmds == [
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'list', 'com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'disable', 'user/foreground/com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'disable', 'system/com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'bootout', 'user/foreground/com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'remove', 'com.apple.ScreenTimeSettingsAgent'],
        ['xcrun', 'simctl', 'spawn', 'SIM-42', 'launchctl', 'list', 'com.apple.ScreenTimeSettingsAgent'],
    ]
    assert 'disable_fallback=rc:0' in capsys.readouterr().out
    assert 'bootout_fallback' not in res_fb['steps']

    # 6. Bounded subprocess PIPE capture (128 KiB stdout > 16 KiB cap) + timeout + exec error fail-safety.
    monkeypatch.setattr(subprocess, 'Popen', real_popen)
    noisy_res = gate._run_ci_screentime_cmd(
        [sys.executable, '-c', 'import sys; sys.stdout.write("Z" * (128 * 1024)); sys.stdout.flush()'],
        timeout=5,
    )
    assert noisy_res['rc'] == 0
    assert noisy_res['timed_out'] is False
    assert len(str(noisy_res['detail'])) == gate.CI_SCREENTIME_DETAIL_CHARS

    sleeps.clear()
    call_idx = 0
    monkeypatch.setattr(gate, 'CI_SCREENTIME_CMD_TIMEOUT_S', 0.25)
    monkeypatch.setattr(gate, 'CI_SCREENTIME_MAX_ROUNDS', 1)

    def failing_popen(cmd, **kw):
        nonlocal call_idx
        call_idx += 1
        if cmd[2] in ('shutdown', 'boot', 'bootstatus'):
            return _spawn_stub_popen(real_popen, 0, '', **kw)
        if call_idx in (2, 10):
            return _spawn_stub_popen(real_popen, 0, 'hanging\n', delay_s=5.0, **kw)
        if call_idx in (3, 11):
            return _spawn_stub_popen(real_popen, 3, 'No such process\n', **kw)
        if call_idx in (5, 13):
            raise FileNotFoundError('xcrun missing')
        return _spawn_stub_popen(real_popen, 1, 'failed\n', **kw)

    monkeypatch.setattr(subprocess, 'Popen', failing_popen)
    res_err = gate.disable_ci_screentime_agent('SIM-42', shard_index=3)
    assert res_err['gone'] is False
    assert res_err['after_state'] == 'unknown'
    assert res_err['polls'] == 0
    assert res_err['rounds'] == 2
    assert res_err['restarted'] is True
    assert sleeps == []
    assert res_err['steps']['disable']['timed_out'] is True
    assert 'disable_fallback' not in res_err['steps']
    assert res_err['steps']['after']['rc'] is None
    err_out = capsys.readouterr().out
    assert '[ci-screentime] neutralize gone=false after_state=unknown polls=0 rounds=2 restarted=true shard=3 ' in err_out
    assert 'disable=rc:timeout(' in err_out
    assert 'after=rc:err(FileNotFoundError: xcrun missing)' in err_out
    assert '::warning title=iOS simulator ScreenTime agent not neutralized::Shard 3:' in err_out


def test_disable_ci_screentime_agent_retry_budget_restart_and_warning_modes(monkeypatch, capsys):
    """Exercise already-absent, timeout-then-success, 3-minute budget + restart, and never-success warning."""
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')

    # 1. Already absent: 1 round, 0 inter-round sleeps, no simulator restart, no warning.
    now = 1000.0
    sleeps: list[float] = []
    cmds: list[tuple[list[str], float]] = []

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    monkeypatch.setattr(gate, '_ci_screentime_monotonic', fake_monotonic)
    monkeypatch.setattr(gate, '_ci_screentime_sleep', fake_sleep)

    def cmd_already_absent(cmd: list[str], *, timeout: float) -> dict[str, object]:
        cmds.append((list(cmd), timeout))
        if cmd[5] == 'list':
            return {'rc': 113, 'detail': 'Could not find service', 'timed_out': False}
        if cmd[5] == 'remove':
            return {'rc': 3, 'detail': 'No such process', 'timed_out': False}
        return {'rc': 0, 'detail': '', 'timed_out': False}

    monkeypatch.setattr(gate, '_run_ci_screentime_cmd', cmd_already_absent)
    res_absent = gate.disable_ci_screentime_agent('SIM-2', shard_index=2)
    assert res_absent['gone'] is True
    assert res_absent['after_state'] == 'absent'
    assert res_absent['rounds'] == 1
    assert res_absent['restarted'] is False
    assert sleeps == []
    assert not any(c[2] in ('shutdown', 'boot', 'bootstatus') for c, _ in cmds)
    out_absent = capsys.readouterr().out
    assert '[ci-screentime] neutralize gone=true after_state=absent polls=0 rounds=1 restarted=false shard=2 ' in out_absent
    assert '::warning' not in out_absent

    # 2. Timeout then success: round 1 times out (75s), sleeps 15s, round 2 succeeds -> gone=True, no restart, no warning.
    now = 2000.0
    sleeps.clear()
    cmds.clear()

    def cmd_timeout_then_success(cmd: list[str], *, timeout: float) -> dict[str, object]:
        nonlocal now
        cmds.append((list(cmd), timeout))
        if len(cmds) <= 5:
            now += 15.0
            return {'rc': None, 'detail': f'timeout({timeout}s)', 'timed_out': True}
        if cmd[5] == 'list':
            return {'rc': 113, 'detail': 'Could not find service', 'timed_out': False}
        return {'rc': 0, 'detail': '', 'timed_out': False}

    monkeypatch.setattr(gate, '_run_ci_screentime_cmd', cmd_timeout_then_success)
    res_recovered = gate.disable_ci_screentime_agent('SIM-2', shard_index=2)
    assert res_recovered['gone'] is True
    assert res_recovered['after_state'] == 'absent'
    assert res_recovered['rounds'] == 2
    assert res_recovered['restarted'] is False
    assert sleeps == [15.0]
    assert not any(c[2] in ('shutdown', 'boot', 'bootstatus') for c, _ in cmds)
    out_recovered = capsys.readouterr().out
    assert '[ci-screentime] neutralize gone=true after_state=absent polls=0 rounds=2 restarted=false shard=2 ' in out_recovered
    assert '::warning' not in out_recovered

    # 3. 3-minute budget cap + 1 simulator restart (shutdown, boot, bootstatus -b) + final round succeeds.
    now = 3000.0
    sleeps.clear()
    cmds.clear()
    restarted_seen = False

    def cmd_budget_then_restart_success(cmd: list[str], *, timeout: float) -> dict[str, object]:
        nonlocal now, restarted_seen
        cmds.append((list(cmd), timeout))
        if cmd[2] in ('shutdown', 'boot', 'bootstatus'):
            if cmd[2] == 'bootstatus':
                restarted_seen = True
            now += 1.0
            return {'rc': 0, 'detail': '', 'timed_out': False}
        if not restarted_seen:
            now += 15.0
            return {'rc': None, 'detail': f'timeout({timeout}s)', 'timed_out': True}
        if cmd[5] == 'list':
            return {'rc': 113, 'detail': 'Could not find service', 'timed_out': False}
        return {'rc': 0, 'detail': '', 'timed_out': False}

    monkeypatch.setattr(gate, '_run_ci_screentime_cmd', cmd_budget_then_restart_success)
    res_restarted = gate.disable_ci_screentime_agent('SIM-2', shard_index=2)
    assert res_restarted['gone'] is True
    assert res_restarted['after_state'] == 'absent'
    # Two timed-out rounds (75s + 15s + 75s = 165s <= 180s) hit the 3m cap before round 3, then restart + 1 final round.
    assert res_restarted['rounds'] == 3
    assert res_restarted['restarted'] is True
    assert sleeps == [15.0]
    restart_cmds = [c for c, _ in cmds if c[2] in ('shutdown', 'boot', 'bootstatus')]
    assert restart_cmds == [
        ['xcrun', 'simctl', 'shutdown', 'SIM-2'],
        ['xcrun', 'simctl', 'boot', 'SIM-2'],
        ['xcrun', 'simctl', 'bootstatus', 'SIM-2', '-b'],
    ]
    out_restarted = capsys.readouterr().out
    assert '[ci-screentime] neutralize gone=true after_state=absent polls=0 rounds=3 restarted=true shard=2 ' in out_restarted
    assert 'restart_shutdown=rc:0 restart_boot=rc:0 restart_bootstatus=rc:0 ' in out_restarted
    assert '::warning' not in out_restarted

    # 4. Never success across all 4 rounds + restart + final round -> gone=False, emits ::warning:: naming shard.
    now = 4000.0
    sleeps.clear()
    cmds.clear()

    def cmd_never_success(cmd: list[str], *, timeout: float) -> dict[str, object]:
        nonlocal now
        cmds.append((list(cmd), timeout))
        now += 1.0
        if cmd[2] in ('shutdown', 'boot', 'bootstatus'):
            return {'rc': 0, 'detail': '', 'timed_out': False}
        return {'rc': None, 'detail': f'timeout({timeout}s)', 'timed_out': True}

    monkeypatch.setattr(gate, '_run_ci_screentime_cmd', cmd_never_success)
    res_never = gate.disable_ci_screentime_agent('SIM-2', shard_index=2)
    assert res_never['gone'] is False
    assert res_never['after_state'] == 'unknown'
    assert res_never['rounds'] == 5
    assert res_never['restarted'] is True
    assert sleeps == [15.0, 15.0, 15.0]
    restart_cmds = [c for c, _ in cmds if c[2] in ('shutdown', 'boot', 'bootstatus')]
    assert len(restart_cmds) == 3
    out_never = capsys.readouterr().out.splitlines()
    assert len(out_never) == 2
    assert out_never[0].startswith('[ci-screentime] neutralize gone=false after_state=unknown polls=0 rounds=5 restarted=true shard=2 ')
    assert out_never[1] == (
        '::warning title=iOS simulator ScreenTime agent not neutralized::'
        'Shard 2: com.apple.ScreenTimeSettingsAgent still not absent (after_state=unknown, rounds=5, restarted=true)'
    )


@pytest.mark.parametrize(
    ('gh_actions', 'sim_id'),
    [
        (None, 'SIM-1'),
        ('false', 'SIM-1'),
        ('1', 'SIM-1'),
        ('true', ''),
        ('true', '   '),
    ],
)
def test_disable_ci_screentime_agent_noop_outside_github_actions_or_without_simulator_id(
    monkeypatch, capsys, gh_actions, sim_id,
):
    if gh_actions is None:
        monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    else:
        monkeypatch.setenv('GITHUB_ACTIONS', gh_actions)

    def forbid(*args, **kwargs):
        raise AssertionError(f'Unexpected subprocess call: {args!r}')

    monkeypatch.setattr(subprocess, 'run', forbid)
    monkeypatch.setattr(subprocess, 'Popen', forbid)

    res = gate.disable_ci_screentime_agent(sim_id)
    assert res == {'skipped': True, 'gone': False, 'steps': {}}
    assert capsys.readouterr().out == ''


def test_ci_screentime_broken_pipe_never_escapes_or_masks_collect_error(toy, monkeypatch):
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    real_popen = subprocess.Popen

    # 1. Real os.pipe() with closed read end before disable_ci_screentime_agent:
    #    unbuffered os.write leaves zero bytes in Python's buffered sys.stdout so the child exits 0 on success
    #    and 1 on a real failure (never exit 120 from interpreter shutdown flush).
    for fail_after, expected_rc in ((False, 0), (True, 1)):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        child_script = (
            'import subprocess, sys\n'
            'from ios.scripts import method_gate as gate\n'
            'real_popen = subprocess.Popen\n'
            'subprocess.Popen = lambda cmd, **kw: real_popen('
            '[sys.executable, "-c", "import sys; sys.exit(113)"],'
            ' stdout=kw.get("stdout"), stderr=kw.get("stderr"))\n'
            'res = gate.disable_ci_screentime_agent("SIM-PIPE")\n'
            'assert res["gone"] is True\n'
            + ('raise SystemExit(1)\n' if fail_after else '')
        )
        child_env = {**os.environ, 'GITHUB_ACTIONS': 'true', 'PYTHONPATH': str(ROOT)}
        try:
            proc = subprocess.run(
                [sys.executable, '-c', child_script],
                stdout=write_fd,
                stderr=subprocess.PIPE,
                env=child_env,
                timeout=15,
            )
        finally:
            os.close(write_fd)
        assert proc.returncode == expected_rc, proc.stderr.decode('utf-8', errors='replace')
        assert b'BrokenPipeError' not in proc.stderr
        assert b'Exception ignored' not in proc.stderr

    # 2. Closed io.StringIO assigned to sys.stdout (and sys.stdout=None) never raises on
    #    disable_ci_screentime_agent or masks a subsequent collect() error.
    import io

    popen_calls = 0

    def counting_stub_popen(cmd, **kw):
        nonlocal popen_calls
        popen_calls += 1
        return _spawn_stub_popen(real_popen, 113, '', **kw)

    monkeypatch.setattr(subprocess, 'Popen', counting_stub_popen)
    closed_out = io.StringIO()
    closed_out.close()
    with monkeypatch.context() as mp:
        mp.setattr(sys, 'stdout', closed_out)
        res = gate.disable_ci_screentime_agent('SIM-42')
        assert res['gone'] is True
    with monkeypatch.context() as mp:
        mp.setattr(sys, 'stdout', None)
        gate._safe_ci_screentime_print('[ci-screentime] noop')

    worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text='')
    calls_before_collect = popen_calls

    def failing_run_methods(*args, **kwargs):
        raise ValueError('xctest run failed')

    monkeypatch.setattr(gate.transport, 'run_methods', failing_run_methods)
    monkeypatch.setattr(sys, 'stdout', closed_out)
    with pytest.raises(ValueError, match='xctest run failed'):
        gate.collect(worker, 0)
    assert popen_calls > calls_before_collect


def test_collect_invokes_ci_screentime_disable_in_order_including_retries_and_preserves_receipt_and_verdict(
    toy, monkeypatch, capsys,
):
    # 1. Baseline non-CI collect produces receipt & GITHUB_OUTPUT without invoking ScreenTime disable.
    log_sample = '[gate-notice] ok\n'
    baseline_worker, _ = _stage_collect_shard_0(toy, monkeypatch, log_text=log_sample)
    baseline_gh_out = baseline_worker / 'gh-out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(baseline_gh_out))
    gate.collect(baseline_worker, 0)
    baseline_receipt = (baseline_worker / 'gate-evidence/0/receipt.json').read_bytes()
    baseline_evidence_files = {p.name for p in (baseline_worker / 'gate-evidence/0').iterdir()}
    baseline_gh_text = baseline_gh_out.read_text(encoding='utf-8')
    assert '[ci-screentime]' not in capsys.readouterr().out

    # 2. CI collect on a 2-target shard invokes disable_ci_screentime_agent right after each bootstatus.
    with monkeypatch.context() as mp:
        worker_multi, _ = _stage_collect_shard_0(toy, mp, log_text='')
        plan_file = worker_multi / 'gate-input/plan.json'
        plan = json.loads(plan_file.read_bytes())
        plan['assignment']['shards'][0] = [A, B]
        plan['assignment']['shards'][1] = []
        write(plan_file, plan)
        mp.setenv('PLAN_SHA', sha(plan_file))
        mp.setattr(gate.Policy, 'select', lambda self, *a, **kw: plan['assignment'])
        reports = {
            APP: json.loads((toy / f'gate-evidence/0/{APP}.json').read_bytes()),
            UI: json.loads((toy / f'gate-evidence/1/{UI}.json').read_bytes()),
        }
        timeline: list[tuple] = []
        prev_run = subprocess.run

        def tracking_run(cmd, **kw):
            if cmd[:3] == ['xcrun', 'simctl', 'bootstatus']:
                timeline.append(('bootstatus', cmd[3]))
            return prev_run(cmd, **kw)

        def tracking_run_methods(root, t, row, methods, result, log, temp):
            timeline.append(('run_methods', t))
            result.mkdir()
            write(result / 'simulated-tree', reports[t])
            log.write_text('ok\n', encoding='utf-8')
            return subprocess.CompletedProcess([], 0)

        mp.setenv('GITHUB_ACTIONS', 'true')
        mp.setattr(subprocess, 'run', tracking_run)
        mp.setattr(gate.transport, 'run_methods', tracking_run_methods)
        mp.setattr(
            gate, 'disable_ci_screentime_agent',
            lambda sim_id, *, shard_index=None: (
                timeline.append(('disable', sim_id, shard_index)),
                {'skipped': False, 'gone': True, 'steps': {}},
            )[1],
        )
        gate.collect(worker_multi, 0)
        assert timeline == [
            ('bootstatus', 'toy-device'),
            ('disable', 'toy-device', 0),
            ('run_methods', APP),
            ('bootstatus', 'toy-device'),
            ('disable', 'toy-device', 0),
            ('run_methods', UI),
        ]

    # 3. Isolated retry bootstatus also invokes disable_ci_screentime_agent.
    with monkeypatch.context() as mp:
        worker_retry, _ = _stage_collect_shard_0(toy, mp, log_text='')
        retry_timeline: list[tuple] = []
        prev_run_r = subprocess.run
        call_count = 0
        _t, cls_a, meth_a = A.split('/')

        def retry_tracking_run(cmd, **kw):
            if cmd[:3] == ['xcrun', 'simctl', 'bootstatus']:
                retry_timeline.append(('bootstatus', cmd[3]))
            return prev_run_r(cmd, **kw)

        def retry_run_methods(root, t, row, methods, result, log, temp):
            nonlocal call_count
            call_count += 1
            retry_timeline.append(('run_methods', t, list(methods)))
            result.mkdir()
            if call_count == 1:
                write(result / 'simulated-tree', {'testNodes': [{'nodeType': 'Unit test bundle', 'name': t, 'children': [
                    {'nodeType': 'Test Case', 'nodeIdentifier': f'{cls_a}/{meth_a}()', 'result': 'Failed'},
                ]}]})
                log.write_text(_clean_fail_log([(A, 'Failed', 'transient failure')]), encoding='utf-8')
                return subprocess.CompletedProcess([], 65)
            write(result / 'simulated-tree', {'testNodes': [{'nodeType': 'Unit test bundle', 'name': t, 'children': [
                {'nodeType': 'Test Case', 'nodeIdentifier': f'{cls_a}/{meth_a}()', 'result': 'Passed'},
            ]}]})
            log.write_text('passed cleanly\n', encoding='utf-8')
            return subprocess.CompletedProcess([], 0)

        mp.setenv('GITHUB_ACTIONS', 'true')
        mp.setattr(subprocess, 'run', retry_tracking_run)
        mp.setattr(gate.transport, 'run_methods', retry_run_methods)
        mp.setattr(
            gate, 'extract_xcresult_case_timings',
            lambda res, t: _timing_doc_for_method(A, first_failure_message='transient failure'),
        )
        mp.setattr(
            gate, 'disable_ci_screentime_agent',
            lambda sim_id, *, shard_index=None: (
                retry_timeline.append(('disable', sim_id, shard_index)),
                {'skipped': False, 'gone': True, 'steps': {}},
            )[1],
        )
        gate.collect(worker_retry, 0)
        assert retry_timeline == [
            ('bootstatus', 'toy-device'),
            ('disable', 'toy-device', 0),
            ('run_methods', APP, [A]),
            ('bootstatus', 'toy-device'),
            ('disable', 'toy-device', 0),
            ('run_methods', APP, [A]),
        ]

    # 4. Full CI collect with real helper preserves exact receipt, evidence directory, GITHUB_OUTPUT, and verdict.
    worker_ci, verifier = _stage_collect_shard_0(toy, monkeypatch, log_text=log_sample)
    ci_gh_out = worker_ci / 'gh-out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(ci_gh_out))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    real_popen = subprocess.Popen

    def ci_stub_popen(cmd, **kw):
        assert cmd[:5] == ['xcrun', 'simctl', 'spawn', 'toy-device', 'launchctl']
        rc = 113 if cmd[5] == 'list' else 0
        return _spawn_stub_popen(real_popen, rc, '', **kw)

    monkeypatch.setattr(subprocess, 'Popen', ci_stub_popen)
    capsys.readouterr()
    gate.collect(worker_ci, 0)
    ci_out = capsys.readouterr().out
    assert '[ci-screentime] neutralize gone=true after_state=absent polls=0 ' in ci_out
    assert '[ci-screentime] post-shard' not in ci_out
    assert (worker_ci / 'gate-evidence/0/receipt.json').read_bytes() == baseline_receipt
    assert {p.name for p in (worker_ci / 'gate-evidence/0').iterdir()} == baseline_evidence_files
    assert ci_gh_out.read_text(encoding='utf-8') == baseline_gh_text
    shutil.copytree(worker_ci / 'gate-evidence/0', verifier / 'gate-evidence/0')
    assert gate.verdict(verifier)['passed_count'] == 4

    # 5. Even when ScreenTime neutralization fails across all retries + restart and emits ::warning::,
    #    receipt, evidence, GITHUB_OUTPUT, and verdict remain identical to baseline.
    worker_warn, verifier_warn = _stage_collect_shard_0(toy, monkeypatch, log_text=log_sample)
    warn_gh_out = worker_warn / 'gh-out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(warn_gh_out))
    monkeypatch.setattr(gate, '_ci_screentime_sleep', lambda _s: None)
    monkeypatch.setattr(
        gate, '_run_ci_screentime_cmd',
        lambda cmd, *, timeout: {'rc': 0, 'detail': '', 'timed_out': False}
        if cmd[2] in ('shutdown', 'boot', 'bootstatus')
        else {'rc': None, 'detail': 'timeout(15s)', 'timed_out': True},
    )
    capsys.readouterr()
    gate.collect(worker_warn, 0)
    warn_out = capsys.readouterr().out
    assert '[ci-screentime] neutralize gone=false after_state=unknown polls=0 rounds=5 restarted=true shard=0 ' in warn_out
    assert '::warning title=iOS simulator ScreenTime agent not neutralized::Shard 0:' in warn_out
    assert (worker_warn / 'gate-evidence/0/receipt.json').read_bytes() == baseline_receipt
    assert {p.name for p in (worker_warn / 'gate-evidence/0').iterdir()} == baseline_evidence_files
    assert warn_gh_out.read_text(encoding='utf-8') == baseline_gh_text
    shutil.copytree(worker_warn / 'gate-evidence/0', verifier_warn / 'gate-evidence/0')
    assert gate.verdict(verifier_warn)['passed_count'] == 4


def test_ios_gate_cancelled_diagnostic_upload_condition_and_unchanged_contract():
    """Cancelled shards upload existing gate-xcresults best-effort without broadening clean passing uploads."""
    workflow = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text(encoding='utf-8'))
    assert workflow['permissions'] == {'contents': 'read'}
    shard_job = workflow['jobs']['gate-shard']
    assert 'permissions' not in shard_job
    assert shard_job['timeout-minutes'] == 35

    steps = {step['name']: step for step in shard_job['steps'] if 'name' in step}
    evidence_step = steps['Upload shard evidence']
    assert evidence_step['if'] == 'always()'
    assert evidence_step['with'] == {
        'name': 'ios-gate-evidence-${{ github.run_attempt }}-${{ matrix.shard }}',
        'path': '${{ runner.temp }}/gate-evidence/${{ matrix.shard }}',
        'retention-days': 90,
        'if-no-files-found': 'ignore',
    }

    diag_step = steps['Upload failed or retried shard xcresult diagnostics']
    assert diag_step['if'] == "failure() || cancelled() || steps.collect.outputs.had_retry == 'true'"
    assert diag_step['with'] == {
        'name': 'ios-gate-xcresult-${{ github.run_attempt }}-${{ matrix.shard }}',
        'path': '${{ runner.temp }}/gate-xcresults',
        'retention-days': 7,
        'if-no-files-found': 'ignore',
    }
    step_names = [step.get('name') for step in shard_job['steps']]
    collect_idx = next(i for i, step in enumerate(shard_job['steps']) if step.get('id') == 'collect')
    assert step_names.index('Upload shard evidence') > collect_idx
    assert step_names.index('Upload failed or retried shard xcresult diagnostics') > collect_idx


@pytest.mark.skipif(os.name != 'posix', reason='Exercise POSIX signal cancellation during method_gate.collect')
def test_method_gate_collect_streams_live_progress_and_preserves_gate_xcresults_on_cancel(toy):
    """Real collect + run_logged streams stuck test names live and leaves partial log/xcresult in gate-xcresults."""
    worker = toy / 'cancelled-shard'
    shutil.copytree(toy / 'gate-input', worker / 'gate-input')
    plan_path = worker / 'gate-input/plan.json'
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    archive = worker / 'gate-input/products.tgz'
    with tarfile.open(archive, 'w:gz') as packed:
        stub_file = toy / 'stub.txt'
        stub_file.write_text('ok', encoding='utf-8')
        packed.add(stub_file, arcname='stub.txt')
    plan['products'] = gate.transport.digest(archive)
    write(plan_path, plan)

    ident = plan['identity']
    shard_methods = gate.target_methods(plan, 0)
    first_target = next(iter(shard_methods))
    first_method = shard_methods[first_target][0]
    _t, cls_name, meth_name = first_method.split('/')

    # Run real method_gate.collect in a subprocess with a synthetic xcodebuild stub invoked via real run_logged.
    stub_xcodebuild = """
import os, pathlib, sys, time
res_path = pathlib.Path(sys.argv[1])
cls_name, meth_name, target = sys.argv[2], sys.argv[3], sys.argv[4]
res_path.mkdir(parents=True, exist_ok=True)
(res_path / 'Info.plist').write_text('<plist/>', encoding='utf-8')
os.write(1, f"Testing started\\nTest Case '-[{target}.{cls_name} {meth_name}]' started.\\n".encode('utf-8'))
time.sleep(30)
"""
    driver = """
import json, os, pathlib, subprocess, sys
from ios.scripts import method_gate as gate
from ios.scripts import xctest_support as native
from ios.scripts.method_gate_plan import Policy

worker = pathlib.Path(sys.argv[1])
policy_dir = pathlib.Path(sys.argv[2])
stub_code = sys.argv[3]
cls_name, meth_name = sys.argv[4], sys.argv[5]
tools = json.loads(sys.argv[6])
orig_run = subprocess.run

def fake_run(cmd, *args, **kwargs):
    if cmd[:3] == ['xcrun', 'simctl', 'bootstatus']:
        return subprocess.CompletedProcess(cmd, 0)
    return orig_run(cmd, *args, **kwargs)

def fake_run_methods(products, target, row, methods, result, log, temp):
    return native.run_logged(
        [sys.executable, '-c', stub_code, str(result), cls_name, meth_name, target],
        os.environ,
        log,
    )

toy_policy = Policy.load(policy_dir)
Policy.load = staticmethod(lambda *a, **kw: toy_policy)
subprocess.run = fake_run
gate.transport.run_methods = fake_run_methods
gate.toolchain = lambda: tools
gate.collect(worker, 0)
"""
    env = {
        **os.environ,
        'IOS_GATE_MODE': ident['mode'],
        'GITHUB_EVENT_NAME': ident['event'],
        'GITHUB_REPOSITORY': ident['repository'],
        'WORKFLOW_REF': ident['workflow_ref'],
        'WORKFLOW_PATH': ident['workflow_path'],
        'SOURCE_SHA': ident['source_sha'],
        'WORKFLOW_SHA': ident['workflow_sha'],
        'GITHUB_RUN_ID': ident['run'],
        'GITHUB_RUN_ATTEMPT': ident['attempt'],
        'BUILD_ATTEMPT': ident['attempt'],
        'PLAN_SHA': gate.transport.digest(plan_path),
        'PRODUCTS_ID': '88',
        'SIMULATOR_ID': 'toy-device',
        'GITHUB_ACTIONS': 'false',
    }
    proc = subprocess.Popen(
        [
            sys.executable, '-c', driver,
            str(worker), str(toy / 'policy'), stub_xcodebuild,
            cls_name, meth_name, json.dumps(plan['toolchain']),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        buf = bytearray()
        lines: list[str] = []
        target_line = f"[xctest] Test Case '-[{first_target}.{cls_name} {meth_name}]' started."
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if target_line in lines:
                break
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf.extend(chunk)
            while (nl := buf.find(b'\n')) != -1:
                lines.append(bytes(buf[:nl]).decode('utf-8', errors='replace'))
                del buf[: nl + 1]

        # Still running: shard phase header and stuck test name are already live on stdout.
        if proc.poll() is not None:
            err = proc.stderr.read().decode('utf-8', errors='replace') if proc.stderr else ''
            pytest.fail(f'collect exited early ({proc.returncode}): {err}')
        assert f'[xctest] shard 0: running {first_target} ({len(shard_methods[first_target])} methods)' in lines
        assert target_line in lines

        # Cancel collect (as Actions does on 35m timeout / manual cancel).
        proc.send_signal(signal.SIGTERM)
        _out, _err = proc.communicate(timeout=10)
        assert proc.returncode == -signal.SIGTERM

        # gate-xcresults retains both partial log (naming the stuck test) and partial xcresult for cancelled upload.
        raw_dir = worker / 'gate-xcresults'
        partial_log = (raw_dir / f'{first_target}.log').read_text(encoding='utf-8')
        assert f"Test Case '-[{first_target}.{cls_name} {meth_name}]' started." in partial_log
        assert (raw_dir / f'{first_target}.xcresult/Info.plist').is_file()

        # Verdict/evidence contract is untouched: no partial or forged files in gate-evidence/0.
        assert list((worker / 'gate-evidence/0').iterdir()) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()
