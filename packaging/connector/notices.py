"""Collect one deterministic set of notices for all native connector builds."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

# Ask Go for packages actually selected by the build tags. Include package-local
# notices as well as those at the supplying module root, using the replacement
# module when go.mod overrides the provider of an import path.
def packages(text: str):
    decoder = json.JSONDecoder()
    start = 0
    while start < len(text):
        if text[start].isspace():
            start += 1
            continue
        item, start = decoder.raw_decode(text, start)
        yield item

_NOTICE = re.compile(r'^(licen[cs]es?|copying|copyright|notice[s]?|unlicense|patents|authors)([._-]|$)', re.I)
_LICENSE = re.compile(r'^(licen[cs]es?|copying|unlicense)([._-]|$)', re.I)


def inventory(src: Path, targets: tuple[str, ...], go_version: str) -> dict[str, tuple[Path, set[Path]]]:
    go = Path(subprocess.check_output(['go', 'env', 'GOROOT'], cwd=src, encoding='utf-8').strip()).resolve(strict=True)
    modules: dict[str, tuple[Path, set[Path]]] = {}
    for target in targets:
        system, arch = target.split('-')
        env = dict(os.environ, GOOS='windows' if system == 'win32' else system,
                   GOARCH='amd64' if arch == 'x64' else arch)
        selected = subprocess.check_output(
            ['go', 'list', '-tags=avibe', '-deps', '-json=Dir,Module,Standard', './cmd/avibe'],
            env=env, cwd=src, encoding='utf-8',
        )
        seen_go = seen_external = False
        for package in packages(selected):
            if package.get('Standard'):
                key, root = 'Go ' + go_version, go
                seen_go = True
            else:
                item = package['Module']
                if item.get('Main'):
                    continue
                provider = item.get('Replace', item)
                key = provider['Path'] + ' ' + provider['Version']
                root = Path(provider['Dir']).resolve(strict=True)
                seen_external = True
            path = Path(package['Dir']).resolve(strict=True)
            if not path.is_relative_to(root):
                raise ValueError(f'package outside module {key}')
            old, directories = modules.setdefault(key, (root, set()))
            if old != root:
                raise ValueError(f'inconsistent module directory for {key}')
            while path not in directories:
                directories.add(path)
                if path == root:
                    break
                path = path.parent
        if not seen_go or not seen_external:
            raise ValueError(f'incomplete module list for {target}')
    return modules


def render(modules: dict[str, tuple[Path, set[Path]]]) -> bytes:
    sections = []
    for key, (root, directories) in sorted(modules.items()):
        paths = {}
        for directory in directories:
            for item in directory.iterdir():
                if not _NOTICE.match(item.name) or item.suffix.lower() in {'.go', '.sh', '.py'}:
                    continue
                if item.is_symlink():
                    raise ValueError(f'indirect notice for {key}')
                if item.is_file():
                    paths[item.relative_to(root).as_posix()] = item
                elif item.name.lower() == 'licenses':
                    for child in item.rglob('*'):
                        if child.is_symlink():
                            raise ValueError(f'indirect notice for {key}')
                        if child.is_file():
                            paths[child.relative_to(root).as_posix()] = child
        if not any(_LICENSE.match(name) or name.lower().startswith('licenses/') for name in paths):
            raise ValueError(f'missing license for {key}')
        for name, item in sorted(paths.items()):
            body = item.read_bytes().replace(b'\r\n', b'\n')
            if not body.strip() or b'\0' in body:
                raise ValueError(f'invalid notice for {key}: {name}')
            sections.append(f'\n\n--- {key} / {name} ---\n\n'.encode() + body)
    if not sections:
        raise ValueError('empty notices')
    return b''.join(sections)
