"""Hand-over regression against one synthetic break, not evidence for the real device revision."""
from contextlib import contextmanager
from pathlib import Path
import shutil

from alembic.script import ScriptDirectory
from pytest import MonkeyPatch

from tests.fixtures.registry_positions import parent_model_for_fault_graph


@contextmanager
def cut_graph(root: Path, *, declares_device_boundary: bool = True):
    """The negative deferral control omits the role so bare head remains breaking."""
    from core import device_channel_release
    from storage import migrations

    ordinary_config = migrations.alembic_config
    graph = root / 'alembic'
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns('__pycache__'))
    from storage.device_migration_target import device_boundary
    installed = ScriptDirectory.from_config(ordinary_config())
    cut = device_boundary(installed)
    assert cut is not None
    parent = cut.down_revision
    for successor in installed.iterate_revisions('heads', parent):
        (graph / 'versions' / Path(successor.path).name).unlink()
    revision = 'handoff_local_cut'
    (graph / 'versions' / 'handoff_local_cut.py').write_text(
        "from alembic import op\nfrom storage.device_cutover import seal_schedule\n"
        "from vibe.device_cutover_handoff import current_guard\n"
        f"revision = {revision!r}\ndown_revision = {parent!r}\nbranch_labels = None\ndepends_on = None\n"
        f"DEVICE_STORAGE_CUT = {declares_device_boundary!r}\nMIGRATION_COMPATIBILITY = 'breaking'\nCOMPATIBILITY_EPOCH = 4\n"
        "def upgrade():\n    seal_schedule(op.get_bind(), guard=current_guard())\n"
        "def downgrade():\n    raise RuntimeError('forward only')\n", encoding='utf-8',
    )
    def fixture_config(db_path=None, **kwargs):
        cfg = ordinary_config(db_path, **kwargs)
        if db_path is not None:
            # Like historical graph tests: the fixture is not this release's
            # installed HEAD. Keep its per-step epoch/stamp/commit validation.
            migrations.set_literal_main_option(cfg, 'script_location', str(graph))
        return cfg
    # The stand-in cut seals the schedule names, but implements no successor DDL.
    # Keep it paired with the model it actually serves through the paired restart.
    with MonkeyPatch.context() as historical:
        parent_model_for_fault_graph(historical)
        historical.setattr(device_channel_release, 'SHIPS_V1', True)
        historical.setattr(migrations, 'alembic_config', fixture_config)
        yield revision
