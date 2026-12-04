"""Measured-Pb composition UI; display precision never changes scientific values."""
from __future__ import annotations

import copy
from html import escape
import json
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from idtims_app import database_auth
from idtims_app.pb_reduction import CompositionWorkflow, CompositionOutbox, local_spikes, online_spikes
from idtims_app.pb_export import tables, export_tables
from idtims_app.workers import FunctionWorker

SCHEMES = {'hamelin_linear_2025': 'Hamelin linear (2025)', 'rudge_exponential': 'Rudge exponential'}
RATIOS = ('206Pb/204Pb', '207Pb/204Pb', '208Pb/204Pb', '206Pb/208Pb', '207Pb/208Pb', '206Pb/207Pb')
PARAMETERS = {
    'p': 'Linear-model spike proportion of total Pb (dimensionless).',
    'λ': 'Exponential-model spike fraction of 204Pb in the mixture (dimensionless).',
    'α': 'Unspiked-run mass-bias exponent (dimensionless).',
    'β': 'Spiked-run mass-bias exponent (dimensionless).',
}


def counted(n, singular, plural=None):
    return f'{n} {singular if n == 1 else plural or singular + "s"}'


def number(value, *, ratio=False):
    if value is None:
        return '—'
    return f'{value:.4f}' if ratio and (value == 0 or .0001 <= abs(value) < 1e6) else f'{value:.5g}'


def relative_uncertainty(value):
    """Use the U-Pb measured-Pb screen's four figures, retaining trailing zeros."""
    return '—' if value is None else f'{value:#.4g}'


def file_name(record, role):
    return record.get('files', {}).get(role, {}).get('original_name') or 'Name unavailable'


def run_warnings(record, role):
    run = record[role]
    warnings = list(dict.fromkeys([*record.get('warnings', []), *run.get('warnings', [])]))
    if run['N1'] and run['N3'] / run['N1'] < .5:
        warnings.append(f"Low retention: {run['N3']}/{run['N1']} cycles")
    return warnings


def warnings_for(records):
    return [(r, role, w) for r in records for role in ('ic', 'ds') for w in run_warnings(r, role)]


def source_state(record):
    if not record.get('revision_id'):
        return 'Unpublished offline'
    if record.get('is_current'):
        return 'Current'
    return 'Historical' if record.get('superseded_by') else 'Draft / pinned'


class PbReductionDialog(QtWidgets.QDialog):
    def __init__(self, parent=None, *, client=None, workflow=None, directory=None):
        super().__init__(parent)
        self.setWindowTitle('Pb composition')
        self.resize(1200, 760)
        self.workflow = workflow or CompositionWorkflow()
        self.client = client
        self._injected_client = client is not None
        self.directory = Path(directory) if directory else database_auth.config_path().parent / 'pb-reduction'
        self.outbox = CompositionOutbox(self.directory / 'outbox')
        self._workers = set()
        self._preview_fingerprint = None
        self._dirty = True
        self._browse_rows = []
        self._building_review = False
        self._after_worker = None
        self.choices = local_spikes()
        layout = QtWidgets.QVBoxLayout(self)
        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs, 1)
        self._build_load()
        self._build_setup()
        self._build_review()
        self._build_publication()
        footer = QtWidgets.QHBoxLayout()
        self.export_button = self.button('Export CSV / XLSX…', self._export, footer)
        self.export_button.setToolTip('Reduce at least one fraction to export; exports retain full precision.')
        self.save_button = self.button('Save Pb project…', self._save, footer)
        footer.addStretch()
        self.close_button = self.button('Close', self.close, footer)
        self.next_button = self.button('Load && continue →', self._next, footer)
        self._primary(self.next_button)
        layout.addLayout(footer)
        self.status = QtWidgets.QLabel('Load measured Pb ratios to begin.')
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.spikes.currentIndexChanged.connect(self._spike_changed)
        self.confirm.toggled.connect(self._invalidate)
        self.scheme.currentIndexChanged.connect(self._invalidate)
        for control in (self.legacy, self.combine, self.inflate, self.historical, self.offline_same_sample):
            control.toggled.connect(self._invalidate)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.review_tabs.currentChanged.connect(self._status_for_tab)
        self.review_tabs.currentChanged.connect(lambda *_: QtCore.QTimer.singleShot(0, self._fit_tables))
        self._set_choices(self.choices)
        self._invalidate()
        if self.workflow.records:
            self._show_loaded(advance=False)
        self._update_actions()

    def _build_load(self):
        load = QtWidgets.QWidget()
        form = QtWidgets.QVBoxLayout(load)
        title = QtWidgets.QLabel('Online UPbDB · measured Pb ratios')
        title.setStyleSheet('font-weight: 600; font-size: 16px;')
        form.addWidget(title)
        search = QtWidgets.QHBoxLayout()
        search.addWidget(QtWidgets.QLabel('Sample'))
        self.sample_choices = QtWidgets.QComboBox()
        self.sample_choices.setEditable(True)
        self.sample_choices.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.sample_choices.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.sample_choices.lineEdit().setPlaceholderText('Search by name, then press Enter')
        self.sample_search = self.sample_choices.lineEdit()
        self.sample_search.returnPressed.connect(self._search_samples)
        self.sample_choices.activated.connect(self._browse_fractions)
        search.addWidget(self.sample_choices, 2)
        self.search_button = self.button('Find samples', self._search_samples, search)
        search.addWidget(QtWidgets.QLabel('Fraction'))
        self.fraction_choices = QtWidgets.QComboBox()
        self.fraction_choices.setMinimumContentsLength(18)
        self.fraction_choices.currentIndexChanged.connect(self._filter_sources)
        search.addWidget(self.fraction_choices, 1)
        form.addLayout(search)
        self.advanced_toggle = QtWidgets.QCheckBox('Include draft && older revisions / load by ID')
        form.addWidget(self.advanced_toggle)
        advanced = QtWidgets.QWidget()
        exact = QtWidgets.QHBoxLayout(advanced)
        exact.setContentsMargins(0, 0, 0, 0)
        self.target_kind = QtWidgets.QComboBox()
        self.target_kind.addItems(['Sample', 'Fraction', 'Revision'])
        self.target = QtWidgets.QLineEdit()
        self.target.setPlaceholderText('Sample, fraction or revision UUID')
        self.source_hash = QtWidgets.QLineEdit()
        self.source_hash.setPlaceholderText('Hash required for exact revision')
        exact.addWidget(self.target_kind)
        exact.addWidget(self.target, 1)
        exact.addWidget(self.source_hash, 1)
        self.button('Load exact input', self._load_online, exact)
        form.addWidget(advanced)
        advanced.hide()
        self.advanced_toggle.toggled.connect(advanced.setVisible)
        self.advanced_toggle.toggled.connect(self._browse_fractions)
        self.sources = self._table(['✓', 'Sample', 'Fraction', 'Revision', 'IC / DS cycles', 'Published / author', 'Status'])
        self.sources.itemChanged.connect(self._update_actions)
        self.sources.cellDoubleClicked.connect(self._load_source_row)
        form.addWidget(self.sources, 1)
        row = QtWidgets.QHBoxLayout()
        self.load_database = self.button('Load selected (0)', self._load_selected, row)
        self._primary(self.load_database)
        row.addStretch()
        form.addLayout(row)
        self.loaded = QtWidgets.QLabel('No measured ratios loaded.')
        self.loaded.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.loaded.setWordWrap(True)
        form.addWidget(self.loaded)
        offline = QtWidgets.QGroupBox('Offline / saved project')
        row = QtWidgets.QHBoxLayout(offline)
        self.open_export = self.button('Open filament export…', self._open_offline, row)
        self.open_project = self.button('Open saved project…', self._open_project, row)
        self.sync_button = self.button('Sync offline sources to UPbDB…', self._synchronize, row)
        row.addStretch()
        form.addWidget(offline)
        self.tabs.addTab(load, '1 · Load')

    def _build_setup(self):
        setup = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(setup)
        self.spikes = QtWidgets.QComboBox()
        self.spikes.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        form.addRow('DS74 version', self.spikes)
        self.refresh_spikes = QtWidgets.QPushButton('Load database DS74 versions')
        self.refresh_spikes.setAutoDefault(False)
        self.refresh_spikes.clicked.connect(self._refresh_spikes)
        form.addRow(self.refresh_spikes)
        self.spike_info = QtWidgets.QLabel()
        self.spike_info.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.spike_info.setWordWrap(True)
        form.addRow('Calibration', self.spike_info)
        self.confirm = QtWidgets.QCheckBox('Confirm this spike version')
        form.addRow(self.confirm)
        self.scheme = QtWidgets.QComboBox()
        for key, label in SCHEMES.items():
            self.scheme.addItem(label, key)
        form.addRow('Scheme', self.scheme)
        self.legacy = QtWidgets.QCheckBox('Use legacy mass-bias ε formula (standard 2025 when off)')
        form.addRow(self.legacy)
        self.combine = QtWidgets.QCheckBox('Combine checked fractions from Review')
        form.addRow(self.combine)
        self.offline_same_sample = QtWidgets.QCheckBox('Selected offline fractions belong to one sample')
        self.offline_same_sample.setEnabled(False)
        form.addRow(self.offline_same_sample)
        self.inflate = QtWidgets.QCheckBox('Fit relative overdispersion for combined results')
        self.inflate.setChecked(True)
        form.addRow(self.inflate)
        self.historical = QtWidgets.QCheckBox('Allow pinned historical ratio revisions')
        form.addRow(self.historical)
        self.reduce_button = QtWidgets.QPushButton('Reduce && review →')
        self.reduce_button.setAutoDefault(False)
        self.reduce_button.clicked.connect(self._reduce)
        self._primary(self.reduce_button)
        form.addRow(self.reduce_button)
        self.tabs.addTab(setup, '2 · Spike && settings')

    def _build_review(self):
        page = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(page)
        context = QtWidgets.QHBoxLayout()
        self.context = QtWidgets.QLabel('Confirm a spike version and reduce to review compositions.')
        self.context.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.context.setWordWrap(True)
        context.addWidget(self.context, 1)
        self.button('Edit settings', lambda: self.tabs.setCurrentIndex(1), context)
        v.addLayout(context)
        self.review_tabs = QtWidgets.QTabWidget()
        v.addWidget(self.review_tabs, 1)
        compositions = QtWidgets.QWidget()
        comp = QtWidgets.QVBoxLayout(compositions)
        comp.setContentsMargins(6, 6, 6, 6)
        bar = QtWidgets.QHBoxLayout()
        label = QtWidgets.QLabel('Compositions · uncertainties are ±2σ absolute. Full precision on hover or copy.')
        label.setWordWrap(True)
        bar.addWidget(label, 1)
        self.combine_selected = self.button('Combine selected fractions…', self._combine_selected, bar)
        comp.addLayout(bar)
        self.splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        self.review = self._table(['✓', 'Sample · fraction', 'Type', '206Pb/204Pb\n±2σ (abs)',
                                  '207Pb/204Pb\n±2σ (abs)', '208Pb/204Pb\n±2σ (abs)', 'p', 'λ', 'α', 'β', 'QC'])
        self.review.itemSelectionChanged.connect(self._show_inputs)
        self.review.itemChanged.connect(self._checked_changed)
        self.review.cellClicked.connect(self._review_clicked)
        self.splitter.addWidget(self.review)
        pane = QtWidgets.QWidget()
        detail = QtWidgets.QVBoxLayout(pane)
        detail.setContentsMargins(0, 6, 0, 0)
        self.input_title = QtWidgets.QLabel('Measured inputs · select a fraction')
        self.input_title.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.input_title.setStyleSheet('font-weight: 600;')
        self.input_title.setWordWrap(True)
        detail.addWidget(self.input_title)
        subtitle = QtWidgets.QLabel('Measured run means from filament · uncertainties are 1σ relative %SE, not composition errors.')
        subtitle.setWordWrap(True)
        detail.addWidget(subtitle)
        self.inputs = self._table(['Run', *[r.replace('Pb', '') + '\nmean ± %SE' for r in RATIOS], 'N1 / N2 / N3'])
        detail.addWidget(self.inputs, 1)
        self.input_provenance = QtWidgets.QLabel()
        self.input_provenance.setWordWrap(True)
        self.input_provenance.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        detail.addWidget(self.input_provenance)
        self.splitter.addWidget(pane)
        self.splitter.setSizes([270, 330])
        comp.addWidget(self.splitter, 1)
        self.review_tabs.addTab(compositions, 'Compositions')
        self.qc = self._table(['Sample · fraction', 'Run', 'Raw file', 'Used / total\n(retained)',
                               'Rejected\nInt / Out / Man', 'Mean ²⁰⁸Pb\n(V)', 'Warnings'])
        self.qc.horizontalHeaderItem(3).setToolTip('Final used cycles include any forced includes; automatic rejections remain in the filter counts.')
        self.qc.horizontalHeaderItem(5).setToolTip('Averaged over intensity-kept cycles, in volts.')
        self.qc.cellClicked.connect(self._qc_clicked)
        self.review_tabs.addTab(self.qc, 'Run QC (0 warnings)')
        self.details = QtWidgets.QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.review_tabs.addTab(self.details, 'Covariance && details')
        self.tabs.addTab(page, '3 · Review')

    def _build_publication(self):
        page = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(page)
        self.preview_notice = QtWidgets.QWidget()
        notice = QtWidgets.QHBoxLayout(self.preview_notice)
        notice.setContentsMargins(0, 0, 0, 0)
        self.preview_notice_text = QtWidgets.QLabel('Reduce the loaded fractions to prepare a publication preview.')
        self.preview_notice_text.setWordWrap(True)
        notice.addWidget(self.preview_notice_text, 1)
        self.recalculate = self.button('Recalculate now', self._reduce, notice)
        v.addWidget(self.preview_notice)
        self.qc_banner = QtWidgets.QLabel()
        self.qc_banner.setWordWrap(True)
        self.qc_banner.setStyleSheet('background: #fff3d6; color: #6b4300; padding: 9px; border-radius: 5px;')
        self.qc_banner.linkActivated.connect(self._go_qc)
        v.addWidget(self.qc_banner)
        self.preview_text = QtWidgets.QTextBrowser()
        self.preview_text.setWordWrapMode(QtGui.QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.preview_text.setOpenLinks(False)
        self.preview_text.anchorClicked.connect(lambda url: self._go_qc() if url.toString() == 'qc' else None)
        v.addWidget(self.preview_text, 1)
        self.retry_banner = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.retry_banner)
        row.setContentsMargins(8, 4, 8, 4)
        self.retry_banner.setStyleSheet('background: #fff3d6; color: #6b4300;')
        self.retry_label = QtWidgets.QLabel()
        self.retry_label.setWordWrap(True)
        row.addWidget(self.retry_label, 1)
        self.retry = self.button('Retry pending upload', self._retry, row)
        v.addWidget(self.retry_banner)
        caption = QtWidgets.QLabel('Publish draft saves a revision. Publish & make current also selects it for the target fraction.')
        caption.setWordWrap(True)
        v.addWidget(caption)
        row = QtWidgets.QHBoxLayout()
        row.addStretch()
        self.publish_draft = self.button('Publish draft', lambda: self._publish(False), row)
        self.publish_current = self.button('Publish && make current', lambda: self._publish(True), row)
        self._primary(self.publish_current)
        v.addLayout(row)
        self.tabs.addTab(page, '4 · Preview && publish')

    @staticmethod
    def button(label, callback, layout):
        button = QtWidgets.QPushButton(label)
        button.setAutoDefault(False)
        button.setDefault(False)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    @staticmethod
    def _primary(button):
        button.setStyleSheet('QPushButton:enabled { background: #24649a; color: white; border: 1px solid #24649a;'
                            'border-radius: 5px; padding: 6px 12px; }')

    @staticmethod
    def _table(headers):
        table = QtWidgets.QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setWordWrap(False)
        table.setAlternatingRowColors(True)
        table.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.horizontalHeader().setMinimumSectionSize(26)
        table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        table.setMinimumSize(0, 90)
        table.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Expanding)
        shortcut = QtGui.QShortcut(QtGui.QKeySequence.StandardKey.Copy, table)
        shortcut.activated.connect(lambda: PbReductionDialog._copy_table(table))
        return table

    @staticmethod
    def _copy_table(table):
        selected = table.selectedIndexes()
        rows = sorted({index.row() for index in selected})
        columns = sorted({index.column() for index in selected})
        def cell(i, j):
            item = table.item(i, j)
            raw = item.data(QtCore.Qt.ItemDataRole.UserRole)
            return raw if isinstance(raw, str) else item.text()
        text = '\n'.join('\t'.join(cell(i, j) for j in columns if table.item(i, j)) for i in rows)
        QtWidgets.QApplication.clipboard().setText(text)

    @staticmethod
    def _item(text, *, raw=None, numeric=False, warning=False):
        item = QtWidgets.QTableWidgetItem(str(text))
        item.setToolTip(str(raw if raw is not None else text))
        if raw is not None:
            item.setData(QtCore.Qt.ItemDataRole.UserRole, str(raw))
        if numeric:
            item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
            item.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        if warning:
            item.setBackground(QtGui.QColor('#fff3d6'))
            item.setForeground(QtGui.QColor('#6b4300'))
        return item

    def _connection(self):
        if not self._injected_client:
            self.client = database_auth.connection()
        return self.client

    def _run(self, function, success):
        if self._workers:
            return
        worker = FunctionWorker(function)
        self._workers.add(worker)
        self.tabs.setEnabled(False)
        self._update_actions()
        self.status.setText('Working…')
        worker.signals.succeeded.connect(success)
        worker.signals.failed.connect(self._failed)
        worker.signals.finished.connect(lambda: self._finished(worker))
        QtCore.QThreadPool.globalInstance().start(worker)

    def _failed(self, message, _trace):
        self.status.setText(message)
        if self.tabs.currentIndex() == 3:
            self.preview_notice_text.setText(message)
            self.preview_notice.show()

    def _finished(self, worker):
        self._workers.discard(worker)
        self.tabs.setEnabled(True)
        self._update_actions()
        if self.status.text() == 'Working…':
            self._status_for_tab()
        # Start dependent reads only after the preceding worker has been released.
        after, self._after_worker = self._after_worker, None
        if after is not None:
            after()

    def _fresh(self):
        return (not self._dirty and bool(self.workflow.results) and
                self.workflow.reduced_fingerprint == self.workflow.fingerprint())

    def _invalidate(self, *_):
        self._dirty = True
        self._preview_fingerprint = None
        self.workflow.drafts = []
        self.preview_text.clear()
        self.qc_banner.hide()
        self.preview_notice_text.setText('Inputs or settings changed. Recalculate to prepare a fresh preview.')
        self.preview_notice.show()
        self._update_context()
        self._update_actions()
        if self.workflow.results:
            self.status.setText('Settings changed · displayed compositions need recalculation.')

    def _spike_changed(self, *_):
        self.confirm.setChecked(False)
        self._invalidate()

    def _set_choices(self, choices):
        self.choices = choices
        self.spikes.clear()
        for choice in choices:
            self.spikes.addItem(choice['label'], choice)
        self.spikes.setCurrentIndex(next((i for i, c in enumerate(choices) if c['current']), 0))
        self.confirm.setChecked(False)
        self._update_context()

    def _update_context(self):
        choice = self.spikes.currentData()
        spike = f"{choice['label']} · hash {choice['content_hash'][:8]}" if choice else 'Select DS74'
        source = 'Online UPbDB' if self.workflow.scope is not None else 'Offline filament export'
        epsilon = 'Legacy' if self.legacy.isChecked() else 'Standard (2025)'
        self.spike_info.setText(spike)
        self.context.setText(f"Spike: {spike}  ·  {self.scheme.currentText()}  ·  ε: {epsilon}  ·  Source: {source}"
                             + ('  ·  Recalculation required' if self._dirty else ''))
        self.context.setToolTip('Calculation context for the displayed results. Change settings before reducing again.')

    def _pending_uploads(self):
        if self.client is None:
            return 0, 0
        from IDTIMS_UPbRPy.upbdb import canonical, sha256
        root = self.outbox.directory / sha256(canonical(self.client.scope))
        pending = blocked = 0
        for path in root.glob('*.json'):
            try:
                item = json.loads(path.read_text())
                if item['state'] in ('pending', 'draft'):
                    pending += 1
                elif item['state'] in ('conflict', 'rejected'):
                    blocked += 1
            except (OSError, ValueError, KeyError):
                blocked += 1
        return pending, blocked

    def _update_actions(self, *_):
        if not hasattr(self, 'next_button'):
            return
        busy = bool(self._workers)
        loaded = bool(self.workflow.records)
        can_reduce = loaded and self.spikes.count() > 0 and self.confirm.isChecked() and not busy
        fresh = self._fresh()
        previewed = fresh and self._preview_fingerprint == self.workflow.fingerprint()
        self.reduce_button.setEnabled(can_reduce)
        self.recalculate.setEnabled(can_reduce)
        self.export_button.setEnabled(fresh and not busy)
        self.save_button.setEnabled(loaded and not busy)
        self.publish_draft.setEnabled(previewed and not busy)
        self.publish_current.setEnabled(previewed and not busy)
        self.sync_button.setVisible(bool(self.workflow.offline_path) and any(not r.get('revision_id') for r in self.workflow.records))
        count = len(self._checked_sources())
        self.load_database.setText(f'Load selected ({count})')
        self.load_database.setEnabled(count > 0 and not busy)
        self.combine_selected.setEnabled(self._can_combine() and not busy)
        self.next_button.setVisible(self.tabs.currentIndex() != 3)
        labels = ['Load && continue →', 'Reduce && review →', 'Continue to publish →']
        self.next_button.setText(labels[min(self.tabs.currentIndex(), 2)])
        enabled = [count > 0, can_reduce, fresh][min(self.tabs.currentIndex(), 2)]
        self.next_button.setEnabled(bool(enabled) and not busy)
        self.next_button.setDefault(bool(enabled) and not busy and self.tabs.currentIndex() != 3)
        self.close_button.setDefault(False)
        pending, blocked = self._pending_uploads()
        self.retry_banner.setVisible(bool(pending or blocked))
        self.retry.setVisible(pending > 0)
        self.retry.setEnabled(pending > 0 and not busy)
        message = f'{counted(pending, "upload")} waiting to retry.' if pending else ''
        if blocked:
            message += f' {counted(blocked, "upload")} needs review: reload sources and preview again.'
        self.retry_label.setText(message.strip())

    def _next(self):
        step = self.tabs.currentIndex()
        if step == 0:
            self._load_selected()
        elif step == 1:
            self._reduce()
        elif step == 2:
            self.tabs.setCurrentIndex(3)

    def _refresh_spikes(self):
        def loaded(choices):
            self._set_choices(choices)
            self.status.setText(f'{counted(len(choices), "DS74 version")} loaded. Confirm a version.')
        self._run(lambda: online_spikes(self._connection()), loaded)

    def _search_samples(self):
        query = self.sample_search.text().strip()
        def search():
            return list(self._connection().pages('/v1/samples', q=query))
        def loaded(rows):
            self.sample_choices.blockSignals(True)
            self.sample_choices.clear()
            for row in rows:
                self.sample_choices.addItem(row['name'], row['id'])
            self.sample_choices.blockSignals(False)
            self.status.setText(f'{counted(len(rows), "sample")} found.')
            self._browse_rows = []
            self._filter_sources()
            if rows:
                self._after_worker = self._browse_fractions
        self._run(search, loaded)

    def _browse_fractions(self, *_):
        sample_id = self.sample_choices.currentData()
        if not sample_id:
            return
        include_history = self.advanced_toggle.isChecked()
        def browse():
            client = self._connection()
            fractions = [f for f in client.pages('/v1/fractions', sample=sample_id)
                         if f.get('run_kind') == 'pb_composition' and f.get('lab_id') == client.lab_id]
            # Summary pages stay bounded; full run evidence is fetched only on Load.
            revisions = list(client.pb_ratio_revisions(sample_id=sample_id, current_only=not include_history))
            return fractions, revisions
        def loaded(result):
            fractions, revisions = result
            self.fraction_choices.blockSignals(True)
            self.fraction_choices.clear()
            self.fraction_choices.addItem('All Pb fractions' if include_history else 'All current Pb fractions', None)
            for row in fractions:
                self.fraction_choices.addItem(row['name'], row['id'])
            self.fraction_choices.blockSignals(False)
            self._browse_rows = revisions
            self._filter_sources()
            self.status.setText(f'{counted(len(fractions), "Pb fraction")} found. Current revisions are checked for loading.')
        self._run(browse, loaded)

    def _filter_sources(self, *_):
        fraction = self.fraction_choices.currentData()
        rows = [r for r in self._browse_rows if not fraction or r['fraction_id'] == fraction]
        self.sources.blockSignals(True)
        self.sources.setRowCount(len(rows))
        loaded_ids = {r.get('revision_id') for r in self.workflow.records}
        loaded_records = {r.get('revision_id'): r for r in self.workflow.records}
        for i, record in enumerate(rows):
            check = self._item('')
            check.setFlags(check.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(QtCore.Qt.CheckState.Checked if record.get('is_current') else QtCore.Qt.CheckState.Unchecked)
            check.setData(QtCore.Qt.ItemDataRole.UserRole, record)
            self.sources.setItem(i, 0, check)
            detail = loaded_records.get(record.get('revision_id'), record)
            counts = ' / '.join(str(detail[role]['N3']) if role in detail else '—' for role in ('ic', 'ds'))
            values = [record['sample_name'], record['fraction_name'], record['content_hash'][:8], counts,
                      f"{record.get('created_at', '')[:10]} · {record.get('author', 'Unknown author')}",
                      'Loaded' if record.get('revision_id') in loaded_ids else source_state(record)]
            for j, value in enumerate(values, 1):
                item = self._item(value, numeric=j == 4)
                if j == 4 and '—' in value:
                    item.setToolTip('Cycle counts are available after loading the full measured revision.')
                if j == 3:
                    item.setToolTip(f"Revision {record['revision_id']}\nHash {record['content_hash']}")
                self.sources.setItem(i, j, item)
        self.sources.blockSignals(False)
        self._size_columns(self.sources, [32, 175, 80, 95, 115, 220, 100], stretch=1)
        self._update_actions()

    def _checked_sources(self):
        return [self.sources.item(i, 0).data(QtCore.Qt.ItemDataRole.UserRole) for i in range(self.sources.rowCount())
                if self.sources.item(i, 0).checkState() == QtCore.Qt.CheckState.Checked]

    def _load_selected(self):
        pins = self._checked_sources()
        if not pins:
            self.status.setText('Search for a sample and check the measured revisions to load.')
            return
        self._run(lambda: self.workflow.load_online(self._connection(), pins=pins), lambda _: self._show_loaded())

    def _load_source_row(self, row, _column):
        pin = self.sources.item(row, 0).data(QtCore.Qt.ItemDataRole.UserRole)
        self._run(lambda: self.workflow.load_online(self._connection(), pins=[pin]), lambda _: self._show_loaded())

    def _load_online(self):
        target = self.target.text().strip()
        if self.target_kind.currentIndex() == 2:
            pin = dict(revision_id=target, content_hash=self.source_hash.text().strip())
            self._run(lambda: self.workflow.load_online(self._connection(), pins=[pin]), lambda _: self._show_loaded())
        else:
            key = 'sample_id' if self.target_kind.currentIndex() == 0 else 'fraction_id'
            self._run(lambda: self.workflow.load_online(self._connection(), **{key: target}), lambda _: self._show_loaded())

    def _open_offline(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, 'Open filament export', '', 'Pb ratios (*.json)')
        if path:
            self._run(lambda: self.workflow.load_offline(path), lambda _: self._show_loaded())

    def _synchronize(self):
        if not self.workflow.offline_path:
            self.status.setText('Open a filament export first.')
            return
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle('Map offline fractions')
        form = QtWidgets.QFormLayout(dialog)
        entries = {}
        for r in self.workflow.records:
            edit = QtWidgets.QLineEdit()
            edit.setPlaceholderText('Online Pb fraction UUID')
            entries[r['fraction_id']] = edit
            form.addRow(f"{r['sample_name']} · {r['fraction_name']}", edit)
        note = QtWidgets.QLabel('Uploads originals and publishes ratio drafts. Confirm each target fraction.')
        note.setWordWrap(True)
        form.addRow(note)
        box = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(dialog.accept)
        box.rejected.connect(dialog.reject)
        form.addRow(box)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        mapping = {k:v.text().strip() for k,v in entries.items()}
        from idtims_app.pb_sync import synchronize
        def done(_):
            self.historical.setChecked(True)
            self._show_loaded()
            self.status.setText('All sources synchronized as pinned drafts. Confirm DS74 and reduce again.')
        self._run(lambda: synchronize(self.workflow, self._connection(), mapping, self.directory/'sync'), done)

    def _show_loaded(self, *, advance=True):
        self._invalidate()
        self.offline_same_sample.setChecked(False)
        self.offline_same_sample.setEnabled(self.workflow.scope is None)
        self.review.setRowCount(0)
        self.qc.setRowCount(0)
        self.inputs.setRowCount(0)
        self.details.clear()
        self._loaded_label()
        self._filter_sources()
        self._populate_qc()
        if advance:
            self.tabs.setCurrentIndex(1)
        self.status.setText(f'{counted(len(self.workflow.records), "fraction")} loaded. Confirm DS74 and settings.')
        self._update_actions()

    def _loaded_label(self):
        names = ', '.join(f"{r['sample_name']} · {r['fraction_name']} ({source_state(r).lower()})" for r in self.workflow.records[:6])
        self.loaded.setText(f'{counted(len(self.workflow.records), "fraction")} loaded: {names}')

    def _settings(self):
        settings = dict(scheme=self.scheme.currentData(), legacy_epsilon_mass=self.legacy.isChecked(),
                        combine=self.combine.isChecked(), inflate=self.inflate.isChecked(),
                        allow_historical_sources=self.historical.isChecked(),
                        confirm_offline_same_sample=self.offline_same_sample.isChecked())
        selected = self._checked_fractions()
        if settings['combine'] and selected:
            settings['combine_indices'] = selected
        return settings

    def _reduce(self):
        if self._workers:
            return
        try:
            if not self.confirm.isChecked():
                raise ValueError('Confirm DS74 in step 2 first.')
            self.workflow.confirm_spike(self.spikes.currentData())
            self.workflow.settings = self._settings()
        except Exception as exc:
            self.status.setText(str(exc))
            return
        publication = self.tabs.currentIndex() == 3
        self._invalidate()
        def ready(_):
            self._dirty = False
            self._show_review(advance=not publication)
            self._after_worker = self._preview if publication else None
        self._run(self.workflow.reduce, ready)

    def _checked_fractions(self):
        return [i for i in range(min(self.review.rowCount(), len(self.workflow.records)))
                if self.review.item(i, 0) and self.review.item(i, 0).checkState() == QtCore.Qt.CheckState.Checked]

    def _can_combine(self):
        indices = self._checked_fractions()
        if len(indices) < 2:
            return False
        records = [self.workflow.records[i] for i in indices]
        evidence = [(r[role]['acquisition_id'], r[role]['file_id']) for r in records for role in ('ic', 'ds')]
        if len({a for a, _ in evidence}) != len(evidence) or len({f for _, f in evidence}) != len(evidence):
            return False
        ids = [r.get('sample_id') for r in records]
        if any(i is None for i in ids):
            return self.offline_same_sample.isChecked()
        return len(set(ids)) == 1

    def _checked_changed(self, item):
        if self._building_review or item.column() != 0:
            return
        if self.combine.isChecked():
            self._invalidate()
        self._update_actions()

    def _combine_selected(self):
        if not self._can_combine():
            return
        self.combine.setChecked(True)
        self._reduce()

    def _show_review(self, *, advance=True):
        rows, settings = tables(self.workflow)
        selected = self._checked_fractions()
        if not self.review.rowCount():
            selected = list(self.workflow.settings.get('combine_indices', []))
        self._building_review = True
        self.review.setRowCount(len(rows))
        for i, row in enumerate(rows):
            combined = i >= len(self.workflow.records)
            record = self.workflow.records[self.workflow.combined_indices[0] if combined else i]
            check = self._item('')
            if not combined:
                check.setFlags(check.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                check.setCheckState(QtCore.Qt.CheckState.Checked if i in selected else QtCore.Qt.CheckState.Unchecked)
            self.review.setItem(i, 0, check)
            self.review.setItem(i, 1, self._item(f"{row['Sample']} · {row['Fraction']}"))
            self.review.setItem(i, 2, self._item(f'Combined ({self.workflow.combined.n})' if combined else 'Single'))
            for j, ratio in enumerate(RATIOS[:3], 3):
                value, error = row[ratio], row[ratio + ' 2σ abs']
                self.review.setItem(i, j, self._item(f'{number(value, ratio=True)}\n± {number(error, ratio=True)}',
                                                       raw=f'{value!r} ± {error!r} (2σ absolute)', numeric=True))
            for j, (key, label) in enumerate(zip(('p', 'lambda', 'alpha', 'beta'), PARAMETERS), 6):
                value = row[key]
                self.review.setItem(i, j, self._item(number(value), raw=repr(value) if value is not None else '—', numeric=True))
                self.review.horizontalHeaderItem(j).setToolTip(PARAMETERS[label])
            affected = [self.workflow.records[k] for k in self.workflow.combined_indices] if combined else [record]
            warnings = warnings_for(affected)
            item = self._item(f'⚠ {counted(len(warnings), "warning")}' if warnings else 'OK', warning=bool(warnings))
            item.setToolTip('\n'.join(f"{r['sample_name']} · {r['fraction_name']} {role.upper()}: {w}" for r, role, w in warnings) or 'No input-run warnings.')
            self.review.setItem(i, 10, item)
            self.review.setRowHeight(i, 52)
        self._building_review = False
        self._size_columns(self.review, [30, 220, 105, 145, 145, 145, 85, 85, 85, 85, 120], stretch=1)
        self._review_details = json.dumps(dict(settings=settings, results=[r.to_dict() for r in self.workflow.results],
            combined=self.workflow.combined.to_dict() if self.workflow.combined else None), indent=2, ensure_ascii=False)
        self.details.setPlainText(self._review_details)
        self._populate_qc()
        if rows:
            self.review.setCurrentCell(0, 1)
            self.review.clearSelection()
        self._show_inputs()
        self._update_context()
        self._update_actions()
        if advance:
            self.tabs.setCurrentIndex(2)
            self.review_tabs.setCurrentIndex(0)
        self._status_for_tab()
        QtCore.QTimer.singleShot(0, self._fit_tables)

    def _populate_qc(self):
        self.qc.setRowCount(len(self.workflow.records) * 2)
        for index, record in enumerate(self.workflow.records):
            for offset, role in enumerate(('ic', 'ds')):
                run = record[role]
                n1, n2, n3 = (run[k] for k in ('N1', 'N2', 'N3'))
                masks = run['masks']
                intensity = n1 - n2
                outlier = sum(a and not b for a, b in zip(masks['intensity'], masks['outlier']))
                manual = sum(a and not b for a, b in zip(masks['outlier'], masks['manual']))
                forced = sum(masks.get('forced', []))
                retention = f'{n3} / {n1} ({n3/n1:.0%})' if n1 else '0 / 0'
                if forced:
                    retention += f'\n{forced} re-included'
                warnings = run_warnings(record, role)
                values = [f"{record['sample_name']} · {record['fraction_name']}", role.upper(), file_name(record, role),
                          retention, f'{intensity} / {outlier} / {manual}',
                          number(run['mean_I208S1']), '⚠ ' + '; '.join(warnings) if warnings else 'OK']
                row = 2 * index + offset
                self.qc.setRowHeight(row, max(self.qc.verticalHeader().defaultSectionSize(),
                    self.qc.fontMetrics().lineSpacing() * (2 if forced else 1) + 12))
                for j, value in enumerate(values):
                    item = self._item(value, numeric=j in (3, 4, 5), warning=j == 6 and bool(warnings))
                    if j == 0:
                        item.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
                        item.setToolTip(f"{value}\nMeasured revision hash: {record['content_hash']}")
                    if j == 5:
                        item.setToolTip(f"{run['mean_I208S1']!r} V · averaged over intensity-kept cycles")
                    self.qc.setItem(row, j, item)
        self._size_columns(self.qc, [230, 55, 155, 125, 135, 100, 330], stretch=6)
        count = len(warnings_for(self.workflow.records))
        self.review_tabs.setTabText(1, f'Run QC ({counted(count, "warning")})')

    def _selected_record(self):
        row = self.review.currentRow()
        if row >= len(self.workflow.records):
            row = self.workflow.combined_indices[0] if self.workflow.combined_indices else 0
        if self.workflow.records:
            return self.workflow.records[max(0, row)]
        return None

    def _show_inputs(self):
        record = self._selected_record()
        if not record:
            return
        self.input_title.setText(f"Measured inputs · {record['sample_name']} · {record['fraction_name']}")
        self.inputs.setRowCount(2)
        for i, role in enumerate(('ic', 'ds')):
            run = record[role]
            self.inputs.setItem(i, 0, self._item(role.upper()))
            for j, ratio in enumerate(RATIOS, 1):
                value, se = run['means'][ratio], run['se_pct'][ratio]
                text = f'{number(value)} ± {relative_uncertainty(se)}%'
                item = self._item(text, raw=f'{value!r} ± {se!r}% (1σ relative %SE)', numeric=True)
                item.setToolTip(f'{text} (1σ relative %SE)')
                self.inputs.setItem(i, j, item)
            self.inputs.setItem(i, 7, self._item(f"{run['N1']} / {run['N2']} / {run['N3']}", numeric=True))
        self._size_columns(self.inputs, [45, 165, 165, 165, 165, 165, 165, 110], stretch=None)
        self.input_provenance.setText(
            f"Source rev {record['content_hash'][:8]} · {source_state(record)} · "
            f"IC: {file_name(record, 'ic')} · DS: {file_name(record, 'ds')}\n"
            'N1 / N2 / N3 = total / intensity-kept / final-used cycles. Select QC to inspect rejections and warnings.')

    def _review_clicked(self, row, column):
        if column == 10:
            if row < len(self.workflow.records):
                self.qc.selectRow(row * 2)
                self.qc.scrollToItem(self.qc.item(row * 2, 0))
            self._go_qc()

    def _qc_clicked(self, row, _column):
        index = row // 2
        if index < self.review.rowCount():
            self.review.selectRow(index)
            self._show_inputs()

    def _go_qc(self, *_):
        self.tabs.setCurrentIndex(2)
        self.review_tabs.setCurrentIndex(1)

    def _tab_changed(self, index):
        self._update_actions()
        self._status_for_tab()
        QtCore.QTimer.singleShot(0, self._fit_tables)
        if index == 3:
            self._preview()

    def _status_for_tab(self, *_):
        if self._workers:
            return
        step = self.tabs.currentIndex()
        if step == 2 and self.review_tabs.currentIndex() == 1:
            self.status.setText(f'{counted(self.qc.rowCount(), "run")} across {counted(len(self.workflow.records), "fraction")} · '
                                f'{counted(len(warnings_for(self.workflow.records)), "warning")}')
        elif step == 2:
            self.status.setText(f'{counted(self.review.rowCount(), "composition")} '
                                + ('ready · uncertainties are 2σ absolute.' if self._fresh() else 'shown · recalculate before export or publication.'))
        elif step == 0:
            self.status.setText(f'{counted(self.sources.rowCount(), "measured revision")} available · {counted(len(self.workflow.records), "fraction")} loaded.')
        elif step == 1:
            self.status.setText('Confirm DS74 and settings, then reduce to review.')
        elif step == 3:
            self.status.setText('Review results, measured sources, calibration and current state before publishing.')

    def _preview(self):
        if self._workers:
            return
        if not self._fresh():
            self.preview_notice.show()
            self._update_actions()
            return
        self._preview_fingerprint = None
        self.publish_draft.setEnabled(False)
        self.publish_current.setEnabled(False)
        self.preview_text.clear()
        self.preview_notice_text.setText('Checking pinned sources and the current composition…')
        self.preview_notice.show()
        def ready(drafts):
            self._preview_fingerprint = self.workflow.fingerprint()
            context = {**self.workflow.preview_context,
                       'source': 'Online UPbDB' if self.workflow.scope is not None else 'Offline / synchronized filament export'}
            self.preview_text.setHtml(publication_summary(drafts, self.workflow.records, context=context))
            self.details.setPlainText(getattr(self, '_review_details', '') + '\n\nPublication details\n'
                                      + json.dumps(drafts, indent=2, ensure_ascii=False))
            sources = list(context.get('sources', {}).values()) or self.workflow.records
            warnings = warnings_for(sources)
            if warnings:
                text = '; '.join(f"{r['sample_name']} · {r['fraction_name']} {role.upper()}: {w}" for r, role, w in warnings[:6])
                more = f'; +{len(warnings)-6} more' if len(warnings) > 6 else ''
                self.qc_banner.setText(f'<b>⚠ {counted(len(warnings), "input warning")}</b> · {escape(text + more)} '
                                       '<a href="qc">Review Run QC</a>')
            self.qc_banner.setVisible(bool(warnings))
            self.preview_notice.hide()
            self._update_actions()
            self.status.setText('Preview checked. Review the warnings and target before publishing.')
        self._run(lambda: self.workflow.preview(self._connection()), ready)

    def _publish(self, current):
        try:
            if not self._fresh() or self._preview_fingerprint != self.workflow.fingerprint():
                raise ValueError('Inputs or settings changed. Recalculate and review a fresh preview first.')
            self.workflow.require_fresh()
            paths = self.outbox.enqueue(self.client, self.workflow.drafts, make_current=current)
        except Exception as exc:
            self.status.setText(str(exc))
            return
        self._run(lambda: self.outbox.replay(self._connection(), paths), self._outcome)

    def _outcome(self, items):
        self._preview_fingerprint = None
        self._update_actions()
        self.status.setText('; '.join(item['state'] + (': ' + item['error'] if item.get('error') else '') for item in items)
                            or 'No pending uploads.')
        self.preview_notice_text.setText('Upload processed. Re-enter step 4 to check the current state before publishing again.')
        self.preview_notice.show()

    def _retry(self):
        self._run(lambda: self.outbox.replay(self._connection()), self._outcome)

    def _export(self):
        if not self._fresh():
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Export compositions', 'pb-compositions.xlsx',
            'Excel (*.xlsx);;CSV (*.csv)')
        if path:
            self._run(lambda: export_tables(self.workflow, path), lambda _: self.status.setText('Composition tables exported.'))

    def _save(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Save Pb project', 'composition.idtims-pb.json', 'Pb project (*.json)')
        if path:
            self.workflow.settings = self._settings()
            self.workflow.spike = copy.deepcopy(self.spikes.currentData()) if self.confirm.isChecked() else None
            self._run(lambda: self.workflow.save(path), lambda _: self.status.setText('Pb project saved.'))

    def _open_project(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, 'Open Pb project', '', 'Pb project (*.json)')
        if path:
            def opened(workflow):
                self.workflow = workflow
                self.review.blockSignals(True)
                self.review.setRowCount(0)
                self.review.blockSignals(False)
                self._loaded_label()
                self._filter_sources()
                if workflow.spike:
                    self._set_choices([workflow.spike])
                self.scheme.setCurrentIndex(max(0, self.scheme.findData(workflow.settings['scheme'])))
                self.legacy.setChecked(workflow.settings['legacy_epsilon_mass'])
                self.combine.setChecked(workflow.settings['combine'])
                self.inflate.setChecked(workflow.settings['inflate'])
                self.historical.setChecked(workflow.settings.get('allow_historical_sources', False))
                self.offline_same_sample.setEnabled(workflow.scope is None)
                self.offline_same_sample.setChecked(workflow.settings.get('confirm_offline_same_sample', False))
                self.confirm.setChecked(workflow.spike is not None)
                if workflow.results:
                    self._dirty = False
                    self._show_review()
                else:
                    self._show_loaded()
            self._run(lambda: CompositionWorkflow.restore(path), opened)

    def _size_columns(self, table, widths, *, stretch):
        available = max(200, table.viewport().width())
        factor = min(1, available / sum(widths))
        for i, width in enumerate(widths):
            table.horizontalHeader().setSectionResizeMode(i, QtWidgets.QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(i, max(26, int(width * factor)))
        if stretch is not None:
            table.horizontalHeader().setSectionResizeMode(stretch, QtWidgets.QHeaderView.ResizeMode.Stretch)
        else:
            table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QtCore.QTimer.singleShot(0, self._fit_tables)

    def _fit_tables(self):
        if hasattr(self, 'review'):
            self._size_columns(self.review, [30, 220, 105, 145, 145, 145, 85, 85, 85, 85, 120], stretch=1)
            self._size_columns(self.qc, [230, 55, 155, 125, 135, 100, 330], stretch=6)
            self._size_columns(self.sources, [32, 175, 80, 95, 115, 220, 100], stretch=1)

    def closeEvent(self, event):
        if self._workers:
            event.ignore()
        else:
            super().closeEvent(event)

    def reject(self):
        if not self._workers:
            super().reject()


def publication_summary(drafts, records, *, context=None):
    """A read-only display of the pending payload; never alters any payload field."""
    context = context or {}
    sources = {r.get('revision_id'): r for r in records}
    sources.update(context.get('sources', {}))
    targets = {r['fraction_id']: r for r in records}
    def e(value):
        return escape(str(value))
    html = ['<html><head><style>body { font-family: sans-serif; } '
            'h2 { font-size: 18px; margin: 10px 0; } h3 { font-size: 14px; margin: 14px 0 6px; } '
            'td, th { padding: 5px 10px; } th { background: #edf2f6; color: #25384a; } '
            '.number { font-family: monospace; text-align: right; } '
            '</style></head><body>']
    for draft in drafts:
        b = draft['body']
        record = targets[b['fraction_id']]
        refs = b['source_ratio_revisions']
        kind = f'Combined ({len(refs)})' if 'MSWD' in b['diagnostics'] else 'Single'
        html.append(f"<h2>{e(record['sample_name'])} · {e(record['fraction_name'])} — {kind}</h2>")
        html.append('<h3>Result · ±2σ absolute</h3><table width="100%"><tr><th>206Pb/204Pb</th><th>207Pb/204Pb</th><th>208Pb/204Pb</th></tr><tr>')
        for key, ratio in zip(('r64', 'r74', 'r84'), RATIOS):
            error = b['reported']['sigma2_abs'][ratio]
            html.append(f'<td align="right" class="number" title="{b[key]!r} ± {error!r}">{number(b[key], ratio=True)} ± {number(error, ratio=True)} (2σ abs)</td>')
        html.append('</tr></table><p>3×3 1σ absolute covariance matrix attached · '
                    f"Alternate covariance: {'included' if b.get('cov_alt') is not None else 'none'}.</p>")
        diagnostics = b['diagnostics']
        if 'MSWD' in diagnostics:
            html.append(f"<p>Combined n = {diagnostics['n']} · MSWD = {number(diagnostics['MSWD'])} · "
                        f"relative overdispersion = {relative_uncertainty(diagnostics['overdispersion_rel'])}</p>")
        else:
            html.append('<p>' + ' · '.join(f'{label} = {number(diagnostics[key])}' for key, label in
                        [('p', 'p'), ('lambda', 'λ'), ('alpha', 'α'), ('beta', 'β')]) + '</p>')
        html.append('<h3>Source measured ratios</h3>')
        for ref in refs:
            r = sources[ref['revision_id']]
            html.append(f"<p><b>{e(r['sample_name'])} · {e(r['fraction_name'])}</b> — rev {e(ref['content_hash'][:8])} "
                        f"({e(source_state(r).lower())}, {e(r.get('created_at', 'Date unavailable'))}, {e(r.get('author', 'Author unavailable'))})<br>"
                        + ' · '.join(f"{role.upper()}: {e(file_name(r, role))} ({r[role]['N3']}/{r[role]['N1']} cycles kept)" for role in ('ic', 'ds')) + '</p>')
        epsilon = 'Legacy' if b['legacy_epsilon_mass'] else 'Standard (2025)'
        source = context.get('source', 'Pinned measured ratios')
        html.append(f"<h3>Calibration &amp; model</h3><p>Spike: {e(draft['spike_data']['id'])} / {e(draft['spike_data']['version'])} "
                    f"(hash {e(b['spike_content_hash'][:8])})<br>Scheme: {e(SCHEMES.get(b['scheme'], 'Unknown scheme'))} · "
                    f'Mass-bias ε formula: {epsilon} · Source: {source}</p>')
        current = context.get('current', {}).get(b['fraction_id'])
        html.append(f"<h3>Target &amp; current state</h3><p>Target: {e(record['sample_name'])} · {e(record['fraction_name'])}<br>")
        if draft['expected_current_id']:
            short = (current or {}).get('content_hash', draft['expected_current_id'])[:8]
            html.append(f"Will replace current: rev {e(short)} ({e((current or {}).get('created_at', 'Date unavailable'))}).<br>")
            if current:
                html.append('Before → after: ' + ' · '.join(f"{number(current.get(k), ratio=True)} → {number(b[k], ratio=True)}" for k in ('r64', 'r74', 'r84')) + '<br>')
        else:
            html.append('Current composition: none selected.<br>')
        html.append(f"Publish &amp; make current selects this {kind.lower()} composition, rev {e(b['canonical_hash'][:8])}, "
                    'for the target fraction. Publish draft leaves the current selection unchanged.</p>')
        html.append('<hr>')
    return ''.join(html) + '</body></html>'
