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
        assert shape in ('table', 'column')
        graph = tmp_path / 'graph'
        versions = graph / 'versions'
        versions.mkdir(parents=True)
        installed = migrations.alembic_dir()
        for source in (installed / 'versions').glob('*.py'):
            (versions / source.name).write_bytes(source.read_bytes())
        (graph / 'env.py').write_bytes((installed / 'env.py').read_bytes())
        base = ScriptDirectory.from_config(migrations.alembic_config()).get_current_head()
        ddl = ("op.add_column('vault_secrets', sa.Column('opener_fixture', sa.Text()))" if shape == 'column' else
               "op.create_table('opener_fixture', sa.Column('value', sa.Text()))")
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
        else:
            Table('opener_fixture', updated, Column('value', Text()))
        monkeypatch.setattr(models, 'metadata', updated)
        monkeypatch.setattr(migrations, 'alembic_dir', lambda: graph)
        importer._installed_schema_revision.cache_clear()
        importer._installed_schema_epoch.cache_clear()
    yield install
    importer._installed_schema_revision.cache_clear()
    importer._installed_schema_epoch.cache_clear()
