"""Validate optional filament-strict/1 evidence at reader and engine boundaries."""
import json
import re

POLICY = 'filament-strict/1'
COLUMNS = ['Pb Selection Policy', 'Pb Strict Group Consistent', 'Pb Loose Selection Mismatch',
           'Pb Selection Provenance', 'Selection Archive']


def present(value):
    return value is not None and str(value).strip().lower() not in ('', 'nan', 'none', '<na>')


def validate_selection(row):
    """Raise for inconsistent new-policy evidence; return disclosure notes.

    Old-format rows keep their original behavior. Missing evidence is unknown,
    never inferred from a count, a rho value, or a `shared` string.
    """
    if not present(row.get('Pb Selection Policy')):
        return []
    policy = row['Pb Selection Policy']
    if policy != POLICY:
        raise ValueError(f'Unsupported Pb Selection Policy: {policy}')
    flag = str(row.get('Pb Strict Group Consistent', '')).strip().lower()
    loose = str(row.get('Pb Loose Selection Mismatch', '')).strip().lower()
    if flag == 'false' or present(row.get('Selection Archive')):
        raise ValueError('Pb strict group is inconsistent: frozen per_ratio archive cannot be reduced')
    if flag not in ('true', '', 'nan', 'none', '<na>') or loose not in ('true', 'false', '', 'nan', 'none', '<na>'):
        raise ValueError('Pb selection flags must be true, false, or missing (unknown)')
    notes = []
    if flag != 'true':
        notes.append('Pb strict group consistency evidence is unknown')
    if loose == 'true':
        notes.append('Pb loose selection mismatch: measured rho uses overlap cycles; mixed-mask mean covariance is approximate')
    elif loose != 'false':
        notes.append('Pb loose selection mismatch evidence is unknown')
    raw = row.get('Pb Selection Provenance')
    if not present(raw):
        notes.append('Pb retained-row hashes, group counts and pair overlaps are unknown')
        return notes
    try:
        evidence = json.loads(raw)
        if evidence.get('policy') != POLICY:
            raise ValueError('provenance policy does not match')
        if evidence.get('strict_consistent') is not True:
            raise ValueError('strict group provenance is inconsistent')
        if loose in ('true', 'false') and evidence.get('loose_mismatch') != (loose == 'true'):
            raise ValueError('loose mismatch flag contradicts provenance')
        if evidence.get('statistics') not in ('arithmetic', 'geometric') or evidence.get('se') != 'empirical 1SE':
            raise ValueError('unknown statistics or standard-error basis')
        statistic = row.get('Pb Mean Statistic')
        if present(statistic) and statistic != evidence['statistics']:
            raise ValueError('statistics basis contradicts provenance')
        strict = evidence['strict_members']
        members = evidence['members']
        if not strict or len(set(strict)) != len(strict):
            raise ValueError('strict group is empty or duplicated')
        hashes, counts, orientations = set(), set(), set()
        for key in strict:
            member = members[key]
            digest, n = member['retained_rows_sha256'], member['n']
            if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
                raise ValueError('invalid retained-row SHA256')
            if type(n) is not int or n < 0:
                raise ValueError('invalid group count')
            hashes.add(digest)
            counts.add(n)
            orientations.add(frozenset(member['orientation']))
        if len(hashes) != 1 or len(counts) != 1:
            raise ValueError('strict retained-row hashes or n differ')
        required = {frozenset(p) for p in ((206,204),(204,205),(206,207),(207,205),(206,205))}
        if str(row.get('Spike Type')) in ('2535', '2535.0') or evidence.get('spike_type') != '535':
            if present(row.get('202Pb/205Pb Mean')):
                required.add(frozenset((202,205)))
        if not required <= orientations:
            raise ValueError('strict provenance omits a required ratio, including direct 206/205')
        for pair, n in evidence['pair_overlap_n'].items():
            a, b = pair.split('|')
            if type(n) is not int or not 0 <= n <= min(members[a]['n'], members[b]['n']):
                raise ValueError('invalid overlap count')
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise ValueError(f'Invalid Pb selection provenance: {error}') from error
    return notes
