"""Explicit synthetic integration gate for an operator's throwaway UPbDB.

UPBDB_URL, UPBDB_TOKEN, UPBDB_LAB_ID must point to disposable state. No secrets
are persisted. Ordinary quick/full selection never performs network writes.
"""
import os
from uuid import uuid4
import numpy as np
import pytest
from IDTIMS_UPbRPy.upbdb import Client, PREFIX, sha256, canonical
from IDTIMS_UPbRPy.pbcomp.wire import bind
from idtims_app.pb_reduction import CompositionWorkflow, CompositionOutbox, online_spikes
from pbcomp_support import ratio_body, spike_dict

pytestmark = pytest.mark.live


@pytest.mark.parametrize('scheme',['hamelin_linear_2025','rudge_exponential'])
def test_live_ratio_to_composition(tmp_path, request, scheme):
    if request.config.getoption('markexpr') != 'live':
        pytest.skip('Run explicitly with -m live against a throwaway server.')
    if not all(os.environ.get(k) for k in ('UPBDB_URL','UPBDB_TOKEN','UPBDB_LAB_ID')):
        pytest.skip('Set UPBDB_URL, UPBDB_TOKEN and UPBDB_LAB_ID.')
    client=Client(os.environ['UPBDB_URL'],os.environ['UPBDB_TOKEN'],lab_id=os.environ['UPBDB_LAB_ID'],author_id=str(uuid4()))
    me=client.request('GET','/v1/accounts/me').body
    client.author_id=me['id']
    invented='IDTIMS-SYNTHETIC-'+uuid4().hex
    solution=client.request('POST','/v1/tims/spikes',dict(lab_id=client.lab_id,registry_id=invented,name=invented,
        spike_type='74',isotopes=['204Pb','206Pb','207Pb','208Pb'],description='Invented integration calibration',
        first_version=dict(version='synthetic-1',composition=dict(concentrations={},ratios=spike_dict()['spike']['versions'][0]['ratios'])))).body
    version_id=solution['subfractions'][0]['versions'][0]['id']
    choice=next(c for c in online_spikes(client) if c['version_id']==version_id)
    sample=client.request('POST','/v1/samples',dict(name=invented,comment='Invented IDTIMS split-Pb integration test')).body
    fraction=client.request('POST','/v1/fractions',dict(lab_id=client.lab_id,sample_id=sample['id'],name='l4',
        mineral='apatite',run_kind='pb_composition',material='leachate',leach_step='L4',leach_step_ordinal=4)).body
    parameters=client.request('POST',PREFIX+'/parameter-sets',dict(lab_id=client.lab_id,
        schema_name='rawtims.pb-ratios',schema_version='1',canonical_json='{}',sha256=sha256('{}'))).body
    body=ratio_body(fraction['id'],parameters['id'])
    # Real XLSX bytes, entirely invented; different IC/DS originals are required
    # because the acquisition content key is a per-lab file identity.
    from openpyxl import Workbook
    for role in ('ic','ds'):
        path=tmp_path/(role+'.xlsx');book=Workbook();book.active.title='CYCLES'
        book.active.append(['Synthetic measured mean',role,invented]);book.save(path);book.close()
        data=path.read_bytes();upload=client.upload(data)
        content_key=sha256(__import__('json').dumps([dict(kind='xls',sha256=sha256(data))],sort_keys=True,separators=(',',':')))
        acquisition=client.request('POST',PREFIX+'/acquisitions',dict(lab_id=client.lab_id,fraction_id=fraction['id'],
            element='Pb',role='pb_'+role,run_name=path.name,content_key=content_key,
            files=[dict(kind='xls',original_name=path.name,blob_id=upload['blob_id'])])).body
        body[role].update(acquisition_id=acquisition['id'],file_id=acquisition['files'][0]['id'],sha256=sha256(data))
    body['ic']['masks']['forced'] = [True, False, False, False, False]
    body['ic']['N3'] = 3
    body=bind({k:v for k,v in body.items() if k not in ('canonical_row','canonical_hash')})
    ratio=client.request('POST',PREFIX+'/pb-ratio-revisions',body).body
    client.request('POST',PREFIX+f"/fractions/{fraction['id']}/pb-ratio-current",dict(
        revision_id=ratio['revision_id'],canonical_hash=ratio['content_hash'],expected_current_id=None,idempotency_key=str(uuid4())))
    workflow=CompositionWorkflow();workflow.load_online(client,fraction_id=fraction['id'])
    workflow.confirm_spike(choice);workflow.settings['scheme']=scheme;workflow.reduce()
    drafts=workflow.preview(client);outbox=CompositionOutbox(tmp_path/'outbox')
    paths=outbox.enqueue(client,drafts,make_current=True);outcome=outbox.replay(client,paths)[0]
    assert outcome['state']=='done',outcome.get('error')
    result=client.pb_composition(outcome['revision']['revision_id'])
    assert result['is_current'] and result['engine']=='idtims'
    assert result['evidence']['ic']['masks']['forced'] == body['ic']['masks']['forced']
    assert result['evidence']['ic']['N3'] == 3
    assert result['source_ratio_revisions']==[dict(revision_id=ratio['revision_id'],content_hash=ratio['content_hash'])]
    np.testing.assert_array_equal([result[k] for k in ('r64','r74','r84')],workflow.results[0].ratios[:3])
    np.testing.assert_array_equal(result['cov'],workflow.results[0].covariance)
    assert outbox.replay(client,paths)[0]['state']=='done'
