"""All five builds must ship the same linked-module attribution, including replacements."""
import importlib.util
import json
from pathlib import Path

import pytest


def test_notice_union_keeps_package_and_replacement_text_across_targets(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        'connector_notices', Path(__file__).resolve().parents[1] / 'packaging/connector/notices.py',
    )
    notices = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(notices)
    go = tmp_path / 'Go toolchain'
    (go / 'src' / 'net').mkdir(parents=True)
    (go / 'LICENSE').write_bytes(b'Standard library\r\n')
    module = tmp_path / 'module'
    (module / 'extra').mkdir(parents=True)
    (module / 'LICENSE').write_bytes(b'Module license\n')
    (module / 'extra' / 'NOTICE.txt').write_bytes(b'Windows-only package\n')
    (module / 'copyright.go').write_bytes(b'package library')
    provider = {'Path': 'example.test/replacement', 'Version': 'v2.0.1', 'Dir': str(module)}
    seen = set()

    def listing(cmd, **opts):
        if cmd == ['go', 'env', 'GOROOT']:
            return str(go)
        assert '-deps' in cmd and '-tags=avibe' in cmd
        system, arch = opts['env']['GOOS'], opts['env']['GOARCH']
        seen.add((system, arch))
        directory = module / 'extra' if system == 'windows' else module
        rows = [{'Dir': str(go / 'src/net'), 'Standard': True}, {'Module': {'Main': True}},
                {'Dir': str(directory), 'Module': {'Path': 'example.test/original', 'Replace': provider}}]
        return '\n'.join(json.dumps(row, indent=2) for row in rows) + '\n'

    monkeypatch.setattr(notices.subprocess, 'check_output', listing)
    targets = ('linux-x64', 'darwin-arm64', 'linux-arm64', 'win32-x64', 'darwin-x64')
    linked = notices.inventory(tmp_path, targets, '1.2.3')
    assert seen == {('linux', 'amd64'), ('linux', 'arm64'), ('darwin', 'amd64'), ('darwin', 'arm64'),
                    ('windows', 'amd64')}
    text = notices.render(linked)
    assert notices.render(notices.inventory(tmp_path, targets[::-1], '1.2.3')) == text
    assert b'Standard library\n' in text and b'Windows-only package' in text and text.count(b'Module license') == 1
    assert b'example.test/replacement v2.0.1 / extra/NOTICE.txt' in text and b'package library' not in text
    assert b'original' not in text and str(tmp_path).encode() not in text
    (module / 'LICENSE').unlink()
    with pytest.raises(ValueError, match='missing license'):
        notices.render(linked)
