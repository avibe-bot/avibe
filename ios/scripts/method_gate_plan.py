"""Plan disjoint iOS XCTest assignments from compiled methods, never source counts."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re

from scripts import ci_native_pr_tests as native

DATA = Path(__file__).resolve().parents[1] / 'ci'
REPO_ROOT = Path(__file__).resolve().parents[2]
TARGETS = tuple(native.SCHEMES)
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SHARDS = {'rc': 4, 'optional-pr': 4}
RC_BUCKETS = frozenset({'MAIN_PATH', 'BOUNDARY_CONFIRMED', 'BOUNDARY_PRESUMED'})
RC_EXCLUDED_BUCKETS = frozenset({'RETAIN_NOT_AUTOMATIC', 'REMAINING_NIGHTLY_ONLY'})
ALL_RC_BUCKETS = RC_BUCKETS | RC_EXCLUDED_BUCKETS
MODE_EVENTS = {
    'rc': frozenset({'workflow_dispatch'}),
    'optional-pr': frozenset({'workflow_dispatch'}),
}
DORMANT_FILE = 'dormant-feature-rc.tsv'


@dataclass(frozen=True)
class DormantFlagEntry:
    feature_flag: str
    method: str
    swift_file: str
    container: str


def check_method(method):
    parts = method.split('/')
    if (len(parts) != 3 or parts[0] not in TARGETS or not all(IDENTIFIER.fullmatch(p) for p in parts[1:])
            or not parts[2].startswith('test')):
        raise ValueError(f'Invalid XCTest identity: {method!r}')
    return method


def rows(path, header):
    with path.open(encoding='utf-8', newline='') as stream:
        reader = csv.reader(stream, delimiter='\t', strict=True)
        if next(reader, None) != header.split():
            raise ValueError(f'Wrong TSV header: {path}')
        yield from reader


def _strip_swift_comments(source: str, *, mask_strings: bool = False) -> str:
    """Remove Swift // and nested /* ... */ comments, optionally masking string literal interiors."""
    out: list[str] = []
    i, n = 0, len(source)
    block_depth = 0
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ''
        if block_depth > 0:
            if ch == '/' and nxt == '*':
                block_depth += 1
                i += 2
            elif ch == '*' and nxt == '/':
                block_depth -= 1
                i += 2
            else:
                if ch == '\n':
                    out.append('\n')
                i += 1
            continue
        if ch == '/' and nxt == '/':
            i += 2
            while i < n and source[i] != '\n':
                i += 1
            continue
        if ch == '/' and nxt == '*':
            block_depth = 1
            i += 2
            continue
        # Detect Swift raw/multiline/regular string literals (#*"..."#*, #*"""..."""#*).
        hashes = 0
        j = i
        while j < n and source[j] == '#':
            hashes += 1
            j += 1
        if j < n and source[j] == '"':
            triple = source[j:j + 3] == '"""'
            delim = '"""' if triple else '"'
            close_seq = delim + ('#' * hashes)
            start_end = j + len(delim)
            out.append(source[i:start_end])
            k = start_end
            closed = False
            while k < n:
                if source[k] == '\\' and (hashes == 0 or source[k + 1:k + 1 + hashes] == '#' * hashes):
                    esc_end = min(n, k + 1 + hashes + 1)
                    if mask_strings:
                        out.extend('\n' if c == '\n' else ' ' for c in source[k:esc_end])
                    else:
                        out.append(source[k:esc_end])
                    k = esc_end
                    continue
                if source.startswith(close_seq, k):
                    out.append(close_seq)
                    k += len(close_seq)
                    closed = True
                    break
                c = source[k]
                out.append(c if (not mask_strings or c == '\n') else ' ')
                k += 1
            if not closed:
                raise ValueError('Unterminated Swift string literal')
            i = k
            continue
        out.append(ch)
        i += 1
    if block_depth != 0:
        raise ValueError('Unterminated Swift block comment')
    return ''.join(out)


def _extract_swift_type_bodies(cleaned_source: str, container: str) -> list[str]:
    pattern = re.compile(rf'\b(?:enum|struct|class|actor)\s+{re.escape(container)}\b[^{{;]*\{{')
    bodies: list[str] = []
    for match in pattern.finditer(cleaned_source):
        depth = 1
        start = match.end()
        pos = start
        n = len(cleaned_source)
        while pos < n and depth > 0:
            ch = cleaned_source[pos]
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
            pos += 1
        if depth != 0:
            raise ValueError(f'Unbalanced braces in Swift container {container!r}')
        bodies.append(cleaned_source[start:pos - 1])
    return bodies


def read_swift_shipping_flag(repo_root: Path, swift_file: str, container: str, flag: str) -> bool:
    """Fail-closed parser for a Swift ``static let <flag> = true|false`` inside ``container``."""
    path = repo_root / swift_file
    if not path.is_file():
        raise ValueError(f'Missing Swift flag source file: {swift_file}')
    cleaned = _strip_swift_comments(path.read_text(encoding='utf-8'), mask_strings=True)
    bodies = _extract_swift_type_bodies(cleaned, container)
    if not bodies:
        raise ValueError(f'Swift container {container!r} not found in {swift_file}')
    decl_re = re.compile(
        rf'(?m)^[^\S\n]*(?:(?:public|internal|package|private|fileprivate|nonisolated)\s+)*'
        rf'static\s+(?:let|var)\s+{re.escape(flag)}\b(?:\s*:\s*Bool)?\s*=\s*([^\n;]+)'
    )
    matches: list[str] = []
    for body in bodies:
        for m in decl_re.finditer(body):
            matches.append(m.group(1).strip())
    if len(matches) != 1:
        raise ValueError(
            f'Expected exactly 1 declaration of {container}.{flag} in {swift_file}, found {len(matches)}'
        )
    value = matches[0]
    if value == 'true':
        return True
    if value == 'false':
        return False
    raise ValueError(f'Non-literal boolean value for {container}.{flag} in {swift_file}: {value!r}')


def _swift_defined_test_methods(repo_root: Path, target: str) -> set[str]:
    target_dir = repo_root / 'ios' / target
    if not target_dir.is_dir():
        raise ValueError(f'Missing Swift test target directory: ios/{target}')
    found: set[str] = set()
    class_re = re.compile(r'\b(?:final\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)\s*:[^{]*\bXCTestCase\b[^{]*\{')
    func_re = re.compile(r'\bfunc\s+(test[A-Za-z0-9_]*)\s*\(\s*\)')
    for swift_path in sorted(target_dir.rglob('*.swift')):
        cleaned = _strip_swift_comments(swift_path.read_text(encoding='utf-8'), mask_strings=True)
        for match in class_re.finditer(cleaned):
            cls = match.group(1)
            depth = 1
            pos = match.end()
            n = len(cleaned)
            while pos < n and depth > 0:
                if cleaned[pos] == '{':
                    depth += 1
                elif cleaned[pos] == '}':
                    depth -= 1
                pos += 1
            if depth != 0:
                raise ValueError(f'Unbalanced braces in {swift_path}')
            body = cleaned[match.end():pos - 1]
            for fn in func_re.finditer(body):
                found.add(f'{target}/{cls}/{fn.group(1)}')
    return found


@dataclass
class Policy:
    categories: dict[str, str]
    tenths: dict[str, int]
    owners: dict[str, tuple[str, str]]
    rc_buckets: dict[str, str] = field(default_factory=dict)
    dormant_entries: tuple[DormantFlagEntry, ...] = ()

    @property
    def rc_methods(self) -> set[str]:
        return {m for m, bucket in self.rc_buckets.items() if bucket in RC_BUCKETS}

    def rc_set_sha256(self) -> str:
        """Canonical SHA-256 over sorted ``target/class/method\\tbucket\\n`` for all RC methods."""
        lines = ''.join(f'{m}\t{self.rc_buckets[m]}\n' for m in sorted(self.rc_methods))
        return hashlib.sha256(lines.encode('utf-8')).hexdigest()

    def dormant_set_sha256(self) -> str:
        """Canonical SHA-256 over sorted dormant shipping-flag entries."""
        lines = ''.join(
            f'{e.feature_flag}\t{e.method}\t{e.swift_file}\t{e.container}\n'
            for e in sorted(self.dormant_entries, key=lambda x: (x.feature_flag, x.method, x.swift_file, x.container))
        )
        return hashlib.sha256(lines.encode('utf-8')).hexdigest()

    @classmethod
    def load(cls, directory=DATA):
        directory = Path(directory)
        categories, tenths, owners, rc_buckets = {}, {}, {}, {}
        for target, suite, name, category, seconds, why in rows(directory / 'reviewed-tests.tsv',
                                                               'target class method category median_s why'):
            method = check_method(f'{target}/{suite}/{name}')
            if (not why or method in categories or category not in {'GATING', 'NIGHTLY', 'DELETE'}
                    or not re.fullmatch(r'(0|[1-9][0-9]*)\.[0-9]', seconds)):
                raise ValueError(f'Invalid or duplicate classification: {method}')
            categories[method] = category
            tenths[method] = int(seconds.replace('.', ''))
        for method, kind, owner in rows(directory / 'test-owners.tsv', 'method disposition owner'):
            check_method(method)
            if method in owners or kind not in {'external', 'fixture', 'retired', 'retained-nightly'} or not owner:
                raise ValueError(f'Invalid or duplicate owner: {method}')
            if kind == 'retired':
                if method == owner or categories.get(method) != 'NIGHTLY' or categories.get(owner) != 'NIGHTLY':
                    raise ValueError(f'Retired row needs its separately reviewed successor: {method}')
            elif kind == 'retained-nightly':
                if categories.get(method) != 'DELETE':
                    raise ValueError(f'Retention needs its historical deletion proposal: {method}')
                categories[method] = 'NIGHTLY'
            elif method in categories:
                raise ValueError(f'Owner overrides a reviewed classification: {method}')
            owners[method] = (kind, owner)
        if 'DELETE' in categories.values():
            raise ValueError('Historical deletion proposal lacks its reviewed disposition')
        gating = {m for m, c in categories.items() if c == 'GATING'}
        for target, suite, name, bucket, seconds, evidence in rows(directory / 'rc-candidate-set.tsv',
                                                                   'target class method bucket median_s evidence'):
            method = check_method(f'{target}/{suite}/{name}')
            if (not evidence or method in rc_buckets or bucket not in ALL_RC_BUCKETS
                    or not re.fullmatch(r'(0|[1-9][0-9]*)\.[0-9]', seconds)):
                raise ValueError(f'Invalid or duplicate RC candidate row: {method}')
            rc_buckets[method] = bucket
        if set(rc_buckets) != gating:
            missing = sorted(gating - set(rc_buckets))
            extra = sorted(set(rc_buckets) - gating)
            raise ValueError(f'RC candidate set does not match reviewed GATING set (missing={missing[:5]}, extra={extra[:5]})')
        rc_selected = {m for m, bucket in rc_buckets.items() if bucket in RC_BUCKETS}
        if not all(any(m.startswith(t + '/') for m in rc_selected) for t in TARGETS):
            raise ValueError('Missing RC candidate policy for a target')

        dormant_entries: list[DormantFlagEntry] = []
        dormant_path = directory / DORMANT_FILE
        if dormant_path.exists():
            seen_dormant: set[str] = set()
            for flag, target, suite, name, swift_file, container in rows(
                dormant_path, 'feature_flag target class method swift_file container',
            ):
                method = check_method(f'{target}/{suite}/{name}')
                if (
                    not IDENTIFIER.fullmatch(flag)
                    or not IDENTIFIER.fullmatch(container)
                    or not swift_file.startswith('ios/')
                    or method in seen_dormant
                ):
                    raise ValueError(f'Invalid or duplicate dormant flag entry: {flag} {method}')
                if method not in rc_buckets:
                    raise ValueError(
                        f'Dormant guarded method {method} (flag {flag}) is missing from rc-candidate-set.tsv '
                        'and cannot be deleted even while the flag is off'
                    )
                seen_dormant.add(method)
                dormant_entries.append(DormantFlagEntry(flag, method, swift_file, container))
            if not dormant_entries:
                raise ValueError(f'{DORMANT_FILE} is empty')
        elif directory.resolve() == DATA.resolve():
            raise ValueError(f'Missing required {DORMANT_FILE}')
        return cls(categories, tenths, owners, rc_buckets, tuple(dormant_entries))

    def verify_dormant_shipping_flags(
        self,
        repo_root: Path = REPO_ROOT,
        *,
        selected_rc: set[str] | None = None,
        check_swift_sources: bool = True,
    ) -> dict[str, bool]:
        """Verify shipping flags in Swift source against actual RC selection.

        - Fails closed if any flag declaration cannot be parsed unambiguously.
        - Fails closed if any dormant method was deleted from manifests or Swift
          XCTest sources (even when the flag is still ``false``).
        - When a flag is ``true``, requires every mapped method to be in
          ``selected_rc`` (defaults to ``self.rc_methods``), listing every
          missing full method ID on failure.
        """
        if not self.dormant_entries:
            raise ValueError('No dormant shipping flag entries loaded')
        effective_rc = self.rc_methods if selected_rc is None else set(selected_rc)

        by_flag: dict[tuple[str, str, str], list[str]] = {}
        for entry in self.dormant_entries:
            if entry.method not in self.rc_buckets or entry.method not in self.categories:
                raise ValueError(f'Dormant guarded method missing from manifest: {entry.method}')
            by_flag.setdefault((entry.feature_flag, entry.swift_file, entry.container), []).append(entry.method)

        if check_swift_sources:
            by_target: dict[str, set[str]] = {}
            for entry in self.dormant_entries:
                target = entry.method.split('/', 1)[0]
                if target not in by_target:
                    by_target[target] = _swift_defined_test_methods(repo_root, target)
            missing_source = sorted(
                entry.method
                for entry in self.dormant_entries
                if entry.method not in by_target[entry.method.split('/', 1)[0]]
            )
            if missing_source:
                raise ValueError(
                    'Dormant guarded XCTest method(s) deleted from Swift source '
                    f'(forbidden even while shipping flag is off): {", ".join(missing_source)}'
                )

        states: dict[str, bool] = {}
        errors: list[str] = []
        for (flag, swift_file, container), methods in sorted(by_flag.items()):
            enabled = read_swift_shipping_flag(repo_root, swift_file, container, flag)
            states[flag] = enabled
            if enabled:
                missing = sorted(m for m in methods if m not in effective_rc)
                if missing:
                    errors.append(
                        f'{container}.{flag} is enabled in {swift_file}, but {len(missing)} required RC '
                        f'method(s) are missing from the RC selection: {", ".join(missing)}'
                    )
        if errors:
            raise ValueError('; '.join(errors))
        return states

    def select(self, catalogs, pr_required, event, scope):
        if scope not in SHARDS:
            raise ValueError(f'Unknown iOS gate scope: {scope!r}')
        if event not in MODE_EVENTS[scope]:
            raise ValueError(f'Unauthorized event {event!r} for iOS gate mode {scope!r}')
        if pr_required:
            raise ValueError(f'Unexpected PR method override for {scope!r} mode')
        if set(catalogs) != set(TARGETS):
            raise ValueError('Need both compiled target catalogs')
        enabled = set()
        for target, methods in catalogs.items():
            if (not methods or len(set(methods)) != len(methods)
                    or any(check_method(m).split('/')[0] != target for m in methods)):
                raise ValueError(f'Duplicate, empty or misassigned compiled catalog: {target}')
            enabled.update(methods)
        groups = {kind: {m for m, (k, _) in self.owners.items() if k == kind}
                  for kind in ('retired', 'external', 'fixture')}
        if groups['retired'] & enabled:
            raise ValueError(f'Retired name reappeared: {sorted(groups["retired"] & enabled)}')
        unexpected = (self.categories.keys() | self.owners.keys() | self.rc_buckets.keys()) - enabled - groups['retired']
        if unexpected:
            raise ValueError(f'Reviewed or RC methods missing from compiled targets: {sorted(unexpected)}')
        unknown = enabled - self.categories.keys() - self.owners.keys()
        selected = self.rc_methods | unknown
        non_rc_active = enabled - selected - groups['external']
        # Longest estimated duration first. Break ties by number of methods so
        # the many 0.0s samples do not all incur XCTest overhead on one worker.
        shards = [[] for _ in range(SHARDS[scope])]
        loads = [0] * len(shards)
        for method in sorted(selected, key=lambda m: (-self.tenths.get(m, 10), m)):
            index = min(range(len(shards)), key=lambda i: (loads[i], len(shards[i]), i))
            shards[index].append(method)
            loads[index] += max(1, self.tenths.get(method, 10))
        if not all(shards):
            raise ValueError('Empty XCTest shard')
        return {
            'shards': shards,
            'estimated_tenths': loads,
            'rc_candidate_count': len(self.rc_methods),
            'rc_set_sha256': self.rc_set_sha256(),
            'dormant_set_sha256': self.dormant_set_sha256(),
            'unreviewed_gating': sorted(unknown),
            'non_rc_active_count': len(non_rc_active),
            'retired': sorted(groups['retired']),
            'external': sorted(groups['external']),
        }
