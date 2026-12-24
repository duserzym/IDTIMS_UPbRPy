"""Publication workbook: the BSU data table, styled like UPbRPy Studio's exports.

The U-Pb sheet follows the 'U-Pb Data Table Output' tab of the BSU UPbR
workbooks and the data tables published from them: column order, header groups,
lettered footnotes, number formats, sample heading rows, and bold for the
dates used in a weighted mean. Fonts, header shading, sheet names and the
README and Methods sheets follow Studio's laser ablation supplement, so tables
from the two methods can sit side by side in one paper.

Every number is read from the reduced grains through `reporting.bsu`; nothing
is recomputed here except the per-sample weighted mean, which comes from
`IDTIMS_UPbRPy.dates.sample_dates`.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date

from IDTIMS_UPbRPy import constants, dates, export

SHEETS = {
    "readme": ("README", "Citation, provenance, samples and conventions"),
    "methods": ("Table S1 Methods", "Tracer, blanks, corrections, constants and uncertainty propagation"),
    "data": ("Table S2 U-Pb data", "Compositions, radiogenic isotope ratios and dates of every exported fraction"),
    "ratios": ("Table S3 Sample ratios", "Total sample (radiogenic + initial Pb) ratios for isochrons"),
    "fractions": ("Table S4 Fractions", "Source, chemistry, detector and tracer of each fraction"),
}
NOT_RECORDED = "not recorded"
NO_SAMPLE = "Sample not recorded"
# Studio gives no weighted mean below this probability of fit.
MIN_PROBABILITY = 0.001
_SAMPLE_RATIO_BLOCKS = (
    ("238U/206Pb, 207Pb/206Pb, 204Pb/206Pb", "Y", "AG"),
    ("238U/204Pb, 206Pb/204Pb", "AI", "AM"),
    ("235U/204Pb, 207Pb/204Pb", "AO", "AS"),
    ("206Pb/204Pb, 207Pb/204Pb", "AU", "AY"),
    ("206Pb/204Pb, 208Pb/204Pb", "BA", "BE"),
)
_DETECTORS = {"D": "Daly", "F": "Faraday"}


@dataclass(frozen=True)
class Column:
    """One displayed column: `key` finds its value in a record."""
    key: str
    group: str
    label: str
    note: str = ""
    number_format: str = "General"


@dataclass(frozen=True)
class SampleSummary:
    """One sample's exported fractions and its weighted mean, when it has one."""
    name: str
    fraction_ids: tuple
    excluded: tuple
    used: tuple
    text: str

    @property
    def heading(self):
        n = len(self.fraction_ids)
        counts = f"n = {n} fraction{'s' if n != 1 else ''}"
        if self.excluded:
            counts += f", {len(self.excluded)} excluded: {', '.join(self.excluded)}"
        return f"{self.name} ({counts}); {self.text}"


def _present(value):
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return False
    return not isinstance(value, str) or bool(value.strip())


def _mswd(value):
    return f"{value:.2f}" if value < 100 else f"{value:.0f}"


def _column_number(letters):
    number = 0
    for letter in letters:
        number = 26*number + ord(letter) - 64
    return number


def _number_format(spec):
    """Number formats of the BSU output tab, by quantity."""
    if spec.key in ("Pbc (pg)", "mol % 206Pb*"):
        return "0.00"
    if spec.key == "206Pb* (x10-13 mol)":
        return "0.0000"
    if spec.key == "Pb*/Pbc":
        return "[<10]0.00;[<100]0.0;0"
    if spec.key == "206Pb/204Pb":
        return "0"
    if spec.key == "% discordance":
        return "0.00"
    if spec.unit.startswith("Ma"):
        return "0.00"
    if spec.kind in ("uncertainty", "correlation") or spec.key in ("Th/U", "208Pb/206Pb") or not spec.group:
        return "0.000"
    # 204Pb-normalized ratios run from about 10 to 100 000.
    if spec.label.endswith("/204Pb"):
        return "[<100]0.000;0.0"
    return "0.000000"


def _label(spec):
    """Heading text in Studio's wording: '±2s' with its unit."""
    if spec.kind == "uncertainty":
        return "±2s (Ma)" if spec.unit.startswith("Ma") else "±2s (%)"
    return {"206Pb* (x10-13 mol)": "206Pb* (×10^-13 mol)", "corr. coef. 7/5-6/8": "corr. coef.",
            "207Pb/206Pb date": "207Pb/206Pb date (Ma)", "207Pb/235U date": "207Pb/235U date (Ma)",
            "206Pb/238U date": "206Pb/238U date (Ma)", "% discordance": "Discordance (%)",
            "Wt. (mg)": "Weight (mg)"}.get(spec.key, spec.label)


def heading_segments(text):
    """(text, script) runs; isotope masses and powers are superscript, 'c' of Pbc subscript."""
    out, end = [], 0
    for match in re.finditer(r"(?<![\w.])\d{2,3}(?=[A-Z][a-z]?)|\^-?\d+|(?<=Pb)c\b", text):
        if match.start() > end:
            out.append((text[end:match.start()], None))
        out.append((match.group().lstrip("^"),
                    "subscript" if match.group() == "c" else "superscript"))
        end = match.end()
    if end < len(text):
        out.append((text[end:], None))
    return out


def data_columns(include_discordance=False):
    """Columns of the U-Pb sheet in the order of the BSU table."""
    out = [Column("Fraction ID", export.IDENTIFIER_GROUP, "Fraction", "a"),
           Column("detector", export.IDENTIFIER_GROUP, "Detector for Pb"),
           Column("Chemical Abrasion Temperature (°C)", export.IDENTIFIER_GROUP,
                  "Chemical abrasion (°C)", number_format="0"),
           Column("Source Spot", export.IDENTIFIER_GROUP, "LA-ICP-MS spot")]
    for spec in export.bsu_columns(include_discordance):
        if spec.key.startswith("sample "):
            continue
        if spec.key == "Pb*/Pbc":
            out.append(Column("Pb* (pg)", spec.group, "Pb* (pg)", "c", "0.0"))
        out.append(Column(spec.key, spec.group or "Weight and concentrations", _label(spec),
                          spec.note, _number_format(spec)))
    # The published tables give Pb* and Pbc before their ratio.
    keys = [c.key for c in out]
    ratio = out.pop(keys.index("Pb*/Pbc"))
    out.insert([c.key for c in out].index("Pbc (pg)") + 1, ratio)
    return out


def ratio_columns():
    """Total sample ratios, one header group per isochron block of the BSU table."""
    out = [Column("Fraction ID", export.IDENTIFIER_GROUP, "Fraction", "a")]
    for spec in export.BSU_COLUMNS:
        if spec.key.startswith("sample "):
            position = _column_number(spec.sheet_column)
            group = next(name for name, first, last in _SAMPLE_RATIO_BLOCKS
                         if _column_number(first) <= position <= _column_number(last))
            out.append(Column(spec.key, group, _label(spec), spec.note, _number_format(spec)))
    return out


def date_kind(session, th_corrected):
    """Review's weighted-mean date, with the 230Th choice of the exported table."""
    base = session.review_date_kind().removesuffix(" (Th-corrected)")
    corrected = f"{base} (Th-corrected)"
    return corrected if th_corrected and corrected in dates.DATE_KINDS else base


def summarize_sample(name, grains, included, kind):
    """Weighted mean of one sample, or why there is none."""
    ids = tuple(str(g.id) for g in grains)
    excluded = tuple(fid for fid in ids if fid not in included)
    result = dates.sample_dates(grains, include=set(ids) - set(excluded), kinds=(kind,))[kind]
    mean = result.result
    used = ()
    if mean is None or mean.n < 2:
        text = "no weighted mean (fewer than two dates)"
    elif mean.probability_of_fit >= MIN_PROBABILITY:
        used = tuple(str(fid) for fid in result.fraction_ids)
        digits = 3 if 2*mean.sigma < 0.1 else 2
        text = (f"weighted mean {kind} date = {mean.mean:.{digits}f} ± {2*mean.sigma:.{digits}f} Ma "
                f"(2s analytical; MSWD = {_mswd(mean.mswd)}, probability of fit = "
                f"{mean.probability_of_fit:.2f}, n = {mean.n})")
    else:
        text = f"dispersed {kind} dates: MSWD = {_mswd(mean.mswd)}, n = {mean.n}; no weighted mean"
    return SampleSummary(name, ids, excluded, used, text)


def _frame_row(session, fraction_id):
    frame = session.table.frame
    row = frame.loc[frame["Fraction ID"].astype(str) == fraction_id]
    return row.iloc[0].to_dict() if len(row) else {}


def _records(session, table, grains):
    """One display record per grain: BSU values, identifiers and fraction details."""
    records = []
    for (_, values), grain in zip(table.iterrows(), grains):
        record = {**_frame_row(session, str(grain.id)), **values.to_dict()}
        record["Pb* (pg)"] = float(grain.Pbr_pg)
        collector = str(getattr(grain, "collector", "") or "")
        detail = record.get("Pb Collector Detail")
        record["detector"] = detail if _present(detail) else _DETECTORS.get(collector, collector)
        record["tracer"] = f"{grain.spike_name} ({int(grain.spike_type)})"
        for column in export.BSU_COLUMNS:
            # Without initial Pb the BSU table stores 0 for ratios to 204Pb.
            # They are undefined, so a published table leaves them blank.
            if column.key.startswith("sample ") and record[column.key] == 0:
                record[column.key] = math.nan
        name = record.get("Sample")
        record["Sample"] = str(name).strip() if _present(name) else NO_SAMPLE
        records.append(record)
    return records


def _unique(records, *names):
    values = []
    for record in records:
        parts = [str(record[n]).strip() for n in names if _present(record.get(n))]
        if parts:
            values.append(" ".join(parts))
    return "; ".join(dict.fromkeys(values)) or NOT_RECORDED


def _step(records, name):
    """Annealing or abrasion: description, temperature and duration, as recorded."""
    values = []
    for record in records:
        parts = [str(record[name])] if _present(record.get(name)) else []
        for suffix, unit in (("Temperature (°C)", "°C"), ("Duration (h)", "h")):
            value = record.get(f"{name} {suffix}")
            if _present(value):
                parts.append(f"{float(value):g} {unit}")
        if parts:
            values.append(", ".join(parts))
    return "; ".join(dict.fromkeys(values)) or NOT_RECORDED


def methods(session, grains, records, notes):
    """(section, parameter, value, source) rows of the Methods sheet."""
    from idtims_app import __version__

    settings, reduction = session.settings, "reduction settings"
    fractionation, blanks, common = settings.fractionation, settings.lab_blanks, settings.common_pb
    grain = grains[0]
    types = {int(g.spike_type) for g in grains}
    prep, spectrometry, tracer, blank, constant, uncertainty, processing = (
        "Laboratory and sample preparation", "Mass spectrometry", "Tracer and mass fractionation",
        "Blank and initial Pb", "Decay constants and isotope ratios", "Uncertainty and dates",
        "Data processing")
    rows = [
        (prep, "Laboratory", NOT_RECORDED, ""),
        (prep, "Annealing", _step(records, "Annealing"), "fraction table"),
        (prep, "Chemical abrasion", _step(records, "Chemical Abrasion"), "fraction table"),
        (spectrometry, "Instrument", _unique(records, "Instrument"), "fraction table"),
        (spectrometry, "Detector for Pb", _unique(records, "detector"), "fraction table"),
        (spectrometry, "Pb method", _unique(records, "Pb Method"), "fraction table"),
        (spectrometry, "U method", _unique(records, "U Method"), "fraction table"),
        (tracer, "Tracer", _unique(records, "tracer")
         + (f"; table version {settings.spike_version}" if settings.spike_version else ""), reduction),
    ]
    if types - {2535}:
        collectors = {str(g.collector) for g in grains if int(g.spike_type) != 2535}
        for code, name in _DETECTORS.items():
            if code in collectors:
                value = getattr(fractionation, f"FPb_{name}")
                error = getattr(fractionation, f"FPb_{name}_std")
                rows.append((tracer, f"Pb fractionation, {name} (%/amu)", f"{value:g} ± {error:g} (1s)", reduction))
    if 2535 in types:
        rows.append((tracer, "Pb fractionation, 202Pb-205Pb tracer",
                     "linear, from the measured 202Pb/205Pb of each fraction", reduction))
    rows.append((tracer, "U fractionation", "from the measured 233U/235U of the double spike", reduction))
    rows += [
        (blank, "Pb blank (pg)", f"{blanks.Pb_blank_total:g} ± {blanks.Pb_blank_total_std_rel:g}% (1s)", reduction),
        (blank, "U blank (pg)", f"{blanks.U_blank_total:g} ± {blanks.U_blank_total_std_rel:g}% (1s)", reduction)]
    for name, attribute in (("206Pb/204Pb", "R64b"), ("207Pb/204Pb", "R74b"), ("208Pb/204Pb", "R84b")):
        rows.append((blank, f"Blank {name}", f"{getattr(blanks, attribute):.5g} ± "
                     f"{getattr(blanks, attribute + '_std_rel'):.2g}% (1s)", reduction))
    model = {"stacey_kramers": f"Stacey and Kramers (1975) at {common.age_Ga} Ga",
             "measured": "measured composition", "explicit": "entered composition"}[common.model]
    rows.append((blank, "Common Pb above the blank", model, reduction))
    initial = common.as_dict()
    for name, attribute in (("206Pb/204Pb", "R64c"), ("207Pb/204Pb", "R74c"), ("208Pb/204Pb", "R84c")):
        rows.append((blank, f"Initial {name}", f"{initial[attribute]:.5g} ± "
                     f"{initial[attribute + '_std_rel']:.2g}% (1s)", reduction))
    for name in ("238", "235", "230"):
        value = getattr(grain, f"lambda_{name}", None) or getattr(constants, f"lambda_{name}")
        rows.append((constant, f"λ{name} (1/yr)", f"{value:.5e}"
                     + (" (Jaffey et al., 1971)" if name != "230" else ""), "reduction record"))
    rows.append((constant, "238U/235U", f"{grain.common_U238_U235:g}", "reduction record"))
    correction = settings.th_correction
    if correction.kind == "D":
        value = f"D(Th/U) mineral/melt = {correction.D_Th_U:g} ± {correction.D_Th_U_std:g} (1s)"
    elif correction.kind == "magma":
        value = f"Th/U of the magma = {correction.Th_U_magma:g} ± {correction.Th_U_magma_std:g} (1s)"
    else:
        value = "none"
    text = dict(notes)
    rows += [
        (uncertainty, "230Th disequilibrium correction", value, reduction),
        (uncertainty, "Propagation", text["f"], "reduction record"),
        (uncertainty, "Covariance mode", "strict" if session.reduction.strict else
         "diagnostic; uncertainties are not certified", reduction),
        (uncertainty, "Weighted means", "Inverse-variance means of the included fractions, with analytical "
         "uncertainty only. No mean is given for fewer than two dates or a probability of fit below "
         f"{MIN_PROBABILITY:g}.", "export"),
        (processing, "Software", f"ID-TIMS Reduction {__version__}", "reduction record"),
        (processing, "Raw data software", _unique(records, "Raw App"), "fraction table"),
        (processing, "U oxide correction and ratio means", notes[-1][1], "fraction table"),
    ]
    return rows


class _Book:
    """Studio's supplement formatting, written with openpyxl."""

    def __init__(self):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

        self.workbook = Workbook()
        self.workbook.remove(self.workbook.active)
        self.body_font, self.bold_font = Font("Calibri", 10), Font("Calibri", 10, bold=True)
        self.title_font = Font("Calibri", 13, bold=True)
        self.shade = PatternFill("solid", fgColor="EAF0F6")
        self.rule = Border(bottom=Side("thin", color="D0D5DB"))
        self.wrap = Alignment(wrap_text=True, vertical="top")
        self.center = Alignment(horizontal="center", vertical="center", wrap_text=True)
        self.middle = Alignment(horizontal="center", vertical="top")

    def sheet(self, key, title, last, *, header_rows, freeze, portrait=False):
        name = SHEETS[key][0]
        sheet = self.workbook.create_sheet(name)
        sheet.sheet_view.showGridLines = False
        self.line(sheet, 1, title, last, font=self.title_font, height=36)
        sheet.freeze_panes = freeze
        sheet.page_setup.orientation = "portrait" if portrait else "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_LETTER
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.print_title_rows = f"1:{header_rows}"
        for side in ("left", "right"):
            setattr(sheet.page_margins, side, .25)
        for side in ("top", "bottom"):
            setattr(sheet.page_margins, side, .5)
        sheet.oddFooter.center.text = "&A, page &P of &N"
        return sheet

    def write(self, sheet, row, col, value, *, font=None, header=False, alignment=None, number_format=None):
        cell = sheet.cell(row, col)
        if _present(value):
            cell.value = value
            if isinstance(value, str):
                # Recorded text is never a formula, even when it starts with '='.
                cell.data_type = "s"
        cell.font = font or (self.bold_font if header else self.body_font)
        cell.alignment = alignment or self.wrap
        if header:
            cell.fill, cell.border = self.shade, self.rule
        if number_format:
            cell.number_format = number_format
        return cell

    def merge(self, sheet, row, first, last, text, **options):
        for col in range(first, last + 1):
            self.write(sheet, row, col, text if col == first else None, **options)
        if last > first:
            sheet.merge_cells(start_row=row, end_row=row, start_column=first, end_column=last)

    def line(self, sheet, row, text, last, *, height=None, **options):
        self.merge(sheet, row, 1, last, text, **options)
        width = sum(sheet.column_dimensions[_letter(c)].width for c in range(1, last + 1))
        sheet.row_dimensions[row].height = height or max(16, 14*math.ceil(.95*len(text)/width))

    def heading(self, sheet, row, col, text):
        from openpyxl.cell.rich_text import CellRichText, TextBlock
        from openpyxl.cell.text import InlineFont

        cell = self.write(sheet, row, col, None, header=True, alignment=self.center)
        segments = heading_segments(text)
        if any(script for _, script in segments):
            cell.value = CellRichText(*(TextBlock(InlineFont(rFont="Calibri", sz=10, b=True, vertAlign=script), run)
                                        for run, script in segments))
        else:
            cell.value = text

    def finish(self, sheet, row, last):
        sheet.print_area = f"A1:{_letter(last)}{row}"


def _letter(column):
    from openpyxl.utils import get_column_letter
    return get_column_letter(column)


def _write_table(book, key, title, columns, summaries, records, notes, closing=(), bold=None):
    """A grouped table: header group, heading and note rows, then samples and footnotes."""
    columns = [c for c in columns if c.key == "Fraction ID" or any(_present(r.get(c.key)) for r in records)]
    last = max(len(columns), 8)
    by_id = {str(r["Fraction ID"]): r for r in records}
    sheet = book.sheet(key, title, last, header_rows=4, freeze="B5")
    for col in range(1, last + 1):
        column = columns[col - 1] if col <= len(columns) else None
        width = 9.5 if column is None or column.number_format != "General" else 13
        if column is not None and column.key == "206Pb* (x10-13 mol)":
            width = 12
        sheet.column_dimensions[_letter(col)].width = width
    for row in (2, 3, 4):
        for col in range(len(columns) + 1, last + 1):
            book.write(sheet, row, col, None, header=True)
    start = 1
    for col, column in enumerate(columns, 1):
        if col == len(columns) or columns[col].group != column.group:
            book.merge(sheet, 2, start, col, None, header=True, alignment=book.center)
            book.heading(sheet, 2, start, column.group)
            start = col + 1
        book.heading(sheet, 3, col, column.label)
        book.write(sheet, 4, col, f"({column.note})" if column.note else None, header=True,
                   alignment=book.middle)
    sheet.row_dimensions[2].height, sheet.row_dimensions[3].height = 18, 42
    row = 5
    for summary in summaries:
        book.line(sheet, row, summary.heading if key == "data" else summary.name, last, header=True, height=18)
        row += 1
        for fid in summary.fraction_ids:
            for col, column in enumerate(columns, 1):
                emphasized = column.key in (bold or ()) and fid in summary.used
                book.write(sheet, row, col, by_id[fid].get(column.key),
                           font=book.bold_font if emphasized else None,
                           alignment=None if col == 1 else book.middle, number_format=column.number_format)
            row += 1
    used = {column.note for column in columns}
    row += 1
    for letter, text in notes:
        if letter in used or (key == "data" and letter not in "abcdefghij"):
            book.line(sheet, row, f"({letter}) {text}", last)
            row += 1
    for text in closing:
        book.line(sheet, row, text, last)
        row += 1
    book.finish(sheet, row - 1, last)


def _write_methods(book, rows):
    sheet = book.sheet("methods", "Table S1. Methods and reduction settings", 4, header_rows=2, freeze="A3")
    for letter, width in zip("ABCD", (34, 36, 90, 20)):
        sheet.column_dimensions[letter].width = width
    for col, text in enumerate(("Section", "Parameter", "Value", "Source"), 1):
        book.write(sheet, 2, col, text, header=True)
    row, section = 3, None
    for name, parameter, value, source in rows:
        if name != section:
            book.line(sheet, row, name, 4, header=True, height=18)
            section, row = name, row + 1
        for col, text in enumerate((name, parameter, value, source), 1):
            book.write(sheet, row, col, text)
        sheet.row_dimensions[row].height = max(16, 14*math.ceil(len(value)/85))
        row += 1
    book.finish(sheet, row - 1, 4)


def _write_readme(book, title, summaries, keys, omitted, today):
    from idtims_app import __version__

    sheet = book.sheet("readme", title, 4, header_rows=1, freeze="A2", portrait=True)
    for letter, width in zip("ABCD", (26, 14, 14, 62)):
        sheet.column_dimensions[letter].width = width
    row = 3
    for text in (f"How to cite: {NOT_RECORDED}", f"Export date: {today.isoformat()}",
                 f"Software: ID-TIMS Reduction {__version__}"):
        book.line(sheet, row, text, 4)
        row += 1
    row += 1
    book.write(sheet, row, 1, "Sheet name", header=True)
    book.merge(sheet, row, 2, 4, "What it holds", header=True)
    for key in keys:
        row += 1
        book.write(sheet, row, 1, SHEETS[key][0])
        book.merge(sheet, row, 2, 4, SHEETS[key][1])
    row += 2
    for col, text in enumerate(("Sample", "Fractions (n)", "Excluded (n)", "Summary"), 1):
        book.write(sheet, row, col, text, header=True, alignment=book.middle if col in (2, 3) else None)
    for summary in summaries:
        row += 1
        for col, value in enumerate((summary.name, len(summary.fraction_ids), len(summary.excluded),
                                     summary.text), 1):
            book.write(sheet, row, col, value, alignment=book.middle if col in (2, 3) else None)
        sheet.row_dimensions[row].height = 14*math.ceil(len(summary.text)/56)
    row += 2
    book.line(sheet, row, "Conventions", 4, header=True, height=18)
    for text in ("Dates are in Ma. Uncertainties are 2s: percent for ratios, absolute for dates. "
                 "Single-fraction results are dates, not ages. Blank cell = not measured or not applicable.",
                 "Excluded fractions stay in the tables and are left out of weighted means.",
                 omitted):
        row += 1
        book.line(sheet, row, text, 4)
    book.finish(sheet, row, 4)


def write(session, table, notes, path, *, th_corrected, today=None):
    """Write the workbook for the fractions in `table` (from `reporting.bsu`)."""
    by_id = {str(g.id): g for g in session.reduction.grains}
    grains = [by_id[str(fid)] for fid in table["Fraction ID"]]
    if not grains:
        raise ValueError("Switch on at least one reduced fraction before exporting.")
    records = _records(session, table, grains)
    included = {str(g.id) for g in grains if session.is_included(g.id)}
    kind = date_kind(session, th_corrected)
    groups = {}
    for record, grain in zip(records, grains):
        groups.setdefault(record["Sample"], []).append(grain)
    summaries = [summarize_sample(name, members, included, kind) for name, members in groups.items()]
    title = "U-Pb isotopic data by isotope dilution thermal ionization mass spectrometry (ID-TIMS)"
    omitted = len(session.table.frame) - len(grains)
    omitted_text = (f"{omitted} fraction{'s' if omitted != 1 else ''} in the project "
                    f"{'are' if omitted != 1 else 'is'} not in this export (switched off or not reduced)."
                    if omitted else "Every fraction in the project is in this export.")

    book = _Book()
    _write_readme(book, title, summaries, SHEETS, omitted_text, today or date.today())
    _write_methods(book, methods(session, grains, records, notes))
    date_key = kind.removesuffix(" (Th-corrected)") + " date"
    closing = ["Bold dates are used in the weighted mean given in the sample's heading."] \
        if any(s.used for s in summaries) else []
    _write_table(book, "data", "Table S2. ID-TIMS U-Pb isotopic data",
                 data_columns("% discordance" in table), summaries, records, notes, closing,
                 bold=(date_key, date_key + " ±"))
    _write_table(book, "ratios", "Table S3. Total sample (radiogenic + initial Pb) isotope ratios",
                 ratio_columns(), summaries, records, notes,
                 ["Ratios to 204Pb are blank for fractions whose common Pb is all laboratory blank. "
                  "The uncertainty of 208Pb/204Pb is not propagated."])
    details = [Column("Fraction ID", "Fraction", "Fraction", "a")]
    details += [Column(name, "Source and chemistry", name) for name, _ in export.IDENTIFIER_COLUMNS
                if name not in ("Sample", "Fraction ID")]
    details += [Column(key, "Measurement", label) for key, label in (
        ("detector", "Detector for Pb"), ("tracer", "Tracer"), ("Spike Weight (g)", "Tracer weight (g)"),
        ("Instrument", "Instrument"), ("Pb Method", "Pb method"), ("U Method", "U method"))]
    _write_table(book, "fractions", "Table S4. Fraction details", details, summaries, records, notes)
    # Open on the data table, not on the README.
    book.workbook.active = list(SHEETS).index("data")
    for sheet in book.workbook:
        sheet.sheet_view.tabSelected = sheet is book.workbook.active
    book.workbook.save(path)
