"""Trusted validator, single-Mac runner, and xcresult verifier for ios-optional-pr only_fixture_test.

Always executed from the trusted ``workflow_sha`` checkout (``refs/heads/master``)
with ``python3 -I`` so candidate PR code is never imported as validator code.
Candidate TSV manifests are read purely as Git blob data from exact ``source_sha``.

This path emits optional-only diagnostic evidence and NEVER mints an RC proof.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

# Ensure imports resolve strictly from this trusted checkout, never from cwd (candidate PR).
_TRUSTED_ROOT = Path(__file__).resolve().parents[2]
if str(_TRUSTED_ROOT) not in sys.path:
    sys.path.insert(0, str(_TRUSTED_ROOT))

from ios.scripts import method_gate as gate
from ios.scripts import method_gate_plan as gate_plan
from ios.scripts import pr_xctest_shards as transport
from ios.scripts import show_home_fixture
from scripts import ci_native_pr_tests as native

OPTIONAL_PR_WORKFLOW_PATH = '.github/workflows/ios-optional-pr.yml'
OPTIONAL_FIXTURE_MODE = 'optional-pr-fixture'
TRUSTED_REF = 'refs/heads/master'
TEST_OWNERS_PATH = 'ios/ci/test-owners.tsv'
REVIEWED_TESTS_PATH = 'ios/ci/reviewed-tests.tsv'
RESULT_SCHEMA_VERSION = 1
RESULT_FILENAME = 'optional-fixture-result.json'
SHA40 = re.compile(r'^[0-9a-f]{40}$')
POS_INT = re.compile(r'^[1-9][0-9]*$')
# Exact Class.method only: Swift class identifier + '.' + XCTest method identifier.
CLASS_METHOD_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*\.test[A-Za-z0-9_]*$')
ALLOWED_DISPOSITIONS = frozenset({'external', 'fixture', 'retired', 'retained-nightly'})


@dataclass(frozen=True)
class SupportedFixtureOwner:
    owner: str
    target: str
    scheme: str
    required_prefix: str
    needs_node: bool
    grant_microphone_bundle_id: str | None = None


SUPPORTED_FIXTURE_OWNERS: dict[str, SupportedFixtureOwner] = {
    'ios/scripts/show_home_fixture.py': SupportedFixtureOwner(
        owner='ios/scripts/show_home_fixture.py',
        target='AvibeSheetFixtureTests',
        scheme='AvibeSheetFixture',
        required_prefix=show_home_fixture.PREFIX,
        needs_node=True,
        grant_microphone_bundle_id='bot.avibe.ios.sheet-fixture',
    ),
}


@dataclass(frozen=True)
class ResolvedFixtureTest:
    only_fixture_test: str
    full_method: str
    target: str
    cls: str
    method: str
    scheme: str
    owner: str
    node_mode: str
    grant_microphone_bundle_id: str | None = None


def validate_class_method_input(raw: str) -> str:
    """Validate raw workflow_dispatch only_fixture_test input as strict data."""
    if not isinstance(raw, str) or not CLASS_METHOD_RE.fullmatch(raw):
        raise ValueError(
            f'Invalid only_fixture_test {raw!r}: expected exact "Class.method" '
            '(Swift class identifier + ".test..." method identifier); '
            'wildcards, paths, whitespace, and filter expressions are rejected'
        )
    return raw


def parse_test_owners_tsv(tsv_text: str) -> dict[str, tuple[str, str]]:
    """Strictly parse ``ios/ci/test-owners.tsv`` text into ``{full_method: (disposition, owner)}``."""
    reader = csv.reader(io.StringIO(tsv_text), delimiter='\t', strict=True)
    header = next(reader, None)
    if header != ['method', 'disposition', 'owner']:
        raise ValueError(f'Wrong TSV header in {TEST_OWNERS_PATH}: {header!r}')
    owners: dict[str, tuple[str, str]] = {}
    for row in reader:
        if len(row) != 3:
            raise ValueError(f'Malformed row in {TEST_OWNERS_PATH}: {row!r}')
        method, kind, owner = row
        gate_plan.check_method(method)
        if method in owners or kind not in ALLOWED_DISPOSITIONS or not owner:
            raise ValueError(f'Invalid or duplicate owner row in {TEST_OWNERS_PATH}: {method!r}')
        owners[method] = (kind, owner)
    return owners


def parse_reviewed_tests_tsv(tsv_text: str) -> set[str]:
    """Strictly parse ``ios/ci/reviewed-tests.tsv`` text into declared full method IDs."""
    reader = csv.reader(io.StringIO(tsv_text), delimiter='\t', strict=True)
    header = next(reader, None)
    if header != ['target', 'class', 'method', 'category', 'median_s', 'why']:
        raise ValueError(f'Wrong TSV header in {REVIEWED_TESTS_PATH}: {header!r}')
    methods: set[str] = set()
    for row in reader:
        if len(row) != 6:
            raise ValueError(f'Malformed row in {REVIEWED_TESTS_PATH}: {row!r}')
        target, suite, name, category, seconds, why = row
        method = gate_plan.check_method(f'{target}/{suite}/{name}')
        if (
            not why
            or method in methods
            or category not in {'GATING', 'NIGHTLY', 'DELETE'}
            or not re.fullmatch(r'(0|[1-9][0-9]*)\.[0-9]', seconds)
        ):
            raise ValueError(f'Invalid or duplicate row in {REVIEWED_TESTS_PATH}: {method!r}')
        methods.add(method)
    return methods


def resolve_fixture_test(
    only_fixture_test: str,
    owners_tsv_text: str,
    *,
    reviewed_tsv_text: str | None = None,
    source_sha: str | None = None,
) -> ResolvedFixtureTest:
    """Resolve an exact ``Class.method`` to a unique, supported ``kind=fixture`` entry.

    Never falls back to the 4-shard RC set. Rejects invalid syntax, unknown
    methods, cross-target ambiguity, non-fixture dispositions, unsupported
    owners, and target/prefix mismatches with explicit reasons.
    """
    validated = validate_class_method_input(only_fixture_test)
    owners = parse_test_owners_tsv(owners_tsv_text)
    reviewed = parse_reviewed_tests_tsv(reviewed_tsv_text) if reviewed_tsv_text is not None else set()
    at_sha = f' at {source_sha}' if source_sha else ''

    owner_matches: list[tuple[str, str, str]] = []
    for full_method, (kind, owner) in owners.items():
        _target, cls, meth = full_method.split('/')
        if f'{cls}.{meth}' == validated:
            owner_matches.append((full_method, kind, owner))

    reviewed_matches = sorted(
        full_method
        for full_method in reviewed
        if '.'.join(full_method.split('/')[1:]) == validated
    )

    if not owner_matches:
        if reviewed_matches:
            raise ValueError(
                f'only_fixture_test {validated!r} is not a fixture method{at_sha} '
                f'(declared in {REVIEWED_TESTS_PATH} as {", ".join(reviewed_matches)}, '
                f'not as kind=fixture in {TEST_OWNERS_PATH}); refusing to fall back to RC set'
            )
        raise ValueError(
            f'Unknown only_fixture_test {validated!r}: not declared in {TEST_OWNERS_PATH}{at_sha}; '
            'refusing to fall back to RC set'
        )

    if len(owner_matches) > 1:
        names = ', '.join(sorted(m for m, _, _ in owner_matches))
        raise ValueError(
            f'Ambiguous only_fixture_test {validated!r}: matches multiple rows in '
            f'{TEST_OWNERS_PATH}{at_sha}: {names}'
        )

    full_method, kind, owner = owner_matches[0]
    other_reviewed = [m for m in reviewed_matches if m != full_method]
    if other_reviewed:
        raise ValueError(
            f'Ambiguous only_fixture_test {validated!r}{at_sha}: matches both {full_method} '
            f'({TEST_OWNERS_PATH}) and {", ".join(other_reviewed)} ({REVIEWED_TESTS_PATH})'
        )

    if kind != 'fixture':
        raise ValueError(
            f'only_fixture_test {validated!r} ({full_method}) has disposition {kind!r} '
            f'in {TEST_OWNERS_PATH}{at_sha} (expected "fixture"); refusing to fall back to RC set'
        )

    if full_method in reviewed:
        raise ValueError(
            f'Fixture row {full_method} in {TEST_OWNERS_PATH}{at_sha} conflicts with '
            f'a reviewed classification in {REVIEWED_TESTS_PATH}'
        )

    spec = SUPPORTED_FIXTURE_OWNERS.get(owner)
    if spec is None:
        supported = ', '.join(sorted(SUPPORTED_FIXTURE_OWNERS))
        raise ValueError(
            f'Unsupported fixture owner {owner!r} for {full_method}{at_sha} '
            f'(supported owners: {supported})'
        )

    target, cls, meth = full_method.split('/')
    if target != spec.target or not full_method.startswith(spec.required_prefix):
        raise ValueError(
            f'Fixture method {full_method}{at_sha} is incompatible with owner {owner!r} '
            f'(expected target {spec.target!r} and prefix {spec.required_prefix!r})'
        )

    if native.SCHEMES.get(target) != spec.scheme:
        raise ValueError(f'Fixture scheme mismatch for target {target!r}: {spec.scheme!r}')

    needs_node = transport.needs_node_fixture([full_method])
    if needs_node != spec.needs_node:
        raise ValueError(
            f'Node fixture requirement mismatch for {full_method}: '
            f'needs_node_fixture={needs_node} != spec={spec.needs_node}'
        )

    return ResolvedFixtureTest(
        only_fixture_test=validated,
        full_method=full_method,
        target=target,
        cls=cls,
        method=meth,
        scheme=spec.scheme,
        owner=owner,
        node_mode='setup' if needs_node else 'none',
        grant_microphone_bundle_id=spec.grant_microphone_bundle_id,
    )


def _git_show_text(repo: Path, commit_sha: str, rel_path: str) -> str:
    try:
        raw = subprocess.check_output(
            ['git', '-C', str(repo), 'show', f'{commit_sha}:{rel_path}'],
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError:
        raise ValueError(f'Missing {rel_path} at commit {commit_sha}') from None
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'Non-UTF-8 {rel_path} at commit {commit_sha}') from None


def resolve_fixture_from_git(repo: Path, source_sha: str, only_fixture_test: str) -> ResolvedFixtureTest:
    """Read TSV blobs purely as Git data from exact ``source_sha`` and resolve ``only_fixture_test``."""
    lowered = source_sha.lower()
    if not SHA40.fullmatch(lowered):
        raise ValueError(f'Invalid source_sha: {source_sha!r}')
    validated = validate_class_method_input(only_fixture_test)
    owners_text = _git_show_text(repo, lowered, TEST_OWNERS_PATH)
    reviewed_text = _git_show_text(repo, lowered, REVIEWED_TESTS_PATH)
    return resolve_fixture_test(
        validated,
        owners_text,
        reviewed_tsv_text=reviewed_text,
        source_sha=lowered,
    )


def verify_single_fixture_xcresult(
    report: Any,
    *,
    expected_method: str,
    expected_target: str,
) -> dict[str, Any]:
    """Fail-closed verification of a single-method xcresult tree.

    Rejects empty match / zero execution, wrong method, wrong target bundle,
    duplicate or extra executions, skips, failures, expected failures, flaky
    nodes, and failed repetitions.
    """
    if not isinstance(report, dict) or not isinstance(report.get('testNodes'), list):
        raise ValueError('Malformed xcresult JSON: missing testNodes list')

    executed_cases: list[tuple[str, Any]] = []

    def visit(node: Any, bundle: str | None = None) -> None:
        if not isinstance(node, dict):
            raise ValueError('Malformed xcresult JSON: testNode must be an object')
        kind = node.get('nodeType')
        if kind in ('Unit test bundle', 'UI test bundle'):
            bundle = node.get('name')
        result = node.get('result')
        if kind == 'Failure Message' or result in {'Failed', 'Skipped', 'Expected Failure', 'Flaky'}:
            raise ValueError(f'{expected_target}: non-passing XCTest node: {node.get("name")} ({result or kind})')
        if kind == 'Repetition' and result != 'Passed':
            raise ValueError(f'{expected_target}: non-passing XCTest Repetition node: {node.get("name")} ({result})')
        if kind == 'Test Case':
            if bundle != expected_target:
                raise ValueError(f'Unexpected XCTest bundle {bundle!r}; expected {expected_target!r}')
            identifier = node.get('nodeIdentifier')
            if not isinstance(identifier, str) or not identifier:
                raise ValueError(f'{expected_target}: Test Case node missing nodeIdentifier')
            full_id = f'{bundle}/{identifier.removesuffix("()")}'
            executed_cases.append((full_id, result))
        children = node.get('children', [])
        if not isinstance(children, list):
            raise ValueError('Malformed xcresult JSON: children must be a list')
        for child in children:
            visit(child, bundle)

    for top in report['testNodes']:
        visit(top)

    if len(executed_cases) == 0:
        raise ValueError(
            f'Zero XCTest cases executed (empty match); expected exactly 1 execution of {expected_method}'
        )
    if len(executed_cases) != 1:
        seen = ', '.join(f'{mid} ({res})' for mid, res in executed_cases)
        raise ValueError(
            f'Expected exactly 1 executed XCTest case ({expected_method}), '
            f'found {len(executed_cases)}: {seen}'
        )

    actual_method, actual_outcome = executed_cases[0]
    if actual_method != expected_method:
        raise ValueError(f'Executed wrong XCTest case {actual_method!r}; expected {expected_method!r}')
    if actual_outcome != 'Passed':
        raise ValueError(f'{actual_method} concluded {actual_outcome!r}; expected "Passed"')

    # Cross-verify using the repository's shared isolated xcresult verifier and node walker.
    outcomes = native.verify(report, expected_target, {expected_method}, isolated=True)
    gate._check_non_passing_nodes(report, expected_target)
    if outcomes != {expected_method: 'Passed'}:
        raise ValueError(f'Shared xcresult verifier did not produce Passed for {expected_method}: {outcomes!r}')

    return {
        'method': actual_method,
        'executed': 1,
        'outcome': 'Passed',
    }


def verify_single_fixture_execution(
    *,
    expected_method: str,
    expected_target: str,
    xcodebuild_returncode: int,
    xcresult_exists: bool,
    xcresulttool_returncode: int | None,
    report: Any,
) -> dict[str, Any]:
    """Fail-closed verification combining tool exit codes, result presence, and xcresult tree."""
    if type(xcodebuild_returncode) is not int or xcodebuild_returncode != 0:
        raise ValueError(f'{expected_method}: xcodebuild exited {xcodebuild_returncode} (expected 0)')
    if not xcresult_exists:
        raise ValueError(f'{expected_method}: missing xcresult bundle')
    if type(xcresulttool_returncode) is not int or xcresulttool_returncode != 0:
        raise ValueError(f'{expected_method}: xcresulttool exited {xcresulttool_returncode} (expected 0)')
    return verify_single_fixture_xcresult(
        report,
        expected_method=expected_method,
        expected_target=expected_target,
    )


def _validate_workflow_identity(*, candidate_dir: Path | None = None) -> dict[str, str]:
    env = os.environ
    event = env['GITHUB_EVENT_NAME']
    if event != 'workflow_dispatch':
        raise ValueError(f'ios-optional-pr only accepts workflow_dispatch, got {event!r}')
    workflow_ref = env['WORKFLOW_REF']
    workflow_path = env['WORKFLOW_PATH']
    if workflow_ref != TRUSTED_REF or workflow_path != OPTIONAL_PR_WORKFLOW_PATH:
        raise ValueError(f'Untrusted workflow source: {workflow_path}@{workflow_ref}')
    mode = env['IOS_GATE_MODE']
    if mode != OPTIONAL_FIXTURE_MODE:
        raise ValueError(f'Unexpected IOS_GATE_MODE {mode!r} (expected {OPTIONAL_FIXTURE_MODE!r})')
    source_sha = env['SOURCE_SHA'].lower()
    workflow_sha = env['WORKFLOW_SHA'].lower()
    if not SHA40.fullmatch(source_sha):
        raise ValueError(f'Invalid SOURCE_SHA: {source_sha!r}')
    if not SHA40.fullmatch(workflow_sha):
        raise ValueError(f'Invalid WORKFLOW_SHA: {workflow_sha!r}')
    for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'):
        if not POS_INT.fullmatch(env[key]):
            raise ValueError(f'Invalid {key}: {env[key]!r}')
    trusted_head = subprocess.check_output(
        ['git', '-C', str(_TRUSTED_ROOT), 'rev-parse', 'HEAD'], text=True,
    ).strip().lower()
    if trusted_head != workflow_sha:
        raise ValueError(f'Trusted checkout HEAD {trusted_head} != WORKFLOW_SHA {workflow_sha}')
    if candidate_dir is not None:
        candidate_head = subprocess.check_output(
            ['git', '-C', str(candidate_dir), 'rev-parse', 'HEAD'], text=True,
        ).strip().lower()
        if candidate_head != source_sha:
            raise ValueError(f'Candidate checkout HEAD {candidate_head} != SOURCE_SHA {source_sha}')
    return {
        'repository': env['GITHUB_REPOSITORY'],
        'workflow_path': workflow_path,
        'workflow_ref': workflow_ref,
        'workflow_sha': workflow_sha,
        'source_sha': source_sha,
        'run_id': env['GITHUB_RUN_ID'],
        'run_attempt': env['GITHUB_RUN_ATTEMPT'],
        'event': event,
        'mode': mode,
    }


def _reverify_against_prepare_env(resolved: ResolvedFixtureTest) -> None:
    expected_env = {
        'FIXTURE_METHOD': resolved.full_method,
        'FIXTURE_TARGET': resolved.target,
        'FIXTURE_SCHEME': resolved.scheme,
        'FIXTURE_OWNER': resolved.owner,
        'FIXTURE_NODE_MODE': resolved.node_mode,
    }
    for key, expected in expected_env.items():
        actual = os.environ.get(key)
        if actual != expected:
            raise ValueError(f'Prepare output mismatch for {key}: env={actual!r} != resolved={expected!r}')


def cmd_resolve(repo: Path) -> ResolvedFixtureTest:
    """Trusted Linux prepare resolver: validate input against ``source_sha`` TSVs and write GITHUB_OUTPUT."""
    env = os.environ
    if env.get('GITHUB_REF') != TRUSTED_REF:
        raise ValueError(f'ios-optional-pr must run from {TRUSTED_REF}, got {env.get("GITHUB_REF")!r}')
    if env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch':
        raise ValueError(f'ios-optional-pr only accepts workflow_dispatch, got {env.get("GITHUB_EVENT_NAME")!r}')
    source_sha = env['SOURCE_SHA'].lower()
    workflow_sha = env['WORKFLOW_SHA'].lower()
    if not SHA40.fullmatch(source_sha) or not SHA40.fullmatch(workflow_sha):
        raise ValueError('Invalid SOURCE_SHA or WORKFLOW_SHA')
    trusted_head = subprocess.check_output(
        ['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True,
    ).strip().lower()
    if trusted_head != workflow_sha:
        raise ValueError(f'Trusted checkout HEAD {trusted_head} != WORKFLOW_SHA {workflow_sha}')

    raw_input = env.get('INPUT_ONLY_FIXTURE_TEST', '')
    resolved = resolve_fixture_from_git(repo, source_sha, raw_input)

    if output := env.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write('execution_mode=fixture\n')
            handle.write(f'only_fixture_test={resolved.only_fixture_test}\n')
            handle.write(f'fixture_method={resolved.full_method}\n')
            handle.write(f'fixture_target={resolved.target}\n')
            handle.write(f'fixture_scheme={resolved.scheme}\n')
            handle.write(f'fixture_owner={resolved.owner}\n')
            handle.write(f'fixture_node_mode={resolved.node_mode}\n')

    print(
        f'Resolved ios-optional-pr single fixture (non-RC): source_sha={source_sha} '
        f'method={resolved.full_method} scheme={resolved.scheme} '
        f'owner={resolved.owner} node_mode={resolved.node_mode}',
        flush=True,
    )
    return resolved


def cmd_build(candidate_dir: Path, temp: Path) -> ResolvedFixtureTest:
    """Build only the resolved fixture scheme on the single hosted Mac."""
    ident = _validate_workflow_identity(candidate_dir=candidate_dir)
    resolved = resolve_fixture_from_git(
        candidate_dir, ident['source_sha'], os.environ.get('INPUT_ONLY_FIXTURE_TEST', ''),
    )
    _reverify_against_prepare_env(resolved)
    simulator_id = os.environ['SIMULATOR_ID']
    derived = temp / 'AvibeDerivedData'
    subprocess.run(
        [
            'xcodebuild',
            '-project', 'ios/Avibe.xcodeproj',
            '-scheme', resolved.scheme,
            '-configuration', 'Debug',
            '-destination', f'platform=iOS Simulator,id={simulator_id}',
            '-derivedDataPath', str(derived),
            '-parallel-testing-enabled', 'NO',
            'CODE_SIGNING_ALLOWED=NO',
            'build-for-testing',
        ],
        cwd=candidate_dir,
        check=True,
    )
    if resolved.scheme == 'AvibeSheetFixture':
        subprocess.run(
            [
                'diff', '-qr',
                str(candidate_dir / 'ios/Avibe/Resources/MobileApp'),
                str(derived / 'Build/Products/Debug-iphonesimulator/AvibeSheetFixture.app/MobileApp'),
            ],
            check=True,
        )
    return resolved


def _parse_json_unique(text: str) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key in xcresult: {key!r}')
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=unique)


def _count_test_cases(report: Any) -> int:
    if not isinstance(report, dict) or not isinstance(report.get('testNodes'), list):
        return 0
    count = 0

    def walk(node: Any) -> None:
        nonlocal count
        if not isinstance(node, dict):
            return
        if node.get('nodeType') == 'Test Case':
            count += 1
        children = node.get('children')
        if isinstance(children, list):
            for child in children:
                walk(child)

    for top in report['testNodes']:
        walk(top)
    return count


def run_single_fixture_test(candidate_dir: Path, temp: Path) -> dict[str, Any]:
    """Prepare fixture, run only the exact target method, and verify the exact same xcresult."""
    ident = _validate_workflow_identity(candidate_dir=candidate_dir)
    resolved = resolve_fixture_from_git(
        candidate_dir, ident['source_sha'], os.environ.get('INPUT_ONLY_FIXTURE_TEST', ''),
    )
    _reverify_against_prepare_env(resolved)

    if resolved.node_mode == 'setup':
        transport.verify_node_fixture_runtime(
            os.environ,
            expected_version=transport.PINNED_NODE_VERSION,
            root=candidate_dir,
            require_vite=True,
        )

    products = temp / transport.PRODUCTS
    runfile_name = transport.runfile(products, resolved.target)

    evidence_dir = temp / 'fixture-evidence'
    evidence_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = temp / 'fixture-xcresults'
    raw_dir.mkdir(parents=True, exist_ok=True)
    xcresult_path = raw_dir / f'{resolved.target}.xcresult'
    if xcresult_path.exists():
        shutil.rmtree(xcresult_path)
    log_path = raw_dir / f'{resolved.target}.log'
    saved_log_path = evidence_dir / 'fixture.log'
    saved_report_path = evidence_dir / 'xcresult.json'
    summary_json_path = evidence_dir / RESULT_FILENAME

    xcodebuild_returncode: int | None = None
    xcresult_exists = False
    xcresulttool_returncode: int | None = None
    parsed_report: Any = None
    xcresult_parse_error: str | None = None
    outer_sim = os.environ['SIMULATOR_ID']

    prev_cwd = Path.cwd()
    os.chdir(candidate_dir)
    try:
        with show_home_fixture.show_home_env([resolved.full_method], os.environ, temp) as test_env:
            sim = test_env['SIMULATOR_ID']
            if resolved.owner == 'ios/scripts/show_home_fixture.py':
                if sim == outer_sim:
                    raise ValueError('show_home_fixture.py did not switch to an owned simulator')
                if not test_env.get('TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL'):
                    raise ValueError('show_home_fixture.py did not provide TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL')
            subprocess.run(['xcrun', 'simctl', 'bootstatus', sim, '-b'], check=True)
            if resolved.grant_microphone_bundle_id:
                subprocess.run(
                    ['xcrun', 'simctl', 'privacy', sim, 'grant', 'microphone', resolved.grant_microphone_bundle_id],
                    check=True,
                )
            cmd = [
                'xcodebuild',
                '-xctestrun', str(products / runfile_name),
                '-destination', f'platform=iOS Simulator,id={sim}',
                '-parallel-testing-enabled', 'NO',
                '-resultBundlePath', str(xcresult_path),
                f'-only-testing:{resolved.full_method}',
                'test-without-building',
            ]
            proc = native.run_logged(cmd, test_env, log_path)
            xcodebuild_returncode = proc.returncode
            if log_path.is_file():
                shutil.copyfile(log_path, saved_log_path)
            xcresult_exists = xcresult_path.exists()
            if xcresult_exists:
                tool = subprocess.run(
                    ['xcrun', 'xcresulttool', 'get', 'test-results', 'tests', '--path', str(xcresult_path)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors='replace',
                )
                xcresulttool_returncode = tool.returncode
                if tool.returncode == 0:
                    try:
                        parsed_report = _parse_json_unique(tool.stdout)
                    except (json.JSONDecodeError, ValueError) as exc:
                        xcresult_parse_error = f'xcresulttool produced malformed JSON: {exc}'
                    else:
                        transport.save(saved_report_path, parsed_report)
    finally:
        os.chdir(prev_cwd)

    base_record: dict[str, Any] = {
        'schema_version': RESULT_SCHEMA_VERSION,
        'rc_proof': False,
        **ident,
        'only_fixture_test': resolved.only_fixture_test,
        'method': resolved.full_method,
        'target': resolved.target,
        'scheme': resolved.scheme,
        'owner': resolved.owner,
        'node_fixture_mode': resolved.node_mode,
        'xcodebuild_exit': xcodebuild_returncode,
        'xcresult_exists': xcresult_exists,
        'xcresulttool_exit': xcresulttool_returncode,
        'xcresult_sha256': transport.digest(saved_report_path) if saved_report_path.is_file() else None,
        'log_sha256': transport.digest(saved_log_path) if saved_log_path.is_file() else None,
    }

    try:
        if xcresult_parse_error is not None:
            raise ValueError(xcresult_parse_error)
        verified = verify_single_fixture_execution(
            expected_method=resolved.full_method,
            expected_target=resolved.target,
            xcodebuild_returncode=xcodebuild_returncode if xcodebuild_returncode is not None else -1,
            xcresult_exists=xcresult_exists,
            xcresulttool_returncode=xcresulttool_returncode,
            report=parsed_report,
        )
    except Exception as exc:
        failure_record = {
            **base_record,
            'executed': _count_test_cases(parsed_report),
            'outcome': 'Failed',
            'error': str(exc),
        }
        transport.save(summary_json_path, failure_record)
        _write_summary(failure_record)
        raise

    result_record = {
        **base_record,
        'executed': verified['executed'],
        'outcome': verified['outcome'],
    }
    transport.save(summary_json_path, result_record)
    _write_summary(result_record)
    print(
        f'Optional fixture test PASSED (not RC proof): source_sha={ident["source_sha"]} '
        f'method={verified["method"]} executed={verified["executed"]} outcome={verified["outcome"]}',
        flush=True,
    )
    return result_record


def _write_summary(record: dict[str, Any]) -> None:
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if not summary:
        return
    with open(summary, 'a', encoding='utf-8') as handle:
        handle.write('### iOS Optional PR Single-Fixture Verification (Not RC Proof)\n\n')
        handle.write(f'- **Candidate SHA**: `{record["source_sha"]}`\n')
        handle.write(f'- **Test Case**: `{record["method"]}`\n')
        handle.write(f'- **Executed**: `{record["executed"]}`\n')
        handle.write(f'- **Outcome**: `{record["outcome"]}`\n')
        handle.write(f'- **Scheme / Owner / Node Mode**: `{record["scheme"]}` / `{record["owner"]}` / `{record["node_fixture_mode"]}`\n')
        if record.get('error'):
            handle.write(f'- **Failure Reason**: `{record["error"]}`\n')
        handle.write('- **RC Proof**: `false` (optional-pr evidence cannot certify an RC candidate)\n')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    resolve_cmd = commands.add_parser('resolve')
    resolve_cmd.add_argument('--repo', type=Path, default=_TRUSTED_ROOT)
    build_cmd = commands.add_parser('build')
    build_cmd.add_argument('--candidate', type=Path, required=True)
    run_cmd = commands.add_parser('run')
    run_cmd.add_argument('--candidate', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'resolve':
        cmd_resolve(args.repo.resolve())
    elif args.command == 'build':
        cmd_build(args.candidate.resolve(), Path(os.environ['RUNNER_TEMP']))
    else:
        run_single_fixture_test(args.candidate.resolve(), Path(os.environ['RUNNER_TEMP']))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
