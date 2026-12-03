"""Plan disjoint iOS XCTest assignments from compiled methods, never source counts."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
import re

from scripts import ci_native_pr_tests as native

DATA = Path(__file__).resolve().parents[1] / 'ci'
TARGETS = tuple(native.SCHEMES)
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SHARDS = {'gate': 3, 'nightly': 4}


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


@dataclass
class Policy:
    categories: dict[str, str]
    tenths: dict[str, int]
    owners: dict[str, tuple[str, str]]

    @classmethod
    def load(cls, directory=DATA):
        categories, tenths, owners = {}, {}, {}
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
        if not all(any(c == 'GATING' and m.startswith(t + '/') for m, c in categories.items()) for t in TARGETS):
            raise ValueError('Missing gate policy for a target')
        return cls(categories, tenths, owners)

    def select(self, catalogs, pr_required, event, scope):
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
        unexpected = (self.categories.keys() | self.owners.keys()) - enabled - groups['retired']
        if unexpected:
            raise ValueError(f'Reviewed methods missing from compiled targets: {sorted(unexpected)}')
        unknown = enabled - self.categories.keys() - self.owners.keys()
        selected = ({m for m, c in self.categories.items() if c == 'GATING'} | unknown)
        if scope == 'nightly':
            if event not in {'schedule', 'workflow_dispatch'}:
                raise ValueError('Nightly selection is not a push/PR gate')
            selected = enabled - groups['external']  # Includes retained App assembly checks and opt-in fixtures.
        if event == 'pull_request':
            required = set(pr_required) | native.CONTRACTS
            if required - enabled:
                raise ValueError(f'Required PR methods unavailable: {sorted(required - enabled)}')
            selected |= required - groups['external']
        elif pr_required:
            raise ValueError('Unexpected PR selection for non-PR run')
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
        return {'shards': shards, 'estimated_tenths': loads, 'unreviewed_gating': sorted(unknown),
                'retired': sorted(groups['retired']),
                'external': sorted(groups['external'])}
