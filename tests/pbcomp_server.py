"""Strict synthetic UPbDB transport: frozen real schemas plus server invariants."""
from copy import deepcopy
import json
import math
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from uuid import UUID
import numpy as np
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from IDTIMS_UPbRPy.upbdb import Response, OfflineError, canonical, sha256, PREFIX
from pbcomp_support import uid, ratio_detail, spike_choice

SCHEMAS = json.loads((Path(__file__).parent/'data/pbcomp_upbdb_schemas.json').read_text())


def validate(name, data):
    Draft202012Validator({**SCHEMAS, '$ref':'#/$defs/'+name},format_checker=FormatChecker()).validate(data)
    def finite(v):
        if isinstance(v,dict):
            for x in v.values():finite(x)
        elif isinstance(v,list):
            for x in v:finite(x)
        elif isinstance(v,float) and not math.isfinite(v):raise ValueError('Nonfinite JSON')
    finite(data)
    # JSON schema integer accepts 2.0; the real Pydantic counts are strict ints.
    if name == 'PbRatioIn':
        for role in ('ic','ds'):
            r=data[role];m=r['masks']
            if any(type(r[k]) is not int for k in ('N1','N2','N3')):raise ValueError('strict integers')
            if any(len(v)!=r['N1'] for v in m.values()):raise ValueError('mask lengths')
            if any(b and not a for a,b in zip(m['intensity'],m['outlier'])):raise ValueError('mask subset')
            forced=m.get('forced',[False]*r['N1'])
            if any(f and (a or not b) for a,b,f in zip(m['outlier'],m['manual'],forced)):raise ValueError('invalid forced include')
            if sum(m['intensity'])!=r['N2'] or sum((a and b) or f for a,b,f in zip(m['outlier'],m['manual'],forced))!=r['N3']:raise ValueError('mask counts')
        if any(data['ic'][k]==data['ds'][k] for k in ('file_id','acquisition_id')):raise ValueError('distinct runs')
    return data


def bound(data):
    row={k:v for k,v in data.items() if k not in ('canonical_row','canonical_hash')}
    if canonical(row)!=canonical(data['canonical_row']):raise ValueError('complete canonical identity')
    return sha256(canonical(row))==data['canonical_hash']


class Server:
    def __init__(self):
        self.ratios={};self.compositions={};self.current={};self.receipts={};self.calls=[]
        self.offline=False;self.lose_response=False;self.lose_pointer=False
        self.parameters={};self.fractions={};self.acquisitions={};self.acquisition_by_id={};self.files={};self.blobs={};self.uploads={}
        self.choice=spike_choice()

    def seed(self,client,body=None,sample_id=None):
        r=ratio_detail(client,body,sample_id)
        self.ratios[r['revision_id']]=r
        self.parameters.setdefault(r['parameter_set_id'], dict(**r['parameters'],lab_id=client.lab_id))
        for role in ('ic','ds'):
            run=r[role]
            if run['acquisition_id'] not in self.acquisition_by_id:
                blob_id=uid();self.blobs[blob_id]=b'invented workbook'
                a=dict(id=run['acquisition_id'],lab_id=client.lab_id,fraction_id=r['fraction_id'],element='Pb',role='pb_'+role,files=[])
                f=dict(id=run['file_id'],lab_id=client.lab_id,acquisition_id=a['id'],kind='xls',blob_id=blob_id,original_name=role+'.xlsx')
                a['files'].append(f);self.files[f['id']]=f;self.acquisition_by_id[a['id']]=a
        self.fractions[r['fraction_id']]=dict(id=r['fraction_id'],lab_id=client.lab_id,run_kind='pb_composition',name=r['fraction_name'],sample=dict(id=r['sample_id']))
        return r

    def __call__(self,method,url,headers,data):
        path=urlsplit(url).path;query=parse_qs(urlsplit(url).query)
        self.calls.append((method,path,deepcopy(query)))
        if self.offline:raise OfflineError('Synthetic offline')
        if not headers.get('Authorization'):return Response(401,dict(code='unauthenticated'))
        body=json.loads(data) if data and headers.get('Content-Type')=='application/json' else None
        def error(status,code,detail='Synthetic server refusal'):
            return Response(status,dict(code=code,detail=detail))
        def page(rows):
            start=int(query.get('after',['0'])[0]);h={'X-Next-Cursor':str(start+1)} if start+1<len(rows) else {}
            return Response(200,deepcopy(rows[start:start+1]),h)
        try:
            if path=='/v1/samples':
                samples={r['sample_id']:dict(id=r['sample_id'],name=r['sample_name']) for r in self.ratios.values()}
                return page([r for r in samples.values() if query.get('q',[''])[0].lower() in r['name'].lower()])
            if path=='/v1/fractions':
                return page([dict(f,name=f['name']) for f in self.fractions.values() if f['sample']['id']==query.get('sample',[''])[0]])
            if path=='/v1/tims/pb-ratio-revisions':
                assert method=='GET'
                rows=list(self.ratios.values())
                for k in ('sample_id','fraction_id'):
                    if k in query:rows=[r for r in rows if r[k]==query[k][0]]
                if query.get('current_only',['true'])==['true']:rows=[r for r in rows if r['is_current']]
                return page([{k:v for k,v in r.items() if k not in ('ic','ds','canonical_row','canonical_hash','files','parameters','warnings')} for r in rows])
            if path.startswith('/v1/tims/pb-ratio-revisions/'):
                r=self.ratios.get(path.split('/')[-1])
                return Response(200,deepcopy(r)) if r else error(404,'not_found')
            if path=='/v1/tims/pb-compositions':
                rows=list(self.compositions.values())
                for k in ('fraction_id','lab_id','sample_id'):
                    if k in query:rows=[r for r in rows if r[k]==query[k][0]]
                if query.get('include_superseded',['false'])==['false']:rows=[r for r in rows if self.current.get(r['fraction_id'])==r['revision_id']]
                return page(rows)
            if path==PREFIX+'/parameter-sets':
                validate('ParameterIn',body)
                if sha256(body['canonical_json'])!=body['sha256']:return error(422,'sha256_mismatch')
                if canonical(json.loads(body['canonical_json']))!=body['canonical_json']:return error(422,'validation_failed')
                old=next((p for p in self.parameters.values() if all(p.get(k)==v for k,v in body.items())),None)
                if old:return Response(200,deepcopy(old))
                p=dict(**body,id=uid());self.parameters[p['id']]=p
                return Response(201,p)
            if path==PREFIX+'/pb-composition-revisions':
                validate('CompositionIn',body)
                defaults=dict(parent_revision_id=None,legacy_epsilon_mass=False,cov_alt=None,reported={},diagnostics={},source_ratio_revisions=[],warnings=[],citation=None)
                for k,v in defaults.items():body.setdefault(k,v)
                if not bound(body):return error(422,'sha256_mismatch')
                refs=body['source_ratio_revisions']
                if body['engine']=='idtims' and not refs:return error(422,'validation_failed')
                if len(set(r['revision_id'] for r in refs))!=len(refs):return error(422,'validation_failed')
                target=self.fractions.get(body['fraction_id'])
                if not target or body['parameter_set_id'] not in self.parameters:return error(404,'not_found')
                if body['spike_version_id']!=self.choice['version_id']:return error(404,'not_found')
                if body['spike_content_hash']!=self.choice['content_hash']:return error(422,'sha256_mismatch')
                for i,ref in enumerate(refs):
                    r=self.ratios.get(ref['revision_id'])
                    if not r:return error(422,'validation_failed')
                    if r['content_hash']!=ref['content_hash']:return error(422,'sha256_mismatch')
                    if r['lab_id']!=target['lab_id'] or r['sample_id']!=target['sample']['id']:return error(422,'validation_failed')
                    if i==0:
                        if r['fraction_id']!=body['fraction_id']:return error(422,'validation_failed')
                        if any(body['evidence'].get(role+'_acquisition_id')!=r[role]['acquisition_id'] for role in ('ic','ds')):return error(422,'validation_failed')
                if body['parent_revision_id'] is not None and (body['parent_revision_id'] not in self.compositions or self.compositions[body['parent_revision_id']]['fraction_id']!=body['fraction_id']):return error(404,'not_found')
                for cov in (body['cov'],body['cov_alt']):
                    if cov is not None:
                        a=np.asarray(cov)
                        if a.shape!=(3,3) or not np.array_equal(a,a.T):return error(422,'validation_failed')
                        np.linalg.cholesky(a)
                old=next((r for r in self.compositions.values() if r['content_hash']==body['canonical_hash']),None)
                if old:return Response(200,deepcopy(old))
                r=dict(**deepcopy(body),revision_id=uid(),content_hash=body['canonical_hash'],lab_id=target['lab_id'],
                    sample_id=target['sample']['id'],is_current=False,spike=dict(version_id=body['spike_version_id']))
                self.compositions[r['revision_id']]=r
                if self.lose_response:self.lose_response=False;raise OfflineError('Lost composition reply')
                return Response(201,deepcopy(r))
            if path.endswith('/pb-composition-current'):
                validate('CompositionCurrentIn',body)
                key=body['idempotency_key']
                if key in self.receipts:
                    old,result=self.receipts[key]
                    return Response(200,deepcopy(result)) if body==old else error(409,'idempotency_conflict')
                r=self.compositions.get(body['revision_id']);fraction=path.split('/')[-2]
                if not r or r['fraction_id']!=fraction:return error(404,'not_found')
                if r['content_hash']!=body['canonical_hash']:return error(422,'sha256_mismatch')
                if self.current.get(fraction)!=body['expected_current_id']:return error(409,'current_conflict')
                self.current[fraction]=r['revision_id'];r['is_current']=True
                self.receipts[key]=(deepcopy(body),deepcopy(r))
                if self.lose_pointer:self.lose_pointer=False;raise OfflineError('Lost approval reply')
                return Response(200,deepcopy(r))
            if path.startswith('/v1/fractions/'):
                f=self.fractions.get(path.split('/')[-1]);return Response(200,deepcopy(f)) if f else error(404,'not_found')
            if path==PREFIX+'/uploads':
                if set(body)!=set(('lab_id','sha256','size_bytes')):return error(422,'validation_failed')
                record=dict(**body,id=uid(),received_bytes=0);self.uploads[record['id']]=record
                return Response(201,deepcopy(record))
            if path.startswith(PREFIX+'/uploads/'):
                ident=path.split('/')[-2] if path.endswith('/bytes') else path.split('/')[-1]
                r=self.uploads.get(ident)
                if not r:return error(404,'not_found')
                if method=='PUT':
                    if sha256(data)!=r['sha256'] or len(data)!=r['size_bytes']:return error(422,'sha256_mismatch')
                    r['blob_id']=uid();r['received_bytes']=len(data);self.blobs[r['blob_id']]=data
                return Response(200,deepcopy(r))
            if path==PREFIX+'/acquisitions':
                validate('AcquisitionIn',body)
                if any(f.get('blob_id') not in self.blobs for f in body['files']):return error(404,'not_found')
                expected=sha256(json.dumps(sorted([dict(kind=f['kind'],sha256=sha256(self.blobs[f['blob_id']])) for f in body['files']],key=lambda f:(f['kind'],f['sha256'])),sort_keys=True,separators=(',',':')))
                if body['content_key']!=expected:return error(422,'sha256_mismatch')
                key=body['content_key'];old=self.acquisitions.get(key)
                if old:return Response(200,deepcopy(old))
                a=dict(**body,id=uid());a['files']=[dict(**f,id=uid(),lab_id=body['lab_id'],acquisition_id=a['id']) for f in a['files']]
                self.files.update({f['id']:f for f in a['files']});self.acquisition_by_id[a['id']]=a
                self.acquisitions[key]=a;return Response(201,deepcopy(a))
            if path==PREFIX+'/pb-ratio-revisions':
                validate('PbRatioIn',body)
                body.setdefault('parent_revision_id', None)
                body.setdefault('warnings', [])
                for role in ('ic', 'ds'):
                    if not any(body[role]['masks'].get('forced', [])):
                        body[role]['masks'].pop('forced', None)
                    body[role]['mean_I208S1'] = float(body[role]['mean_I208S1'])
                    for group in ('means', 'se_pct'):
                        body[role][group] = {k:float(v) for k,v in body[role][group].items()}
                if not bound(body):return error(422,'sha256_mismatch')
                target=self.fractions.get(body['fraction_id'])
                if not target:return error(404,'not_found')
                parameter=self.parameters.get(body['parameter_set_id'])
                if not parameter or parameter['lab_id']!=target['lab_id']:return error(404,'not_found')
                parent=body['parent_revision_id']
                if parent is not None and (parent not in self.ratios or self.ratios[parent]['fraction_id']!=target['id']):return error(404,'not_found')
                attached=[self.files.get(body[role]['file_id']) for role in ('ic','ds')]
                if any(f is None or f['lab_id']!=target['lab_id'] for f in attached):return error(422,'validation_failed')
                if target['run_kind']!='pb_composition':return error(422,'validation_failed')
                for role,f in zip(('ic','ds'),attached):
                    run=body[role];a=self.acquisition_by_id.get(run['acquisition_id'])
                    if not a or f['acquisition_id']!=run['acquisition_id']:return error(422,'validation_failed')
                    if (a['fraction_id']!=target['id'] or a['lab_id']!=target['lab_id'] or a['role']!='pb_'+role or a['element']!='Pb' or f['kind']!='xls' or not f.get('blob_id') or sha256(self.blobs.get(f['blob_id'],b''))!=run['sha256']):return error(422,'validation_failed')
                old=next((r for r in self.ratios.values() if r['content_hash']==body['canonical_hash']),None)
                if old:return Response(200,deepcopy(old))
                from types import SimpleNamespace
                r=self.seed(SimpleNamespace(lab_id=target['lab_id']),body,target['sample']['id']);r['is_current']=False
                return Response(201,deepcopy(r))
            raise AssertionError((method,path,body))
        except (ValueError,TypeError,KeyError,ValidationError,np.linalg.LinAlgError) as exc:
            return error(422,'validation_failed',str(exc))
