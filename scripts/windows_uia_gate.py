"""Stage 2 Windows admission. No publishing, installer execution or fixture switch here."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
from runpy import run_path
import subprocess
import urllib.error
import urllib.request

release = run_path(str(Path(__file__).with_name('desktop_release.py')))
TARGET = 'x86_64-pc-windows-msvc'
MANIFEST = f'desktop-update-{TARGET}.json'
REPO = 'avibe-bot/avibe'
ROWS = ('ask_once', 'yes_cmd_and_powershell', 'not_now_ends', 'failed_completion_keeps_script_running',
        'stop_system_tray', 'uninstall_keeps_desktop_running')


def installer(tag: str) -> str:
    return f"Avibe_{release['desktop_version_from_tag'](tag)}_{TARGET}.exe"


def append(key: str, text: str) -> None:
    with Path(os.environ[key]).open('a', encoding='utf-8') as stream:
        print(text, file=stream)


def check_package(command: str, tag: str) -> None:
    path = Path(os.environ['PACKAGE_DIR']) / installer(tag)
    pin = os.environ['INSTALLER_SHA256']
    if not re.fullmatch('[0-9a-f]{64}', pin) or path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError('Missing signed Windows installer or signing digest')
    if release['digest'](path) != pin:
        raise ValueError('Windows installer differs from signed bytes')
    if command == 'admit':
        if os.environ['TESTED_SHA256'] != pin:
            raise ValueError('No matching green UIA proof for attach')
        append('GITHUB_STEP_SUMMARY', f'Windows attach: `{tag}` SHA-256 `{pin}` matches signing and UIA.')
        return
    result = Path(os.environ['RESULT_PATH'])
    if command == 'prepare':
        if result.exists() or result.is_symlink():
            raise ValueError('Stale UIA result')
        append('GITHUB_STEP_SUMMARY', f'Windows UIA: `{tag}` SHA-256 `{pin}`')
        append('GITHUB_OUTPUT', f'installer={path.resolve()}')
        return
    data = release['read_evidence'](result)  # rejects duplicate keys, symlinks and non-objects
    if set(data) != {'tag', 'sha256', 'rows'} or data['tag'] != tag or data['sha256'] != pin:
        raise ValueError('Unbound Windows UIA evidence')
    rows = data['rows']
    if not isinstance(rows, dict) or set(rows) != set(ROWS) or not all(rows[key] is True for key in ROWS):
        raise ValueError('Windows UIA requires exactly six passing rows')
    append('GITHUB_STEP_SUMMARY', '\n'.join(f'- PASS `{row}`' for row in ROWS))
    append('GITHUB_OUTPUT', f'tested_sha256={pin}')


def _mirror_request(path: str, method: str) -> urllib.request.Request:
    # Cloudflare rejects the default Python-urllib agent for both GET and HEAD.
    return urllib.request.Request(f'https://dl.avibe.bot/{path}', method=method,
                                  headers={'User-Agent': 'avibe-windows-uia-gate/1'})


def _mirror(path: str) -> bytes:
    with urllib.request.urlopen(_mirror_request(path, 'GET'), timeout=30) as response:
        return response.read()


def _require_no_mirror_object(tag: str) -> None:
    # An unindexed public object would still be a usable download URL.
    request = _mirror_request(f'releases/{tag}/{installer(tag)}', 'HEAD')
    try:
        with urllib.request.urlopen(request, timeout=30):
            raise ValueError('Windows installer already downloadable from the mirror')
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise


def _signed_manifest(path: str) -> dict:
    raw = _mirror(path)
    verify = run_path(str(Path(__file__).with_name('desktop_sums_verify.py')))['verify_minisign']
    verify(raw, _mirror(path + '.sig').decode('ascii').strip(), release['PINNED_KEY'].read_text().strip())
    return json.loads(raw)


def verify_withheld(tag: str, github: list, index: dict, fetch) -> str:
    """Match Channel::latest_for_target: Test includes stable; only complete sets compete."""
    def require_absent(assets):
        if any(TARGET in asset['name'] or asset['name'].lower().endswith('.exe') for asset in assets):
            raise ValueError('Candidate Windows assets already public')

    require_absent(github)
    if index['schema_version'] != 1 or index['repository'] != REPO:
        raise ValueError('Unexpected mirror index')
    eligible = {}
    for item in index['releases']:
        name = item['tag']
        if name == tag:
            require_absent(item['assets'])
            continue
        rc = item['prerelease']
        if rc and not tag.startswith('gh-v'):
            continue
        match = release['RC_TAG' if rc else 'STABLE_TAG'].fullmatch(name)
        if not match:
            continue
        assets = {asset['name']: asset for asset in item['assets']}
        if {MANIFEST, MANIFEST + '.sig', installer(name)} <= assets.keys():
            version = tuple(map(int, match.groups()))
            key = (*version[:3], not rc, *version[3:])
            if key in eligible or len(assets) != len(item['assets']):
                raise ValueError('Ambiguous Windows update set')
            eligible[key] = name, assets[installer(name)]['sha256']
    if not eligible:
        raise ValueError('No previous Windows manifest to verify')
    previous, digest = eligible[max(eligible)]
    manifest = fetch(f'releases/{previous}/{MANIFEST}')
    payload = manifest['platforms']['windows-x86_64']
    url = f'https://github.com/{REPO}/releases/download/{previous}/{installer(previous)}'
    if (manifest['tag'] != previous or manifest['target'] != TARGET or payload['url'] != url
            or not re.fullmatch('[0-9a-f]{64}', digest) or payload['sha256'] != digest):
        raise ValueError('Previous Windows manifest and index differ')
    return (f'Windows withheld for `{tag}`: absent from GitHub assets and dl.avibe.bot index. '
            f'Signed updater manifest still points to `{previous}/{installer(previous)}` SHA-256 `{digest}`.')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['prepare', 'validate', 'admit', 'withheld'])
    command = parser.parse_args().command
    tag = os.environ['RELEASE_TAG']
    if command != 'withheld':
        check_package(command, tag)
        return
    installer(tag)  # Validate before passing a tag to gh or the run summary.
    try:
        assets = json.loads(subprocess.check_output(['gh', 'release', 'view', tag, '--repo', REPO, '--json', 'assets']))
        summary = verify_withheld(tag, assets['assets'], json.loads(_mirror('index/releases.json')), _signed_manifest)
        _require_no_mirror_object(tag)
        summary += ' Direct mirror installer URL: HTTP 404.'
    except Exception:
        append('GITHUB_STEP_SUMMARY', f'**Windows withholding NOT verified for `{tag}`. Inspect release and mirror.**')
        raise
    append('GITHUB_STEP_SUMMARY', summary)


if __name__ == '__main__':
    main()
