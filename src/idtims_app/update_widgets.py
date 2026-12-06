"""App-local version/update control and settings panel."""
from PySide6 import QtCore, QtGui, QtWidgets

from idtims_app.labupdate.qt import CheckUpdatesButton as SharedCheckUpdatesButton, NotesLabel, release_notes_url
from idtims_app.labupdate.state import button_view


class CheckUpdatesButton(SharedCheckUpdatesButton):
    """Show the running version beside the shared updater's animated arrows."""

    def _changed(self, state):
        super()._changed(state)
        self.setText(f"v{self.updater.version.removeprefix('v')}")
        # Only the version/font sets the size; status text stays in the popover.
        self.setFixedSize(self.fontMetrics().horizontalAdvance(self.text()) + 38,
                          max(30, self.fontMetrics().height() + 8))
        action = ("Check for updates and open update actions"
                  if state.status in {"idle", "none", "error", "unsupported"}
                  else "Open update actions")
        view = button_view(state, self.updater.version, self.updater.auto_download)
        self.setToolTip(f"{self.text()} · {action} · {view.text}")

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.Type.FontChange and hasattr(self, "updater"):
            self._changed(self.updater.state)

    def paintEvent(self, event):
        # Match Studio's merged control, keeping the host's styled button surface.
        option = QtWidgets.QStyleOptionToolButton()
        self.initStyleOption(option)
        option.text = ""
        painter = QtWidgets.QStylePainter(self)
        painter.drawComplexControl(QtWidgets.QStyle.ComplexControl.CC_ToolButton, option)
        painter.setPen(self.palette().color(QtGui.QPalette.ColorRole.ButtonText))
        painter.drawText(QtCore.QRect(8, 0, self.width() - 32, self.height()),
                         QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
                         self.text())
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.save()
        painter.translate(self.width() - 13, self.height() / 2)
        painter.rotate(self._angle)
        painter.setPen(QtGui.QPen(self.palette().color(QtGui.QPalette.ColorRole.ButtonText), 1.6,
                                  QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
        for rotation in (0, 180):
            painter.save()
            painter.rotate(rotation)
            painter.drawArc(QtCore.QRectF(-6, -6, 12, 12), 20 * 16, 140 * 16)
            painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-7, -5), QtCore.QPointF(-5.6, -2), QtCore.QPointF(-2.5, -3.5)]))
            painter.restore()
        painter.restore()
        if self.property("badge"):
            painter.setPen(QtGui.QPen(self.palette().color(QtGui.QPalette.ColorRole.Window), 1.2))
            painter.setBrush(self.palette().brush(QtGui.QPalette.ColorRole.Highlight))
            painter.drawEllipse(QtCore.QPointF(self.width() - 4, 4), 3, 3)


class UpdatesDialog(QtWidgets.QDialog):
    """Latest stable release, lab notes and automatic download preference."""

    def __init__(self, updater, parent=None):
        super().__init__(parent)
        self.updater = updater
        self.setWindowTitle("Update settings")
        self.resize(520, 360)
        self.setStyleSheet("""
            QDialog { background: palette(window); color: palette(window-text); }
            QLabel, QCheckBox { color: palette(window-text); }
            QPushButton { background: palette(button); color: palette(button-text); }
        """)
        layout = QtWidgets.QVBoxLayout(self)
        heading = QtWidgets.QLabel(f"{updater.config.app_name} v{updater.version}")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        self.status = QtWidgets.QLabel()
        self.details = QtWidgets.QLabel()
        for label in (self.status, self.details):
            label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
        self.notes = NotesLabel()
        layout.addWidget(self.notes)
        self.notes_link = QtWidgets.QLabel('<a href="release">Release notes</a>')
        self.notes_link.linkActivated.connect(lambda _: QtGui.QDesktopServices.openUrl(
            QtCore.QUrl(release_notes_url(updater))))
        layout.addWidget(self.notes_link)
        row = QtWidgets.QHBoxLayout()
        self.check_button = QtWidgets.QPushButton("Check now")
        self.check_button.clicked.connect(lambda: updater.check(manual=True))
        self.action = QtWidgets.QPushButton()
        self.action.clicked.connect(self._act)
        row.addWidget(self.check_button)
        row.addWidget(self.action)
        row.addStretch()
        layout.addLayout(row)
        self.auto = QtWidgets.QCheckBox("Download updates automatically")
        self.auto.setChecked(updater.auto_download)
        self.auto.toggled.connect(updater.set_auto_download)
        layout.addWidget(self.auto)
        layout.addStretch()
        close = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.hide)
        layout.addWidget(close)
        updater.stateChanged.connect(self._changed)
        self._changed(updater.state)

    def _changed(self, state):
        view = button_view(state, self.updater.version, self.updater.auto_download)
        self.status.setText(view.text)
        raw = " ".join(state.message.split())
        self.details.setText("Details: " + (raw[:119] + "…" if len(raw) > 120 else raw))
        self.details.setVisible(state.status == "error" and bool(raw))
        self.notes.setText(getattr(state.info, "notes", "")
                           if state.status in {"available", "ready"} else "")
        self.notes.setVisible(bool(self.notes.text()))
        self.notes_link.setVisible(state.status in {"available", "ready"})
        self.check_button.setEnabled(not view.busy)
        self.action.setVisible(view.action is not None)
        self.action.setText({"download": "Download", "restart": "Restart to update",
                             "page": "Download page"}.get(view.action, ""))
        blocker = QtCore.QSignalBlocker(self.auto)
        self.auto.setChecked(self.updater.auto_download)
        del blocker

    def _act(self):
        action = button_view(self.updater.state, self.updater.version,
                             self.updater.auto_download).action
        if action == "download":
            self.updater.download()
        elif action == "restart":
            self.updater.install()
        elif action == "page":
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(self.updater.config.download_page))
