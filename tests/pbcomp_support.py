"""Invented split-Pb wire fixtures, no source or calibration data."""
from copy import deepcopy
from uuid import uuid4
import numpy as np
from IDTIMS_UPbRPy.pbcomp.inversion import P
from IDTIMS_UPbRPy.pbcomp._common import INPUT_RATIOS
from IDTIMS_UPbRPy.pbcomp.wire import bind
from IDTIMS_UPbRPy.upbdb import canonical, sha256


def uid():
    return str(uuid4())


def six(primary):
    a,b,c = primary
    return np.array([a,b,c,a/c,b/c,a/b])


def spike_dict():
    return {'spike': {'id': 'TEST-DS74', 'spike_type': '74', 'versions': [{'version': 'test-1', 'ratios': {
        k: dict(value=v, uncertainty=e, uncertainty_type='1sd_rel_pct') for k,v,e in zip(INPUT_RATIOS,
        [.03,.9,.05,.6,18.,.0333333333], [.002,.0003,.002,.0006,.002,.002])}}]}}


def forward(lam=.6):
    N = np.array([17.5,15.5,37.5]);T=np.array([.03,.9,.05]);U=N*np.exp(-.2*P)
    return T,(lam*T+(1-lam)*N)*np.exp(-.15*P),six(U),N


def ratio_body(fraction_id=None, parameter_id=None):
    _,M,U,_ = forward()
    def run(values):
        return dict(acquisition_id=uid(),file_id=uid(),sha256=sha256(b'invented workbook'),
            sample_serial_number='Synthetic S1',analysis_method='Synthetic',N1=5,N2=4,N3=2,mean_I208S1=.12,
            means=dict(zip(INPUT_RATIOS,map(float,six(values[:3])))),se_pct=dict(zip(INPUT_RATIOS,[.01]*3+[2**.5*.01]*3)),
            masks=dict(intensity=[False,True,True,True,True],outlier=[False,True,True,True,False],manual=[True,True,True,False,True]))
    return bind(dict(fraction_id=fraction_id or uid(),parameter_set_id=parameter_id or uid(),parent_revision_id=None,
                     engine='rawtims.pbcomp',engine_version='run-1',app_version='synthetic',ic=run(U),ds=run(M),warnings=['Synthetic QC']))


def spike_choice():
    data = spike_dict()['spike']
    ratios = data['versions'][0]['ratios']
    original = dict(subfraction='master',version='test-1',ratios=ratios,concentrations={})
    source=__import__('json').dumps(original,sort_keys=True,separators=(',',':'),ensure_ascii=True)
    proof=dict(id=uid(),registry_id='TEST-DS74',solution_id=uid(),subfraction='master',version='test-1',
        canonical_source=source,canonical_source_status='stored',content_sha256=sha256(source),composition=dict(ratios=ratios,concentrations={}))
    return dict(label='TEST-DS74/master/test-1',data=dict(id='TEST-DS74',spike_type='74',version='test-1',ratios=ratios),
                version_id=proof['id'],content_hash=proof['content_sha256'],proof=proof,current=True)


def ratio_detail(client, body=None, sample_id=None):
    body = body or ratio_body()
    return dict(**body,revision_id=uid(),content_hash=body['canonical_hash'],is_current=True,superseded_by=None,
        fraction_name='l3',sample_id=sample_id or uid(),sample_name='Synthetic S1',lab_id=client.lab_id,
        created_at='2026-12-04T12:00:00Z',author='Synthetic',parameters=dict(id=body['parameter_set_id'],
        schema_name='rawtims.pb-ratios',schema_version='1',canonical_json='{}',sha256=sha256('{}')),files={})
