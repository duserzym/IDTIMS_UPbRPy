"""Composition tables with round-trip values, 2σ, covariance and pinned settings."""
import csv
import json
import os
from pathlib import Path
import tempfile
from IDTIMS_UPbRPy.pbcomp._common import OUTPUT_RATIOS
from IDTIMS_UPbRPy.upbdb import canonical


def tables(workflow):
    workflow.require_fresh()
    rows = []
    for record, result in zip(workflow.records, workflow.results):
        row = dict(Sample=record['sample_name'], Fraction=record['fraction_name'],
                   fraction_id=record['fraction_id'], source_revision_id=record.get('revision_id'),
                   source_hash=record['content_hash'])
        for ratio, value, error in zip(OUTPUT_RATIOS, result.ratios, result.sigma2):
            row[ratio], row[ratio + ' 2σ abs'] = float(value), float(error)
        row.update({k: float(v) for k, v in zip(('rho64_74', 'rho64_84', 'rho76_86', 'rho46_76'), result.rhos)})
        row.update({k: result.to_dict()[k] for k in ('p', 'lambda', 'alpha', 'beta', 'eU', 'eM')})
        for i in range(3):
            for j in range(3):
                row[f'cov_{i+1}{j+1}'] = float(result.covariance[i, j])
        for role in ('ic', 'ds'):
            for k in ('N1', 'N2', 'N3', 'mean_I208S1'):
                row[f'{role}_{k}'] = record[role][k]
        rows.append(row)
    if workflow.combined:
        from IDTIMS_UPbRPy.pbcomp.shared import reported_combination
        combined = workflow.combined
        reported = reported_combination(combined)
        row = {k: None for k in rows[0]}
        row.update(Sample=workflow.records[workflow.combined_indices[0]]['sample_name'], Fraction='Combined',
            fraction_id=workflow.records[workflow.combined_indices[0]]['fraction_id'],
            source_revision_id=json.dumps([workflow.records[i].get('revision_id') for i in workflow.combined_indices]),
            source_hash=json.dumps([workflow.records[i]['content_hash'] for i in workflow.combined_indices]))
        for ratio in OUTPUT_RATIOS:
            row[ratio] = reported['ratios'][ratio]
            row[ratio + ' 2σ abs'] = reported['sigma2_abs'][ratio]
        row.update(reported['rhos'])
        for i in range(3):
            for j in range(3):
                row[f'cov_{i+1}{j+1}'] = float(combined.covariance[i,j])
        rows.append(row)
    from IDTIMS_UPbRPy import __version__ as engine_version
    from idtims_app import __version__ as app_version
    settings = {**workflow.settings, 'engine': 'idtims', 'engine_version': engine_version, 'app_version': app_version, 'spike': workflow.spike['label'],
                'spike_version_id': workflow.spike.get('version_id'), 'spike_hash': workflow.spike['content_hash'],
                'uncertainty': '2σ absolute; covariances 1σ absolute',
                'sources': [dict(revision_id=r.get('revision_id'), content_hash=r['content_hash']) for r in workflow.records]}
    if workflow.combined:
        settings['combined'] = {**workflow.combined.to_dict(), **reported_combination(workflow.combined)}
    return rows, settings


def export_tables(workflow, path):
    rows, settings = tables(workflow)
    path = Path(path)
    if path.suffix.lower() not in ('.csv', '.xlsx'):
        raise ValueError('Choose CSV or XLSX.')
    # Both CSV tables are staged before replacement. XLSX carries separate sheets.
    staged = []
    try:
        def temporary(target):
            handle = tempfile.NamedTemporaryFile(dir=target.parent, suffix=target.suffix, delete=False)
            handle.close()
            staged.append((Path(handle.name), target))
            return Path(handle.name)
        output = temporary(path)
        if path.suffix.lower() == '.csv':
            with output.open('w', newline='', encoding='utf-8-sig') as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows({k:("'"+v if isinstance(v,str) and v.startswith(('=', '+', '-', '@')) else v)
                                  for k,v in row.items()} for row in rows)
            sidecar = temporary(path.with_name(path.stem + '.settings.csv'))
            with sidecar.open('w', newline='', encoding='utf-8-sig') as f:
                writer = csv.writer(f)
                writer.writerow(['Setting', 'Value'])
                writer.writerows((k, json.dumps(v, ensure_ascii=False, allow_nan=False)) for k, v in settings.items())
        else:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            book = Workbook()
            sheet = book.active
            sheet.title = 'Compositions'
            sheet.append(list(rows[0]))
            for row in rows:
                sheet.append(list(row.values()))
            sheet = book.create_sheet('Settings')
            sheet.append(['Setting', 'Value'])
            for k, v in settings.items():
                sheet.append([k, json.dumps(v, ensure_ascii=False, allow_nan=False)])
            if workflow.combined:
                c = workflow.combined
                sheet = book.create_sheet('Combined')
                sheet.append(['206Pb/204Pb', '207Pb/204Pb', '208Pb/204Pb', 'MSWD', 'n', 'relative dispersion'])
                sheet.append([*map(float, c.value), c.MSWD, c.n, c.overdispersion_rel])
                sheet.append(['1σ absolute covariance'])
                for row in c.covariance.tolist():
                    sheet.append(row)
            for sheet in book:
                sheet.freeze_panes = 'B2'
                sheet.auto_filter.ref = sheet.dimensions
                for cell in sheet[1]:
                    cell.font = Font(bold=True, color='FFFFFF')
                    cell.fill = PatternFill('solid', fgColor='34576C')
                    cell.alignment = Alignment(wrap_text=True)
                sheet.row_dimensions[1].height = 32
                for col in sheet.columns:
                    sheet.column_dimensions[col[0].column_letter].width = 24
                for row in sheet.iter_rows(min_row=2):
                    for cell in row:
                        if isinstance(cell.value, str):
                            cell.data_type = 's'
                        if isinstance(cell.value, float):
                            cell.number_format = '0.00000000000000E+00'
            book.save(output)
            book.close()
        for source, target in staged:
            os.replace(source, target)
    finally:
        for source, _ in staged:
            source.unlink(missing_ok=True)
    return path
