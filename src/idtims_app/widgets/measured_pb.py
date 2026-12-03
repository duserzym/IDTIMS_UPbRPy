"""Measured initial Pb picker: immutable pins, background reads and resolution."""
from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from IDTIMS_UPbRPy.common_pb import pin_records
from IDTIMS_UPbRPy.settings import CommonPb
from idtims_app.pb_compositions import default_record, load_catalog, ordered_records
from idtims_app.widgets.forms import note_label
from idtims_app.workers import FunctionWorker


class MeasuredPbPicker(QtWidgets.QWidget):
    changed = QtCore.Signal()

    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.session = session
        self.client = None  # injectable scientific client; default uses existing app auth
        self.cache_directory = None
        self.worker = None
        self.mean_worker = None
        self.catalog = None
        self.project_id = None
        self.generation = 0
        self.attempted = False
        self.rendered_pin_ids = None
        self.validation_error = None
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        filters = QtWidgets.QHBoxLayout()
        self.sample = QtWidgets.QComboBox()
        self.sample.setEditable(True)
        self.sample.setMinimumContentsLength(12)
        self.sample.setAccessibleName("Analysed sample for measured Pb defaults")
        self.sample.setToolTip("Analysed sample; controls the default composition. Search below for another sample.")
        self.mineral = QtWidgets.QLineEdit()
        self.mineral.setPlaceholderText("Analysed mineral (optional)")
        self.mineral.setAccessibleName("Analysed mineral")
        self.refresh_button = QtWidgets.QPushButton("Refresh from upbdb")
        self.refresh_button.clicked.connect(self.load)
        filters.addWidget(self.sample, 1)
        filters.addWidget(self.mineral, 1)
        filters.addWidget(self.refresh_button)
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Search sample names, material or leach step…")
        self.search.setAccessibleName("Search measured Pb compositions")
        self.search.textChanged.connect(self.filter_records)
        self.list = QtWidgets.QListWidget()
        self.list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setFixedHeight(84)
        self.list.setAccessibleName("Measured Pb compositions; select several for weighted mean")
        self.list.setToolTip("Select one composition, or use ⌘/Ctrl or Shift to combine several.")
        self.list.itemSelectionChanged.connect(self.selection_changed)
        layout.addWidget(self.list)
        self.source_note = note_label("Refresh to load measured Pb compositions from upbdb.")
        self.pin_note = note_label()
        self.summary = note_label()
        self.error = note_label()
        for label in (self.source_note, self.summary, self.pin_note, self.error):
            layout.addWidget(label)
        layout.addLayout(filters)
        layout.addWidget(self.search)
        self.timer = QtCore.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.resolve_selection)
        self.sample.currentTextChanged.connect(self.context_changed)
        self.mineral.editingFinished.connect(self.context_changed)

    def refresh(self):
        if self.project_id != self.session.autosave_id:
            self.project_id = self.session.autosave_id
            self.generation += 1
            self.timer.stop()
            self.attempted = False
            self.sample.blockSignals(True)
            self.sample.clear()
            samples = []
            if self.session.has_table and "Sample" in self.session.table.frame:
                samples = sorted({str(v) for v in self.session.table.frame["Sample"].dropna() if str(v)})
            if len(samples) != 1:
                self.sample.addItem("")
            self.sample.addItems(samples)
            selector = (self.session.database_reduction or {}).get("selector", {})
            if not samples and selector.get("sample_id"):
                self.sample.setEditText(selector["sample_id"])
            self.sample.blockSignals(False)
            self.mineral.clear()
            if self.session.has_table and "Mineral" in self.session.table.frame:
                phases = self.session.table.frame["Mineral"].dropna().unique()
                if len(phases) == 1:
                    self.mineral.setText(str(phases[0]))
            if not self.mineral.text():
                phases = {r.get("mineral") for r in
                          (self.session.database_reduction or {}).get("overview", []) if r.get("mineral")}
                if len(phases) == 1:
                    self.mineral.setText(phases.pop())
            self.render()
        common = self.session.settings.common_pb
        if common.model != "measured":
            self.generation += 1
            self.timer.stop()
            return
        if self.rendered_pin_ids != tuple(r.get("revision_id") for r in common.records):
            self.render()
        if common.records:
            r = common.resolved
            try:
                stats = common.as_dict()
                mswd = f"{r['mswd']:.4g}" if r.get("mswd") is not None else "—"
                self.summary.setText(
                    f"206/204 {stats['R64c']:.7g} ± {stats['R64c_std_rel']:.4g}%; "
                    f"207/204 {stats['R74c']:.7g} ± {stats['R74c_std_rel']:.4g}%; "
                    f"208/204 {stats['R84c']:.7g} ± {stats['R84c_std_rel']:.4g}% (1σ)\n"
                    f"n = {r['n']}; MSWD = {mswd}; overdispersion = {r['overdispersion_rel']*100:.4g}% (1σ)")
                self.summary.setToolTip(
                    f"ρ64–74 = {stats['rho_6474_c']:.6g}; ρ64–84 = {stats['rho_6484_c']:.6g}; "
                    f"ρ74–84 = {stats['rho_7484_c']:.6g}. Extra uncertainty is independent.")
                if self.validation_error == self.error.text():
                    self.error.clear()
                self.validation_error = None
            except (ValueError, TypeError, KeyError) as exc:
                self.validation_error = str(exc)
                self.error.setText(self.validation_error)
        else:
            self.summary.setText("Select a measured composition. Use ⌘/Ctrl or Shift to combine several.")
        self.update_notice()

    def context_changed(self):
        self.render()  # the user's pinned choice is retained

    def load(self):
        if self.worker is not None:
            return
        self.attempted = True
        self.refresh_button.setEnabled(False)
        self.source_note.setText("Loading measured Pb compositions… Pinned values stay in use.")
        window = self.window()
        auth = getattr(window, "_database_auth", None)
        client, directory = self.client, self.cache_directory
        ids = tuple(r["revision_id"] for r in self.session.settings.common_pb.records)
        worker = FunctionWorker(lambda: load_catalog(client=client, auth=auth,
                                                     directory=directory, pinned_ids=ids))
        self.worker = worker
        worker.signals.succeeded.connect(self.loaded)
        worker.signals.failed.connect(self.failed)
        worker.signals.finished.connect(self.finished)
        QtCore.QThreadPool.globalInstance().start(worker)

    def loaded(self, result):
        self.catalog = result
        self.source_note.setText(("Offline — using the last cached measured Pb list." if result["offline"]
                                  else "Current measured Pb list from upbdb.")
                                 + (" " + result["cache_warning"] if result.get("cache_warning") else ""))
        self.error.clear()
        self.render()

    def failed(self, message, _trace):
        self.error.setText(message)
        self.catalog = None
        self.render()
        self.source_note.setText("Could not refresh. Pinned values remain in use.")

    def finished(self):
        self.worker = None
        self.refresh_button.setEnabled(True)

    def render(self):
        records = list((self.catalog or {}).get("records", []))
        common = self.session.settings.common_pb
        self.rendered_pin_ids = tuple(r.get("revision_id") for r in common.records)
        selected = {r["revision_id"] for r in common.records}
        available = {r["revision_id"] for r in records}
        records += [dict(r, pinned_only=True) for r in common.records if r["revision_id"] not in available]
        records = ordered_records(records, self.sample.currentText(), self.mineral.text().strip())
        default = None
        if not selected and common.model == "measured":
            default = default_record(records, self.sample.currentText(), self.mineral.text().strip())
            if default:
                selected = {default["revision_id"]}
        self.list.blockSignals(True)
        self.list.clear()
        for record in records:
            text = record["label"] + (" · pinned" if record.get("pinned_only") else "")
            item = QtWidgets.QListWidgetItem(text, self.list)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, record)
            item.setToolTip(f"Revision {record['revision_id']}\nSHA-256 {record['content_hash']}")
            item.setSelected(record["revision_id"] in selected)
        self.list.blockSignals(False)
        self.filter_records()
        self.update_notice()
        if default:
            self.selection_changed()

    def filter_records(self):
        query = self.search.text().casefold().strip()
        for i in range(self.list.count()):
            item = self.list.item(i)
            record = item.data(QtCore.Qt.ItemDataRole.UserRole)
            text = " ".join(str(record.get(k, "")) for k in
                            ("label", "sample_name", "material", "leach_step", "mineral")).casefold()
            item.setHidden(bool(query) and query not in text and not item.isSelected())

    def update_notice(self):
        common = self.session.settings.common_pb
        newer = set((self.catalog or {}).get("newer", []))
        if any(r["revision_id"] in newer for r in common.records):
            self.pin_note.setText("Newer revision available — pinned values stay in use. Select the new record to update.")
            self.pin_note.show()
        else:
            self.pin_note.clear()
            self.pin_note.hide()

    def selection_changed(self):
        self.filter_records()
        self.generation += 1
        if self.session.settings.common_pb.model == "measured":
            self.timer.start()

    def resolve_selection(self):
        records = [item.data(QtCore.Qt.ItemDataRole.UserRole) for item in self.list.selectedItems()]
        if not records:
            self.error.setText("Select at least one composition; the previous pin stays in use.")
            return
        generation, project_id = self.generation, self.session.autosave_id
        common_before = self.session.settings.common_pb
        self.error.setText("Resolving selected composition…")
        worker = FunctionWorker(lambda: pin_records(records))
        self.mean_worker = worker
        def success(pin):
            if (generation != self.generation or project_id != self.session.autosave_id
                    or self.session.settings.common_pb is not common_before
                    or self.session.settings.common_pb.model != "measured"):
                return
            pin["extra_rel_1s_pct"] = self.session.settings.common_pb.extra_rel_1s_pct
            # Preserve a user's still-invalid extra uncertainty for inline
            # correction; it must not throw from a Qt signal callback.
            self.session.settings.common_pb = CommonPb(model="measured", **pin)
            self.session.settings_edited()
            self.error.clear()
            self.refresh()
            self.changed.emit()
        def failure(message, _trace):
            if generation == self.generation:
                self.error.setText(message)
        worker.signals.succeeded.connect(success)
        worker.signals.failed.connect(failure)
        QtCore.QThreadPool.globalInstance().start(worker)
