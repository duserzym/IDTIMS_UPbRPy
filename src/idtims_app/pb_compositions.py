"""Qt-free measured Pb catalogue, default selection and credential-scoped cache."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from IDTIMS_UPbRPy.common_pb import pin_records
from IDTIMS_UPbRPy.upbdb import APIError, OfflineError
from idtims_app import database_auth
from idtims_app.database import atomic_write


def cache_path(server, lab_id, token, directory=None):
    # Binding the filename to this credential prevents an account change from
    # exposing another account's cached catalogue. No credential is serialized.
    key = hashlib.sha256(json.dumps([server, lab_id, token]).encode()).hexdigest()
    root = Path(directory) if directory is not None else database_auth.config_path().parent / "pb-compositions"
    return root / (key + ".json")


def ordered_records(records, sample=None, mineral=None):
    """Same sample first; then same mineral and last leach step, newest as tie break."""
    def key(r):
        step = r.get("leach_step_ordinal")
        has_step = type(step) is int
        return (bool(sample) and sample not in (r.get("sample_id"), r.get("sample_name")),
                bool(mineral) and mineral != r.get("mineral"),
                not has_step, -step if has_step else 0)
    def created(r):
        try:
            value = datetime.fromisoformat(r.get("created_at", "").replace("Z", "+00:00"))
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        except (ValueError, TypeError, AttributeError):
            return datetime.min.replace(tzinfo=timezone.utc)
    # Stable newest-first order within equal sample/mineral/step groups.
    newest = sorted(records, key=created, reverse=True)
    return sorted(newest, key=key)


def default_record(records, sample=None, mineral=None):
    candidates = [r for r in records if sample and sample in (r.get("sample_id"), r.get("sample_name"))]
    if not candidates:
        return None  # never silently select another sample
    matching = [r for r in candidates if mineral and r.get("mineral") == mineral]
    return ordered_records(matching or candidates, sample, mineral)[0]


def _validated(records):
    if not isinstance(records, list):
        raise ValueError("Invalid measured Pb catalogue.")
    ids = set()
    for record in records:
        pin_records([record])
        if record["revision_id"] in ids:
            raise ValueError("Repeated measured Pb revision in catalogue.")
        ids.add(record["revision_id"])
    return records


def load_catalog(*, client=None, auth=None, directory=None, pinned_ids=()):
    """Fetch all pages atomically, or return the last complete list when offline.

    Authentication/authorization failures do not fall back to cached data.
    On restart an offline identity check can use only the cache bound to the
    saved server, lab and credential. A successful refresh never changes a pin.
    """
    auth = auth or database_auth.Auth()
    path = None
    if client is not None:
        path = cache_path(client.base_url, client.lab_id, client.token, directory)
    try:
        if client is None:
            saved = database_auth.saved_connection()
            server, lab = saved.get(database_auth.SETTINGS_LAST_SERVER), saved.get(database_auth.SETTINGS_LAB)
            token = auth.store.get(server) if server else None
            if server and lab and token:
                path = cache_path(server, lab, token, directory)
            client = database_auth.connection(auth=auth)
            path = cache_path(client.base_url, client.lab_id, client.token, directory)
        records = _validated(list(client.pb_compositions(lab_id=client.lab_id)))
        current_ids = {r["revision_id"] for r in records}
        newer = []
        for revision_id in pinned_ids:
            if revision_id in current_ids:
                continue
            try:
                record = client.pb_composition(revision_id)
            except APIError as exc:
                if exc.status == 404:
                    continue
                raise
            if record.get("superseded_by") or record.get("is_current") is False:
                newer.append(revision_id)
        result = dict(scope=client.scope, records=records, newer=newer)
        try:
            atomic_write(path, result)
        except OSError:
            return dict(result, offline=False, cache_warning="Could not save the offline catalogue.")
        return dict(result, offline=False, cache_warning="")
    except OfflineError:
        if path is None or not path.exists():
            raise OfflineError("Offline — no cached measured Pb list for this connection. Pinned values remain available.") from None
        result = json.loads(path.read_text(encoding="utf-8"))
        _validated(result["records"])
        return dict(result, offline=True, cache_warning="")
