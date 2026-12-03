"""The producer catalog, two fresh workers and the verifier; no Apple processes."""
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

import pytest
import yaml

from ios.scripts import pr_xctest_shards as shards
from scripts import ci_native_pr_tests as native

TARGET = 'AvibeTests'
OTHER = 'AvibeSheetFixtureTests'
METHODS = {f'{TARGET}/Shared/test{i}' for i in range(4)}
INTEROP = native.MASTER_INTEROP + '/testInterop'
ROOT = Path(__file__).resolve().parents[1]


def write_spec(products, target, *, v2=False):
    host = '__TESTROOT__/Debug-iphonesimulator/' + target + '-Host.app'
    row = {'BlueprintName': target, 'TestHostPath': host, 'TestBundlePath': f'__TESTHOST__/PlugIns/{target}.xctest'}
    bundle = products / host.removeprefix('__TESTROOT__/') / 'PlugIns' / (target + '.xctest')
    bundle.mkdir(parents=True)
    if target == TARGET:
        shutil.copyfile(ROOT / shards.SCHEDULE_VECTORS, bundle / shards.SCHEDULE_VECTORS.name)
    data = {'TestConfigurations': [{'TestTargets': [row]}]} if v2 else {target: row, '__xctestrun_metadata__': {}}
    (products / (target + '.xctestrun')).write_bytes(plistlib.dumps(data))


def tree(methods, target):
    return {'testNodes': [{'nodeType': 'Test Plan', 'children': [
        {'nodeType': 'Unit test bundle' if target == TARGET else 'UI test bundle', 'name': target, 'children': [
            {'nodeType': 'Test Case', 'nodeIdentifier': m.split('/', 1)[1] + '()', 'result': 'Passed'} for m in methods
        ]}]}]}


@pytest.fixture
def run(tmp_path, monkeypatch):
    # Real tar, hash and file transport to two separate directories. Only Apple
    # processes and the expensive XCTest invocation are replaced by fixtures.
    producer = tmp_path / 'build'
    products = producer / shards.PRODUCTS
    products.mkdir(parents=True)
    for target in [TARGET, OTHER]:
        write_spec(products, target, v2=target == OTHER)
    binary = products / 'test-binary'
    binary.write_bytes(b'same build for both')
    binary.chmod(0o755)
    identity = ['abc123', 'run', 'attempt', 'arch', 'Xcode build', 'SDK']
    monkeypatch.setattr(shards, 'identity', lambda: identity)
    output = producer / 'output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    targets = {
        TARGET: shards.catalog(TARGET, METHODS | shards.OPT_IN | {INTEROP}, METHODS),
        OTHER: shards.catalog(OTHER, {f'{OTHER}/Shared/test{i}' for i in range(4)}, set()),
    }
    shards.pack(producer, targets, 2)
    name, sha = output.read_text().strip().split('=')
    assert name == 'plan'
    monkeypatch.setenv('PLAN_SHA', sha)
    calls = []

    def execute(products, target, row, methods, result, log, temp):
        assert binary.read_bytes() == (products / 'test-binary').read_bytes()
        assert (products / 'test-binary').stat().st_mode & 0o111
        assert shards.runfile(products, target) == row['runfile']
        result.mkdir()
        shards.save(result / 'cases', tree(methods, target))
        log.write_text('')
        calls.extend(methods)
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(shards, 'run_methods', execute)
    monkeypatch.setattr(shards, 'read_result', lambda result: json.loads((result / 'cases').read_text()))
    for index in (0, 1):
        worker = tmp_path / f'worker{index}'
        shutil.copytree(producer / 'shard-input', worker / 'shard-input')
        shards.collect(worker, index)
        shutil.copytree(worker / 'collected', tmp_path / f'results-{index}')
    assert sorted(calls) == sorted(METHODS | {f'{OTHER}/Shared/test{i}' for i in range(4)})
    return tmp_path


def split_receipts(tmp_path, monkeypatch, target, enabled, required, combined):
    records = combined['testNodes'][0]['children'][0]['children']
    plan = {'identity': ['test'], 'targets': {target: shards.catalog(target, enabled, required)}, 'remaining': 3}
    monkeypatch.setattr(shards, 'identity', lambda: ['test'])
    monkeypatch.setattr(shards, 'read_result', lambda file: json.loads((file / 'cases').read_text()))
    for index, methods in enumerate(shards.partitions(plan)):
        out = tmp_path / f'results-{index}'
        result = out / f'{target}.xcresult'
        result.mkdir(parents=True)
        shards.save(out / 'plan.json', plan)
        sha = shards.digest(out / 'plan.json')
        monkeypatch.setenv('PLAN_SHA', sha)
        shards.save(out / 'execution.json', {'index': index, 'status': {target: 0}, 'plan': sha})
        report = tree([], target)
        report['testNodes'][0]['children'][0]['children'] = [r for r in records if target + '/' + r['nodeIdentifier'][:-2] in methods]
        shards.save(result / 'cases', report)
    return plan


@pytest.mark.parametrize('touched', [False, True])
def test_secure_context_skip_matches_unsharded_selector(tmp_path, monkeypatch, capsys, touched):
    secure = TARGET + '/DirectRendezvousFetcherTests/testThisAppsWebViewsHaveNoServiceWorkerContainer'
    enabled = native.CONTRACTS | {secure}
    sources = [(native.Owners({'SharedHelper'}), True, Path('SharedHelper.swift'))]
    if touched:
        sources.append((native.Owners({'DirectRendezvousFetcherTests'}), True, Path('DirectRendezvousFetcherTests.swift')))
    selectors, required = native.selection(TARGET, sources, enabled, set())
    assert selectors == [TARGET] and (secure in required) == touched
    # Compare identical per-method records under the original broad selection
    # and the split (both the worker and final verification).
    combined = tree(sorted(enabled), TARGET)
    records = combined['testNodes'][0]['children'][0]['children']
    for record in records:
        if record['nodeIdentifier'] == secure.split('/', 1)[1] + '()':
            record['result'] = 'Skipped'
    plan = split_receipts(tmp_path, monkeypatch, TARGET, enabled, required, combined)
    index, = [i for i, methods in enumerate(shards.partitions(plan)) if secure in methods]
    def worker():
        return shards.inspect_shard(tmp_path / f'results-{index}', index, plan)
    if touched:
        for verify in (lambda: native.verify(combined, TARGET, required), worker, lambda: shards.inspect(tmp_path)):
            with pytest.raises(ValueError, match='testThisAppsWebViewsHaveNoServiceWorkerContainer'):
                verify()
    else:
        assert native.verify(combined, TARGET, required)[secure] == 'Skipped'
        assert worker()[1][secure] == 'Skipped'
        assert not shards.inspect(tmp_path)[1]
        assert capsys.readouterr().out.count(secure + ' — Skipped (not required; no passing receipt)') == 2


@pytest.mark.parametrize('mode', ['zero', 'required', 'isolated', 'no pass', 'real failure', 'unknown', 'missing', 'duplicate',
                                  'exit 65', 'exit 65 on other shard'])
def test_hold_touch_expected_failures_are_contextual_receipts(tmp_path, monkeypatch, capsys, mode):
    suite = OTHER + '/HoldTouchUITests/'
    cold1 = suite + 'testTheFirstTapAfterAColdLaunchFocusesTheInputWithNoSurfaceNamed'
    cold2 = suite + 'testTheFirstTapAfterAColdLaunchIsNoHold'
    tap = suite + 'testATapFocusesTheInputAndTheKeyboardTypesIntoIt'
    enabled = {cold1, cold2, tap}
    required = {cold1} if mode == 'required' else set()
    combined = tree(sorted(enabled), OTHER)
    records = combined['testNodes'][0]['children'][0]['children']
    normal, first, second = records
    normal['result'] = 'Skipped' if mode == 'no pass' else 'Passed'
    first['result'] = second['result'] = 'Expected Failure'
    if mode == 'real failure':
        first['result'] = 'Failed'
    elif mode == 'unknown':
        first['result'] = 'Unknown'
    elif mode == 'missing':
        records.remove(first)
    elif mode == 'duplicate':
        records.append(first)
    if mode == 'isolated':
        single = tree([cold1], OTHER)
        single['testNodes'][0]['children'][0]['children'] = [first]
        for kwargs in ({}, {'isolated': True}):
            with pytest.raises(ValueError):
                native.verify(single, OTHER, {cold1}, **kwargs)
        return
    plan = split_receipts(tmp_path, monkeypatch, OTHER, enabled, required, combined)
    def worker(i):
        return shards.inspect_shard(tmp_path / f'results-{i}', i, plan)
    if mode.startswith('exit 65'):
        # An attributed fail on shard 0 cannot pardon an Expected Failure,
        # whether the latter is on that same worker or only on worker 1.
        if mode.endswith('other shard'):
            second['result'] = 'Passed'
            path = tmp_path / f'results-0/{OTHER}.xcresult/cases'
            data = json.loads(path.read_text())
            data['testNodes'][0]['children'][0]['children'][1] = second
            shards.save(path, data)
        assert stall(tmp_path, 0, OTHER) == tap
        normal['result'] = 'Failed'
        with pytest.raises(ValueError):
            native.verify(combined, OTHER, required, stalled={tap})
        if mode.endswith('other shard'):
            assert len(worker(0)[0]) == 1 and worker(1)[1] == {cold1: 'Expected Failure'}
        else:
            with pytest.raises(ValueError):
                worker(0)
        with pytest.raises(ValueError):
            shards.inspect(tmp_path)
    elif mode == 'zero':
        baseline = native.verify(combined, OTHER, required)
        assert baseline == {cold1: 'Expected Failure', cold2: 'Expected Failure', tap: 'Passed'}
        assert worker(1)[1] == {cold1: 'Expected Failure'}  # no pass on this worker
        assert worker(0)[1] | worker(1)[1] == baseline == shards.inspect(tmp_path)[2]
        log = capsys.readouterr().out
        for name in [cold1, cold2]:
            assert name + ' — Expected Failure (not required; no passing receipt)' in log
    else:
        if mode in ('required', 'no pass'):
            with pytest.raises(ValueError):
                native.verify(combined, OTHER, required)
        if mode != 'no pass':
            with pytest.raises(ValueError):
                worker(1)
        with pytest.raises(ValueError):
            shards.inspect(tmp_path)


def test_all_skipped_is_not_a_passing_target(run):
    for index in (0, 1):
        result = run / f'results-{index}/{OTHER}.xcresult/cases'
        data = json.loads(result.read_text())
        for case in data['testNodes'][0]['children'][0]['children']:
            case['result'] = 'Skipped'
        shards.save(result, data)
        if index == 0:
            assert shards.inspect(run)[1] == []  # the other shard has real passes for this target
    with pytest.raises(ValueError, match='No passing'):
        shards.inspect(run)


def test_relocated_schedule_vectors_match_the_merge_blob_without_the_producer(tmp_path, monkeypatch):
    source, worker = tmp_path / 'build-checkout', tmp_path / 'independent-worker'
    original = source / shards.SCHEDULE_VECTORS
    original.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / shards.SCHEDULE_VECTORS, original)
    subprocess.run(['git', 'init', '-q', source], check=True)
    subprocess.run(['git', '-C', source, 'add', shards.SCHEDULE_VECTORS], check=True)
    subprocess.run(['git', '-C', source, '-c', 'user.name=test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false',
                    'commit', '-qm', 'canonical vectors'], check=True)
    subprocess.run(['git', 'clone', '-q', '--no-hardlinks', source, worker], check=True)
    products = source / 'products'
    products.mkdir()
    write_spec(products, TARGET)
    monkeypatch.chdir(source)
    spec = shards.runfile(products, TARGET)
    shutil.copytree(products, worker / 'restored')
    monkeypatch.chdir(worker)
    shutil.rmtree(source)  # the absolute build path can no longer be opened
    assert shards.runfile(worker / 'restored', TARGET) == spec
    resource, = (worker / 'restored').rglob(shards.SCHEDULE_VECTORS.name)
    # Even making the consumer checkout's working copy agree with the wrong
    # bundle must not make it match the selected Git SHA.
    (worker / shards.SCHEDULE_VECTORS).write_text('{}')
    resource.write_text('{}')
    with pytest.raises(ValueError, match='differ from this checkout'):
        shards.runfile(worker / 'restored', TARGET)
    resource.unlink()
    with pytest.raises(FileNotFoundError):
        shards.runfile(worker / 'restored', TARGET)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Xcode OpenStep project reader')
def test_schedule_vector_is_the_original_fixture_only_in_the_test_bundle():
    project = json.loads(subprocess.check_output(['/usr/bin/plutil', '-convert', 'json', '-o', '-', ROOT / native.PROJECT]))
    objects = project['objects']
    root = objects[project['rootObject']]
    ref, = [key for key, obj in objects.items() if obj['isa'] == 'PBXFileReference' and
            obj.get('path') == '../' + shards.SCHEDULE_VECTORS.as_posix()]
    assert objects[ref]['sourceTree'] == '<group>' and ref in objects[root['mainGroup']]['children']
    build_file, = [key for key, obj in objects.items() if obj.get('fileRef') == ref]
    assert [(objects[t]['name'], objects[p]['isa']) for t in root['targets'] for p in objects[t]['buildPhases']
            if build_file in objects[p].get('files', [])] == [(TARGET, 'PBXResourcesBuildPhase')]
    swift = (ROOT / 'ios/AvibeTests/SystemScheduleTests.swift').read_text()
    assert 'Bundle(for: Self.self).url(forResource: "system_schedule_contract_vectors", withExtension: "json")' in swift
    assert 'URL(fileURLWithPath: #filePath)' not in swift


def test_wrong_xctestrun_configuration_and_ambiguous_spec_fail(tmp_path):
    write_spec(tmp_path, TARGET)
    file = tmp_path / (TARGET + '.xctestrun')
    second = tmp_path / 'another.xctestrun'
    shutil.copyfile(file, second)
    with pytest.raises(ValueError):
        shards.runfile(tmp_path, TARGET)
    second.unlink()
    spec = plistlib.loads(file.read_bytes())
    spec[TARGET]['TestHostPath'] = '__TESTROOT__/Release-iphonesimulator/Avibe.app'
    file.write_bytes(plistlib.dumps(spec))
    with pytest.raises(ValueError, match='Debug simulator'):
        shards.runfile(tmp_path, TARGET)


def test_worker_invokes_only_the_assigned_methods_on_the_prebuilt_spec(tmp_path, monkeypatch):
    write_spec(tmp_path, TARGET)
    spec = shards.runfile(tmp_path, TARGET)
    monkeypatch.setenv('SIMULATOR_ID', 'pinned-device')
    calls = []
    monkeypatch.setattr(native, 'run_logged', lambda cmd, env, log: calls.append((cmd, log)))
    shards.run_methods(tmp_path, TARGET, {'runfile': spec}, sorted(METHODS), tmp_path / 'real.xcresult', tmp_path / 'driver.log', tmp_path)
    assert calls == [(['xcodebuild', '-xctestrun', str(tmp_path / spec), '-destination', 'platform=iOS Simulator,id=pinned-device',
                       '-parallel-testing-enabled', 'NO', '-resultBundlePath', str(tmp_path / 'real.xcresult'),
                       *['-only-testing:' + s for s in sorted(METHODS)], 'test-without-building'], tmp_path / 'driver.log')]


def test_complete_disjoint_proof_and_named_opt_ins(run):
    plan, pending, _ = shards.inspect(run)
    assert pending == []
    assert set(plan['targets'][TARGET]['excluded']) == {INTEROP} | shards.OPT_IN
    row = shards.catalog(TARGET, METHODS | shards.OPT_IN | {INTEROP}, METHODS | shards.OPT_IN)
    assert row['excluded'] == [INTEROP]
    with pytest.raises(ValueError, match='excluded'):
        shards.catalog(TARGET, METHODS | {INTEROP}, {INTEROP})


@pytest.mark.parametrize('fault', ['missing worker', 'wrong index', 'missing xcresult', 'wrong bundle', 'extra target',
                                   'duplicate', 'missing', 'skipped', 'failed', 'foreign method', 'wrong plan', 'wrong config'])
def test_incomplete_or_substituted_result_never_passes(run, fault, monkeypatch):
    out = run / 'results-1'
    result = out / f'{TARGET}.xcresult/cases'
    data = json.loads(result.read_text())
    bundle, = data['testNodes'][0]['children']
    cases = bundle['children']
    if fault == 'missing worker':
        shutil.rmtree(out)
    elif fault == 'wrong index':
        shutil.rmtree(out)
        shutil.copytree(run / 'results-0', out)
    elif fault == 'missing xcresult':
        shutil.rmtree(result.parent)
    elif fault == 'wrong plan':
        (out / 'plan.json').write_text('{}')
    elif fault == 'wrong config':
        monkeypatch.setattr(shards, 'identity', lambda: ['other SHA/attempt/config'])
    else:
        if fault == 'wrong bundle':
            bundle['name'] = OTHER  # Both bundles really have this suite and method.
        elif fault == 'extra target':
            data['testNodes'][0]['children'] += tree([OTHER + '/Shared/test0'], OTHER)['testNodes'][0]['children']
        elif fault == 'duplicate':
            cases.append(cases[0])
        elif fault == 'missing':
            cases.pop()
        elif fault in ('skipped', 'failed'):
            cases[0]['result'] = fault.capitalize()
        elif fault == 'foreign method':
            cases[0]['nodeIdentifier'] = 'Elsewhere/testElse()'
        shards.save(result, data)
    with pytest.raises((ValueError, FileNotFoundError)):
        shards.inspect(run)


def test_no_overlapping_assignments_or_corrupt_products(run):
    plan, _, _ = shards.inspect(run)
    a, b = shards.partitions(plan)
    for bad in ([a, b[:-1]], [a, b + a[:1]], [[], a + b]):
        with pytest.raises(ValueError, match='assignments'):
            shards.check_partition(plan, bad)
    fresh = run / 'fresh'
    shutil.copytree(run / 'build/shard-input', fresh / 'shard-input')
    with (fresh / 'shard-input/products.tgz').open('ab') as handle:
        handle.write(b'wrong')
    with pytest.raises(ValueError, match='Wrong test products'):
        shards.unpack(fresh, plan)
    assert not (fresh / 'products').exists()


def stall(run, index, target, *, driver_complete=True):
    out = run / f'results-{index}'
    result = out / (target + '.xcresult/cases')
    data = json.loads(result.read_text())
    case = data['testNodes'][0]['children'][0]['children'][0]
    case['result'] = 'Failed'
    shards.save(result, data)
    suite, method = case['nodeIdentifier'].removesuffix('()').split('/')
    name = f'-[{target}.{suite} {method}]'
    log = (f"Test Case '{name}' started.\nWebContent process (0xabc) took 35 seconds to launch\n"
           f"Test.swift:5: error: {name} : Asynchronous wait failed: Exceeded timeout\n"
           f"Test Case '{name}' failed (65 seconds).\nTest Suite 'Selected tests' failed at 2026-11-28 00:00:00.000.\n")
    (out / (target + '.log')).write_text(log + ('** TEST EXECUTE FAILED **\n' if driver_complete else ''))
    status = json.loads((out / 'execution.json').read_text())
    status['status'][target] = 65
    shards.save(out / 'execution.json', status)
    return f'{target}/{suite}/{method}'


@pytest.mark.parametrize('mode', ['recover', 'shared budget', 'truncated', 'rerun skipped'])
def test_only_logged_and_receipted_stalls_spend_shared_budget_once(run, monkeypatch, mode):
    wanted = [stall(run, 0, TARGET, driver_complete=mode != 'truncated'), stall(run, 1, TARGET)]
    if mode == 'shared budget':
        stall(run, 1, OTHER)  # two slots left after producer's inline tests
    if mode in ('shared budget', 'truncated'):
        with pytest.raises(ValueError, match='budget|No retry'):
            shards.inspect(run)
        return
    shutil.copytree(run / 'build/shard-input', run / 'shard-input')
    seen = []
    def recover(products, target, row, methods, result, log, temp):
        seen.extend(methods)
        data = tree(methods, target)
        if mode == 'rerun skipped':
            data['testNodes'][0]['children'][0]['children'][0]['result'] = 'Skipped'
        result.mkdir()
        shards.save(result / 'cases', data)
        return subprocess.CompletedProcess([], 0)
    monkeypatch.setattr(shards, 'run_methods', recover)
    monkeypatch.setattr(sys, 'argv', ['shards', 'recover'])
    monkeypatch.setenv('RUNNER_TEMP', str(run))
    if mode == 'rerun skipped':
        with pytest.raises(ValueError):
            shards.main()
        assert seen == wanted[:1]
    else:
        shards.main()
        assert seen == wanted
        assert (run / 'ios-simulator-stall.txt').read_text().count('run attempt:') == 2


@pytest.mark.parametrize(('event', 'broad', 'split'), [('push', True, False), ('pull_request', False, False), ('pull_request', True, True)])
def test_route_consumes_existing_selector_only(tmp_path, monkeypatch, event, broad, split):
    for key in ('SIMULATOR_ID', 'NATIVE_PATH_RECEIPT', 'GITHUB_STEP_SUMMARY', 'GITHUB_OUTPUT'):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITHUB_EVENT_NAME', event)
    monkeypatch.setenv('PR_FULL_SHARDS', 'true')
    monkeypatch.setattr(native, 'verified_merge_paths', lambda *_: ('base', ['test']))
    monkeypatch.setattr(native, 'changed_sources', lambda *_: {TARGET: [(native.Owners({'Helper'}), True, tmp_path)]} if broad else {})
    monkeypatch.setattr(native, 'needs_fixture_build', lambda _: False)
    builds, runs, packages = [], [], []
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **_: builds.append(cmd[-1]))
    monkeypatch.setattr(native, 'verify_membership', lambda *_: None)
    monkeypatch.setattr(native, 'enumerate_tests', lambda *_: (METHODS | native.CONTRACTS, set()))
    monkeypatch.setattr(native, 'execute_tests', lambda *args: runs.append(args[2]) or 0)
    monkeypatch.setattr(shards, 'pack', lambda _, targets, remaining: packages.append((targets, remaining)))
    native.main()
    assert builds == ['build-for-testing'] and bool(packages) == split and bool(runs) != split
    if split:
        assert set(packages[0][0]) == {TARGET} and packages[0][1] == 3
    elif not broad:
        assert runs == [sorted(native.CONTRACTS)]


def test_workflow_requires_four_gate_workers_and_no_fresh_build_in_workers():
    workflow = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text())
    assert set(workflow[True]) == {'workflow_dispatch'}
    jobs = workflow['jobs']
    assert set(jobs) == {
        'prepare', 'gate-build', 'gate-shard', 'gate-stall-adjudicate', 'gate-stall-retry', 'ios-gate-verdict',
    }
    build, worker, adjudicate, retry_job, verdict = (
        jobs['gate-build'], jobs['gate-shard'], jobs['gate-stall-adjudicate'], jobs['gate-stall-retry'], jobs['ios-gate-verdict'],
    )
    assert worker['strategy'] == {'fail-fast': False, 'max-parallel': 4, 'matrix': {'shard': [0, 1, 2, 3]}}
    assert worker['needs'] == ['prepare', 'gate-build'] and worker['runs-on'] == build['runs-on'] == 'xcode-27'
    assert "needs.gate-build.result == 'success'" in worker['if']
    assert "needs.gate-build.outputs.plan != ''" in worker['if']
    assert "needs.gate-build.outputs.products != ''" in worker['if']
    assert adjudicate['needs'] == ['prepare', 'gate-build', 'gate-shard'] and adjudicate['runs-on'] == 'ubuntu-latest'
    assert retry_job['needs'] == ['prepare', 'gate-build', 'gate-shard', 'gate-stall-adjudicate'] and retry_job['runs-on'] == 'xcode-27'
    assert "needs.gate-stall-adjudicate.outputs.retry_needed == 'true'" in retry_job['if']
    assert verdict['needs'] == ['prepare', 'gate-build', 'gate-shard', 'gate-stall-adjudicate', 'gate-stall-retry']
    assert verdict['runs-on'] == 'ubuntu-latest' and verdict['if'] == 'always()'
    assert not any(j.get('continue-on-error') for j in jobs.values())
    producer_check, = [s for s in build['steps'] if s.get('name') == 'Check exported gate-build outputs']
    verdict_check = verdict['steps'][0]
    assert build['outputs']['products'] == producer_check['env']['PRODUCTS_ID'] == '${{ steps.products.outputs.artifact-id }}'
    assert build['outputs']['plan'] == producer_check['env']['PLAN_SHA'] == '${{ steps.prepare.outputs.plan }}'
    downloads = [
        s['with']
        for j in (worker, adjudicate, retry_job, verdict)
        for s in j['steps']
        if s.get('with', {}).get('path') == '${{ runner.temp }}/gate-input'
    ]
    assert len(downloads) == 4 and all(d['artifact-ids'] == '${{ needs.gate-build.outputs.products }}' for d in downloads)
    digest = 'a' * 64
    for plan, products, valid in [(digest, '123', True), ('', '123', False), (digest, '', False),
                                  ('broken', '123', False), (digest, '0', False), (digest, '1,2', False)]:
        env = dict(os.environ, PLAN_SHA=plan, PRODUCTS_ID=products, NODE_FIXTURE_PACKAGED='false', NODE_FIXTURE_ID='')
        assert (subprocess.run(['bash', '-c', producer_check['run']], env=env).returncode == 0) == valid
    for prep, b_res, s_res, a_res, r_needed, r_res, ok in [
        ('success', 'success', 'success', 'success', 'false', 'skipped', True),
        ('success', 'success', 'success', 'success', 'true', 'success', True),
        ('success', 'success', 'success', 'success', 'true', 'failure', False),
        ('success', 'success', 'success', 'success', 'true', 'skipped', False),
        ('success', 'success', 'success', 'success', 'false', 'success', False),
        ('success', 'success', 'success', 'failure', 'false', 'skipped', False),
        ('failure', 'success', 'success', 'skipped', '', 'skipped', False),
        ('success', 'failure', 'success', 'skipped', '', 'skipped', False),
        ('success', 'success', 'skipped', 'skipped', '', 'skipped', False),
        ('success', 'success', 'cancelled', 'skipped', '', 'skipped', False),
        ('success', 'success', 'failure', 'skipped', '', 'skipped', False),
    ]:
        env = dict(
            os.environ,
            PLAN_SHA=digest,
            PRODUCTS_ID='42',
            PREPARE_RESULT=prep,
            BUILD_RESULT=b_res,
            SHARDS_RESULT=s_res,
            ADJUDICATE_RESULT=a_res,
            RETRY_NEEDED=r_needed,
            RETRY_PLAN_SHA=digest if r_needed == 'true' else '',
            RETRY_PLAN_ID='77' if r_needed == 'true' else '',
            RETRY_EVIDENCE_ID='88' if r_needed == 'true' else '',
            RETRY_RESULT=r_res,
        )
        proc = subprocess.run(['bash', '-c', verdict_check['run']], env=env)
        assert (proc.returncode == 0) is ok
    assert 'build-for-testing' not in str(worker)
    assert 'build-for-testing' not in str(retry_job)


@pytest.mark.parametrize(('build_result', 'plan', 'products', 'expected_worker', 'expected_verdict'), [
    ('success', 'a' * 64, '42', True, True),
    ('success', '', '42', False, False),
    ('success', 'a' * 64, '', False, False),
    ('failure', 'a' * 64, '42', False, False),
])
def test_exported_outputs_gate_shard_mac_allocations_and_verdict(build_result, plan, products, expected_worker, expected_verdict):
    jobs = yaml.safe_load((ROOT / '.github/workflows/ios-gate.yml').read_text())['jobs']
    env = dict(os.environ, PLAN_SHA=plan, PRODUCTS_ID=products, PREPARE_RESULT='success', BUILD_RESULT=build_result)
    worker_ok = build_result == 'success' and bool(plan) and bool(products)
    assert worker_ok is expected_worker
    env['SHARDS_RESULT'] = 'success' if worker_ok else 'skipped'
    env['ADJUDICATE_RESULT'] = 'success' if worker_ok else 'skipped'
    env['RETRY_NEEDED'] = 'false' if worker_ok else ''
    env['RETRY_PLAN_SHA'] = ''
    env['RETRY_PLAN_ID'] = ''
    env['RETRY_EVIDENCE_ID'] = ''
    env['RETRY_RESULT'] = 'skipped'
    verdict_ok = subprocess.run(['bash', '-c', jobs['ios-gate-verdict']['steps'][0]['run']], env=env).returncode == 0
    assert verdict_ok is expected_verdict
