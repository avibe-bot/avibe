"""The one-off move must remain a gated dispatch; canaries alone can't detect YAML privilege drift."""
import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_one_off_secret_move_workflow():
    raw = (ROOT / '.github/workflows/secret-move-once.yml').read_text()
    workflow = yaml.load(raw, Loader=yaml.BaseLoader)  # YAML 1.1 otherwise reads `on` as true.
    assert workflow['on'] == 'workflow_dispatch'
    assert workflow['permissions'] == {}
    assert workflow['concurrency'] == {'group': 'secret-move-once', 'cancel-in-progress': 'false'}
    assert set(workflow['jobs']) == {'move'}
    job = workflow['jobs']['move']
    assert job['environment'] == 'secret-move'
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['timeout-minutes'] == '5'
    assert job['if'].split(' && ') == ["github.repository == 'avibe-bot/avibe'", "github.ref == 'refs/heads/master'",
                                       "github.actor == 'cyhhao'", "github.actor_id == '5381613'", "github.run_attempt == '1'"]
    checkout, install, encrypt = job['steps']
    assert re.fullmatch(r'actions/checkout@[0-9a-f]{40}', checkout['uses'])
    assert checkout['with']['ref'] == '${{ github.sha }}'
    assert checkout['with']['persist-credentials'] == 'false'
    assert all('env' not in section for section in (workflow, job, checkout, install))
    assert '--require-hashes' in install['run'] and '--only-binary=:all:' in install['run']
    assert 'set +x' in encrypt['run'] and 'python" -I scripts/secret_move_once/move.py' in encrypt['run']
    names = set('''R2_ACCESS_KEY_ID R2_ACCOUNT_ID R2_SECRET_ACCESS_KEY IOS_DISTRIBUTION_P12_BASE64
        IOS_DISTRIBUTION_P12_PASSWORD IOS_APP_STORE_PROFILE_BASE64 IOS_NOTIFICATION_SERVICE_PROFILE_BASE64
        IOS_LIVE_ACTIVITY_PROFILE_BASE64 IOS_APPLE_TEAM_ID IOS_APP_STORE_CONNECT_KEY_ID IOS_APP_STORE_CONNECT_ISSUER_ID
        IOS_APP_STORE_CONNECT_PRIVATE_KEY SECRET_MOVE_WRAP_KEY'''.split())
    env = encrypt['env']
    assert env['RECIPIENT_KEY_ID'] == '3380204578043523366'
    assert sorted(re.findall(r'secrets\.([A-Z0-9_]+)', raw)) == sorted(names)
    assert set(env) == names | {'MIRROR_PUBLIC_KEY', 'IOS_PUBLIC_KEY', 'RECIPIENT_KEY_ID'}
    for name in names:
        assert env[name] == '${{ secrets.' + name + ' }}'
    assert not re.search(r'\bsecrets\s*[:\[]|tojson\s*\(', raw, re.I)
