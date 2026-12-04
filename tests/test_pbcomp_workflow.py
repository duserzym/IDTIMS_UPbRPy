"""End-to-end synthetic split-Pb workflows with a strict UPbDB fake."""
from copy import deepcopy
import json
from pathlib import Path
import numpy as np
import pytest
from IDTIMS_UPbRPy.upbdb import Client, APIError, OfflineError, PREFIX, canonical, sha256
from IDTIMS_UPbRPy.pbcomp.wire import bind, ratio, read_export
from IDTIMS_UPbRPy.pbcomp.shared import combine_shared, shared_spike_covariance
from idtims_app.pb_reduction import CompositionWorkflow, CompositionOutbox
from idtims_app.pb_export import export_tables
from idtims_app.pb_sync import synchronize
from pbcomp_support import uid, ratio_body
from pbcomp_server import Server


def setup():
    server=Server();client=Client('https://synthetic.invalid','synthetic-token',lab_id=uid(),author_id=uid(),transport=server)
    r=server.seed(client)
    workflow=CompositionWorkflow();workflow.load_online(client,sample_id=r['sample_id'])
    workflow.confirm_spike(server.choice);workflow.reduce()
    return server,client,workflow


def export_file(tmp_path, *, published=False):
    s,c,w=setup();r=w.records[0];body={k:r[k] for k in (*ratio_body().keys(),)}
    originals={}
    for role in ('ic','ds'):
        data=('invented workbook '+role).encode()
        body[role]['sha256']=sha256(data)
        target=tmp_path/(role+'.xlsx');target.write_bytes(data)
        originals[role]=dict(file_id=body[role]['file_id'],sha256=sha256(data),size_bytes=len(data),
            relative_path=target.name,original_name=target.name)
    body=bind({k:v for k,v in body.items() if k not in ('canonical_row','canonical_hash')})
    d=dict(format='filament-pb-ratios/1',records=[dict(revision_id=r['revision_id'] if published else None,
        sample_name='Synthetic S1',fraction_name='l3',publication=body,parameters=r['parameters'],files=originals)])
    path=tmp_path/'export.json';path.write_text(json.dumps(d))
    return path,d


def test_load_reduce_preview_publish_and_retry(tmp_path):
    s,c,w=setup();drafts=w.preview(c)
    assert drafts[0]['body']['engine']=='idtims'
    assert drafts[0]['body']['source_ratio_revisions']==[dict(revision_id=w.records[0]['revision_id'],content_hash=w.records[0]['content_hash'])]
    outbox=CompositionOutbox(tmp_path/'outbox');paths=outbox.enqueue(c,drafts,make_current=True)
    s.offline=True
    assert outbox.replay(c,paths)[0]['state']=='pending'
    s.offline=False;s.lose_response=True
    assert outbox.replay(c,paths)[0]['state']=='pending'
    assert len(s.compositions)==1
    s.lose_pointer=True
    assert outbox.replay(c,paths)[0]['state']=='draft'
    assert outbox.replay(c,paths)[0]['state']=='done'
    assert len(s.compositions)==len(s.receipts)==1
    assert outbox.replay(c,paths)[0]['state']=='done'
    assert 'synthetic-token' not in paths[0].read_text()
    stored=next(iter(s.compositions.values()))
    np.testing.assert_array_equal(stored['cov'],w.results[0].covariance)
    assert stored['evidence']['ic']['masks']==w.records[0]['ic']['masks']


@pytest.mark.parametrize('mutation', ['current','source','scope','spike','body'])
def test_outbox_blocks_changed_inputs(tmp_path,mutation):
    s,c,w=setup();drafts=w.preview(c);o=CompositionOutbox(tmp_path);paths=o.enqueue(c,drafts,make_current=True)
    if mutation=='current':s.current[w.records[0]['fraction_id']]=uid()
    elif mutation=='source':s.ratios[w.records[0]['revision_id']]['is_current']=False
    elif mutation=='scope':
        other=Client(c.base_url,'synthetic-token',lab_id=c.lab_id,author_id=uid(),transport=s)
        with pytest.raises(ValueError,match='connection'):o.replay(other,paths)
        return
    elif mutation=='spike':
        item=json.loads(paths[0].read_text());item['draft']['spike_verification']['content_sha256']='0'*64;paths[0].write_text(json.dumps(item))
    else:
        item=json.loads(paths[0].read_text());item['draft']['body']['r64']=99.;paths[0].write_text(json.dumps(item))
    result=o.replay(c,paths)[0]
    assert result['state'] in ('rejected','conflict')
    if mutation in ('source','spike','body'):assert not s.compositions


def test_pin_paging_hash_and_historical_decision():
    s,c,w=setup();sample=w.records[0]['sample_id'];s.seed(c,sample_id=sample)
    w.load_online(c,sample_id=sample)
    assert len(w.records)==2
    calls=[q for _,p,q in s.calls if p=='/v1/tims/pb-ratio-revisions']
    assert calls[-1]['sample_id']==[sample] and calls[-1]['after']==['1']
    with pytest.raises(ValueError,match='hash changed'):
        c.pb_ratio_revision(w.records[0]['revision_id'],content_hash='0'*64)
    s.ratios[w.records[0]['revision_id']]['is_current']=False
    w.confirm_spike(s.choice);w.reduce()
    with pytest.raises(ValueError,match='newer'):w.preview(c)
    w.settings['allow_historical_sources']=True;w.reduce();assert len(w.preview(c))==2


def test_mutating_settings_requires_new_reduce_and_preview():
    s,c,w=setup();w.preview(c);w.settings['scheme']='rudge_exponential'
    with pytest.raises(ValueError,match='changed'):w.preview(c)
    w.reduce();assert w.preview(c)[0]['body']['scheme']=='rudge_exponential'


@pytest.mark.parametrize('location', ['top','run','mask','ratio','source','composition','current'])
def test_strict_fake_extra_forbid(location):
    s,c,w=setup();body=deepcopy(w.records[0]['canonical_row']);body=bind(body)
    path=PREFIX+'/pb-ratio-revisions'
    if location=='top':body['extra']=1
    elif location=='run':body['ic']['extra']=1
    elif location=='mask':body['ic']['masks']['extra']=[]
    elif location=='ratio':body['ic']['means']['extra']=1.
    elif location in ('source','composition'):
        body=w.preview(c)[0]['body'];path=PREFIX+'/pb-composition-revisions'
        if location=='source':body['source_ratio_revisions'][0]['extra']=1
        else:body['extra']=1
    else:
        path=PREFIX+'/fractions/'+w.records[0]['fraction_id']+'/pb-composition-current'
        body=dict(revision_id=uid(),canonical_hash='0'*64,expected_current_id=None,idempotency_key='test',extra=1)
    with pytest.raises(APIError) as exc:c.request('POST',path,body)
    assert exc.value.status==422 and exc.value.code=='validation_failed'


@pytest.mark.parametrize('field,value', [('N1',5.),('N2',True),('mean_I208S1','0.12'),('means',True),('masks',0)])
def test_strict_input_numbers_and_masks(field,value):
    s,c,w=setup();body=deepcopy(w.records[0]['canonical_row'])
    if field=='means':body['ic']['means']['206Pb/204Pb']=value
    elif field=='masks':body['ic']['masks']['manual'][0]=value
    else:body['ic'][field]=value
    body=bind(body)
    with pytest.raises(ValueError):ratio(body)
    with pytest.raises(APIError) as exc:c.request('POST',PREFIX+'/pb-ratio-revisions',body)
    assert exc.value.code=='validation_failed'


def test_fake_hash_error_code():
    s,c,w=setup();body=deepcopy(w.records[0]);body={k:body[k] for k in ratio_body()};body['canonical_hash']='0'*64
    with pytest.raises(APIError) as exc:c.request('POST',PREFIX+'/pb-ratio-revisions',body)
    assert exc.value.code=='sha256_mismatch'


@pytest.mark.parametrize('bad', ['extra','traversal','absolute','backslash','colon','symlink','bytes','hash','parameter','mask'])
def test_offline_rejects_unsafe_or_changed_evidence(tmp_path,bad):
    path,d=export_file(tmp_path);r=d['records'][0]
    if bad=='extra':r['files']['ic']['extra']=1
    elif bad in ('traversal','absolute','backslash','colon'):
        r['files']['ic']['relative_path']={'traversal':'../outside.xlsx','absolute':'/tmp/ic.xlsx','backslash':'other\\ic.xlsx','colon':'http:ic.xlsx'}[bad]
    elif bad=='symlink':
        outside=tmp_path.parent/(tmp_path.name+'-outside.xlsx');outside.write_bytes(b'invented workbook ic')
        (tmp_path/'ic.xlsx').unlink();(tmp_path/'ic.xlsx').symlink_to(outside)
    elif bad=='bytes':(tmp_path/'ic.xlsx').write_bytes(b'changed')
    elif bad=='hash':r['publication']['canonical_hash']='0'*64
    elif bad=='parameter':r['parameters']['canonical_json']='{"x":1}'
    else:r['publication']['ic']['masks']['manual'][0]=0
    path.write_text(json.dumps(d))
    with pytest.raises((ValueError,OSError)):read_export(path)


def test_offline_reduce_exports_save_recompute_and_sync(tmp_path):
    path,d=export_file(tmp_path);s,c,w=setup();w.load_offline(path);w.confirm_spike(s.choice);w.reduce()
    with pytest.raises(ValueError,match='unpublished'):w.preview(c)
    csv=tmp_path/'out.csv';xlsx=tmp_path/'out.xlsx'
    export_tables(w,csv);export_tables(w,xlsx)
    assert (tmp_path/'out.settings.csv').exists()
    from openpyxl import load_workbook
    book=load_workbook(xlsx);assert book.sheetnames==['Compositions','Settings'];book.close()
    project=tmp_path/'project.json';w.save(project);saved=json.loads(project.read_text());saved['results'][0]['ratios']['206Pb/204Pb']=999.;project.write_text(json.dumps(saved))
    restored=CompositionWorkflow.restore(project)
    np.testing.assert_array_equal(restored.results[0].ratios,w.results[0].ratios)
    local=w.records[0]['fraction_id'];target=s.seed(c)
    mapping={local:target['fraction_id']}
    state=synchronize(w,c,mapping,tmp_path/'sync')
    assert state['originals']==d['records']
    assert len(state['publications'])==1 and not s.compositions
    assert w.records[0]['fraction_id']==target['fraction_id']
    assert w.records[0]['revision_id'] is not None
    assert not s.ratios[w.records[0]['revision_id']]['is_current']
    w.reduce();draft=w.preview(c)[0]
    assert draft['body']['source_ratio_revisions'][0]['content_hash']!=d['records'][0]['publication']['canonical_hash']
    o=CompositionOutbox(tmp_path/'outbox');assert o.replay(c,o.enqueue(c,[draft],make_current=True))[0]['state']=='done'


@pytest.mark.parametrize('scheme',['hamelin_linear_2025','rudge_exponential'])
def test_shared_spike_combination_retains_calibration_covariance(scheme):
    s,c,w=setup();sample=w.records[0]['sample_id'];s.seed(c,sample_id=sample)
    w.load_online(c,sample_id=sample);w.confirm_spike(s.choice)
    w.settings.update(combine=True,inflate=False,scheme=scheme);w.reduce()
    C=shared_spike_covariance(w.results)
    expected=w.results[0].covariance/2+C[:3,3:]/2
    np.testing.assert_allclose(w.combined.covariance,expected,rtol=1e-10,atol=1e-18)
    assert np.all(np.diag(w.combined.covariance)>np.diag(w.results[0].covariance)/2)
    draft=w.preview(c)[0];assert len(draft['body']['source_ratio_revisions'])==2
    assert draft['body']['diagnostics']['shared_spike_covariance'] is True
    w.records[1]['ic']['file_id']=w.records[0]['ic']['file_id']
    with pytest.raises(ValueError,match='Repeated'):w.reduce()


def test_cross_sample_combination_rejected():
    s,c,w=setup();other=s.seed(c);w.load_online(c,pins=[w.records[0],other]);w.confirm_spike(s.choice)
    w.settings['combine']=True
    with pytest.raises(ValueError,match='one sample'):w.reduce()


def test_combination_subset_binds_only_selected_source_revisions():
    s,c,w=setup();sample=w.records[0]['sample_id']
    s.seed(c,sample_id=sample);s.seed(c,sample_id=sample)
    w.load_online(c,sample_id=sample);w.confirm_spike(s.choice)
    w.settings.update(combine=True,inflate=False,combine_indices=[1,2]);w.reduce()
    draft=w.preview(c)[0]['body']
    assert draft['fraction_id']==w.records[1]['fraction_id']
    assert [r['revision_id'] for r in draft['source_ratio_revisions']]==[w.records[i]['revision_id'] for i in [1,2]]
    assert w.combined.n==2


def test_outbox_pins_parameter_settings_and_pointer(tmp_path):
    for mutation in ('settings','pointer','parameter'):
        s,c,w=setup();o=CompositionOutbox(tmp_path/mutation);paths=o.enqueue(c,w.preview(c),make_current=True)
        item=json.loads(paths[0].read_text())
        if mutation=='settings':item['draft']['settings']['allow_historical_sources']=True
        elif mutation=='pointer':item['draft']['expected_current_id']=uid()
        else:item['draft']['parameter_verification']['id']=uid()
        paths[0].write_text(json.dumps(item))
        assert o.replay(c,paths)[0]['state']=='rejected'
        assert not s.compositions


def test_fake_normalizes_numeric_inputs_before_hashing():
    s,c,w=setup();body=deepcopy(w.records[0]['canonical_row']);body['ic']['means']['206Pb/204Pb']=18
    body=bind(body)
    with pytest.raises(APIError) as exc:c.request('POST',PREFIX+'/pb-ratio-revisions',body)
    assert exc.value.code=='validation_failed'
    body['ic']['means']['206Pb/204Pb']=18.;body=bind({k:v for k,v in body.items() if k not in ('canonical_row','canonical_hash')})
    assert c.request('POST',PREFIX+'/pb-ratio-revisions',body).status==201


@pytest.mark.parametrize('scheme',['hamelin_linear_2025','rudge_exponential'])
def test_alternate_covariance_retained_for_each_result_and_combination(scheme):
    s,c,w=setup();w.settings['scheme']=scheme;w.reduce()
    body=w.preview(c)[0]['body']
    np.testing.assert_array_equal(body['cov_alt'],w.results[0].VN if scheme=='hamelin_linear_2025' else w.results[0].Vu)
    s.seed(c,sample_id=w.records[0]['sample_id']);w.load_online(c,sample_id=w.records[0]['sample_id'])
    w.settings.update(combine=True,inflate=False);w.reduce()
    np.testing.assert_array_equal(w.preview(c)[0]['body']['cov_alt'],w.combined_alternate.covariance)


@pytest.mark.parametrize('stage',['confirm','reduce','restore','preview','outbox'])
def test_calibration_data_cannot_differ_from_verified_proof(tmp_path,stage):
    s,c,w=setup()
    if stage=='outbox':
        o=CompositionOutbox(tmp_path);paths=o.enqueue(c,w.preview(c));item=json.loads(paths[0].read_text())
        item['draft']['spike_data']['ratios']['206Pb/204Pb']['value']*=2
        paths[0].write_text(json.dumps(item));assert o.replay(c,paths)[0]['state']=='rejected'
        assert not s.compositions
        return
    if stage=='restore':
        path=tmp_path/'project.json';w.save(path);d=json.loads(path.read_text())
        d['spike']['data']['ratios']['206Pb/204Pb']['value']*=2;path.write_text(json.dumps(d))
        with pytest.raises(ValueError,match='verified'):CompositionWorkflow.restore(path)
        return
    choice=deepcopy(w.spike);choice['data']['ratios']['206Pb/204Pb']['value']*=2
    if stage=='confirm':
        with pytest.raises(ValueError,match='verified'):w.confirm_spike(choice)
    else:
        w.spike=choice
        if stage=='preview':
            # Even if a caller forges a fresh fingerprint, verification stops publication.
            w.reduced_fingerprint=w.fingerprint()
            with pytest.raises(ValueError,match='verified'):w.preview(c)
        else:
            with pytest.raises(ValueError,match='verified'):w.reduce()


@pytest.mark.parametrize('mutation,code',[
    ('parameter','not_found'),('parameter_lab','not_found'),('parent','not_found'),
    ('file','validation_failed'),('acquisition','validation_failed'),('role','validation_failed'),
    ('element','validation_failed'),('fraction','validation_failed'),('file_kind','validation_failed'),
    ('blob','validation_failed'),('canonical','validation_failed'),('hash','sha256_mismatch')])
def test_strict_fake_evidence_and_identity_errors(mutation,code):
    s,c,w=setup();r=w.records[0];body=deepcopy(r['canonical_row'])
    if mutation=='parameter':body['parameter_set_id']=uid()
    elif mutation=='parameter_lab':s.parameters[body['parameter_set_id']]['lab_id']=uid()
    elif mutation=='parent':body['parent_revision_id']=uid()
    elif mutation=='file':body['ic']['file_id']=uid()
    elif mutation=='acquisition':body['ic']['acquisition_id']=uid()
    elif mutation in ('role','element','fraction'):
        a=s.acquisition_by_id[body['ic']['acquisition_id']]
        a[{'role':'role','element':'element','fraction':'fraction_id'}[mutation]]={'role':'pb_ds','element':'U','fraction':uid()}[mutation]
    elif mutation=='file_kind':s.files[body['ic']['file_id']]['kind']='trip'
    elif mutation=='blob':s.blobs[s.files[body['ic']['file_id']]['blob_id']]=b'changed'
    body=bind(body)
    if mutation=='canonical':body['canonical_row']['engine']='changed'
    if mutation=='hash':body['canonical_hash']='0'*64
    with pytest.raises(APIError) as exc:c.request('POST',PREFIX+'/pb-ratio-revisions',body)
    assert exc.value.code==code


def test_combined_export_uses_selected_sample_and_versions():
    from idtims_app.pb_export import tables
    from IDTIMS_UPbRPy import __version__ as engine_version
    from idtims_app import __version__ as app_version
    s,c,w=setup();sample=uid()
    second=s.seed(c,sample_id=sample);third=s.seed(c,sample_id=sample)
    w.load_online(c,pins=[w.records[0],second,third]);w.records[0]['sample_name']='Synthetic Other'
    w.records[1]['sample_name']=w.records[2]['sample_name']='Synthetic Selected'
    w.settings.update(combine=True,inflate=False,combine_indices=[1,2]);w.confirm_spike(s.choice);w.reduce()
    rows,settings=tables(w)
    assert rows[-1]['Sample']=='Synthetic Selected'
    assert rows[-1]['fraction_id']==w.records[1]['fraction_id']
    assert settings['engine_version']==engine_version and settings['app_version']==app_version


def test_offline_combination_requires_explicit_sample_confirmation(tmp_path):
    path,_=export_file(tmp_path);s,c,w=setup();w.load_offline(path);w.confirm_spike(s.choice)
    w.settings['combine']=True
    with pytest.raises(ValueError,match='Confirm.*offline'):w.reduce()
    w.settings['confirm_offline_same_sample']=True;w.reduce()
    assert w.combined.n==1
    # Names are display data, never substituted for a server sample UUID.
    w.records[0]['sample_name']='Synthetic Display Alias';w.reduce()
    assert w.combined.n==1


def test_preview_display_context_does_not_change_payload_or_fingerprint():
    s, c, w = setup()
    fingerprint = w.fingerprint()
    drafts = w.preview(c)
    body = deepcopy(drafts[0]['body'])
    assert w.preview_context['current'][w.records[0]['fraction_id']] is None
    assert w.preview_context['sources'][w.records[0]['revision_id']]['content_hash'] == w.records[0]['content_hash']
    assert w.fingerprint() == fingerprint
    w.preview_context['current']['display-only'] = 'ignored'
    assert w.preview(c)[0]['body'] == body and w.fingerprint() == fingerprint


def test_loaded_unreduced_project_save_restore_and_offline_path(tmp_path):
    from idtims_app.pb_reduction import CompositionWorkflow
    path, _ = export_file(tmp_path)
    w = CompositionWorkflow(); w.load_offline(path)
    saved = tmp_path / 'loaded.idtims-pb.json'
    w.save(saved)
    restored = CompositionWorkflow.restore(saved)
    assert restored.records == w.records and not restored.results and restored.spike is None
    assert restored.offline_path == str(path.resolve())
    restored.confirm_spike(setup()[0].choice); restored.reduce()
    assert len(restored.results) == 1


def forced_body(body=None):
    """Re-include one intensity rejection and one outlier rejection."""
    row = deepcopy((body or ratio_body())['canonical_row'])
    for role, cycle in (('ic', 0), ('ds', 4)):
        row[role]['masks']['forced'] = [i == cycle for i in range(row[role]['N1'])]
        row[role]['N3'] += 1
    return bind(row)


def test_forced_detail_reduce_evidence_publish_and_restore(tmp_path):
    s, c, w = setup()
    detail = s.seed(c, forced_body())
    w.load_online(c, pins=[detail]); w.confirm_spike(s.choice); w.reduce()
    assert w.records[0]['ic']['masks']['forced'] == [True, False, False, False, False]
    draft = w.preview(c)[0]
    assert draft['body']['evidence']['ds']['masks']['forced'] == [False, False, False, False, True]
    saved = tmp_path / 'forced.idtims-pb.json'; w.save(saved)
    restored = CompositionWorkflow.restore(saved)
    assert restored.records == w.records
    np.testing.assert_array_equal(restored.results[0].ratios, w.results[0].ratios)
    outbox = CompositionOutbox(tmp_path / 'outbox')
    assert outbox.replay(c, outbox.enqueue(c, [draft]))[0]['state'] == 'done'
    assert next(iter(s.compositions.values()))['evidence']['ic']['N3'] == 3


def test_absent_and_all_false_forced_preserve_prechange_canonical_bytes_and_hash():
    # ratio_body is the synthetic pre-change three-mask publication, independently bound.
    old = ratio_body()
    old_bytes, old_hash = canonical(old['canonical_row']), old['canonical_hash']
    assert canonical(ratio(old)['canonical_row']) == old_bytes
    extended = deepcopy(old)
    for role in ('ic', 'ds'):
        extended[role]['masks']['forced'] = [False] * extended[role]['N1']
    normalized = ratio(extended)
    assert canonical(normalized['canonical_row']) == old_bytes
    assert normalized['canonical_hash'] == old_hash == sha256(old_bytes)
    assert all('forced' not in normalized[role]['masks'] for role in ('ic', 'ds'))
    # A hash which includes meaningless all-false bits is not the normalized identity.
    extended = bind({k: v for k, v in extended.items() if k not in ('canonical_row', 'canonical_hash')})
    with pytest.raises(ValueError, match='Canonical row'):
        ratio(extended)


@pytest.mark.parametrize('bad', ['short', 'long', 'tuple', 'null', 'integer', 'string',
                                  'automatic', 'manual', 'count'])
def test_forced_wire_and_strict_fake_reject_invalid_masks(bad):
    s, c, w = setup()
    row = deepcopy(w.records[0]['canonical_row'])
    run = row['ic']; run['masks']['forced'] = [True, False, False, False, False]; run['N3'] = 3
    if bad == 'short': run['masks']['forced'].pop()
    elif bad == 'long': run['masks']['forced'].append(False)
    elif bad == 'tuple': run['masks']['forced'] = tuple(run['masks']['forced'])
    elif bad == 'null': run['masks']['forced'] = None
    elif bad == 'integer': run['masks']['forced'][0] = 1
    elif bad == 'string': run['masks']['forced'][0] = 'true'
    elif bad == 'automatic': run['masks']['forced'] = [False, True, False, False, False]
    elif bad == 'manual': run['masks']['manual'][0] = False
    else: run['N3'] = 2
    body = bind(row)
    with pytest.raises(ValueError): ratio(body)
    # JSON has no tuple type; transport encoding turns it into a valid array.
    if bad != 'tuple':
        with pytest.raises(APIError) as exc: c.request('POST', PREFIX + '/pb-ratio-revisions', body)
        assert exc.value.code == 'validation_failed'


def test_strict_fake_forced_accepts_and_normalizes_false():
    s, c, w = setup()
    body = forced_body(bind(deepcopy(w.records[0]['canonical_row'])))
    stored = c.request('POST', PREFIX + '/pb-ratio-revisions', body).body
    assert stored['ic']['masks']['forced'] == body['ic']['masks']['forced']
    legacy = {k: deepcopy(w.records[0][k]) for k in ratio_body()}
    for role in ('ic', 'ds'): legacy[role]['masks']['forced'] = [False] * legacy[role]['N1']
    assert c.request('POST', PREFIX + '/pb-ratio-revisions', legacy).body['content_hash'] == legacy['canonical_hash']


@pytest.mark.parametrize('bad', [None, 'count', 'automatic', 'manual', 'length', 'type'])
def test_offline_forced_validation_and_unchanged_reduction_math(tmp_path, bad):
    path, data = export_file(tmp_path)
    record = data['records'][0]
    old = ratio(record['publication'])
    record['publication'] = forced_body(old)
    run = record['publication']['ic']
    if bad == 'count': run['N3'] -= 1
    elif bad == 'automatic': run['masks']['forced'][1] = True; run['N3'] += 1
    elif bad == 'manual': run['masks']['manual'][0] = False
    elif bad == 'length': run['masks']['forced'].pop()
    elif bad == 'type': run['masks']['forced'][0] = 1
    if bad is not None:
        record['publication'] = bind({k: v for k, v in record['publication'].items() if k not in ('canonical_row', 'canonical_hash')})
    path.write_text(json.dumps(data))
    if bad is not None:
        with pytest.raises(ValueError): read_export(path)
        return
    records = read_export(path)
    assert records[0]['publication']['ic']['N3'] == 3
    _, _, workflow = setup(); baseline = workflow.results[0]
    workflow.load_offline(path); workflow.confirm_spike(setup()[0].choice); workflow.reduce()
    np.testing.assert_array_equal(workflow.results[0].ratios, baseline.ratios)
    np.testing.assert_array_equal(workflow.results[0].covariance, baseline.covariance)
    # IDTIMS consumes the supplied run means unchanged; cycle selection is filament's job.
    assert workflow.records[0]['ic']['means'] == old['ic']['means']
