"""Offline checks against the sixteen frozen ext4 cells; no capacity load."""
import csv
from dataclasses import fields, replace
from pathlib import Path

import pytest

from storage.device_cut_profile import MARGIN_BYTES, estimate
from storage.device_cut_space_inputs import Footprint, UnknownPlan


def test_ext4_envelope_and_frozen_predictions():
    with Path(__file__).with_name('fixtures').joinpath('device_cut_ext4.csv').open() as fp:
        rows = list(csv.DictReader(fp))
    assert len({r['cell'] for r in rows}) == len(rows) == 16
    for r in rows:
        f = Footprint(**{k.name: int(r[k.name]) for k in fields(Footprint)})
        cost = estimate(f, main_mode=r['journal'], mobile_mode=r['journal'] if f.private_page else None)
        assert cost.main == int(r['main_prediction']) >= int(r['main_peak']), r['cell']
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


def test_unknown_layout_is_not_an_amount():
    f = Footprint(0, 0, 0, 0, 0, 0, 0, 0, 4096, 0)
    for sample, main, mobile in ((f, 'OFF', None), (f, 'WAL', 'WAL'),
                                 (replace(f, main_page=8192), 'WAL', None),
                                 (replace(f, stage_rows=-1), 'WAL', None)):
        with pytest.raises(UnknownPlan):
            estimate(sample, main_mode=main, mobile_mode=mobile)
