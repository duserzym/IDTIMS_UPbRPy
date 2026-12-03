"""Contained database picker, revision preview and resumable publication."""
from __future__ import annotations

import json

from PySide6 import QtCore, QtGui, QtWidgets

from idtims_app.database import Outbox, load_current, previews, input_problems, format_input_problems
from idtims_app.database_cli import outbox_directory
from idtims_app import database_auth as auth_module
from IDTIMS_UPbRPy.upbdb import Client
from idtims_app.workers import FunctionWorker


class DatabaseDialog(QtWidgets.QDialog):
    def __init__(self, window, settings, selector=None, auth_callback=None):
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
        self.auth = getattr(window, "_database_auth", None) or auth_module.Auth()
        window._database_auth = self.auth
        self.account = None
        self.auth_server = None
        self._labs = []
        saved = auth_module.saved_connection()
        server = settings.value(auth_module.SETTINGS_LAST_SERVER, "") or saved.get(
            auth_module.SETTINGS_LAST_SERVER) or settings.value("upbdb/url", "")
        self.fields = {"url": QtWidgets.QLineEdit(str(server or ""))}
        self.fields["url"].setPlaceholderText("upbdb server address")
        form.addRow("Server address", self.fields["url"])
        self.account_label = QtWidgets.QLabel("Not signed in")
        self.account_label.setWordWrap(True)
        form.addRow("Account", self.account_label)
        self.lab = QtWidgets.QComboBox()
        self.lab.setMinimumContentsLength(16)
        self.lab.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        form.addRow("Lab", self.lab)
        auth_buttons = QtWidgets.QHBoxLayout()
        self.sign_in_button = QtWidgets.QPushButton("Sign in…")
        self.sign_out_button = QtWidgets.QPushButton("Sign out")
        self.refresh_account_button = QtWidgets.QPushButton("Refresh account")
        for button in (self.sign_in_button, self.sign_out_button, self.refresh_account_button):
            auth_buttons.addWidget(button)
        form.addRow(auth_buttons)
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
        self.fields["url"].textChanged.connect(self.server_changed)
        self.lab.currentIndexChanged.connect(self.invalidate)
        self.lab.currentIndexChanged.connect(self.remember_lab)
        self.sign_in_button.clicked.connect(self.sign_in)
        self.sign_out_button.clicked.connect(self.sign_out)
        self.refresh_account_button.clicked.connect(self.restore_account)
        self.sign_out_button.setEnabled(False)
        if auth_callback:
            QtCore.QTimer.singleShot(0, lambda: self.complete_sign_in(auth_callback))
        elif selector:
            key, value = next(iter(selector.items()))
            self.kind.setCurrentIndex({"sample_id": 0, "batch_id": 1, "fraction_ids": 2}[key])
            self.uid.setText(value[0] if isinstance(value, list) else value)
            def connected_load():
                self.restore_account(after=self.load)
            QtCore.QTimer.singleShot(0, connected_load)
        elif server:
            QtCore.QTimer.singleShot(0, self.restore_account)

    def invalidate(self, *_):
        self.drafts = None
        self.publish_button.setEnabled(False)
        self.current_button.setEnabled(False)

    def server_changed(self, *_):
        self.invalidate()
        self.account = None
        self.auth_server = None
        self.client = None
        self._labs = []
        self.lab.clear()
        self.account_label.setText("Not signed in to this server")
        self.sign_out_button.setEnabled(False)
        self.auth.pending = None

    def show_account(self, server, account, labs):
        from IDTIMS_UPbRPy.upbdb import sha256
        self.account_token_hash = sha256(self.auth.store.get(server) or "")
        self.auth_server, self.account, self._labs = server, account, labs
        self.client = None
        self.fields["url"].blockSignals(True)
        self.fields["url"].setText(server)
        self.fields["url"].blockSignals(False)
        saved = auth_module.saved_connection()
        previous = str(self.settings.value(auth_module.SETTINGS_LAB, "") or
                       saved.get(auth_module.SETTINGS_LAB, ""))
        self.lab.clear()
        if len(labs) != 1:
            self.lab.addItem("Choose a lab", None)
        for lab in labs:
            self.lab.addItem(lab.get("display_name") or lab.get("handle") or lab["id"], lab["id"])
        index = self.lab.findData(previous)
        if index >= 0:
            self.lab.setCurrentIndex(index)
        name = account.get("display_name") or account.get("username") or "Signed-in account"
        warning = "" if self.auth.store.persistent else " — OS keychain unavailable; sign-in lasts only for this process"
        self.account_label.setText(f"{name}{warning}")
        self.sign_out_button.setEnabled(True)
        self.settings.setValue(auth_module.SETTINGS_LAST_SERVER, server)
        self.settings.remove("upbdb/author_id")
        auth_module.save_connection(server, self.lab.currentData())
        self.status.setPlainText("Signed in. Choose a lab, then load current measured ratios." if labs
                                 else "Signed in, but this account has no visible labs. Ask a lab owner to add your account.")

    def restore_account(self, _checked=False, *, after=None):
        try:
            server = auth_module.normalize_server(self.fields["url"].text())
            if not self.auth.store.get(server):
                self.account_label.setText("Not signed in. Choose Sign in to open upbdb in your browser.")
                return
            def loaded(result):
                self.show_account(server, *result)
                if after:
                    QtCore.QTimer.singleShot(0, after)
            self.run(lambda: (self.auth.identity(server), list(self.auth.labs(server))), loaded)
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setPlainText(str(exc))

    def sign_in(self):
        try:
            server = auth_module.normalize_server(self.fields["url"].text())
            url = self.auth.begin(server)
            self.settings.setValue(auth_module.SETTINGS_LAST_SERVER, server)
            auth_module.save_connection(server)
            if not QtGui.QDesktopServices.openUrl(QtCore.QUrl(url)):
                self.auth.pending = None
                raise ValueError("Could not open the browser. Check your default browser, then choose Sign in again.")
            self.status.setPlainText("Sign in on upbdb's page with ORCID, Google, GitHub or a password, then approve signing ID-TIMS Reduction in. Return here when the browser hands back to the app.")
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setPlainText(str(exc))

    def complete_sign_in(self, link):
        if self.worker is not None:
            self._pending_auth_callback = link
            return
        def complete():
            server, account = self.auth.complete(link)
            return server, account, list(self.auth.labs(server))
        def loaded(result):
            self.show_account(*result)
        self.run(complete, loaded)

    def sign_out(self):
        try:
            server = auth_module.normalize_server(self.fields["url"].text())
            self.invalidate()
            self.account, self.auth_server, self.client = None, None, None
            self._labs = []
            self.lab.clear()
            self.settings.remove(auth_module.SETTINGS_LAB)
            auth_module.save_connection(server)
            def done(revoked):
                self.account_label.setText("Not signed in")
                self.sign_out_button.setEnabled(False)
                self.status.setPlainText("Signed out; the token was revoked and removed from this app's keychain." if revoked
                    else "Signed out locally. upbdb could not confirm revocation; revoke the device token on upbdb when connected.")
            self.run(lambda: self.auth.sign_out(server), done)
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setPlainText(str(exc))

    def get_client(self):
        server = auth_module.normalize_server(self.fields["url"].text())
        token = self.auth.store.get(server)
        lab_id = self.lab.currentData()
        from IDTIMS_UPbRPy.upbdb import sha256
        if (not self.account or self.auth_server != server or not token or
                sha256(token) != self.account_token_hash):
            raise ValueError("Sign in to this upbdb server before loading or publishing.")
        if lab_id not in {lab["id"] for lab in self._labs}:
            raise ValueError("Choose a lab from the signed-in account's labs.")
        self.settings.setValue(auth_module.SETTINGS_LAST_SERVER, server)
        self.settings.setValue(auth_module.SETTINGS_LAB, lab_id)
        auth_module.save_connection(server, lab_id)
        self.client = Client(server, token, lab_id=lab_id, author_id=self.account["id"],
                             transport=self.auth.reduction_transport(server))
        return self.client

    def remember_lab(self, *_):
        """Let other read-only pickers reuse a lab choice without loading ratios."""
        lab_id = self.lab.currentData()
        if (self.account and self.auth_server and
                lab_id in {lab["id"] for lab in self._labs}):
            try:
                self.get_client()  # validates the existing account/token binding; no request
            except (OSError, ValueError, RuntimeError) as exc:
                self.status.setPlainText(str(exc))

    def run(self, function, success):
        if self.worker is not None:
            return
        self.invalidate()
        self.status.setPlainText("Working…")
        for button in (self.load_button, self.preview_button, self.retry_button, self.close_button,
                       self.sign_in_button, self.sign_out_button, self.refresh_account_button,
                       self.fields["url"], self.lab):
            button.setEnabled(False)
        worker = FunctionWorker(function)
        self.worker = worker
        worker.signals.succeeded.connect(success)
        def failed(message, _trace):
            self.status.setPlainText(message)
            if self.auth_server and not self.auth.store.get(self.auth_server):
                self.account, self.auth_server, self.client = None, None, None
                self._labs = []
                self.lab.clear()
                self.account_label.setText("Sign-in expired or was revoked. Sign in again.")
        worker.signals.failed.connect(failed)
        worker.signals.finished.connect(self.finished_work)
        QtCore.QThreadPool.globalInstance().start(worker)

    def finished_work(self):
        self.worker = None
        for button in (self.load_button, self.preview_button, self.retry_button, self.close_button,
                       self.sign_in_button, self.refresh_account_button, self.fields["url"], self.lab):
            button.setEnabled(True)
        self.sign_out_button.setEnabled(bool(self.account))
        link = getattr(self, "_pending_auth_callback", None)
        if link:
            self._pending_auth_callback = None
            QtCore.QTimer.singleShot(0, lambda: self.complete_sign_in(link))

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
