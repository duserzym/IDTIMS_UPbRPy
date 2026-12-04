"""Qt-free Pb composition workflow, immutable previews and durable publication."""
from __future__ import annotations
import copy
import json
from pathlib import Path
from uuid import uuid4

from IDTIMS_UPbRPy import __version__, spike_registry
from IDTIMS_UPbRPy.pbcomp import load_spike, reduce_pair
from IDTIMS_UPbRPy.pbcomp.shared import combine_shared, reported_combination
from IDTIMS_UPbRPy.pbcomp.wire import bind, composition, read_export
from IDTIMS_UPbRPy.upbdb import canonical, sha256, verify_spike_source, APIError, OfflineError
from idtims_app.database import atomic_write


def local_spikes(registry=None):
    """Offer immutable DS74 versions only, keeping withdrawn versions unavailable."""
    registry = registry or spike_registry.get_registry()
    choices = []
    for spike in registry.spikes.values():
        if spike.spike_type != '74':
            continue
        for v in spike.versions:
            if v.status == 'withdrawn':
                continue
            data = dict(id=spike.id, version=v.version, spike_type='74', ratios={
                k: dict(value=m.value, uncertainty=m.uncertainty, uncertainty_type=m.uncertainty_type)
                for k, m in v.ratios.items()})
            try:
                load_spike(data)
            except (ValueError, TypeError):
                continue  # incomplete calibration is not a usable choice
            choices.append(dict(label=v.key, data=data, version_id=None,
                content_hash=sha256(canonical(data)), current=v.status == 'current'))
    return choices


def online_spikes(client):
    choices = []
    for s in client.spike_solutions():
        if str(s['spike_type']) != '74':
            continue
        for sub in s['subfractions']:
            if sub.get('lab_id') not in (None, client.lab_id):
                continue
            for summary in sub['versions']:
                if summary['status'] == 'withdrawn':
                    continue
                v = client.spike_version(summary['id'])
                verify_spike_source(v)
                if summary['content_sha256'] != v['content_sha256']:
                    raise ValueError('Spike version changed during load.')
                data = dict(id=v['registry_id'], version=v['version'], spike_type='74',
                            ratios=v['composition']['ratios'])
                load_spike(data)
                choices.append(dict(label=f"{s['name']} / {sub['sub_id']} / {v['version']}",
                    data=data, version_id=v['id'], content_hash=v['content_sha256'], proof=v,
                    current=v['is_current']))
    return choices


def validate_spike_choice(choice):
    """Bind the actual numerical calibration to the verified immutable source."""
    load_spike(choice['data'])
    proof = choice.get('proof')
    if proof is not None:
        verify_spike_source(proof)
        expected = dict(id=proof['registry_id'], version=str(proof['version']), spike_type='74',
                        ratios=proof['composition']['ratios'])
        if (canonical(choice['data']) != canonical(expected) or choice.get('version_id') != proof['id'] or
            choice.get('content_hash') != proof['content_sha256']):
            raise ValueError('Selected spike data differs from its verified version. Reload DS74.')
    elif choice.get('version_id') is not None:
        raise ValueError('A database spike requires verified source data.')
    return choice


class CompositionWorkflow:
    """Decisions and results are separate; any input edit invalidates previews."""
    def __init__(self):
        self.records = []
        self.scope = None
        self.spike = None
        self.settings = dict(scheme='hamelin_linear_2025', legacy_epsilon_mass=False,
                             combine=False, inflate=True)
        self.results = []
        self.combined = None
        self.combined_indices = []
        self.combined_alternate = None
        self.drafts = []
        self.reduced_fingerprint = None
        self.offline_path = None
        # Display-only provenance, deliberately excluded from drafts and fingerprints.
        self.preview_context = {}

    def _invalidate(self):
        self.results, self.drafts, self.combined, self.reduced_fingerprint = [], [], None, None
        self.combined_alternate = None
        self.preview_context = {}

    def load_online(self, client, *, sample_id=None, fraction_id=None, pins=None):
        if pins is None and not (sample_id or fraction_id):
            raise ValueError('Choose a sample or fraction UUID.')
        summaries = list(client.pb_ratio_revisions(sample_id=sample_id, fraction_id=fraction_id)) if pins is None else pins
        records = [client.pb_ratio_revision(r['revision_id'], content_hash=r['content_hash']) for r in summaries]
        ids = [r['fraction_id'] for r in records]
        if len(ids) != len(set(ids)):
            raise ValueError('Choose one revision per fraction.')
        if not records:
            raise ValueError('No current measured Pb ratios found.')
        for r in records:
            r['canonical_hash'] = r['content_hash']
        self.records, self.scope, self.offline_path = records, copy.deepcopy(client.scope), None
        self._invalidate()
        return records

    def load_offline(self, path):
        records = read_export(path)
        self.records = [dict(**r['publication'], revision_id=r['revision_id'],
            content_hash=r['publication']['canonical_hash'], sample_name=r['sample_name'],
            fraction_name=r['fraction_name'], parameters=r['parameters'], files=r['files']) for r in records]
        self.scope, self.offline_path = None, str(Path(path).resolve())
        self._invalidate()
        return self.records

    def confirm_spike(self, choice):
        validate_spike_choice(choice)
        self.spike = copy.deepcopy(choice)
        self._invalidate()

    def fingerprint(self):
        return sha256(canonical(dict(records=self.records, spike=self.spike, settings=self.settings)))

    def reduce(self):
        self._invalidate()
        if not self.records or self.spike is None:
            raise ValueError('Load ratios and confirm a DS74 version first.')
        validate_spike_choice(self.spike)
        if (type(self.settings.get('combine')) is not bool or type(self.settings.get('inflate')) is not bool):
            raise ValueError('Combination settings must be boolean.')
        results = [reduce_pair(r['ic'], r['ds'], self.spike['data'],
                    scheme=self.settings['scheme'], legacy_epsilon_mass=self.settings['legacy_epsilon_mass'])
                   for r in self.records]
        combined = None
        if self.settings['combine']:
            indices = self.settings.get('combine_indices', list(range(len(results))))
            if (not isinstance(indices, list) or not indices or len(set(indices)) != len(indices) or
                any(type(i) is not int or not 0 <= i < len(results) for i in indices)):
                raise ValueError('Choose distinct loaded fractions to combine.')
            selected = [self.records[i] for i in indices]
            sample_ids = [r.get('sample_id') for r in selected]
            if any(value is None for value in sample_ids):
                if self.settings.get('confirm_offline_same_sample') is not True:
                    raise ValueError('Confirm that the selected offline fractions belong to one sample before combining.')
            elif len(set(sample_ids)) != 1:
                raise ValueError('Combine only fractions of one sample.')
            evidence = [(r[role]['acquisition_id'], r[role]['file_id']) for r in selected for role in ('ic', 'ds')]
            if len({a for a, _ in evidence}) != len(evidence) or len({f for _, f in evidence}) != len(evidence):
                raise ValueError('Repeated measured evidence cannot be combined twice.')
            combined = combine_shared([results[i] for i in indices], inflate=self.settings['inflate'])
            self.combined_indices = indices
            from dataclasses import replace
            alternate_scheme = 'rudge_exponential' if self.settings['scheme'] == 'hamelin_linear_2025' else 'hamelin_linear_2025'
            alternate = [replace(results[i], parameters={**results[i].parameters, 'scheme': alternate_scheme}) for i in indices]
            self.combined_alternate = combine_shared(alternate, inflate=self.settings['inflate'])
        self.results, self.combined = results, combined
        self.reduced_fingerprint = self.fingerprint()
        return results

    def require_fresh(self):
        if not self.results or self.reduced_fingerprint != self.fingerprint():
            raise ValueError('Inputs or settings changed. Reduce and preview again.')

    def preview(self, client):
        self.preview_context = {}
        self.require_fresh()
        if self.scope is not None and self.scope != client.scope:
            raise ValueError('Use the same server, lab and account as the loaded ratios.')
        if not self.spike.get('version_id') or not self.spike.get('proof'):
            raise ValueError('Confirm a verified database DS74 version before publication.')
        validate_spike_choice(self.spike)
        used_indices = self.combined_indices if self.combined is not None else list(range(len(self.records)))
        sources = [self.records[i] for i in used_indices]
        if any(r.get('revision_id') is None for r in sources):
            raise ValueError('These ratios are unpublished. Synchronize the offline sources before previewing publication.')
        # Refresh immutable evidence and detect changed current sources without
        # substituting any pin. Historical pins require explicit acknowledgement.
        refreshed_sources = {}
        for r in sources:
            fresh = client.pb_ratio_revision(r['revision_id'], content_hash=r['content_hash'])
            if (canonical(fresh['canonical_row']) != canonical(r['canonical_row']) or
                fresh['fraction_id'] != r['fraction_id']):
                raise ValueError('Source fraction identity changed.')
            if not fresh['is_current'] and not self.settings.get('allow_historical_sources', False):
                raise ValueError('A newer measured revision is available. Reload or explicitly allow historical sources.')
            refreshed_sources[r['revision_id']] = fresh
        params = client.pb_parameter_set(self.settings)
        drafts = []
        current_compositions = {}
        rows = [(self.combined_indices[0], self.combined)] if self.combined is not None else list(enumerate(self.results))
        for i, result in rows:
            r = self.records[i]
            indices = self.combined_indices if self.combined is not None else [i]
            current = client.pb_composition_current(r['fraction_id'])
            current_compositions[r['fraction_id']] = current
            expected = current['revision_id'] if current else None
            primary = result.value if self.combined is not None else result.ratios[:3]
            cov = result.covariance.tolist()
            reported = {**result.to_dict(), **reported_combination(result)} if self.combined is not None else {
                'ratios': self.results[i].to_dict()['ratios'],
                'sigma2_abs': self.results[i].to_dict()['sigma2_abs'],
                'rhos': self.results[i].to_dict()['rhos']}
            diagnostics = ({'MSWD': result.MSWD, 'n': result.n,
                            'overdispersion_rel': result.overdispersion_rel, 'shared_spike_covariance': True} if self.combined is not None else {
                k: self.results[i].to_dict()[k] for k in ('p', 'lambda', 'alpha', 'beta', 'eU', 'eM', 'iterations', 'residual')})
            evidence = dict(ic_acquisition_id=r['ic']['acquisition_id'], ds_acquisition_id=r['ds']['acquisition_id'],
                            ic=r['ic'], ds=r['ds'], source_runs=[dict(ic=self.records[j]['ic'], ds=self.records[j]['ds']) for j in indices])
            body = composition(bind(dict(fraction_id=r['fraction_id'], parent_revision_id=expected,
                method='ds74_double_spike', spike_version_id=self.spike['version_id'],
                spike_content_hash=self.spike['content_hash'], scheme=self.settings['scheme'],
                legacy_epsilon_mass=self.settings['legacy_epsilon_mass'],
                r64=float(primary[0]), r74=float(primary[1]), r84=float(primary[2]), cov=cov,
                cov_alt=(self.combined_alternate.covariance.tolist() if self.combined is not None else
                    (self.results[i].VN if self.settings['scheme'] == 'hamelin_linear_2025' else self.results[i].Vu).tolist()), reported=reported, diagnostics=diagnostics, evidence=evidence,
                parameter_set_id=params['id'], source_ratio_revisions=[dict(
                    revision_id=self.records[j]['revision_id'], content_hash=self.records[j]['content_hash']) for j in indices],
                engine='idtims', engine_version=__version__, app_version=__version__, warnings=[
                    w for j in indices for w in self.records[j].get('warnings', [])], citation=None)))
            drafts.append(dict(body=body, expected_current_id=expected, scope=copy.deepcopy(client.scope),
                               spike_verification=copy.deepcopy(self.spike['proof']), spike_data=copy.deepcopy(self.spike['data']),
                               settings=copy.deepcopy(self.settings), parameter_verification={
                                   k: params[k] for k in ('id', 'schema_name', 'schema_version', 'canonical_json', 'sha256')}))
        self.drafts = drafts
        self.preview_context = dict(sources=refreshed_sources, current=current_compositions)
        return copy.deepcopy(drafts)

    def save(self, path):
        if not self.records:
            raise ValueError('Load measured ratios before saving a Pb project.')
        fresh = bool(self.results) and self.reduced_fingerprint == self.fingerprint()
        atomic_write(path, dict(format='idtims-pb-composition/1', records=self.records, scope=self.scope,
            offline_path=self.offline_path,
            spike=self.spike, settings=self.settings, results=[r.to_dict() for r in self.results] if fresh else [],
            combined=self.combined.to_dict() if fresh and self.combined else None))

    @classmethod
    def restore(cls, path):
        data = json.loads(Path(path).read_text())
        if data.get('format') != 'idtims-pb-composition/1':
            raise ValueError('Unsupported Pb composition project.')
        obj = cls()
        obj.records, obj.scope, obj.spike, obj.settings = (data[k] for k in ('records', 'scope', 'spike', 'settings'))
        obj.offline_path = data.get('offline_path')
        from IDTIMS_UPbRPy.pbcomp.wire import ratio, RATIO_FIELDS
        for r in obj.records:
            ratio({k: r[k] for k in (*RATIO_FIELDS, 'parent_revision_id', 'warnings')})
        if obj.spike is not None:
            obj.reduce()  # saved outputs are never trusted as calculations
        return obj


class CompositionOutbox:
    def __init__(self, directory):
        self.directory = Path(directory)

    def enqueue(self, client, drafts, *, make_current=False):
        paths = []
        for draft in drafts:
            composition(draft['body'])
            if draft['scope'] != client.scope:
                raise ValueError('Preview belongs to another connection.')
            path = self.directory / sha256(canonical(client.scope)) / (draft['body']['canonical_hash'] +
                    ('-current.json' if make_current else '-draft.json'))
            if not path.exists():
                atomic_write(path, dict(scope=client.scope, draft=copy.deepcopy(draft), make_current=make_current,
                    pointer_key=str(uuid4()), state='pending', revision=None, error=None), exclusive=True)
            paths.append(path)
        return paths

    def replay(self, client, paths=None):
        root = self.directory / sha256(canonical(client.scope))
        items = [(Path(p), json.loads(Path(p).read_text())) for p in (paths if paths is not None else sorted(root.glob('*.json')))]
        if any(item['scope'] != client.scope for _, item in items):
            raise ValueError('Outbox belongs to another connection.')
        outcomes = []
        for path, item in items:
            if item['state'] in ('done', 'conflict', 'rejected'):
                outcomes.append(item)
                continue
            try:
                draft = item['draft']
                body = composition(draft['body'])
                if (draft['scope'] != client.scope or
                    draft['expected_current_id'] != body['parent_revision_id']):
                    raise ValueError('Queued publication scope or expected pointer differs from preview.')
                from IDTIMS_UPbRPy.pbcomp.wire import parameters
                parameter = parameters(draft['parameter_verification'])
                if (parameter['id'] != body['parameter_set_id'] or
                    parameter['canonical_json'] != canonical(draft['settings'])):
                    raise ValueError('Queued settings differ from the pinned parameters.')
                proof = draft['spike_verification']
                validate_spike_choice(dict(data=draft['spike_data'], proof=proof,
                    version_id=body['spike_version_id'], content_hash=body['spike_content_hash']))
                if proof['id'] != body['spike_version_id'] or proof['content_sha256'] != body['spike_content_hash']:
                    raise ValueError('Queued spike differs from preview.')
                for ref in body['source_ratio_revisions']:
                    r = client.pb_ratio_revision(ref['revision_id'], content_hash=ref['content_hash'])
                    if not r['is_current'] and not draft['settings'].get('allow_historical_sources', False):
                        raise APIError(409, dict(code='stale_ratio', detail='Source ratios changed; reload and review.'))
                if item['revision'] is None:
                    item['revision'] = client.create_pb_composition(body)
                    item['state'] = 'draft'
                    atomic_write(path, item)
                if item['make_current']:
                    client.set_pb_composition_current(body['fraction_id'], item['revision'],
                        expected_current_id=draft['expected_current_id'], idempotency_key=item['pointer_key'])
                item.update(state='done', error=None)
            except OfflineError as exc:
                item['error'] = str(exc)
                atomic_write(path, item)
                outcomes.append(item)
                break
            except APIError as exc:
                item.update(state='conflict' if exc.status == 409 else 'rejected', error=str(exc))
                if exc.status >= 500 or exc.status in (401, 403, 429):
                    item['state'] = 'draft' if item['revision'] else 'pending'
            except (ValueError, KeyError, TypeError) as exc:
                item.update(state='rejected', error=str(exc))
            atomic_write(path, item)
            outcomes.append(item)
        return outcomes
