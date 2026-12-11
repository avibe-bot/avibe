"""Compare paired fresh captures; no volatile-path exceptions or payload normalization."""
import json
import sys
from pathlib import Path

# Reuse the typed leaf differ (missing/null/type/value are not interchangeable).
mod = __import__('ordinary-evidence')


def load(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def split_wire(row):
    out = {}
    for i, turn in enumerate(row['turns'], 1):
        out[f'{i}/downstream'] = turn.pop('downstream_body_bytes')
        for j, req in enumerate(turn['requests'], 1):
            out[f'{i}/peer/{j}'] = req.pop('peer_body_bytes')
    return out


def changes(a, b):
    return [{'path': p or '/', 'reason': reason,
             'base': 'missing' if x is mod.ABSENT else 'null' if x is None else mod.digest(x),
             'rc': 'missing' if y is mod.ABSENT else 'null' if y is None else mod.digest(y)}
            for p, reason, x, y in mod.difference(a, b)]


def body_pairs(a, b):
    common = sorted(a.keys() & b.keys())
    return {'equal': sum(a[k] == b[k] for k in common), 'unequal': sum(a[k] != b[k] for k in common),
            'unpaired': sorted(a.keys() ^ b.keys()),
            'all_pairs': {k: {'base': a[k], 'rc': b[k], 'equal': a[k] == b[k]} for k in common}}


def effort_rows(path):
    data = [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []
    rows = {}
    for row in data:
        if row['type'] == 'inference':
            key = (row['snapshot_fixture'], row['saved_id'], row['effort_on_wire'])
            assert key not in rows
            rows[key] = row
    return data, rows


def main(root):
    e = root / 'evidence'
    routes = [{f.stem: load(f) for f in (root / s / 'rows').glob('*.json')} for s in ('base', 'rc')]
    common = sorted(routes[0].keys() & routes[1].keys())
    ordinary = {}
    for name in common:
        one, two = (x[name] for x in routes)
        bw, rw = split_wire(one), split_wire(two)
        ordinary[name] = {'typed_diffs': changes(one, two), 'bytes': body_pairs(bw, rw),
                          'egress': [[{'path': req['path'], 'query': req['query'], 'body_model': req['body'].get('model'),
                                       'nested_model': (req['body'].get('request') or {}).get('model'),
                                       'credential': req['headers']['credential']} for turn in side['turns']
                                      for req in turn['requests']] for side in (one, two)]}
    notes = [load(e / f'{s}-neutral-notes.json') for s in ('base', 'rc')]
    joined_wire = [{f'{case}/{i}': v for case, row in n.items() if case.startswith('joined_')
                    for i, v in enumerate(row['peer_wire'], 1)} for n in notes]
    picker_wire = [{f'{account}/{version}': v for account, row in n.get('picker', {}).get('list_body_bytes', {}).items()
                    for version, v in row.items() if v is not None} for n in notes]
    base_eff, rc_eff = [effort_rows(e / f'{s}-effort.jsonl') for s in ('base', 'rc')]
    phases = []
    eff_coverage = True
    for records, rows in (base_eff, rc_eff):
        snapshots = [(r['snapshot_fixture'], r['phase']) for r in records if r['type'] == 'readiness']
        phases.append(snapshots)
        levels = ('low', 'medium', 'high', 'xhigh')
        keys = {('complete', f'fixture-alpha/gemini-effort-fixture-{t}', effort)
                for t in levels for effort in (*levels, None)}
        keys.update({('complete', 'fixture-alpha/gemini-independent-fixture', 'high'),
                     ('unavailable', 'fixture-alpha/gemini-effort-fixture-low', 'high')})
        eff_coverage &= rows.keys() == keys and snapshots == [('complete', 'matrix'), ('unavailable', 'missing')] and all(
            row['result'] == 'as_expected' and not row['unexpected_calls'] and row['discovery_delta'] == 0 and
            row['snapshot_observed'] == state and row['serialized_chat']['model'] == saved and
            row['effort_key_present'] == ('reasoning_effort' in row['serialized_chat']) == (effort is not None)
            for (state, saved, effort), row in rows.items())
    effort_wire = [{f'{state}/{saved}/{effort}/{kind}': v for (state, saved, effort), r in rows.items()
                    for kind, v in [('downstream', r['downstream_body_bytes']), *[(f'peer/{i}', a.get('peer_body_bytes'))
                                       for i, a in enumerate(r['attempts'], 1)]] if v is not None}
                   for _, rows in (base_eff, rc_eff)]
    summary = {'ordinary_typed_and_body': ordinary, 'ordinary_missing_pair': sorted(routes[0].keys() ^ routes[1].keys()),
               'joined_peer_body': body_pairs(*joined_wire), 'picker_list_body': body_pairs(*picker_wire),
               'effort_body': body_pairs(*effort_wire), 'effort_phases': phases, 'effort_expected_coverage': eff_coverage}
    (e / 'paired-redacted.json').write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n')
    return int(not (len(common) == 23 and eff_coverage and len(joined_wire[0]) == len(joined_wire[1]) == 12 and
                    len(picker_wire[0]) == len(picker_wire[1]) == 4))


if __name__ == '__main__':
    raise SystemExit(main(Path(sys.argv[1])))
