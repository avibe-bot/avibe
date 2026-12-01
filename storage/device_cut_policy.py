"""Exact-edge no-copy policy. No migration or updater selects it on master.

Integration supplies the unique revision returned by its installed graph's
role resolver. A target name, release flag or previous receipt is not a guard.
"""
from dataclasses import dataclass
import json
from pathlib import Path

from config import paths
from storage.compatibility import read_compatibility_epoch
from storage.device_cutover import MAIN_TABLES, PHASE_KEY, PREFIX, _check_file, _phase
from storage.device_cutover_admission import CutoverAdmissionGuard, CutoverNotReady
from storage.migration_policy import declared_migration_epoch

OMISSION_KEY = 'device.storage.cut_no_rollback_point.v1'


@dataclass(frozen=True)
class CutWitness:
    parent: str
    revision: str
    parent_epoch: int
    cut_epoch: int
    main_file: tuple[int, int]
    schema: tuple


def _schema(db):
    # Include indexes/triggers/views: ALTER TABLE RENAME can rewrite their SQL.
    return tuple(db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name'))


def _names(db):
    return {r[0] for r in db.execute('SELECT name FROM sqlite_schema WHERE type=\'table\'')}


def _before(db, parent, epoch):
    names = _names(db)
    return (set(MAIN_TABLES) <= names and not any(PREFIX + t in names for t in MAIN_TABLES)
            and list(db.execute('SELECT version_num FROM alembic_version LIMIT 2')) == [(parent,)]
            and read_compatibility_epoch(db) == epoch and not db.execute(
                'SELECT 1 FROM state_meta WHERE key IN (?,?) LIMIT 1', (PHASE_KEY, OMISSION_KEY)).fetchone())


def exact_edge(conn, *, boundary, targets, guard) -> CutWitness | None:
    """Called on the guarded registry before seal DDL. None retains ordinary policy."""
    if (boundary is None or getattr(boundary.module, 'DEVICE_STORAGE_CUT', None) is not True
            or not isinstance(boundary.down_revision, str) or not boundary.down_revision
            or not isinstance(boundary.revision, str) or not boundary.revision
            or boundary.down_revision == boundary.revision or set(targets) != {boundary.revision}
            or type(guard) is not CutoverAdmissionGuard):
        return None
    db = guard.require_registry(conn)
    cut_epoch = declared_migration_epoch(Path(boundary.path).read_text(encoding='utf-8'), strict=True)
    if cut_epoch is None or not _before(db, boundary.down_revision, cut_epoch - 1):
        return None
    witness = CutWitness(boundary.down_revision, boundary.revision, cut_epoch - 1, cut_epoch,
                         tuple(_check_file(paths.get_sqlite_state_path())), _schema(db))
    guard.require_live()
    return witness


def record_omission(conn, witness: CutWitness, *, guard):
    """After seal_schedule in the SAME Alembic transaction, before stamp/commit."""
    CutoverAdmissionGuard.require_live(guard)
    db = guard.require_registry(conn)
    phase = _phase(db)
    if (phase['phase'] != 'main' or tuple(phase['main_file']) != witness.main_file
            or tuple(_check_file(paths.get_sqlite_state_path())) != witness.main_file
            or read_compatibility_epoch(db) != witness.cut_epoch
            or list(db.execute('SELECT version_num FROM alembic_version LIMIT 2')) != [(witness.parent,)]):
        raise CutoverNotReady('Cut transaction does not match the no-copy witness')
    receipt = dict(version=1, cut=phase['cut'], main_file=witness.main_file, parent=witness.parent,
                   revision=witness.revision, epoch=witness.cut_epoch, rollback_point='not_taken')
    db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
               (OMISSION_KEY, json.dumps(receipt, sort_keys=True)))
    guard.require_live()


def rollback_matches(conn, witness: CutWitness, *, guard) -> bool:
    """Only on a fresh guarded transaction after failed cut transaction teardown.

    No shortfall amount follows, even on a confirmed rollback. An inaccessible
    registry, lost guard or uncertain outcome is never affirmative proof.
    """
    CutoverAdmissionGuard.require_live(guard)
    db = guard.require_registry(conn)
    result = (tuple(_check_file(paths.get_sqlite_state_path())) == witness.main_file
              and _before(db, witness.parent, witness.parent_epoch) and _schema(db) == witness.schema)
    guard.require_live()
    return result
