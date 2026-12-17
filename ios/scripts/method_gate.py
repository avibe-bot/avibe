"""Trusted iOS 4-shard gate entry points: seal compiled products, collect, and adjudicate on Linux.

`prepare` consumes both schemes' already-built Debug products on the candidate
checkout (`SOURCE_SHA`). `shard-node` and `collect` verify the sealed plan and
optionally unpack/verify the pinned Node fixture runtime only on shards that
actually run Show fixture tests. `verdict` runs on Linux from the trusted
`master` workflow checkout (`WORKFLOW_SHA`) and writes `candidate-proof.json`.
"""
from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import platform
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import sys
import tarfile
import time

from ios.scripts import pr_xctest_shards as transport
from ios.scripts.method_gate_plan import (
    MODE_EVENTS,
    PLANNER_VERSION,
    Policy,
    SHARDS,
    SUPPORTED_PLANNER_VERSIONS,
    TARGETS,
)
from ios.scripts.xctest_stall_retry import (
    XCRESULT_CLOCK_NAME,
    XCRESULT_TIMING_SCHEMA_VERSION,
    _ACTIONS_STAMP,
    _CASE,
    _DRIVER_ERROR,
    _ERROR_OF,
    _EXECUTE_FAILED,
    _FILE_ERROR,
    _RESTARTED,
    _SELECTED_END,
    _is_split_process_assertion_continuation,
    extract_xcresult_case_timings,
    parse_timing_payload,
)
from scripts import ci_native_pr_tests as native
from scripts import ios_candidate_proof as candidate_proof
from scripts import ios_rc_stall_ledger as rc_ledger

WORKFLOW_PATH = '.github/workflows/ios-gate.yml'
RC_DRILL_MODE = 'rc-drill'
RC_LIKE_MODES = frozenset({'rc', RC_DRILL_MODE})
MODE_WORKFLOW_PATHS = {
    'rc': '.github/workflows/ios-gate.yml',
    RC_DRILL_MODE: '.github/workflows/ios-gate.yml',
    'optional-pr': '.github/workflows/ios-optional-pr.yml',
}
MODE_VERDICT_JOBS = {
    'rc': 'ios-gate-verdict',
    RC_DRILL_MODE: 'ios-gate-verdict',
    'optional-pr': 'ios-optional-pr-verdict',
}
MODE_INPUT_ARTIFACT_PREFIXES = {
    'rc': candidate_proof.RC_INPUT_ARTIFACT_PREFIX,
    RC_DRILL_MODE: candidate_proof.RC_INPUT_ARTIFACT_PREFIX,
    'optional-pr': 'ios-optional-pr-input-',
}
MODE_EVIDENCE_ARTIFACT_PREFIXES = {
    'rc': candidate_proof.RC_EVIDENCE_ARTIFACT_PREFIX,
    RC_DRILL_MODE: candidate_proof.RC_EVIDENCE_ARTIFACT_PREFIX,
    'optional-pr': 'ios-optional-pr-evidence-',
}
TRUSTED_REF = 'refs/heads/master'
VERDICT_JOB = 'ios-gate-verdict'
PACKAGE_LOCK = Path('ui/package-lock.json')
PROOF_SCHEMA_VERSION = 2
OPTIONAL_PR_PROOF_SCHEMA_VERSION = 1
DRILL_RETRY_METHOD = 'AvibeTests/AppLockMachineTests/testReturnLocksExactlyAtTheThreshold'
DRILL_ENV_KEY = 'AVIBE_RC_DRILL_FAIL_ONCE'
DRILL_RUNNER_ENV_KEY = 'TEST_RUNNER_AVIBE_RC_DRILL_FAIL_ONCE'
DRILL_ENV_VALUE = 'AppLockMachineTests.testReturnLocksExactlyAtTheThreshold'
SHA40 = re.compile(r'^[0-9a-f]{40}$')
SHA64 = re.compile(r'^[0-9a-f]{64}$')
POS_INT = re.compile(r'^[1-9][0-9]*$')


def _sha40(value: str, label: str) -> str:
    lowered = value.lower()
    if not SHA40.fullmatch(lowered):
        raise ValueError(f'Invalid {label}: {value!r}')
    return lowered


def run_identity(*, checkout_role: str = 'candidate', expected_attempt: str | None = None):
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
    if mode == RC_DRILL_MODE and source_sha != workflow_sha:
        raise ValueError('Diagnostic drill requires source_sha == workflow_sha (master tip)')
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip().lower()
    expected_head = source_sha if checkout_role == 'candidate' else workflow_sha
    if head != expected_head:
        raise ValueError(f'Checkout HEAD {head} does not match expected {checkout_role} SHA {expected_head}')
    if not all(POS_INT.fullmatch(env[k]) for k in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')):
        raise ValueError('Invalid Actions run or attempt identity')
    attempt_value = env['GITHUB_RUN_ATTEMPT'] if expected_attempt is None else str(expected_attempt)
    if not POS_INT.fullmatch(attempt_value):
        raise ValueError(f'Invalid expected attempt identity: {attempt_value!r}')
    if int(attempt_value) > int(env['GITHUB_RUN_ATTEMPT']):
        raise ValueError(f'Attempt {attempt_value} exceeds current GITHUB_RUN_ATTEMPT {env["GITHUB_RUN_ATTEMPT"]}')
    return dict(
        repository=env['GITHUB_REPOSITORY'],
        workflow_path=workflow_path,
        workflow_ref=workflow_ref,
        workflow_sha=workflow_sha,
        source_sha=source_sha,
        run=env['GITHUB_RUN_ID'],
        attempt=attempt_value,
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

    # Trim only direct build outputs, never bundle contents. Xcode lists libIrohLib.a
    # only for coverage, but both top-level .appex paths are DependentProductPaths.
    def runtime_product(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        path = Path(member.name)
        if path.parent == Path(apps.name) and (
            path.name == 'libIrohLib.a' or path.suffix in {'.swiftmodule', '.swiftdoc', '.swiftsourceinfo'}
        ):
            return None
        return member

    # tarfile also avoids BSD tar's synthetic AppleDouble ._*.xctestrun sidecars.
    with tarfile.open(archive, 'w:gz', compresslevel=1) as packed:
        packed.add(products, arcname='.', filter=runtime_product)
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
PLANNER_MODULE_PATH = 'ios/scripts/method_gate_plan.py'


def _parse_planner_version_source(source: str, *, context: str) -> int:
    """Statically parse top-level ``PLANNER_VERSION`` from candidate planner source without executing it."""
    try:
        tree = ast.parse(source, filename=context)
    except SyntaxError:
        raise ValueError(f'Invalid Python syntax in candidate planner module {context}') from None

    canonical: list[tuple[int, int]] = []
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == 'PLANNER_VERSION'
            and isinstance(node.targets[0].ctx, ast.Store)
        ):
            if not isinstance(node.value, ast.Constant) or type(node.value.value) is not int:
                raise ValueError(f'Non-literal PLANNER_VERSION in {context}')
            canonical.append((id(node.targets[0]), node.value.value))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == 'PLANNER_VERSION'
            and isinstance(node.target.ctx, ast.Store)
        ):
            if node.value is None or not isinstance(node.value, ast.Constant) or type(node.value.value) is not int:
                raise ValueError(f'Non-literal PLANNER_VERSION in {context}')
            canonical.append((id(node.target), node.value.value))

    if len(canonical) > 1:
        raise ValueError(f'Duplicate PLANNER_VERSION assignments in {context}')
    allowed_target_id = canonical[0][0] if canonical else None

    # Walk the entire module AST to reject any other binding, redefinition, import, or deletion of PLANNER_VERSION
    # (including walrus := in any RHS/expression, del, AugAssign, nested/conditional assigns, imports, defs, classes).
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Name)
            and node.id == 'PLANNER_VERSION'
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and id(node) != allowed_target_id
        ):
            raise ValueError(f'Unsupported or non-canonical PLANNER_VERSION binding in {context}')
        if isinstance(node, ast.alias) and (node.asname or node.name.split('.')[0]) == 'PLANNER_VERSION':
            raise ValueError(f'Imported PLANNER_VERSION binding is not allowed in {context}')
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == 'PLANNER_VERSION':
            raise ValueError(f'Function or class PLANNER_VERSION binding is not allowed in {context}')
        if isinstance(node, ast.arg) and node.arg == 'PLANNER_VERSION':
            raise ValueError(f'Parameter PLANNER_VERSION binding is not allowed in {context}')
        if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == 'PLANNER_VERSION':
            raise ValueError(f'Pattern or handler PLANNER_VERSION binding is not allowed in {context}')
        if isinstance(node, ast.MatchMapping) and node.rest == 'PLANNER_VERSION':
            raise ValueError(f'Pattern PLANNER_VERSION binding is not allowed in {context}')
        if isinstance(node, (ast.Global, ast.Nonlocal)) and 'PLANNER_VERSION' in node.names:
            raise ValueError(f'Global/nonlocal PLANNER_VERSION declaration is not allowed in {context}')

    if not canonical:
        return 1
    version = canonical[0][1]
    if version not in SUPPORTED_PLANNER_VERSIONS:
        raise ValueError(f'Unsupported PLANNER_VERSION={version!r} in {context}')
    return version


def load_candidate_planner_version(
    source_sha: str,
    workflow_sha: str,
    *,
    checkout_role: str,
) -> int:
    """Resolve Git-authenticated candidate ``PLANNER_VERSION`` statically (never executes candidate code)."""
    if checkout_role == 'candidate' or source_sha == workflow_sha:
        return PLANNER_VERSION
    try:
        blob = subprocess.check_output(['git', 'show', f'{source_sha}:{PLANNER_MODULE_PATH}'])
    except subprocess.CalledProcessError:
        raise ValueError(f'Missing candidate planner module {PLANNER_MODULE_PATH} at {source_sha}') from None
    try:
        source = blob.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'Invalid UTF-8 in candidate planner module {PLANNER_MODULE_PATH} at {source_sha}') from None
    return _parse_planner_version_source(source, context=f'{PLANNER_MODULE_PATH}@{source_sha}')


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


def load_plan(file, *, mac: bool, checkout_role: str = 'candidate', expected_build_attempt: str | None = None):
    if transport.digest(file) != os.environ['PLAN_SHA']:
        raise ValueError('Plan digest mismatch')
    plan = read_json(file)
    mode = os.environ.get('IOS_GATE_MODE', '')
    if expected_build_attempt is not None:
        build_attempt = str(expected_build_attempt)
    elif mode in SHARDS and os.environ.get('BUILD_ATTEMPT'):
        build_attempt = os.environ['BUILD_ATTEMPT']
    else:
        build_attempt = os.environ['GITHUB_RUN_ATTEMPT']
    if plan.get('version') != 2 or plan.get('identity') != run_identity(
        checkout_role=checkout_role, expected_attempt=build_attempt,
    ):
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
    planner_version = load_candidate_planner_version(
        ident['source_sha'],
        ident['workflow_sha'],
        checkout_role=checkout_role,
    )
    if (
        set(plan['specs']) != set(TARGETS)
        or not SHA64.fullmatch(plan['products'])
        or policy.select(
            plan['catalogs'], [], ident['event'], ident['mode'], planner_version=planner_version,
        ) != plan['assignment']
    ):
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


def binding(plan, index, *, shard_attempt: str | None = None):
    artifact_id = os.environ['PRODUCTS_ID']  # Immutable artifact ID from the successful producer upload.
    if not POS_INT.fullmatch(artifact_id):
        raise ValueError('Missing product artifact identity')
    effective_attempt = os.environ['GITHUB_RUN_ATTEMPT'] if shard_attempt is None else str(shard_attempt)
    if not POS_INT.fullmatch(effective_attempt):
        raise ValueError(f'Shard {index}: invalid shard attempt {effective_attempt!r}')
    build_attempt = str(plan['identity']['attempt'])
    if int(effective_attempt) < int(build_attempt):
        raise ValueError(
            f'Shard {index}: shard attempt {effective_attempt} precedes build attempt {build_attempt}'
        )
    shard_identity = {**plan['identity'], 'attempt': effective_attempt}
    result = dict(
        index=index,
        identity=shard_identity,
        toolchain=plan['toolchain'],
        plan=os.environ['PLAN_SHA'],
        products=plan['products'],
        products_id=artifact_id,
    )
    if plan['identity']['mode'] in RC_LIKE_MODES:
        result['build_attempt'] = build_attempt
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


def _check_non_passing_nodes(
    report: dict,
    target: str,
    *,
    allowed_failed_methods: set[str] | frozenset[str] | None = None,
) -> None:
    """Walk the entire xcresult tree; reject skips/flaky/expected failures and unexpected failures."""
    allowed_pairs: set[tuple[str, str]] = set()
    if allowed_failed_methods:
        for method in allowed_failed_methods:
            t_name, cls_name, meth_name = method.split('/')
            allowed_pairs.add((t_name, f'{cls_name}/{meth_name}'))
    seen_failed: set[tuple[str, str]] = set()

    def visit(node: dict, bundle: str | None = None) -> None:
        kind = node.get('nodeType')
        if kind in ('Unit test bundle', 'UI test bundle'):
            bundle = node.get('name')
        result = node.get('result')
        if result in {'Skipped', 'Expected Failure', 'Flaky'}:
            raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({result})')
        if kind == 'Repetition':
            raise ValueError(f'{target}: XCTest Repetition node not allowed ({node.get("name")})')
        if result == 'Failed':
            if not allowed_pairs:
                raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({result})')
            if kind == 'Test Case':
                ident = str(node.get('nodeIdentifier', '')).removesuffix('()')
                pair = (bundle or '', ident)
                if pair not in allowed_pairs:
                    raise ValueError(f'{target}: unexpected failed XCTest case: {bundle}/{ident}')
                seen_failed.add(pair)
        for child in node.get('children', []):
            visit(child, bundle)

    for top in report['testNodes']:
        visit(top)
    missing = allowed_pairs - seen_failed
    if missing:
        names = ', '.join(sorted(f'{b}/{i}' for b, i in missing))
        raise ValueError(f'{target}: failed method(s) missing Failed node in xcresult: {names}')


def _extract_first_pass_failed_methods(report: dict, target: str, assigned_methods: list[str]) -> list[str]:
    """Return sorted failed method IDs from a clean first-pass xcresult tree; fail closed on skips/dupes/extras."""
    assigned = set(assigned_methods)
    cases: dict[str, list[str | None]] = {}

    def visit(node: dict, bundle: str | None = None) -> None:
        kind = node.get('nodeType')
        if kind in ('Unit test bundle', 'UI test bundle'):
            bundle = node.get('name')
        result = node.get('result')
        if result in {'Skipped', 'Expected Failure', 'Flaky'}:
            raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({result})')
        if kind == 'Repetition':
            raise ValueError(f'{target}: XCTest Repetition node not allowed ({node.get("name")})')
        if kind == 'Test Case':
            if bundle != target:
                raise ValueError(f'{target}: unexpected XCTest bundle in first-pass report: {bundle!r}')
            ident = str(node.get('nodeIdentifier', '')).removesuffix('()')
            cases.setdefault(f'{bundle}/{ident}', []).append(result)
        for child in node.get('children', []):
            visit(child, bundle)

    for top in report['testNodes']:
        visit(top)
    if any(len(results) != 1 for results in cases.values()):
        raise ValueError(f'{target}: duplicate XCTest case in first-pass report')
    if set(cases) != assigned:
        raise ValueError(f'{target}: first-pass xcresult methods do not match exact shard assignment')
    failed = sorted(m for m, results in cases.items() if results == ['Failed'])
    other = [m for m, results in cases.items() if results not in (['Passed'], ['Failed'])]
    if other or not failed:
        raise ValueError(f'{target}: first-pass exit 65 lacks clean Failed method outcomes')
    return failed


def validate_first_pass_log_clean_failure(
    log_lines: list[str],
    target: str,
    expected_failed_methods: list[str],
) -> None:
    """Reject crashes, restarts, independent driver/xcodebuild errors, and unattributed failures."""
    current: tuple[str, str, str] | None = None
    failed_ids: set[str] = set()
    erred_ids: set[str] = set()
    ended = False
    driver_ended = False
    prev_raw: str | None = None
    for line in log_lines:
        raw = _ACTIONS_STAMP.sub('', line)
        prev, prev_raw = prev_raw, raw
        record = raw.strip()
        if _RESTARTED in line:
            raise ValueError(f'{target}: test process crashed or timed out and was restarted; retry refused')
        error_of = _ERROR_OF.search(line)
        if error_of:
            err_tuple = (error_of['target'], error_of['cls'], error_of['method'])
            if current is None or err_tuple != current:
                raise ValueError(f'{target}: XCTest error outside its own method execution; retry refused')
            erred_ids.add(f'{err_tuple[0]}/{err_tuple[1]}/{err_tuple[2]}')
        if (
            _DRIVER_ERROR.match(record)
            and not _is_split_process_assertion_continuation(prev, raw)
        ) or (not error_of and _FILE_ERROR.search(record)):
            raise ValueError(f'{target}: independent xcodebuild/driver error: {record}')
        if _SELECTED_END.fullmatch(record):
            if ended or not failed_ids or current is not None:
                raise ValueError(f'{target}: unexpected selected suite completion')
            ended = True
            continue
        if record == _EXECUTE_FAILED:
            if not ended or driver_ended:
                raise ValueError(f'{target}: unexpected xcodebuild completion')
            driver_ended = True
            continue
        case = _CASE.search(line)
        if case:
            if ended:
                raise ValueError(f'{target}: test activity after selected suite ended')
            full_id = f"{case['target']}/{case['cls']}/{case['method']}"
            if case['event'] == 'started':
                current = (case['target'], case['cls'], case['method'])
            elif case['event'] == 'failed':
                if current != (case['target'], case['cls'], case['method']) or case['target'] != target:
                    raise ValueError(f'{target}: {full_id} failed outside its own lines')
                failed_ids.add(full_id)
                current = None
            else:
                current = None
    if not ended or not driver_ended:
        raise ValueError(f'{target}: first-pass xcodebuild run did not complete cleanly; retry refused')
    unattributed = sorted(erred_ids - failed_ids)
    if unattributed:
        raise ValueError(f'{target}: XCTest error without matching failed line: {", ".join(unattributed)}')
    if failed_ids != set(expected_failed_methods):
        raise ValueError(
            f'{target}: first-pass log failed methods {sorted(failed_ids)} '
            f'do not match xcresult failed methods {sorted(expected_failed_methods)}'
        )


GATE_NOTICE = '[gate-notice] '
GATE_NOTICE_LIMIT = 5
GATE_NOTICE_CHARS = 4000
SAME_ORIGIN_NOTICE = 'same-origin '


def surface_gate_notices(log_path: Path, target: str) -> list[str]:
    """Print a test's `[gate-notice] ` lines from the saved xcodebuild log as notices.

    A passing shard uploads neither its log nor its result bundle, and the
    log's replay to the console stops after 2 s (`run_logged`), so a note a
    test prints on a pass is otherwise lost. The text after the marker is
    taken even when other output ran into the start of the line; at most
    `GATE_NOTICE_LIMIT` per target, each cut to `GATE_NOTICE_CHARS`. Keep
    the same-origin trace (including its one possible process-loss retry)
    even if earlier notes filled the budget. Purely
    informational: nothing here reaches the receipt or the verdict, and a log
    that cannot be read (missing, a directory, unreadable) yields no notes
    instead of failing the shard. The log is read a line at a time.
    """
    notes = []
    try:
        with log_path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                at = line.find(GATE_NOTICE)
                if at < 0:
                    continue
                note = line[at + len(GATE_NOTICE):].rstrip('\r\n')[:GATE_NOTICE_CHARS]
                if len(notes) < GATE_NOTICE_LIMIT:
                    notes.append(note)
                elif note.startswith(SAME_ORIGIN_NOTICE):
                    for i in reversed(range(len(notes))):
                        if not notes[i].startswith(SAME_ORIGIN_NOTICE):
                            notes.pop(i)
                            notes.append(note)
                            break
                if len(notes) == GATE_NOTICE_LIMIT and sum(n.startswith(SAME_ORIGIN_NOTICE) for n in notes) >= 2:
                    break
    except OSError:
        return []
    if notes:
        # The replay before this can stop in the middle of a line (or the log
        # can end without one), and the runner reads a command only at the
        # start of a line.
        print(flush=True)
    for note in notes:
        escaped = note.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print(f'::notice title=iOS test note ({target})::{escaped}', flush=True)
    return notes


SLOW_WAIT_MARKER = '[popup-test] slow-wait'
SLOW_WAIT_COMPOSE_FAILURE_MARKER = '<compose failure'
SLOW_WAIT_LOG_PREDICATE = (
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
SLOW_WAIT_LOG_BOOT_TIMEOUT_S = 60
SLOW_WAIT_LOG_TIMEOUT_S = 60
SLOW_WAIT_LOG_TOTAL_TIMEOUT_S = 120
SLOW_WAIT_LOG_MAX_BYTES = 256 * 1024
SLOW_WAIT_LOG_FILTERED_MAX_BYTES = 2 * 1024 * 1024
SLOW_WAIT_LOG_HEAD_LINES = 150
SLOW_WAIT_LOG_TAIL_LINES = 250
SLOW_WAIT_LOG_MAX_LINES = SLOW_WAIT_LOG_HEAD_LINES + SLOW_WAIT_LOG_TAIL_LINES
SLOW_WAIT_LOG_MAX_LINE_CHARS = 600
SLOW_WAIT_LOG_DEFAULT_MINUTES = 30
SLOW_WAIT_LOG_MAX_MINUTES = 60
SLOW_WAIT_LOG_MARGIN_S = 120
SLOW_WAIT_LOG_END_MARGIN_S = 60
_SLOW_WAIT_CLOCK_RE = re.compile(
    r'clocks at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z),\s*(\d+(?:\.\d+)?)\s+s into the wait'
)
_SIMLOG_TIMESTAMP_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?(?=\s|$)'
)
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f-\x9f]')


def _parse_simlog_timestamp(line: str) -> datetime | None:
    match = _SIMLOG_TIMESTAMP_RE.match(line)
    if not match:
        return None
    date_part, time_part, frac_part, tz_part = match.groups()
    iso = f'{date_part}T{time_part}'
    if frac_part:
        iso += '.' + frac_part[:6].ljust(6, '0')
    if tz_part:
        if tz_part == 'Z':
            iso += '+00:00'
        elif ':' in tz_part:
            iso += tz_part
        else:
            iso += f'{tz_part[:3]}:{tz_part[3:]}'
    else:
        iso += '+00:00'
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _slow_wait_log_window(slow_notes: list[str]) -> tuple[datetime | None, datetime | None]:
    starts: list[datetime] = []
    clocks: list[datetime] = []
    for note in slow_notes:
        for match in _SLOW_WAIT_CLOCK_RE.finditer(note):
            try:
                ts = datetime.fromisoformat(match.group(1).replace('Z', '+00:00'))
                elapsed_s = float(match.group(2))
                starts.append(ts - timedelta(seconds=elapsed_s))
                clocks.append(ts)
            except (ValueError, OverflowError):
                continue
    if not starts:
        return None, None
    try:
        return (
            min(starts) - timedelta(seconds=SLOW_WAIT_LOG_MARGIN_S),
            max(clocks) + timedelta(seconds=SLOW_WAIT_LOG_END_MARGIN_S),
        )
    except (ValueError, OverflowError):
        return None, None


def dump_slow_wait_simulator_log(notes: list[str]) -> None:
    """Best-effort bounded read of the simulator log when a slow-wait note appeared.

    Runs at most once per `collect` and only prints into the job log. Never
    raises and never touches the receipt, summary, verdict, outputs, or exit code.
    """
    slow_notes = [note for note in notes if SLOW_WAIT_MARKER in note]
    if not slow_notes:
        return
    try:
        simulator_id = os.environ.get('SIMULATOR_ID', '')
        if not simulator_id:
            print('simulator log read skipped: missing SIMULATOR_ID', flush=True)
            return

        total_deadline = time.monotonic() + SLOW_WAIT_LOG_TOTAL_TIMEOUT_S
        boot_cmd = ['xcrun', 'simctl', 'bootstatus', simulator_id, '-b']
        try:
            boot_proc = subprocess.run(
                boot_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=SLOW_WAIT_LOG_BOOT_TIMEOUT_S,
            )
            if boot_proc.returncode != 0:
                err_text = _CONTROL_CHARS_RE.sub(
                    ' ', boot_proc.stderr.decode('utf-8', errors='replace'),
                ).strip()[:200]
                detail = f' ({err_text})' if err_text else ''
                print(f'simulator log read skipped: bootstatus exit {boot_proc.returncode}{detail}', flush=True)
        except subprocess.TimeoutExpired:
            print(
                f'simulator log read skipped: bootstatus timed out after {SLOW_WAIT_LOG_BOOT_TIMEOUT_S} s',
                flush=True,
            )
        except Exception as exc:
            reason = _CONTROL_CHARS_RE.sub(' ', f'{type(exc).__name__}: {exc}').strip()[:200]
            print(f'simulator log read skipped: bootstatus {reason}', flush=True)

        log_timeout = min(SLOW_WAIT_LOG_TIMEOUT_S, max(0.0, total_deadline - time.monotonic()))
        if log_timeout <= 0:
            print(f'simulator log read skipped: timed out after {SLOW_WAIT_LOG_TOTAL_TIMEOUT_S} s', flush=True)
            return

        window_start, window_end = _slow_wait_log_window(slow_notes)
        if window_start is not None:
            span_s = (datetime.now(timezone.utc) - window_start).total_seconds()
            window_minutes = max(1, min(SLOW_WAIT_LOG_MAX_MINUTES, math.ceil(span_s / 60)))
            max_bytes = SLOW_WAIT_LOG_FILTERED_MAX_BYTES
        else:
            window_minutes = SLOW_WAIT_LOG_DEFAULT_MINUTES
            max_bytes = SLOW_WAIT_LOG_MAX_BYTES

        cmd = [
            'xcrun', 'simctl', 'spawn', simulator_id,
            'log', 'show', '--last', f'{window_minutes}m',
            '--style', 'compact', '--predicate', SLOW_WAIT_LOG_PREDICATE,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + log_timeout
        out_buf = bytearray()
        err_buf = bytearray()
        dropped_bytes = 0
        timed_out = False
        try:
            streams = [stream for stream in (proc.stdout, proc.stderr) if stream is not None]
            with selectors.DefaultSelector() as sel:
                for stream in streams:
                    sel.register(stream, selectors.EVENT_READ)
                while sel.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    events = sel.select(timeout=min(remaining, 0.2))
                    if not events:
                        continue
                    for key, _ in events:
                        chunk = os.read(key.fd, 16384)
                        if not chunk:
                            sel.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        if key.fileobj is proc.stdout:
                            out_buf.extend(chunk)
                            if len(out_buf) > max_bytes:
                                excess = len(out_buf) - max_bytes
                                del out_buf[:excess]
                                dropped_bytes += excess
                        elif len(err_buf) < 4096:
                            err_buf.extend(chunk[:4096 - len(err_buf)])
            if timed_out:
                proc.kill()
                proc.wait()
                print(f'simulator log read skipped: timed out after {SLOW_WAIT_LOG_TIMEOUT_S} s', flush=True)
                return
            remaining = max(0.0, deadline - time.monotonic())
            try:
                returncode = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                print(f'simulator log read skipped: timed out after {SLOW_WAIT_LOG_TIMEOUT_S} s', flush=True)
                return
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        if returncode != 0:
            err_text = _CONTROL_CHARS_RE.sub(
                ' ', err_buf.decode('utf-8', errors='replace'),
            ).strip()[:200]
            detail = f' ({err_text})' if err_text else ''
            print(f'simulator log read skipped: exit {returncode}{detail}', flush=True)
            return

        text = out_buf.decode('utf-8', errors='replace')
        if not text.strip():
            print('simulator log read skipped: empty output', flush=True)
            return

        raw_lines = text.splitlines()
        in_window_lines: list[str] = []
        before_window = 0
        after_window = 0
        has_timestamp_before_window = False
        if window_start is not None and window_end is not None:
            parsed = [(line, _parse_simlog_timestamp(line)) for line in raw_lines]
            if any(ts is not None for _, ts in parsed):
                state = 'before'
                for line, ts in parsed:
                    if ts is not None:
                        if ts < window_start:
                            state = 'before'
                            has_timestamp_before_window = True
                        elif ts > window_end:
                            state = 'after'
                        else:
                            state = 'in'
                    if state == 'in':
                        in_window_lines.append(line)
                    elif state == 'before':
                        before_window += 1
                    else:
                        after_window += 1
            else:
                in_window_lines = raw_lines
        else:
            in_window_lines = raw_lines
        outside_window = before_window + after_window
        possible_timezone_mismatch = (
            window_start is not None and not in_window_lines and outside_window > 0
        )
        window_start_may_be_lost = (
            window_start is not None and dropped_bytes > 0 and not has_timestamp_before_window
        )
        candidate_lines = raw_lines if possible_timezone_mismatch else in_window_lines

        filtered_lines: list[str] = []
        compose_failure = 0
        dropping_compose = False
        for line in candidate_lines:
            if _parse_simlog_timestamp(line) is not None:
                dropping_compose = SLOW_WAIT_COMPOSE_FAILURE_MARKER in line
                if dropping_compose:
                    compose_failure += 1
                else:
                    filtered_lines.append(line)
            elif dropping_compose or SLOW_WAIT_COMPOSE_FAILURE_MARKER in line:
                compose_failure += 1
            else:
                filtered_lines.append(line)

        if len(filtered_lines) > SLOW_WAIT_LOG_MAX_LINES:
            over_cap = len(filtered_lines) - SLOW_WAIT_LOG_MAX_LINES
            kept_lines = (
                filtered_lines[:SLOW_WAIT_LOG_HEAD_LINES]
                + filtered_lines[-SLOW_WAIT_LOG_TAIL_LINES:]
            )
        else:
            over_cap = 0
            kept_lines = filtered_lines

        if window_start is not None and window_end is not None:
            window_range = (
                f'{window_start.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]}Z'
                f'..{window_end.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]}Z'
            )
        else:
            window_range = 'unfiltered'

        extra_flags = ''
        if possible_timezone_mismatch:
            extra_flags += ' in_window=0 possible_timezone_mismatch'
        if window_start_may_be_lost:
            extra_flags += ' window_start_may_be_lost=true'

        stop_token = f'slow-wait-simlog-{secrets.token_hex(16)}'
        print('::group::iOS simulator log during a slow-wait (best effort)', flush=True)
        print(f'::stop-commands::{stop_token}', flush=True)
        try:
            print(
                f'  window=--last {window_minutes}m range={window_range} '
                f'dropped_bytes={dropped_bytes} before_window={before_window} '
                f'after_window={after_window} outside_window={outside_window} '
                f'over_cap={over_cap} compose_failure={compose_failure}{extra_flags} '
                f'predicate={SLOW_WAIT_LOG_PREDICATE}',
                flush=True,
            )
            for line in kept_lines:
                clean = _CONTROL_CHARS_RE.sub('', line.replace('\t', ' ')).replace(
                    stop_token, '',
                )[:SLOW_WAIT_LOG_MAX_LINE_CHARS]
                print(f'  {clean}', flush=True)
        finally:
            print(f'::{stop_token}::', flush=True)
            print('::endgroup::', flush=True)
    except Exception as exc:
        reason = _CONTROL_CHARS_RE.sub(' ', f'{type(exc).__name__}: {exc}').strip()[:200]
        print(f'simulator log read skipped: {reason}', flush=True)


CI_SCREENTIME_AGENT_LABEL = 'com.apple.ScreenTimeSettingsAgent'
CI_SCREENTIME_SERVICE_TARGET = f'user/foreground/{CI_SCREENTIME_AGENT_LABEL}'
CI_SCREENTIME_LEGACY_SERVICE_TARGET = f'system/{CI_SCREENTIME_AGENT_LABEL}'
CI_SCREENTIME_CMD_TIMEOUT_S = 15
CI_SCREENTIME_CMD_MAX_BYTES = 16 * 1024
CI_SCREENTIME_POLL_ATTEMPTS = 4
CI_SCREENTIME_POLL_INTERVAL_S = 0.5
CI_SCREENTIME_DETAIL_CHARS = 200
CI_SCREENTIME_LOG_SCAN_MAX_BYTES = 32 * 1024 * 1024
CI_SCREENTIME_CONN_FAILURE_MARKERS = (
    'ScreenTimeWebBrowserSettings initialization failed',
    'ScreenTimeWebBrowserSettings: Failed to establish a connection',
)


def _sanitize_ci_screentime_text(raw: bytes | str | None, *, limit: int) -> str:
    if raw is None:
        return ''
    text = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
    cleaned = ' '.join(_CONTROL_CHARS_RE.sub(' ', text).split())
    while '::' in cleaned:
        cleaned = cleaned.replace('::', ': :')
    while '##[' in cleaned:
        cleaned = cleaned.replace('##[', '# #[')
    return cleaned[:limit]


def _safe_ci_screentime_print(line: str) -> None:
    stream = sys.stdout
    if stream is None:
        return
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is not None:
        view = memoryview((line + '\n').encode('utf-8', errors='replace'))
        try:
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    return
                view = view[written:]
        except (OSError, ValueError):
            return
        return
    try:
        stream.write(line + '\n')
        stream.flush()
    except (AttributeError, OSError, ValueError):
        return


_ci_screentime_sleep = time.sleep


def _run_ci_screentime_cmd(cmd: list[str], *, timeout: float) -> dict[str, object]:
    if timeout <= 0:
        return {'rc': None, 'detail': 'timeout(0.0s)', 'timed_out': True}
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except Exception as exc:
        detail = _sanitize_ci_screentime_text(f'{type(exc).__name__}: {exc}', limit=CI_SCREENTIME_DETAIL_CHARS)
        return {'rc': None, 'detail': detail, 'timed_out': False}

    deadline = time.monotonic() + timeout
    out_buf = bytearray()
    timed_out = False
    try:
        if proc.stdout is not None:
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                while sel.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    events = sel.select(timeout=min(remaining, 0.2))
                    if not events:
                        continue
                    for key, _ in events:
                        chunk = os.read(key.fd, 4096)
                        if not chunk:
                            sel.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        if len(out_buf) < CI_SCREENTIME_CMD_MAX_BYTES:
                            take = CI_SCREENTIME_CMD_MAX_BYTES - len(out_buf)
                            out_buf.extend(chunk[:take])
        if timed_out:
            proc.kill()
            proc.wait()
            extra = _sanitize_ci_screentime_text(bytes(out_buf), limit=CI_SCREENTIME_DETAIL_CHARS)
            detail = f'timeout({timeout}s)' + (f': {extra}' if extra else '')
            return {'rc': None, 'detail': detail[:CI_SCREENTIME_DETAIL_CHARS], 'timed_out': True}
        remaining = max(0.0, deadline - time.monotonic())
        try:
            rc = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            extra = _sanitize_ci_screentime_text(bytes(out_buf), limit=CI_SCREENTIME_DETAIL_CHARS)
            detail = f'timeout({timeout}s)' + (f': {extra}' if extra else '')
            return {'rc': None, 'detail': detail[:CI_SCREENTIME_DETAIL_CHARS], 'timed_out': True}
        detail = _sanitize_ci_screentime_text(bytes(out_buf), limit=CI_SCREENTIME_DETAIL_CHARS)
        return {'rc': rc, 'detail': detail, 'timed_out': False}
    except Exception as exc:
        detail = _sanitize_ci_screentime_text(f'{type(exc).__name__}: {exc}', limit=CI_SCREENTIME_DETAIL_CHARS)
        return {'rc': None, 'detail': detail, 'timed_out': False}
    finally:
        if proc.stdout is not None and not proc.stdout.closed:
            proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _needs_legacy_screentime_target_fallback(step: dict[str, object]) -> bool:
    rc = step.get('rc')
    if not isinstance(rc, int) or rc == 0:
        return False
    return 'no such process' not in str(step.get('detail', '')).lower()


def _classify_screentime_list_result(res: dict[str, object]) -> str:
    rc = res.get('rc')
    if not isinstance(rc, int):
        return 'unknown'
    if rc == 0:
        return 'present'
    if rc == 113 or 'could not find service' in str(res.get('detail', '')).lower():
        return 'absent'
    return 'unknown'


def disable_ci_screentime_agent(simulator_id: str) -> dict[str, object]:
    """Best-effort bounded neutralization of unmigrated ScreenTimeSettingsAgent in CI simulators.

    Runs only when ``GITHUB_ACTIONS == 'true'`` and ``simulator_id`` is non-empty.
    Never raises and never touches receipt, evidence, verdict, or exit code.
    """
    sim_id = (simulator_id or '').strip()
    if os.environ.get('GITHUB_ACTIONS') != 'true' or not sim_id:
        return {'skipped': True, 'gone': False, 'steps': {}}
    try:
        list_cmd = ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'list', CI_SCREENTIME_AGENT_LABEL]
        results: dict[str, dict[str, object]] = {}
        step_order: list[str] = []

        def run_step(name: str, cmd: list[str]) -> dict[str, object]:
            step_order.append(name)
            res = _run_ci_screentime_cmd(cmd, timeout=CI_SCREENTIME_CMD_TIMEOUT_S)
            results[name] = res
            return res

        run_step('before', list_cmd)
        disable_res = run_step(
            'disable',
            ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'disable', CI_SCREENTIME_SERVICE_TARGET],
        )
        if _needs_legacy_screentime_target_fallback(disable_res):
            run_step(
                'disable_fallback',
                ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'disable', CI_SCREENTIME_LEGACY_SERVICE_TARGET],
            )
        bootout_res = run_step(
            'bootout',
            ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'bootout', CI_SCREENTIME_SERVICE_TARGET],
        )
        if _needs_legacy_screentime_target_fallback(bootout_res):
            run_step(
                'bootout_fallback',
                ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'bootout', CI_SCREENTIME_LEGACY_SERVICE_TARGET],
            )
        run_step('remove', ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'remove', CI_SCREENTIME_AGENT_LABEL])

        after_res = run_step('after', list_cmd)
        after_state = _classify_screentime_list_result(after_res)
        polls = 0
        while after_state == 'present' and polls < CI_SCREENTIME_POLL_ATTEMPTS:
            _ci_screentime_sleep(CI_SCREENTIME_POLL_INTERVAL_S)
            polls += 1
            after_res = _run_ci_screentime_cmd(list_cmd, timeout=CI_SCREENTIME_CMD_TIMEOUT_S)
            results['after'] = after_res
            after_state = _classify_screentime_list_result(after_res)

        gone = after_state == 'absent'
        parts = [f'gone={str(gone).lower()}', f'after_state={after_state}', f'polls={polls}']
        for name in step_order:
            step = results[name]
            rc = step['rc']
            rc_str = 'timeout' if step['timed_out'] else ('err' if rc is None else str(rc))
            detail = str(step['detail'] or '')
            parts.append(f'{name}=rc:{rc_str}({detail})' if detail else f'{name}=rc:{rc_str}')
        _safe_ci_screentime_print(f'[ci-screentime] neutralize {" ".join(parts)}')
        return {
            'skipped': False,
            'simulator_id': sim_id,
            'label': CI_SCREENTIME_AGENT_LABEL,
            'gone': gone,
            'after_state': after_state,
            'polls': polls,
            'steps': results,
        }
    except Exception as exc:
        reason = _sanitize_ci_screentime_text(f'{type(exc).__name__}: {exc}', limit=CI_SCREENTIME_DETAIL_CHARS)
        _safe_ci_screentime_print(f'[ci-screentime] neutralize skipped: {reason}')
        return {
            'skipped': False,
            'simulator_id': sim_id,
            'label': CI_SCREENTIME_AGENT_LABEL,
            'gone': False,
            'after_state': 'unknown',
            'steps': {},
        }


def _open_ci_screentime_dir_fd(directory: Path) -> int | None:
    try:
        return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None


def _scan_ci_screentime_logs(
    raw_dir: Path | None,
    log_paths: list[Path] | tuple[Path, ...],
    *,
    max_bytes: int = CI_SCREENTIME_LOG_SCAN_MAX_BYTES,
) -> tuple[int, int]:
    """Scan local shard xcodebuild logs within a strict shard-wide binary byte budget."""
    connection_failures = 0
    fetched_migrated = 0
    remaining = max(0, max_bytes)
    if remaining == 0 or not log_paths:
        return 0, 0

    def _count_line(raw_line: bytes) -> None:
        nonlocal connection_failures, fetched_migrated
        line = raw_line.decode('utf-8', errors='replace')
        if any(marker in line for marker in CI_SCREENTIME_CONN_FAILURE_MARKERS):
            connection_failures += 1
        if (
            'webBrowserSettings' in line
            and 'Fetched settings:' in line
            and 'migrationState=migrated' in line
        ):
            fetched_migrated += 1

    shared_dir_fd: int | None = None
    if raw_dir is not None:
        shared_dir_fd = _open_ci_screentime_dir_fd(raw_dir)
        if shared_dir_fd is None:
            return 0, 0

    try:
        for log_path in log_paths:
            if remaining <= 0:
                break
            path = Path(log_path)
            name = path.name
            if not name or name in ('.', '..') or '/' in name or '\\' in name:
                continue
            local_dir_fd: int | None = None
            fd: int | None = None
            try:
                if raw_dir is not None:
                    if path.parent not in (raw_dir, Path('.')):
                        continue
                    dir_fd = shared_dir_fd
                else:
                    local_dir_fd = _open_ci_screentime_dir_fd(path.parent)
                    if local_dir_fd is None:
                        continue
                    dir_fd = local_dir_fd
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=dir_fd,
                )
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                pending = bytearray()
                while remaining > 0:
                    chunk = os.read(fd, min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if b'\n' not in chunk:
                        pending.extend(chunk)
                        continue
                    parts = chunk.split(b'\n')
                    pending.extend(parts[0])
                    _count_line(bytes(pending))
                    pending.clear()
                    for middle in parts[1:-1]:
                        _count_line(middle)
                    pending.extend(parts[-1])
                if pending:
                    _count_line(bytes(pending))
            except OSError:
                continue
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if local_dir_fd is not None:
                    try:
                        os.close(local_dir_fd)
                    except OSError:
                        pass
    finally:
        if shared_dir_fd is not None:
            try:
                os.close(shared_dir_fd)
            except OSError:
                pass

    return connection_failures, fetched_migrated


def log_ci_screentime_summary(
    simulator_id: str,
    log_paths: list[Path] | tuple[Path, ...] = (),
    *,
    raw_dir: Path | None = None,
    max_bytes: int = CI_SCREENTIME_LOG_SCAN_MAX_BYTES,
) -> None:
    """Best-effort bounded post-shard ScreenTimeSettingsAgent presence and local shard log summary.

    Runs once at the end of ``collect()`` only when ``GITHUB_ACTIONS == 'true'`` and
    ``simulator_id`` is non-empty. Never raises and never mutates receipt, evidence, or verdict.
    """
    sim_id = (simulator_id or '').strip()
    if os.environ.get('GITHUB_ACTIONS') != 'true' or not sim_id:
        return
    try:
        list_res = _run_ci_screentime_cmd(
            ['xcrun', 'simctl', 'spawn', sim_id, 'launchctl', 'list', CI_SCREENTIME_AGENT_LABEL],
            timeout=CI_SCREENTIME_CMD_TIMEOUT_S,
        )
        list_state = _classify_screentime_list_result(list_res)
        if list_state == 'present':
            agent_present = 'true'
        elif list_state == 'absent':
            agent_present = 'false'
        else:
            agent_present = 'unknown'

        connection_failures, fetched_migrated = _scan_ci_screentime_logs(
            raw_dir,
            log_paths,
            max_bytes=max_bytes,
        )
        _safe_ci_screentime_print(
            f'[ci-screentime] post-shard agent_present={agent_present} '
            f'local_log_connection_failures={connection_failures} '
            f'local_log_fetched_migrated={fetched_migrated}'
        )
    except Exception as exc:
        reason = _sanitize_ci_screentime_text(f'{type(exc).__name__}: {exc}', limit=CI_SCREENTIME_DETAIL_CHARS)
        _safe_ci_screentime_print(f'[ci-screentime] post-shard skipped: {reason}')


def validate_retry_log_clean(log_lines: list[str], target: str) -> None:
    """Reject crashes, restarts, and independent driver errors in an isolated in-shard retry log."""
    prev_raw: str | None = None
    for line in log_lines:
        raw = _ACTIONS_STAMP.sub('', line)
        prev, prev_raw = prev_raw, raw
        record = raw.strip()
        if _RESTARTED in line:
            raise ValueError(f'{target}: in-shard retry process crashed or timed out and was restarted')
        if _DRIVER_ERROR.match(record) and not _is_split_process_assertion_continuation(prev, raw):
            raise ValueError(f'{target}: independent xcodebuild/driver error during in-shard retry: {record}')


def _find_drill_shards(plan: dict) -> tuple[int, int]:
    """Return ``(drill_retry_shard, drill_fail_shard)`` for the fixed non-publishable ``rc-drill``."""
    shards = plan['assignment']['shards']
    matches = [idx for idx, methods in enumerate(shards) if DRILL_RETRY_METHOD in methods]
    if len(matches) != 1:
        raise ValueError(
            f'rc-drill requires fixed method {DRILL_RETRY_METHOD} in exactly 1 shard, found {matches!r}'
        )
    retry_shard = matches[0]
    fail_shard = (retry_shard + 1) % len(shards)
    return retry_shard, fail_shard


# A failed first-pass method without a usable structured first-failure reason is never retried and
# never accepted: the shard ends red with one named line from this closed alphabet. Nothing from the
# xcresult, the log or the timing document reaches that line except these constants, identifiers that
# fullmatch `_NAMED_ID_RE`, and clamped integers.
FIRST_FAILURE_REASON_MISSING = 'missing'
FIRST_FAILURE_REASON_EXTRACTION_FAILED = 'extraction_failed'
FIRST_FAILURE_REASONS = frozenset({FIRST_FAILURE_REASON_MISSING, FIRST_FAILURE_REASON_EXTRACTION_FAILED})
_NAMED_ID_RE = re.compile(r'[A-Za-z0-9_]{1,128}')
NAMED_REFUSAL_MAX_METHODS = 5
NAMED_REFUSAL_MAX_COUNT = 9999


def _named_id(value: object) -> str:
    return value if isinstance(value, str) and _NAMED_ID_RE.fullmatch(value) else 'unknown'


class MissingFirstFailureReason(ValueError):
    """A failed first-pass method has no structured first-failure reason: not retryable, fail closed."""

    def __init__(self, target: str, reason: str, methods: list[tuple[str, int]]):
        if reason not in FIRST_FAILURE_REASONS:
            raise ValueError('unknown first-failure reason code')
        self.target = target
        self.reason = reason
        self.methods = methods
        super().__init__(self.named_line())

    def named_line(self) -> str:
        parts = []
        for method, assertions in self.methods[:NAMED_REFUSAL_MAX_METHODS]:
            _target, cls, name = (method.split('/') + ['', '', ''])[:3]
            count = min(max(assertions, 0), NAMED_REFUSAL_MAX_COUNT) if type(assertions) is int else 0
            parts.append(
                f'first_failure_reason={self.reason} target={_named_id(self.target)} '
                f'method={_named_id(cls)}.{_named_id(name)} failed_assertions={count}'
            )
        omitted = len(self.methods) - NAMED_REFUSAL_MAX_METHODS
        if omitted > 0:
            parts.append(f'omitted_methods={min(omitted, NAMED_REFUSAL_MAX_COUNT)}')
        return '; '.join(parts)


def _count_failed_assertions(log_lines: list[str], method: str) -> int:
    """Count the log's attributed ``error:`` lines for one ``Target/Class/method`` (the XCTAssert family)."""
    count = 0
    for line in log_lines:
        error_of = _ERROR_OF.search(line)
        if error_of and f"{error_of['target']}/{error_of['cls']}/{error_of['method']}" == method:
            count += 1
    return count


def _extract_first_pass_retry_plan(
    report: dict,
    log_path: Path,
    timing_doc: dict,
    target: str,
    assigned_methods: list[str],
) -> tuple[list[str], dict]:
    """Validate pass-1 failure cleanliness and return ``(failed_methods, case_timings)``.

    A failed method without a structured first-failure reason is not retryable: this raises
    ``MissingFirstFailureReason`` naming it (no retry plan exists for the target, so nothing is retried).
    """
    failed_methods = _extract_first_pass_failed_methods(report, target, assigned_methods)
    log_lines = log_path.read_text(encoding='utf-8', errors='replace').splitlines()
    validate_first_pass_log_clean_failure(log_lines, target, failed_methods)
    case_timings = parse_timing_payload(timing_doc, expected_target=target)
    missing = []
    for method in failed_methods:
        timing = case_timings.get(method)
        if timing is None or not timing.first_failure_message.strip():
            missing.append((method, _count_failed_assertions(log_lines, method)))
    if missing:
        extraction_failed = isinstance(timing_doc, dict) and 'extraction_error' in timing_doc
        raise MissingFirstFailureReason(
            target,
            FIRST_FAILURE_REASON_EXTRACTION_FAILED if extraction_failed else FIRST_FAILURE_REASON_MISSING,
            missing,
        )
    return failed_methods, case_timings


def collect(temp, index):
    # Never allow stray drill environment variables to activate outside rc-drill attempt 1.
    os.environ.pop(DRILL_ENV_KEY, None)
    os.environ.pop(DRILL_RUNNER_ENV_KEY, None)

    source = temp / 'gate-input'
    plan = load_plan(source / 'plan.json', mac=True, checkout_role='candidate')
    mode = plan['identity']['mode']
    is_rc_like = mode in RC_LIKE_MODES
    is_drill = mode == RC_DRILL_MODE
    current_attempt = os.environ['GITHUB_RUN_ATTEMPT']

    drill_retry_shard: int | None = None
    if is_drill:
        drill_retry_shard, drill_fail_shard = _find_drill_shards(plan)
        if current_attempt == '1' and index == drill_fail_shard:
            print(
                f'rc-drill attempt 1: intentionally failing shard {index} before test execution/evidence '
                'so `gh run rerun <run_id> --failed` exercises single-shard rerun on attempt 2 using attempt-1 build.',
                flush=True,
            )
            raise SystemExit(1)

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
    dumped_slow_wait_log = False
    collected_log_paths: list[Path] = []
    try:
        with prepared_node_fixture(temp, plan, index):
            for target, methods in target_methods(plan, index).items():
                # A preceding XCTest run can shut the simulator down. Preparation and
                # grants/install on fixture-owned devices remain in run_methods.
                subprocess.run(['xcrun', 'simctl', 'bootstatus', os.environ['SIMULATOR_ID'], '-b'], check=True)
                if os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('SIMULATOR_ID'):
                    disable_ci_screentime_agent(os.environ['SIMULATOR_ID'])
                result = raw / f'{target}.xcresult'
                log_path = raw / f'{target}.log'
                collected_log_paths.append(log_path)
                inject_drill_failure = (
                    is_drill
                    and current_attempt == '1'
                    and index == drill_retry_shard
                    and target == 'AvibeTests'
                )
                if inject_drill_failure:
                    os.environ[DRILL_RUNNER_ENV_KEY] = DRILL_ENV_VALUE
                try:
                    proc = transport.run_methods(
                        products, target, {'runfile': plan['specs'][target]}, methods, result, log_path, temp,
                    )
                finally:
                    os.environ.pop(DRILL_ENV_KEY, None)
                    os.environ.pop(DRILL_RUNNER_ENV_KEY, None)

                notes = surface_gate_notices(log_path, target)
                if not dumped_slow_wait_log and any(SLOW_WAIT_MARKER in note for note in notes):
                    dump_slow_wait_simulator_log(notes)
                    dumped_slow_wait_log = True
                report_path = exported / f'{target}.json'
                first_report = transport.read_result(result)
                transport.save(report_path, first_report)  # Raw xcresulttool tree, not a worker's boolean.
                entry: dict = {'exit': proc.returncode, 'report': transport.digest(report_path)}
                if is_rc_like and proc.returncode == 65:
                    log_copy = exported / f'{target}.log'
                    shutil.copyfile(log_path, log_copy)
                    entry['log'] = transport.digest(log_copy)
                    timing_path = exported / f'{target}-timing.json'
                    try:
                        timing_doc = extract_xcresult_case_timings(result, target)
                    except Exception as exc:
                        timing_doc = {
                            'schema_version': XCRESULT_TIMING_SCHEMA_VERSION,
                            'clock': XCRESULT_CLOCK_NAME,
                            'target': target,
                            'failed_cases': {},
                            'extraction_error': str(exc),
                        }
                    transport.save(timing_path, timing_doc)
                    entry['timing'] = transport.digest(timing_path)

                    # Immediately re-run each cleanly failed method at most once inside this shard.
                    # Passing methods are never re-run; crashes/driver errors/skips refuse retry and fail closed.
                    try:
                        failed_methods, _timings = _extract_first_pass_retry_plan(
                            first_report, log_copy, timing_doc, target, methods,
                        )
                    except ValueError:
                        failed_methods = []
                    if failed_methods:
                        retries: list[dict] = []
                        for r_idx, method in enumerate(failed_methods):
                            subprocess.run(
                                ['xcrun', 'simctl', 'bootstatus', os.environ['SIMULATOR_ID'], '-b'],
                                check=True,
                            )
                            if os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('SIMULATOR_ID'):
                                disable_ci_screentime_agent(os.environ['SIMULATOR_ID'])
                            r_result = raw / f'{target}-retry-{r_idx}.xcresult'
                            r_log_raw = raw / f'{target}-retry-{r_idx}.log'
                            collected_log_paths.append(r_log_raw)
                            os.environ.pop(DRILL_ENV_KEY, None)
                            os.environ.pop(DRILL_RUNNER_ENV_KEY, None)
                            r_proc = transport.run_methods(
                                products, target, {'runfile': plan['specs'][target]}, [method], r_result, r_log_raw, temp,
                            )
                            r_report_name = f'{target}-retry-{r_idx}.json'
                            r_log_name = f'{target}-retry-{r_idx}.log'
                            r_report_path = exported / r_report_name
                            r_log_copy = exported / r_log_name
                            transport.save(r_report_path, transport.read_result(r_result))
                            shutil.copyfile(r_log_raw, r_log_copy)
                            retries.append({
                                'method': method,
                                'exit': r_proc.returncode,
                                'report': transport.digest(r_report_path),
                                'log': transport.digest(r_log_copy),
                                'report_file': r_report_name,
                                'log_file': r_log_name,
                            })
                        entry['retries'] = retries
                executions[target] = entry
    finally:
        if os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('SIMULATOR_ID'):
            log_ci_screentime_summary(os.environ['SIMULATOR_ID'], collected_log_paths, raw_dir=raw)

    transport.save(exported / 'receipt.json', {**binding(plan, index), 'executions': executions})
    try:
        retry_records, _outcomes = verify_worker(plan, index, exported)
    except MissingFirstFailureReason as refusal:
        # Evidence is already written and uploaded by the workflow (`if: always()`); end red with a
        # named verdict instead of a traceback. Same fail-closed result as a red method: exit 1.
        print(
            f'::error title=iOS gate shard failed - no retry::Shard {index} attempt {current_attempt}: '
            f'{refusal.named_line()}',
            flush=True,
        )
        raise SystemExit(1) from None
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            had_retry = 'true' if retry_records else 'false'
            print(f'had_retry={had_retry}', file=stream)
            print(f'had_failure={had_retry}', file=stream)
    for rec in retry_records:
        reason = ' '.join(rec['first_pass']['first_failure_reason'].split())[:220]
        print(
            f'::warning title=iOS RC in-shard retry passed::Shard {index} attempt {current_attempt}: '
            f'{rec["method"]} failed first pass ({reason}) and passed on its single in-shard retry.',
            flush=True,
        )


def verify_worker(plan, index, folder, *, shard_attempt: str | None = None):
    receipt = read_json(folder / 'receipt.json')
    executions = receipt.pop('executions')
    effective_shard_attempt = os.environ['GITHUB_RUN_ATTEMPT'] if shard_attempt is None else str(shard_attempt)
    if receipt != binding(plan, index, shard_attempt=effective_shard_attempt):
        raise ValueError(f'Shard {index}: wrong run, attempt, shard, toolchain, products or plan')
    wanted = target_methods(plan, index)
    if set(executions) != set(wanted):
        raise ValueError(f'Shard {index}: missing or extra target evidence')
    is_rc_like = plan['identity']['mode'] in RC_LIKE_MODES
    expected_files = {'receipt.json', *(f'{t}.json' for t in wanted)}
    for target, execution in executions.items():
        if is_rc_like and execution.get('exit') == 65:
            expected_files.add(f'{target}.log')
            expected_files.add(f'{target}-timing.json')
            retries = execution.get('retries')
            if isinstance(retries, list):
                for r_idx in range(len(retries)):
                    expected_files.add(f'{target}-retry-{r_idx}.json')
                    expected_files.add(f'{target}-retry-{r_idx}.log')
    if {p.name for p in folder.iterdir()} != expected_files:
        raise ValueError(f'Shard {index}: missing or extra target evidence')

    retry_records: list[dict] = []
    outcomes: dict[str, str] = {}
    for target, methods in wanted.items():
        execution = executions[target]
        path = folder / f'{target}.json'
        code = execution.get('exit')
        if type(code) is not int:
            raise ValueError(f'{target}: first xcodebuild exit {code}')
        if execution.get('report') != transport.digest(path):
            raise ValueError(f'{target}: wrong result digest')
        report = read_json(path)
        if code == 0:
            if any(k in execution for k in ('log', 'timing', 'retries')):
                raise ValueError(f'{target}: unexpected log/timing/retries on exit 0')
            outcomes.update(native.verify(report, target, set(methods), assigned=set(methods)))
            _check_non_passing_nodes(report, target)
            continue
        if not (is_rc_like and code == 65):
            raise ValueError(f'{target}: first xcodebuild exit {code}')
        log_digest = execution.get('log')
        log_path = folder / f'{target}.log'
        if not isinstance(log_digest, str) or not SHA64.fullmatch(log_digest) or not log_path.is_file():
            raise ValueError(f'{target}: missing or invalid first-pass log evidence')
        if log_digest != transport.digest(log_path):
            raise ValueError(f'{target}: wrong log digest')
        timing_digest = execution.get('timing')
        timing_path = folder / f'{target}-timing.json'
        if not isinstance(timing_digest, str) or not SHA64.fullmatch(timing_digest) or not timing_path.is_file():
            raise ValueError(f'{target}: missing or invalid structured xcresult timing evidence')
        if timing_digest != transport.digest(timing_path):
            raise ValueError(f'{target}: wrong timing digest')
        timing_doc = read_json(timing_path)
        failed_methods, case_timings = _extract_first_pass_retry_plan(
            report, log_path, timing_doc, target, methods,
        )
        target_outcomes = native.verify(
            report, target, set(methods), assigned=set(methods), stalled=set(failed_methods),
        )
        _check_non_passing_nodes(report, target, allowed_failed_methods=set(failed_methods))

        retries = execution.get('retries')
        if not isinstance(retries, list) or len(retries) != len(failed_methods):
            raise ValueError(
                f'{target}: in-shard retry list count {len(retries) if isinstance(retries, list) else None} '
                f'does not match failed method count {len(failed_methods)}'
            )
        seen_digests: set[str] = {execution['report']}
        for r_idx, (method, r_entry) in enumerate(zip(failed_methods, retries)):
            if not isinstance(r_entry, dict):
                raise ValueError(f'{target}: malformed in-shard retry entry {r_idx}')
            expected_report_file = f'{target}-retry-{r_idx}.json'
            expected_log_file = f'{target}-retry-{r_idx}.log'
            if (
                r_entry.get('method') != method
                or r_entry.get('report_file') != expected_report_file
                or r_entry.get('log_file') != expected_log_file
            ):
                raise ValueError(f'{target}: in-shard retry entry {r_idx} does not match failed method {method}')
            r_code = r_entry.get('exit')
            if type(r_code) is not int or r_code != 0:
                raise ValueError(f'{target}: in-shard retry for {method} failed with xcodebuild exit {r_code}')
            r_report_path = folder / expected_report_file
            r_log_path = folder / expected_log_file
            r_report_digest = r_entry.get('report')
            r_log_digest = r_entry.get('log')
            if not isinstance(r_report_digest, str) or r_report_digest != transport.digest(r_report_path):
                raise ValueError(f'{target}: wrong in-shard retry report digest for {method}')
            if not isinstance(r_log_digest, str) or r_log_digest != transport.digest(r_log_path):
                raise ValueError(f'{target}: wrong in-shard retry log digest for {method}')
            if r_report_digest in seen_digests:
                raise ValueError(f'{target}: duplicate in-shard retry report digest for {method}')
            seen_digests.add(r_report_digest)
            r_report = read_json(r_report_path)
            r_outcomes = native.verify(r_report, target, {method}, isolated=True)
            _check_non_passing_nodes(r_report, target)
            if r_outcomes != {method: 'Passed'}:
                raise ValueError(f'{target}: in-shard retry for {method} did not pass cleanly: {r_outcomes!r}')
            r_log_lines = r_log_path.read_text(encoding='utf-8', errors='replace').splitlines()
            validate_retry_log_clean(r_log_lines, target)
            timing = case_timings[method]
            target_outcomes[method] = 'Passed'
            retry_records.append({
                'kind': 'in_shard_retry',
                'shard_index': index,
                'shard_attempt': effective_shard_attempt,
                'target': target,
                'method': method,
                'first_pass': {
                    'exit': 65,
                    'outcome': 'Failed',
                    'skipped_count': 0,
                    'report_sha256': execution['report'],
                    'log_sha256': log_digest,
                    'timing_sha256': timing_digest,
                    'first_failure_reason': timing.first_failure_message,
                    'timing_evidence': timing.to_dict(),
                },
                'retry': {
                    'exit': 0,
                    'outcome': 'Passed',
                    'skipped_count': 0,
                    'report_sha256': r_report_digest,
                    'log_sha256': r_log_digest,
                },
            })
        outcomes.update(target_outcomes)

    expected_shard_methods = set(plan['assignment']['shards'][index])
    if set(outcomes) != expected_shard_methods or any(state != 'Passed' for state in outcomes.values()):
        raise ValueError(f'Shard {index}: final outcomes do not cover exact assigned methods Passed')
    return retry_records, outcomes


def resolve_evidence(temp: Path) -> dict:
    """Trusted Linux resolver: map each shard to its latest server-verified actually-executed attempt."""
    if any(os.environ[k] != 'success' for k in ('BUILD_RESULT', 'SHARDS_RESULT')):
        raise ValueError('Producer and every shard must have succeeded before resolving evidence')
    plan = load_plan(temp / 'gate-input/plan.json', mac=False, checkout_role='trusted')
    ident = plan['identity']
    mode = ident['mode']
    if mode not in MODE_INPUT_ARTIFACT_PREFIXES:
        raise ValueError(f'resolve-evidence is not valid for mode {mode!r}')
    is_rc_like = mode in RC_LIKE_MODES
    input_prefix = MODE_INPUT_ARTIFACT_PREFIXES[mode]
    evidence_prefix = MODE_EVIDENCE_ARTIFACT_PREFIXES[mode]
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN') or ''
    if not token:
        raise ValueError('GH_TOKEN is required for server-side cross-attempt evidence resolution')

    from scripts.ci_release_backstop import GitHubApi
    api = GitHubApi(ident['repository'], token)
    run_id = int(ident['run'])
    current_attempt = int(os.environ['GITHUB_RUN_ATTEMPT'])
    build_attempt = int(ident['attempt'])
    resolved = candidate_proof.resolve_effective_job_attempts(
        api,
        run_id=run_id,
        current_attempt=current_attempt,
        workflow_sha=ident['workflow_sha'],
        expected_build_attempt=build_attempt,
        require_verdict_completed=False,
        allow_verdict_in_progress=True,
        verdict_job_name=MODE_VERDICT_JOBS[mode],
    )
    artifacts = candidate_proof._paged(api, f'actions/runs/{run_id}/artifacts', query={})

    input_art_name = f'{input_prefix}{build_attempt}'
    input_arts = [
        a for a in artifacts
        if a.get('name') == input_art_name and not a.get('expired', False)
    ]
    if len(input_arts) != 1 or str(input_arts[0].get('id')) != os.environ['PRODUCTS_ID']:
        raise ValueError(
            f'Server-side {input_art_name} artifact does not uniquely match PRODUCTS_ID={os.environ["PRODUCTS_ID"]}'
        )

    shards_prov: dict[str, dict] = {}
    outputs: list[str] = [f'build_attempt={build_attempt}']
    for index in range(len(plan['assignment']['shards'])):
        srv = resolved['shards'][index]
        p_att = srv['producing_attempt']
        ev_name = f'{evidence_prefix}{p_att}-{index}'
        ev_arts = [
            a for a in artifacts
            if a.get('name') == ev_name and not a.get('expired', False) and type(a.get('id')) is int
        ]
        if len(ev_arts) != 1:
            raise ValueError(
                f'Shard {index}: latest executed attempt {p_att} lacks unique non-expired {ev_name} '
                '(refusing to fall back to any earlier attempt)'
            )
        ev_id = ev_arts[0]['id']
        prior_enriched: list[dict] = []
        for prior in srv['prior_attempts']:
            prior_att = prior['attempt']
            prior_ev_name = f'{evidence_prefix}{prior_att}-{index}'
            prior_arts = [
                a for a in artifacts
                if a.get('name') == prior_ev_name and not a.get('expired', False) and type(a.get('id')) is int
            ]
            if len(prior_arts) > 1:
                raise ValueError(f'Shard {index}: ambiguous prior evidence artifact {prior_ev_name}')
            prior_ev_id = prior_arts[0]['id'] if len(prior_arts) == 1 else None
            failed_methods: list[dict[str, str]] = []
            evidence_available = False
            if prior_ev_id is not None and is_rc_like:
                raw_zip = api.get_bytes(f'actions/artifacts/{prior_ev_id}/zip')
                failed_methods = candidate_proof.extract_prior_failed_methods_from_zip(raw_zip, strict=True)
                evidence_available = True
            prior_enriched.append({
                'attempt': prior_att,
                'job_id': prior['job_id'],
                'status': prior['status'],
                'conclusion': prior['conclusion'],
                'evidence_artifact_id': prior_ev_id,
                'evidence_available': evidence_available,
                'failed_methods': failed_methods,
            })

        shards_prov[str(index)] = {
            'shard_index': index,
            'producing_attempt': p_att,
            'producing_job_id': srv['producing_job_id'],
            'cloned_from_attempt': srv['cloned_from_attempt'],
            'evidence_artifact_id': ev_id,
            'evidence_artifact_name': ev_name,
            'prior_attempts': prior_enriched,
        }
        outputs.append(f'shard_{index}_id={ev_id}')

    provenance = {
        'schema_version': PROOF_SCHEMA_VERSION,
        'repository': ident['repository'],
        'workflow_sha': ident['workflow_sha'],
        'source_sha': ident['source_sha'],
        'mode': ident['mode'],
        'run_id': ident['run'],
        'current_attempt': str(current_attempt),
        'build_attempt': str(build_attempt),
        'build_job_id': resolved['build_job_id'],
        'build_cloned_from_attempt': resolved['build_cloned_from_attempt'],
        'products_artifact_id': os.environ['PRODUCTS_ID'],
        'verdict_job_id': resolved['verdict_job_id'],
        'shards': shards_prov,
    }
    transport.save(temp / 'gate-provenance.json', provenance)
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            for line in outputs:
                print(line, file=stream)
    summary_bits = ', '.join(
        f's{i}=a{shards_prov[str(i)]["producing_attempt"]}(art={shards_prov[str(i)]["evidence_artifact_id"]})'
        for i in range(len(plan['assignment']['shards']))
    )
    print(
        f'Resolved server-verified shard evidence for run {run_id} attempt {current_attempt} '
        f'(build_attempt={build_attempt}): {summary_bits}',
        flush=True,
    )
    return provenance


def _build_rc_ledger_snapshot(
    *,
    ident: dict,
    temp: Path,
    current_attempt: int | None = None,
    retry_records: list[dict] | None = None,
    retried_methods: list[str] | None = None,
    unattributed_prior_failures: list[dict] | None = None,
    stall_retry_payload: dict | None = None,
) -> tuple[dict, dict]:
    """Build per-RC ledger entry + rolling ledger snapshot using read-only GitHub API when available."""
    run_id = int(ident['run'])
    effective_attempt = int(ident['attempt']) if current_attempt is None else int(current_attempt)
    records = list(retry_records or [])
    methods = list(retried_methods or [])
    unattributed = list(unattributed_prior_failures or [])
    if stall_retry_payload is not None and isinstance(stall_retry_payload.get('method'), str):
        m = stall_retry_payload['method']
        if m not in methods:
            methods.append(m)
        if not records:
            records.append(stall_retry_payload)
    methods = sorted(set(methods))
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN') or ''
    prior_candidates: list[dict] = []
    history_error: str | None = None
    if token:
        try:
            from scripts.ci_release_backstop import GitHubApi
            api = GitHubApi(ident['repository'], token)
            prior_candidates, history_error = rc_ledger.collect_distinct_candidates(
                api,
                exclude_run_id=run_id,
                exclude_run_attempt=effective_attempt,
                current_source_sha=ident['source_sha'],
            )
        except Exception as exc:
            history_error = f'could not read prior RC ledger history: {exc}'
    else:
        history_error = 'GH_TOKEN unavailable during verdict; prior RC history unreadable'

    now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    first_retried = methods[0] if methods else None
    stall_retries_rows = [
        {
            'run_id': run_id,
            'run_attempt': effective_attempt,
            'method': rec['method'],
            'kind': rec.get('kind', 'stall_retry'),
            'first_failure_reason': (
                rec['first_pass']['first_failure_reason']
                if rec.get('kind') == 'in_shard_retry' and isinstance(rec.get('first_pass'), dict)
                else rec.get('first_failure_reason', '')
            ),
            'stall_retry': rec,
        }
        for rec in records
        if isinstance(rec, dict) and isinstance(rec.get('method'), str)
    ]
    if methods:
        verdict_outcome = 'passed_on_stall_retry'
    elif unattributed:
        verdict_outcome = 'passed_on_shard_rerun_unattributed'
    else:
        verdict_outcome = 'clean_first_round'
    current_entry = {
        'source_sha': ident['source_sha'],
        'latest_run_id': run_id,
        'latest_run_attempt': effective_attempt,
        'workflow_sha': ident['workflow_sha'],
        'completed_at': now_utc,
        'proof_readable': True,
        'proof_error': None,
        'verdict_outcome': verdict_outcome,
        'retried_method': first_retried,
        'retried_methods': list(methods),
        'unattributed_prior_failures': unattributed,
        'stall_retry': stall_retry_payload if stall_retry_payload is not None else (records[0] if records else None),
        'stall_retries': stall_retries_rows,
        'observed_runs': [{
            'run_id': run_id,
            'run_attempt': effective_attempt,
            'conclusion': 'success',
            'created_at': now_utc,
        }],
    }
    ledger = rc_ledger.build_ledger(
        prior_candidates,
        repository=ident['repository'],
        history_error=history_error,
        current_candidate=current_entry,
    )
    recurrence = ledger['candidates'][-1]['recurrence']
    ledger_dir = temp / 'gate-ledger'
    ledger_dir.mkdir(exist_ok=True)
    transport.save(ledger_dir / rc_ledger.LEDGER_FILENAME, ledger)
    ledger_entry = {
        'distinct_candidate_sha': ident['source_sha'],
        'retried_method': first_retried,
        'retried_methods': ledger['candidates'][-1]['retried_methods'],
        'recurrence_status': recurrence['recurrence_status'],
        'flagged': recurrence['flagged'],
        'flagged_method': recurrence['flagged_method'],
        'flagged_methods': recurrence.get('flagged_methods', []),
        'escalate_to': recurrence['escalate_to'],
        'previous_candidate_sha': recurrence['previous_candidate_sha'],
        'previous_retried_method': recurrence['previous_retried_method'],
        'previous_retried_methods': recurrence.get('previous_retried_methods', []),
        'unknown_reason': recurrence['unknown_reason'],
        'ledger_artifact': f'{rc_ledger.LEDGER_ARTIFACT_PREFIX}{effective_attempt}',
        'retention_days': rc_ledger.LEDGER_RETENTION_DAYS,
        'read_command': rc_ledger.READ_COMMAND,
    }
    return ledger_entry, ledger


def _load_and_validate_provenance(temp: Path, plan: dict) -> dict:
    prov_path = temp / 'gate-provenance.json'
    if not prov_path.is_file():
        raise ValueError('Missing server-verified gate-provenance.json (run resolve-evidence first)')
    prov = read_json(prov_path)
    ident = plan['identity']
    current_attempt = os.environ['GITHUB_RUN_ATTEMPT']
    if (
        prov.get('schema_version') != PROOF_SCHEMA_VERSION
        or prov.get('repository') != ident['repository']
        or prov.get('workflow_sha') != ident['workflow_sha']
        or prov.get('source_sha') != ident['source_sha']
        or prov.get('mode') != ident['mode']
        or prov.get('run_id') != ident['run']
        or prov.get('current_attempt') != current_attempt
        or prov.get('build_attempt') != ident['attempt']
        or prov.get('products_artifact_id') != os.environ['PRODUCTS_ID']
        or type(prov.get('build_job_id')) is not int
        or prov['build_job_id'] < 1
    ):
        raise ValueError('gate-provenance.json identity or build binding mismatch')
    shards_map = prov.get('shards')
    shard_count = len(plan['assignment']['shards'])
    if not isinstance(shards_map, dict) or set(shards_map) != {str(i) for i in range(shard_count)}:
        raise ValueError('gate-provenance.json missing exact shard provenance entries')
    return prov


def verdict(temp):
    # These inputs must be the scheduler's needs.<job>.result, never worker artifacts.
    if any(os.environ[k] != 'success' for k in ('BUILD_RESULT', 'SHARDS_RESULT')):
        raise ValueError('Producer and every worker must have succeeded in this run')
    if (prepare_res := os.environ.get('PREPARE_RESULT')) is not None and prepare_res != 'success':
        raise ValueError(f'Prepare job did not succeed ({prepare_res})')

    plan = load_plan(temp / 'gate-input/plan.json', mac=False, checkout_role='trusted')
    ident = plan['identity']
    mode = ident['mode']
    is_rc = mode == 'rc'
    is_drill = mode == RC_DRILL_MODE
    is_rc_like = mode in RC_LIKE_MODES
    current_attempt = os.environ['GITHUB_RUN_ATTEMPT']

    root = temp / 'gate-evidence'
    shards = plan['assignment']['shards']
    if {p.name for p in root.iterdir()} != {str(i) for i in range(len(shards))}:
        raise ValueError('Missing, duplicate or extraneous shard evidence')

    if not is_rc_like:
        # optional-pr mode: zero in-shard retries, schema v1, server-verified cross-attempt provenance.
        prov = _load_and_validate_provenance(temp, plan)
        outcomes: dict[str, str] = {}
        for index in range(len(shards)):
            sp = prov['shards'][str(index)]
            p_att = sp['producing_attempt']
            shard_retries, shard_outcomes = verify_worker(
                plan, index, root / str(index), shard_attempt=str(p_att),
            )
            if shard_retries:
                raise ValueError(f'Shard {index}: retries are forbidden in mode {mode!r}')
            if outcomes.keys() & shard_outcomes.keys():
                raise ValueError(f'Shard {index}: duplicate method across shards')
            outcomes.update(shard_outcomes)
        expected_methods = set(sum(shards, []))
        if set(outcomes) != expected_methods or any(state != 'Passed' for state in outcomes.values()):
            raise ValueError('Final merged method outcomes do not show every assigned method Passed with zero skips')
        assigned_count = sum(map(len, shards))
        retired = list(plan['assignment']['retired'])
        proof = {
            'schema_version': OPTIONAL_PR_PROOF_SCHEMA_VERSION,
            'repository': ident['repository'],
            'workflow_path': ident['workflow_path'],
            'workflow_ref': ident['workflow_ref'],
            'workflow_sha': ident['workflow_sha'],
            'event': ident['event'],
            'run_id': ident['run'],
            'run_attempt': current_attempt,
            'build_attempt': str(prov['build_attempt']),
            'mode': mode,
            'source_sha': ident['source_sha'],
            'verdict_job': MODE_VERDICT_JOBS[mode],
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
            'skipped_count': 0,
            'retired': retired,
        }
        proof_dir = temp / 'gate-proof'
        proof_dir.mkdir(exist_ok=True)
        transport.save(proof_dir / 'candidate-proof.json', proof)
        print(
            f'{assigned_count} assigned XCTest methods passed across {len(shards)} shards '
            f'(mode={mode}, source_sha={ident["source_sha"]}, retired={len(retired)})'
        )
        return proof

    # RC and non-publishable rc-drill: schema v2 with cross-attempt provenance and in-shard 1x retry.
    prov = _load_and_validate_provenance(temp, plan)
    outcomes = {}
    retry_records: list[dict] = []
    unattributed_prior_failures: list[dict] = []
    shard_provenance: list[dict] = []
    for index in range(len(shards)):
        sp = prov['shards'][str(index)]
        p_att = sp['producing_attempt']
        shard_retries, shard_outcomes = verify_worker(
            plan, index, root / str(index), shard_attempt=str(p_att),
        )
        if outcomes.keys() & shard_outcomes.keys():
            raise ValueError(f'Shard {index}: duplicate method across shards')
        outcomes.update(shard_outcomes)
        retry_records.extend(shard_retries)

        prior_attempts = list(sp.get('prior_attempts', []))
        for prior in prior_attempts:
            prior_att = prior.get('attempt')
            prior_conclusion = prior.get('conclusion')
            added_prior_methods = 0
            for fm in prior.get('failed_methods', []):
                m = fm.get('method')
                reason = fm.get('first_failure_reason') or f'failed in shard {index} attempt {prior_att}'
                if isinstance(m, str) and m in shard_outcomes:
                    retry_records.append({
                        'kind': 'shard_rerun',
                        'shard_index': index,
                        'shard_attempt': str(p_att),
                        'first_failed_attempt': prior_att,
                        'recovered_attempt': p_att,
                        'target': m.split('/', 1)[0],
                        'method': m,
                        'first_failure_reason': reason,
                    })
                    added_prior_methods += 1
            if prior_conclusion not in {'success', 'skipped'} and added_prior_methods == 0:
                unattributed_prior_failures.append({
                    'kind': 'shard_rerun_unattributed',
                    'shard_index': index,
                    'first_failed_attempt': prior_att,
                    'recovered_attempt': p_att,
                    'job_id': prior.get('job_id'),
                    'conclusion': prior_conclusion or 'unknown',
                    'evidence_available': bool(prior.get('evidence_available', False)),
                    'reason': (
                        f'shard {index} attempt {prior_att} concluded {prior_conclusion or "unknown"} '
                        'without attributable Failed test-case evidence'
                    ),
                })

        shard_provenance.append({
            'shard_index': index,
            'producing_attempt': p_att,
            'producing_job_id': sp['producing_job_id'],
            'cloned_from_attempt': sp.get('cloned_from_attempt'),
            'evidence_artifact_id': sp['evidence_artifact_id'],
            'evidence_artifact_name': sp['evidence_artifact_name'],
            'methods': sorted(shard_outcomes),
            'outcomes': {m: shard_outcomes[m] for m in sorted(shard_outcomes)},
            'prior_attempts': prior_attempts,
        })

    expected_methods = set(sum(shards, []))
    if set(outcomes) != expected_methods or any(state != 'Passed' for state in outcomes.values()):
        raise ValueError('Final merged method outcomes do not show every assigned method Passed with zero skips')

    retried_methods = sorted({rec['method'] for rec in retry_records})
    distinct_shard_attempts = {sp['producing_attempt'] for sp in shard_provenance}
    had_prior_attempt_failures = any(
        p.get('conclusion') not in {'success', 'skipped'}
        for sp in shard_provenance
        for p in sp['prior_attempts']
    )
    mixed_attempt = (
        len(distinct_shard_attempts) > 1
        or had_prior_attempt_failures
        or str(prov['build_attempt']) != current_attempt
    )

    assigned_count = sum(map(len, shards))
    retired = list(plan['assignment']['retired'])
    proof: dict = {
        'schema_version': PROOF_SCHEMA_VERSION,
        'publishable_rc_proof': is_rc,
        'repository': ident['repository'],
        'workflow_path': ident['workflow_path'],
        'workflow_ref': ident['workflow_ref'],
        'workflow_sha': ident['workflow_sha'],
        'event': ident['event'],
        'run_id': ident['run'],
        'run_attempt': current_attempt,
        'build_attempt': str(prov['build_attempt']),
        'build_job_id': prov['build_job_id'],
        'mode': mode,
        'source_sha': ident['source_sha'],
        'verdict_job': MODE_VERDICT_JOBS[mode],
        'plan_sha': os.environ['PLAN_SHA'],
        'products_sha': plan['products'],
        'products_id': os.environ['PRODUCTS_ID'],
        'shard_count': len(shards),
        'shards': list(range(len(shards))),
        'shard_provenance': shard_provenance,
        'mixed_attempt': mixed_attempt,
        'had_prior_attempt_failures': had_prior_attempt_failures,
        'rc_candidate_count': plan['assignment']['rc_candidate_count'],
        'rc_set_sha256': plan['assignment']['rc_set_sha256'],
        'dormant_set_sha256': plan['assignment']['dormant_set_sha256'],
        'assigned_count': assigned_count,
        'passed_count': assigned_count,
        'skipped_count': 0,
        'retired': retired,
        'passed_on_retry': bool(retry_records) or bool(unattributed_prior_failures),
        'retried_methods': retried_methods,
        'retry_records': retry_records,
        'unattributed_prior_failures': unattributed_prior_failures,
    }

    if is_drill:
        # Explicit self-check: confirm the real RC consumer rejects this diagnostic drill proof.
        rejected_reason = ''
        try:
            candidate_proof._validate_proof_payload(
                proof,
                repository=ident['repository'],
                run_id=int(ident['run']),
                run_attempt=int(current_attempt),
                workflow_sha=ident['workflow_sha'],
                event=ident['event'],
                source_sha=ident['source_sha'],
                expected_rc_count=plan['assignment']['rc_candidate_count'],
                expected_rc_set_sha256=plan['assignment']['rc_set_sha256'],
            )
        except candidate_proof.IosCandidateProofError as exc:
            rejected_reason = str(exc)
        if not rejected_reason:
            raise ValueError('CRITICAL: RC consumer failed to reject non-publishable rc-drill proof!')
        proof['consumer_rejection_verified'] = True
        proof['consumer_rejection_reason'] = rejected_reason
        drill_dir = temp / 'gate-drill-proof'
        drill_dir.mkdir(exist_ok=True)
        transport.save(drill_dir / 'drill-proof.json', proof)
        per_shard = ', '.join(f's{sp["shard_index"]}=a{sp["producing_attempt"]}' for sp in shard_provenance)
        print(
            f'NON-PUBLISHABLE rc-drill completed ({assigned_count} methods passed; build=a{prov["build_attempt"]}; '
            f'{per_shard}; retried={len(retried_methods)}; consumer_rejected={rejected_reason})'
        )
        if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(summary, 'a', encoding='utf-8') as handle:
                handle.write('### NON-PUBLISHABLE iOS Gate Drill Verdict (`mode=rc-drill`)\n\n')
                handle.write(f'- **Publishable RC proof**: `false` (consumer rejected: `{rejected_reason}`)\n')
                handle.write(f'- **Build attempt**: `{prov["build_attempt"]}` (`products_id={os.environ["PRODUCTS_ID"]}`)\n')
                handle.write(f'- **Shard producing attempts**: `{per_shard}`\n')
                for rec in retry_records:
                    reason = (
                        rec['first_pass']['first_failure_reason']
                        if rec['kind'] == 'in_shard_retry'
                        else rec['first_failure_reason']
                    )
                    handle.write(
                        f'- **Retried method** (`{rec["kind"]}`): `{rec["method"]}` '
                        f'(shard `{rec["shard_index"]}`, attempt `{rec["shard_attempt"]}`) — `{reason}`\n'
                    )
        return proof

    # Real RC mode: update rolling ledger and write publishable candidate-proof.json.
    ledger_entry, ledger_doc = _build_rc_ledger_snapshot(
        ident=ident,
        current_attempt=int(current_attempt),
        retry_records=retry_records,
        retried_methods=retried_methods,
        unattributed_prior_failures=unattributed_prior_failures,
        temp=temp,
    )
    proof['stall_ledger_entry'] = ledger_entry
    proof_dir = temp / 'gate-proof'
    proof_dir.mkdir(exist_ok=True)
    transport.save(proof_dir / 'candidate-proof.json', proof)

    per_shard = ', '.join(f's{sp["shard_index"]}=a{sp["producing_attempt"]}' for sp in shard_provenance)
    if retry_records or unattributed_prior_failures:
        detail_parts = [
            f'{rec["method"]} ({rec["kind"]}, shard {rec["shard_index"]} a{rec["shard_attempt"]}: '
            f'{rec["first_pass"]["first_failure_reason"] if rec["kind"] == "in_shard_retry" else rec["first_failure_reason"]})'
            for rec in retry_records
        ]
        for u in unattributed_prior_failures:
            detail_parts.append(u['reason'])
        details = '; '.join(detail_parts)
        print(
            f'{assigned_count} assigned XCTest methods passed across {len(shards)} shards '
            f'({len(retried_methods)} named retried, {len(unattributed_prior_failures)} unattributed rerun: {details}; '
            f'build=a{prov["build_attempt"]}; {per_shard}; '
            f'mode={mode}, source_sha={ident["source_sha"]}, retired={len(retired)})'
        )
        print(f'::warning title=iOS RC passed with retry::{details}')
        if ledger_entry['flagged']:
            flagged_names = ', '.join(ledger_entry.get('flagged_methods') or [ledger_entry['flagged_method']])
            print(
                f'::warning title=Consecutive RC retry recurrence::FLAGGED [{flagged_names}] '
                f'needed retry in 2 consecutive RC candidates '
                f'({ledger_entry["previous_candidate_sha"][:12]} -> {ident["source_sha"][:12]}); '
                f'escalate to iOS lead {ledger_entry["escalate_to"]} '
                '(fix or explicitly bound with verification before 3rd candidate)'
            )
        elif str(ledger_entry['recurrence_status']).startswith('unknown_'):
            print(
                f'Ledger recurrence status: {ledger_entry["recurrence_status"]} '
                f'({ledger_entry["unknown_reason"]}; never treated as no recurrence)'
            )
    else:
        mixed_note = f' (mixed-attempt: build=a{prov["build_attempt"]}, {per_shard})' if mixed_attempt else ''
        print(
            f'{assigned_count} assigned XCTest methods passed across {len(shards)} shards{mixed_note} '
            f'(mode={mode}, source_sha={ident["source_sha"]}, retired={len(retired)})'
        )
        if ledger_entry['flagged']:
            flagged_names = ', '.join(ledger_entry.get('flagged_methods') or [ledger_entry['flagged_method']])
            print(
                f'::warning title=Consecutive RC retry recurrence::FLAGGED [{flagged_names}] '
                f'needed retry in 2 consecutive RC candidates '
                f'({ledger_entry["previous_candidate_sha"][:12]} -> {ident["source_sha"][:12]}); '
                f'escalate to iOS lead {ledger_entry["escalate_to"]} '
                '(fix or explicitly bound with verification before 3rd candidate)'
            )
        elif str(ledger_entry['recurrence_status']).startswith('unknown_'):
            print(
                f'Ledger recurrence status: {ledger_entry["recurrence_status"]} '
                f'({ledger_entry["unknown_reason"]}; never treated as no recurrence)'
            )
    if retired:
        print(f'Retired methods explicitly excluded (not counted as passed): {", ".join(retired)}')
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as handle:
            if retry_records or mixed_attempt:
                heading = (
                    '### iOS RC Gate Verdict: Passed with In-Shard/Cross-Attempt Retry'
                    if retry_records
                    else '### iOS RC Gate Verdict: Passed (Mixed-Attempt Shard Rerun)'
                )
                handle.write(f'{heading}\n\n')
                handle.write(f'- **Build attempt**: `{prov["build_attempt"]}` (`products_id={os.environ["PRODUCTS_ID"]}`)\n')
                handle.write(f'- **Shard producing attempts**: `{per_shard}`\n')
                for rec in retry_records:
                    reason = (
                        rec['first_pass']['first_failure_reason']
                        if rec['kind'] == 'in_shard_retry'
                        else rec['first_failure_reason']
                    )
                    handle.write(
                        f'- **Retried method** (`{rec["kind"]}`): `{rec["method"]}` '
                        f'(shard `{rec["shard_index"]}`, attempt `{rec["shard_attempt"]}`) — `{reason}`\n'
                    )
                handle.write('\n')
            if ledger_doc is not None:
                handle.write(rc_ledger.format_markdown(ledger_doc))
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('prepare')
    commands.add_parser('shard-node').add_argument('shard', type=int)
    commands.add_parser('collect').add_argument('shard', type=int)
    commands.add_parser('resolve-evidence')
    commands.add_parser('verdict')
    args = parser.parse_args()
    temp = Path(os.environ['RUNNER_TEMP'])
    if args.command == 'collect':
        collect(temp, args.shard)
    elif args.command == 'shard-node':
        shard_node_mode(temp, args.shard)
    elif args.command == 'prepare':
        prepare(temp)
    elif args.command == 'resolve-evidence':
        resolve_evidence(temp)
    else:
        verdict(temp)


if __name__ == '__main__':
    main()
