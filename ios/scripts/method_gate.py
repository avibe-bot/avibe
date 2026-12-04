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
import subprocess
import tarfile
import time

from ios.scripts import pr_xctest_shards as transport
from ios.scripts.method_gate_plan import MODE_EVENTS, Policy, SHARDS, TARGETS
from ios.scripts.xctest_stall_retry import (
    XCRESULT_CLOCK_NAME,
    XCRESULT_TIMING_SCHEMA_VERSION,
    extract_xcresult_case_timings,
    parse_timing_payload,
    rc_stalled_failures,
)
from scripts import ci_native_pr_tests as native
from scripts import ios_rc_stall_ledger as rc_ledger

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


def _check_non_passing_nodes(report: dict, target: str, *, allowed_failed_method: str | None = None) -> None:
    """Walk the entire xcresult tree; reject skips/flaky/expected failures and unexpected failures."""
    allowed_bundle_and_id: tuple[str, str] | None = None
    if allowed_failed_method is not None:
        t_name, cls_name, meth_name = allowed_failed_method.split('/')
        allowed_bundle_and_id = (t_name, f'{cls_name}/{meth_name}')
    seen_allowed_failed = False

    def visit(node: dict, bundle: str | None = None) -> None:
        nonlocal seen_allowed_failed
        kind = node.get('nodeType')
        if kind in ('Unit test bundle', 'UI test bundle'):
            bundle = node.get('name')
        result = node.get('result')
        if result in {'Skipped', 'Expected Failure', 'Flaky'}:
            raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({result})')
        if result == 'Failed':
            if allowed_bundle_and_id is None:
                raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({result})')
            if kind == 'Test Case':
                ident = str(node.get('nodeIdentifier', '')).removesuffix('()')
                if (bundle, ident) != allowed_bundle_and_id:
                    raise ValueError(f'{target}: unexpected failed XCTest case: {bundle}/{ident}')
                seen_allowed_failed = True
            elif kind in ('Repetition',):
                raise ValueError(f'{target}: non-passing XCTest node: {node.get("name")} ({result})')
        for child in node.get('children', []):
            visit(child, bundle)

    for top in report['testNodes']:
        visit(top)
    if allowed_bundle_and_id is not None and not seen_allowed_failed:
        raise ValueError(f'{target}: stalled failure {allowed_failed_method} missing Failed node in xcresult')


GATE_NOTICE = '[gate-notice] '
GATE_NOTICE_LIMIT = 5
GATE_NOTICE_CHARS = 4000


def surface_gate_notices(log_path: Path, target: str) -> list[str]:
    """Print a test's `[gate-notice] ` lines from the saved xcodebuild log as notices.

    A passing shard uploads neither its log nor its result bundle, and the
    log's replay to the console stops after 2 s (`run_logged`), so a note a
    test prints on a pass is otherwise lost. The text after the marker is
    taken even when other output ran into the start of the line; at most
    `GATE_NOTICE_LIMIT` per target, each cut to `GATE_NOTICE_CHARS`. Purely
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
                notes.append(line[at + len(GATE_NOTICE):].rstrip('\r\n')[:GATE_NOTICE_CHARS])
                if len(notes) == GATE_NOTICE_LIMIT:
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
    is_rc = plan['identity']['mode'] == 'rc'
    executions = {}
    dumped_slow_wait_log = False
    with prepared_node_fixture(temp, plan, index):
        for target, methods in target_methods(plan, index).items():
            # A preceding XCTest run can shut the simulator down. Preparation and
            # grants/install on fixture-owned devices remain in run_methods.
            subprocess.run(['xcrun', 'simctl', 'bootstatus', os.environ['SIMULATOR_ID'], '-b'], check=True)
            result = raw / f'{target}.xcresult'
            log_path = raw / f'{target}.log'
            proc = transport.run_methods(products, target, {'runfile': plan['specs'][target]}, methods,
                                         result, log_path, temp)
            notes = surface_gate_notices(log_path, target)
            if not dumped_slow_wait_log and any(SLOW_WAIT_MARKER in note for note in notes):
                dump_slow_wait_simulator_log(notes)
                dumped_slow_wait_log = True
            report = exported / f'{target}.json'
            transport.save(report, transport.read_result(result))  # Raw xcresulttool tree, not a worker's boolean.
            entry: dict = {'exit': proc.returncode, 'report': transport.digest(report)}
            if is_rc and proc.returncode == 65:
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
            executions[target] = entry
    transport.save(exported / 'receipt.json', {**binding(plan, index), 'executions': executions})
    # Zero retries inside gate-shard. In RC mode a single individually stall-qualified
    # failure may hand its raw exit-65 receipt, xcresult, and log to the trusted Linux
    # adjudicator, which enforces the run-wide 1-method cap across all 4 shards.
    stalled, _outcomes = verify_worker(plan, index, exported, allow_rc_stall=is_rc)
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            print(f'had_failure={"true" if stalled else "false"}', file=stream)
    if stalled:
        cand = stalled[0]
        print(
            f'::warning title=iOS RC first-round stall failure::Shard {index}: '
            f'{cand["method"]} failed on first round ({"; ".join(cand["first_round"]["stalls"])}); '
            'awaiting trusted 4-shard adjudication before any isolated retry.',
            flush=True,
        )


def verify_worker(plan, index, folder, *, allow_rc_stall: bool = False):
    receipt = read_json(folder / 'receipt.json')
    executions = receipt.pop('executions')
    if receipt != binding(plan, index):
        raise ValueError(f'Shard {index}: wrong run, attempt, shard, toolchain, products or plan')
    wanted = target_methods(plan, index)
    if set(executions) != set(wanted):
        raise ValueError(f'Shard {index}: missing or extra target evidence')
    is_rc = plan['identity']['mode'] == 'rc'
    expected_files = {'receipt.json', *(f'{t}.json' for t in wanted)}
    for target, execution in executions.items():
        if is_rc and allow_rc_stall and execution.get('exit') == 65:
            expected_files.add(f'{target}.log')
            expected_files.add(f'{target}-timing.json')
    if {p.name for p in folder.iterdir()} != expected_files:
        raise ValueError(f'Shard {index}: missing or extra target evidence')

    stalled_candidates: list[dict] = []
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
            if 'log' in execution or 'timing' in execution:
                raise ValueError(f'{target}: unexpected log/timing digest on exit 0')
            outcomes.update(native.verify(report, target, set(methods), assigned=set(methods)))
            _check_non_passing_nodes(report, target)
            continue
        if not (is_rc and allow_rc_stall and code == 65):
            raise ValueError(f'{target}: first xcodebuild exit {code}')
        log_digest = execution.get('log')
        log_path = folder / f'{target}.log'
        if not isinstance(log_digest, str) or not SHA64.fullmatch(log_digest) or not log_path.is_file():
            raise ValueError(f'{target}: missing or invalid first-round log evidence for stall check')
        if log_digest != transport.digest(log_path):
            raise ValueError(f'{target}: wrong log digest')
        timing_digest = execution.get('timing')
        timing_path = folder / f'{target}-timing.json'
        if not isinstance(timing_digest, str) or not SHA64.fullmatch(timing_digest) or not timing_path.is_file():
            raise ValueError(f'{target}: missing or invalid structured xcresult timing evidence for stall check')
        if timing_digest != transport.digest(timing_path):
            raise ValueError(f'{target}: wrong timing digest')
        timing_doc = read_json(timing_path)
        case_timings = parse_timing_payload(timing_doc, expected_target=target)
        log_lines = log_path.read_text(encoding='utf-8', errors='replace').splitlines()
        failed_cases, reason = rc_stalled_failures(log_lines, case_timings=case_timings)
        if reason or len(failed_cases) != 1:
            raise ValueError(f'{target}: not eligible for RC stall-retry: {reason or "multiple failures"}')
        case = failed_cases[0]
        if case.event_timing is None:
            raise ValueError(
                f'{target}: missing structured xcresult start/failure event timestamps for {case.full_id}'
            )
        if not case.launch_evidence or any(
            le.process not in {'GPU', 'WebContent'}
            or not le.launch_start
            or not le.launch_end
            or not le.host
            for le in case.launch_evidence
        ):
            raise ValueError(
                f'{target}: RC stall-retry requires non-empty qualified GPU/WebContent structured launch evidence'
            )
        method = case.full_id
        if method not in set(methods):
            raise ValueError(f'{target}: stalled failure {method} not assigned to shard {index}')
        target_outcomes = native.verify(
            report, target, set(methods), assigned=set(methods), stalled={method},
        )
        _check_non_passing_nodes(report, target, allowed_failed_method=method)
        outcomes.update(target_outcomes)
        stalled_candidates.append({
            'shard_index': index,
            'target': target,
            'method': method,
            'display_name': case.name,
            'needs_node_fixture': transport.needs_node_fixture([method]),
            'first_round': {
                'exit': 65,
                'outcome': 'Failed',
                'skipped_count': 0,
                'report_sha256': execution['report'],
                'log_sha256': log_digest,
                'timing_sha256': timing_digest,
                'timing_evidence': case.event_timing.to_dict(),
                'first_error': case.first_error or '',
                'stalls': list(case.stalls),
                'evidence_lines': list(case.evidence),
                'launch_durations_s': [le.to_dict() for le in case.launch_evidence],
            },
        })
    if len(stalled_candidates) > 1:
        names = ', '.join(c['method'] for c in stalled_candidates)
        raise ValueError(f'Shard {index}: more than one stalled target failure ({names}); RC allows at most 1')
    return stalled_candidates, outcomes


def adjudicate_first_round(plan: dict, evidence_root: Path) -> tuple[dict | None, dict[str, str]]:
    """Independently verify all 4 shards and enforce the run-wide 1-method RC stall-retry cap."""
    shards = plan['assignment']['shards']
    if {p.name for p in evidence_root.iterdir()} != {str(i) for i in range(len(shards))}:
        raise ValueError('Missing, duplicate or extraneous shard evidence')
    is_rc = plan['identity']['mode'] == 'rc'
    all_stalled: list[dict] = []
    all_outcomes: dict[str, str] = {}
    for index in range(len(shards)):
        stalled, shard_outcomes = verify_worker(plan, index, evidence_root / str(index), allow_rc_stall=is_rc)
        if all_outcomes.keys() & shard_outcomes.keys():
            raise ValueError(f'Shard {index}: duplicate method across shards')
        all_outcomes.update(shard_outcomes)
        all_stalled.extend(stalled)
    expected_methods = set(sum(shards, []))
    if set(all_outcomes) != expected_methods:
        raise ValueError('First-round shard outcomes do not cover exact assigned RC method set')
    if len(all_stalled) > 1:
        names = ', '.join(f"shard {c['shard_index']}:{c['method']}" for c in all_stalled)
        raise ValueError(
            f'RC stall-retry allows at most 1 failed method across all {len(shards)} shards, '
            f'found {len(all_stalled)} ({names}); zero retries authorized'
        )
    return (all_stalled[0] if all_stalled else None), all_outcomes


def _retry_node_mode(plan: dict, needs_node: bool) -> str:
    if not needs_node:
        return 'none'
    nf = plan.get('node_fixture')
    if nf is not None and nf.get('archive') is not None:
        return 'artifact'
    return 'setup'


def adjudicate(temp: Path) -> dict | None:
    """Trusted Linux adjudicator: inspect all 4 shards before authorizing at most one isolated retry."""
    if any(os.environ[k] != 'success' for k in ('BUILD_RESULT', 'SHARDS_RESULT')):
        raise ValueError('Producer and every first-round shard must complete before adjudication')
    plan = load_plan(temp / 'gate-input/plan.json', mac=False, checkout_role='trusted')
    if plan['identity']['mode'] != 'rc':
        raise ValueError('Isolated stall-retry adjudication is RC-only')
    candidate, _outcomes = adjudicate_first_round(plan, temp / 'gate-evidence')
    if candidate is None:
        if output := os.environ.get('GITHUB_OUTPUT'):
            with open(output, 'a', encoding='utf-8') as stream:
                print('retry_needed=false', file=stream)
        print('All 4 RC shards passed cleanly on first round; zero isolated retries needed.', flush=True)
        return None

    retry_plan = {
        'version': 1,
        'identity': plan['identity'],
        'plan_sha': os.environ['PLAN_SHA'],
        'products': plan['products'],
        'products_id': os.environ['PRODUCTS_ID'],
        'shard_index': candidate['shard_index'],
        'target': candidate['target'],
        'method': candidate['method'],
        'display_name': candidate['display_name'],
        'needs_node_fixture': candidate['needs_node_fixture'],
        'first_round': candidate['first_round'],
    }
    plan_dir = temp / 'gate-retry-plan'
    plan_dir.mkdir(exist_ok=True)
    plan_file = plan_dir / 'stall-retry-plan.json'
    transport.save(plan_file, retry_plan)
    retry_plan_sha = transport.digest(plan_file)
    node_mode = _retry_node_mode(plan, candidate['needs_node_fixture'])
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            print('retry_needed=true', file=stream)
            print(f'retry_plan={retry_plan_sha}', file=stream)
            print(f'retry_shard={candidate["shard_index"]}', file=stream)
            print(f'retry_method={candidate["method"]}', file=stream)
            print(f'retry_node_mode={node_mode}', file=stream)
    stalls_text = '; '.join(candidate['first_round']['stalls'])
    print(
        f'::warning title=iOS RC stall-retry authorized::{candidate["method"]} '
        f'(shard {candidate["shard_index"]}) failed first round with proven host stall '
        f'({stalls_text}); authorizing exactly 1 isolated retry in this attempt.',
        flush=True,
    )
    print(f'Matched stall evidence lines for {candidate["method"]}:', flush=True)
    for line in candidate['first_round']['evidence_lines']:
        print(f'  {line}', flush=True)
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as handle:
            handle.write('### iOS RC Isolated Stall-Retry Authorized (1 method)\n\n')
            handle.write(f'- Method: `{candidate["method"]}` (shard `{candidate["shard_index"]}`)\n')
            handle.write(f'- Stall evidence: {stalls_text}\n')
            for line in candidate['first_round']['evidence_lines']:
                handle.write(f'  - `{line}`\n')
    return retry_plan


def _retry_binding(plan: dict, retry_plan: dict, retry_plan_sha: str) -> dict:
    artifact_id = os.environ['PRODUCTS_ID']
    if not POS_INT.fullmatch(artifact_id):
        raise ValueError('Missing product artifact identity')
    result = {
        'shard_index': retry_plan['shard_index'],
        'identity': plan['identity'],
        'toolchain': plan['toolchain'],
        'plan': os.environ['PLAN_SHA'],
        'retry_plan_sha': retry_plan_sha,
        'products': plan['products'],
        'products_id': artifact_id,
        'target': retry_plan['target'],
        'method': retry_plan['method'],
    }
    nf = plan.get('node_fixture')
    if retry_plan.get('needs_node_fixture') and nf is not None and nf.get('archive') is not None:
        fixture_id = os.environ.get('NODE_FIXTURE_ID', '')
        if not POS_INT.fullmatch(fixture_id):
            raise ValueError('Isolated stall-retry: missing Node fixture artifact identity')
        result['node_fixture'] = nf['archive']
        result['node_fixture_id'] = fixture_id
    return result


def load_retry_plan(plan: dict, file: Path, expected_sha: str) -> dict:
    if not SHA64.fullmatch(expected_sha):
        raise ValueError('Invalid RETRY_PLAN_SHA')
    if not file.is_file() or transport.digest(file) != expected_sha:
        raise ValueError('Stall-retry plan digest mismatch')
    retry_plan = read_json(file)
    if (
        retry_plan.get('version') != 1
        or retry_plan.get('identity') != plan['identity']
        or retry_plan.get('plan_sha') != os.environ['PLAN_SHA']
        or retry_plan.get('products') != plan['products']
        or retry_plan.get('products_id') != os.environ['PRODUCTS_ID']
    ):
        raise ValueError('Stall-retry plan does not match this exact run/attempt/plan/products')
    shard_index = retry_plan.get('shard_index')
    target = retry_plan.get('target')
    method = retry_plan.get('method')
    if (
        type(shard_index) is not int
        or not isinstance(target, str)
        or not isinstance(method, str)
        or method not in target_methods(plan, shard_index).get(target, [])
    ):
        raise ValueError('Stall-retry plan names a method outside the assigned shard')
    return retry_plan


def verify_retry_evidence(plan: dict, retry_plan: dict, folder: Path, *, retry_plan_sha: str) -> dict:
    if not folder.is_dir():
        raise ValueError('Missing isolated stall-retry evidence directory')
    if {p.name for p in folder.iterdir()} != {'retry-receipt.json', 'retry.json', 'retry.log'}:
        raise ValueError('Missing or extra isolated stall-retry evidence files')
    receipt = read_json(folder / 'retry-receipt.json')
    code = receipt.pop('exit', None)
    report_digest = receipt.pop('report', None)
    log_digest = receipt.pop('log', None)
    if receipt != _retry_binding(plan, retry_plan, retry_plan_sha):
        raise ValueError('Isolated stall-retry receipt binding mismatch')
    if type(code) is not int or code != 0:
        raise ValueError(f'Isolated stall-retry failed with xcodebuild exit {code}')
    report_path = folder / 'retry.json'
    log_path = folder / 'retry.log'
    if report_digest != transport.digest(report_path):
        raise ValueError('Isolated stall-retry xcresult digest mismatch')
    if log_digest != transport.digest(log_path):
        raise ValueError('Isolated stall-retry log digest mismatch')
    target = retry_plan['target']
    method = retry_plan['method']
    report = read_json(report_path)
    outcomes = native.verify(report, target, {method}, isolated=True)
    _check_non_passing_nodes(report, target)
    if outcomes != {method: 'Passed'}:
        raise ValueError(f'Isolated stall-retry did not produce Passed for {method}: {outcomes!r}')
    return {
        'method': method,
        'exit': 0,
        'outcome': 'Passed',
        'skipped_count': 0,
        'report_sha256': report_digest,
        'log_sha256': log_digest,
        'retry_plan_sha256': retry_plan_sha,
    }


def retry(temp: Path) -> dict:
    """Execute the single authorized isolated stall-retry on Mac within the exact same attempt."""
    source = temp / 'gate-input'
    plan = load_plan(source / 'plan.json', mac=True, checkout_role='candidate')
    if plan['identity']['mode'] != 'rc':
        raise ValueError('Isolated stall-retry is RC-only')
    retry_plan_sha = os.environ['RETRY_PLAN_SHA']
    retry_plan = load_retry_plan(plan, temp / 'gate-retry-plan/stall-retry-plan.json', retry_plan_sha)
    archive = source / 'products.tgz'
    if transport.digest(archive) != plan['products']:
        raise ValueError('Wrong test products')
    products = temp / 'products'
    products.mkdir()
    with tarfile.open(archive, 'r:gz') as packed:
        packed.extractall(products, filter='data')

    exported = temp / 'gate-retry-evidence'
    exported.mkdir(parents=True, exist_ok=True)
    raw = temp / 'gate-retry-xcresults'
    raw.mkdir(parents=True, exist_ok=True)
    target = retry_plan['target']
    method = retry_plan['method']
    shard_index = retry_plan['shard_index']

    node_ctx = (
        prepared_node_fixture(temp, plan, shard_index)
        if retry_plan.get('needs_node_fixture')
        else _noop_context()
    )
    with node_ctx:
        subprocess.run(['xcrun', 'simctl', 'bootstatus', os.environ['SIMULATOR_ID'], '-b'], check=True)
        result = raw / 'retry.xcresult'
        log_path = raw / 'retry.log'
        proc = transport.run_methods(
            products, target, {'runfile': plan['specs'][target]}, [method], result, log_path, temp,
        )
        report_path = exported / 'retry.json'
        transport.save(report_path, transport.read_result(result))
        log_copy = exported / 'retry.log'
        shutil.copyfile(log_path, log_copy)
    transport.save(
        exported / 'retry-receipt.json',
        {
            **_retry_binding(plan, retry_plan, retry_plan_sha),
            'exit': proc.returncode,
            'report': transport.digest(report_path),
            'log': transport.digest(log_copy),
        },
    )
    return verify_retry_evidence(plan, retry_plan, exported, retry_plan_sha=retry_plan_sha)


@contextmanager
def _noop_context():
    yield


def _build_rc_ledger_snapshot(
    *,
    ident: dict,
    stall_retry_payload: dict | None,
    temp: Path,
) -> tuple[dict, dict]:
    """Build per-RC ledger entry + rolling ledger snapshot using read-only GitHub API when available."""
    retried_method = stall_retry_payload['method'] if stall_retry_payload else None
    run_id = int(ident['run'])
    run_attempt = int(ident['attempt'])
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
                exclude_run_attempt=run_attempt,
                current_source_sha=ident['source_sha'],
            )
        except Exception as exc:
            history_error = f'could not read prior RC ledger history: {exc}'
    else:
        history_error = 'GH_TOKEN unavailable during verdict; prior RC history unreadable'

    now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    current_entry = {
        'source_sha': ident['source_sha'],
        'latest_run_id': run_id,
        'latest_run_attempt': run_attempt,
        'workflow_sha': ident['workflow_sha'],
        'completed_at': now_utc,
        'proof_readable': True,
        'proof_error': None,
        'verdict_outcome': 'passed_on_stall_retry' if retried_method else 'clean_first_round',
        'retried_method': retried_method,
        'retried_methods': [retried_method] if retried_method else [],
        'stall_retry': stall_retry_payload,
        'stall_retries': [{
            'run_id': run_id,
            'run_attempt': run_attempt,
            'method': retried_method,
            'stall_retry': stall_retry_payload,
        }] if retried_method and stall_retry_payload else [],
        'observed_runs': [{
            'run_id': run_id,
            'run_attempt': run_attempt,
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
    # Use the merged candidate's recurrence evaluation so an earlier passing run
    # or attempt of this same SHA that retried a method is preserved cleanly.
    recurrence = ledger['candidates'][-1]['recurrence']
    ledger_dir = temp / 'gate-ledger'
    ledger_dir.mkdir(exist_ok=True)
    transport.save(ledger_dir / rc_ledger.LEDGER_FILENAME, ledger)
    ledger_entry = {
        'distinct_candidate_sha': ident['source_sha'],
        'retried_method': retried_method,
        'retried_methods': ledger['candidates'][-1]['retried_methods'],
        'recurrence_status': recurrence['recurrence_status'],
        'flagged': recurrence['flagged'],
        'flagged_method': recurrence['flagged_method'],
        'escalate_to': recurrence['escalate_to'],
        'previous_candidate_sha': recurrence['previous_candidate_sha'],
        'previous_retried_method': recurrence['previous_retried_method'],
        'unknown_reason': recurrence['unknown_reason'],
        'ledger_artifact': f'{rc_ledger.LEDGER_ARTIFACT_PREFIX}{ident["attempt"]}',
        'retention_days': rc_ledger.LEDGER_RETENTION_DAYS,
        'read_command': rc_ledger.READ_COMMAND,
    }
    return ledger_entry, ledger


def verdict(temp):
    # These inputs must be the scheduler's needs.<job>.result, never worker artifacts.
    if any(os.environ[k] != 'success' for k in ('BUILD_RESULT', 'SHARDS_RESULT')):
        raise ValueError('Producer and every worker must have succeeded in this run')
    plan = load_plan(temp / 'gate-input/plan.json', mac=False, checkout_role='trusted')
    ident = plan['identity']
    is_rc = ident['mode'] == 'rc'
    adjudicate_result = os.environ.get('ADJUDICATE_RESULT')
    retry_needed_env = os.environ.get('RETRY_NEEDED')
    retry_result = os.environ.get('RETRY_RESULT')
    if adjudicate_result is not None and adjudicate_result != 'success':
        raise ValueError(f'Adjudicator job did not succeed ({adjudicate_result})')
    if retry_needed_env not in (None, 'false', 'true'):
        raise ValueError(f'Invalid RETRY_NEEDED value: {retry_needed_env!r}')
    if retry_needed_env == 'true' and not is_rc:
        raise ValueError('Isolated stall-retry is authorized only for RC mode')

    root = temp / 'gate-evidence'
    shards = plan['assignment']['shards']
    if is_rc and retry_needed_env == 'true':
        if retry_result != 'success':
            raise ValueError(f'Authorized isolated stall-retry did not succeed ({retry_result})')
        candidate, outcomes = adjudicate_first_round(plan, root)
        if candidate is None:
            raise ValueError('RETRY_NEEDED=true but no first-round stall failure exists in shard evidence')
        retry_plan_sha = os.environ['RETRY_PLAN_SHA']
        retry_plan = load_retry_plan(plan, temp / 'gate-retry-plan/stall-retry-plan.json', retry_plan_sha)
        if (
            retry_plan['shard_index'] != candidate['shard_index']
            or retry_plan['target'] != candidate['target']
            or retry_plan['method'] != candidate['method']
            or retry_plan['first_round'] != candidate['first_round']
        ):
            raise ValueError('Stall-retry plan does not match independently adjudicated first-round evidence')
        launches = candidate['first_round'].get('launch_durations_s')
        if not isinstance(launches, list) or not launches or any(
            not isinstance(item, dict) or item.get('process') not in {'GPU', 'WebContent'}
            for item in launches
        ):
            raise ValueError('Stall-retry verdict requires non-empty qualified GPU/WebContent structured launch evidence')
        retry_info = verify_retry_evidence(
            plan, retry_plan, temp / 'gate-retry-evidence', retry_plan_sha=retry_plan_sha,
        )
        if retry_info['report_sha256'] == candidate['first_round']['report_sha256']:
            raise ValueError('Isolated stall-retry report digest duplicates first-round report digest')
        outcomes[candidate['method']] = 'Passed'
        stall_retry_payload = {
            'status': 'passed_on_stall_retry',
            'method': candidate['method'],
            'display_name': candidate['display_name'],
            'shard_index': candidate['shard_index'],
            'target': candidate['target'],
            'first_round': candidate['first_round'],
            'retry': retry_info,
        }
    else:
        if retry_result is not None and retry_result != 'skipped':
            raise ValueError(f'Unexpected gate-stall-retry result when no retry authorized: {retry_result}')
        if (temp / 'gate-retry-evidence').exists():
            raise ValueError('Unexpected isolated stall-retry evidence when no retry was authorized')
        if {p.name for p in root.iterdir()} != {str(i) for i in range(len(shards))}:
            raise ValueError('Missing, duplicate or extraneous shard evidence')
        outcomes = {}
        for index in range(len(shards)):
            _stalled, shard_outcomes = verify_worker(plan, index, root / str(index), allow_rc_stall=False)
            if outcomes.keys() & shard_outcomes.keys():
                raise ValueError(f'Shard {index}: duplicate method across shards')
            outcomes.update(shard_outcomes)
        stall_retry_payload = None

    expected_methods = set(sum(shards, []))
    if set(outcomes) != expected_methods or any(state != 'Passed' for state in outcomes.values()):
        raise ValueError('Final merged method outcomes do not show every assigned method Passed with zero skips')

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
        'skipped_count': 0,
        'retired': retired,
    }
    ledger_doc: dict | None = None
    if is_rc:
        ledger_entry, ledger_doc = _build_rc_ledger_snapshot(
            ident=ident, stall_retry_payload=stall_retry_payload, temp=temp,
        )
        proof['passed_on_stall_retry'] = stall_retry_payload is not None
        proof['stall_retry'] = stall_retry_payload
        proof['stall_ledger_entry'] = ledger_entry

    proof_dir = temp / 'gate-proof'
    proof_dir.mkdir(exist_ok=True)
    transport.save(proof_dir / 'candidate-proof.json', proof)
    if stall_retry_payload is not None:
        first_round = stall_retry_payload['first_round']
        durations = ', '.join(
            f"{d['process']} {d['seconds']:.1f}s ({d['timing']})"
            for d in first_round['launch_durations_s']
        )
        detail = '; '.join(first_round['stalls'])
        print(
            f'{assigned_count} assigned XCTest methods passed across {len(shards)} shards '
            f'(1 test passed on a stall-retry: {stall_retry_payload["method"]}; {detail}; '
            f'launches: {durations or "none"}; mode={ident["mode"]}, source_sha={ident["source_sha"]}, '
            f'retired={len(retired)})'
        )
        print(
            f'::warning title=iOS RC passed on a stall-retry::1 test passed on a stall-retry: '
            f'{stall_retry_payload["method"]} ({detail})'
        )
        print(f'Raw stall evidence lines for {stall_retry_payload["method"]}:')
        for line in first_round['evidence_lines']:
            print(f'  {line}')
        ledger_entry = proof['stall_ledger_entry']
        if ledger_entry['flagged']:
            print(
                f'::warning title=Consecutive RC stall-retry recurrence::FLAGGED '
                f'{ledger_entry["flagged_method"]} needed stall-retry in 2 consecutive RC candidates '
                f'({ledger_entry["previous_candidate_sha"][:12]} -> {ident["source_sha"][:12]}); '
                f'escalate to iOS lead {ledger_entry["escalate_to"]}'
            )
        elif str(ledger_entry['recurrence_status']).startswith('unknown_'):
            print(
                f'Ledger recurrence status: {ledger_entry["recurrence_status"]} '
                f'({ledger_entry["unknown_reason"]}; never treated as no recurrence)'
            )
    else:
        print(
            f'{assigned_count} assigned XCTest methods passed across {len(shards)} shards '
            f'(mode={ident["mode"]}, source_sha={ident["source_sha"]}, retired={len(retired)})'
        )
    if retired:
        print(f'Retired methods explicitly excluded (not counted as passed): {", ".join(retired)}')
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as handle:
            if stall_retry_payload is not None:
                first_round = stall_retry_payload['first_round']
                handle.write('### iOS RC Gate Verdict: Passed on a stall-retry\n\n')
                handle.write(f'- **1 test passed on a stall-retry**: `{stall_retry_payload["method"]}` (shard `{stall_retry_payload["shard_index"]}`)\n')
                handle.write(f'- **Stalls**: {"; ".join(first_round["stalls"])}\n')
                for line in first_round['evidence_lines']:
                    handle.write(f'  - `{line}`\n')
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
    commands.add_parser('adjudicate')
    commands.add_parser('retry')
    commands.add_parser('verdict')
    args = parser.parse_args()
    temp = Path(os.environ['RUNNER_TEMP'])
    if args.command == 'collect':
        collect(temp, args.shard)
    elif args.command == 'shard-node':
        shard_node_mode(temp, args.shard)
    elif args.command == 'prepare':
        prepare(temp)
    elif args.command == 'adjudicate':
        adjudicate(temp)
    elif args.command == 'retry':
        retry(temp)
    else:
        verdict(temp)


if __name__ == '__main__':
    main()
