"""Dependency-free strict validation of UPbDB's split Pb wire contract.

Matches pb_ratio_schemas.py and CompositionIn in UPbDB. Open extension maps
are finite JSON; every structured request/export rejects extra fields.
"""
import copy
import json
import math
import re
from pathlib import Path, PurePosixPath
from ..upbdb import canonical, sha256, uuid_text
from ._common import INPUT_RATIOS


def fields(value, required, optional=()):
    if not isinstance(value, dict) or set(required) - value.keys() or value.keys() - {*required, *optional}:
        raise ValueError("Unknown or missing structured fields.")
    return copy.deepcopy(value)


def text(value, minimum=0, maximum=500):
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        raise ValueError("Invalid text field.")
    return value


def digest(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError("Invalid SHA256.")
    return value


def number(value, *, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value) or (value <= 0 if positive else value < 0):
        raise ValueError("Expected a finite positive ratio or nonnegative statistic.")
    return float(value)


def run(data):
    d = fields(data, ('acquisition_id', 'file_id', 'sha256', 'sample_serial_number', 'analysis_method',
                     'N1', 'N2', 'N3', 'mean_I208S1', 'means', 'se_pct', 'masks'))
    for k in ('acquisition_id', 'file_id'):
        d[k] = uuid_text(d[k])
    digest(d['sha256'])
    for k in ('sample_serial_number', 'analysis_method'):
        text(d[k])
    for k in ('N1', 'N2', 'N3'):
        if type(d[k]) is not int or not 2 <= d[k] <= 100000:
            raise ValueError('N counts must be strict integers from 2 to 100000.')
    d['mean_I208S1'] = number(d['mean_I208S1'])
    for k in ('means', 'se_pct'):
        d[k] = fields(d[k], INPUT_RATIOS)
        d[k] = {r: number(v, positive=k == 'means') for r, v in d[k].items()}
    m = fields(d['masks'], ('intensity', 'outlier', 'manual'), ('forced',))
    if any(not isinstance(a, list) or len(a) != d['N1'] or any(type(v) is not bool for v in a) for a in m.values()):
        raise ValueError('Each mask must have N1 strict boolean entries.')
    if any(b and not a for a, b in zip(m['intensity'], m['outlier'])):
        raise ValueError('Outlier mask must be a subset of intensity.')
    forced = m.get('forced', [False] * d['N1'])
    if any(f and (a or not b) for a, b, f in zip(m['outlier'], m['manual'], forced)):
        raise ValueError('Forced includes require automatic rejection and no manual exclusion.')
    if sum(m['intensity']) != d['N2'] or sum((a and b) or f for a, b, f in zip(m['outlier'], m['manual'], forced)) != d['N3']:
        raise ValueError('N counts differ from masks.')
    # Preserve the canonical bytes of revisions predating forced includes.
    if not any(forced):
        m.pop('forced', None)
    d['masks'] = m
    return d


def bind(row):
    return {**row, 'canonical_row': copy.deepcopy(row), 'canonical_hash': sha256(canonical(row))}


def verify_bound(data):
    row = {k: v for k, v in data.items() if k not in ('canonical_row', 'canonical_hash')}
    if canonical(row) != canonical(data['canonical_row']):
        raise ValueError('Canonical row must bind the complete normalized publication.')
    if sha256(canonical(row)) != data['canonical_hash']:
        raise ValueError('Canonical row hash differs.')
    return data


RATIO_FIELDS = ('fraction_id', 'parameter_set_id', 'engine', 'engine_version', 'app_version',
                'ic', 'ds', 'canonical_row', 'canonical_hash')


def ratio(data):
    d = fields(data, RATIO_FIELDS, ('parent_revision_id', 'warnings'))
    d.setdefault('parent_revision_id', None)
    d.setdefault('warnings', [])
    for k in ('fraction_id', 'parameter_set_id', 'parent_revision_id'):
        if d[k] is not None:
            d[k] = uuid_text(d[k])
    for k in ('engine', 'engine_version', 'app_version'):
        text(d[k], 1, 200)
    for k in ('ic', 'ds'):
        d[k] = run(d[k])
    if any(d['ic'][k] == d['ds'][k] for k in ('file_id', 'acquisition_id')):
        raise ValueError('IC and DS require distinct acquisitions and workbook files.')
    if not isinstance(d['warnings'], list) or len(d['warnings']) > 1000 or any(not isinstance(v, str) for v in d['warnings']):
        raise ValueError('Invalid ratio warnings.')
    digest(d['canonical_hash'])
    return verify_bound(d)


def parameters(data):
    d = fields(data, ('id', 'schema_name', 'schema_version', 'canonical_json', 'sha256'))
    d['id'] = uuid_text(d['id'])
    text(d['schema_name'], 1, 200)
    text(d['schema_version'], 1, 100)
    from ..upbdb import parse_canonical
    parse_canonical(d['canonical_json'], digest(d['sha256']))
    return d


def read_export(path):
    """Verify every structure/hash and both original byte streams atomically.

    Resolve symlinks inside the export directory before reading any bytes.
    Unpublished local identities can be reduced/exported but never published as
    server provenance. Online mapping is an explicit separate operation.
    """
    path = Path(path)
    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                raise ValueError('Duplicate JSON key.')
            result[k] = v
        return result
    d = fields(json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=pairs), ('format', 'records'))
    if d['format'] != 'filament-pb-ratios/1' or not isinstance(d['records'], list) or not 1 <= len(d['records']) <= 100:
        raise ValueError('Unsupported Pb ratio export.')
    result = []
    root = path.parent.resolve()
    for item in d['records']:
        r = fields(item, ('revision_id', 'sample_name', 'fraction_name', 'publication', 'parameters', 'files'))
        if r['revision_id'] is not None:
            r['revision_id'] = uuid_text(r['revision_id'])
        text(r['sample_name'], 1, 200)
        if not isinstance(r['fraction_name'], str) or not re.fullmatch('[a-z]{1,3}[0-9]{1,3}[a-z]?', r['fraction_name']):
            raise ValueError('Invalid normalized fraction name.')
        r['publication'] = ratio(r['publication'])
        r['parameters'] = parameters(r['parameters'])
        if r['parameters']['id'] != r['publication']['parameter_set_id']:
            raise ValueError('Offline parameter identity differs from publication.')
        r['files'] = fields(r['files'], ('ic', 'ds'))
        for role, item in r['files'].items():
            f = fields(item, ('file_id', 'original_name', 'relative_path', 'sha256', 'size_bytes'))
            f['file_id'] = uuid_text(f['file_id'])
            text(f['original_name'], 1, 500)
            text(f['relative_path'], 1, 1000)
            p = PurePosixPath(f['relative_path'])
            if p.is_absolute() or '..' in p.parts or '\\' in str(p) or ':' in str(p) or not p.parts:
                raise ValueError('Offline files require a safe relative POSIX path.')
            target = (root / str(p)).resolve()
            if not target.is_relative_to(root):
                raise ValueError('Offline file escapes its export directory.')
            if type(f['size_bytes']) is not int or f['size_bytes'] < 0:
                raise ValueError('Invalid original byte size.')
            data = target.read_bytes()
            if len(data) != f['size_bytes'] or sha256(data) != digest(f['sha256']):
                raise ValueError('Original workbook size/hash differs.')
            if any(f[k] != r['publication'][role][k] for k in ('file_id', 'sha256')):
                raise ValueError('Original file differs from measured run.')
        result.append(r)
    ids = [r['publication']['fraction_id'] for r in result]
    if len(ids) != len(set(ids)):
        raise ValueError('Choose one ratio revision per fraction.')
    return result


def covariance(value):
    import numpy as np
    if (not isinstance(value, list) or len(value) != 3 or
        any(not isinstance(r, list) or len(r) != 3 for r in value) or
        any(type(v) not in (int, float) or not math.isfinite(v) for r in value for v in r)):
        raise ValueError('cov must contain a finite 3 by 3 matrix.')
    a = np.asarray(value)
    if not np.array_equal(a, a.T):
        raise ValueError('cov must be symmetric.')
    try:
        np.linalg.cholesky(a)
    except np.linalg.LinAlgError as exc:
        raise ValueError('cov must be positive definite (Cholesky).') from exc
    return value


def composition(data):
    d = fields(data, ('fraction_id', 'method', 'spike_version_id', 'spike_content_hash', 'scheme',
        'r64', 'r74', 'r84', 'cov', 'evidence', 'parameter_set_id', 'engine', 'engine_version',
        'app_version', 'canonical_row', 'canonical_hash'), ('parent_revision_id', 'legacy_epsilon_mass',
        'cov_alt', 'reported', 'diagnostics', 'source_ratio_revisions', 'warnings', 'citation'))
    for k, v in dict(parent_revision_id=None, legacy_epsilon_mass=False, cov_alt=None,
                     reported={}, diagnostics={}, source_ratio_revisions=[], warnings=[], citation=None).items():
        d.setdefault(k, v)
    for k in ('fraction_id', 'spike_version_id', 'parameter_set_id', 'parent_revision_id'):
        if d[k] is not None:
            d[k] = uuid_text(d[k])
    for k in ('r64', 'r74', 'r84'):
        d[k] = number(d[k], positive=True)
    for k in ('spike_content_hash', 'canonical_hash'):
        digest(d[k])
    for k, maximum in (('method', 100), ('engine', 200), ('engine_version', 200), ('app_version', 200)):
        text(d[k], 1, maximum)
    if d['scheme'] not in ('hamelin_linear_2025', 'rudge_exponential') or type(d['legacy_epsilon_mass']) is not bool:
        raise ValueError('Invalid composition scheme/settings.')
    covariance(d['cov'])
    if d['cov_alt'] is not None:
        covariance(d['cov_alt'])
    for k in ('evidence', 'reported', 'diagnostics'):
        if not isinstance(d[k], dict):
            raise ValueError('Expected JSON extension object.')
    if not isinstance(d['warnings'], list) or len(d['warnings']) > 1000:
        raise ValueError('Invalid composition warnings.')
    if d['citation'] is not None and not isinstance(d['citation'], str):
        raise ValueError('Invalid citation.')
    refs = d['source_ratio_revisions']
    if not isinstance(refs, list) or len(refs) > 100:
        raise ValueError('Invalid source ratio revisions.')
    for ref in refs:
        fields(ref, ('revision_id', 'content_hash'))
        ref['revision_id'] = uuid_text(ref['revision_id'])
        digest(ref['content_hash'])
    if len({r['revision_id'] for r in refs}) != len(refs) or (d['engine'] == 'idtims' and not refs):
        raise ValueError('Engine idtims requires distinct source ratio revisions.')
    canonical(d)
    return verify_bound(d)
