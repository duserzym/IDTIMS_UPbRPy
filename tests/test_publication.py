"""Publication workbook: BSU table layout with Studio's supplement styling."""
from dataclasses import replace

import pytest

openpyxl = pytest.importorskip('openpyxl')

from IDTIMS_UPbRPy import dates
from idtims_app import publication, reporting
from test_app_reduction import SYNTHETIC, SYNTHETIC_SETTINGS, TEMPLATE, TEMPLATE_SETTINGS, session_for

NAMES = [name for name, _ in publication.SHEETS.values()]


def export(session, path, **options):
    reporting.save(session, path, 'bsu_xlsx', **options)
    return openpyxl.load_workbook(path, rich_text=True)


def rows(sheet):
    return {str(r[0].value): r for r in sheet.iter_rows() if r[0].value is not None}


def headings(sheet):
    return [str(c.value) for c in sheet[3] if c.value is not None]


@pytest.fixture
def template():
    session = session_for(TEMPLATE, TEMPLATE_SETTINGS, strict=True)
    for row in range(len(session.table.frame)):
        session.set_value(row, 'Sample', 'KH2')
    session.reduce()
    return session


def test_layout_follows_the_bsu_table(template, tmp_path):
    book = export(template, tmp_path / 'table.xlsx')
    assert book.sheetnames == NAMES
    sheet = book.active
    assert sheet.title == 'Table S2 U-Pb data' and sheet.freeze_panes == 'B5'
    assert headings(sheet) == [
        'Fraction', 'Detector for Pb', 'Th/U', '206Pb* (×10-13 mol)', 'mol % 206Pb*', 'Pb* (pg)',
        'Pbc (pg)', 'Pb*/Pbc', '206Pb/204Pb', '208Pb/206Pb', '207Pb/206Pb', '±2s (%)', '207Pb/235U',
        '±2s (%)', '206Pb/238U', '±2s (%)', 'corr. coef.', '207Pb/206Pb date (Ma)', '±2s (Ma)',
        '207Pb/235U date (Ma)', '±2s (Ma)', '206Pb/238U date (Ma)', '±2s (Ma)', 'Weight (mg)',
        'U (ppm)', 'Pb (ppm)']
    assert [str(c.value) for c in sheet[2] if c.value] == [
        'Fraction', 'Compositional Parameters', 'Radiogenic Isotope Ratios', 'Dates (Ma)',
        'Weight and concentrations']
    assert [c.value for c in sheet[4]][:10] == ['(a)', None, '(b)', '(c)', '(c)', '(c)', '(c)', '(c)', '(d)', '(e)']
    # Isotope masses are superscript, and fonts and shading are Studio's.
    assert sheet['I3'].value[0].font.vertAlign == 'superscript'
    assert sheet['A3'].font.name == 'Calibri' and sheet['A3'].fill.fgColor.rgb.endswith('EAF0F6')
    grain = template.reduction.grains[0]
    row = rows(sheet)['z2']
    assert row[5].value == grain.Pbr_pg
    assert row[7].value == pytest.approx(row[5].value/row[6].value)


def test_weighted_mean_uses_included_fractions_and_marks_them_bold(template, tmp_path):
    template.set_included('z3', False)
    book = export(template, tmp_path / 'table.xlsx', include_off=True)
    sheet = book.active
    kind = '206Pb/238U (Th-corrected)'
    mean = dates.sample_dates(template.reduction.grains, include={'z2', 'z4', 'z5'}, kinds=(kind,))[kind].result
    heading = sheet['A5'].value
    assert heading.startswith('KH2 (n = 4 fractions, 1 excluded: z3); weighted mean 206Pb/238U (Th-corrected) date')
    assert f'{mean.mean:.2f}'[:-1] in heading and f'MSWD = {mean.mswd:.2f}' in heading and 'n = 3)' in heading
    column = headings(sheet).index('206Pb/238U date (Ma)')
    assert {fid: rows(sheet)[fid][column].font.b for fid in ('z2', 'z3', 'z4', 'z5')} == {
        'z2': True, 'z3': False, 'z4': True, 'z5': True}
    assert not rows(sheet)['z2'][column - 2].font.b
    # The mean follows Review's date and the table's Th choice.
    template.review_kind = '207Pb/206Pb (Th-corrected)'
    sheet = export(template, tmp_path / 'other.xlsx', th_corrected=False).active
    assert 'weighted mean 207Pb/206Pb date' in sheet['A5'].value


def test_dispersed_samples_are_grouped_without_a_mean(tmp_path):
    session = session_for(SYNTHETIC, SYNTHETIC_SETTINGS, strict=False)
    session.set_value(0, 'Sample', '=A1')
    session.reduce()
    book = export(session, tmp_path / 'table.xlsx')
    first = [r[0].value for r in book.active.iter_rows(min_row=5)]
    assert first[0] == '=A1 (n = 1 fraction); no weighted mean (fewer than two dates)'
    assert first[2].startswith('Sample not recorded (n = ') and 'no weighted mean' in first[2]
    assert 'dispersed' in first[2]
    assert not any(c.font.b for c in rows(book.active)['z2'])
    # A sample name that looks like a formula stays text everywhere.
    assert not any(c.data_type == 'f' for sheet in book for r in sheet.iter_rows() for c in r)


def test_total_sample_ratios_are_blank_without_initial_pb(template, tmp_path):
    sheet = export(template, tmp_path / 'table.xlsx')['Table S3 Sample ratios']
    assert headings(sheet) == ['Fraction', '238U/206Pb', '±2s (%)', '207Pb/206Pb', '±2s (%)', 'corr. coef. 8/6-7/6']
    session = session_for(SYNTHETIC, SYNTHETIC_SETTINGS, strict=False)
    session.settings = replace(session.settings, lab_blanks=replace(session.settings.lab_blanks, Pb_blank_total=.5))
    session.reduce()
    table, _ = reporting.bsu(session)
    sheet = export(session, tmp_path / 'initial.xlsx')['Table S3 Sample ratios']
    column = headings(sheet).index('206Pb/204Pb')
    values = table.set_index('Fraction ID')['sample 206Pb/204Pb']
    assert (values > 0).any()
    for fid, value in values.items():
        assert rows(sheet)[fid][column].value == (pytest.approx(value) if value else None)


def test_methods_and_readme_state_the_settings_used(template, tmp_path):
    book = export(template, tmp_path / 'table.xlsx')
    found = {r[1].value: r[2].value for r in book['Table S1 Methods'].iter_rows(min_row=3)}
    assert found['Tracer'].startswith('ET2535 (2535)')
    assert found['Pb blank (pg)'] == '0.5 ± 25% (1s)'
    assert 'D(Th/U)' in found['230Th disequilibrium correction']
    assert found['Laboratory'] == 'not recorded'
    readme = [str(c.value) for r in book['README'].iter_rows() for c in r if c.value is not None]
    assert 'KH2' in readme and all(name in readme for name in NAMES)
    assert any('2 fractions in the project are not in this export' in text for text in readme)


def test_measured_initial_pb_is_written_out_in_the_footnote():
    from common_pb_support import record
    from IDTIMS_UPbRPy.common_pb import pin_records
    from IDTIMS_UPbRPy.settings import CommonPb, ReductionSettings

    settings = ReductionSettings(common_pb=CommonPb.from_pin(pin_records([record()])))
    shown = reporting._footnote_settings(settings).common_pb
    assert (shown.R64c, shown.R74c, shown.R84c) == settings.common_pb.ratios()


def test_nothing_to_export(template, tmp_path):
    for fid in ('z2', 'z3', 'z4', 'z5'):
        template.set_included(fid, False)
    with pytest.raises(ValueError, match='Switch on'):
        export(template, tmp_path / 'table.xlsx')
