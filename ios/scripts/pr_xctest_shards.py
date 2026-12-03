"""Transport and prove only whole-target selections made by ci_native_pr_tests.

The producer owns discovery. Workers collect first attempts, never retry. A
single verifier reads both real xcresults before spending the shared retry budget.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import time

from ios.scripts.xctest_stall_retry import record_rerun, stalled_failures
from scripts import ci_native_pr_tests as native

PRODUCTS = 'AvibeDerivedData/Build/Products'
SCHEDULE_VECTORS = Path('tests/fixtures/system_schedule_contract_vectors.json')
NODE_FIXTURE_PREFIXES = (
    'AvibeTests/ShowShareForegroundTests/',
    'AvibeSheetFixtureTests/ShowHomeScreenUITests/',
)
PINNED_NODE_VERSION = 'v26.13.1'
OPT_IN = {
    'AvibeTests/NativeScreenCaptureTests/testCaptureNativeScreens',
    'AvibeTests/ShowShareForegroundTests/testRealShowControlsPresentTheSystemSheetInBothLanguagesAndThemes',
}


def needs_node_fixture(methods) -> bool:
    """Only the two Show fixture suites invoke Node/Vite; all other methods need no Node."""
    return any(s.startswith(NODE_FIXTURE_PREFIXES) for s in methods)


def verify_node_fixture_runtime(
    env=None,
    *,
    expected_version: str = PINNED_NODE_VERSION,
    root: Path | None = None,
    require_vite: bool = True,
) -> Path:
    """Verify the exact pinned Node binary and (optionally) ui/node_modules/vite; fail closed."""
    search_env = os.environ if env is None else env
    node_path = shutil.which('node', path=search_env.get('PATH'))
    if not node_path:
        raise ValueError(f'Missing pinned Node runtime {expected_version} for Show fixture tests')
    version = subprocess.check_output([node_path, '--version'], env=search_env, text=True).strip()
    if version != expected_version:
        raise ValueError(f'Node runtime {version!r} does not match pinned {expected_version!r}')
    if require_vite:
        repo_root = Path.cwd() if root is None else root
        if not (repo_root / 'ui/node_modules/vite/package.json').is_file():
            raise ValueError('Missing ui/node_modules/vite package for Show fixture tests')
    return Path(node_path).resolve()


def digest(file):
    sha = hashlib.sha256()
    with file.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(block)
    return sha.hexdigest()


def save(file, data):
    file.write_text(json.dumps(data, sort_keys=True) + '\n')


def identity():
    env = os.environ
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    if env['GITHUB_EVENT_NAME'] != 'pull_request' or head != env['GITHUB_SHA']:
        raise ValueError('Shards require the exact PR merge checkout')
    return [head, env['GITHUB_RUN_ID'], env['GITHUB_RUN_ATTEMPT'], platform.machine(),
            subprocess.check_output(['xcodebuild', '-version'], text=True).strip(),
            subprocess.check_output(['xcrun', '--sdk', 'iphonesimulator', '--show-sdk-version'], text=True).strip()]


def runfile(products, target):
    """Identify the generated spec by its test bundle, not its filename/order."""
    matches = []
    for file in products.glob('*.xctestrun'):
        with file.open('rb') as stream:
            spec = plistlib.load(stream)
        if 'TestConfigurations' in spec:
            config, = spec['TestConfigurations']
            rows = config['TestTargets']
        else:
            rows = [v for k, v in spec.items() if k != '__xctestrun_metadata__']
        if len(rows) != 1 or rows[0].get('BlueprintName') != target:
            continue
        row = rows[0]
        host = row['TestHostPath']
        bundle = row['TestBundlePath'].replace('__TESTHOST__/', host + '/', 1)
        prefix = '__TESTROOT__/Debug-iphonesimulator/'
        bundle_dir = products / bundle.removeprefix('__TESTROOT__/')
        if (not host.startswith(prefix) or not bundle.startswith(prefix) or '..' in Path(bundle).parts
                or Path(bundle).name != target + '.xctest' or not bundle_dir.is_dir()):
            raise ValueError(f'Unexpected or absent Debug simulator test bundle in {file.name}')
        if target == 'AvibeTests':
            resource = bundle_dir / SCHEDULE_VECTORS.name
            # Both pack() and run_methods() check the exact bundle Xcode will
            # load. The reference is a blob of the checked-out merge, never a
            # second hand-maintained copy or a path on the producer host.
            if (resource.is_symlink() or not resource.resolve().is_relative_to(products.resolve())
                    or resource.read_bytes() != subprocess.check_output(['git', 'show', f'HEAD:{SCHEDULE_VECTORS}'])):
                raise ValueError('Bundled system schedule vectors differ from this checkout')
        matches.append(file.name)
    (name,) = matches
    return name


def catalog(target, enabled, required):
    # A broad helper fallback need not opt into capture/the Show server. A
    # touched method or unresolved ownership does. Never present skips as passes.
    excluded = {s for s in enabled if s.startswith(native.MASTER_INTEROP + '/') or
                (s in OPT_IN and s not in required)}
    if not required <= enabled - excluded:
        raise ValueError('Required method excluded from sharding')
    return {'enabled': sorted(enabled), 'required': sorted(required), 'excluded': sorted(excluded)}


def partitions(plan):
    methods = sorted(s for row in plan['targets'].values() for s in set(row['enabled']) - set(row['excluded']))
    if len(methods) < 2:
        raise ValueError('Cannot split into two nonempty shards')
    return [methods[::2], methods[1::2]]


def check_partition(plan, shards):
    """Reconcile the assignments independently against the original enumerations."""
    expected = set()
    for target, row in plan['targets'].items():
        enabled, required = set(row['enabled']), set(row['required'])
        if (target not in native.SCHEMES or not enabled or len(row['enabled']) != len(enabled)
                or any(len(s.split('/')) != 3 or s.split('/')[0] != target for s in enabled)
                or row['excluded'] != catalog(target, enabled, required)['excluded']):
            raise ValueError('Invalid target catalog or exclusion')
        expected.update(enabled - set(row['excluded']))
    if len(shards) != 2 or not all(shards) or sorted(s for shard in shards for s in shard) != sorted(expected):
        raise ValueError('Shard assignments overlap or do not cover discovery')


def pack(temp, targets, remaining):
    out = temp / 'shard-input'
    out.mkdir()
    products = temp / PRODUCTS
    for target, row in targets.items():
        row['runfile'] = runfile(products, target)
        print(f'{target}: not part of the PR verdict: {row["excluded"]}', flush=True)
    archive = out / 'products.tgz'
    start = time.monotonic()
    subprocess.run(['tar', '-czf', archive, '-C', products, '.'], check=True)
    plan = {'identity': identity(), 'products': digest(archive), 'targets': targets, 'remaining': remaining}
    check_partition(plan, partitions(plan))
    save(out / 'plan.json', plan)
    prior = temp / 'ios-simulator-stall.txt'
    if prior.exists():
        shutil.copyfile(prior, out / prior.name)
    print(f'Pack + hash: {time.monotonic() - start:.1f}s, {archive.stat().st_size} bytes; plan {digest(out / "plan.json")}', flush=True)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'plan={digest(out / "plan.json")}', file=output)


def read_plan(file):
    if digest(file) != os.environ['PLAN_SHA']:
        raise ValueError('Unexpected producer plan')
    plan = json.loads(file.read_text())
    if plan['identity'] != identity():
        raise ValueError('Different checkout, attempt, architecture or Xcode/SDK')
    check_partition(plan, partitions(plan))
    return plan


def unpack(temp, plan):
    start = time.monotonic()
    archive = temp / 'shard-input/products.tgz'
    if digest(archive) != plan['products']:
        raise ValueError('Wrong test products')
    products = temp / 'products'
    products.mkdir()
    subprocess.run(['tar', '-xzf', archive, '-C', products], check=True)
    print(f'Product verification + unpack: {time.monotonic() - start:.1f}s, {archive.stat().st_size} bytes', flush=True)
    return products


def run_methods(products, target, row, methods, result, log, temp):
    if needs_node_fixture(methods):
        require_prepackaged = os.environ.get('AVIBE_REQUIRE_PREPACKAGED_NODE_FIXTURE') == '1'
        verify_node_fixture_runtime(os.environ, require_vite=require_prepackaged)
        if not Path('ui/node_modules/vite/package.json').is_file():
            subprocess.run(['npm', 'ci'], cwd='ui', check=True)  # fixture server, not a second mobile build
            verify_node_fixture_runtime(os.environ, require_vite=True)
    if runfile(products, target) != row['runfile']:
        raise ValueError('Wrong test configuration')
    with native.fixture_env(methods, os.environ, temp) as env:
        sim = env['SIMULATOR_ID']
        if target == 'AvibeSheetFixtureTests':
            subprocess.run(['xcrun', 'simctl', 'privacy', sim, 'grant', 'microphone', 'bot.avibe.ios.sheet-fixture'], check=True)
            subprocess.run(['xcrun', 'simctl', 'install', sim, products / 'Debug-iphonesimulator/Avibe.app'], check=True)
        common = ['xcodebuild', '-xctestrun', str(products / row['runfile']), '-destination', 'platform=iOS Simulator,id=' + sim,
                  '-parallel-testing-enabled', 'NO', '-resultBundlePath', str(result)]
        return native.run_logged([*common, *['-only-testing:' + s for s in methods], 'test-without-building'], env, log)


def collect(temp, index):
    source = temp / 'shard-input/plan.json'
    plan = read_plan(source)
    products = unpack(temp, plan)
    out = temp / 'collected'
    out.mkdir()
    shutil.copyfile(source, out / 'plan.json')
    statuses = {}
    for target, row in plan['targets'].items():
        methods = [s for s in partitions(plan)[index] if s.startswith(target + '/')]
        if methods:
            proc = run_methods(products, target, row, methods, out / f'{target}.xcresult', out / f'{target}.log', temp)
            if proc.returncode not in (0, 65):
                proc.check_returncode()
            statuses[target] = proc.returncode
    save(out / 'execution.json', {'index': index, 'status': statuses, 'plan': digest(source)})
    inspect_shard(out, index, plan)  # No worker may turn an ordinary failure into a retry request.


def read_result(result):
    return json.loads(subprocess.check_output(['xcrun', 'xcresulttool', 'get', 'test-results', 'tests', '--path', str(result)]))


def inspect_shard(out, index, plan):
    status = json.loads((out / 'execution.json').read_text())
    if status['plan'] != os.environ['PLAN_SHA'] or status['index'] != index:
        raise ValueError('Unexpected shard identity')
    methods = partitions(plan)[index]
    targets = {s.split('/')[0] for s in methods}
    if targets != set(status['status']) or {f.stem for f in out.glob('*.xcresult')} != targets:
        raise ValueError('Unexpected or missing result bundle')
    pending = []
    outcomes = {}
    for target in sorted(targets):
        code = status['status'][target]
        wanted = {s for s in methods if s.startswith(target + '/')}
        failed = []
        if code == 65:
            failed, reason = stalled_failures((out / f'{target}.log').read_text(errors='replace').splitlines(),
                                               plan['remaining'], selected=True)
            if reason:
                raise ValueError(f'No retry: {reason}')
        elif code != 0:
            raise ValueError(f'Bad xcodebuild status {code}')
        stalled = {f'{c.target}/{c.cls}/{c.method}' for c in failed}
        if len(stalled) != len(failed) or not stalled <= wanted:
            raise ValueError('Duplicate or unselected stall')
        required = wanted & set(plan['targets'][target]['required'])
        outcomes.update(native.verify(read_result(out / f'{target}.xcresult'), target, required,
                                      assigned=wanted, stalled=stalled))
        pending.extend(failed)
    for method, outcome in sorted(outcomes.items()):
        if outcome in ('Skipped', 'Expected Failure'):
            print(f'Shard {index}: {method} — {outcome} (not required; no passing receipt)', flush=True)
    return pending, outcomes


def verify_targets(plan, outcomes, pending=()):
    for target, row in plan['targets'].items():
        assigned = set(row['enabled']) - set(row['excluded'])
        observed = {s: result for s, result in outcomes.items() if s.startswith(target + '/')}
        stalled = {f'{c.target}/{c.cls}/{c.method}' for c in pending if c.target == target}
        # An exit 65 on either worker invokes the unsharded stall policy on
        # the whole target, including the other worker's zero-exit records.
        native.verify_assigned(observed, assigned, set(row['required']), stalled)
        if not stalled and 'Passed' not in observed.values():
            raise ValueError(f'No passing {target} cases in xcresult')


def inspect(temp):
    pending = []
    outcomes = {}
    for index in (0, 1):
        out = temp / f'results-{index}'
        plan = read_plan(out / 'plan.json')
        failures, observed = inspect_shard(out, index, plan)
        if outcomes.keys() & observed.keys():
            raise ValueError('Duplicate method across result bundles')
        outcomes.update(observed)
        pending.extend(failures)
    verify_targets(plan, outcomes, pending)
    if len(pending) > plan['remaining']:
        raise ValueError('Shared PR simulator retry budget exceeded')
    return plan, pending, outcomes


def main():
    temp = Path(os.environ['RUNNER_TEMP'])
    if sys.argv[1] == 'collect':
        collect(temp, int(sys.argv[2]))
        return
    plan, pending, outcomes = inspect(temp)
    if sys.argv[1] == 'inspect':
        print(f'{sum(map(len, partitions(plan)))} assigned methods verified in both first attempts; {len(pending)} stalled.')
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print(f'recover={str(bool(pending)).lower()}', file=output)
        return
    if sys.argv[1] != 'recover' or not pending:
        raise ValueError('No authorized retry')
    products = unpack(temp, plan)
    evidence = temp / 'ios-simulator-stall.txt'
    prior = temp / 'shard-input' / evidence.name
    if prior.exists():
        shutil.copyfile(prior, evidence)
    for i, case in enumerate(pending, 1):
        method = f'{case.target}/{case.cls}/{case.method}'
        result = temp / f'{case.target}Rerun{i}.xcresult'
        record_rerun([case], evidence)
        run_methods(products, case.target, plan['targets'][case.target], [method], result, temp / f'retry{i}.log', temp).check_returncode()
        outcomes.update(native.verify(read_result(result), case.target, {method}, isolated=True))
    verify_targets(plan, outcomes)  # All targets now need at least one actual Passed.


if __name__ == '__main__':
    main()
