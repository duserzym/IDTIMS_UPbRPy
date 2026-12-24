"""Account API and isolated, event-driven desktop account lifecycle."""
import os
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from gui_support import require_gui
require_gui()
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6 import QtCore, QtTest, QtWidgets
from test_gui_steps import app, settle
from test_database_auth import FakeAuth, TOKEN
from idtims_app import database_auth as auth_module
from idtims_app.account_status import AccountStatus, check_account, name_key
from idtims_app.account_controller import AccountController
from idtims_app.widgets.account_button import AccountButton
from IDTIMS_UPbRPy.upbdb import Response

SERVER = "https://upbdb.example.org"


def until(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        settle(1)
        time.sleep(.005)
    assert predicate()


@pytest.fixture(autouse=True)
def delete_windows(app):
    """Delete each test's windows: a theme change restyles every one that is left."""
    yield
    for window in [w for w in app.topLevelWidgets() if isinstance(w, QtWidgets.QMainWindow)]:
        window.close()
        window.deleteLater()
    settle()


@pytest.fixture
def account_env(app, monkeypatch, tmp_path):
    monkeypatch.setenv("IDTIMS_CONNECTION_FILE", str(tmp_path / "connection.json"))
    monkeypatch.setenv("IDTIMS_APP_SETTINGS", str(tmp_path / "window.ini"))
    settings = QtCore.QSettings(str(tmp_path / "account.ini"), QtCore.QSettings.Format.IniFormat)
    store = auth_module.MemoryTokenStore()
    transport = FakeAuth()
    transport.user["display_name"] = "Alex Example"
    auth = auth_module.Auth(store=store, transport=transport)
    monkeypatch.setattr(auth_module, "_token_store", store)
    return settings, auth, transport, store


@pytest.mark.parametrize("state,expected", [("signed_out", "Sign in"), ("checking", "Alex Example"),
    ("signed_in", "Alex Example"), ("offline", "Alex Example"), ("expired", "Sign in")])
def test_button_contract(app, state, expected):
    button = AccountButton()
    button.set_account(state, name="Alex Example", server=SERVER)
    assert button.state == state
    assert button.text() == expected
    clicked = QtTest.QSignalSpy(button.clicked)
    button.click()
    assert clicked.count() == 1


def test_empty_server_never_accesses_credentials(account_env, monkeypatch):
    settings, auth, transport, store = account_env
    monkeypatch.setattr(store, "get", lambda *_: pytest.fail("no server means no keychain"))
    controller = AccountController(settings, auth)
    controller.refresh()
    assert controller.status == AccountStatus()
    assert not controller.workers and not transport.calls
    controller.shutdown()


@pytest.mark.parametrize("failure,expected", [(None, "signed_in"), (401, "expired"),
                                              (503, "offline"), ("network", "offline")])
def test_background_states_and_name_memory(account_env, failure, expected):
    settings, auth, transport, store = account_env
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    settings.setValue(name_key(SERVER), "Alex Example")
    store.set(SERVER, TOKEN)
    threads = []
    def request(*args):
        threads.append(threading.get_ident())
        if failure == "network":
            raise OSError("synthetic network failure")
        return Response(failure, {}) if failure else transport(*args)
    auth.transport = request
    controller = AccountController(settings, auth)
    controller.refresh()
    assert controller.status == AccountStatus("checking", "Alex Example", SERVER)
    until(lambda: not controller.workers)
    assert controller.status.state == expected
    assert threads and all(t != threading.get_ident() for t in threads)
    if expected == "expired":
        assert store.get(SERVER) is None
        assert settings.value(name_key(SERVER)) is None
        controller.refresh()
        until(lambda: not controller.workers)
        assert controller.status.state == "expired"
    else:
        assert controller.status.name == "Alex Example"
        assert settings.value(name_key(SERVER)) == "Alex Example"
    controller.forget(SERVER)
    assert settings.value(name_key(SERVER)) is None
    assert controller.status.state == "signed_out"
    controller.shutdown()


def test_names_are_per_server_and_late_generation_is_ignored(account_env):
    settings, auth, transport, store = account_env
    controller = AccountController(settings, auth)
    settings.setValue(name_key(SERVER), "Alex Example")
    controller.refresh("https://other.example.org")
    assert controller.status.name == ""
    generation = controller.generation
    controller.forget(SERVER)
    controller.accept_result((generation, AccountStatus("signed_in", "Old Example", SERVER), True))
    assert controller.status.state == "signed_out" and controller.status.name == ""
    until(lambda: not controller.workers)
    controller.shutdown()


@pytest.mark.parametrize("reply", [200, 401])
def test_replaced_token_ignores_late_reply_and_401_cannot_delete_new_token(account_env, reply):
    settings, auth, transport, store = account_env
    store.set(SERVER, TOKEN)
    def request(*args):
        store.set(SERVER, "replacement-synthetic-token")
        return Response(reply, transport.user)
    auth.transport = request
    status, current = check_account(auth, SERVER)
    assert not current
    assert store.get(SERVER) == "replacement-synthetic-token"


def test_active_refresh_is_event_driven_after_sixty_seconds(account_env, monkeypatch):
    settings, auth, transport, store = account_env
    controller = AccountController(settings, auth)
    controller.refresh()
    calls = []
    monkeypatch.setattr(controller, "refresh", lambda: calls.append(True))
    controller.application_state_changed(QtCore.Qt.ApplicationState.ApplicationActive)
    assert not calls
    controller.last_check = time.monotonic() - 61
    controller.application_state_changed(QtCore.Qt.ApplicationState.ApplicationInactive)
    assert not calls
    controller.application_state_changed(QtCore.Qt.ApplicationState.ApplicationActive)
    assert calls == [True]
    controller.shutdown()


@pytest.mark.parametrize("account_only", [True, False])
def test_dialog_mode_and_callback(account_env, monkeypatch, account_only):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    monkeypatch.setattr("idtims_app.widgets.database_dialog.QtGui.QDesktopServices.openUrl", lambda *_: True)
    dialog = DatabaseDialog(window, settings, account_only=account_only)
    window._database_dialog = dialog
    dialog.show()
    until(lambda: dialog.worker is None)
    assert dialog.windowTitle() == ("Account" if account_only else "upbdb — measured ratios and dates")
    for widget in (dialog.kind, dialog.uid, dialog.load_target_label, dialog.load_button,
                   dialog.preview_button, dialog.retry_button, dialog.publish_button,
                   dialog.current_button, dialog.refresh_account_button):
        assert widget.isVisible() != account_only
    if account_only:
        assert dialog.sign_in_button.isVisible() and not dialog.sign_out_button.isVisible()
        assert isinstance(dialog.status, QtWidgets.QLabel)
        assert "publish" not in dialog.status.text().lower()
    dialog.sign_in()
    state = auth.pending[1]
    callback = auth_module.AUTH_CALLBACK_URL + "?code=synthetic-code&state=" + state
    window.open_paths([callback])
    until(lambda: dialog.worker is None and dialog.account is not None)
    assert dialog.account["display_name"] == "Alex Example"
    if account_only:
        assert not dialog.sign_in_button.isVisible() and dialog.sign_out_button.isVisible()
        assert dialog.status.text() == "Signed in."
        assert dialog.session_line.isVisible()
        assert dialog.session_line.text() == "This sign-in lasts until the app closes."
    dialog.sign_out()
    until(lambda: dialog.worker is None)
    assert store.get(SERVER) is None and settings.value(name_key(SERVER)) is None
    if account_only:
        assert dialog.sign_in_button.isVisible() and not dialog.sign_out_button.isVisible()
    until(lambda: not window.account_controller.workers)
    dialog.close()
    window.close()


@pytest.mark.parametrize("account_only", [True, False])
def test_closed_callback_reopens_origin_mode(account_env, monkeypatch, account_only):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings, account_only=account_only)
    dialog.fields["url"].setText(SERVER)
    monkeypatch.setattr("idtims_app.widgets.database_dialog.QtGui.QDesktopServices.openUrl", lambda *_: True)
    dialog.sign_in()
    callback = auth_module.AUTH_CALLBACK_URL + "?code=synthetic-code&state=" + auth.pending[1]
    dialog.close()
    calls = []
    monkeypatch.setattr(window, "open_database", lambda **kw: calls.append(kw))
    window.open_paths([callback])
    assert calls == [{"auth_callback": callback, "account_only": account_only}]
    until(lambda: not window.account_controller.workers)
    window.close()


def test_click_opens_account_only_and_header_fits(account_env, monkeypatch):
    from idtims_app.window import MainWindow, MINIMUM_SIZE
    from idtims_app.widgets.database_dialog import DatabaseDialog
    window = MainWindow(confirm_close=False)
    seen = []
    def execute(dialog):
        seen.append(dialog.account_only)
        return 0
    monkeypatch.setattr(DatabaseDialog, "exec", execute)
    window.resize(MINIMUM_SIZE)
    window.show()
    window.account_button.click()
    assert seen == [True]
    controls = [window.back_button, window.next_button, window.inspector_toggle,
                window.check_updates_button, window.account_button]
    for state in AccountButton.STATES:
        window.account_button.set_account(state, name="Alex Example", server=SERVER)
        settle()
        assert window.size() == MINIMUM_SIZE
        previous = None
        for control in controls:
            assert control.isVisible()
            assert window.main_panel.rect().contains(control.geometry())
            if previous:
                assert previous.geometry().right() < control.geometry().left()
            previous = control
    window.close()


def test_start_waits_for_show_and_close_does_not_wait_for_check(account_env, monkeypatch):
    from idtims_app.window import MainWindow, app_settings
    settings, auth, transport, store = account_env
    app_settings().setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    entered, release = threading.Event(), threading.Event()
    store.set(SERVER, TOKEN)
    def blocked(*args):
        entered.set()
        release.wait(3)
        return transport(*args)
    auth.transport = blocked
    window = MainWindow(confirm_close=False, account_checks=True)
    window._database_auth = auth
    window.account_controller.auth = auth
    assert not entered.is_set()
    window.show()
    until(entered.is_set)
    before = time.monotonic()
    window.close()
    assert time.monotonic() - before < .5
    release.set()
    until(lambda: not window.account_controller.workers)
    assert window.account_controller.stopped


def test_default_constructor_never_checks_regardless_of_platform(account_env, monkeypatch):
    from idtims_app.window import MainWindow, app_settings
    settings, auth, transport, store = account_env
    app_settings().setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    monkeypatch.setattr(QtWidgets.QApplication, "platformName", lambda: "cocoa")
    monkeypatch.setattr(store, "get", lambda *_: pytest.fail("default constructor must not access keychain"))
    window = MainWindow(confirm_close=False)
    window.show()
    settle()
    assert not window.account_controller.active
    window.close()


@pytest.mark.parametrize("failure,expected", [(401, "expired"), (503, "offline"), ("network", "offline")])
def test_account_dialog_offline_and_expired_actions(account_env, failure, expected):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    settings.setValue(name_key(SERVER), "Alex Example")
    store.set(SERVER, TOKEN)
    def request(*args):
        if failure == "network":
            raise OSError("synthetic offline")
        return Response(failure, {})
    auth.transport = request
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings, account_only=True)
    dialog.show()
    settle()
    until(lambda: dialog.worker is None)
    if expected == "offline":
        assert dialog.account_label.text() == "Alex Example"
        assert dialog.sign_out_button.isVisible() and dialog.sign_out_button.isEnabled()
        assert not dialog.sign_in_button.isVisible()
        assert "Offline" in dialog.status.text()
        assert dialog.session_line.isVisible()
        assert dialog.session_line.text() == "This sign-in lasts until the app closes."
    else:
        assert settings.value(name_key(SERVER)) is None
        assert dialog.sign_in_button.isVisible() and not dialog.sign_out_button.isVisible()
        assert "expired" in dialog.status.text()
    dialog.close()
    window.close()


def test_process_quit_does_not_wait_for_account_worker(account_env, tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    script = '''
import os, threading
from PySide6 import QtCore
from idtims_app.ui.theme import build_application
from idtims_app import database_auth
from idtims_app.window import MainWindow, app_settings
app = build_application(["isolated-quit-check"])
store = database_auth.MemoryTokenStore()
store.set("https://upbdb.example.org", "synthetic-token")
database_auth._token_store = store
app_settings().setValue(database_auth.SETTINGS_LAST_SERVER, "https://upbdb.example.org")
started = threading.Event()
def blocked(*args):
    started.set()
    threading.Event().wait(30)
auth = database_auth.Auth(store=store, transport=blocked)
window = MainWindow(confirm_close=False, account_checks=True)
window.account_controller.auth = auth
window.show()
def close_when_started():
    if started.is_set():
        window.close()
    else:
        QtCore.QTimer.singleShot(5, close_when_started)
QtCore.QTimer.singleShot(5, close_when_started)
app.exec()
assert started.is_set()
assert window.account_controller.stopped
'''
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                       IDTIMS_APP_SETTINGS=str(tmp_path / "quit.ini"),
                       IDTIMS_CONNECTION_FILE=str(tmp_path / "quit.json"),
                       IDTIMS_AUTOSAVE_DIR=str(tmp_path / "autosave"))
    result = subprocess.run([sys.executable, "-c", script], env=environment,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr


def test_account_window_keeps_expiry_explanation_after_token_was_removed(account_env):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    window.account_controller.expire(SERVER)
    dialog = DatabaseDialog(window, settings, account_only=True)
    dialog.show()
    settle()
    until(lambda: dialog.worker is None)
    assert "expired" in dialog.status.text()
    assert window.account_button.state == "expired"
    dialog.close()
    window.close()
    window.close()  # shutting down a second time is harmless


@pytest.mark.parametrize("account_only", [True, False])
def test_typing_server_does_no_store_reads_or_header_work(account_env, monkeypatch, account_only):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings, account_only=account_only)
    dialog.show()
    settle()
    window.account_controller.display("signed_in", SERVER, "Alex Example")
    monkeypatch.setattr(store, "get", lambda *_: pytest.fail("typing read the store"))
    monkeypatch.setattr(window.account_controller, "refresh", lambda *_: pytest.fail("typing refreshed header"))
    QtTest.QTest.keyClicks(dialog.fields["url"], "https://other.example.org")
    settle()
    assert not transport.calls
    assert window.account_controller.status == AccountStatus("signed_in", "Alex Example", SERVER)
    dialog.close()
    window.close()


@pytest.mark.parametrize("account_only", [True, False])
def test_open_uses_dialog_result_without_repeat_request_on_close(account_env, monkeypatch, account_only):
    from idtims_app.window import MainWindow, app_settings
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    app_settings().setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    store.set(SERVER, TOKEN)
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    def execute(dialog):
        dialog.show()
        settle()
        until(lambda: dialog.worker is None)
        assert dialog.reported_server == SERVER
        assert window.account_button.state == "signed_in"
        dialog.close()
        return 0
    monkeypatch.setattr(DatabaseDialog, "exec", execute)
    window.open_database(account_only=account_only)
    settle()
    until(lambda: not window.account_controller.workers)
    assert [call[1] for call in transport.calls].count("/v1/accounts/me") == 1
    window.close()


@pytest.mark.parametrize("account_only", [True, False])
def test_signin_and_signout_report_without_repeat_checks(account_env, monkeypatch, account_only):
    from idtims_app.window import MainWindow, app_settings
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    app_settings().setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    monkeypatch.setattr("idtims_app.widgets.database_dialog.QtGui.QDesktopServices.openUrl", lambda *_: True)
    def execute(dialog):
        dialog.show()
        settle()
        until(lambda: dialog.worker is None)
        transport.calls.clear()
        dialog.sign_in()
        assert not window.account_controller.workers
        callback = auth_module.AUTH_CALLBACK_URL + "?code=synthetic-code&state=" + auth.pending[1]
        dialog.complete_sign_in(callback)
        until(lambda: dialog.worker is None and dialog.account is not None)
        assert window.account_button.state == "signed_in"
        assert [call[1] for call in transport.calls].count("/v1/accounts/me") == 1
        transport.calls.clear()
        dialog.sign_out()
        until(lambda: dialog.worker is None)
        assert window.account_button.state == "signed_out"
        dialog.close()
        return 0
    monkeypatch.setattr(DatabaseDialog, "exec", execute)
    window.open_database(account_only=account_only)
    settle()
    assert [call[1] for call in transport.calls] == ["/v1/auth/logout"]
    assert not window.account_controller.workers
    window.close()


@pytest.mark.parametrize("state", ["signed_in", "offline", "expired", "signed_out"])
def test_recheck_keeps_known_state_until_result(account_env, state):
    settings, auth, transport, store = account_env
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    store.set(SERVER, TOKEN)
    controller = AccountController(settings, auth)
    controller.report(AccountStatus(state, "Alex Example" if state in {"signed_in", "offline"} else "", SERVER))
    previous = controller.status
    seen = []
    controller.changed.connect(lambda status: seen.append(status.state))
    controller.refresh()
    assert controller.status == previous
    until(lambda: not controller.workers)
    assert "checking" not in seen
    assert controller.status.state == "signed_in"
    controller.shutdown()


def test_offline_retry_is_single_shot_and_stops_on_other_states_and_shutdown(account_env):
    settings, auth, transport, store = account_env
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    store.set(SERVER, TOKEN)
    transport.offline = True
    controller = AccountController(settings, auth)
    controller.refresh()
    until(lambda: not controller.workers)
    assert controller.status.state == "offline"
    assert controller.offline_retry.isSingleShot()
    assert controller.offline_retry.interval() == 60_000
    assert controller.offline_retry.isActive()
    transport.offline = False
    controller.offline_retry.start(1)
    until(lambda: controller.status.state == "signed_in" and not controller.workers)
    assert not controller.offline_retry.isActive()
    controller.offline_retry.setInterval(60_000)
    for state in ("signed_out", "expired", "checking", "signed_in"):
        controller.display("offline", SERVER)
        assert controller.offline_retry.isActive()
        controller.display(state, SERVER)
        assert not controller.offline_retry.isActive()
    controller.display("offline", SERVER)
    controller.shutdown()
    assert not controller.offline_retry.isActive()


def test_account_dialog_fits_text_with_one_primary_action(account_env):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings, account_only=True)
    dialog.show()
    for text in ("Sign in to UPbDB in your browser.", "This sign-in lasts until the app closes.",
                 "Offline or server unavailable. You are still signed in. This sign-in lasts until the app closes."):
        dialog.status.setPlainText(text)
        settle()
        assert dialog.status.height() >= dialog.status.heightForWidth(dialog.status.width())
        assert dialog.height() < 400
        assert dialog.height() <= dialog.layout().totalSizeHint().height() + 4
        assert sum(button.isVisible() and button.isDefault() for button in
                   (dialog.sign_in_button, dialog.sign_out_button, dialog.close_button)) == 1
        assert sum(button.isVisible() and bool(button.property("accent")) for button in
                   (dialog.sign_in_button, dialog.sign_out_button, dialog.close_button)) == 1
    dialog.close()
    window.close()


@pytest.mark.parametrize("saved_changed", [True, False])
def test_close_refreshes_for_changed_saved_server_or_missing_report(account_env, monkeypatch, saved_changed):
    from idtims_app.window import MainWindow, app_settings
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    app_settings().setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    calls = []
    monkeypatch.setattr(window.account_controller, "refresh", lambda: calls.append(window.account_controller.saved_server()))
    def execute(dialog):
        if saved_changed:
            dialog.report_account(AccountStatus(server=SERVER))
            app_settings().setValue(auth_module.SETTINGS_LAST_SERVER, "https://other.example.org")
        return 0
    monkeypatch.setattr(DatabaseDialog, "exec", execute)
    window.open_account()
    assert calls == ["https://other.example.org" if saved_changed else SERVER]
    window.close()


def test_report_rejects_stale_token_without_changing_state(account_env):
    settings, auth, transport, store = account_env
    controller = AccountController(settings, auth)
    controller.report(AccountStatus("signed_in", "Alex Example", SERVER))
    assert not controller.report(AccountStatus("expired", server=SERVER), token_current=False)
    assert controller.status == AccountStatus("signed_in", "Alex Example", SERVER)
    controller.shutdown()


@pytest.mark.parametrize("args,checks", [([], True), (["--export", "synthetic.png"], False)])
def test_entrypoint_explicitly_enables_only_interactive_account_checks(account_env, monkeypatch, app, args, checks):
    from idtims_app import main, launch, window, ui
    class Constructed(Exception):
        pass
    captured = {}
    def construct(**kwargs):
        captured.update(kwargs)
        raise Constructed
    monkeypatch.setattr(window, "MainWindow", construct)
    monkeypatch.setattr(ui.theme, "build_application", lambda *args, **kwargs: app)
    monkeypatch.setattr(launch, "SingleInstance", lambda: object())
    with pytest.raises(Constructed):
        main.main(args)
    assert captured["account_checks"] is checks



def test_full_database_dialog_presentation_matches_main(account_env):
    """The labels, controls and initial sizes recorded from main stay intact."""
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, _, _ = account_env
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings)
    assert dialog.windowTitle() == "upbdb — measured ratios and dates"
    assert dialog.size() == QtCore.QSize(880, 600)
    assert dialog.minimumSize() == QtCore.QSize(620, 440)
    assert dialog.maximumSize() == QtCore.QSize(16777215, 16777215)
    form = dialog.layout().itemAt(0).layout()
    assert isinstance(form, QtWidgets.QFormLayout)
    assert [form.itemAt(row, QtWidgets.QFormLayout.ItemRole.LabelRole).widget().text()
            for row in (0, 1, 2, 4)] == ["Server address", "Account", "Lab", "Load current ratios"]
    assert dialog.account_label.text() == "Not signed in"
    assert dialog.fields["url"].placeholderText() == "upbdb server address"
    assert dialog.uid.placeholderText() == "UUID from UPb Lab"
    assert [dialog.kind.itemText(i) for i in range(dialog.kind.count())] == [
        "Sample", "Chemistry batch", "Fraction"]
    buttons = [dialog.sign_in_button, dialog.sign_out_button, dialog.refresh_account_button,
               dialog.load_button, dialog.preview_button, dialog.retry_button,
               dialog.publish_button, dialog.current_button, dialog.close_button]
    assert [button.text() for button in buttons] == [
        "Sign in…", "Sign out", "Refresh account", "Load ratios", "Preview dates",
        "Resume outbox", "Publish drafts", "Publish and make current", "Close"]
    assert all(button.autoDefault() and not button.property("accent") for button in buttons)
    assert all(button.minimumSize() == QtCore.QSize(0, 0) for button in buttons)
    assert not dialog.styleSheet()
    assert isinstance(dialog.status, QtWidgets.QPlainTextEdit) and dialog.status.isReadOnly()
    dialog.close()
    window.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("state", ["signed_out", "signed_in", "offline", "expired"])
def test_account_window_design_geometry_and_actions(account_env, theme, state):
    from idtims_app.ui.theme import apply_theme
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    settings.setValue(auth_module.SETTINGS_LAST_SERVER, SERVER)
    settings.setValue(name_key(SERVER), "Alex Example")
    signed_in = state in {"signed_in", "offline"}
    if state != "signed_out":
        store.set(SERVER, TOKEN)
    if state in {"offline", "expired"}:
        auth.transport = lambda *_: Response(503 if state == "offline" else 401, {})
    apply_theme(QtWidgets.QApplication.instance(), theme)
    window = MainWindow(theme_mode=theme, confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings, account_only=True)
    try:
        dialog.show()
        settle()
        until(lambda: dialog.worker is None)
        settle()
        assert dialog.width() == 400
        assert dialog.layout().contentsMargins() == QtCore.QMargins(20, 20, 20, 20)
        assert dialog.account_title.text() == "Account"
        assert dialog.account_title.font().pixelSize() == 16
        assert dialog.account_title.pos() == QtCore.QPoint(20, 20)
        assert dialog.account_title.height() == dialog.account_title.sizeHint().height()
        server_block = dialog.fields["url"].parentWidget()
        assert server_block.y() - (dialog.account_title.y() + dialog.account_title.height()) == 16
        assert dialog.account_label.font().pixelSize() == 14
        assert dialog.status.font().pixelSize() == 13
        assert dialog.fields["url"].height() == 34
        assert dialog.fields["url"].width() == 360
        # Offline has no lab list, so the empty field is hidden.
        has_lab = state == "signed_in"
        assert dialog.lab_block.isVisible() == has_lab
        assert dialog.session_line.isVisible() == signed_in
        assert dialog.account_label.text() == ("Alex Example" if signed_in else "Not signed in")
        assert dialog.status.text() == {
            "signed_out": "Sign in to connect to this server.",
            "signed_in": "Signed in.",
            "offline": "Offline or server unavailable. You are still signed in.",
            "expired": "Your sign-in expired. Please sign in again.",
        }[state]
        for value in (dialog.fields["url"], dialog.account_label, dialog.lab):
            if value.isVisible():
                label = value.parentWidget().layout().itemAt(0).widget()
                assert label.font().pixelSize() == 12
                assert value.y() - (label.y() + label.height()) == 4
        assert dialog.fields["url"].parentWidget().layout().itemAt(0).widget().text() == "Server"
        assert dialog.account_label.height() == dialog.account_label.sizeHint().height()
        assert dialog.status.height() == dialog.status.heightForWidth(dialog.status.width())
        last_block = dialog.lab_block if has_lab else dialog.account_label.parentWidget()
        assert dialog.status.y() - (last_block.y() + last_block.height()) == 16
        last_line = dialog.session_line if signed_in else dialog.status
        assert dialog.close_button.y() - (last_line.y() + last_line.height()) == 20
        assert dialog.close_button.height() == 32
        action = dialog.sign_out_button if signed_in else dialog.sign_in_button
        assert action.height() == 32
        assert dialog.close_button.x() - (action.x() + action.width()) == 8
        assert dialog.close_button.x() + dialog.close_button.width() == 380
        assert dialog.sign_in_button.isDefault() == (not signed_in)
        assert not dialog.sign_out_button.isDefault() and not dialog.sign_out_button.autoDefault()
        assert not dialog.sign_out_button.property("accent")
        assert not dialog.close_button.property("accent")
        assert QtWidgets.QApplication.focusWidget() == (dialog.close_button if signed_in else action)
        if has_lab:
            assert dialog.lab.height() == 34 and dialog.lab.width() == 360
        if signed_in:
            assert dialog.session_line.height() == dialog.session_line.heightForWidth(360)
        # Sample the middle of the straight left edge: exactly the first pixel
        # differs from the fill, so a plain button keeps its 1 px theme outline.
        dialog.close_button.clearFocus()
        for button in (dialog.close_button, dialog.sign_out_button) if signed_in else (dialog.close_button,):
            pixels = button.grab().toImage()
            middle = pixels.height() // 2
            assert pixels.pixelColor(0, middle) != pixels.pixelColor(1, middle)
            assert pixels.pixelColor(1, middle) == pixels.pixelColor(2, middle)
    finally:
        dialog.close()
        window.close()
        apply_theme(QtWidgets.QApplication.instance(), "light")


def test_kept_sign_in_hides_only_the_session_line(account_env):
    from idtims_app.window import MainWindow
    from idtims_app.widgets.database_dialog import DatabaseDialog
    settings, auth, transport, store = account_env
    store.persistent = True
    window = MainWindow(confirm_close=False)
    window._database_auth = auth
    dialog = DatabaseDialog(window, settings, account_only=True)
    try:
        dialog.show_account(SERVER, transport.user, [])
        dialog.show()
        settle()
        assert dialog.status.text() == "Signed in."
        assert dialog.session_line.isHidden()
        assert dialog.lab_block.isVisible()
        assert not dialog.sign_out_button.isDefault()
    finally:
        dialog.close()
        window.close()
