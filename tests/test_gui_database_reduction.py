"""No ports or live lab data: database workflow on a laptop-sized Qt surface."""
import os
import time

import pytest

from gui_support import require_gui

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
require_gui()
from PySide6 import QtCore, QtWidgets
from test_gui_steps import app, settle
from test_database_reduction import connected, uid, reduced, filament_connected, handoff_settings
from IDTIMS_UPbRPy.upbdb import revision_body
from idtims_app import database


def finished(dialog):
    deadline = time.monotonic() + 15
    while dialog.worker is not None and time.monotonic() < deadline:
        QtWidgets.QApplication.processEvents()
        time.sleep(0.005)
    settle()
    assert dialog.worker is None


@pytest.mark.parametrize("size", [(1024, 640), (1512, 982)])
def test_database_dialog_load_confirm_preview_publish(app, connected, monkeypatch, tmp_path, size):
    from idtims_app.window import MainWindow, app_settings
    from idtims_app.widgets.database_dialog import DatabaseDialog
    client, server = connected
    current = server.overview[0]["current_ratio"]
    server.overview[0]["latest_ratio"] = dict(current, id=uid(21), is_current=False,
        ever_approved=False, created_by_name="Draft author")
    server.overview[0]["ratio_revision_count"] = 2
    previous = client.create_date(revision_body(dict(
        database.previews(reduced(client), client)[0]["body"],
        engine_version="Previous engine")))
    previous.update(ever_approved=True, is_stale=True, created_by_name="Previous reviewer")
    server.dates[previous["revision_hash"]].update(previous)
    server.overview[0]["latest_date"] = previous
    server.overview[0]["date_revision_count"] = 1
    monkeypatch.setenv("IDTIMS_OUTBOX_DIR", str(tmp_path / "outbox"))
    window = MainWindow(confirm_close=False)
    window.resize(*size)
    dialog = DatabaseDialog(window, app_settings())
    monkeypatch.setattr(dialog, "get_client", lambda: client)
    try:
        window.show()
        dialog.show()
        dialog.uid.setText(uid(2))
        dialog.load()
        finished(dialog)
        assert "Loaded 1 fractions" in dialog.status.toPlainText()
        assert not window.session.table.database_spike_confirmed("z1")
        text = dialog.status.toPlainText()
        for label in ("Synthetic analyst", "Draft author", "draft", "current", "previously approved", "Previous reviewer"):
            assert label in text
        window._install_session(reduced(client))
        dialog.preview()
        assert dialog.publish_button.isEnabled()
        assert "revision_hash" in dialog.status.toPlainText()
        assert "difference" in dialog.status.toPlainText()
        import json
        state = json.loads(dialog.status.toPlainText())[0]["revision_state_at_load"]
        assert state["current_ratio"]["state"] == "current"
        assert state["latest_ratio"]["state"] == "draft"
        assert state["latest_date"]["state"] == "previously approved"
        assert state["latest_date"]["is_stale"] and not state["date_stale"]
        assert state["current_date"]["state"] == "none"
        for button in (dialog.publish_button, dialog.current_button, dialog.load_button,
                       dialog.preview_button, dialog.retry_button, dialog.close_button):
            rect = QtCore.QRect(button.mapTo(dialog, QtCore.QPoint(0, 0)), button.size())
            assert dialog.rect().contains(rect)
        dialog.publish(True)
        finished(dialog)
        assert "Published and current" in dialog.status.toPlainText()
        assert server.current[uid(10)]
        date_count = len(server.dates)
        server.calls.clear()
        # Repeating from the same open project also handles completed outbox receipts.
        dialog.preview()
        dialog.publish(True)
        finished(dialog)
        assert "nothing changed" in dialog.status.toPlainText()
        assert len(server.dates) == date_count
        assert all(m == "GET" or p.endswith("/details") for m, p, q, d in server.calls)
        window._install_session(reduced(client))
        dialog.preview()
        import json
        displayed = json.loads(dialog.status.toPlainText())[0]
        assert displayed["publication"] == "nothing changed"
        assert displayed["existing_revision"] == server.current[uid(10)]
        assert dialog.grab().save(str(tmp_path / f"database-{size[0]}.png"))
    finally:
        dialog.close()
        window.close()
        dialog.deleteLater()
        window.deleteLater()
        settle()


def test_window_routes_database_links_without_opening_paths(app, monkeypatch):
    from idtims_app.window import MainWindow
    window = MainWindow(confirm_close=False)
    seen = []
    monkeypatch.setattr(window, "open_database", lambda selector=None: seen.append(selector))
    try:
        assert window.open_paths([f"idtims://batch/{uid(3)}"]) is None
        assert seen == [{"batch_id": uid(3)}]
        assert window.open_paths([f"idtims://batch/{uid(3)}?url=evil"])
        assert len(seen) == 1
    finally:
        window.close()
        window.deleteLater()
        settle()


def test_real_handoff_uses_existing_gui_weight_table(app, filament_connected, monkeypatch):
    import json
    from idtims_app.window import MainWindow, app_settings
    from idtims_app.widgets.database_dialog import DatabaseDialog
    from idtims_app.widgets.tracer_page import COLUMNS
    from idtims_app import project
    client, server = filament_connected
    window = MainWindow(confirm_close=False)
    dialog = DatabaseDialog(window, app_settings())
    monkeypatch.setattr(dialog, "get_client", lambda: client)
    try:
        window.resize(1024, 640)
        window.show()
        dialog.show()
        dialog.uid.setText(uid(2))
        dialog.load()
        finished(dialog)
        assert "Sample Weight (mg)" in dialog.status.toPlainText()
        session = window.session
        dialog.hide()
        assert window.set_step(1)  # incomplete database setup must reach the real Tracer table
        model = window.step_pages[1].model
        model.refresh()
        session.settings = handoff_settings()
        session.set_strict_covariance(False)
        session.confirm_all("unconfirmed_database_spike")
        session.confirm_all("missing_oxide")
        for index in range(3):
            cell = model.index(index, COLUMNS.index("Sample Weight (mg)"))
            assert model.flags(cell) & QtCore.Qt.ItemFlag.ItemIsEditable
            assert model.setData(cell, "0.01")
        session.reduce()
        restored = project.restore(project.document(session))
        window._install_session(restored)
        dialog.preview()
        assert dialog.publish_button.isEnabled()
        displayed = json.loads(dialog.status.toPlainText())
        assert len(displayed) == 3
        assert displayed[0]["fraction_inputs"]["Sample Weight (mg)"]["source"] == "user"
        assert displayed[0]["fraction_inputs"]["Spike Type"]["source"] == "database"
        assert displayed[0]["fraction_inputs"]["Spike Weight (g)"]["source"] == "row"
    finally:
        dialog.close()
        window.close()
        dialog.deleteLater()
        window.deleteLater()
        settle()
