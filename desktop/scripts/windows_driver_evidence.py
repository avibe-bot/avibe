"""Join successful Windows source-gate receipts, never execute artifact contents."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

GUARD = 'junit-no-skip-count-guard.xml'
TRANSPORT = 'logs/refusal-transport/junit.xml'
ROLES = ('debug', 'release')
SHA256 = re.compile(r'[0-9a-f]{64}')


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write(path: Path, data: dict) -> None:
    # Keep the original Windows JSON formatting on the Linux collector.
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\r\n')


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open('rb') as fp:
        for block in iter(lambda: fp.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def evidence(root: Path) -> dict[str, str]:
    paths = [root / 'provenance.json', *root.glob('junit-*.xml')]
    for directory in ('production', 'logs'):
        paths.extend(p for p in (root / directory).rglob('*') if p.is_file() or p.is_symlink())
    for p in paths:
        require(p.is_file() and not p.is_symlink(), f'Invalid evidence file: {p.name}')
    return {p.relative_to(root).as_posix(): digest(p) for p in sorted(paths)}


def leg_root(parent: Path) -> Path:
    roots = list(parent.glob('avibe-windows-driver-security-*'))
    require(len(roots) == 1, f'Expected one evidence root for {parent.name}')
    root = roots[0]
    require(root.is_dir() and not root.is_symlink(), 'Invalid evidence root')
    require(re.fullmatch(r'avibe-windows-driver-security-[0-9a-f]{32}', root.name) is not None, 'Invalid evidence root')
    return root


def resolve_legs(incoming: Path, identity: dict) -> list[tuple[Path, str]]:
    """Group leg artifacts under ``incoming`` and select strictly the highest attempt per role."""
    require(incoming.is_dir() and not incoming.is_symlink(), 'Missing incoming leg artifact directory')
    raw_attempt = identity.get('attempt', '')
    require(isinstance(raw_attempt, str) and re.fullmatch(r'[1-9][0-9]*', raw_attempt) is not None, 'Invalid run attempt')
    current_attempt = int(raw_attempt)
    sha_run = re.escape(f"{identity['sha']}-{identity['run']}")
    pattern = re.compile(rf'^windows-driver-leg-(debug|release)-{sha_run}-([1-9][0-9]*)$')
    entries = list(incoming.iterdir())
    require(bool(entries), 'Missing leg artifacts')
    by_role: dict[str, list[tuple[int, Path]]] = {role: [] for role in ROLES}
    for entry in entries:
        require(entry.is_dir() and not entry.is_symlink(), f'Unexpected leg artifact entry: {entry.name}')
        match = pattern.fullmatch(entry.name)
        require(match is not None, f'Unexpected leg artifact name: {entry.name}')
        role, attempt = match.group(1), int(match.group(2))
        require(1 <= attempt <= current_attempt, f'Out-of-range {role} leg attempt: {attempt}')
        by_role[role].append((attempt, entry))
    resolved: list[tuple[Path, str]] = []
    for role in ROLES:
        require(bool(by_role[role]), f'Missing {role} leg artifact')
        best_attempt, best_dir = max(by_role[role], key=lambda item: item[0])
        resolved.append((leg_root(best_dir), str(best_attempt)))
    return resolved


def stamp(root: Path, role: str, identity: dict) -> dict:
    require(read(root / 'provenance.json')['avibe_head'] == identity['sha'], 'Wrong native candidate checkout')
    return {**identity, 'role': role, 'files': evidence(root)}


def passed_case(path: Path) -> str:
    suite = ET.parse(path).getroot()
    cases = suite.findall('testcase')
    require(len(cases) == 1, f'Expected one testcase in {path.name}')
    case = cases[0]
    require(suite.tag == 'testsuite' and suite.get('tests') == '1' and suite.get('failures') == '0'
            and suite.get('skipped') == '0' and suite.get('errors', '0') == '0'
            and all(case.find(tag) is None for tag in ('error', 'failure', 'skipped')), f'Invalid JUnit receipt: {path.name}')
    return case.attrib['name']


def bind(incoming: Path, dest: Path, identity: dict) -> None:
    resolved = resolve_legs(incoming, identity)
    roots = [root for root, _ in resolved]
    debug, release = roots
    for role, (root, leg_attempt) in zip(ROLES, resolved):
        leg_identity = {**identity, 'attempt': leg_attempt}
        require(read(root / 'leg.json') == stamp(root, role, leg_identity), f'Wrong {role} leg identity or file hash')

    tests, production = [read(r / 'provenance.json') for r in roots]
    shared = ('schema_version', 'avibe_head', 'source_commit', 'source_archive', 'source_archive_sha256',
              'patch_0001', 'patch_0002', 'patch_0007', 'patch_0010', 'patch_0013', 'desktop_control_profile', 'ordinary_profile')
    require(all(tests[k] == production[k] for k in shared), 'Native source or ordinary-user profile differs')
    require(tests['expected_test_count'] == 35 and production['expected_test_count'] == 0
            and production['test_binaries'] == [] and len(tests['test_binaries']) == 2, 'Invalid native test counts')
    require(not list(release.glob('junit-*.xml')) and not (debug / 'production').exists()
            and not (debug / 'logs/refusal-transport').exists(), 'Evidence supplied by the wrong leg')

    per_case = sorted(debug.glob('junit-*.xml'))
    require(len(per_case) == tests['expected_test_count'] + 1, 'Missing or extra native receipts')
    require(passed_case(debug / GUARD) == 'expected-test-count-and-no-skip-guard', 'Missing no-skip guard')
    case_files = [p for p in per_case if p.name != GUARD]
    selectors = [passed_case(p) for p in case_files]
    require(len(set(selectors)) == len(selectors), 'Duplicate native receipt')
    for p, selector in zip(case_files, selectors):
        filename = 'junit-' + re.sub(r'[^A-Za-z0-9_.-]', '_', selector) + '.xml'
        require(p.name == filename, 'Native receipt does not match its selector')
    require(passed_case(release / TRANSPORT) == 'protected-window-daemon-core-sdk-and-positive-readback', 'Missing native refusal check')
    binary = digest(release / 'production/cua-driver.exe')
    capture = read(release / 'production/capture.json')
    verdict = read(release / 'logs/refusal-transport/verdict.json')
    require(production['production_binary_sha256'] == capture['binary_sha256'] == verdict['binary_sha256'] == binary
            and (release / 'production/cua-driver.exe.sha256').read_text().strip() == binary, 'Production binary digest mismatch')
    dc_profile = production['desktop_control_profile']
    dc_wire = release / 'production/desktop-control-wire.raw.json'
    patch_0007_sha = capture.get('patch_0007_sha256')
    patch_0010_sha = capture.get('patch_0010_sha256')
    patch_0013_sha = capture.get('patch_0013_sha256')
    dc_policy_sha = capture.get('desktop_control_policy_sha256')
    dc_snapshot_sha = capture.get('desktop_control_snapshot_sha256')
    dc_wire_sha = capture.get('desktop_control_wire_sha256')
    require(
        is_sha256(patch_0007_sha)
        and patch_0007_sha == production['patch_0007'].get('sha256')
        and is_sha256(patch_0010_sha)
        and patch_0010_sha == production['patch_0010'].get('sha256')
        and is_sha256(patch_0013_sha)
        and patch_0013_sha == production['patch_0013'].get('sha256')
        and capture.get('desktop_control_wire_verified') is True
        and is_sha256(dc_policy_sha)
        and dc_policy_sha == dc_profile.get('policy_sha256')
        and is_sha256(dc_snapshot_sha)
        and dc_snapshot_sha == dc_profile.get('tool_snapshot_sha256')
        and dc_wire.is_file()
        and is_sha256(dc_wire_sha)
        and dc_wire_sha == digest(dc_wire),
        'Windows desktop-control capture profile mismatch',
    )
    require(verdict == production['native_refusal_transport'] and verdict['verdict'] == 'PASS', 'Missing source refusal verdict')

    # Preserve every public byte from either producer except the two JSON
    # indexes, which previously came from the single Windows checkout.
    out = dest / release.name
    out.mkdir()
    for root in roots:
        for item in read(root / 'leg.json')['files']:
            if item == 'provenance.json':
                continue
            target = out / item
            require(not target.exists(), f'Duplicate evidence path: {item}')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / item, target)
    production.update({k: tests[k] for k in ('test_binaries', 'expected_test_count')})
    write(out / 'provenance.json', production)
    receipts = {p.name: digest(p) for p in per_case}
    receipts[TRANSPORT] = digest(release / TRANSPORT)
    write(out / 'candidate.json', {'candidate_sha': identity['sha'], 'production_binary_sha256': binary, 'junit_sha256': receipts})


def main() -> None:
    operation, = sys.argv[1:]
    temp = Path(os.environ['RUNNER_TEMP'])
    identity = {k: os.environ[v] for k, v in [('sha', 'GITHUB_SHA'), ('run', 'GITHUB_RUN_ID'), ('attempt', 'GITHUB_RUN_ATTEMPT')]}
    require(subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == identity['sha'], 'Wrong candidate checkout')
    if operation in ROLES:
        root = leg_root(temp)
        write(root / 'leg.json', stamp(root, operation, identity))
    elif operation == 'bind':
        bind(temp / 'incoming', temp, identity)
    else:
        raise ValueError('Unknown driver evidence operation')


if __name__ == '__main__':
    main()
