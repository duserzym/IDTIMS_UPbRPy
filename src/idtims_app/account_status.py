"""Account display state, with no Qt dependency and no credential persistence."""
from dataclasses import dataclass
from hashlib import sha256

from idtims_app import database_auth as auth_module


@dataclass(frozen=True)
class AccountStatus:
    state: str = "signed_out"
    name: str = ""
    server: str = ""


def name_key(server):
    return "database/display_names/" + sha256(server.encode()).hexdigest()


class BoundStore:
    """A late 401 must never remove a replacement sign-in's token."""
    def __init__(self, store, server, token):
        self.store, self.server, self.token = store, server, token

    def get(self, server):
        return self.store.get(server)

    def delete(self, server):
        if self.store.get(server) == self.token:
            self.store.delete(server)


def check_account(auth, server):
    """Run entirely in a worker, including every credential-store access."""
    token = auth.store.get(server)
    if not token:
        return AccountStatus(server=server), True
    bound = auth_module.Auth(store=BoundStore(auth.store, server, token), transport=auth.transport)
    try:
        account = bound.identity(server, token=token)
        result = AccountStatus("signed_in", account.get("display_name") or
                               account.get("username") or "Signed in", server)
    except (OSError, ValueError, RuntimeError):
        current = auth.store.get(server)
        if current is None:
            return AccountStatus("expired", server=server), True
        result = AccountStatus("offline", server=server)
    return result, auth.store.get(server) == token
