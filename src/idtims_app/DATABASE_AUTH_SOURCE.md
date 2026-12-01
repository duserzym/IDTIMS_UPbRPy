# Studio authentication port

Source: duserzym/UPbRPy commit 9b590873b24db1bb80946f8399cd0ec54dd39c1b.
Read-only checkout inspected at ~/Github/UPbRPy.

Ported from UPbRPy/integration/upbdb.py: normalize_server, KeyringTokenStore,
exchange_code, whoami, connect_url, sign_out; GUI/database.py: SignInDialog,
complete_sign_in and database/last_server settings.

The full client imports pipeline/session-bundle/export code and Studio GUI
components, so it is not a self-contained vendorable auth package. This is a
faithful auth-only port, not a verbatim vendored copy. database_auth.py uses
stdlib urllib with the existing verified labupdate TLS context, instead of
Studio's requests adapter. ID-TIMS has its own service name and idtims callback;
errors are sanitized rather than retaining raw replies. State expires after ten
minutes; unsolicited/cross-server callbacks are refused. File keyring backends
are refused. Missing OS keychains fall back to process memory as in Studio,
with a visible warning; tokens never fall back to connection files.

Account identity comes from /v1/accounts/me, labs from paged /v1/labs. GUI and
headless share a nonsecret connection file; the GUI mirrors Studio's setting
key database/last_server in its existing QSettings. No Studio setting is modified.
