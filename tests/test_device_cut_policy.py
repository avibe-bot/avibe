"""The no-copy exception is narrower than a breaking revision or a live handoff."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from storage import device_cut_policy as policy, device_cutover as cut
from storage.device_cutover_admission import _completed_handoff
from tests.fixtures.cutover_admission import registry
from tests.test_device_cutover import service  # noqa: F401


def test_edge_provenance_and_rollback_witness(service, tmp_path):
    guard = _completed_handoff.get()
    revision = tmp_path / 'cut_revision.py'
    revision.write_text('COMPATIBILITY_EPOCH = 4\n')
    with registry(guard) as conn:
        parent = conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one()
        boundary = SimpleNamespace(module=SimpleNamespace(DEVICE_STORAGE_CUT=True), down_revision=parent,
                                   revision='fixture_cut', path=revision)
        def select(targets, authority=guard):
            return policy.exact_edge(conn, boundary=boundary, targets=targets, guard=authority)
        assert select({'fixture_cut'}, None) is None
        assert select({'fixture_cut', 'successor'}) is None
        boundary.module.DEVICE_STORAGE_CUT = False
        assert select({'fixture_cut'}) is None
        boundary.module.DEVICE_STORAGE_CUT = True
        boundary.down_revision = 'wrong-parent'
        assert select({'fixture_cut'}) is None
        boundary.down_revision = parent
        witness = select({'fixture_cut'})
        assert witness is not None
    class Interrupted(Exception):
        pass
    with pytest.raises(Interrupted), registry(guard) as conn:
        cut.seal_schedule(conn, guard=guard)
        policy.record_omission(conn, witness, guard=guard)
        raise Interrupted
    with registry(guard) as conn:
        assert policy.rollback_matches(conn, witness, guard=guard)
        assert not policy.rollback_matches(conn, replace(witness, main_file=(-1, -1)), guard=guard)
        cut.seal_schedule(conn, guard=guard)
        policy.record_omission(conn, witness, guard=guard)
        conn.exec_driver_sql("UPDATE alembic_version SET version_num='fixture_cut'")
    with registry(guard) as conn:
        assert not policy.rollback_matches(conn, witness, guard=guard)
        assert policy.exact_edge(conn, boundary=boundary, targets={'fixture_cut'}, guard=guard) is None
        value = json.loads(conn.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?',
                                               (policy.OMISSION_KEY,)).scalar_one())
        phase = json.loads(conn.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?',
                                               (cut.PHASE_KEY,)).scalar_one())
        assert value['cut'] == phase['cut'] and value['main_file'] == phase['main_file']
        assert (value['parent'],value['revision'],value['rollback_point']) == (parent,'fixture_cut','not_taken')
