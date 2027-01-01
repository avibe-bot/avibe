"""The additive label must match a small, mechanically decoded operation set."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent, indent

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from storage.job_watch_index import UNRELEASED_JOB_WATCH_INDEX, UNRELEASED_JOB_WATCH_PREDICATE
from storage.migration_policy import (
    classify_migration, classify_migration_source, declared_migration_epoch, startup_migration_problem,
)


def migration(body: str, *, declaration: str = 'MIGRATION_COMPATIBILITY = "additive"') -> str:
    return (
        "from alembic import op\nimport sqlalchemy as sa\n"
        "revision = '20990101_9999'\ndown_revision = '20261108_0083'\n"
        + declaration
        + "\ndef upgrade() -> None:\n"
        + indent(dedent(body), "    ")
        + "\ndef downgrade() -> None:\n    op.drop_table('not_run')\n"
    )


ADDITIVE = [
    'op.create_index("ix_items_value", "items", ["value"])',
    'op.create_index("ix_items_value", "items", ["value"], unique=False, if_not_exists=True)',
    'op.create_table("extra", sa.Column("id", sa.Integer, primary_key=True), sa.Column("value", sa.Text(), unique=True))',
    'op.add_column("items", sa.Column("extra", sa.Text(), nullable=True))',
    '''if "extra" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("items")}:
    op.add_column("items", sa.Column("extra", sa.Text(), nullable=True))''',
    'op.add_column("items", sa.Column("extra", sa.String(20)))',
    'op.add_column("items", sa.Column("extra", sa.Integer(), nullable=False, server_default=sa.text("0")))',
    'op.add_column("items", sa.Column("extra", sa.Text(), nullable=False, server_default="NULL"))',
    'op.add_column("items", sa.Column("extra", sa.Text(), nullable=False, server_default=sa.text("\'it\'\'s\'")))',
]


@pytest.mark.parametrize("body", [*ADDITIVE, "pass"])
def test_proven_operations_preserve_real_sqlite_named_column_writes(body):
    source = migration(body)
    decision = classify_migration_source(source)
    assert decision.permitted == "additive", decision.reason
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
            conn.exec_driver_sql("INSERT INTO items (id,value) VALUES (1,'before')")
            # Execute only test-authored fixtures, through real Alembic/SQLite.
            namespace = {}
            exec(source, namespace)
            with Operations.context(MigrationContext.configure(conn)):
                namespace["upgrade"]()
            conn.exec_driver_sql("INSERT INTO items (id,value) VALUES (2,'old-writer')")
            conn.exec_driver_sql("UPDATE items SET value='updated' WHERE id=1")
            assert conn.exec_driver_sql("SELECT id,value FROM items ORDER BY id").all() == [
                (1, "updated"),
                (2, "old-writer"),
            ]
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "body",
    [
        'op.create_index("uq", "items", ["value"], unique=True)',
        'op.create_index("ix", "items", [sa.text("lower(value)")])',
        'op.create_index("ix", "items", ["value"], sqlite_where=sa.text("value IS NOT NULL"))',
        'op.create_index("ix", "items", ["value"], schema="temp")',
        'op.create_index("ix", "items", ["value"], if_not_exists="yes")',
        'op.create_index(None, "items", ["value"])',
        'op.create_index("ix", "items", "value")',
        'op.create_index("ix", "items", [])',
        'op.create_index("ix", "items", ["value"], unique=False, unique=True)',
        'op.create_index("ix", "items", ["value"], **{})',
        'op.add_column("items", sa.Column("extra", sa.Text(), nullable=False))',
        'op.add_column("items", sa.Column("extra", sa.Text(), nullable=False, default="client-only"))',
        'op.add_column("items", sa.Column("extra", sa.Text(), nullable=False, server_default=sa.text("NULL")))',
        'op.add_column("items", sa.Column("extra", sa.Text(), server_default=sa.text("CURRENT_TIMESTAMP")))',
        'op.add_column("items", sa.Column("extra", sa.Text(), server_default=sa.text("0); DROP TABLE items; --")))',
        'op.add_column("items", sa.Column("extra", sa.Text(), nullable=True, unique=True))',
        'op.add_column("items", sa.Column("extra", sa.Integer(), primary_key=True))',
        'op.add_column("items", sa.Column("extra", sa.Text(), index=True))',
        'op.add_column("items", sa.Column("extra", sa.Integer(), sa.ForeignKey("items.id")))',
        'op.add_column("items", sa.Column("extra", sa.Integer(), sa.CheckConstraint("extra > 0")))',
        'op.add_column("items", sa.Column("extra", sa.Integer(), sa.Computed("id + 1")))',
        'op.add_column("items", sa.Column("extra", sa.Boolean(create_constraint=True)))',
        'op.add_column("items", sa.Column("extra", sa.Text(), nullable="false"))',
        'op.add_column("items", sa.Column("extra"))',
        'op.create_table("extra", sa.Column("item_id", sa.Integer(), sa.ForeignKey("items.id")))',
        'op.create_table("extra", sa.Column("id", sa.Integer()), prefixes=["TEMPORARY"])',
        'op.create_table("extra")',
        'op.execute("UPDATE items SET value = NULL")',
        'op.drop_table("items")',
        'op.drop_index("ix_unknown", table_name="agent_runs", if_exists=True)',
        'op.drop_index("ix_messages_session_created", table_name="messages", if_exists=True)',
        'op.drop_index("ix_messages_scope_created", table_name="messages", if_exists=True)',
        'op.drop_index("ix_messages_platform_session_created_id", table_name="messages", if_exists=True)',
        'op.drop_index("ix_messages_unread_scope", table_name="messages", if_exists=True)',
        'op.drop_index("ix_messages_scope_unread", table_name="agent_runs", if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", table_name="messages", if_exists=True)',
        'op.drop_index("ix_messages_scope_unread", table_name="messages")',
        'op.drop_index("ix_messages_scope_unread", table_name="messages", if_exists=False)',
        'op.drop_index("ix_messages_scope_unread", table_name="messages", if_exists=1)',
        'op.drop_index("ix_messages_scope_unread", table_name="messages", if_exists=True, schema="main")',
        'op.drop_index("ix_messages_scope_unread", "messages", if_exists=True, postgresql_concurrently=True)',
        'op.drop_index("ix_messages_scope_" + "unread", "messages", if_exists=True)',
        'op.drop_index("ix_messages_scope_unread", table_name=owner, if_exists=True)',
        'op.drop_index("uq_agent_runs_delivery", table_name="agent_runs", if_exists=True)',
        'op.drop_index("ix_agent_runs_session_created", table_name="agent_runs", if_exists=True)',
        'op.drop_index("ix_run_definitions_type_enabled", table_name="run_definitions", if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", table_name="run_definitions", if_exists=True)',
        'op.drop_index("ix_background_tasks_session", table_name="agent_runs", if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", table_name="agent_runs")',
        'op.drop_index("ix_agent_runs_session_status", table_name="agent_runs", if_exists=False)',
        'op.drop_index("ix_agent_runs_session_status", table_name="agent_runs", if_exists=1)',
        'op.drop_index("ix_agent_runs_session_status", table_name="agent_runs", if_exists=None)',
        'op.drop_index("ix_agent_runs_session_status", table_name="agent_runs", if_exists=True, schema="main")',
        'op.drop_index("ix_agent_runs_session_status", "agent_runs", if_exists=True, postgresql_concurrently=True)',
        'op.drop_index("ix_agent_runs_session_status", "agent_runs", if_exists=True, _reverse=None)',
        'op.drop_index("ix_agent_runs_session_status", "agent_runs", if_exists=True, **{})',
        'op.drop_index("ix_agent_runs_session_status", "agent_runs", if_exists=False, if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", "agent_runs", table_name="agent_runs", if_exists=True)',
        'op.drop_index("ix_agent_runs_" + "session_status", "agent_runs", if_exists=True)',
        'op.drop_index(index_name, "agent_runs", if_exists=True)',
        'op.drop_index(sa.text("ix_agent_runs_session_status"), "agent_runs", if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", table_name=owner, if_exists=True)',
        'op.drop_index("ix_agent_runs_session_status", "agent_runs", if_exists=not False)',
        'if True:\n    op.drop_index("ix_agent_runs_session_status", "agent_runs", if_exists=True)',
        'op.rename_table("items", "new_items")',
        'op.alter_column("items", "value", nullable=False)',
        "helper()",
        '''if "other" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("items")}:
    op.add_column("items", sa.Column("extra", sa.Text(), nullable=True))''',
        'if True:\n    op.create_index("ix", "items", ["value"])',
        'with op.batch_alter_table("items") as batch:\n    batch.add_column(sa.Column("extra", sa.Text()))',
        'pass\nhelper()',
    ],
)
def test_unknown_or_write_restricting_operations_are_breaking(body):
    decision = classify_migration_source(migration(body))
    assert decision.declared == "additive"
    assert decision.permitted == "breaking"
    assert decision.reason


@pytest.mark.parametrize("table", [
    "message_revisions", "messages", "agent_events", "message_deliveries", "agent_runs", "message_search_documents", "payload_blobs",
    "messages_fts", "messages_fts_data",
    "message_search_fts", "message_search_fts_data", "message_search_fts_idx", "message_search_fts_content",
    "message_search_fts_docsize", "message_search_fts_config", 'main."MESSAGE_SEARCH_FTS_FUTURE"',
    'main."MESSAGES"', "[AGENT_EVENTS]", "`Agent_Runs`", "Messages_FTS_Custom", "'Message_Deliveries'",
])
def test_heavy_history_index_is_never_a_new_additive_operation(table):
    source = migration(f'op.create_index("ix", {table!r}, ["id"], if_not_exists=True)')
    assert classify_migration_source(source).permitted == "breaking"
    assert "heavy table" in startup_migration_problem(source)


@pytest.mark.parametrize("body", [
    'op.create_table("message_revisions", sa.Column("body", sa.Text(), index=True))',
    'op.create_table("message_revisions", sa.Column("mid", sa.Text(), sa.ForeignKey("messages.id")))',
    'op.create_table("message_revisions", sa.Column("id", sa.Text(), server_default=sa.text("random()")))',
    'op.create_table("message_revisions", sa.Column("id", sa.Integer()))\n'
    'op.create_index("ix_late", "message_revisions", ["id"])',
    'op.execute("INSERT INTO message_revisions SELECT id FROM messages")',
    'op.execute("CREATE TRIGGER add_history AFTER INSERT ON messages BEGIN SELECT 1; END")',
    'op.alter_column("message_revisions", "body", nullable=False)',
])
def test_new_history_table_does_not_admit_index_builds_or_data_work(body):
    assert startup_migration_problem(migration(body)) is not None
    assert classify_migration_source(migration(body)).permitted == "breaking"


@pytest.mark.parametrize("body", [
    'op.create_table("message_revisions", sa.Column("mid", sa.Text(), primary_key=True), '
    'sa.Column("body", sa.Text()), if_not_exists=True)',
    'op.add_column("messages", sa.Column("note", sa.Text(), nullable=True))',
    'op.add_column("agent_runs", sa.Column("n", sa.Integer(), nullable=False, server_default=sa.text("0")))',
    'op.add_column("session_envelopes", sa.Column("answered_at", sa.String(), nullable=True))',
    'op.create_index("ix", "session_turns", ["terminal_at", "session_id"], if_not_exists=True)',
])
def test_metadata_only_additions_and_narrow_index_pass_both_gates(body):
    assert classify_migration_source(migration(body)).permitted == "additive"
    assert startup_migration_problem(migration(body)) is None


@pytest.mark.parametrize("filename", [
    "20261220_0126_drop_redundant_background_indexes.py",
    "20261220_0127_drop_dead_messages_scope_unread_index.py",
])
def test_frozen_index_drops_are_mechanically_additive(filename):
    versions = Path(__file__).resolve().parents[1] / "storage/alembic/versions"
    assert startup_migration_problem((versions / filename).read_text()) is None
    decision = classify_migration(versions / filename)
    assert decision.declared == "additive"
    assert decision.permitted == "additive", decision.reason


def test_job_watch_owner_only_allows_the_frozen_index():
    path = Path(__file__).resolve().parents[1] / "storage/alembic/versions/20261218_0123_job_watch_owner_index.py"
    source = path.read_text(encoding="utf-8")
    assert classify_migration(path).permitted == "additive"
    for original, replacement in (
        ("$.watch_target.job_id", "$.other"),
        ("json_valid(metadata_json) = 1", "1"),
        ("$.watch_target.kind", "$.kind"),
        ("= 'job'", "= 'job' OR 1"),
        ('"run_definitions"', '"agent_runs"'),
        ("ix_run_definitions_job_owner", "ix_other"),
        ('"created_at"', '"updated_at"'),
        ('"created_at"', 'sa.text("created_at")'),
        ("unique=False", "unique=True"),
        ("sqlite_where=sa.text(", "sqlite_where=("),
    ):
        mutated = source.replace(original, replacement, 1)
        assert mutated != source
        assert classify_migration_source(mutated).permitted == "breaking", replacement


def test_job_watch_partial_index_exception_rejects_other_operations():
    def classify(predicate, *, table="run_definitions", keys=("created_at", "id"), unique=False):
        body = (
            f'op.create_index("{UNRELEASED_JOB_WATCH_INDEX}", "{table}", {list(keys)!r}, '
            f'unique={unique}, sqlite_where=sa.text({predicate!r}))'
        )
        return classify_migration_source(migration(body)).permitted

    predicate = UNRELEASED_JOB_WATCH_PREDICATE
    assert classify(predicate) == "additive"
    assert classify(predicate, table="agent_runs") == "breaking"
    assert classify(predicate, keys=("id",)) == "breaking"
    assert classify(predicate, unique=True) == "breaking"
    assert classify(predicate.replace("json_valid(metadata_json) = 1", "1")) == "breaking"
    assert classify(predicate + " OR json_extract(metadata_json, '$.other')") == "breaking"


@pytest.mark.parametrize(
    "declaration",
    [
        "",
        'MIGRATION_SAFETY = "additive"',
        'MIGRATION_COMPATIBILITY = "unknown"',
        'MIGRATION_COMPATIBILITY = "breaking"',
        'MIGRATION_COMPATIBILITY = ["additive"]',
        "MIGRATION_COMPATIBILITY = make_label()",
        'MIGRATION_COMPATIBILITY = "additive"\nMIGRATION_COMPATIBILITY = "additive"',
        'if True:\n    MIGRATION_COMPATIBILITY = "additive"',
    ],
)
def test_missing_unknown_or_breaking_declarations_never_opt_in(declaration):
    assert classify_migration_source(migration(ADDITIVE[0], declaration=declaration)).permitted == "breaking"


@pytest.mark.parametrize(
    "extra",
    [
        "def op():\n    pass\n",
        "def sa():\n    pass\n",
        "sa = None\n",
        "op = None\n",
        "upgrade = None\n",
        "def helper(value=op.execute('DELETE FROM items')):\n    pass\n",
        "def helper() -> op.execute('DELETE FROM items'):\n    pass\n",
        "revision: op.execute('DELETE FROM items') = 'another'\n",
        "COMPATIBILITY_EPOCH = 2\n",
        "import another_module\n",
        "op.execute('DELETE FROM items')\n",
    ],
)
def test_top_level_work_and_rebindings_cannot_hide_behind_a_safe_upgrade(extra):
    decision = classify_migration_source(migration(ADDITIVE[0]) + extra)
    assert decision.permitted == "breaking"


@pytest.mark.parametrize(
    "old,new",
    [
        ("from alembic import op", "from .alembic import op"),
        ("from alembic import op", ""),
        ("import sqlalchemy as sa", ""),
        ("def upgrade() -> None:", "def upgrade() -> op.execute('DELETE FROM items'):"),
        ("def downgrade() -> None:", "def downgrade(value=op.execute('DELETE FROM items')):"),
        ("def upgrade() -> None:", "@decorate\ndef upgrade() -> None:"),
    ],
)
def test_only_known_namespaces_and_inert_function_definitions_are_proven(old, new):
    assert classify_migration_source(migration(ADDITIVE[3]).replace(old, new)).permitted == "breaking"


def test_no_author_code_is_executed(tmp_path):
    sentinel = tmp_path / "must-not-exist"
    source = migration(ADDITIVE[0]) + f"open({str(sentinel)!r}, 'w').write('unsafe')\n"
    path = tmp_path / "migration.py"
    path.write_text(source)
    assert classify_migration(path).permitted == "breaking"
    assert not sentinel.exists()


def test_entire_batch_of_operations_must_be_additive():
    source = migration(ADDITIVE[0] + "\n" + ADDITIVE[3])
    assert classify_migration_source(source).permitted == "additive"
    assert (
        classify_migration_source(migration(ADDITIVE[0] + '\nop.execute("DELETE FROM items")')).permitted == "breaking"
    )


@pytest.mark.parametrize(
    "type_source",
    [
        "sa.String(\"10) CHECK(value != 'blocked'\")",
        "sa.String(length=\"10) CHECK(value != 'blocked'\")",
        "sa.Numeric(\"10) CHECK(value != 'blocked'\")",
        "sa.Numeric(10, \"2) CHECK(value != 'blocked'\")",
    ],
)
def test_type_constructor_injection_is_rejected_before_it_can_restrict_old_writes(type_source):
    source = migration(f'op.add_column("items", sa.Column("extra", {type_source}, nullable=True))')
    assert classify_migration_source(source).permitted == "breaking"
    # Pin the actual SQLAlchemy/SQLite failure mode, not only our parser's vote.
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
            conn.exec_driver_sql("INSERT INTO items (value) VALUES ('before')")
            namespace = {}
            exec(source, namespace)
            with Operations.context(MigrationContext.configure(conn)):
                namespace["upgrade"]()
            with pytest.raises(sa.exc.IntegrityError):
                conn.exec_driver_sql("INSERT INTO items (value) VALUES ('blocked')")
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "type_source",
    [
        "sa.String(length=20)",
        "sa.Numeric(10, 2)",
        "sa.Numeric(precision=10, scale=0)",
        "sa.Float(precision=10)",
        "sa.DateTime(timezone=True)",
        "sa.Boolean()",
        "sa.LargeBinary(10)",
    ],
)
def test_type_sizes_are_typed_literal_values(type_source):
    assert (
        classify_migration_source(migration(f'op.add_column("items", sa.Column("extra", {type_source}))')).permitted
        == "additive"
    )


@pytest.mark.parametrize(
    "type_source",
    [
        'sa.String("10")',
        "sa.String(True)",
        "sa.String(-1)",
        "sa.String(20, 'NOCASE')",
        'sa.Numeric(scale="2")',
        "sa.Numeric(scale=True)",
        'sa.Float(precision="1")',
        "sa.Boolean(True)",
        "sa.Boolean(create_constraint=True)",
        'sa.DateTime(timezone="true")',
    ],
)
def test_unknown_type_options_do_not_opt_in(type_source):
    assert (
        classify_migration_source(migration(f'op.add_column("items", sa.Column("extra", {type_source}))')).permitted
        == "breaking"
    )


@pytest.mark.parametrize("alias", ["rowid", "_rowid_", "oid", "RoWiD", "OID"])
def test_new_columns_cannot_shadow_existing_implicit_row_identifiers(alias):
    source = migration(f'op.add_column("items", sa.Column({alias!r}, sa.Integer(), nullable=True))')
    assert classify_migration_source(source).permitted == "breaking"
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE items (value TEXT)")
            conn.exec_driver_sql("INSERT INTO items (value) VALUES ('before')")
            assert conn.exec_driver_sql(f"SELECT {alias} FROM items").scalar() == 1
            namespace = {}
            exec(source, namespace)
            with Operations.context(MigrationContext.configure(conn)):
                namespace["upgrade"]()
            assert conn.exec_driver_sql(f"SELECT {alias} FROM items").scalar() is None
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "rebinding",
    [
        'MIGRATION_COMPATIBILITY += ""',
        'if True:\n    MIGRATION_COMPATIBILITY = "additive"',
        "del MIGRATION_COMPATIBILITY",
    ],
)
def test_literal_classification_cannot_be_rebound(rebinding):
    assert classify_migration_source(migration(ADDITIVE[0]) + rebinding).permitted == "breaking"


@pytest.mark.parametrize(
    "declaration",
    [
        "COMPATIBILITY_EPOCH = None",
        "COMPATIBILITY_EPOCH = True",
        'COMPATIBILITY_EPOCH = "2"',
        "COMPATIBILITY_EPOCH = 0",
        "COMPATIBILITY_EPOCH = compute()",
        "COMPATIBILITY_EPOCH = 2\nCOMPATIBILITY_EPOCH -= 1",
    ],
)
def test_runtime_epoch_parser_distinguishes_missing_from_malformed(declaration):
    assert declared_migration_epoch("", strict=True) is None
    assert declared_migration_epoch("COMPATIBILITY_EPOCH = 2", strict=True) == 2
    assert declared_migration_epoch(declaration) is None
    with pytest.raises(ValueError):
        declared_migration_epoch(declaration, strict=True)


def test_invalid_python_is_breaking():
    assert classify_migration_source("def upgrade(:").permitted == "breaking"


def test_alembic_env_fk_guard_ignores_temp_shadow_table(tmp_path):
    """TEMP table shadowing a child must never drop a real main FK target from the DROP authorizer."""
    from contextlib import closing
    import sqlite3
    from alembic import command
    from alembic.config import Config
    from storage.compatibility import BRIDGE_REVISION

    alembic_dir = tmp_path / "alembic"
    versions = alembic_dir / "versions"
    versions.mkdir(parents=True)
    (alembic_dir / "env.py").write_text(
        (Path(__file__).resolve().parents[1] / "storage/alembic/env.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (versions / f"{BRIDGE_REVISION}_bridge.py").write_text(
        f"""from alembic import op
revision = {BRIDGE_REVISION!r}
down_revision = None
COMPATIBILITY_EPOCH = 1
def upgrade():
    op.execute("CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)")
    op.execute("INSERT INTO state_meta VALUES('compatibility_epoch', '1', 'now')")
    op.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
    op.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
    op.execute("CREATE TABLE child(id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id) ON DELETE CASCADE)")
    op.execute("INSERT INTO parent VALUES(1)")
    op.execute("INSERT INTO child VALUES(10, 1)")
""",
        encoding="utf-8",
    )
    (versions / "20261109_0077_shadow.py").write_text(
        f"""from alembic import op
revision = '20261109_0077'
down_revision = {BRIDGE_REVISION!r}
COMPATIBILITY_EPOCH = 1
def upgrade():
    op.execute("CREATE TEMP TABLE child(id INTEGER PRIMARY KEY)")
    op.execute("CREATE TABLE other(id INTEGER PRIMARY KEY, unrelated_id INTEGER REFERENCES unrelated(id))")
""",
        encoding="utf-8",
    )
    (versions / "20261109_0078_drop_shadow.py").write_text(
        """from alembic import op
revision = '20261109_0078'
down_revision = '20261109_0077'
COMPATIBILITY_EPOCH = 1
def upgrade():
    op.execute("DROP TABLE temp.child")
""",
        encoding="utf-8",
    )
    (versions / "20261109_0079_drop_parent.py").write_text(
        """from alembic import op
revision = '20261109_0079'
down_revision = '20261109_0078'
COMPATIBILITY_EPOCH = 1
def upgrade():
    op.execute("DROP TABLE parent")
""",
        encoding="utf-8",
    )

    db_path = tmp_path / "shadow.sqlite"
    cfg = Config()
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    with pytest.raises(Exception, match="not authorized"):
        command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT id FROM main.child").fetchall() == [(10,)]
