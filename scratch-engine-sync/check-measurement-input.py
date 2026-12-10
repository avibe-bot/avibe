"""Fail closed on unfrozen or mis-bound measurement input; never create a manifest."""
import hashlib
import json
import re
import sys
from pathlib import Path


BASE = Path('patches/model-hub-engine-candidates/model-hub-engine-v8.1.12-2/model-hub-engine-manifest.json')
BASE_SHA = 'a86dbc79f277bd9a8edfe6390f7a4709c7414dea92015f28e287136a5ac31f92'
PRE_GROUPING = '817d80d874e778ed83fabffa8a69574f931796f5'
SOURCE_REPO = 'avibe-bot/CLIProxyAPI'
SHA = re.compile(r'[0-9a-f]{40}')
HASH = re.compile(r'[0-9a-f]{64}')
PLATFORMS = {'darwin-arm64': 'darwin_aarch64.tar.gz', 'darwin-x64': 'darwin_amd64.tar.gz',
             'linux-amd64': 'linux_amd64.tar.gz', 'linux-arm64': 'linux_aarch64.tar.gz',
             'windows-amd64': 'windows_amd64.tar.gz', 'windows-arm64': 'windows_aarch64.tar.gz'}


def check(path: Path, measured: Path | None):
    assert hashlib.sha256(BASE.read_bytes()).hexdigest() == BASE_SHA
    original = json.loads(BASE.read_bytes())
    manifest = json.loads(path.read_bytes())
    source = manifest['source_sha']
    assert SHA.fullmatch(source) and source not in {PRE_GROUPING, original['source_sha']}, 'not the grouping freeze'
    assert manifest['source'] == SOURCE_REPO and manifest['source_url'] == f'https://github.com/{SOURCE_REPO}/tree/{source}'
    version = manifest['version']
    assert version == manifest['release_tag'] and re.fullmatch(r'v\d+\.\d+\.\d+', version)
    number = manifest['asset_release_tag']
    assert re.fullmatch(rf'model-hub-engine-{re.escape(version)}-[1-9]\d*', number)
    assert number != original['asset_release_tag']
    patch = manifest['build']['patches']
    assert len(patch) == 7 and patch[:6] == original['build']['patches'][:6]
    assert patch[6]['path'] == f'patches/model-hub-cpa-{version}/claude-retry-headers-on-error-responses.patch'
    for item in patch:
        assert HASH.fullmatch(item['sha256']) and hashlib.sha256(Path(item['path']).read_bytes()).hexdigest() == item['sha256']
    assert re.fullmatch(r'go\d+\.\d+\.\d+', manifest['build']['go_version'])
    right_urls = {plat: f'https://github.com/avibe-bot/avibe/releases/download/{number}/CLIProxyAPI_{version[1:]}_{suffix}'
                  for plat, suffix in PLATFORMS.items()}
    assets = manifest['assets']
    assert len(assets) == 6 and {x['platform']: x['url'] for x in assets} == right_urls
    assert all(set(row) == {'platform', 'url'} for row in assets), 'input must not carry placeholder digests'
    if measured:
        pin = json.loads(measured.read_bytes())
        keys = ('source', 'source_sha', 'source_url', 'version', 'release_tag', 'asset_release_tag', 'build')
        assert all(pin[key] == manifest[key] for key in keys), 'measured manifest is bound to different inputs'
        assert len(pin['assets']) == 6 and {x['platform']: x['url'] for x in pin['assets']} == right_urls
        for row in pin['assets']:
            assert row['size_bytes'] > 0 and HASH.fullmatch(row['binary_sha256']) and HASH.fullmatch(row['sha256'])


if __name__ == '__main__':
    check(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) == 3 else None)
