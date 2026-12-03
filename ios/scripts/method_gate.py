"""Trusted iOS 4-shard gate entry points: seal compiled products, collect, and adjudicate on Linux.

`prepare` consumes both schemes' already-built Debug products on the candidate
checkout (`SOURCE_SHA`). `shard-node` and `collect` verify the sealed plan and
optionally unpack/verify the pinned Node fixture runtime only on shards that
actually run Show fixture tests. `verdict` runs on Linux from the trusted
`master` workflow checkout (`WORKFLOW_SHA`) and writes `candidate-proof.json`.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile

from ios.scripts import pr_xctest_shards as transport
from ios.scripts.method_gate_plan import MODE_EVENTS, Policy, SHARDS, TARGETS
from scripts import ci_native_pr_tests as native

WORKFLOW_PATH = '.github/workflows/ios-gate.yml'
MODE_WORKFLOW_PATHS = {
    'rc': '.github/workflows/ios-gate.yml',
    'optional-pr': '.github/workflows/ios-optional-pr.yml',
}
MODE_VERDICT_JOBS = {
    'rc': 'ios-gate-verdict',
    'optional-pr': 'ios-optional-pr-verdict',
}
TRUSTED_REF = 'refs/heads/master'
VERDICT_JOB = 'ios-gate-verdict'
PACKAGE_LOCK = Path('ui/package-lock.json')
PROOF_SCHEMA_VERSION = 1
SHA40 = re.compile(r'^[0-9a-f]{40}$')
SHA64 = re.compile(r'^[0-9a-f]{64}$')
POS_INT = re.compile(r'^[1-9][0-9]*$')


def _sha40(value: str, label: str) -> str:
    lowered = value.lower()
    if not SHA40.fullmatch(lowered):
        raise ValueError(f'Invalid {label}: {value!r}')
    return lowered


def run_identity(*, checkout_role: str = 'candidate'):
    env = os.environ
    mode = env['IOS_GATE_MODE']
    if mode not in SHARDS:
        raise ValueError(f'Unknown iOS gate mode: {mode!r}')
    event = env['GITHUB_EVENT_NAME']
    if event not in MODE_EVENTS[mode]:
        raise ValueError(f'Unauthorized event {event!r} for iOS gate mode {mode!r}')
    workflow_ref = env['WORKFLOW_REF']
    workflow_path = env['WORKFLOW_PATH']
    if workflow_ref != TRUSTED_REF or workflow_path != MODE_WORKFLOW_PATHS[mode]:
        raise ValueError(f'Untrusted workflow source: {workflow_path}@{workflow_ref} for mode {mode!r}')
    source_sha = _sha40(env['SOURCE_SHA'], 'SOURCE_SHA')
    workflow_sha = _sha40(env['WORKFLOW_SHA'], 'WORKFLOW_SHA')
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip().lower()
    expected_head = source_sha if checkout_role == 'candidate' else workflow_sha
    if head != expected_head:
        raise ValueError(f'Checkout HEAD {head} does not match expected {checkout_role} SHA {expected_head}')
    if not all(POS_INT.fullmatch(env[k]) for k in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')):
        raise ValueError('Invalid Actions run or attempt identity')
    return dict(
        repository=env['GITHUB_REPOSITORY'],
        workflow_path=workflow_path,
        workflow_ref=workflow_ref,
        workflow_sha=workflow_sha,
        source_sha=source_sha,
        run=env['GITHUB_RUN_ID'],
        attempt=env['GITHUB_RUN_ATTEMPT'],
        event=event,
        mode=mode,
    )


def toolchain():
    def output(*cmd):
        return subprocess.check_output(cmd, text=True).strip()
    return dict(
        arch=platform.machine(),
        developer=os.environ['DEVELOPER_DIR'],
        xcode=output('xcodebuild', '-version'),
        sdk=output('xcrun', '--sdk', 'iphonesimulator', '--show-sdk-version'),
        sdk_build=output('xcrun', '--sdk', 'iphonesimulator', '--show-sdk-build-version'),
    )


def node_fixture_shards(assignment) -> list[int]:
    return [i for i, shard in enumerate(assignment['shards']) if transport.needs_node_fixture(shard)]


def checkout_package_lock_sha() -> str:
    if PACKAGE_LOCK.is_symlink() or not PACKAGE_LOCK.is_file():
        raise ValueError('Missing regular ui/package-lock.json')
    raw = PACKAGE_LOCK.read_bytes()
    committed = subprocess.check_output(['git', 'show', f'HEAD:{PACKAGE_LOCK.as_posix()}'])
    if raw != committed:
        raise ValueError('Working tree ui/package-lock.json differs from checkout HEAD')
    return transport.digest(PACKAGE_LOCK)


def _seal_node_fixture(temp: Path, node_shards: list[int]) -> tuple[dict | None, bool]:
    if not node_shards:
        return None, False
    lock_sha = checkout_package_lock_sha()
    if (Path('ui/node_modules/vite/package.json')).is_file():
        node_bin = transport.verify_node_fixture_runtime(os.environ, require_vite=True)
        fixture_dir = temp / 'gate-node-fixture'
        fixture_dir.mkdir(exist_ok=True)
        staging = temp / 'node-fixture-stage'
        if staging.exists():
            shutil.rmtree(staging)
        (staging / 'bin').mkdir(parents=True)
        shutil.copy2(node_bin, staging / 'bin/node')
        (staging / 'bin/node').chmod(0o755)
        fixture_archive = fixture_dir / 'node-fixture.tgz'
        try:
            subprocess.run(
                ['tar', '-czf', str(fixture_archive),
                 '-C', str(staging), 'bin/node',
                 '-C', str(Path.cwd()), 'ui/node_modules'],
                env={**os.environ, 'COPYFILE_DISABLE': '1'},
                check=True,
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return {
            'archive': transport.digest(fixture_archive),
            'node_version': transport.PINNED_NODE_VERSION,
            'package_lock': lock_sha,
            'shards': node_shards,
        }, True
    return {
        'archive': None,
        'node_version': transport.PINNED_NODE_VERSION,
        'package_lock': lock_sha,
        'shards': node_shards,
    }, False


def prepare(temp):
    identity = run_identity(checkout_role='candidate')
    products = temp / transport.PRODUCTS
    apps = products / 'Debug-iphonesimulator'
    bundle = Path('ios/Avibe/Resources/MobileApp')
    subprocess.run(['ios/scripts/verify_mobile_bundle.sh', bundle], check=True)
    for app in ('Avibe.app', 'AvibeSheetFixture.app'):
        subprocess.run(['diff', '-qr', bundle, apps / app / 'MobileApp'], check=True)
    subprocess.run(['ios/scripts/verify_iroh_app_product.sh', 'ios/Avibe/IrohLib', apps / 'Avibe.app/Avibe',
                    apps / 'Avibe.app/Avibe.debug.dylib', 'YES'], check=True)

    policy = Policy.load()
    catalogs, specs = {}, {}
    for target in TARGETS:
        specs[target] = transport.runfile(products, target)
        enabled, disabled = native.enumerate_tests(
            ['xcodebuild', '-xctestrun', str(products / specs[target]),
             '-destination', 'platform=iOS Simulator,id=' + os.environ['SIMULATOR_ID']],
            target, temp,
        )
        if disabled:
            raise ValueError(f'Disabled tests need explicit review: {sorted(disabled)}')
        catalogs[target] = sorted(enabled)
    assignment = policy.select(catalogs, [], identity['event'], identity['mode'])
    if policy.dormant_entries:
        policy.verify_dormant_shipping_flags(
            Path.cwd(), selected_rc=set(sum(assignment['shards'], [])),
        )
    node_shards = node_fixture_shards(assignment)
    node_fixture, packaged = _seal_node_fixture(temp, node_shards)

    out = temp / 'gate-input'
    out.mkdir()
    archive = out / 'products.tgz'
    # BSD tar otherwise inserts AppleDouble ._*.xctestrun sidecars; a safe
    # portable extractor faithfully restores them as bogus extra test specs.
    subprocess.run(['tar', '-czf', archive, '-C', products, '.'], env={**os.environ, 'COPYFILE_DISABLE': '1'}, check=True)
    plan = dict(
        version=2,
        identity=identity,
        toolchain=toolchain(),
        products=transport.digest(archive),
        specs=specs,
        catalogs=catalogs,
        assignment=assignment,
        node_fixture=node_fixture,
    )
    file = out / 'plan.json'
    transport.save(file, plan)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as outputs:
        print(f'plan={transport.digest(file)}', file=outputs)
        print(f'needs_node={"true" if node_shards else "false"}', file=outputs)
        print(f'node_fixture_shards={json.dumps(node_shards)}', file=outputs)
        print(f'node_fixture_packaged={"true" if packaged else "false"}', file=outputs)


def read_json(file):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError(f'Duplicate JSON key: {file.name}')
        return result
    return json.loads(file.read_bytes(), object_pairs_hook=unique)


def _validate_node_fixture_spec(plan: dict, *, check_lockfile: bool) -> None:
    expected_shards = node_fixture_shards(plan['assignment'])
    nf = plan.get('node_fixture')
    if not expected_shards:
        if nf is not None:
            raise ValueError('Unexpected node_fixture metadata when no shard runs Show fixtures')
        return
    if not isinstance(nf, dict) or set(nf) != {'archive', 'node_version', 'package_lock', 'shards'}:
        raise ValueError('Missing or malformed node_fixture metadata for Show fixture shards')
    if nf['shards'] != expected_shards:
        raise ValueError(f'node_fixture shards {nf["shards"]!r} != expected {expected_shards!r}')
    if nf['node_version'] != transport.PINNED_NODE_VERSION:
        raise ValueError(f'node_fixture version {nf["node_version"]!r} != pinned {transport.PINNED_NODE_VERSION!r}')
    if not isinstance(nf['package_lock'], str) or not SHA64.fullmatch(nf['package_lock']):
        raise ValueError('Invalid node_fixture package_lock digest')
    if check_lockfile and PACKAGE_LOCK.is_file() and transport.digest(PACKAGE_LOCK) != nf['package_lock']:
        raise ValueError('Candidate ui/package-lock.json does not match sealed node_fixture lock digest')
    archive = nf['archive']
    if archive is not None and (not isinstance(archive, str) or not SHA64.fullmatch(archive)):
        raise ValueError('Invalid node_fixture archive digest')


POLICY_FILES = ('reviewed-tests.tsv', 'test-owners.tsv', 'rc-candidate-set.tsv', 'dormant-feature-rc.tsv')


def load_candidate_policy(
    source_sha: str,
    workflow_sha: str,
    *,
    checkout_role: str,
    temp: Path,
) -> tuple[Policy, Path]:
    """Load Git-authenticated policy manifests and flag files for exact ``source_sha``.

    On ``ios-gate-verdict`` (``checkout_role == 'trusted'``), the verifier code
    stays on trusted ``workflow_sha`` while policy manifests and Swift shipping
    flags are read directly from Git commit ``source_sha`` via ``git show``
    whenever ``source_sha != workflow_sha``.
    """
    if checkout_role == 'candidate' or source_sha == workflow_sha:
        return Policy.load(), Path.cwd()
    stage = temp / f'candidate-policy-{source_sha}'
    if stage.exists():
        shutil.rmtree(stage)
    ci_dir = stage / 'ios/ci'
    ci_dir.mkdir(parents=True)
    for name in POLICY_FILES:
        rel = f'ios/ci/{name}'
        try:
            blob = subprocess.check_output(['git', 'show', f'{source_sha}:{rel}'])
        except subprocess.CalledProcessError:
            raise ValueError(f'Missing candidate policy file {rel} at {source_sha}') from None
        (ci_dir / name).write_bytes(blob)
    policy = Policy.load(ci_dir)
    for swift_file in sorted({entry.swift_file for entry in policy.dormant_entries}):
        try:
            blob = subprocess.check_output(['git', 'show', f'{source_sha}:{swift_file}'])
        except subprocess.CalledProcessError:
            raise ValueError(f'Missing candidate Swift flag file {swift_file} at {source_sha}') from None
        dst = stage / swift_file
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(blob)
    return policy, stage


def load_plan(file, *, mac: bool, checkout_role: str = 'candidate'):
    if transport.digest(file) != os.environ['PLAN_SHA']:
        raise ValueError('Plan digest mismatch')
    plan = read_json(file)
    if plan.get('version') != 2 or plan.get('identity') != run_identity(checkout_role=checkout_role):
        raise ValueError('Different checkout/run/attempt/event/mode/workflow')
    if mac and plan.get('toolchain') != toolchain():
        raise ValueError('Different Apple toolchain')
    ident = plan['identity']
    policy, flag_root = load_candidate_policy(
        ident['source_sha'],
        ident['workflow_sha'],
        checkout_role=checkout_role,
        temp=file.parent.parent,
    )
    if (set(plan['specs']) != set(TARGETS) or not SHA64.fullmatch(plan['products']) or
            policy.select(plan['catalogs'], [], ident['event'], ident['mode']) != plan['assignment']):
        raise ValueError('Plan does not cover the expected assignments')
    if checkout_role == 'trusted' and policy.dormant_entries:
        policy.verify_dormant_shipping_flags(
            flag_root,
            selected_rc=set(sum(plan['assignment']['shards'], [])),
            check_swift_sources=False,
        )
    _validate_node_fixture_spec(plan, check_lockfile=(checkout_role == 'candidate'))
    return plan


def target_methods(plan, index):
    shards = plan['assignment']['shards']
    if not 0 <= index < len(shards):
        raise ValueError(f'Invalid shard: {index}')
    return {target: methods for target in TARGETS
            if (methods := [m for m in shards[index] if m.startswith(target + '/')])}


def shard_node_mode(temp: Path, index: int) -> str:
    plan = load_plan(temp / 'gate-input/plan.json', mac=True, checkout_role='candidate')
    target_methods(plan, index)  # Validate shard index range.
    nf = plan.get('node_fixture')
    if nf is None or index not in nf['shards']:
        mode = 'none'
    elif nf['archive'] is not None:
        mode = 'artifact'
    else:
        mode = 'setup'
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            print(f'mode={mode}', file=stream)
            print(f'needs_node={"false" if mode == "none" else "true"}', file=stream)
    print(f'Shard {index} Node fixture mode: {mode}', flush=True)
    return mode


def binding(plan, index):
    artifact_id = os.environ['PRODUCTS_ID']  # Immutable artifact ID from the successful producer upload.
    if not POS_INT.fullmatch(artifact_id):
        raise ValueError('Missing product artifact identity')
    result = dict(
        index=index,
        identity=plan['identity'],
        toolchain=plan['toolchain'],
        plan=os.environ['PLAN_SHA'],
        products=plan['products'],
        products_id=artifact_id,
    )
    nf = plan.get('node_fixture')
    if nf is not None and index in nf['shards'] and nf['archive'] is not None:
        fixture_id = os.environ.get('NODE_FIXTURE_ID', '')
        if not POS_INT.fullmatch(fixture_id):
            raise ValueError(f'Shard {index}: missing Node fixture artifact identity')
        result['node_fixture'] = nf['archive']
        result['node_fixture_id'] = fixture_id
    return result


@contextmanager
def prepared_node_fixture(temp: Path, plan: dict, index: int):
    nf = plan.get('node_fixture')
    if nf is None or index not in nf['shards']:
        yield
        return
    if transport.digest(PACKAGE_LOCK) != nf['package_lock']:
        raise ValueError('ui/package-lock.json digest mismatch for Show fixture shard')
    old_path = os.environ.get('PATH', '')
    old_req = os.environ.get('AVIBE_REQUIRE_PREPACKAGED_NODE_FIXTURE')
    try:
        if nf['archive'] is not None:
            fixture_id = os.environ.get('NODE_FIXTURE_ID', '')
            if not POS_INT.fullmatch(fixture_id):
                raise ValueError('Missing Node fixture artifact ID for Show fixture shard')
            archive = temp / 'gate-node-fixture/node-fixture.tgz'
            if not archive.is_file() or transport.digest(archive) != nf['archive']:
                raise ValueError('Missing or tampered Node fixture archive')
            runtime = temp / 'node-fixture-runtime'
            if runtime.exists():
                shutil.rmtree(runtime)
            runtime.mkdir(parents=True)
            with tarfile.open(archive, 'r:gz') as packed:
                packed.extractall(runtime, filter='data')
            node_bin = runtime / 'bin/node'
            if node_bin.is_symlink() or not node_bin.is_file() or not (node_bin.stat().st_mode & 0o111):
                raise ValueError('Extracted Node fixture runtime is missing executable bin/node')
            extracted_modules = runtime / 'ui/node_modules'
            if not (extracted_modules / 'vite/package.json').is_file():
                raise ValueError('Extracted Node fixture archive is missing ui/node_modules/vite')
            target_modules = Path('ui/node_modules')
            if target_modules.is_symlink():
                raise ValueError('Refusing to unpack Node fixture into symlinked ui/node_modules')
            if target_modules.exists():
                shutil.rmtree(target_modules)
            shutil.move(str(extracted_modules), str(target_modules))
            os.environ['PATH'] = str(runtime / 'bin') + os.pathsep + old_path
            resolved = transport.verify_node_fixture_runtime(
                os.environ, expected_version=nf['node_version'], require_vite=True,
            )
            if resolved != node_bin.resolve():
                raise ValueError('PATH did not resolve to the verified extracted pinned Node binary')
        else:
            transport.verify_node_fixture_runtime(
                os.environ, expected_version=nf['node_version'], require_vite=False,
            )
            if not Path('ui/node_modules/vite/package.json').is_file():
                subprocess.run(['npm', 'ci'], cwd='ui', check=True)
            transport.verify_node_fixture_runtime(
                os.environ, expected_version=nf['node_version'], require_vite=True,
            )
        os.environ['AVIBE_REQUIRE_PREPACKAGED_NODE_FIXTURE'] = '1'
        yield
    finally:
        os.environ['PATH'] = old_path
        if old_req is None:
            os.environ.pop('AVIBE_REQUIRE_PREPACKAGED_NODE_FIXTURE', None)
        else:
            os.environ['AVIBE_REQUIRE_PREPACKAGED_NODE_FIXTURE'] = old_req


def collect(temp, index):
    source = temp / 'gate-input'
    plan = load_plan(source / 'plan.json', mac=True, checkout_role='candidate')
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
    with prepared_node_fixture(temp, plan, index):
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
    plan = load_plan(temp / 'gate-input/plan.json', mac=False, checkout_role='trusted')
    root = temp / 'gate-evidence'
    shards = plan['assignment']['shards']
    if {p.name for p in root.iterdir()} != {str(i) for i in range(len(shards))}:
        raise ValueError('Missing, duplicate or extraneous shard evidence')
    for index in range(len(shards)):
        verify_worker(plan, index, root / str(index))
    ident = plan['identity']
    assigned_count = sum(map(len, shards))
    retired = list(plan['assignment']['retired'])
    proof = {
        'schema_version': PROOF_SCHEMA_VERSION,
        'repository': ident['repository'],
        'workflow_path': ident['workflow_path'],
        'workflow_ref': ident['workflow_ref'],
        'workflow_sha': ident['workflow_sha'],
        'event': ident['event'],
        'run_id': ident['run'],
        'run_attempt': ident['attempt'],
        'mode': ident['mode'],
        'source_sha': ident['source_sha'],
        'verdict_job': MODE_VERDICT_JOBS[ident['mode']],
        'plan_sha': os.environ['PLAN_SHA'],
        'products_sha': plan['products'],
        'products_id': os.environ['PRODUCTS_ID'],
        'shard_count': len(shards),
        'shards': list(range(len(shards))),
        'rc_candidate_count': plan['assignment']['rc_candidate_count'],
        'rc_set_sha256': plan['assignment']['rc_set_sha256'],
        'dormant_set_sha256': plan['assignment']['dormant_set_sha256'],
        'assigned_count': assigned_count,
        'passed_count': assigned_count,
        'retired': retired,
    }
    proof_dir = temp / 'gate-proof'
    proof_dir.mkdir(exist_ok=True)
    transport.save(proof_dir / 'candidate-proof.json', proof)
    print(
        f'{assigned_count} assigned XCTest methods passed across {len(shards)} shards '
        f'(mode={ident["mode"]}, source_sha={ident["source_sha"]}, retired={len(retired)})'
    )
    if retired:
        print(f'Retired methods explicitly excluded (not counted as passed): {", ".join(retired)}')
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('prepare')
    commands.add_parser('shard-node').add_argument('shard', type=int)
    commands.add_parser('collect').add_argument('shard', type=int)
    commands.add_parser('verdict')
    args = parser.parse_args()
    temp = Path(os.environ['RUNNER_TEMP'])
    if args.command == 'collect':
        collect(temp, args.shard)
    elif args.command == 'shard-node':
        shard_node_mode(temp, args.shard)
    elif args.command == 'prepare':
        prepare(temp)
    else:
        verdict(temp)


if __name__ == '__main__':
    main()
