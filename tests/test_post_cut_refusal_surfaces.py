"""CLI and Web UI surfaces report ServiceUpdatePending consistently on a held cut parent."""
import json
import sys

import pytest

from config import paths
from scripts.migration_release_openers import seed_released_binding
from storage import importer
from storage.db import dispose_cached_sqlite_engines
from storage.migrations import ServiceUpdatePending
from tests.fixtures.post_cut_graph import successor  # noqa: F401
from tests.test_post_cut_openers import EN, PARENT, ZH, _released_parent, _stamp
from tests.ui_server_test_helpers import csrf_headers

pytestmark = pytest.mark.no_sqlite_template

EXPECTED_CLI_PAYLOAD = {
    'schema_version': 1,
    'ok': False,
    'kind': 'error',
    'code': 'service_update_pending',
    'error': EN,
    'execution': 'not_executed',
}

CLI_COMMANDS = [
    ['vibe', 'task', 'list', '--global'],
    ['vibe', 'task', 'show', 'tsk_missing'],
    ['vibe', 'watch', 'list', '--global'],
    ['vibe', 'watch', 'show', 'wat_missing'],
    ['vibe', 'data', 'retention', '--json'],
    ['vibe', 'device', 'list'],
]

CONTROL_CLI_COMMANDS = [
    ['vibe', 'task', 'list', '--global'],
    ['vibe', 'watch', 'list', '--global'],
    ['vibe', 'data', 'retention', '--json'],
    ['vibe', 'device', 'list'],
]


def _seed_released_home(tmp_path):
    _released_parent(tmp_path)
    needs_schema = seed_released_binding(paths.get_sqlite_state_path())
    importer.reset_ensured_sqlite_state()
    dispose_cached_sqlite_engines()
    return needs_schema


def _run_cli(monkeypatch, capsys, argv):
    from vibe import cli

    capsys.readouterr()
    monkeypatch.setattr(sys, 'argv', argv)
    with pytest.raises(SystemExit) as outcome:
        cli.main()
    captured = capsys.readouterr()
    return outcome.value.code, captured.out, captured.err


def test_cli_surfaces_report_service_update_pending(tmp_path, monkeypatch, successor, capsys):
    _seed_released_home(tmp_path)
    successor()
    before = paths.get_sqlite_state_path().read_bytes()

    for argv in CLI_COMMANDS:
        importer.reset_ensured_sqlite_state()
        dispose_cached_sqlite_engines()
        code, out, err = _run_cli(monkeypatch, capsys, argv)
        assert code == 1, (argv, out, err)
        assert out == '', (argv, out)
        assert 'Traceback' not in err, (argv, err)
        assert 'It did not go through' not in err, (argv, err)
        assert json.loads(err) == EXPECTED_CLI_PAYLOAD, (argv, err)

    assert _stamp() == PARENT and paths.get_sqlite_state_path().read_bytes() == before


def test_page_routes_report_service_update_pending(tmp_path, successor):
    from vibe import ui_server

    _seed_released_home(tmp_path)
    successor()
    before = paths.get_sqlite_state_path().read_bytes()
    client = ui_server.app.test_client()

    for lang, text in [('en', EN), ('zh-CN', ZH)]:
        importer.reset_ensured_sqlite_state()
        dispose_cached_sqlite_engines()
        ordinary = client.get('/api/dock', headers={'Accept-Language': lang})
        assert ordinary.status_code == 409, ordinary.get_json()
        assert ordinary.get_json()['error'] == {'code': 'service_update_pending', 'message': text}

        importer.reset_ensured_sqlite_state()
        dispose_cached_sqlite_engines()
        headers = {**csrf_headers(client), 'Accept-Language': lang}
        reraised = client.post(
            '/api/show-pages/ses_missing/icon',
            files={'file': ('logo.svg', b'<svg/>', 'image/svg+xml')},
            headers=headers,
        )
        assert reraised.status_code == 409, reraised.get_json()
        assert reraised.get_json()['error'] == {'code': 'service_update_pending', 'message': text}

    with pytest.raises(ServiceUpdatePending):
        ui_server._permissions_error_response(ServiceUpdatePending())

    assert _stamp() == PARENT and paths.get_sqlite_state_path().read_bytes() == before


def test_control_without_successor_has_no_service_update_pending(tmp_path, monkeypatch, capsys):
    from vibe import ui_server

    needs_schema = _seed_released_home(tmp_path)
    if needs_schema:
        pytest.skip('Shipped head already requires post-cut schema beyond v3.2.11')

    for argv in CONTROL_CLI_COMMANDS:
        importer.reset_ensured_sqlite_state()
        dispose_cached_sqlite_engines()
        code, out, err = _run_cli(monkeypatch, capsys, argv)
        assert code == 0, (argv, out, err)
        combined = out + err
        assert 'service_update_pending' not in combined, (argv, combined)
        assert EN not in combined and ZH not in combined, (argv, combined)

    client = ui_server.app.test_client()
    ordinary = client.get('/api/dock', headers={'Accept-Language': 'en'})
    assert ordinary.status_code == 200, ordinary.get_json()
    assert 'service_update_pending' not in json.dumps(ordinary.get_json())
    assert EN not in json.dumps(ordinary.get_json())

    reraised = client.post(
        '/api/show-pages/ses_missing/icon',
        files={'file': ('logo.svg', b'<svg/>', 'image/svg+xml')},
        headers={**csrf_headers(client), 'Accept-Language': 'en'},
    )
    assert reraised.status_code == 404, reraised.get_json()
    assert reraised.get_json()['error']['code'] == 'show_page_not_found'
    assert EN not in json.dumps(reraised.get_json())

    assert _stamp() == PARENT
