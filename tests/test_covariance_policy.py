"""Synthetic regressions for measured Pb strictness versus calibration mode."""
import hashlib
import json
import numbers
from pathlib import Path
import platform
import sys
import warnings

import numpy as np
import pandas as pd
import pytest

from IDTIMS_UPbRPy import UPbR, DataQualityError, spike_registry, uncertainty
from snapshot_support import F
from test_et2535 import BLANKS, PBC, TH
from test_strict_selection import policy_row


def synthetic_row(name='BSU1B', policy=True):
    row = policy_row()
    row.update({'Spike': name, 'Spike Type': '2535' if name == 'ET2535' else '535'})
    if name == 'BSU1B':
        # Synthetic common Pb exceeds the BSU-1 tracer contribution.
        row['204Pb/205Pb Mean'] = .001
        row['206Pb/204Pb Mean'] = row['206Pb/205Pb Mean'] / .001
    if not policy:
        for key in ('Pb Selection Policy', 'Pb Selection Provenance',
                    'Pb Strict Group Consistent', 'Pb Loose Selection Mismatch'):
            row.pop(key)
    return row


def reduce_row(row=None, strict=False, **kwargs):
    row = synthetic_row() if row is None else row
    if row['Spike'] == 'BSU1B':
        kwargs['spike_key'] = 'BSU-1/B/v1'
    return UPbR.load_grains(pd.DataFrame([row]), F, BLANKS, PBC, TH,
                            strict_covariance=strict, **kwargs)[0]


@pytest.fixture(autouse=True)
def bundled_registry(monkeypatch):
    registry = spike_registry.load_registry(public=False)
    monkeypatch.setattr(spike_registry, 'get_registry', lambda: registry)
    return registry


def numeric_bits(grain):
    """Record all numeric scalars and exact array bytes, excluding mode flags."""
    result = {}
    for name, value in sorted(vars(grain).items()):
        if isinstance(value, (bool, np.bool_)):
            continue
        if isinstance(value, numbers.Real):
            result[name] = float(value).hex()
        elif isinstance(value, np.ndarray) and value.dtype.kind in 'fi':
            result[name] = {'shape': list(value.shape),
                            'sha256': hashlib.sha256(value.tobytes()).hexdigest()}
    return result


def test_bsu_diagnostic_policy_equals_old_style():
    with pytest.warns(RuntimeWarning, match='Pb_R65t, Pb_R45t') as captured:
        grain = reduce_row()
    with pytest.warns(RuntimeWarning, match='Pb_R65t, Pb_R45t'):
        old = reduce_row(synthetic_row(policy=False))
    assert numeric_bits(grain) == numeric_bits(old)
    assert grain.strict_covariance is False
    substitutions = [s for s in grain.uncertainty_assumptions if 'diagnostic approximation' in s]
    assert len(captured) == len(substitutions) == 1
    assert str(captured[0].message) == substitutions[0]
    i, j = (grain.input_covariance_names.index(n) for n in ('Pb_R65t', 'Pb_R45t'))
    assert grain.input_covariance[i, j] == 0


def test_bsu_tracer_errors_enter_propagate_at_registered_size(monkeypatch, bundled_registry):
    original = uncertainty.propagate
    seen = []
    attributes = {
        '206Pb/205Pb': 'Pb_R65t', '207Pb/205Pb': 'Pb_R75t',
        '204Pb/205Pb': 'Pb_R45t', '208Pb/205Pb': 'Pb_R85t',
        '207Pb/206Pb': 'Pb_R76t', '204Pb/206Pb': 'Pb_R46t',
        '238U/235U': 'U_R85t', '233U/235U': 'U_R35t', '238U/233U': 'U_R83t',
    }

    def capture(grain):
        for ratio, attribute in attributes.items():
            registered = bundled_registry.by_key('BSU-1/B/v1').ratios[ratio]
            expected = registered.value * registered.uncertainty / 100
            assert getattr(grain, attribute + '_std') == expected
        seen.append(True)
        original(grain)
        for attribute in attributes.values():
            if attribute in grain.input_covariance_names:
                i = grain.input_covariance_names.index(attribute)
                assert grain.input_covariance[i, i] == getattr(grain, attribute + '_std')**2

    monkeypatch.setattr(uncertainty, 'propagate', capture)
    with pytest.warns(RuntimeWarning, match='Pb_R65t, Pb_R45t'):
        reduce_row()
    assert seen == [True]


@pytest.mark.parametrize('explicit', [False, True])
def test_bsu_requested_strict_still_refuses(explicit):
    kwargs = {'strict_covariance': True} if explicit else {}
    with pytest.raises(ValueError, match='impossible covariance for Pb_R65t, Pb_R45t'):
        UPbR.load_grains(pd.DataFrame([synthetic_row()]), F, BLANKS, PBC, TH,
                        spike_key='BSU-1/B/v1', **kwargs)


@pytest.mark.parametrize('ratio', ['207Pb/205Pb', '204Pb/205Pb', '238U/233U'])
def test_policy_linked_errors_remain_strict_in_diagnostic(ratio):
    row = synthetic_row('ET2535')
    row[ratio + ' % Standard Error'] = 10.
    with pytest.raises(DataQualityError, match='Impossible covariance in measurement data'):
        reduce_row(row)


@pytest.mark.parametrize('measured', ['Pb_R65m', 'Pb_R46m', 'Pb_R76m', 'Pb_R85m', 'FPb'])
@pytest.mark.parametrize('other', ['Pb_R65t', 'R64b', 'R64c', 'U_R85m', 'U_R85t'])
@pytest.mark.parametrize('reverse', [False, True])
def test_every_pair_touching_measured_pb_is_strict(measured, other, reverse):
    pair = (other, measured) if reverse else (measured, other)
    with pytest.raises(ValueError, match='impossible covariance'):
        reduce_row(synthetic_row('ET2535'), covariance_overrides={pair: 1.})


@pytest.mark.parametrize('pair', [('Pb_R25m', 'Pb_R65t'), ('Pb_R25t', 'Pb_R65t')])
def test_derived_fpb_overrides_are_strict(pair):
    with pytest.raises(ValueError, match='impossible covariance for FPb, Pb_R65t'):
        reduce_row(synthetic_row('ET2535'), covariance_overrides={pair: 1.})


@pytest.mark.parametrize('pair', [('Pb_R65t', 'Pb_R45t'), ('R64b', 'R76b'),
                                 ('R64c', 'R76c'), ('U_R85m', 'U_R35m'),
                                 ('U_R85t', 'U_R35t'), ('FPb', 'Pb_R65t')])
@pytest.mark.parametrize('strict', [False, True])
def test_other_pairs_follow_requested_mode(pair, strict):
    # FPb is external calibration for 535, rather than a measured Pb input.
    row = synthetic_row('ET535')
    if strict:
        with pytest.raises(ValueError, match='impossible covariance'):
            reduce_row(row, strict=True, covariance_overrides={pair: 1.})
    else:
        with pytest.warns(RuntimeWarning, match='diagnostic approximation'):
            grain = reduce_row(row, covariance_overrides={pair: 1.})
        i, j = (grain.input_covariance_names.index(n) for n in pair)
        assert grain.input_covariance[i, j] == 0


def test_final_psd_check_remains():
    grain = reduce_row(synthetic_row('ET2535'))
    a, b, c = 'U_R85m', 'U_R35m', 'U_R85t'
    grain.covariance_overrides = {
        (x, y): sign * .9 * getattr(grain, x + '_std') * getattr(grain, y + '_std')
        for x, y, sign in [(a, b, 1), (b, c, 1), (a, c, -1)]}
    with pytest.raises(ValueError, match='input covariance is not positive semidefinite'):
        uncertainty.propagate(grain)


@pytest.mark.parametrize('name', ['ET535', 'ET2535'])
@pytest.mark.parametrize('strict', [False, True])
def test_et_policy_results_bit_identical_to_unmodified_code(name, strict):
    baseline = json.loads((Path(__file__).parent / 'data/covariance_policy_baseline.json').read_text())
    with warnings.catch_warnings():
        warnings.simplefilter('error', RuntimeWarning)
        grain = reduce_row(synthetic_row(name), strict=strict)
    actual, expected = numeric_bits(grain), baseline[f'{name}/{strict}']
    if sys.platform == 'darwin' and platform.machine() == 'arm64':
        assert actual == expected
    else:
        # The baseline was recorded on Apple silicon; other math libraries may
        # round the last digits differently, so array hashes cannot be compared.
        assert actual.keys() == expected.keys()
        for key, value in expected.items():
            if isinstance(value, str):
                assert float.fromhex(actual[key]) == pytest.approx(
                    float.fromhex(value), rel=1e-9, abs=1e-15, nan_ok=True), key
            else:
                assert actual[key]['shape'] == value['shape'], key
    assert grain.strict_covariance is strict
