"""Collect the released tests' scenario inventory without requiring an absolute pass.

Run in the released wheel's harness, with that harness on PYTHONPATH. The
qualification comparator separately judges the two original JUnit reports.
"""

import json
import sys
from pathlib import Path


def scenario_inventory(root: Path, junit: Path, workflow: Path) -> dict[str, list[str]]:
    from scripts import ci_scenario_evidence as released

    if released.REPO_ROOT.resolve() != root.resolve():
        raise ValueError('scenario collection must use the released harness')
    commands = released.release_pytest_commands(workflow)
    if len(commands) != 1:
        raise ValueError('expected exactly one released pytest selection')
    collected = released._collect_release(commands[0], root)
    selected = released._selected_evidence(collected, released.SCENARIO_ROOT)
    if not selected:
        raise ValueError('no covered scenario cases selected')
    outcomes = released.read_release_report(junit, root)
    missing = set(collected) - outcomes.keys()
    if missing:
        raise ValueError('selected cases absent from JUnit: ' + ', '.join(sorted(missing)))
    return {citation: sorted(cases) for citation, cases in selected.items()}


if __name__ == '__main__':
    junit, workflow, output = map(Path, sys.argv[1:])
    inventory = scenario_inventory(Path.cwd(), junit, workflow)
    output.write_text(json.dumps(inventory, sort_keys=True) + '\n', encoding='utf-8')
