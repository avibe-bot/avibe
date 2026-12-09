"""Run the tiny Vault workload under the selected writer, not the pytest interpreter."""
import json
from pathlib import Path
import sys


def run(tree: Path, home: Path):
    sys.path.insert(0, str(tree))
    from config import paths
    from scripts import sqlite_epoch3_workload as workload
    from storage import migrations, models, resource_access_service, vault_service

    # The test harness is current; the workload, migration graph, ACL and audit
    # implementations must all belong to the selected tree (including in editable installs).
    for module in (paths, workload, migrations, models, resource_access_service, vault_service):
        assert Path(module.__file__).resolve().is_relative_to(tree), module.__name__
    assert paths.get_sqlite_state_path() == home / 'state/vibe.sqlite'
    workload.seed(home)
    before = workload.history_facts(home)
    result = workload.workload(home, 'vault', 3)
    after = workload.history_facts(home)
    return {'before': before, 'after': after, 'result': result}


if __name__ == '__main__':
    tree, home = map(Path, sys.argv[1:])
    print(json.dumps(run(tree.resolve(), home.resolve())))
