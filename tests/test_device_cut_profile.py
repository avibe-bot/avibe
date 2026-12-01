"""Offline checks against the sixteen frozen ext4 cells; no capacity load."""
import csv
from dataclasses import fields, replace
from pathlib import Path

import pytest

from tests.fixtures.device_cut_profile import MARGIN_BYTES, estimate, pool_margin
from storage.device_cut_space_inputs import Footprint, UnknownPlan


def test_ext4_envelope_and_frozen_predictions():
    with Path(__file__).with_name('fixtures').joinpath('device_cut_ext4.csv').open() as fp:
        rows = list(csv.DictReader(fp))
    assert len({r['cell'] for r in rows}) == len(rows) == 16
    for r in rows:
        f = Footprint(**{k.name: int(r[k.name]) for k in fields(Footprint)})
        cost = estimate(f, main_mode=r['journal'], mobile_mode=r['journal'] if f.private_page else None)
        historical_main = int(r['main_prediction'])
        extra = ((100 * f.stage_rows + 4095) // 4096) * 4096 if r['journal'] == 'DELETE' else 0
        assert cost.main == historical_main + extra >= int(r['main_peak']), r['cell']
        assert cost.mobile == int(r['mobile_prediction']) >= int(r['mobile_peak']), r['cell']
        assert cost.mobile * 1000 <= int(r['mobile_peak']) * 1114, r['cell']
        assert cost.temp >= int(r['temp_peak']) == 0
        if r['journal'] == 'WAL':
            assert cost.main >= 1000 * (f.main_page + 24)
            assert int(r['main_peak']) <= 1000 * (f.main_page + 24), r['cell']
    p8 = next(r for r in rows if r['cell'] == 'P8')
    assert int(p8['mobile_peak']) + 1024 ** 2 == 63_913_984
    assert int(p8['mobile_prediction']) == 63_307_776
    assert MARGIN_BYTES == 4 * 1024 ** 2


def test_margin_covers_apfs_holdout_without_refitting():
    # Artifact 15536890902, net sampled bytes (idle was zero on every pool).
    apfs = {'P6': (12_476_416, 40_501_248, 0), 'P8': (3_112_960, 64_352_256, 0)}
    with Path(__file__).with_name('fixtures').joinpath('device_cut_ext4.csv').open() as fp:
        frozen = {row['cell']: row for row in csv.DictReader(fp)}
    misses = {}
    for cell, peaks in apfs.items():
        row = frozen[cell]
        # Compare to the frozen predictions used by the holdout job, before
        # margin or sort allowance; these APFS observations are not fit inputs.
        predicted = (int(row['main_prediction']), int(row['mobile_prediction']), 0)
        for role, actual, expected in zip(('main', 'mobile', 'temp'), peaks, predicted, strict=True):
            if actual > expected:
                misses[cell, role] = actual - expected
    assert misses == {('P8', 'mobile'): 1_044_480}
    assert MARGIN_BYTES > 4 * max(misses.values())
    prediction = int(frozen['P8']['mobile_prediction'])
    assert pool_margin(prediction) == MARGIN_BYTES
    # Scale the *same observed ratio* beyond where the floor suffices.
    assert pool_margin(10 * prediction) == (3 * 10 * prediction + 99) // 100 > 10 * max(misses.values())
    assert pool_margin(0) == 0 and pool_margin(200_000_001) == 6_000_001


def test_delete_stage_growth_exceeds_measured_slope_and_is_page_independent():
    with Path(__file__).with_name('fixtures').joinpath('device_cut_ext4.csv').open() as fp:
        ledger = {r['cell']: r for r in csv.DictReader(fp)}
    lo, hi = ledger['P5D'], ledger['P7']
    delta = int(hi['stage_rows']) - int(lo['stage_rows'])
    assert 0 < int(hi['main_peak']) - int(lo['main_peak']) < 100 * delta
    # Arithmetic projection only, not a new 4 KiB DELETE measurement.
    f = Footprint(**{k.name: int(hi[k.name]) for k in fields(Footprint)})
    main = lambda n: estimate(replace(f, main_page=4096, stage_rows=n), main_mode='DELETE', mobile_mode='DELETE').main
    assert main(40_000) - main(20_000) >= 100 * 20_000 - 4095


@pytest.mark.parametrize('field,maximum', [('stage_rows', 40_000), ('evidence_rows', 1_000_000), ('index_rows', 2_000_000)])
def test_unmeasured_row_range_is_unknown(field, maximum):
    f = Footprint(0, 0, 0, 0, 0, 0, 0, 0, 4096, 4096)
    assert estimate(replace(f, **{field: maximum}), main_mode='DELETE', mobile_mode='DELETE').main > 0
    with pytest.raises(UnknownPlan, match='row range'):
        estimate(replace(f, **{field: maximum + 1}), main_mode='DELETE', mobile_mode='DELETE')


def test_unknown_layout_is_not_an_amount():
    f = Footprint(0, 0, 0, 0, 0, 0, 0, 0, 4096, 0)
    for sample, main, mobile in ((f, 'OFF', None), (f, 'WAL', 'WAL'),
                                 (replace(f, main_page=8192), 'WAL', None),
                                 (replace(f, stage_rows=-1), 'WAL', None)):
        with pytest.raises(UnknownPlan):
            estimate(sample, main_mode=main, mobile_mode=mobile)
