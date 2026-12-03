"""Invented upbdb catalogue: pagination, offline cache, defaults and publication."""
import copy
import json
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

from IDTIMS_UPbRPy.common_pb import pin_records
from IDTIMS_UPbRPy.settings import CommonPb
from IDTIMS_UPbRPy.upbdb import APIError, Client, OfflineError, Response
from idtims_app import database, database_auth, pb_compositions
from common_pb_support import record
from test_database_reduction import connected, reduced


class CatalogServer:
    def __init__(self):
        self.records = [record(1), record(2, step=4, offset=.2), record(3, sample=200)]
        self.calls = []
        self.offline = False
        self.status = 200
        self.repeat = False
        self.partial_failure = False
        self.details = {}

    def __call__(self, method, url, headers, data):
        query, path = parse_qs(urlsplit(url).query), urlsplit(url).path
        self.calls.append((method, path, query))
        assert method == "GET" and data is None
        assert headers["Authorization"].startswith("Bearer ")
        if self.offline or self.partial_failure and query.get("after"):
            raise OfflineError("Invented offline condition")
        if self.status != 200:
            return Response(self.status, {"detail": "Invented error"})
        if path.startswith("/v1/tims/pb-compositions/"):
            return Response(200, copy.deepcopy(self.details[path.rsplit("/", 1)[1]]))
        assert path == "/v1/tims/pb-compositions"
        assert query["limit"] == ["100"]
        assert query["include_superseded"] == ["false"]
        start = int(query.get("after", ["0"])[0])
        cursor = str(start+1) if start+1 < len(self.records) else None
        if self.repeat:
            cursor = "1"
        return Response(200, copy.deepcopy(self.records[start:start+1]),
                        {"X-Next-Cursor": cursor} if cursor else {})


@pytest.fixture
def catalog_client():
    server = CatalogServer()
    client = Client("https://example.invalid", "invented-token", lab_id=str(UUID(int=400)),
                    author_id=str(UUID(int=401)), transport=server)
    return client, server


def test_paging_defaults_and_offline_cache(catalog_client, tmp_path):
    client, server = catalog_client
    result = pb_compositions.load_catalog(client=client, directory=tmp_path)
    assert len(result["records"]) == 3 and not result["offline"]
    assert len(server.calls) == 3
    assert all(c[2]["lab_id"] == [client.lab_id] for c in server.calls)
    assert pb_compositions.default_record(result["records"], "Invented-100", "apatite")["revision_id"] == record(2)["revision_id"]
    assert pb_compositions.default_record(result["records"], "unknown") is None
    server.offline = True
    offline = pb_compositions.load_catalog(client=client, directory=tmp_path)
    assert offline["offline"] and offline["records"] == result["records"]
    saved_text = next(tmp_path.glob("*.json")).read_text()
    assert "invented-token" not in saved_text
    # Another credential cannot see this account's cached list.
    client.token = "another-invented-token"
    with pytest.raises(OfflineError, match="no cached"):
        pb_compositions.load_catalog(client=client, directory=tmp_path)


def test_offline_identity_after_restart_uses_only_bound_cache(catalog_client, tmp_path, monkeypatch):
    client, server = catalog_client
    pb_compositions.load_catalog(client=client, directory=tmp_path)
    store = database_auth.MemoryTokenStore()
    store.set(client.base_url, client.token)
    auth = database_auth.Auth(store=store)
    monkeypatch.setattr(database_auth, "saved_connection", lambda: {
        database_auth.SETTINGS_LAST_SERVER: client.base_url,
        database_auth.SETTINGS_LAB: client.lab_id})
    def unreachable(**kwargs):
        raise OfflineError("Invented offline identity")
    monkeypatch.setattr(database_auth, "connection", unreachable)
    assert pb_compositions.load_catalog(auth=auth, directory=tmp_path)["offline"]
    store.delete(client.base_url)
    with pytest.raises(OfflineError, match="no cached"):
        pb_compositions.load_catalog(auth=auth, directory=tmp_path)


@pytest.mark.parametrize("status", [401, 403, 500])
def test_http_errors_do_not_use_cache(catalog_client, tmp_path, status):
    client, server = catalog_client
    pb_compositions.load_catalog(client=client, directory=tmp_path)
    server.status = status
    with pytest.raises(APIError):
        pb_compositions.load_catalog(client=client, directory=tmp_path)


def test_partial_page_failure_never_overwrites_complete_cache(catalog_client, tmp_path):
    client, server = catalog_client
    first = pb_compositions.load_catalog(client=client, directory=tmp_path)
    before = next(tmp_path.glob("*.json")).read_bytes()
    server.records[0] = record(4)
    server.partial_failure = True
    result = pb_compositions.load_catalog(client=client, directory=tmp_path)
    assert result["offline"] and result["records"] == first["records"]
    assert next(tmp_path.glob("*.json")).read_bytes() == before


def test_repeated_cursor_rejected(catalog_client):
    client, server = catalog_client
    server.repeat = True
    with pytest.raises(ValueError, match="repeated"):
        list(client.pb_compositions(sample="Invented-100"))


def test_new_revision_notice_is_cached_without_changing_pin(catalog_client, tmp_path):
    client, server = catalog_client
    old = record(9)
    pin = pin_records([old])
    server.details[old["revision_id"]] = dict(old, is_current=False, superseded_by=record(1)["revision_id"])
    result = pb_compositions.load_catalog(client=client, directory=tmp_path, pinned_ids=[old["revision_id"]])
    assert result["newer"] == [old["revision_id"]]
    server.offline = True
    cached = pb_compositions.load_catalog(client=client, directory=tmp_path)
    assert cached["newer"] == result["newer"]
    assert pin["records"][0]["revision_id"] == old["revision_id"]


def test_default_mineral_and_newest_no_step():
    records = [record(1, step=2), record(2, step=9, mineral="feldspar"), record(3, step=4)]
    assert pb_compositions.default_record(records, "Invented-100", "apatite")["revision_id"] == record(3)["revision_id"]
    for r in records:
        r["leach_step_ordinal"] = None
    assert pb_compositions.default_record(records, "Invented-100")["revision_id"] == record(3)["revision_id"]


def test_default_orders_real_steps_before_null_and_compares_timestamp_offsets():
    first, second = record(1), record(2)
    first["leach_step_ordinal"] = -2
    second["leach_step_ordinal"] = None
    assert pb_compositions.default_record([first, second], "Invented-100") == first
    first["leach_step_ordinal"] = None
    first["created_at"] = "2026-01-02T05:00:00+01:00"
    second["created_at"] = "2026-01-02T04:30:00+00:00"
    assert pb_compositions.default_record([first, second], "Invented-100") == second


def test_date_publication_pins_measured_values_and_hashes(connected):
    client, server = connected
    session = reduced(client)
    pin = pin_records([record(), record(2, offset=.1)], extra_rel_1s_pct=.2)
    session.settings.common_pb = CommonPb.from_pin(pin)
    session.settings_edited()
    session.reduce()
    drafts = database.previews(session, client)
    assert len(drafts) == 1
    settings = json.loads(drafts[0]["body"]["settings_canonical_json"])
    for key, value in pin.items():
        assert settings["common_pb"][key] == value
    assert settings["common_pb"]["model"] == "measured"
    assert all(call[0] != "POST" or call[1].endswith("/details") for call in server.calls)
