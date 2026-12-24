"""Bundle diagnostic: discover a system backend without accessing any items."""
import importlib
from importlib.metadata import version
import json

from idtims_app.database_auth import KeyringTokenStore


def run():
    try:
        importlib.import_module("keyring")
        backend = KeyringTokenStore()._keyring()
        report = {"ok": True, "backend": f"{type(backend).__module__}.{type(backend).__name__}",
                  "keyring_version": version("keyring")}
    except Exception:
        # Backend errors may include local environment details; keep output public.
        report = {"ok": False, "error": "Keyring or a system keychain backend is unavailable."}
    print(json.dumps(report))
    return 0 if report["ok"] else 1
