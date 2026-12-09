"""Synthetic selection-policy negotiation and measured R25 -> FPb propagation."""
import copy
import io
import json
import warnings

import numpy as np
import pandas as pd
import pytest

from IDTIMS_UPbRPy import UPbR
from IDTIMS_UPbRPy.fractions import FractionTable, read_fractions, write_fractions
from IDTIMS_UPbRPy.selection_policy import validate_selection
from IDTIMS_UPbRPy.utils import calc_FPb_2535
from test_et2535 import TEMPLATE, BLANKS, PBC, TH, load


def policy_row():
    row = pd.read_csv(TEMPLATE).iloc[1].to_dict()
    row['Spike Type'] = str(int(row['Spike Type']))
    row.update({'Fraction ID': row['Grain ID'], 'Contract':'idtims-fractions/1',
                'Pb Selection Policy':'filament-strict/1', 'Pb Strict Group Consistent':'true',
                'Pb Loose Selection Mismatch':'true', 'Pb Cycle Selection':'per_ratio', 'Pb Mean Statistic':'arithmetic'})
    members = ['206/204','204/205','206/207','207/205','206/205','202/205']
    evidence = {'policy':'filament-strict/1', 'strict_consistent':True, 'loose_mismatch':True,
                'statistics':'arithmetic', 'se':'empirical 1SE', 'strict_members':members,
                'spike_type':'2535', 'members':{k:{'n':228,'retained_rows_sha256':'a'*64,
                                                   'orientation':[int(x) for x in k.split('/')]} for k in members},
                'pair_overlap_n':{'206/204|206/205':228}}
    row['Pb Selection Provenance'] = json.dumps(evidence)
    return row


def test_policy_flags_and_old_unknown_round_trip():
    row = policy_row()
    assert any('loose' in note for note in validate_selection(row))
    table = FractionTable(pd.DataFrame([row]))
    assert not any(issue.kind == 'invalid_value' for issue in table.issues())
    out = io.StringIO()
    write_fractions(table, out)
    loaded = read_fractions(io.StringIO(out.getvalue()))
    assert loaded.frame.iloc[0]['Pb Selection Provenance'] == row['Pb Selection Provenance']
    assert validate_selection({}) == []
    row.pop('Pb Selection Provenance')
    row.pop('Pb Strict Group Consistent')
    assert any('unknown' in note for note in validate_selection(row))


@pytest.mark.parametrize('corrupt', ['false','archive','hash','count','orientation','statistic','overlap','flag'])
def test_inconsistent_policy_refused_by_reader_and_engine(corrupt):
    row = policy_row()
    evidence = json.loads(row['Pb Selection Provenance'])
    if corrupt == 'false': row['Pb Strict Group Consistent']='false'
    elif corrupt == 'archive': row['Selection Archive']='frozen per_ratio archive'
    elif corrupt == 'hash': evidence['members']['206/205']['retained_rows_sha256']='b'*64
    elif corrupt == 'count': evidence['members']['206/205']['n']=227
    elif corrupt == 'orientation': evidence['members']['206/205']['orientation']=[206,208]
    elif corrupt == 'statistic': evidence['se']='2SE'
    elif corrupt == 'overlap': evidence['pair_overlap_n']['206/204|206/205']=229
    elif corrupt == 'flag': evidence['loose_mismatch']=False
    row['Pb Selection Provenance']=json.dumps(evidence)
    with pytest.raises(ValueError): validate_selection(row)
    table=FractionTable(pd.DataFrame([row]))
    assert any(issue.kind=='invalid_value' for issue in table.issues())
    assert table.load_grains_frame()[0].empty
    with pytest.raises(ValueError): table.covariance_overrides(row['Fraction ID'])
    with pytest.raises(ValueError):
        UPbR.load_grains(pd.DataFrame([row]), {}, BLANKS, PBC, TH, strict_covariance=False)


def test_derivative_matches_definition_and_primitive_cross_terms_once():
    base = load(pd.read_csv(TEMPLATE).iloc[[1]], strict=True)[0]
    derivative = base.Pb_R25t/(3*base.Pb_R25m**2)
    step = base.Pb_R25m*1e-5
    finite_difference=(calc_FPb_2535(base.Pb_R25m+step,0,base.Pb_R25t,0)[0]-calc_FPb_2535(base.Pb_R25m-step,0,base.Pb_R25t,0)[0])/(2*step)
    assert derivative == pytest.approx(finite_difference, rel=1e-8)
    primitive = .05*base.Pb_R25m_std*base.Pb_R65m_std
    tracer = .01*base.Pb_R25t_std*base.Pb_R65t_std
    overrides={('Pb_R25m','Pb_R65m'):primitive, ('Pb_R25t','Pb_R65t'):tracer}
    grain = load(pd.read_csv(TEMPLATE).iloc[[1]], strict=True, covariance_overrides=overrides)[0]
    i,j,k=(grain.input_covariance_names.index(n) for n in ('FPb','Pb_R65m','Pb_R65t'))
    assert grain.input_covariance[i,j] == pytest.approx(derivative*primitive)
    assert grain.input_covariance[i,k] == pytest.approx(-tracer/(3*grain.Pb_R25m))
    assert grain.input_covariance[i,i] == base.FPb_std**2
    assert grain.covariance_overrides == overrides
    first=grain.input_covariance.copy()
    grain.calc_all()
    np.testing.assert_allclose(grain.input_covariance, first, rtol=1e-14)
    assert grain.Pb206r_std != base.Pb206r_std


def test_contract_measured_r25_covariance_direct_api_and_inverse_sign():
    row=policy_row()
    row['rho 202Pb/205Pb|206Pb/205Pb']=.05
    row['rho 202Pb/205Pb|206Pb/204Pb']=.01
    table=FractionTable(pd.DataFrame([row]))
    cov=table.covariance_overrides(row['Fraction ID'])
    assert cov[tuple(sorted(('Pb_R25m','Pb_R46m')))] < 0
    direct=UPbR.load_grains(pd.DataFrame([row]), {}, BLANKS, PBC, TH)[0]
    expected=direct.Pb_R25t/(3*direct.Pb_R25m**2)*cov[tuple(sorted(('Pb_R25m','Pb_R65m')))]
    i,j=(direct.input_covariance_names.index(n) for n in ('FPb','Pb_R65m'))
    assert direct.input_covariance[i,j] == pytest.approx(expected)
    assert any('loose selection' in note for note in direct.uncertainty_assumptions)


def test_new_policy_never_repairs_bad_covariance_even_diagnostic_mode():
    row=policy_row()
    with pytest.raises(ValueError, match='impossible covariance'):
        UPbR.load_grains(pd.DataFrame([row]), {}, BLANKS, PBC, TH, strict_covariance=False,
                        covariance_overrides={('FPb','Pb_R65m'):1.})


def test_old_format_r25_correlations_keep_legacy_behavior():
    row = policy_row()
    row['rho 202Pb/205Pb|206Pb/205Pb'] = .01
    new = FractionTable(pd.DataFrame([row]))
    assert any('Pb_R25m' in pair for pair in new.covariance_overrides(row['Fraction ID']))
    for key in ('Pb Selection Policy', 'Pb Selection Provenance', 'Pb Strict Group Consistent', 'Pb Loose Selection Mismatch'):
        row.pop(key)
    old = FractionTable(pd.DataFrame([row]))
    assert not any('Pb_R25m' in pair for pair in old.covariance_overrides(row['Fraction ID']))
