"""Qt-free Studio-style upbdb browser authentication and private credentials.

Faithful port of the auth subset of UPbRPy.integration.upbdb and GUI.database;
see DATABASE_AUTH_SOURCE.md. Scientific clients/notebook APIs are independent.
Only nonsecret connection choices go to disk. Browser state is process-local.
"""
from __future__ import annotations

import gzip
import hmac
import importlib
import json
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, HTTPSHandler, build_opener

from IDTIMS_UPbRPy import __version__
from IDTIMS_UPbRPy.upbdb import Client, Response, OfflineError, _NoRedirect, uuid_text

KEYRING_SERVICE = "IDTIMS_UPbRPy"
AUTH_CALLBACK_URL = "idtims://auth/callback"
SETTINGS_LAST_SERVER = "database/last_server"  # Same server-address key as Studio.
SETTINGS_LAB = "database/lab_id"


def normalize_server(server):
    """Studio normalization, with credentials/query/fragment rejected."""
    text = str(server or "").strip()
    if not text:
        raise ValueError("Enter the database server address.")
    if "://" not in text:
        host = text.split("/", 1)[0].split(":", 1)[0].lower()
        local = host in {"localhost", "127.0.0.1", "[::1]"} or host.endswith(".localhost")
        text = ("http://" if local else "https://") + text
    parts = urlsplit(text)
    if (parts.scheme.lower() not in {"http", "https"} or not parts.netloc or
            parts.username or parts.password or parts.query or parts.fragment):
        raise ValueError("Use an http(s) database server address without credentials, query or fragment.")
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"


class MemoryTokenStore:
    """Tests or a missing/unusable system keychain; never a file fallback."""
    persistent = False

    def __init__(self):
        self.tokens = {}

    def get(self, server):
        return self.tokens.get(normalize_server(server))

    def set(self, server, token):
        self.tokens[normalize_server(server)] = token

    def delete(self, server):
        self.tokens.pop(normalize_server(server), None)


class KeyringTokenStore:
    """Studio's system keychain pattern, scoped to this app's service name.

    File-backed third-party backends are refused. Like Studio, unavailable
    keychains fall back to process memory and surface that fact in the UI.
    """
    persistent = True

    def __init__(self, service=KEYRING_SERVICE):
        self.service = service
        self._fallback = MemoryTokenStore()
        self._deleted = set()

    def _keyring(self):
        module = importlib.import_module("keyring")
        backend = module.get_keyring()
        name = type(backend).__module__
        system = ("keyring.backends.macOS", "keyring.backends.Windows",
                  "keyring.backends.SecretService", "keyring.backends.kwallet",
                  "keyring.backends.libsecret")
        if not name.startswith(system):
            # Chainer can select an unsafe file backend: select a system member.
            backend = next((b for b in getattr(backend, "backends", ())
                            if type(b).__module__.startswith(system)), None)
            if backend is None:
                raise RuntimeError("No system keychain backend")
        return backend

    def get(self, server):
        server = normalize_server(server)
        if server in self._deleted:
            return None
        try:
            return self._fallback.get(server) or self._keyring().get_password(self.service, server)
        except Exception:
            self.persistent = False
            return self._fallback.get(server)

    def set(self, server, token):
        server = normalize_server(server)
        self._deleted.discard(server)
        try:
            self._keyring().set_password(self.service, server, token)
            self._fallback.delete(server)
            self.persistent = True
        except Exception:
            self.persistent = False
            self._fallback.set(server, token)

    def delete(self, server):
        server = normalize_server(server)
        self._deleted.add(server)
        self._fallback.delete(server)
        try:
            self._keyring().delete_password(self.service, server)
        except Exception:
            pass


_token_store = KeyringTokenStore()


def token_store():
    return _token_store


def config_path():
    override = os.environ.get("IDTIMS_CONNECTION_FILE")
    if override:
        return Path(override)
    if sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    elif os.name == "nt":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "idtims-reduction" / "database-connection.json"


def saved_connection():
    path = config_path()
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return {k: value[k] for k in (SETTINGS_LAST_SERVER, SETTINGS_LAB) if k in value}
    except (ValueError, TypeError):
        raise ValueError("The saved database connection is unreadable. Choose the server and lab again.") from None


def save_connection(server, lab_id=None):
    from idtims_app.database import atomic_write
    value = {SETTINGS_LAST_SERVER: normalize_server(server)}
    if lab_id:
        value[SETTINGS_LAB] = uuid_text(lab_id)
    atomic_write(config_path(), value)


def auth_transport(method, url, headers, data):
    """Verified native TLS, no redirects, no total-transfer deadline."""
    from idtims_app.labupdate.tls import https_context
    request = Request(url, headers=headers, data=data, method=method)
    try:
        reply = build_opener(_NoRedirect(), HTTPSHandler(context=https_context())).open(request, timeout=30)
    except HTTPError as exc:
        reply = exc
    except (URLError, OSError, TimeoutError):
        raise OfflineError("Cannot reach upbdb. Check the server address and connection.") from None
    try:
        with reply:
            raw = reply.read()
            if reply.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            try:
                body = json.loads(raw) if raw else None
            except (ValueError, UnicodeError):
                body = None
            return Response(reply.code, body, {k.lower(): v for k, v in reply.headers.items()})
    except (OSError, TimeoutError):
        raise OfflineError("The upbdb response was interrupted. Try again when connected.") from None


class Auth:
    def __init__(self, *, store=None, transport=None):
        self.store = store if store is not None else token_store()
        self.transport = transport or auth_transport
        self.pending = None

    def request(self, server, path, *, method="GET", body=None, token=None, public=False):
        server = normalize_server(server)
        headers = {"Accept": "application/json", "Accept-Encoding": "gzip",
                   "User-Agent": f"IDTIMS-Reduction/{__version__}"}
        if not public:
            token = token or self.store.get(server)
            if not token:
                raise ValueError("Sign in to upbdb before loading or publishing.")
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            reply = self.transport(method, server + "/v1/" + path, headers, data)
        except Exception:
            # Never echo response/transport exceptions that may contain credentials.
            raise OfflineError("Cannot reach upbdb. Check the server address and connection.") from None
        if reply.status == 401:
            self.store.delete(server)
            raise ValueError("Your upbdb sign-in expired or was revoked. Sign in again.")
        if reply.status not in {200, 201, 204}:
            raise ValueError(f"upbdb returned HTTP {reply.status} while checking sign-in. Try again or ask the lab administrator.")
        return reply

    def reduction_transport(self, server):
        # Same fake can exercise auth and scientific requests; real reductions
        # retain their existing transport and canonical protocol.
        from IDTIMS_UPbRPy.upbdb import http_transport
        transport = self.transport if self.transport is not auth_transport else http_transport
        def send(method, url, headers, data):
            reply = transport(method, url, headers, data)
            if reply.status == 401:
                self.store.delete(server)
            return reply
        return send

    def identity(self, server, *, token=None):
        account = self.request(server, "accounts/me", token=token).body
        if not isinstance(account, dict) or not account.get("id"):
            raise ValueError("upbdb returned no signed-in account.")
        account = dict(account, id=uuid_text(account["id"]))
        return account

    def labs(self, server, *, token=None):
        cursor, seen = None, set()
        while True:
            query = {"limit": 500}
            if cursor:
                query["after"] = cursor
            reply = self.request(server, "labs?" + urlencode(query), token=token)
            if not isinstance(reply.body, list):
                raise ValueError("upbdb returned no lab list.")
            # /labs already restricts visibility to this signed-in account.
            yield from reply.body
            cursor = {k.lower(): v for k, v in reply.headers.items()}.get("x-next-cursor")
            if not cursor:
                return
            if cursor in seen:
                raise ValueError("upbdb repeated a lab paging cursor.")
            seen.add(cursor)

    def begin(self, server):
        server = normalize_server(server)
        state = secrets.token_urlsafe(24)
        self.pending = (server, state, time.monotonic())
        return server + "/app/#/connect?" + urlencode(
            {"app": "idtims", "callback": AUTH_CALLBACK_URL, "state": state})

    def complete(self, link):
        """State binds the server; callback links cannot choose a connection."""
        parts = urlsplit(link)
        query = parse_qs(parts.query, keep_blank_values=True)
        if (parts.scheme != "idtims" or parts.netloc != "auth" or parts.path != "/callback" or
                parts.fragment or set(query) - {"code", "state", "error"} or
                any(len(values) != 1 for values in query.values())):
            raise ValueError("This is not a valid ID-TIMS sign-in callback.")
        pending = self.pending
        if (not pending or time.monotonic() - pending[2] > 600 or
                not hmac.compare_digest(query.get("state", [""])[0], pending[1])):
            raise ValueError("This sign-in link is not the one ID-TIMS started. Sign in again.")
        self.pending = None
        if query.get("error") or not query.get("code", [""])[0]:
            raise ValueError("upbdb did not complete sign-in. Start sign-in again.")
        server = pending[0]
        payload = self.request(server, "auth/exchange", method="POST", public=True,
                               body={"code": query["code"][0]}).body
        if not isinstance(payload, dict) or not isinstance(payload.get("token"), str) or not payload["token"]:
            raise ValueError("upbdb returned no sign-in token.")
        token = payload["token"]
        account = self.identity(server, token=token)
        self.store.set(server, token)
        return server, account

    def sign_out(self, server):
        self.pending = None
        revoked = True
        try:
            if self.store.get(server):
                self.request(server, "auth/logout", method="POST")
        except (OSError, ValueError):
            revoked = False
        finally:
            self.store.delete(server)
        return revoked


def connection(values=None, *, token=None, transport=None, auth=None):
    """Verify identity/labs for saved credentials or automation, without Qt."""
    values = values or {}
    saved = saved_connection()
    server = normalize_server(values.get("url") or os.environ.get("UPBDB_URL") or
                              saved.get(SETTINGS_LAST_SERVER))
    lab_id = values.get("lab_id") or os.environ.get("UPBDB_LAB_ID")
    if not lab_id and server == saved.get(SETTINGS_LAST_SERVER):
        lab_id = saved.get(SETTINGS_LAB)
    auth = auth or Auth(transport=transport)
    token = token or os.environ.get("UPBDB_TOKEN") or auth.store.get(server)
    if not token:
        raise ValueError("Sign in through Database connection, or supply UPBDB_URL, UPBDB_LAB_ID and UPBDB_TOKEN for automation.")
    account = auth.identity(server, token=token)
    expected = values.get("author_id") or os.environ.get("UPBDB_AUTHOR_ID")
    if expected and uuid_text(expected) != account["id"]:
        raise ValueError("UPBDB_AUTHOR_ID does not match the signed-in account. Remove it or use that account's UUID.")
    labs = list(auth.labs(server, token=token))
    if not lab_id and len(labs) == 1:
        lab_id = labs[0]["id"]
    if not lab_id or uuid_text(lab_id) not in {uuid_text(lab["id"]) for lab in labs}:
        raise ValueError("Choose a lab from the signed-in account's labs in Database connection, or set UPBDB_LAB_ID.")
    return Client(server, token, lab_id=lab_id, author_id=account["id"], transport=auth.reduction_transport(server))
