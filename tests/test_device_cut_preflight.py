"""Typed capacity refusal is a guarded fresh observation, not an errno mapping."""
import errno
from types import SimpleNamespace

import pytest

from storage import device_cut_preflight as pf, device_cutover as cut
from storage.device_cut_profile import MARGIN_BYTES
from storage.device_cut_space import Location, Plan
from storage.device_cut_space_inputs import UnknownPlan
from storage.device_cutover_admission import _completed_handoff, CutoverNotReady
from storage.mobile_store_file import UnsupportedPublication
from tests.fixtures.cutover_admission import registry
from tests.test_device_cutover import service  # noqa: F401


@pytest.fixture
def decision(service, tmp_path):
    guard = _completed_handoff.get()
    revision = tmp_path / 'boundary.py'
    revision.write_text('COMPATIBILITY_EPOCH = 4\n')
    with registry(guard) as conn:
        parent = conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one()
        boundary = SimpleNamespace(module=SimpleNamespace(DEVICE_STORAGE_CUT=True), down_revision=parent,
                                   revision='fixture_cut', path=revision)
        def check(locate, **overrides):
            args = dict(boundary=boundary, targets=('fixture_cut',), guard=guard, locate=locate,
                        max_steps=1_000_000, seconds=5, max_key_bytes=4096)
            return pf.preflight(conn, **(args | overrides))
        yield check, conn, guard


def test_fresh_shared_and_separate_pools(decision):
    check, _, _ = decision
    free = 2**40
    def locate(role, directory):
        return Location(directory, role, free)
    initial = check(locate)
    assert isinstance(initial, Plan)
    free = 0
    short = check(locate)
    assert short.reason == 'device_cut_space_short' and short.update_hold
    assert {p.identity for p in short.pools} == {'main', 'mobile'}
    assert short.required_extra_bytes == max(p.required for p in initial.pools)
    shared = check(lambda role, d: Location(d, 'same', 0))
    assert len(shared.pools) == 1 and shared.pools[0].roles == ('main', 'mobile')
    assert shared.required_extra_bytes == sum(p.required for p in initial.pools) - MARGIN_BYTES
    funded = max(p.required for p in short.pools) + 1
    one = check(lambda role, d: Location(d, role, funded if role == 'main' else 0))
    assert [p.identity for p in one.pools] == ['mobile']


def test_unknown_wrong_edge_and_post_seal_cannot_supply_amount(decision):
    check, conn, guard = decision
    with pytest.raises(UnknownPlan):
        check(lambda role, d: Location(d, '', 0))
    for override in ({'targets': ('other',)}, {'guard': None}):
        with pytest.raises(CutoverNotReady):
            check(lambda *_: pytest.fail('unadmitted quota read'), **override)
    cut.seal_schedule(conn, guard=guard)
    with pytest.raises(CutoverNotReady):
        check(lambda *_: pytest.fail('post-seal quota read'))


@pytest.mark.parametrize('failure', [UnsupportedPublication('no primitive'), OSError(errno.ENOSPC, 'full')])
def test_failed_probe_is_not_a_measured_shortfall(decision, monkeypatch, failure):
    def fail(_):
        raise failure
    monkeypatch.setattr(pf, 'require_directory_publication', fail)
    with pytest.raises(type(failure)) as caught:
        decision[0](lambda *_: pytest.fail('capacity cannot override probe failure'))
    assert caught.value is failure and not hasattr(failure, 'required_extra_bytes')
