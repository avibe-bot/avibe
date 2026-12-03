"""iOS CI method-gate entry points: seal compiled products, collect, and adjudicate on Linux.

`prepare` consumes both schemes' already-built Debug products. No command builds,
selects a runner, triggers Actions, or edits the release backstop.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tarfile

from ios.scripts import pr_xctest_shards as transport
from ios.scripts.method_gate_plan import Policy, TARGETS
from scripts import ci_native_pr_tests as native


def run_identity():
    env = os.environ
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    if (sha != env['GITHUB_SHA'] or not re.fullmatch('[a-f0-9]{40}', sha)
            or not all(re.fullmatch('[1-9][0-9]*', env[k]) for k in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'))):
        raise ValueError('Wrong checkout or invalid Actions run/attempt')
    scope = env['IOS_TEST_SCOPE']
    if scope not in ('gate', 'nightly') or (scope == 'nightly' and env['GITHUB_REF'] != 'refs/heads/master'):
        raise ValueError('Unknown scope or nightly is not on master')
    return dict(sha=sha, repository=env['GITHUB_REPOSITORY'], run=env['GITHUB_RUN_ID'],
                attempt=env['GITHUB_RUN_ATTEMPT'], event=env['GITHUB_EVENT_NAME'], scope=scope)


def toolchain():
    def output(*cmd):
        return subprocess.check_output(cmd, text=True).strip()
    return dict(arch=platform.machine(), developer=os.environ['DEVELOPER_DIR'], xcode=output('xcodebuild', '-version'),
                sdk=output('xcrun', '--sdk', 'iphonesimulator', '--show-sdk-version'),
                sdk_build=output('xcrun', '--sdk', 'iphonesimulator', '--show-sdk-build-version'))


def prepare(temp):
    identity = run_identity()
    products = temp / transport.PRODUCTS
    apps = products / 'Debug-iphonesimulator'
    bundle = Path('ios/Avibe/Resources/MobileApp')
    subprocess.run(['ios/scripts/verify_mobile_bundle.sh', bundle], check=True)
    for app in ('Avibe.app', 'AvibeSheetFixture.app'):
        subprocess.run(['diff', '-qr', bundle, apps / app / 'MobileApp'], check=True)
    subprocess.run(['ios/scripts/verify_iroh_app_product.sh', 'ios/Avibe/IrohLib', apps / 'Avibe.app/Avibe',
                    apps / 'Avibe.app/Avibe.debug.dylib', 'YES'], check=True)

    policy = Policy.load()
    changes = {}
    if identity['event'] == 'pull_request':
        base, paths = native.verified_merge_paths(Path.cwd(), os.environ['NATIVE_PATH_RECEIPT'])
        changes = native.changed_sources(paths, Path.cwd(), base)
    catalogs, specs, pr_required = {}, {}, set()
    for target in TARGETS:
        specs[target] = transport.runfile(products, target)
        enabled, disabled = native.enumerate_tests(['xcodebuild', '-xctestrun', str(products / specs[target]),
                                                   '-destination', 'platform=iOS Simulator,id=' + os.environ['SIMULATOR_ID']],
                                                  target, temp)
        if disabled:
            raise ValueError(f'Disabled tests need explicit review: {sorted(disabled)}')
        catalogs[target] = sorted(enabled)
        if identity['event'] == 'pull_request':
            sources = changes.get(target, [])
            native.verify_membership(target, sources, temp / 'AvibeDerivedData')
            external = {m for m, (kind, _) in policy.owners.items() if kind == 'external'}
            selectors, required = native.selection(target, sources, enabled, disabled, separately_owned=external)
            pr_required |= required
            if selectors == [target]:  # Ambiguous helpers: preserve broad execution, not a skip permission.
                opt_in = {m for m, (kind, _) in policy.owners.items() if kind == 'fixture'}
                pr_required.update(enabled - external - (opt_in - required))
    assignment = policy.select(catalogs, pr_required, identity['event'], identity['scope'])
    out = temp / 'gate-input'
    out.mkdir()
    archive = out / 'products.tgz'
    # BSD tar otherwise inserts AppleDouble ._*.xctestrun sidecars; a safe
    # portable extractor faithfully restores them as bogus extra test specs.
    subprocess.run(['tar', '-czf', archive, '-C', products, '.'], env={**os.environ, 'COPYFILE_DISABLE': '1'}, check=True)
    plan = dict(version=1, identity=identity, toolchain=toolchain(), products=transport.digest(archive),
                specs=specs, catalogs=catalogs, pr_required=sorted(pr_required), assignment=assignment)
    file = out / 'plan.json'
    transport.save(file, plan)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as outputs:
        print(f'plan={transport.digest(file)}', file=outputs)


def read_json(file):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError(f'Duplicate JSON key: {file.name}')
        return result
    return json.loads(file.read_bytes(), object_pairs_hook=unique)


def load_plan(file, *, mac):
    if transport.digest(file) != os.environ['PLAN_SHA']:
        raise ValueError('Plan digest mismatch')
    plan = read_json(file)
    if plan['version'] != 1 or plan['identity'] != run_identity():
        raise ValueError('Different checkout/run/attempt/event')
    if mac and plan['toolchain'] != toolchain():
        raise ValueError('Different Apple toolchain')
    ident = plan['identity']
    if (set(plan['specs']) != set(TARGETS) or not re.fullmatch('[0-9a-f]{64}', plan['products']) or
            Policy.load().select(plan['catalogs'], plan['pr_required'], ident['event'], ident['scope']) != plan['assignment']):
        raise ValueError('Plan does not cover the expected assignments')
    return plan


def target_methods(plan, index):
    shards = plan['assignment']['shards']
    if not 0 <= index < len(shards):
        raise ValueError(f'Invalid shard: {index}')
    return {target: methods for target in TARGETS
            if (methods := [m for m in shards[index] if m.startswith(target + '/')])}


def binding(plan, index):
    artifact_id = os.environ['PRODUCTS_ID']  # Immutable artifact ID from the successful producer upload.
    if not re.fullmatch('[1-9][0-9]*', artifact_id):
        raise ValueError('Missing product artifact identity')
    return dict(index=index, identity=plan['identity'], toolchain=plan['toolchain'], plan=os.environ['PLAN_SHA'],
                products=plan['products'], products_id=artifact_id)


def collect(temp, index):
    source = temp / 'gate-input'
    plan = load_plan(source / 'plan.json', mac=True)
    archive = source / 'products.tgz'
    if transport.digest(archive) != plan['products']:
        raise ValueError('Wrong test products')
    products = temp / 'products'
    products.mkdir()
    with tarfile.open(archive, 'r:gz') as packed:
        packed.extractall(products, filter='data')
    exported = temp / 'gate-evidence' / str(index)
    exported.mkdir(parents=True)
    raw = temp / 'gate-xcresults'
    raw.mkdir()
    executions = {}
    for target, methods in target_methods(plan, index).items():
        # A preceding XCTest run can shut the simulator down. Preparation and
        # grants/install on fixture-owned devices remain in run_methods.
        subprocess.run(['xcrun', 'simctl', 'bootstatus', os.environ['SIMULATOR_ID'], '-b'], check=True)
        result = raw / f'{target}.xcresult'
        proc = transport.run_methods(products, target, {'runfile': plan['specs'][target]}, methods,
                                     result, raw / f'{target}.log', temp)
        report = exported / f'{target}.json'
        transport.save(report, transport.read_result(result))  # Raw xcresulttool tree, not a worker's boolean.
        executions[target] = {'exit': proc.returncode, 'report': transport.digest(report)}
    transport.save(exported / 'receipt.json', {**binding(plan, index), 'executions': executions})
    verify_worker(plan, index, exported)  # Never let a red first attempt become a green worker.


def verify_worker(plan, index, folder):
    receipt = read_json(folder / 'receipt.json')
    executions = receipt.pop('executions')
    if receipt != binding(plan, index):
        raise ValueError(f'Shard {index}: wrong run, attempt, shard, toolchain, products or plan')
    wanted = target_methods(plan, index)
    if set(executions) != set(wanted) or {p.name for p in folder.iterdir()} != {'receipt.json', *(f'{t}.json' for t in wanted)}:
        raise ValueError(f'Shard {index}: missing or extra target evidence')
    for target, methods in wanted.items():
        execution = executions[target]
        path = folder / f'{target}.json'
        if type(execution['exit']) is not int or execution['exit'] != 0:
            raise ValueError(f'{target}: first xcodebuild exit {execution["exit"]}')
        if execution['report'] != transport.digest(path):
            raise ValueError(f'{target}: wrong result digest')
        report = read_json(path)
        native.verify(report, target, set(methods), assigned=set(methods))
        # The first run is authoritative. A passing parent must not hide a
        # failed repetition or an xcresult that Xcode calls flaky.
        pending = list(report['testNodes'])
        while pending:
            node = pending.pop()
            if node.get('result') in {'Failed', 'Skipped', 'Expected Failure', 'Flaky'}:
                raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({node["result"]})')
            pending.extend(node.get('children', []))


def verdict(temp):
    # These two inputs must be the scheduler's needs.<job>.result, never worker artifacts.
    if any(os.environ[k] != 'success' for k in ('BUILD_RESULT', 'SHARDS_RESULT')):
        raise ValueError('Producer and every worker must have succeeded in this run')
    plan = load_plan(temp / 'gate-input/plan.json', mac=False)
    root = temp / 'gate-evidence'
    shards = plan['assignment']['shards']
    if {p.name for p in root.iterdir()} != {str(i) for i in range(len(shards))}:
        raise ValueError('Missing, duplicate or extraneous shard evidence')
    for index in range(len(shards)):
        verify_worker(plan, index, root / str(index))
    print(f'{sum(map(len, shards))} assigned XCTest methods passed across {len(shards)} shards')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('prepare')
    commands.add_parser('collect').add_argument('shard', type=int)
    commands.add_parser('verdict')
    args = parser.parse_args()
    temp = Path(os.environ['RUNNER_TEMP'])
    if args.command == 'collect':
        collect(temp, args.shard)
    elif args.command == 'prepare':
        prepare(temp)
    else:
        verdict(temp)


if __name__ == '__main__':
    main()
