"""Offscreen measured Pb workflow with invented, in-process upbdb records."""
import copy
import json
import time
import threading

import pytest

from gui_support import require_gui

require_gui()
from PySide6 import QtCore, QtWidgets

from IDTIMS_UPbRPy.common_pb import pin_records
from IDTIMS_UPbRPy.settings import CommonPb, ReductionSettings
from common_pb_support import record
from test_gui_steps import app, make_window, settle
from test_pb_compositions import catalog_client


def wait_until(predicate):
    deadline = time.monotonic() + 10
    while not predicate() and time.monotonic() < deadline:
        settle(1)
        time.sleep(.005)
    settle()
    assert predicate()


@pytest.mark.parametrize("size", [(1024, 640), (1512, 982)])
def test_measured_default_mean_offline_search_and_pin_persistence(make_window, catalog_client, tmp_path, size):
    window = make_window(size=size)
    assert window.set_step(3)
    page = window.blanks_page
    picker = page.measured_picker
    client, server = catalog_client
    picker.client, picker.cache_directory = client, tmp_path / "cache"
    picker.sample.setEditText("Invented-100")
    picker.mineral.setText("apatite")
    page.measured_radio.setChecked(True)
    wait_until(lambda: picker.worker is None and bool(window.session.settings.common_pb.records))
    common = window.session.settings.common_pb
    assert common.model == "measured"
    assert common.records[0]["revision_id"] == record(2)["revision_id"]  # last leach step
    assert not page.manual_composition.isVisible()
    assert picker.isVisible() and page.measured_extra.isVisible()
    assert "n = 1" in picker.summary.text()
    assert window.minimumSizeHint().width() <= size[0]
    # Revisions, derived values and hashes survive a settings save/reload.
    path = tmp_path / "invented-settings.json"
    assert window.save_settings(str(path))
    saved = json.loads(path.read_text())["common_pb"]
    page.explicit_radio.setChecked(True)
    assert window.load_settings(str(path)) is None
    assert window.session.settings.common_pb.serialized() == saved
    picker.refresh()
    assert {i.data(QtCore.Qt.ItemDataRole.UserRole)["revision_id"] for i in picker.list.selectedItems()} == {record(2)["revision_id"]}
    # Multiple selections resolve off the UI thread, including excess scatter.
    for index in range(picker.list.count()):
        item = picker.list.item(index)
        item.setSelected(item.data(QtCore.Qt.ItemDataRole.UserRole)["sample_name"] == "Invented-100")
    wait_until(lambda: window.session.settings.common_pb.resolved.get("n") == 2)
    assert "MSWD" in picker.summary.text() and "overdispersion" in picker.summary.text()
    assert window.session.settings.common_pb.resolved["overdispersion_rel"] > 0
    extra = next(f for f in page.fields if f.name == "extra_rel_1s_pct")
    extra.setText("0.4")
    extra.commit()
    assert window.session.settings.common_pb.extra_rel_1s_pct == .4
    pinned = copy.deepcopy(window.session.settings.common_pb.pinned())
    server.offline = True
    picker.load()
    wait_until(lambda: picker.worker is None)
    assert "Offline" in picker.source_note.text() and "cached" in picker.source_note.text()
    assert window.session.settings.common_pb.pinned() == pinned
    picker.search.setText("Invented-200")
    assert any(not picker.list.item(i).isHidden() and "Invented-200" in picker.list.item(i).text()
               for i in range(picker.list.count()))
    picker.search.clear()
    # Visual inspection artifacts use invented records only.
    window.grab().save(str(tmp_path / f"measured-{size[0]}.png"))


def test_newer_revision_keeps_old_values_and_shows_notice(make_window, catalog_client, tmp_path):
    window = make_window()
    client, server = catalog_client
    old = record(9)
    original = pin_records([old])
    window.session.settings.common_pb = CommonPb.from_pin(original)
    window.session.settings_edited()
    assert window.set_step(3)
    page = window.blanks_page
    picker = page.measured_picker
    picker.client, picker.cache_directory = client, tmp_path
    server.details[old["revision_id"]] = dict(old, is_current=False, superseded_by=record(1)["revision_id"])
    page.refresh()
    picker.load()
    wait_until(lambda: picker.worker is None)
    assert "Newer revision available" in picker.pin_note.text()
    assert window.session.settings.common_pb.pinned() == original
    assert any("pinned" in picker.list.item(i).text() for i in range(picker.list.count()))
    # A refresh with an expired sign-in cannot reuse a prior catalogue.
    server.status = 401
    picker.load()
    wait_until(lambda: picker.worker is None)
    assert picker.catalog is None
    assert window.session.settings.common_pb.pinned() == original


def test_switching_model_cancels_pending_measured_selection(make_window, catalog_client, tmp_path):
    window = make_window()
    window.set_step(3)
    page = window.blanks_page
    picker = page.measured_picker
    client, server = catalog_client
    picker.client, picker.cache_directory = client, tmp_path
    picker.sample.setEditText("Invented-100")
    page.measured_radio.setChecked(True)
    wait_until(lambda: picker.worker is None)
    page.sk_radio.setChecked(True)
    wait_until(lambda: not picker.timer.isActive())
    assert window.session.settings.common_pb.model == "stacey_kramers"


def test_loading_new_measured_settings_cancels_an_inflight_mean(make_window, catalog_client, tmp_path, monkeypatch):
    from idtims_app.widgets import measured_pb
    window = make_window()
    window.set_step(3)
    page = window.blanks_page
    picker = page.measured_picker
    client, server = catalog_client
    picker.client, picker.cache_directory = client, tmp_path
    picker.sample.setEditText("Invented-100")
    page.measured_radio.setChecked(True)
    wait_until(lambda: picker.worker is None and bool(window.session.settings.common_pb.records))
    entered, release, completed = threading.Event(), threading.Event(), []
    def held_mean(records):
        entered.set()
        assert release.wait(5)
        return pin_records(records)
    monkeypatch.setattr(measured_pb, "pin_records", held_mean)
    try:
        for index in range(picker.list.count()):
            picker.list.item(index).setSelected(True)
        wait_until(entered.is_set)
        picker.mean_worker.signals.finished.connect(lambda: completed.append(True))
        replacement = CommonPb.from_pin(pin_records([record(10)]))
        window.session.settings.common_pb = replacement
        window.session.settings_edited()
        page.refresh()
        release.set()
        wait_until(lambda: bool(completed))
        assert window.session.settings.common_pb is replacement
    finally:
        release.set()


def test_measured_picker_reuses_lab_choice_without_loading_ratio_rows(make_window, tmp_path, monkeypatch):
    from idtims_app import database_auth
    from idtims_app.window import app_settings
    from idtims_app.widgets.database_dialog import DatabaseDialog
    from uuid import UUID
    monkeypatch.setenv("IDTIMS_CONNECTION_FILE", str(tmp_path / "connection.json"))
    store = database_auth.MemoryTokenStore()
    server = "https://example.invalid"
    store.set(server, "invented-token")
    auth = database_auth.Auth(store=store)
    account = {"id": str(UUID(int=401)), "display_name": "Invented analyst"}
    labs = [{"id": str(UUID(int=i)), "display_name": f"Invented lab {i}"} for i in (400, 402)]
    monkeypatch.setattr(auth, "identity", lambda *a, **kw: account)
    monkeypatch.setattr(auth, "labs", lambda *a, **kw: iter(labs))
    window = make_window()
    window._database_auth = auth
    dialog = DatabaseDialog(window, app_settings())
    try:
        dialog.show_account(server, account, labs)
        dialog.lab.setCurrentIndex(dialog.lab.findData(labs[1]["id"]))
        assert database_auth.saved_connection()[database_auth.SETTINGS_LAB] == labs[1]["id"]
        assert dialog.client.lab_id == labs[1]["id"]
        assert dialog.client.author_id == account["id"]
    finally:
        dialog.close()
        dialog.deleteLater()
        settle()
