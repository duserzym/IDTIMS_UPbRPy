"""Explicit local-to-online evidence mapping for unpublished filament exports.

Journal each step before advancing. Repeated requests use content identities and
stable idempotency keys; synchronization publishes drafts, never current pointers.
"""
import copy
import json
from pathlib import Path
from uuid import uuid4
from IDTIMS_UPbRPy.upbdb import PREFIX, canonical, sha256, uuid_text
from IDTIMS_UPbRPy.pbcomp.wire import read_export, ratio, bind
from idtims_app.database import atomic_write


def synchronize(workflow, client, mapping, directory):
    if not workflow.offline_path:
        raise ValueError('Open the original filament export before synchronizing.')
    originals = read_export(workflow.offline_path)  # reverify bytes before staging
    if set(mapping) != {r['publication']['fraction_id'] for r in originals}:
        raise ValueError('Map every local fraction to an online fraction UUID.')
    targets = {}
    for local, remote in mapping.items():
        target = client.request('GET', '/v1/fractions/' + uuid_text(remote)).body
        if target['lab_id'] != client.lab_id or target['run_kind'] != 'pb_composition':
            raise ValueError('Choose a Pb composition fraction in this lab.')
        targets[local] = target
    if len({t['id'] for t in targets.values()}) != len(targets):
        raise ValueError('Each local fraction needs a distinct online fraction.')
    identity = dict(scope=client.scope, mapping=mapping,
                    sources=[r['publication']['canonical_hash'] for r in originals])
    root = Path(directory) / sha256(canonical(identity))
    journal = root / 'sync.json'
    if journal.exists():
        state = json.loads(journal.read_text())
        if state['identity'] != identity:
            raise ValueError('Synchronization journal belongs to different inputs.')
    else:
        state = dict(identity=identity, originals=originals, mappings={}, publications={}, keys={})
        atomic_write(journal, state)
    result = []
    for r in originals:
        local = r['publication']['fraction_id']
        target = targets[local]
        if local not in state['publications']:
            body = copy.deepcopy({k:v for k,v in r['publication'].items() if k not in ('canonical_row','canonical_hash')})
            body['fraction_id'] = target['id']
            # A local parent is never claimed as a remote revision.
            body['parent_revision_id'] = None
            mapped = state['mappings'].setdefault(local, {})
            for role in ('ic', 'ds'):
                if role in mapped:
                    body[role].update(mapped[role])
                    continue
                file = r['files'][role]
                data = (Path(workflow.offline_path).parent / file['relative_path']).read_bytes()
                if sha256(data) != file['sha256']:
                    raise ValueError('Original changed during synchronization.')
                stage = root / (file['sha256'] + '.xlsx')
                if not stage.exists():
                    stage.parent.mkdir(parents=True, exist_ok=True)
                    stage.write_bytes(data)
                upload_key = local + ':' + role + ':upload'
                def save_upload(record):
                    state['keys'][upload_key] = record['id']
                    atomic_write(journal, state)
                blob = client.upload(data, upload_id=state['keys'].get(upload_key), session_created=save_upload)
                content_key = sha256(json.dumps([dict(kind='xls',sha256=file['sha256'])],sort_keys=True,separators=(',',':')))
                key = state['keys'].setdefault(local + ':' + role + ':acquisition', str(uuid4()))
                atomic_write(journal, state)
                acquisition = client.request('POST', PREFIX + '/acquisitions', dict(lab_id=client.lab_id,
                    fraction_id=target['id'], element='Pb', role='pb_' + role, run_name=file['original_name'],
                    content_key=content_key, files=[dict(kind='xls',blob_id=blob['blob_id'],original_name=file['original_name'])]),
                    headers={'Idempotency-Key':key}).body
                if acquisition['fraction_id'] != target['id'] or acquisition['role'] != 'pb_'+role or acquisition['element'] != 'Pb':
                    raise ValueError('Existing acquisition has a different fraction or role. Reconcile its link explicitly.')
                f = next((f for f in acquisition['files'] if f['kind']=='xls' and f.get('blob_id') == blob['blob_id']), None)
                if f is None:
                    raise ValueError('Acquisition is missing its original workbook.')
                mapped[role] = dict(acquisition_id=acquisition['id'], file_id=f['id'])
                body[role].update(mapped[role])
                atomic_write(journal, state)
            p = r['parameters']
            parameter = client.request('POST', PREFIX+'/parameter-sets',dict(lab_id=client.lab_id,
                **{k:p[k] for k in ('schema_name','schema_version','canonical_json','sha256')})).body
            mapped['parameter_set_id'] = parameter['id']
            body['parameter_set_id'] = parameter['id']
            publication = ratio(bind(body))
            revision = client.request('POST', PREFIX+'/pb-ratio-revisions', publication).body
            if revision['content_hash'] != publication['canonical_hash']:
                raise ValueError('Published ratio differs from mapped evidence.')
            state['publications'][local] = dict(revision_id=revision['revision_id'], content_hash=revision['content_hash'])
            atomic_write(journal, state)
        result.append(state['publications'][local])
    # Install all pins together only after every source was published. Keep the
    # original export and its full local identity unchanged in the audit journal.
    workflow.load_online(client, pins=result)
    # Newly synchronized sources are drafts: explicit historical-source decision
    # is required to publish without selecting them current in the producer.
    workflow.settings['allow_historical_sources'] = True
    return copy.deepcopy(state)
