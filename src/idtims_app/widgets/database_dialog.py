"""Contained database picker, revision preview and resumable publication."""
from __future__ import annotations

import json

from PySide6 import QtCore, QtWidgets

from idtims_app.database import Outbox, load_current, previews, input_problems, format_input_problems
from idtims_app.database_cli import connection, outbox_directory
from idtims_app.workers import FunctionWorker


class DatabaseDialog(QtWidgets.QDialog):
    def __init__(self, window, settings, selector=None):
        super().__init__(window)
        self.window, self.settings = window, settings
        self.setWindowTitle("upbdb — measured ratios and dates")
        self.resize(880, 600)
        self.setMinimumSize(620, 440)
        self.worker = None
        self.drafts = None
        self.client = None
        layout = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        self.fields = {}
        for key, label in (("url", "Server URL"), ("lab_id", "Lab UUID"), ("author_id", "Account UUID")):
            field = QtWidgets.QLineEdit(str(settings.value("upbdb/" + key, "") or ""))
            self.fields[key] = field
            form.addRow(label, field)
        self.token = QtWidgets.QLineEdit(getattr(window, "_database_token", ""))
        self.token.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("Access token for this session, or UPBDB_TOKEN")
        form.addRow("Access token", self.token)
        target = QtWidgets.QHBoxLayout()
        self.kind = QtWidgets.QComboBox()
        self.kind.addItems(["Sample", "Chemistry batch", "Fraction"])
        self.uid = QtWidgets.QLineEdit()
        self.uid.setPlaceholderText("UUID from UPb Lab")
        target.addWidget(self.kind)
        target.addWidget(self.uid, 1)
        form.addRow("Load current ratios", target)
        layout.addLayout(form)
        self.status = QtWidgets.QPlainTextEdit()
        self.status.setReadOnly(True)
        self.status.setPlainText("Load current measured ratios, confirm the database spike on Tracer, then calculate.\nReturn here to preview and publish dates. Publish saves drafts; making current is an explicit choice.\nServer and sign-in always come from these connection settings.")
        provenance = window.session.database_reduction
        if provenance and provenance.get("skipped"):
            self.status.appendPlainText("\nNot loaded:\n" + "\n".join(
                f"{r['name']}: {r['reason']}" for r in provenance["skipped"]))
        if provenance and provenance.get("overview"):
            self.status.appendPlainText("\nRevision state at load:\n" +
                json.dumps(provenance["overview"], ensure_ascii=False, indent=2))
        layout.addWidget(self.status, 1)
        row = QtWidgets.QHBoxLayout()
        self.load_button = QtWidgets.QPushButton("Load ratios")
        self.preview_button = QtWidgets.QPushButton("Preview dates")
        self.retry_button = QtWidgets.QPushButton("Resume outbox")
        for button in (self.load_button, self.preview_button, self.retry_button):
            row.addWidget(button)
        layout.addLayout(row)
        row = QtWidgets.QHBoxLayout()
        self.publish_button = QtWidgets.QPushButton("Publish drafts")
        self.current_button = QtWidgets.QPushButton("Publish and make current")
        self.close_button = QtWidgets.QPushButton("Close")
        for button in (self.publish_button, self.current_button, self.close_button):
            row.addWidget(button)
        layout.addLayout(row)
        self.publish_button.setEnabled(False)
        self.current_button.setEnabled(False)
        self.load_button.clicked.connect(self.load)
        self.preview_button.clicked.connect(self.preview)
        self.publish_button.clicked.connect(lambda: self.publish(False))
        self.current_button.clicked.connect(lambda: self.publish(True))
        self.retry_button.clicked.connect(self.retry)
        self.close_button.clicked.connect(self.close)
        self.kind.currentIndexChanged.connect(self.invalidate)
        self.uid.textChanged.connect(self.invalidate)
        for field in [*self.fields.values(), self.token]:
            field.textChanged.connect(self.invalidate)
        if selector:
            key, value = next(iter(selector.items()))
            self.kind.setCurrentIndex({"sample_id": 0, "batch_id": 1, "fraction_ids": 2}[key])
            self.uid.setText(value[0] if isinstance(value, list) else value)
            QtCore.QTimer.singleShot(0, self.load)

    def invalidate(self, *_):
        self.drafts = None
        self.publish_button.setEnabled(False)
        self.current_button.setEnabled(False)

    def get_client(self):
        values = {k: field.text().strip() for k, field in self.fields.items()}
        client = connection(values, token=self.token.text().strip())
        for k, value in values.items():
            if value:
                self.settings.setValue("upbdb/" + k, value)
        self.window._database_token = self.token.text().strip()
        self.client = client
        return client

    def run(self, function, success):
        if self.worker is not None:
            return
        self.invalidate()
        self.status.setPlainText("Working…")
        for button in (self.load_button, self.preview_button, self.retry_button, self.close_button):
            button.setEnabled(False)
        worker = FunctionWorker(function)
        self.worker = worker
        worker.signals.succeeded.connect(success)
        worker.signals.failed.connect(lambda message, _trace: self.status.setPlainText(message))
        worker.signals.finished.connect(self.finished_work)
        QtCore.QThreadPool.globalInstance().start(worker)

    def finished_work(self):
        self.worker = None
        for button in (self.load_button, self.preview_button, self.retry_button, self.close_button):
            button.setEnabled(True)

    def load(self):
        try:
            client = self.get_client()
            key = ("sample_id", "batch_id", "fraction_ids")[self.kind.currentIndex()]
            value = self.uid.text().strip()
            selector = {key: [value] if key == "fraction_ids" else value}
            if not self.window.request_save_changes():
                return
            before = (self.window.session.autosave_id, self.window.session.revision)
            def loaded(session):
                if before != (self.window.session.autosave_id, self.window.session.revision):
                    self.status.setPlainText("The project changed while loading. Load again when your edits are finished.")
                    return
                self.window._install_session(session)
                skipped = session.database_reduction["skipped"]
                problems = input_problems(session, confirmations=False)
                self.status.setPlainText(f"Loaded {session.row_count} fractions. Confirm the database spike on Tracer, then calculate.\n"
                    + "\n".join(f"{r['name']}: {r['reason']}" for r in skipped)
                    + ("\n" + format_input_problems(problems)
                       if problems else "")
                    + "\nRevision state at load:\n" + json.dumps(
                        session.database_reduction["overview"], ensure_ascii=False, indent=2))
            self.run(lambda: load_current(client, **selector), loaded)
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setPlainText(str(exc))

    def preview(self):
        try:
            client = self.get_client()
            drafts = previews(self.window.session, client)
            self.drafts = drafts
            self.preview_fingerprint = self.window.session.scientific_project_fingerprint()
            display = [{"fraction": d["name"], "parent": (d["unchanged_revision"] or d["body"])["parent_id"],
                        "publication": d["message"],
                        "existing_revision": (d["unchanged_revision"] or {}).get("id"),
                        "revision_state_at_load": d["revision_state"],
                        "revision_hash": (d["unchanged_revision"] or d["body"])["revision_hash"],
                        "ratio_revision": d["body"]["ratio_revision_id"],
                        "spike_version": d["body"]["spike_version_id"],
                        "constants_version": d["body"]["constants_version"],
                        "fraction_inputs": d["fraction_inputs"],
                        "settings": json.loads(d["body"]["settings_canonical_json"]),
                        "results": json.loads(d["body"]["canonical_results"]),
                        "warnings": d["body"]["warnings"],
                        "diagnostic_substitutions": d["body"]["diagnostic_substitutions"],
                        "changes": d["changes"]} for d in drafts]
            self.status.setPlainText(json.dumps(display, ensure_ascii=False, indent=2) if drafts
                                     else "No included fractions have been reduced for publication.")
            self.publish_button.setEnabled(bool(drafts))
            self.current_button.setEnabled(bool(drafts))
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.status.setPlainText(str(exc))
            self.invalidate()

    def publish(self, make_current):
        try:
            if (not self.drafts or self.preview_fingerprint !=
                    self.window.session.scientific_project_fingerprint()):
                raise ValueError("The inputs or review choices changed. Preview the dates again.")
            client, drafts = self.get_client(), self.drafts
            outbox = Outbox(outbox_directory())
            paths = outbox.enqueue(client, drafts, make_current=make_current)
            self.run(lambda: outbox.replay(client, paths), self.published)
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setPlainText(str(exc))

    def retry(self):
        try:
            client = self.get_client()
            self.run(lambda: Outbox(outbox_directory()).replay(client), self.published)
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setPlainText(str(exc))

    def published(self, items):
        lines = []
        for item in items:
            if item["state"] != "done":
                message = item.get("error") or "Pending in outbox"
            elif item.get("nothing_changed"):
                message = "nothing changed — existing date " + item["revision"]["id"] + " (current pointer unchanged)"
            else:
                message = "Published" + (" and current" if item["make_current"] else " as draft")
                if item["revision"].get("is_stale"):
                    message += " (the measured ratios are no longer current)"
            lines.append(f"{item['draft']['name']}: {message}")
        self.status.setPlainText("\n".join(lines) or "The outbox is empty for this connection.")

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
        else:
            super().closeEvent(event)

    def reject(self):
        if self.worker is None:
            super().reject()
