"""Studio-style auth with in-process transport and synthetic keychain only."""
import copy
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from IDTIMS_UPbRPy.upbdb import Response, OfflineError
from idtims_app import database_auth as auth
from idtims_app import database_cli
from test_database_reduction import uid, connected

SERVER = "https://example.invalid"
TOKEN = "synthetic-private-bearer"


class FakeAuth:
    def __init__(self):
        self.calls = []
        self.codes = {"synthetic-code"}
        self.revoked = False
        self.offline = False
        self.user = {"id": uid(4), "display_name": "Synthetic Analyst", "username": "analyst"}
        self.labs = [{"id": uid(1), "display_name": "Synthetic Lab", "my_role": "member"},
                     {"id": uid(2), "display_name": "Other Lab", "my_role": "owner"}]
        self.tokens = {TOKEN}

    def __call__(self, method, url, headers, data):
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        body = json.loads(data) if data else None
        self.calls.append((method, path, query, dict(headers), body))
        if self.offline:
            raise OfflineError("Synthetic offline")
        assert headers["User-Agent"].startswith("IDTIMS-Reduction/")
        if path == "/v1/auth/exchange":
            assert "Authorization" not in headers
            if body["code"] not in self.codes:
                return Response(401, {"detail": TOKEN})
            self.codes.remove(body["code"])
            return Response(200, {"token": TOKEN})
        bearer = headers.get("Authorization", "").removeprefix("Bearer ")
        if bearer not in self.tokens or self.revoked:
            return Response(401, {"detail": TOKEN})
        if path == "/v1/accounts/me":
            return Response(200, copy.deepcopy(self.user))
        if path == "/v1/labs":
            assert query["limit"] == ["500"]
            start = int(query.get("after", ["0"])[0])
            return Response(200, self.labs[start:start+1],
                            {"X-Next-Cursor": str(start+1)} if start+1 < len(self.labs) else {})
        if path == "/v1/auth/logout":
            assert method == "POST"
            self.revoked = True
            return Response(204, None)
        return Response(200, [])


@pytest.fixture
def auth_setup(monkeypatch, tmp_path):
    for key in ("UPBDB_URL", "UPBDB_TOKEN", "UPBDB_LAB_ID", "UPBDB_AUTHOR_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("IDTIMS_CONNECTION_FILE", str(tmp_path / "connection.json"))
    store = auth.MemoryTokenStore()
    server = FakeAuth()
    manager = auth.Auth(store=store, transport=server)
    monkeypatch.setattr(auth, "_token_store", store)
    return manager, server, store


def complete(manager):
    url = manager.begin(SERVER)
    query = parse_qs(urlsplit(url).fragment.split("?", 1)[1])
    assert query["app"] == ["idtims"] and query["callback"] == [auth.AUTH_CALLBACK_URL]
    return manager.complete(auth.AUTH_CALLBACK_URL + "?code=synthetic-code&state=" + query["state"][0])


def test_studio_flow_exchange_identity_labs_and_revoke(auth_setup, tmp_path):
    manager, server, store = auth_setup
    base, user = complete(manager)
    assert base == SERVER and user["id"] == uid(4) and store.get(base) == TOKEN
    assert [lab["id"] for lab in manager.labs(base)] == [uid(1), uid(2)]
    assert manager.sign_out(base) and server.revoked and store.get(base) is None
    assert manager.pending is None and not list(tmp_path.iterdir())
    assert [call[1] for call in server.calls] == ["/v1/auth/exchange", "/v1/accounts/me",
                                                "/v1/labs", "/v1/labs", "/v1/auth/logout"]


@pytest.mark.parametrize("link", [
    "idtims://auth/callback?code=synthetic-code&state=wrong",
    "idtims://auth/callback?code=synthetic-code&state=wrong&server=https://evil.invalid",
    "idtims://auth/callback?code=one&code=two&state=wrong",
    "idtims://auth/callback/other?code=x&state=wrong",
    "idtims://user@auth/callback?code=x&state=wrong",
])
def test_unsolicited_wrong_state_and_cross_server_links_refused(auth_setup, link):
    manager, server, store = auth_setup
    manager.begin(SERVER)
    with pytest.raises(ValueError, match="sign-in"):
        manager.complete(link)
    assert not server.calls and not store.tokens


def test_no_pending_or_expired_state_refuses_exchange(auth_setup):
    manager, server, store = auth_setup
    with pytest.raises(ValueError):
        manager.complete(auth.AUTH_CALLBACK_URL + "?code=synthetic-code&state=unknown")
    manager.begin(SERVER)
    manager.pending = (SERVER, "state", -999999)
    with pytest.raises(ValueError):
        manager.complete(auth.AUTH_CALLBACK_URL + "?code=synthetic-code&state=state")
    assert not server.calls


def test_saved_connection_is_nonsecret_and_shared_headless(auth_setup):
    manager, server, store = auth_setup
    complete(manager)
    auth.save_connection(SERVER, uid(2))
    value = json.loads(auth.config_path().read_text())
    assert value == {auth.SETTINGS_LAST_SERVER: SERVER, auth.SETTINGS_LAB: uid(2)}
    assert TOKEN not in auth.config_path().read_text()
    client = database_cli.connection(auth=manager, transport=server)
    assert client.scope == {"server": SERVER, "lab_id": uid(2), "author_id": uid(4)}
    assert client.token == TOKEN


def test_automation_author_is_me_and_optional_author_must_agree(auth_setup, monkeypatch):
    manager, server, store = auth_setup
    monkeypatch.setenv("UPBDB_URL", "EXAMPLE.invalid/v1/")
    monkeypatch.setenv("UPBDB_TOKEN", TOKEN)
    monkeypatch.setenv("UPBDB_LAB_ID", uid(1))
    client = database_cli.connection(auth=manager, transport=server)
    assert client.author_id == uid(4) and not store.tokens
    monkeypatch.setenv("UPBDB_AUTHOR_ID", uid(4))
    assert database_cli.connection(auth=manager, transport=server).author_id == uid(4)
    monkeypatch.setenv("UPBDB_AUTHOR_ID", uid(999))
    with pytest.raises(ValueError, match="does not match the signed-in account"):
        database_cli.connection(auth=manager, transport=server)
    assert not auth.config_path().exists()


def test_labs_not_typed_or_inherited_across_server(auth_setup):
    manager, server, store = auth_setup
    store.set(SERVER, TOKEN)
    auth.save_connection("https://other.invalid", uid(999))
    with pytest.raises(ValueError, match="Choose a lab"):
        database_cli.connection({"url": SERVER}, auth=manager, transport=server)
    with pytest.raises(ValueError, match="Choose a lab"):
        database_cli.connection({"url": SERVER, "lab_id": uid(999)}, auth=manager, transport=server)


@pytest.mark.parametrize("transport_error", [RuntimeError, OfflineError])
def test_401_forgets_token_and_errors_do_not_echo_credentials(auth_setup, transport_error):
    manager, server, store = auth_setup
    store.set(SERVER, TOKEN)
    server.revoked = True
    with pytest.raises(ValueError) as error:
        manager.identity(SERVER)
    assert TOKEN not in str(error.value) and store.get(SERVER) is None
    manager.transport = lambda *args: Response(500, {"token": TOKEN})
    with pytest.raises(ValueError) as error:
        manager.identity(SERVER, token=TOKEN)
    assert TOKEN not in str(error.value)
    def broken(*args):
        raise transport_error("Request failed: " + TOKEN)
    manager.transport = broken
    with pytest.raises(OfflineError) as error:
        manager.identity(SERVER, token=TOKEN)
    assert TOKEN not in str(error.value)


def test_offline_signout_forgets_locally_and_reports_unconfirmed_revocation(auth_setup):
    manager, server, store = auth_setup
    store.set(SERVER, TOKEN)
    server.offline = True
    assert not manager.sign_out(SERVER) and not store.tokens


@pytest.mark.parametrize("value,expected", [
    ("lab.example.invalid/", "https://lab.example.invalid"),
    ("localhost:8000/v1", "http://localhost:8000"),
    ("HTTP://Lab.Example.invalid/database/v1/", "http://lab.example.invalid/database"),
])
def test_studio_server_normalization(value, expected):
    assert auth.normalize_server(value) == expected


@pytest.mark.parametrize("value", ["", "ftp://example.invalid", "https://user:secret@example.invalid",
                                        "https://example.invalid?token=secret", "https://example.invalid/#secret"])
def test_unsafe_server_address_refused(value):
    with pytest.raises(ValueError):
        auth.normalize_server(value)


def test_system_keychain_service_and_no_file_backend(monkeypatch):
    class Backend:
        __module__ = "keyring.backends.macOS"
        def __init__(self):
            self.values, self.calls = {}, []
        def get_password(self, service, username):
            self.calls.append(("get", service, username))
            return self.values.get((service, username))
        def set_password(self, service, username, token):
            self.calls.append(("set", service, username))
            self.values[service, username] = token
        def delete_password(self, service, username):
            self.calls.append(("delete", service, username))
            self.values.pop((service, username), None)
    backend = Backend()
    real_import = auth.importlib.import_module
    monkeypatch.setattr(auth.importlib, "import_module", lambda name: SimpleNamespace(get_keyring=lambda: backend)
                        if name == "keyring" else real_import(name))
    store = auth.KeyringTokenStore()
    store.set(SERVER + "/v1", TOKEN)
    assert store.persistent and store.get(SERVER) == TOKEN
    store.delete(SERVER)
    assert store.get(SERVER) is None
    assert all(service == "IDTIMS_UPbRPy" and username == SERVER for action, service, username in backend.calls)
    class FileBackend(Backend):
        __module__ = "keyrings.alt.file"
    unsafe = FileBackend()
    monkeypatch.setattr(auth.importlib, "import_module", lambda name: SimpleNamespace(get_keyring=lambda: unsafe))
    memory = auth.KeyringTokenStore()
    memory.set(SERVER, TOKEN)
    assert not memory.persistent and memory.get(SERVER) == TOKEN and not unsafe.calls
    memory.delete(SERVER)
    assert memory.get(SERVER) is None


def test_missing_keyring_is_memory_only(monkeypatch):
    def missing(name):
        raise ImportError("No keyring installed")
    monkeypatch.setattr(auth.importlib, "import_module", missing)
    store = auth.KeyringTokenStore()
    store.set(SERVER, TOKEN)
    assert not store.persistent and store.get(SERVER) == TOKEN
    store.delete(SERVER)
    assert store.get(SERVER) is None


def test_connection_signin_through_publication_and_outbox_uses_verified_author(auth_setup, monkeypatch, tmp_path, connected, capsys):
    from test_database_reduction import ROOT
    manager, auth_server, store = auth_setup
    reduction_client, reduction_server = connected
    def combined(method, url, headers, data):
        if urlsplit(url).path.startswith(("/v1/auth/", "/v1/accounts/", "/v1/labs")):
            return auth_server(method, url, headers, data)
        assert headers["Authorization"] == "Bearer " + TOKEN
        return reduction_server(method, url, headers, data)
    manager.transport = combined
    complete(manager)
    auth.save_connection(SERVER, uid(1))
    monkeypatch.setattr(database_cli, "connection", lambda: auth.connection(auth=manager, transport=combined))
    args = ["--sample", uid(2), "--accept-database-spike", "--confirm-no-oxide", "--make-current",
            "--settings", str(ROOT / "examples/synthetic_settings.json"), "--outbox", str(tmp_path / "outbox")]
    assert database_cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["publication"][0]["revision"]["author_id"] == uid(4)
    assert result["preview"][0]["fraction_inputs"]["Sample Weight (mg)"]["source"] == "database row"
    assert reduction_server.current[uid(10)]
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert TOKEN not in path.read_text() and "synthetic-code" not in path.read_text()
    assert manager.sign_out(SERVER)
    assert database_cli.main(["--retry-outbox", "--outbox", str(tmp_path / "outbox")]) == 1
    assert "Sign in" in capsys.readouterr().err


def test_large_labs_list_uses_paged_requests_and_preserves_filters(auth_setup):
    manager, server, store = auth_setup
    store.set(SERVER, TOKEN)
    labs = [{"id": uid(100+i), "display_name": f"Synthetic lab {i}"} for i in range(2501)]
    calls = []
    def pages(method, url, headers, data):
        query = parse_qs(urlsplit(url).query)
        assert query["limit"] == ["500"]
        offset = int(query.get("after", ["0"])[0])
        calls.append(offset)
        return Response(200, labs[offset:offset+500],
                        {"x-next-cursor": str(offset+500)} if offset+500 < len(labs) else {})
    manager.transport = pages
    assert list(manager.labs(SERVER)) == labs and calls == [0, 500, 1000, 1500, 2000, 2500]


def test_production_reduction_401_forgets_saved_authentication(auth_setup):
    manager, server, store = auth_setup
    store.set(SERVER, TOKEN)
    manager.transport = lambda *args: Response(401, {})
    assert manager.reduction_transport(SERVER)("GET", SERVER + "/v1/test", {}, None).status == 401
    assert store.get(SERVER) is None
