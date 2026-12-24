"""Thin Qt owner for event-driven, nonblocking account checks."""
import threading
import time

from PySide6 import QtCore, QtWidgets

from idtims_app import database_auth as auth_module
from idtims_app.account_status import AccountStatus, check_account, name_key
from idtims_app.workers import FunctionWorker


class AccountController(QtCore.QObject):
    changed = QtCore.Signal(object)

    def __init__(self, settings, auth, parent=None):
        super().__init__(parent)
        self.settings, self.auth = settings, auth
        self.status = AccountStatus()
        self.last_check = 0.0
        self.generation = 0
        self.stopped = False
        self.active = False
        self.workers = []
        self.expired_server = ""
        self.known = {}
        self.dialog_open = False
        self.offline_retry = QtCore.QTimer(self)
        self.offline_retry.setSingleShot(True)
        self.offline_retry.setInterval(60_000)
        self.offline_retry.timeout.connect(self.retry_offline)
        QtWidgets.QApplication.instance().applicationStateChanged.connect(self.application_state_changed)

    def saved_server(self):
        try:
            raw = (self.settings.value(auth_module.SETTINGS_LAST_SERVER, "") or
                   auth_module.saved_connection().get(auth_module.SETTINGS_LAST_SERVER) or
                   self.settings.value("upbdb/url", ""))
            return auth_module.normalize_server(raw) if raw else ""
        except (OSError, ValueError):
            return ""

    def display(self, state, server, name=""):
        self.status = AccountStatus(state, name, server)
        if state != "checking":
            self.known[server] = self.status
        self.offline_retry.stop()
        if state == "offline" and not self.stopped:
            self.offline_retry.start()
        self.changed.emit(self.status)

    def begin_dialog(self):
        self.dialog_open = True
        self.invalidate()
        self.offline_retry.stop()

    def end_dialog(self):
        self.dialog_open = False
        if self.status.state == "offline" and not self.stopped and not self.offline_retry.isActive():
            self.offline_retry.start()

    def retry_offline(self):
        if self.status.state == "offline":
            self.refresh(offline_retry=True)

    def invalidate(self):
        self.generation += 1

    def forget(self, server):
        self.invalidate()
        self.settings.remove(name_key(server))
        self.expired_server = ""
        self.display("signed_out", server)

    def expire(self, server):
        self.invalidate()
        self.expired_server = server
        self.settings.remove(name_key(server))
        self.display("expired", server)

    def refresh(self, server=None, *, offline_retry=False):
        if self.stopped or (self.dialog_open and not offline_retry):
            return
        self.offline_retry.stop()
        self.active = True
        self.invalidate()
        generation = self.generation
        server = self.saved_server() if server is None else server
        self.last_check = time.monotonic()
        if not server:
            self.display("signed_out", "")
            return
        try:
            server = auth_module.normalize_server(server)
        except ValueError:
            self.display("signed_out", "")
            return
        name = str(self.settings.value(name_key(server), "") or "")
        known = self.known.get(server)
        if known is None:
            self.display("checking", server, name)
        elif self.status != known:
            self.display(known.state, server, known.name)
        self.offline_retry.stop()
        auth = self.auth
        def check():
            status, current = check_account(auth, server)
            return generation, status, current
        worker = FunctionWorker(check)
        self.workers.append(worker)
        worker.signals.succeeded.connect(self.accept_result)
        worker.signals.finished.connect(self.prune_workers)
        # A daemon dispatches the existing worker adapter: app quit never waits
        # for an unreachable server in Qt's global pool destructor.
        threading.Thread(target=worker.run, daemon=True, name="idtims-account").start()

    @QtCore.Slot(object)
    def accept_result(self, result):
        generation, status, current = result
        if self.stopped or generation != self.generation or not current:
            return
        self.report(status, current)

    def report(self, status, token_current=True):
        """Use an already checked dialog/worker result without another request."""
        if self.stopped or not token_current:
            return False
        self.invalidate()
        self.active = True
        self.last_check = time.monotonic()
        if status.state == "expired":
            self.expired_server = status.server
        elif status.state == "signed_in":
            self.expired_server = ""
        elif status.state == "signed_out" and self.expired_server == status.server:
            status = AccountStatus("expired", server=status.server)
        key = name_key(status.server)
        if status.state == "signed_in":
            self.settings.setValue(key, status.name)
        elif status.state in {"expired", "signed_out"}:
            self.settings.remove(key)
        name = status.name or (str(self.settings.value(key, "") or "")
                               if status.state == "offline" else "")
        self.display(status.state, status.server, name)
        return True

    @QtCore.Slot()
    def prune_workers(self):
        sender = self.sender()
        self.workers = [w for w in self.workers if w.signals is not sender]

    @QtCore.Slot(QtCore.Qt.ApplicationState)
    def application_state_changed(self, state):
        if self.active and not self.dialog_open and state == QtCore.Qt.ApplicationState.ApplicationActive and time.monotonic() - self.last_check > 60:
            self.refresh()

    def shutdown(self):
        if self.stopped:
            return
        self.stopped = True
        self.offline_retry.stop()
        self.invalidate()
        QtWidgets.QApplication.instance().applicationStateChanged.disconnect(self.application_state_changed)
