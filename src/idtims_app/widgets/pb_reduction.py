"""Dedicated measured-Pb workflow; U–Pb documents and initial-Pb picker are separate."""
from __future__ import annotations
import copy
import json
from pathlib import Path
from PySide6 import QtCore, QtWidgets

from idtims_app import database_auth
from idtims_app.database import atomic_write
from idtims_app.pb_reduction import CompositionWorkflow, CompositionOutbox, local_spikes, online_spikes
from idtims_app.pb_export import tables, export_tables
from idtims_app.workers import FunctionWorker


class PbReductionDialog(QtWidgets.QDialog):
    def __init__(self, parent=None, *, client=None, workflow=None, directory=None):
        super().__init__(parent)
        self.setWindowTitle('Pb composition')
        self.resize(1100, 760)
        self.workflow = workflow or CompositionWorkflow()
        self.client = client
        self._injected_client = client is not None
        self.directory = Path(directory) if directory else database_auth.config_path().parent / 'pb-reduction'
        self.outbox = CompositionOutbox(self.directory / 'outbox')
        self._workers = set()
        self._preview_fingerprint = None
        self.choices = local_spikes()
        layout = QtWidgets.QVBoxLayout(self)
        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs, 1)
        load = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(load)
        self.sample_search = QtWidgets.QLineEdit()
        self.sample_search.setPlaceholderText('Sample name')
        search = QtWidgets.QHBoxLayout()
        search.addWidget(self.sample_search, 1)
        self.search_button = self.button('Find samples', self._search_samples, search)
        form.addRow('Sample', search)
        self.sample_choices = QtWidgets.QComboBox()
        self.fraction_choices = QtWidgets.QComboBox()
        self.sample_choices.currentIndexChanged.connect(self._browse_fractions)
        form.addRow('Choose sample', self.sample_choices)
        form.addRow('Fraction', self.fraction_choices)
        advanced_toggle = QtWidgets.QCheckBox('Advanced: exact revision or IDs')
        form.addRow(advanced_toggle)
        advanced = QtWidgets.QWidget()
        exact = QtWidgets.QFormLayout(advanced)
        exact.setContentsMargins(0,0,0,0)
        self.target = QtWidgets.QLineEdit()
        self.target.setPlaceholderText('Sample, fraction or revision UUID')
        self.target_kind = QtWidgets.QComboBox()
        self.target_kind.addItems(['Sample', 'Fraction', 'Revision'])
        exact.addRow('Load by', self.target_kind)
        exact.addRow('UUID', self.target)
        self.source_hash = QtWidgets.QLineEdit()
        self.source_hash.setPlaceholderText('Required for a pinned revision')
        exact.addRow('Revision hash', self.source_hash)
        exact_button = QtWidgets.QPushButton('Load exact input')
        exact_button.clicked.connect(self._load_online)
        exact.addRow(exact_button)
        form.addRow(advanced)
        advanced.hide()
        advanced_toggle.toggled.connect(advanced.setVisible)
        buttons = QtWidgets.QHBoxLayout()
        self.load_database = self.button('Load selected ratios', self._load_selected, buttons)
        self.open_export = self.button('Open filament export…', self._open_offline, buttons)
        self.open_project = self.button('Open Pb project…', self._open_project, buttons)
        form.addRow(buttons)
        self.sync_button = QtWidgets.QPushButton('Synchronize offline sources…')
        self.sync_button.clicked.connect(self._synchronize)
        form.addRow(self.sync_button)
        self.loaded = QtWidgets.QPlainTextEdit()
        self.loaded.setReadOnly(True)
        form.addRow(self.loaded)
        self.tabs.addTab(load, '1 · Load')
        setup = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(setup)
        self.spikes = QtWidgets.QComboBox()
        self.spikes.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        form.addRow('DS74 version', self.spikes)
        self.refresh_spikes = QtWidgets.QPushButton('Load database DS74 versions')
        self.refresh_spikes.clicked.connect(self._refresh_spikes)
        form.addRow(self.refresh_spikes)
        self.confirm = QtWidgets.QCheckBox('Confirm this spike version')
        form.addRow(self.confirm)
        self.scheme = QtWidgets.QComboBox()
        self.scheme.addItems(['hamelin_linear_2025', 'rudge_exponential'])
        form.addRow('Scheme', self.scheme)
        self.legacy = QtWidgets.QCheckBox('Legacy epsilon mass')
        form.addRow(self.legacy)
        self.combine = QtWidgets.QCheckBox('Combine loaded fractions')
        form.addRow(self.combine)
        self.offline_same_sample = QtWidgets.QCheckBox('Selected offline fractions belong to one sample')
        self.offline_same_sample.setEnabled(False)
        form.addRow(self.offline_same_sample)
        self.inflate = QtWidgets.QCheckBox('Fit relative overdispersion')
        self.inflate.setChecked(True)
        form.addRow(self.inflate)
        self.historical = QtWidgets.QCheckBox('Allow pinned historical ratio revisions')
        form.addRow(self.historical)
        self.reduce_button = QtWidgets.QPushButton('Reduce')
        self.reduce_button.clicked.connect(self._reduce)
        form.addRow(self.reduce_button)
        self.tabs.addTab(setup, '2 · Spike & settings')
        self.review = QtWidgets.QTableWidget()
        self.review.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.review.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.review.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabs.addTab(self.review, '3 · Review')
        self.qc = QtWidgets.QTableWidget()
        self.qc.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabs.addTab(self.qc, 'Run QC')
        self.details = QtWidgets.QPlainTextEdit()
        self.details.setReadOnly(True)
        self.tabs.addTab(self.details, 'Covariance & details')
        publication = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(publication)
        self.preview_text = QtWidgets.QPlainTextEdit()
        self.preview_text.setReadOnly(True)
        v.addWidget(self.preview_text, 1)
        row = QtWidgets.QHBoxLayout()
        self.preview_button = self.button('Preview publication', self._preview, row)
        self.publish_draft = self.button('Publish draft', lambda: self._publish(False), row)
        self.publish_current = self.button('Publish & make current', lambda: self._publish(True), row)
        self.retry = self.button('Retry outbox', self._retry, row)
        v.addLayout(row)
        self.tabs.addTab(publication, '4 · Preview & publish')
        footer = QtWidgets.QHBoxLayout()
        self.export_button = self.button('Export CSV / XLSX…', self._export, footer)
        self.save_button = self.button('Save Pb project…', self._save, footer)
        footer.addStretch()
        self.button('Close', self.close, footer)
        layout.addLayout(footer)
        self.status = QtWidgets.QLabel('Load measured Pb ratios to begin.')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.spikes.currentIndexChanged.connect(self._spike_changed)
        self.confirm.toggled.connect(self._invalidate)
        for control in (self.scheme,):
            control.currentIndexChanged.connect(self._invalidate)
        for control in (self.legacy, self.combine, self.inflate, self.historical, self.offline_same_sample):
            control.toggled.connect(self._invalidate)
        self._set_choices(self.choices)
        self._invalidate()
        if self.workflow.records:
            self._show_loaded()

    @staticmethod
    def button(label, callback, layout):
        b = QtWidgets.QPushButton(label)
        b.clicked.connect(callback)
        layout.addWidget(b)
        return b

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
        for b in (self.export_button, self.save_button):
            b.setEnabled(False)
        self.status.setText('Working…')
        worker.signals.succeeded.connect(success)
        worker.signals.failed.connect(lambda message, _trace: self.status.setText(message))
        worker.signals.finished.connect(lambda: self._finished(worker))
        QtCore.QThreadPool.globalInstance().start(worker)

    def _finished(self, worker):
        self._workers.discard(worker)
        self.tabs.setEnabled(True)
        fresh = bool(self.workflow.results) and self.workflow.reduced_fingerprint == self.workflow.fingerprint()
        self.export_button.setEnabled(fresh)
        self.save_button.setEnabled(fresh)

    def _invalidate(self, *_):
        self._preview_fingerprint = None
        self.publish_draft.setEnabled(False)
        self.publish_current.setEnabled(False)
        self.preview_text.clear()
        self.export_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.preview_button.setEnabled(False)
        self.reduce_button.setEnabled(bool(self.workflow.records) and self.spikes.count() > 0 and self.confirm.isChecked())

    def _spike_changed(self, *_):
        self.confirm.setChecked(False)
        self._invalidate()

    def _set_choices(self, choices):
        self.choices = choices
        self.spikes.clear()
        for choice in choices:
            self.spikes.addItem(choice['label'], choice)
        current = next((i for i, c in enumerate(choices) if c['current']), 0)
        self.spikes.setCurrentIndex(current)
        self.confirm.setChecked(False)

    def _refresh_spikes(self):
        def loaded(choices):
            self._set_choices(choices)
            self.status.setText(f'{len(choices)} DS74 versions loaded. Confirm a version.')
        self._run(lambda: online_spikes(self._connection()), loaded)

    def _search_samples(self):
        query = self.sample_search.text().strip()
        def search():
            client = self._connection()
            return list(client.pages('/v1/samples', q=query))
        def loaded(rows):
            self.sample_choices.blockSignals(True)
            self.sample_choices.clear()
            for row in rows:
                self.sample_choices.addItem(row['name'], row['id'])
            self.sample_choices.blockSignals(False)
            self.status.setText(f'{len(rows)} samples found. Choose a sample and fraction.')
            QtCore.QTimer.singleShot(0, self._browse_fractions)
        self._run(search, loaded)

    def _browse_fractions(self, *_):
        sample_id = self.sample_choices.currentData()
        if not sample_id:
            return
        def browse():
            return [f for f in self._connection().pages('/v1/fractions', sample=sample_id)
                    if f.get('run_kind') == 'pb_composition' and f.get('lab_id') == self.client.lab_id]
        def loaded(rows):
            self.fraction_choices.clear()
            self.fraction_choices.addItem('All current Pb fractions', None)
            for row in rows:
                self.fraction_choices.addItem(row['name'], row['id'])
            self.status.setText(f'{len(rows)} Pb fractions found. Load the selected ratios.')
        self._run(browse, loaded)

    def _load_selected(self):
        sample_id = self.sample_choices.currentData()
        fraction_id = self.fraction_choices.currentData()
        if not sample_id:
            self.status.setText('Find and choose a sample first.')
            return
        self._run(lambda: self.workflow.load_online(self._connection(), sample_id=sample_id,
                  fraction_id=fraction_id), lambda _: self._show_loaded())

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

    def _show_loaded(self):
        self._invalidate()
        self.offline_same_sample.setChecked(False)
        self.offline_same_sample.setEnabled(self.workflow.scope is None)
        self.review.setRowCount(0)
        self.loaded.setPlainText('\n'.join(f"{r['sample_name']} · {r['fraction_name']} — {'current measured ratios' if r.get('is_current') else 'pinned measured ratios' if r.get('revision_id') else 'unpublished offline ratios'}" for r in self.workflow.records))
        self.status.setText(f'{len(self.workflow.records)} fractions loaded. Confirm DS74 and settings.')
        self.tabs.setCurrentIndex(1)

    def _reduce(self):
        try:
            if not self.confirm.isChecked():
                raise ValueError('Confirm DS74 first.')
            self.workflow.confirm_spike(self.spikes.currentData())
            self.workflow.settings = dict(scheme=self.scheme.currentText(), legacy_epsilon_mass=self.legacy.isChecked(),
                combine=self.combine.isChecked(), inflate=self.inflate.isChecked(),
                allow_historical_sources=self.historical.isChecked(),
                confirm_offline_same_sample=self.offline_same_sample.isChecked())
            selected = sorted({index.row() for index in self.review.selectionModel().selectedRows()
                               if index.row() < len(self.workflow.records)})
            if self.combine.isChecked() and selected:
                self.workflow.settings['combine_indices'] = selected
        except Exception as exc:
            self.status.setText(str(exc))
            return
        self._run(self.workflow.reduce, lambda _: self._show_review())

    def _show_review(self):
        rows, settings = tables(self.workflow)
        preferred = ['Sample', 'Fraction', '206Pb/204Pb', '206Pb/204Pb 2σ abs', '207Pb/204Pb',
            '207Pb/204Pb 2σ abs', '208Pb/204Pb', '208Pb/204Pb 2σ abs', 'p', 'lambda', 'alpha', 'beta']
        columns = preferred
        self.review.setColumnCount(len(columns))
        self.review.setRowCount(len(rows))
        labels = [k.replace('Pb/', '/').replace('Pb', '').replace(' 2σ abs', ' ±2σ') for k in columns]
        self.review.setHorizontalHeaderLabels(labels)
        for i, row in enumerate(rows):
            for j, k in enumerate(columns):
                value = row[k]
                self.review.setItem(i, j, QtWidgets.QTableWidgetItem(f'{value:.6g}' if isinstance(value, float) else str(value or '')))
        self.review.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.details.setPlainText(json.dumps(dict(settings=settings, results=[r.to_dict() for r in self.workflow.results],
            combined=self.workflow.combined.to_dict() if self.workflow.combined else None), indent=2))
        qc_rows = []
        for r in self.workflow.records:
            for role in ('ic','ds'):
                run = r[role]
                qc_rows.append([r['fraction_name'], role.upper(), run['N1'], run['N2'], run['N3'],
                    f"{run['mean_I208S1']:.6g}", '; '.join(r.get('warnings', [])) or '—'])
        self.qc.setColumnCount(7)
        self.qc.setHorizontalHeaderLabels(['Fraction', 'Run', 'Cycles', 'Intensity kept', 'Final used', 'Mean 208 (V)', 'Warnings'])
        self.qc.setRowCount(len(qc_rows))
        for i, row in enumerate(qc_rows):
            for j, value in enumerate(row):
                self.qc.setItem(i,j,QtWidgets.QTableWidgetItem(str(value)))
        self.qc.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.preview_button.setEnabled(True)
        self.tabs.setCurrentIndex(2)
        message = f'{len(rows)} compositions ready. Uncertainties are 2σ absolute.'
        if self.workflow.combined:
            c = self.workflow.combined
            message += f' Combined: {c.value[0]:.8g}, {c.value[1]:.8g}, {c.value[2]:.8g}; MSWD={c.MSWD}; n={c.n}.'
        self.status.setText(message)

    def _preview(self):
        def ready(drafts):
            self._preview_fingerprint = self.workflow.fingerprint()
            self.preview_text.setPlainText(publication_summary(drafts, self.workflow.records))
            self.details.setPlainText(self.details.toPlainText() + '\n\nPublication details\n' + json.dumps(drafts, indent=2, ensure_ascii=False))
            self.publish_draft.setEnabled(True)
            self.publish_current.setEnabled(True)
            self.status.setText('Review values, sources, settings and expected current before publishing.')
            self.tabs.setCurrentIndex(5)
        self._run(lambda: self.workflow.preview(self._connection()), ready)

    def _publish(self, current):
        try:
            self.workflow.require_fresh()
            if self._preview_fingerprint != self.workflow.fingerprint():
                raise ValueError('Preview this reduction first.')
            paths = self.outbox.enqueue(self.client, self.workflow.drafts, make_current=current)
        except Exception as exc:
            self.status.setText(str(exc))
            return
        self._run(lambda: self.outbox.replay(self._connection(), paths), self._outcome)

    def _outcome(self, outcomes):
        self.status.setText('; '.join(o.get('error') or o['state'] for o in outcomes) or 'Outbox is empty.')
        self.publish_draft.setEnabled(False)
        self.publish_current.setEnabled(False)

    def _retry(self):
        self._run(lambda: self.outbox.replay(self._connection()), self._outcome)

    def _export(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Export compositions', 'pb-compositions.xlsx',
            'Excel (*.xlsx);;CSV (*.csv)')
        if path:
            self._run(lambda: export_tables(self.workflow, path), lambda _: self.status.setText('Composition tables exported.'))

    def _save(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Save Pb project', 'composition.idtims-pb.json', 'Pb project (*.json)')
        if path:
            self._run(lambda: self.workflow.save(path), lambda _: self.status.setText('Pb project saved.'))

    def _open_project(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, 'Open Pb project', '', 'Pb project (*.json)')
        if path:
            def opened(workflow):
                self.workflow = workflow
                self._set_choices([workflow.spike])
                self.scheme.setCurrentText(workflow.settings['scheme'])
                self.legacy.setChecked(workflow.settings['legacy_epsilon_mass'])
                self.combine.setChecked(workflow.settings['combine'])
                self.inflate.setChecked(workflow.settings['inflate'])
                self.offline_same_sample.setEnabled(workflow.scope is None)
                self.offline_same_sample.setChecked(workflow.settings.get('confirm_offline_same_sample', False))
                self.confirm.setChecked(True)
                self._show_review()
            self._run(lambda: CompositionWorkflow.restore(path), opened)

    def closeEvent(self, event):
        if self._workers:
            event.ignore()
        else:
            super().closeEvent(event)

    def reject(self):
        if not self._workers:
            super().reject()


def publication_summary(drafts, records):
    names = {r['fraction_id']: f"{r['sample_name']} · {r['fraction_name']}" for r in records}
    source_names = {r.get('revision_id'): f"{r['sample_name']} · {r['fraction_name']}" for r in records}
    lines = []
    for draft in drafts:
        b = draft['body']
        lines += [names[b['fraction_id']], '']
        for key, ratio in [('r64','206Pb/204Pb'),('r74','207Pb/204Pb'),('r84','208Pb/204Pb')]:
            error = b['reported']['sigma2_abs'][ratio]
            lines.append(f"{ratio}: {b[key]:.10g} ± {error:.6g} (2σ)")
        lines += ['', f"Spike: {draft['spike_data']['id']} / {draft['spike_data']['version']}",
            f"Scheme: {b['scheme']}", f"Legacy epsilon mass: {'yes' if b['legacy_epsilon_mass'] else 'no'}",
            'Measured sources: ' + ', '.join(source_names[r['revision_id']] for r in b['source_ratio_revisions']),
            'Current composition: ' + ('replace the reviewed current revision' if draft['expected_current_id'] else 'none selected'),
            'Publish draft saves a revision. Publish & make current also selects it.', '']
        if 'MSWD' in b['diagnostics']:
            lines += [f"Combined n = {b['diagnostics']['n']}; MSWD = {b['diagnostics']['MSWD']}", '']
    return '\n'.join(lines)
