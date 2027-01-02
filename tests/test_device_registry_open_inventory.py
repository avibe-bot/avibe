"""Inventory the direct SQLite writers in the shipped Python runtime (not fixture scripts).

This is a source regression tripwire, not a verifier of arbitrary Python. Physical
file/transaction tests cover the policy behind each live-registry adapter.
"""
import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (file, enclosing function, API, first argument). Keep private/staging cases
# specific to the target expression: the very same helper once opened LIVE main.
SITES = {
    # Normal, optional no-wait and Alembic factories. Physical checkout is tested separately.
    ('storage/db.py', '_create_sqlite_engine', 'engine', 'url'),
    ('storage/db.py', 'try_admitted_sqlite_writer', 'engine', "URL.create('sqlite', database=path.as_uri(), query={'mode': 'rw', 'uri': 'true'})"),
    ('storage/alembic/env.py', 'run_migrations_online', 'engine', 'config.get_section(config.config_ini_section, {})'),
    # Bound DBAPI delegates. Unbound alternatives at the next three sites preserve OFF only.
    # Post-schema home relocation opens only the existing, bound registry in this home.
    ('storage/db.py', 'prepared_home_writer', 'bound', 'sqlite3.connect'),
    ('storage/db.py', 'prepared_home_writer', 'engine', "'sqlite://'"),
    ('storage/db.py', 'open_bound', 'bound', 'dialect.connect'),
    ('storage/device_cutover_admission.py', '_open_registry', 'bound', 'sqlite3.connect'),
    # Legacy paired carry-over records its completion signature on the bound main registry.
    ('storage/device_legacy_attach.py', '_open_bound_writer', 'bound', 'sqlite3.connect'),
    # Empty-move publication reopens the migration-bound, already existing main.
    ('storage/device_empty_move.py', 'finish_empty', 'bound', 'sqlite3.connect'),
    ('storage/migrations.py', '_open_existing_for_write', 'bound', 'sqlite3.connect'),
    ('storage/migrations.py', '_open_existing_for_write', 'sqlite', 'path'),
    ('storage/backups.py', '_try_clone_sqlite_snapshot', 'bound', 'sqlite3.connect'),
    ('storage/backups.py', '_try_clone_sqlite_snapshot', 'sqlite', "f'{source_path.as_uri()}?mode=rw'"),
    # Retention checks the live main with an existing-only writer; query_only is set after open.
    ('storage/backups.py', '_startup_sqlite_limit', 'bound', 'sqlite3.connect'),
    ('storage/mobile_read_proof.py', '_registry', 'bound', 'sqlite3.connect'),
    ('storage/mobile_read_proof.py', '_registry', 'sqlite', "path.as_uri() + ('?mode=rw' if writer else '?mode=ro')"),
    # The day's clone: the write transaction keeps other writers out and is rolled back; the second opens the clone.
    ('storage/daily_backup.py', 'clone_live_database', 'bound', 'sqlite3.connect'),
    ('storage/daily_backup.py', 'clone_live_database', 'sqlite', 'staged'),
    # Private store and owned backup/initialization destinations, NOT the live main.
    ('storage/mobile_store.py', 'transaction', 'sqlite', "self.path.absolute().as_uri() + '?mode=rw'"),
    ('storage/source_filter_log.py', '_transaction', 'sqlite', "path.absolute().as_uri() + '?mode=rw'"),
    ('storage/backups.py', '_create_sqlite_migration_backup_locked', 'sqlite', 'temp_db'),
    ('storage/backups.py', '_restore_sqlite_backup_locked', 'sqlite', 'staged'),
    # DELETE journal recovery on the existing physical cold sibling under the pair lock, never main.
    ('storage/archive_backup.py', '_recover_journal', 'sqlite', "cold.as_uri() + '?mode=rw'"),
    ('storage/archive_backup.py', 'capture', 'sqlite', 'cold_copy (not URI)'),
    ('storage/archive_backup.py', 'stage', 'sqlite', 'restored (not URI)'),
    # Only the private staged copy, never the published daily companion or registry.
    ('storage/archive_startup.py', '_prune_staged', 'sqlite', "staged.as_uri() + '?mode=rw'"),
    # Offline maintenance is migration- and pair-locked. The main must exist and be bound.
    ('storage/archive_restore.py', 'registry_writer', 'bound', 'sqlite3.connect'),
    ('storage/archive_restore.py', 'restore', 'bound', 'sqlite3.connect'),
    ('storage/archive_mover.py', '_cold_writer', 'sqlite', "path.as_uri() + '?mode=rw'"),
    # Existing-only sibling under the pair lock after the registry durability fence.
    ('storage/archive_writes.py', 'collect', 'sqlite', "path.as_uri() + '?mode=rw'"),
    ('vibe/device_cutover_handoff.py', '_marker_writer', 'bound', 'sqlite3.connect'),
    ('storage/device_cutover.py', '_connect', 'sqlite', "path.as_uri() + '?mode=' + mode"),
    ('storage/device_cutover.py', '_private_input', 'cutover-rw', 'path'),
    ('storage/device_cutover.py', '_capture', 'cutover-rw', 'target'),
    ('storage/device_cutover.py', 'mobile_store', 'cutover-rw', 'staged'),
    # Static relocation report: the creator opens only a mode=ro&immutable=1 snapshot.
    ('storage/home_relocation_report.py', '_inspect', 'engine', "'sqlite://'"),
    # Our own copy of the public key list, mail-key-list-<slot>.db: never the main, and named by no setting. The first page
    # makes it, reading only opens what is there. Everything in it is public and can be fetched again.
    ('core/mail_key_file.py', '_open', 'sqlite', "self.path.absolute().as_uri() + ('?mode=rwc' if write else '?mode=rw')"),
    # Dynamic URI choices: require the inspected read-only or in-memory expression.
    ('storage/migration_space.py', 'plan_space', 'sqlite', "f'{source.as_uri()}?mode=ro' if coordinated else ':memory:'"),
    ('storage/device_legacy_cut.py', 'readonly', 'sqlite', "path.as_uri() + '?mode=ro' + ('&immutable=1' if immutable else '')"),
}


def inventory(file, text):
    if not any(token in text for token in ('sqlite', 'sqlalchemy', 'open_writer')):
        return []
    tree = ast.parse(text)
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.asname:
                    names[item.asname] = item.name
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                names[item.asname or item.name] = f'{node.module}.{item.name}'
    def resolve(expr):
        base, sep, tail = expr.partition('.')
        return names.get(base, base) + sep + tail

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
            value = resolve(ast.unparse(node.value))
            if value.startswith(('sqlite3.', 'sqlalchemy.', 'pysqlite3.', 'aiosqlite.')):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names[target.id] = value
    found = []

    class Visitor(ast.NodeVisitor):
        scope = None

        def visit_FunctionDef(self, node):
            prev, self.scope = self.scope, node
            self.generic_visit(node)
            self.scope = prev

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            self.generic_visit(node)
            func = ast.unparse(node.func)
            qualified = resolve(func)
            leaf = qualified.rsplit('.', 1)[-1]
            if leaf == 'connect' and qualified.startswith(('sqlite3.', 'pysqlite3.', 'aiosqlite.')):
                kind = 'sqlite'
            elif leaf in ('create_engine', 'engine_from_config', 'create_async_engine') and qualified.startswith('sqlalchemy.'):
                kind = 'engine'
            elif func.endswith('.open_writer'):
                kind = 'bound'
            elif file == 'storage/device_cutover.py' and func == '_connect':
                if len(node.args) == 2 and ast.unparse(node.args[1]) == "'ro'":
                    return
                kind = 'cutover-rw'
            else:
                return
            arg = node.args[0] if node.args else None
            if kind == 'sqlite' and isinstance(arg, ast.Name) and arg.id in ('uri', 'database') and self.scope:
                values = [n.value for n in ast.walk(self.scope) if isinstance(n, ast.Assign)
                          and any(isinstance(t, ast.Name) and t.id == arg.id for t in n.targets)]
                if len(values) == 1:
                    arg = values[0]
            mode = ast.unparse(arg) if arg is not None else '<keyword or indirect>'
            if kind == 'sqlite':
                if mode == "':memory:'":
                    return
                uri = any(k.arg == 'uri' and isinstance(k.value, ast.Constant) and k.value.value is True for k in node.keywords)
                suffix = arg.right if isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Add) else (
                    arg.values[-1] if isinstance(arg, ast.JoinedStr) and arg.values else None)
                if uri and isinstance(suffix, ast.Constant) and suffix.value in ('?mode=ro', '?mode=ro&immutable=1'):
                    return
                if not uri and mode not in ('temp_db', 'staged', 'path'):
                    # The one conditional URI is :memory: when uri=False.
                    if not any(k.arg == 'uri' and ast.unparse(k.value) == 'coordinated' for k in node.keywords):
                        mode += ' (not URI)'
            found.append((file, self.scope.name if self.scope else '<module>', kind, mode))

    Visitor().visit(tree)
    return found


def test_physical_writer_inventory():
    actual = Counter()
    files = [ROOT / 'main.py']
    for package in ('vibe', 'config', 'core', 'modules', 'storage'):
        files.extend((ROOT / package).rglob('*.py'))
    for path in files:
        actual.update(inventory(path.relative_to(ROOT).as_posix(), path.read_text(encoding='utf-8')))
    assert actual == Counter(SITES)


def test_inventory_flags_an_unreviewed_alias_or_missing_uri_flag():
    found = inventory('new.py', "from sqlite3 import connect as open_db\nphysical = open_db\nphysical(name)\nopen_db(path.as_uri() + '?mode=ro')")
    assert len(found) == 2 and all(kind == 'sqlite' for _, _, kind, _ in found)
