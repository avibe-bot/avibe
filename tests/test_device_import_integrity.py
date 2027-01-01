"""Catch stale imports even inside handlers that intentionally isolate failures."""
import ast
import importlib.util
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
# Include whole deleted modules: a new import from either must fail this test.
REMOVED_FROM = frozenset({
    'vibe.device_update_hold', 'vibe.docker_start', 'vibe.device_cutover_handoff',
    'core.update_checker', 'storage.device_legacy_notice', 'vibe.device_quiet_home',
    'vibe.device_start_messages',
})


def sources():
    # Use the repository inventory rather than walking into venvs and build output.
    listing = subprocess.check_output(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z', '--', '*.py'], cwd=ROOT)
    return sorted({ROOT / os.fsdecode(p) for p in listing.split(b'\0') if p and (ROOT / os.fsdecode(p)).is_file()})


def test_imports_from_changed_modules_still_exist():
    import importlib

    errors = []
    removed_leaves = tuple(module.rsplit('.', 1)[-1].encode('ascii') for module in REMOVED_FROM)
    for path in sources():
        raw = path.read_bytes()
        if not any(leaf in raw for leaf in removed_leaves):
            continue
        rel = path.relative_to(ROOT)
        for node in ast.walk(ast.parse(raw, filename=str(rel))):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ''
                if node.level:
                    parent = '.'.join(rel.parent.parts)
                    if not parent:
                        continue
                    module = importlib.util.resolve_name('.' * node.level + module, parent)
                imports = [(module, item.name) for item in node.names]
            elif isinstance(node, ast.Import):
                imports = [(item.name, None) for item in node.names]
            else:
                continue
            for module, name in imports:
                qualified = module + '.' + name if name else module
                if qualified in REMOVED_FROM and importlib.util.find_spec(qualified) is None:
                    errors.append(f'{rel}:{node.lineno}: missing {qualified}')
                elif module in REMOVED_FROM:
                    if importlib.util.find_spec(module) is None or (name not in {None, '*'} and not hasattr(importlib.import_module(module), name)):
                        errors.append(f'{rel}:{node.lineno}: missing {qualified}')
    assert not errors, '\n'.join(errors)


def test_backend_libraries_import_in_an_isolated_process(tmp_path):
    import json

    # The CLI entry and Alembic runtime are not library initialization. In
    # particular env.py runs migrations; release-guard owns that proof.
    nonlibraries = {'vibe/__main__.py', 'storage/alembic/env.py'}
    modules = []
    for path in sources():
        rel = path.relative_to(ROOT)
        if rel.parts[0] not in {'vibe', 'core', 'storage'} or rel.as_posix() in nonlibraries:
            continue
        parts = rel.with_suffix('').parts
        modules.append('.'.join(parts[:-1] if parts[-1] == '__init__' else parts))
    env = {k: v for k, v in os.environ.items() if k in {'PATH', 'SystemRoot', 'SYSTEMROOT', 'WINDIR', 'LANG'}}
    env.update({k: str(tmp_path / k) for k in ('AVIBE_HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME')})
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))
    probe = ('import importlib,json,sys; sys.path.insert(0,sys.argv[1]); '
             'modules=json.load(sys.stdin); [importlib.import_module(m) for m in modules]')
    subprocess.run([sys.executable, '-IB', '-c', probe, str(ROOT)], input=json.dumps(modules), text=True,
                   cwd=tmp_path, env=env, check=True, timeout=120)
