"""A temporary application model and revision after the device cut."""
import pytest
from sqlalchemy import Column, MetaData, Table, Text

NEXT = '20991231_9988'


@pytest.fixture
def successor(tmp_path, monkeypatch):
    """A real additive successor and its model, outside the shipped versions directory."""
    from alembic.script import ScriptDirectory
    from storage import importer, migrations, models

    def install(shape='column'):
        assert shape in ('table', 'column', 'index')
        if shape == 'index':
            # Isolate a successor of the original cut even when the installed
            # graph also contains unrelated later table additions.
            from tests.fixtures.registry_positions import install_parent_writer
            install_parent_writer(monkeypatch, tmp_path, through_cut=True)
        graph = tmp_path / 'graph'
        versions = graph / 'versions'
        versions.mkdir(parents=True)
        installed = migrations.alembic_dir()
        for source in (installed / 'versions').glob('*.py'):
            (versions / source.name).write_bytes(source.read_bytes())
        (graph / 'env.py').write_bytes((installed / 'env.py').read_bytes())
        base = ScriptDirectory.from_config(migrations.alembic_config()).get_current_head()
        ddl = {
            'column': "op.add_column('vault_secrets', sa.Column('opener_fixture', sa.Text()))",
            'table': "op.create_table('opener_fixture', sa.Column('value', sa.Text()))",
            'index': "op.create_index('ix_opener_fixture', 'state_meta', ['updated_at'])",
        }[shape]
        (versions / f'{NEXT}_fixture.py').write_text(f'''from alembic import op
import sqlalchemy as sa
revision = '{NEXT}'
down_revision = '{base}'
branch_labels = depends_on = None
MIGRATION_SAFETY = 'additive'
def upgrade():
    {ddl}
''')
        updated = MetaData()
        for table in models.metadata.tables.values():
            table.to_metadata(updated)
        if shape == 'column':
            updated.tables['vault_secrets'].append_column(Column('opener_fixture', Text()))
        elif shape == 'table':
            Table('opener_fixture', updated, Column('value', Text()))
        monkeypatch.setattr(models, 'metadata', updated)
        monkeypatch.setattr(migrations, 'alembic_dir', lambda: graph)
        importer._installed_schema_revision.cache_clear()
        importer._installed_schema_epoch.cache_clear()
    yield install
    importer._installed_schema_revision.cache_clear()
    importer._installed_schema_epoch.cache_clear()
