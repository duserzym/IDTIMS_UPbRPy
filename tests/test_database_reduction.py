"""Synthetic, in-process server enforcing immutable payload and pointer hashes."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

from IDTIMS_UPbRPy import export, spike_registry
from IDTIMS_UPbRPy.fractions import read_fractions, U_RATIOS, MEAN, ERROR
from IDTIMS_UPbRPy.upbdb import (APIError, Client, OfflineError, Response, canonical,
                                parse_canonical, revision_body, sha256, PREFIX, verify_spike_source,
                                same_date_content, DATE_CONTENT_FIELDS)
from IDTIMS_UPbRPy.settings import ReductionSettings
from idtims_app import database, project

ROOT = Path(__file__).resolve().parents[1]


def uid(n):
    return str(UUID(int=n))


class Server:
    def __init__(self):
        self.calls, self.dates, self.receipts = [], {}, {}
        self.current = {}
        self.offline = False
        self.pointer_offline = False
        self.response_lost = False
        self.stale = False
        self.ratios, self.spikes, self.solutions, self.overview = {}, {}, {}, []
        self.bulk_limit = 200
        self.bulk_oversized = set()
        self.bulk_defensive_limit = None
        self.bulk_missing = set()
        self.upload_data = b""
        self.upload_digest = None
        self.upload_size = None

    def refresh_dates(self, fraction_id):
        records = [d for d in self.dates.values() if d["fraction_id"] == fraction_id]
        for fraction in self.overview:
            if fraction["fraction_id"] != fraction_id:
                continue
            fraction["latest_date"] = copy.deepcopy(max(records, key=lambda r: r["id"])) if records else None
            fraction["current_date"] = copy.deepcopy(next((r for r in records
                if r["id"] == self.current.get(fraction_id)), None))
            fraction["date_revision_count"] = len(records)
            fraction["date_stale"] = bool((fraction["current_date"] or {}).get("is_stale"))

    @staticmethod
    def detail_bound(record):
        texts = ("canonical_row", "settings_canonical_json", "canonical_results", "canonical_payload")
        return (8192 + 8192 * len(record.get("evidence", [])) +
                6 * sum(len(record.get(k, "").encode("utf-8")) * (2 if k == "canonical_payload" else 1)
                        for k in texts))

    def __call__(self, method, url, headers, data):
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        self.calls.append((method, path, query, data))
        if self.offline:
            raise OfflineError("Offline; retained in outbox.")
        body = json.loads(data) if data and headers.get("Content-Type") == "application/json" else None
        if path == PREFIX + "/fractions":
            assert query["limit"] == ["500"]
            start = int(query.get("after", [0])[0])
            # Deliberately tiny pages: prove the cursor preserves the selector.
            selected = self.overview
            if "fraction_ids" in query:
                ids = query["fraction_ids"][0].split(",")
                selected = [f for f in selected if f["fraction_id"] in ids]
            result = selected[start:start+1]
            h = {"X-Next-Cursor": str(start+1)} if start+1 < len(selected) else {}
            return Response(200, copy.deepcopy(result), h)
        if path in {PREFIX + "/ratio-revisions/details", PREFIX + "/date-revisions/details"}:
            assert method == "POST" and set(body) == {"ids"} and 1 <= len(body["ids"]) <= 200
            ids = list(dict.fromkeys(body["ids"]))
            if self.bulk_defensive_limit is not None and len(ids) > self.bulk_defensive_limit:
                return Response(413, dict(code="too_large", detail="Final byte bound", max_response_bytes=16777216))
            records = self.ratios if "/ratio-" in path else {r["id"]: r for r in self.dates.values()}
            result = dict(items=[], missing_ids=[], remaining_ids=[], too_large_ids=[],
                          partial=False, max_response_bytes=16777216)
            budget = 16777216 - 65536
            for revision_id in ids:
                if revision_id not in records or revision_id in self.bulk_missing:
                    result["missing_ids"].append(revision_id)
                elif revision_id in self.bulk_oversized or self.detail_bound(records[revision_id]) > 16777216 - 65536:
                    result["too_large_ids"].append(revision_id)
                elif len(result["items"]) >= self.bulk_limit or self.detail_bound(records[revision_id]) > budget:
                    result["remaining_ids"].append(revision_id)
                else:
                    result["items"].append(copy.deepcopy(records[revision_id]))
                    budget -= self.detail_bound(records[revision_id])
            result["partial"] = any(result[k] for k in ("missing_ids", "remaining_ids", "too_large_ids"))
            assert len(canonical(result).encode("utf-8")) <= 16777216
            if not result["items"] and result["too_large_ids"]:
                result.pop("items")
                return Response(413, dict(result, code="too_large", detail="Individual revision too large"))
            return Response(200, result)
        if "/ratio-revisions/" in path:
            return Response(200, copy.deepcopy(self.ratios[path.split("/")[-1]]))
        if path == "/v1/tims/spikes":
            assert method == "GET" and query["limit"] == ["500"] and "active" not in query
            start = int(query.get("after", [0])[0])
            records = list(self.solutions.values())
            return Response(200, copy.deepcopy(records[start:start+1]),
                {"X-Next-Cursor": str(start+1)} if start+1 < len(records) else {})
        if "/spikes/versions/" in path:
            return Response(200, copy.deepcopy(self.spikes[path.split("/")[-1]]))
        if "/date-revisions/" in path:
            return Response(200, copy.deepcopy(next(d for d in self.dates.values() if d["id"] == path.split("/")[-1])))
        if path == PREFIX + "/date-revisions" and method == "GET":
            return Response(200, list(self.dates.values()))
        if path == PREFIX + "/date-revisions" and method == "POST":
            assert set(body) == {"lab_id", "fraction_id", "parent_id", "author_id", "engine_version",
                "warnings", "ratio_revision_id", "row_hash", "spike_version_id", "spike_hash",
                "constants_version", "constants_hash", "settings_canonical_json", "settings_hash",
                "diagnostic_substitutions", "canonical_results", "revision_hash"}
            hash_body = dict(body)
            digest = hash_body.pop("revision_hash")
            assert sha256(canonical(hash_body)) == digest
            settings = parse_canonical(body["settings_canonical_json"], body["settings_hash"])
            version = self.spikes[body["spike_version_id"]]
            solution = self.solutions[version["solution_id"]]
            assert settings["fraction_inputs"]["Spike Type"] == {"value": solution["spike_type"], "source": "database"}
            assert settings["database_spike_solution"] == {k: solution[k] for k in ("id", "registry_id", "spike_type")}
            values = parse_canonical(body["canonical_results"])
            assert all(k in values for k in database.REQUIRED_RESULTS)
            assert body["row_hash"] == self.ratios[body["ratio_revision_id"]]["row_hash"]
            assert body["spike_hash"] == self.spikes[body["spike_version_id"]]["content_sha256"]
            if digest in self.dates:
                return Response(200, copy.deepcopy(self.dates[digest]))
            result = {**body, "id": uid(1000+len(self.dates)), "is_stale": self.stale,
                      "canonical_payload": canonical(hash_body), "is_current": False,
                      "ever_approved": False, "created_by_id": uid(4), "created_by_name": "Synthetic operator"}
            self.dates[digest] = result
            self.refresh_dates(result["fraction_id"])
            return Response(201, copy.deepcopy(result))
        if path.endswith("/current"):
            if self.pointer_offline:
                raise OfflineError("Offline after draft create.")
            key = headers["Idempotency-Key"]
            if key in self.receipts:
                return Response(200, self.receipts[key])
            assert body["kind"] == "date"
            revision = next(d for d in self.dates.values() if d["id"] == body["revision_id"])
            assert body["revision_hash"] == revision["revision_hash"]
            fid = revision["fraction_id"]
            if self.stale:
                return Response(409, {"code": "stale_ratio", "detail": "stale"})
            if body["expected_current_id"] != self.current.get(fid) or body["expected_parent_id"] != revision["parent_id"]:
                return Response(409, {"code": "current_conflict", "detail": "changed pointer"})
            for record in self.dates.values():
                if record["fraction_id"] == fid:
                    record["is_current"] = record["id"] == revision["id"]
            revision["ever_approved"] = True
            self.current[fid] = revision["id"]
            self.refresh_dates(fid)
            result = dict(date_id=revision["id"], ratio_id=revision["ratio_revision_id"])
            self.receipts[key] = result
            if self.response_lost:
                self.response_lost = False
                raise OfflineError("Response lost after atomic pointer update.")
            return Response(200, result)
        if path == PREFIX + "/uploads":
            self.upload_digest, self.upload_size = body["sha256"], body["size_bytes"]
            return Response(201, dict(id=uid(800), blob_id=None, sha256=self.upload_digest,
                                     size_bytes=self.upload_size, received_bytes=0))
        if path == PREFIX + f"/uploads/{uid(800)}":
            return Response(200, dict(id=uid(800), blob_id=None, sha256=self.upload_digest,
                size_bytes=self.upload_size, received_bytes=len(self.upload_data), state="open"))
        if path.endswith("/bytes") and method == "PUT":
            offset = len(self.upload_data)
            if self.upload_size:
                assert headers["Content-Range"] == f"bytes {offset}-{offset+len(data)-1}/{self.upload_size}"
            else:
                assert "Content-Range" not in headers
            self.upload_data += data
            record = dict(id=uid(800), blob_id=None, received_bytes=len(self.upload_data),
                          sha256=self.upload_digest, size_bytes=self.upload_size)
            if len(self.upload_data) == self.upload_size:
                assert sha256(self.upload_data) == self.upload_digest
                record["blob_id"] = uid(801)
                return Response(201, record)
            return Response(308, record)
        raise AssertionError((method, path))


def refresh_source(version, **extra):
    original = dict(subfraction=version["subfraction"], version=version["version"],
                    **copy.deepcopy(version["composition"]), **extra)
    version["canonical_source"] = json.dumps(original, sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=True, allow_nan=False)
    version["canonical_source_status"] = "stored"
    version["content_sha256"] = sha256(version["canonical_source"])


@pytest.fixture
def connected(monkeypatch):
    registry = spike_registry.load_registry(public=False)
    monkeypatch.setattr(spike_registry, "find_public_registry", lambda: None)
    server = Server()
    source = read_fractions(ROOT / "tests/data/synthetic_database_link.fractions.csv")
    row = database.clean(source._row("z1"))
    row.update({"Fraction UID": uid(10), "Spike Version UID": uid(30),
                "Database Server": "https://example.invalid"})
    version = registry.by_key(row["Spike Solution"])
    groups = {}
    for group in ("concentrations", "ratios"):
        groups[group] = {k: {field: getattr(v, field) for field in
                            ("value", "unit", "uncertainty", "uncertainty_type") if getattr(v, field) is not None}
                         for k, v in getattr(version, group).items()}
    server.spikes[uid(30)] = dict(id=uid(30), registry_id=version.spike_id,
        subfraction=version.subfraction, version=version.version, composition=groups,
        status="current", solution_id=uid(31))
    server.solutions[uid(31)] = dict(id=uid(31), registry_id=version.spike_id,
        name=version.spike_id, aliases=[], spike_type="535", lab_id=uid(1))
    refresh_source(server.spikes[uid(30)])
    server.ratios[uid(20)] = dict(id=uid(20), lab_id=uid(1), fraction_id=uid(10),
        canonical_row=canonical(row), row_hash=sha256(canonical(row)), warnings=["Synthetic ratios"], is_current=True, ever_approved=True,
        created_by_id=uid(4), created_by_name="Synthetic analyst")
    server.overview = [dict(fraction_id=uid(10), sample_id=uid(2), batch_id=uid(3), name="z1",
        runs=[], runs_truncated=False, current_ratio=copy.deepcopy(server.ratios[uid(20)]),
        latest_ratio=copy.deepcopy(server.ratios[uid(20)]), current_date=None, latest_date=None,
        ratio_revision_count=1, date_revision_count=0, date_stale=False)]
    client = Client("https://example.invalid", "synthetic-token", lab_id=uid(1), author_id=uid(4), transport=server)
    return client, server


def reduced(client):
    session = database.load_current(client, sample_id=uid(2))
    session.settings = ReductionSettings.from_dict(json.loads((ROOT / "examples/synthetic_settings.json").read_text()))
    session.set_strict_covariance(False)
    session.confirm_all("unconfirmed_database_spike")
    session.confirm_all("missing_oxide")
    session.reduce()
    return session


def test_canonical_conformance_and_strict_reader():
    vector = '{"a":-0.0,"b":1.0,"c":1e-07,"d":1e+20,"é":0.12345678901234566}'
    assert canonical(json.loads(vector)) == vector
    assert sha256(vector) == "66e43389285297d123e21df4ba7b233e9a494a0842ee5856fca17c46abf51e08"
    for text in ('{"a":1,"a":2}', '{ "a":1}', '{"a":NaN}', '{"a":Infinity}', '{"a":"\\ud800"}', '[]'):
        with pytest.raises((ValueError, UnicodeError)):
            parse_canonical(text)
    for value in ({"a": float("inf")}, {1: "bad"}, {"a": "\udfff"}):
        with pytest.raises((ValueError, UnicodeError)):
            canonical(value)


@pytest.mark.parametrize("target", ["fraction", "sample", "batch"])
def test_deep_links(target):
    assert database.parse_link(f"idtims://{target}/{uid(2)}")
    for link in (f"idtims://{target}/{uid(2)}?server=evil", "idtims://evil/sample", "https://sample/"+uid(2), f"idtims://{target}/{uid(2)}/extra"):
        with pytest.raises(ValueError):
            database.parse_link(link)


def test_load_pages_hashes_and_visible_exclusions(connected):
    client, server = connected
    server.overview.append(dict(server.overview[0], fraction_id=uid(11), name="z2", current_ratio=None))
    session = database.load_current(client, batch_id=uid(3))
    assert session.table.fraction_ids == ["z1"]
    assert not session.table.database_spike_confirmed("z1")
    assert "No current" in session.database_reduction["skipped"][0]["reason"]
    calls = [q for m, p, q, d in server.calls if p.endswith("/fractions")]
    assert len(calls) == 2 and all(q["batch_id"] == [uid(3)] for q in calls)
    server.ratios[uid(20)]["row_hash"] = "b"*64
    with pytest.raises(ValueError, match="hash"):
        database.load_current(client, sample_id=uid(2))


def test_pb_only_and_wrong_calibration_are_not_reduced(connected):
    client, server = connected
    row = json.loads(server.ratios[uid(20)]["canonical_row"])
    for ratio in U_RATIOS:
        row[ratio+MEAN] = row[ratio+ERROR] = None
    server.ratios[uid(20)].update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    session = database.load_current(client, sample_id=uid(2))
    assert session.table is None
    assert "U ratio block" in session.database_reduction["skipped"][0]["reason"]


def test_database_calibration_is_document_scoped(connected):
    client, server = connected
    original = spike_registry.get_registry().by_key("ET535/unassigned/v3")
    before = original.ratios["206Pb/205Pb"].value
    server.spikes[uid(30)]["composition"]["ratios"]["206Pb/205Pb"]["value"] *= 2
    refresh_source(server.spikes[uid(30)])
    session = database.load_current(client, sample_id=uid(2))
    assert session.table.database_registry.by_key(original.key).ratios["206Pb/205Pb"].value == before*2
    assert spike_registry.get_registry().by_key(original.key).ratios["206Pb/205Pb"].value == before
    session = reduced(client)
    assert session.reduction.grains[0].Pb_R65t == before*2
    assert database.previews(session, client)


def test_preview_full_precision_project_replay_and_edited_input_refusal(connected):
    client, server = connected
    session = reduced(client)
    assert session.reduction.results[0].reduced
    drafts = database.previews(session, client)
    draft = drafts[0]
    values = parse_canonical(draft["body"]["canonical_results"])
    grain = session.reduction.grains[0]
    assert values["t68"] == grain.t68
    assert values["206Pb/238U date"] == export.bsu_table([grain]).iloc[0]["206Pb/238U date"]
    assert set(database.REQUIRED_RESULTS) <= values.keys()
    assert draft["body"]["diagnostic_substitutions"] == [
        {"message": s} for s in session.reduction.results[0].substitutions]
    restored = project.restore(project.document(session))
    assert database.previews(restored, client) == drafts
    session.set_value(0, "Spike Weight (g)", "0.0007")
    session.reduce()
    with pytest.raises(ValueError, match="edited"):
        database.previews(session, client)


def test_bsu_policy_diagnostic_disclosure_in_publication_preview(connected):
    from test_covariance_policy import synthetic_row
    from test_et2535 import BLANKS, PBC, TH
    from snapshot_support import F

    client, server = connected
    registered = spike_registry.load_registry(public=False).by_key('BSU-1/B/v1')
    version = server.spikes[uid(30)]
    version.update(registry_id=registered.spike_id, subfraction=registered.subfraction,
                   version=registered.version, composition={
                       group: {ratio: {field: getattr(value, field) for field in
                                      ('value', 'unit', 'uncertainty', 'uncertainty_type')
                                      if getattr(value, field) is not None}
                               for ratio, value in getattr(registered, group).items()}
                       for group in ('concentrations', 'ratios')})
    refresh_source(version)
    server.solutions[uid(31)].update(registry_id='BSU-1', name='BSU-1', aliases=['BSU1B'])
    record = server.ratios[uid(20)]
    row = json.loads(record['canonical_row'])
    row.update(synthetic_row())
    row.update({'Grain ID': 'z1', 'Fraction ID': 'z1', 'Spike Solution': 'BSU-1/B/v1'})
    record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    server.overview[0].update(current_ratio=copy.deepcopy(record), latest_ratio=copy.deepcopy(record))

    session = database.load_current(client, sample_id=uid(2))
    session.settings = ReductionSettings.from_dicts(F, BLANKS, PBC, TH, strict_covariance=False)
    session.set_strict_covariance(False)
    session.confirm_all('unconfirmed_database_spike')
    session.confirm_all('missing_oxide')
    session.reduce()
    result = session.reduction.results[0]
    assert result.reduced, result.reason
    assert result.grain.strict_covariance is session.reduction.strict is False
    assert result.grain.strict_measured_pb_covariance is True
    assert len(result.substitutions) == 1
    draft = database.previews(session, client)[0]
    body = draft['body']
    settings = parse_canonical(body['settings_canonical_json'])
    assert settings['strict_covariance'] is False
    assert all(note in body['warnings'] for note in result.grain.uncertainty_assumptions)
    assert any('Pb_R65t, Pb_R45t' in note and 'assumed zero' in note for note in body['warnings'])
    assert body['diagnostic_substitutions'] == [{'message': result.substitutions[0]}]
    saved = project.document(session)
    assert saved['covariance_mode'] == 'diagnostic'
    assert saved['settings']['strict_covariance'] is False
    restored = project.restore(saved)
    assert restored.reduction.grains[0].strict_covariance is False
    assert database.previews(restored, client) == [draft]


def test_publish_draft_idempotency_parent_diff_and_promote(connected, tmp_path):
    client, server = connected
    session = reduced(client)
    drafts = database.previews(session, client)
    outbox = database.Outbox(tmp_path)
    paths = outbox.enqueue(client, drafts)
    assert outbox.replay(client, paths)[0]["state"] == "done"
    assert server.current == {} and len(server.dates) == 1
    assert client.create_date(drafts[0]["body"])["id"] == next(iter(server.dates.values()))["id"]
    current_paths = outbox.enqueue(client, drafts, make_current=True)
    unchanged = outbox.replay(client, current_paths)[0]
    assert unchanged["state"] == "done" and unchanged["nothing_changed"]
    assert server.current == {}  # unchanged latest draft is a strict no-op
    parent = next(iter(server.dates.values()))
    # Review may explicitly approve an existing draft using the pointer API.
    client.set_current(uid(10), parent, expected_current_id=None, idempotency_key=uid(999))
    changed = reduced(client)
    changed.settings.th_correction.kind = None
    changed.settings_edited()
    changed.reduce()
    second = database.previews(changed, client)[0]
    assert second["body"]["parent_id"] == parent["id"]
    assert second["expected_current_id"] == parent["id"]
    assert second["changes"]["206Pb/238U date"]["parent"] is not None
    assert list(client.date_revisions(fraction_id=uid(10)))


@pytest.mark.parametrize("failure", ["offline", "pointer_offline", "response_lost", "stale", "conflict"])
def test_outbox_resume_and_conflicts(connected, tmp_path, failure):
    client, server = connected
    drafts = database.previews(reduced(client), client)
    outbox = database.Outbox(tmp_path)
    paths = outbox.enqueue(client, drafts, make_current=True)
    if failure == "conflict":
        server.current[uid(10)] = uid(900)
    else:
        setattr(server, failure, True)
    items = outbox.replay(client, paths)
    if failure in {"stale", "conflict"}:
        assert items[0]["state"] == "conflict"
        assert ("ratios have changed" if failure == "stale" else "Someone changed") in items[0]["error"]
        assert outbox.replay(client, paths)[0]["state"] == "conflict"
    else:
        assert items[0]["state"] in {"pending", "draft"}
        server.offline = server.pointer_offline = False
        assert outbox.replay(client, paths)[0]["state"] == "done"
        assert len(server.dates) == 1
    assert "synthetic-token" not in paths[0].read_text()


def test_headless_dry_run_acceptance_and_publication(connected, tmp_path):
    client, server = connected
    with pytest.raises(ValueError, match="accept-database-spike"):
        database.reduce_and_publish(client, sample_id=uid(2), dry_run=True)
    settings = ReductionSettings.from_dict(json.loads((ROOT / "examples/synthetic_settings.json").read_text()))
    settings.strict_covariance = False
    result = database.reduce_and_publish(client, batch_id=uid(3), dry_run=True,
        accept_database_spike=True, settings=settings, confirm_no_oxide=True)
    assert len(result["preview"]) == 1
    assert all(m == "GET" or (m == "POST" and p.endswith("/details")) for m,p,q,d in server.calls)
    result = database.reduce_and_publish(client, sample_id=uid(2), accept_database_spike=True,
        settings=settings, confirm_no_oxide=True, make_current=True, outbox=database.Outbox(tmp_path))
    assert result["publication"][0]["state"] == "done"


@pytest.mark.parametrize("data", [b"", b"abcdefghijk"])
def test_chunk_upload_308_and_zero(connected, data):
    client, server = connected
    result = client.upload(data, chunk_size=3)
    assert result["blob_id"] and server.upload_data == data


def test_upload_resume(connected):
    client, server = connected
    data = b"synthetic contents"
    server.upload_digest, server.upload_size = sha256(data), len(data)
    server.upload_data = data[:5]
    assert client.upload(data, upload_id=uid(800), chunk_size=4)["blob_id"]
    assert server.upload_data == data


def test_revision_hash_defaults_and_uuid_spelling():
    body = {"lab_id": uid(1).upper(), "parent_id": None}
    assert revision_body(body)["warnings"] == []
    assert revision_body(body)["diagnostic_substitutions"] == []
    assert revision_body(body) == revision_body(revision_body(body))


def test_fraction_selector_batches_large_lists():
    requests = []
    def transport(method, url, headers, data):
        query = parse_qs(urlsplit(url).query)
        requests.append(query)
        return Response(200, [])
    client = Client("https://example.invalid", "test", lab_id=uid(1), author_id=uid(4), transport=transport)
    assert list(client.fractions(fraction_ids=[uid(i) for i in range(1, 502)])) == []
    assert [len(q["fraction_ids"][0].split(",")) for q in requests] == [500, 1]
    with pytest.raises(ValueError, match="exactly one"):
        list(client.fractions(sample_id=uid(2), batch_id=uid(3)))


def test_changed_body_and_foreign_account_cannot_replay(connected, tmp_path):
    client, server = connected
    drafts = database.previews(reduced(client), client)
    body = copy.deepcopy(drafts[0]["body"])
    body["warnings"].append("changed after preview")
    with pytest.raises(ValueError, match="hash changed"):
        client.create_date(body)
    outbox = database.Outbox(tmp_path)
    paths = outbox.enqueue(client, drafts)
    foreign = Client(client.base_url, "another-token", lab_id=client.lab_id,
                     author_id=uid(999), transport=server)
    assert outbox.replay(foreign) == []
    with pytest.raises(ValueError, match="another server or account"):
        outbox.replay(foreign, paths)
    assert not server.dates


def test_saved_pin_cannot_disguise_edited_measurements(connected):
    client, server = connected
    session = reduced(client)
    session.set_value(0, "Spike Weight (g)", "0.002")
    # Save and reopen: the embedded row and every cached snapshot are editable,
    # but they cannot change the immutable canonical ratio text/hash.
    restored = project.restore(project.document(session))
    with pytest.raises(ValueError, match="edited"):
        database.previews(restored, client)


def test_scoped_registry_does_not_leak_to_other_threads(connected):
    client, server = connected
    original = spike_registry.get_registry()
    scoped = copy.deepcopy(original)
    scoped.spikes.pop("ET535")
    def ordinary():
        return spike_registry.get_registry().by_key("ET535/unassigned/v3").key
    with spike_registry.using_registry(scoped):
        assert "ET535" not in spike_registry.get_registry().spikes
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(ordinary).result() == "ET535/unassigned/v3"
    assert ordinary() == "ET535/unassigned/v3"


def test_diagnostic_records_and_null_results(connected):
    client, server = connected
    session = reduced(client)
    result = session.reduction.results[0]
    result.substitutions = ["Synthetic diagnostic approximation"]
    result.grain.t76 = float("nan")
    result.grain.t76_Th_corr = float("nan")
    draft = database.previews(session, client)[0]
    assert draft["body"]["diagnostic_substitutions"] == [{"message": result.substitutions[0]}]
    assert parse_canonical(draft["body"]["canonical_results"])["207Pb/206Pb date"] is None


def test_constants_are_pinned_at_calculation(connected, monkeypatch):
    from IDTIMS_UPbRPy import constants
    client, server = connected
    session = reduced(client)
    before = database.previews(session, client)[0]["body"]["constants_hash"]
    monkeypatch.setattr(constants, "lambda_238", 123.0)
    after = database.previews(session, client)[0]["body"]["constants_hash"]
    assert before == after


def test_headless_cli_dry_run_and_acceptance(connected, monkeypatch, capsys, tmp_path):
    from idtims_app import database_cli
    client, server = connected
    monkeypatch.setattr(database_cli, "connection", lambda: client)
    args = ["--sample", uid(2), "--dry-run", "--outbox", str(tmp_path),
            "--settings", str(ROOT / "examples/synthetic_settings.json"), "--confirm-no-oxide"]
    assert database_cli.main(args) == 1
    assert "accept-database-spike" in capsys.readouterr().err
    assert database_cli.main([*args, "--accept-database-spike"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["dry_run"] and result["preview"]
    assert not list(tmp_path.iterdir())
    assert all(m == "GET" or (m == "POST" and p.endswith("/details")) for m,p,q,d in server.calls)


def test_upload_retains_session_id_before_first_chunk(connected):
    client, server = connected
    sessions = []
    client.upload(b"synthetic", chunk_size=3, session_created=lambda s: sessions.append(s))
    assert sessions[0]["id"] == uid(800) and sessions[0]["received_bytes"] == 0


def test_bulk_chunks_deduplicates_and_preserves_order(connected):
    client, server = connected
    original = server.ratios[uid(20)]
    ids = [uid(i) for i in range(2000, 2401)]
    server.ratios = {i: dict(original, id=i) for i in ids}
    assert list(client.ratio_details([*ids, ids[0]])) == ids
    calls = [json.loads(d)["ids"] for m, p, q, d in server.calls if p.endswith("/details")]
    assert list(map(len, calls)) == [200, 200, 1]
    assert all(m == "POST" for m, p, q, d in server.calls)


@pytest.mark.parametrize("defensive_limit", [None, 2, 0])
def test_bulk_partial_missing_and_oversized_recovery(connected, defensive_limit):
    client, server = connected
    ids = [uid(i) for i in range(2000, 2006)]
    original = server.ratios[uid(20)]
    server.ratios = {i: dict(original, id=i) for i in ids}
    server.bulk_limit = 2
    server.bulk_oversized = {ids[2]}
    server.bulk_missing = {ids[1]}
    server.bulk_defensive_limit = defensive_limit
    # Singleton defensive failures intentionally exercise the individual GET fallback.
    expected = ids if defensive_limit == 0 else [i for i in ids if i != ids[1]]
    assert list(client.ratio_details(ids)) == expected
    reads = [p.rsplit("/", 1)[-1] for m, p, q, d in server.calls if m == "GET"]
    assert reads == (ids if defensive_limit == 0 else [ids[2]])
    requested = [i for m, p, q, d in server.calls if m == "POST"
                 for i in json.loads(d)["ids"]]
    if defensive_limit is None:
        assert requested.count(ids[0]) == 1  # successful items are never fetched again
        assert requested.count(ids[1]) == 1  # missing IDs are never retried


def test_bulk_oversized_only_and_missing_only(connected):
    client, server = connected
    server.bulk_oversized = {uid(20)}
    assert client.ratio_details([uid(20)])[uid(20)]["row_hash"]
    server.bulk_oversized.clear()
    assert client.ratio_details([uid(999)]) == {}
    assert client.ratio_details([]) == {}


@pytest.mark.parametrize("fault", ["no_progress", "duplicate", "foreign", "wrong_order", "wrong_partial", "wrong_bound"])
def test_bulk_rejects_invalid_or_nonprogressing_responses(connected, fault):
    client, server = connected
    server.ratios[uid(21)] = dict(server.ratios[uid(20)], id=uid(21))
    def corrupt(method, url, headers, data):
        response = server(method, url, headers, data)
        body = response.body
        if fault == "no_progress":
            body.update(items=[], remaining_ids=[uid(20), uid(21)], partial=True)
        elif fault == "duplicate":
            body["missing_ids"] = [uid(20)]
        elif fault == "foreign":
            body["items"][0]["id"] = uid(999)
        elif fault == "wrong_order":
            body["items"].reverse()
        elif fault == "wrong_partial":
            body["partial"] = True
        else:
            body["max_response_bytes"] = 999999999
        return response
    client.transport = corrupt
    with pytest.raises(ValueError, match="bulk"):
        client.ratio_details([uid(20), uid(21)])
    assert len(server.calls) == 1


@pytest.mark.parametrize("missing", ["ratio", "parent"])
def test_missing_current_bulk_details_are_visible_exclusions(connected, missing):
    client, server = connected
    if missing == "ratio":
        server.bulk_missing = {uid(20)}
    else:
        server.overview[0]["current_date"] = {"id": uid(900), "is_current": True, "ever_approved": True}
    session = database.load_current(client, sample_id=uid(2))
    assert session.table is None
    assert "missing or unavailable" in session.database_reduction["skipped"][0]["reason"]


def test_parent_reads_use_date_bulk_and_metadata_is_not_hashed(connected):
    client, server = connected
    parent = client.create_date(database.previews(reduced(client), client)[0]["body"])
    server.overview[0].update(current_date=parent, latest_date=parent, date_revision_count=1)
    server.calls.clear()
    session = reduced(client)
    before = database.previews(session, client)[0]["body"]["revision_hash"]
    session.database_reduction["pins"]["z1"]["revision_state"]["latest_date"]["created_by_name"] = "Changed display name"
    assert database.previews(session, client)[0]["body"]["revision_hash"] == before
    assert any(p.endswith("/date-revisions/details") for m, p, q, d in server.calls)
    assert not any(m == "GET" and "-revisions/" in p for m, p, q, d in server.calls)


@pytest.mark.parametrize("status", ["stored", "reconstructed"])
def test_exact_spike_source_bytes_unknown_keys_and_unicode(connected, status):
    client, server = connected
    version = server.spikes[uid(30)]
    refresh_source(version, source="é 🧪", locator="", unknown={"status": "retain", "notes": "retain"})
    version["canonical_source_status"] = status
    assert "\\u00e9" in version["canonical_source"] and "\\ud83e" in version["canonical_source"]
    assert verify_spike_source(client.spike_version(uid(30)))
    assert sha256(canonical(json.loads(version["canonical_source"]))) != version["content_sha256"]
    draft = database.previews(reduced(client), client)[0]
    assert draft["body"]["spike_hash"] == sha256(version["canonical_source"])


@pytest.mark.parametrize("fault", ["hash", "composition", "identity", "unavailable", "missing"])
def test_spike_verification_blocks_preview_and_saved_outbox(connected, tmp_path, fault):
    client, server = connected
    session = reduced(client)
    drafts = database.previews(session, client)
    spike = session.database_reduction["pins"]["z1"]["spike"]
    def damage(value):
        if fault == "hash":
            value["canonical_source"] += " "
        elif fault == "composition":
            value["composition"]["ratios"]["206Pb/205Pb"]["value"] *= 2
        elif fault == "identity":
            value["version"] = "wrong-version"
        elif fault == "unavailable":
            value.update(canonical_source=None, canonical_source_status="unavailable")
        else:
            value.pop("canonical_source")
    damage(spike)
    with pytest.raises(ValueError, match="spike"):
        database.previews(session, client)
    outbox = database.Outbox(tmp_path)
    paths = outbox.enqueue(client, drafts, make_current=True)
    queued = json.loads(paths[0].read_text())
    damage(queued["draft"]["spike_verification"])
    paths[0].write_text(canonical(queued))
    writes_before = len(server.dates)
    result = outbox.replay(client, paths)[0]
    assert result["state"] == "rejected" and "spike" in result["error"]
    assert len(server.dates) == writes_before and not server.current


def test_unavailable_source_can_load_but_cannot_publish(connected):
    client, server = connected
    server.spikes[uid(30)].update(canonical_source=None, canonical_source_status="unavailable")
    session = reduced(client)
    with pytest.raises(ValueError, match="re-import the original registry"):
        database.previews(session, client)


def test_legacy_outbox_without_source_requires_reloading(connected, tmp_path):
    client, server = connected
    draft = database.previews(reduced(client), client)[0]
    draft.pop("spike_verification")
    outbox = database.Outbox(tmp_path)
    result = outbox.replay(client, outbox.enqueue(client, [draft]))[0]
    assert result["state"] == "rejected" and "Reload" in result["error"]
    assert not server.dates


def test_bulk_byte_budget_defers_large_item_but_keeps_later_small_one(connected):
    client, server = connected
    base = server.ratios[uid(20)]
    row = json.loads(base["canonical_row"])
    ids = [uid(i) for i in range(2000, 2004)]
    for revision_id, padding in zip(ids, (1400000, 1400000, 0, 2800000)):
        text = canonical(dict(row, padding="x" * padding))
        server.ratios[revision_id] = dict(base, id=revision_id, canonical_row=text, row_hash=sha256(text))
    assert list(client.ratio_details(ids)) == ids
    batches = [json.loads(d)["ids"] for m, p, q, d in server.calls if m == "POST"]
    assert batches == [ids, [ids[1]]]
    assert [p.rsplit("/", 1)[-1] for m, p, q, d in server.calls if m == "GET"] == [ids[3]]


def test_spike_download_refuses_mismatched_source_hash(connected):
    client, server = connected
    server.spikes[uid(30)]["content_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="spike source hash does not match"):
        database.load_current(client, sample_id=uid(2))
    assert not server.dates


def test_saved_project_retains_source_and_rechecks_it(connected):
    client, server = connected
    session = project.restore(project.document(reduced(client)))
    assert database.previews(session, client)[0]["spike_verification"]["canonical_source"]
    session.database_reduction["pins"]["z1"]["spike"]["canonical_source"] += " "
    with pytest.raises(ValueError, match="spike source hash does not match"):
        database.previews(session, client)


@pytest.fixture
def filament_connected(connected):
    """Clarification-10 database writer shape; no manufactured setup columns."""
    client, server = connected
    original = server.ratios[uid(20)]
    row = json.loads(original["canonical_row"])
    row.pop("Sample Weight (mg)")
    row.pop("Spike Type")
    row.update({"Spike": "ET535", "Spike Solution": "ET535/unassigned/sheet-sa18-1",
                "Spike Weight (g)": "0.01"})
    version = server.spikes[uid(30)]
    version["version"] = "sheet-sa18-1"
    refresh_source(version)
    server.ratios, server.overview = {}, []
    for offset, name in enumerate(("z1", "z2", "z3", "Pb-only")):
        current = dict(row, **{"Fraction ID": name, "Fraction UID": uid(10+offset)})
        if name == "Pb-only":
            for ratio in U_RATIOS:
                current.pop(ratio + MEAN)
                current.pop(ratio + ERROR)
        text = canonical(current)
        record = dict(original, id=uid(20+offset), fraction_id=uid(10+offset),
                      canonical_row=text, row_hash=sha256(text))
        server.ratios[record["id"]] = record
        server.overview.append(dict(fraction_id=record["fraction_id"], name=name,
            sample_id=uid(2), batch_id=uid(3), runs=[], runs_truncated=False,
            current_ratio=copy.deepcopy(record), latest_ratio=copy.deepcopy(record),
            current_date=None, latest_date=None, ratio_revision_count=1,
            date_revision_count=0, date_stale=False))
    return client, server


def handoff_settings():
    settings = ReductionSettings.from_dict(json.loads((ROOT / "examples/synthetic_settings.json").read_text()))
    settings.strict_covariance = False
    return settings


def test_real_filament_row_handoff_fields_and_full_publication(filament_connected, tmp_path):
    client, server = filament_connected
    for record in server.ratios.values():
        row = json.loads(record["canonical_row"])
        assert "Spike Type" not in row and "Sample Weight (mg)" not in row
        assert row["Spike Weight (g)"] == "0.01" and row["Spike"] == "ET535"
        assert row["Spike Solution"] == "ET535/unassigned/sheet-sa18-1"
        assert all(k in row for k in ("Spike Version UID", "Capsule Set", "Chemistry Batch UID", "Chemistry Steps"))
    inputs = {"defaults": {"Sample Weight (mg)": 0.01},
              "z2": {"Sample Weight (mg)": 0.02}, uid(12): {"Sample Weight (mg)": 0.03}}
    result = database.reduce_and_publish(client, batch_id=uid(3),
        settings=handoff_settings(), accept_database_spike=True, confirm_no_oxide=True,
        fraction_inputs=inputs, make_current=True, outbox=database.Outbox(tmp_path))
    assert not result["missing_inputs"] and not result["not_reduced"]
    assert len(result["publication"]) == len(server.dates) == len(server.current) == 3
    assert all(v["state"] == "done" for v in result["publication"])
    assert result["skipped"] == [{"name": "Pb-only", "fraction_id": uid(13),
                                  "reason": "No complete U ratio block; this fraction cannot be dated."}]
    for draft, weight in zip(result["preview"], (0.01, 0.02, 0.03)):
        settings = parse_canonical(draft["body"]["settings_canonical_json"], draft["body"]["settings_hash"])
        fields = settings["fraction_inputs"]
        assert draft["fraction_inputs"] == fields
        assert fields["Sample Weight (mg)"] == {"value": weight, "source": "user"}
        assert fields["Spike Type"] == {"value": "535", "source": "database"}
        assert fields["Spike Weight (g)"] == {"value": 0.01, "source": "row"}
        assert fields["Collector"] == {"value": "D", "source": "row"}
        assert fields["206Pb/205Pb Mean"]["source"] == "row"
        assert fields["Spike Solution"]["value"] == "ET535/unassigned/sheet-sa18-1"
        assert parse_canonical(draft["body"]["canonical_results"])["206Pb/238U date"] is not None
    assert len([p for m, p, q, d in server.calls if p == "/v1/tims/spikes"]) == 1
    assert len([p for m, p, q, d in server.calls if "/spikes/versions/" in p]) == 1


def test_missing_inputs_are_reported_for_every_fraction_before_any_publish(filament_connected, tmp_path):
    client, server = filament_connected
    # Collector has no chemical-context substitute; it must come from the row or user.
    for record in server.ratios.values():
        row = json.loads(record["canonical_row"])
        row.pop("Collector")
        record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    result = database.reduce_and_publish(client, sample_id=uid(2),
        settings=handoff_settings(), accept_database_spike=True, confirm_no_oxide=True,
        fraction_inputs={"z1": {"Sample Weight (mg)": 0.01, "Collector": "D"}},
        outbox=database.Outbox(tmp_path))
    assert {(p["name"], p["field"]) for p in result["missing_inputs"]} == {
        (name, field) for name in ("z2", "z3") for field in ("Sample Weight (mg)", "Collector")}
    assert not result["preview"] and not result["publication"]
    assert not server.dates and not list(tmp_path.rglob("*.json"))
    assert all(m == "GET" or p.endswith("/details") for m, p, q, d in server.calls)


def test_gui_user_inputs_survive_project_and_preview_blocks_other_missing_fractions(filament_connected):
    client, server = filament_connected
    session = database.load_current(client, sample_id=uid(2))
    session.settings = handoff_settings()
    session.set_strict_covariance(False)
    session.confirm_all("unconfirmed_database_spike")
    session.confirm_all("missing_oxide")
    assert session.set_value(0, "Sample Weight (mg)", "0.012345678901234567") is None
    session.reduce()
    with pytest.raises(ValueError, match="z2: Sample Weight.*(?s:.*)z3: Sample Weight"):
        database.previews(session, client)
    for index in (1, 2):
        assert session.set_value(index, "Sample Weight (mg)", "0.01") is None
    session.reduce()
    before = database.previews(session, client)
    restored = project.restore(project.document(session))
    assert database.previews(restored, client) == before
    assert before[0]["fraction_inputs"]["Sample Weight (mg)"] == {
        "value": float("0.012345678901234567"), "source": "user"}
    # Editing a supplementary field is legal, changes the settings/revision hash.
    restored.set_value(0, "Sample Weight (mg)", "0.02")
    restored.reduce()
    after = database.previews(restored, client)
    assert before[0]["body"]["settings_hash"] != after[0]["body"]["settings_hash"]
    assert before[0]["body"]["revision_hash"] != after[0]["body"]["revision_hash"]
    # Changing measured ratios is still forbidden even alongside valid user inputs.
    restored.set_value(0, "206Pb/205Pb Mean", "20")
    restored.reduce()
    with pytest.raises(ValueError, match="edited"):
        database.previews(restored, client)


@pytest.mark.parametrize("row_value", ["2535", "invalid", 2535])
def test_disagreeing_row_spike_type_is_a_plain_error(filament_connected, row_value):
    client, server = filament_connected
    record = server.ratios[uid(20)]
    row = json.loads(record["canonical_row"])
    row["Spike Type"] = row_value
    record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    with pytest.raises(ValueError, match="row's Spike Type.*disagrees.*database spike solution"):
        database.load_current(client, sample_id=uid(2))


def test_database_solution_type_overrides_installed_registry_only_in_document(filament_connected, monkeypatch):
    client, server = filament_connected
    installed = spike_registry.get_registry()
    isolated = copy.deepcopy(installed)
    isolated.spikes["ET535"].spike_type = "2535"
    monkeypatch.setattr(spike_registry, "get_registry", lambda: isolated)
    session = database.load_current(client, batch_id=uid(3))
    assert session.table.database_registry.spikes["ET535"].spike_type == "535"
    assert isolated.spikes["ET535"].spike_type == "2535"
    assert all(session.table._row(n)["Spike Type"] == "535" for n in session.table.fraction_ids)


def test_supplementary_inputs_precedence_and_pinned_field_protection(filament_connected):
    client, server = filament_connected
    session = database.load_current(client, sample_id=uid(2))
    database.apply_fraction_inputs(session, {"defaults": {"Sample Weight (mg)": 0.01, "Collector": "F"},
        "z1": {"Sample Weight (mg)": 0.02}, uid(10): {"Sample Weight (mg)": 0.03}})
    assert session.table._row("z1")["Sample Weight (mg)"] == 0.03
    assert session.table._row("z2")["Sample Weight (mg)"] == 0.01
    assert session.table._row("z1")["Collector"] == "D"  # defaults only fill gaps
    for inputs, message in (({"wrong-name": {}}, "unknown fraction"),
                            ({"defaults": {"Spike Type": "2535"}}, "only"),
                            ({"defaults": {"Spike Weight (g)": 99}}, "only"),
                            ({"z1": {"Collector": "F"}}, "already pinned"),
                            ({"defaults": {"Sample Weight (mg)": True}}, "number, text or null")):
        with pytest.raises(ValueError, match=message):
            database.apply_fraction_inputs(session, inputs)


@pytest.mark.parametrize("bad", [0, -0.01, float("inf")])
def test_invalid_fraction_weights_block_all_publication(filament_connected, tmp_path, bad):
    client, server = filament_connected
    inputs = {"defaults": {"Sample Weight (mg)": 0.01}, "z2": {"Sample Weight (mg)": bad}}
    if math.isfinite(bad):
        result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
            accept_database_spike=True, confirm_no_oxide=True, fraction_inputs=inputs,
            outbox=database.Outbox(tmp_path))
        assert [(p["name"], p["field"]) for p in result["missing_inputs"]] == [("z2", "Sample Weight (mg)")]
    else:
        with pytest.raises(ValueError, match="finite number"):
            database.reduce_and_publish(client, sample_id=uid(2), accept_database_spike=True,
                fraction_inputs=inputs, outbox=database.Outbox(tmp_path))
    assert not server.dates


@pytest.mark.parametrize("inline", [True, False])
def test_cli_fraction_inputs_json_and_missing_fields(filament_connected, monkeypatch, capsys, tmp_path, inline):
    from idtims_app import database_cli
    client, server = filament_connected
    monkeypatch.setattr(database_cli, "connection", lambda: client)
    args = ["--batch", uid(3), "--accept-database-spike", "--confirm-no-oxide",
            "--settings", str(ROOT / "examples/synthetic_settings.json"), "--outbox", str(tmp_path / "outbox")]
    assert database_cli.main(args) == 1
    assert len(json.loads(capsys.readouterr().out)["missing_inputs"]) == 3
    inputs = '{"defaults":{"Sample Weight (mg)":0.01}}'
    path = tmp_path / "inputs.json"
    path.write_text(inputs)
    assert database_cli.main([*args, "--fraction-inputs", inputs if inline else str(path)]) == 1  # Pb-only skip
    result = json.loads(capsys.readouterr().out)
    assert len(result["publication"]) == 3 and not result["missing_inputs"]


def test_supplementary_inputs_pin_calculated_snapshot(filament_connected):
    client, server = filament_connected
    session = database.load_current(client, sample_id=uid(2))
    database.apply_fraction_inputs(session, {"defaults": {"Sample Weight (mg)": 0.01}})
    session.settings = handoff_settings()
    session.set_strict_covariance(False)
    session.confirm_all("unconfirmed_database_spike")
    session.confirm_all("missing_oxide")
    session.reduce()
    session.table.frame.loc[0, "Sample Weight (mg)"] = 0.02  # bypass edit signals deliberately
    with pytest.raises(ValueError, match="changed after calculation"):
        database.previews(session, client)


def test_paged_spike_solutions_resolve_inactive_pinned_version(connected):
    client, server = connected
    chosen = server.solutions[uid(31)]
    chosen["active"] = False
    server.solutions = {uid(32): dict(chosen, id=uid(32), registry_id="Other"), uid(31): chosen}
    session = database.load_current(client, sample_id=uid(2))
    assert session.table._row("z1")["Spike Type"] == "535"
    calls = [q for m, p, q, d in server.calls if p == "/v1/tims/spikes"]
    assert len(calls) == 2 and calls[1]["after"] == ["1"]


@pytest.mark.parametrize("missing_solution", [True, False])
def test_unavailable_or_wrong_lab_database_solution_is_not_substituted(connected, missing_solution):
    client, server = connected
    if missing_solution:
        server.solutions.clear()
    else:
        server.solutions[uid(31)]["lab_id"] = uid(999)
    with pytest.raises(ValueError, match="solution.*(unavailable|another lab)"):
        database.load_current(client, sample_id=uid(2))


@pytest.mark.parametrize("has_202", [True, False])
def test_2535_database_type_requires_202_but_not_collector(filament_connected, tmp_path, has_202):
    client, server = filament_connected
    server.solutions[uid(31)]["spike_type"] = "2535"
    version = server.spikes[uid(30)]
    version["composition"]["ratios"]["202Pb/205Pb"] = dict(
        value=1.0, unit="ratio", uncertainty=0.01, uncertainty_type="1sd_rel_pct")
    refresh_source(version)
    for record in server.ratios.values():
        row = json.loads(record["canonical_row"])
        row.pop("Collector")
        if has_202:
            row["202Pb/205Pb Mean"] = 1.0
            row["202Pb/205Pb % Standard Error"] = 0.01
        record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, confirm_no_oxide=True, dry_run=True,
        fraction_inputs={"defaults": {"Sample Weight (mg)": 0.01}})
    if has_202:
        assert not result["missing_inputs"] and not result["not_reduced"]
        assert len(result["preview"]) == 3
        assert all(d["fraction_inputs"]["Spike Type"]["value"] == "2535" for d in result["preview"])
    else:
        assert {p["field"] for p in result["missing_inputs"]} == {
            "202Pb/205Pb Mean", "202Pb/205Pb % Standard Error"}
        assert not result["preview"]
    assert not server.dates


def test_missing_spike_name_is_resolved_from_database_solution(filament_connected):
    client, server = filament_connected
    record = server.ratios[uid(20)]
    row = json.loads(record["canonical_row"])
    row.pop("Spike")
    record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, confirm_no_oxide=True, dry_run=True,
        fraction_inputs={"defaults": {"Sample Weight (mg)": 0.01}})
    assert result["preview"][0]["fraction_inputs"]["Spike"] == {"value": "ET535", "source": "database"}


def test_missing_spike_weight_is_not_replaced_by_sample_weight(filament_connected, tmp_path):
    client, server = filament_connected
    record = server.ratios[uid(20)]
    row = json.loads(record["canonical_row"])
    row.pop("Spike Weight (g)")
    record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, confirm_no_oxide=True, outbox=database.Outbox(tmp_path),
        fraction_inputs={"defaults": {"Sample Weight (mg)": 0.01}})
    assert [(p["name"], p["field"]) for p in result["missing_inputs"]] == [("z1", "Spike Weight (g)")]
    assert not server.dates


def test_missing_oxide_requires_explicit_confirmation_or_user_value_and_formula(filament_connected):
    client, server = filament_connected
    inputs = {"defaults": {"Sample Weight (mg)": 0.01}}
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, dry_run=True, fraction_inputs=inputs)
    assert {p["field"] for p in result["missing_inputs"]} == {"U Oxide 18O/16O"}
    inputs["defaults"]["U Oxide 18O/16O"] = 0.00205
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, dry_run=True, fraction_inputs=inputs)
    assert {p["field"] for p in result["missing_inputs"]} == {"U Oxide Formula"}
    inputs["defaults"]["U Oxide Formula"] = "isobar_233_18O"
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, dry_run=True, fraction_inputs=inputs)
    assert len(result["preview"]) == 3 and not result["missing_inputs"]
    assert result["preview"][0]["fraction_inputs"]["U Oxide 18O/16O"] == {"value": 0.00205, "source": "user"}


def test_older_queue_without_fraction_input_pins_requires_new_preview(connected, tmp_path):
    client, server = connected
    draft = database.previews(reduced(client), client)[0]
    old_settings = parse_canonical(draft["body"]["settings_canonical_json"])
    old_settings.pop("fraction_inputs")
    old_settings.pop("database_spike_solution")
    text = canonical(old_settings)
    draft["body"].update(settings_canonical_json=text, settings_hash=sha256(text))
    draft["body"] = revision_body(draft["body"])
    draft.pop("fraction_inputs")
    outbox = database.Outbox(tmp_path)
    result = outbox.replay(client, outbox.enqueue(client, [draft], make_current=True))[0]
    assert result["state"] == "rejected" and "preview again" in result["error"]
    assert not server.dates and not server.current


@pytest.mark.parametrize("make_current", [False, True])
@pytest.mark.parametrize("fresh_outbox", [False, True])
def test_repeat_headless_publication_is_nothing_changed(filament_connected, tmp_path, make_current, fresh_outbox):
    client, server = filament_connected
    kwargs = dict(sample_id=uid(2), settings=handoff_settings(), accept_database_spike=True,
                  confirm_no_oxide=True, fraction_inputs={"defaults": {"Sample Weight (mg)": 0.01}},
                  make_current=make_current)
    first = database.reduce_and_publish(client, outbox=database.Outbox(tmp_path / "first"), **kwargs)
    ids = [p["revision"]["id"] for p in first["publication"]]
    pointers = dict(server.current)
    server.calls.clear()
    second = database.reduce_and_publish(client, outbox=database.Outbox(
        tmp_path / ("second" if fresh_outbox else "first")), **kwargs)
    assert len(server.dates) == 3 and server.current == pointers
    assert [p["revision"]["id"] for p in second["publication"]] == ids
    assert all(p["nothing_changed"] and p["message"] == "nothing changed" for p in second["publication"])
    assert all(d["message"] == "nothing changed" for d in second["preview"])
    assert len(second["skipped"]) == 1 and second["skipped"][0]["name"] == "Pb-only"
    assert all(m == "GET" or p.endswith("/details") for m, p, q, d in server.calls)
    assert not any(m == "GET" and "/date-revisions/" in p for m, p, q, d in server.calls)
    if make_current:
        assert all(d["body"]["revision_hash"] != d["unchanged_revision"]["revision_hash"] for d in second["preview"])


def test_date_comparison_ignores_ancestry_attribution_and_live_metadata(connected):
    client, server = connected
    original = database.previews(reduced(client), client)[0]["body"]
    existing = client.create_date(original)
    client.set_current(uid(10), existing, expected_current_id=None, idempotency_key=uid(700))
    changed_metadata = revision_body(dict(original, parent_id=existing["id"], author_id=uid(999),
        constants_version="A new label for identical constants", warnings=["Display warning changed"]))
    assert original["revision_hash"] != changed_metadata["revision_hash"]
    assert same_date_content(changed_metadata, dict(existing, is_stale=True, created_by_name="New display name"))
    matches = client.unchanged_dates([changed_metadata])
    assert matches[changed_metadata["revision_hash"]]["id"] == existing["id"]
    assert not same_date_content(original, {k: v for k, v in existing.items() if k != "row_hash"})
    assert not same_date_content(original, dict(existing, fraction_id=uid(999)))
    assert not same_date_content(original, dict(existing, lab_id=uid(999)))


@pytest.mark.parametrize("field", DATE_CONTENT_FIELDS)
def test_each_scientific_field_difference_creates_a_real_revision(connected, tmp_path, field):
    client, server = connected
    proposal = database.previews(reduced(client), client)[0]
    existing = client.create_date(proposal["body"])
    client.set_current(uid(10), existing, expected_current_id=None, idempotency_key=uid(700))
    # A synthetic historical revision differing in exactly this scientific field.
    old = {k: existing[k] for k in proposal["body"]}
    if field.endswith("_id"):
        old[field] = uid(900)
    elif field == "settings_hash":
        settings = parse_canonical(old["settings_canonical_json"])
        settings["historical_setting"] = True
        old["settings_canonical_json"] = canonical(settings)
        old[field] = sha256(old["settings_canonical_json"])
    elif field.endswith("_hash"):
        old[field] = "f" * 64
    elif field == "engine_version":
        old[field] = "Previous engine"
    elif field == "diagnostic_substitutions":
        old[field] = [{"message": "Different diagnostic substitution"}]
    else:
        values = parse_canonical(old[field])
        values["206Pb/238U date"] += 1
        old[field] = canonical(values)
    old = revision_body(old)
    payload = {k: v for k, v in old.items() if k != "revision_hash"}
    server.dates = {old["revision_hash"]: dict(existing, **old, canonical_payload=canonical(payload))}
    server.refresh_dates(uid(10))
    # Prepare a fresh valid proposal; its changed parent alone should not matter.
    draft = database.previews(reduced(client), client)[0]
    assert draft["unchanged_revision"] is None
    assert client.unchanged_dates([draft["body"]]) == {}
    outbox = database.Outbox(tmp_path)
    outcome = outbox.replay(client, outbox.enqueue(client, [draft]))[0]
    assert outcome["state"] == "done" and not outcome.get("nothing_changed")
    assert len(server.dates) == 2 and outcome["revision"]["id"] != existing["id"]


def test_current_preferred_and_unchanged_latest_draft_never_moves_pointer(connected, tmp_path):
    client, server = connected
    first_settings = handoff_settings()
    second_settings = handoff_settings()
    second_settings.th_correction.kind = None
    def run(name, settings, make_current):
        return database.reduce_and_publish(client, sample_id=uid(2), settings=settings,
            accept_database_spike=True, confirm_no_oxide=True, make_current=make_current,
            outbox=database.Outbox(tmp_path / name))
    first = run("first", first_settings, True)["publication"][0]["revision"]
    latest = run("latest", second_settings, False)["publication"][0]["revision"]
    assert first["id"] != latest["id"] and len(server.dates) == 2
    server.calls.clear()
    current_match = run("current-repeat", first_settings, False)["publication"][0]
    latest_match = run("latest-repeat", second_settings, True)["publication"][0]
    assert current_match["nothing_changed"] and current_match["revision"]["id"] == first["id"]
    assert latest_match["nothing_changed"] and latest_match["revision"]["id"] == latest["id"]
    assert server.current[uid(10)] == first["id"] and len(server.dates) == 2
    assert all(m == "GET" or p.endswith("/details") for m, p, q, d in server.calls)
    # Current and latest details are fetched together and keyed per proposal.
    keys = database.previews(reduced(client), client)[0]["body"].keys()
    proposals = [{k: revision[k] for k in keys} for revision in (first, latest)]
    matches = client.unchanged_dates(proposals)
    assert [matches[p["revision_hash"]]["id"] for p in proposals] == [first["id"], latest["id"]]


def test_offline_pending_publication_rechecks_for_an_existing_date(connected, tmp_path):
    client, server = connected
    drafts = database.previews(reduced(client), client)
    outbox = database.Outbox(tmp_path)
    paths = outbox.enqueue(client, drafts, make_current=True)
    server.offline = True
    assert outbox.replay(client, paths)[0]["state"] == "pending"
    server.offline = False
    existing = client.create_date(drafts[0]["body"])
    client.set_current(uid(10), existing, expected_current_id=None, idempotency_key=uid(700))
    server.calls.clear()
    result = outbox.replay(client, paths)[0]
    assert result["nothing_changed"] and result["revision"]["id"] == existing["id"]
    assert len(server.dates) == 1
    assert all(m == "GET" or p.endswith("/details") for m, p, q, d in server.calls)


def test_same_science_in_multiple_pending_items_creates_only_once(connected, tmp_path):
    client, server = connected
    draft = database.previews(reduced(client), client)[0]
    other = copy.deepcopy(draft)
    other["body"] = revision_body(dict(other["body"], warnings=["Different annotation"]))
    outbox = database.Outbox(tmp_path)
    outcomes = outbox.replay(client, outbox.enqueue(client, [draft, other]))
    assert len(server.dates) == 1 and len(outcomes) == 2
    assert outcomes[1]["nothing_changed"]
    assert outcomes[0]["revision"]["id"] == outcomes[1]["revision"]["id"]


def test_noop_does_not_bypass_a_changed_preview_hash(connected, tmp_path):
    client, server = connected
    draft = database.previews(reduced(client), client)[0]
    client.create_date(draft["body"])
    draft["body"]["warnings"].append("Edited after preview")
    outbox = database.Outbox(tmp_path)
    outcome = outbox.replay(client, outbox.enqueue(client, [draft]))[0]
    assert outcome["state"] == "rejected" and "hash changed" in outcome["error"]
    assert len(server.dates) == 1


def test_missing_latest_date_blocks_unchecked_publication(connected, tmp_path):
    client, server = connected
    draft = database.previews(reduced(client), client)[0]
    existing = client.create_date(draft["body"])
    server.bulk_missing = {existing["id"]}
    with pytest.raises(ValueError, match="current or latest date is unavailable"):
        client.unchanged_dates([draft["body"]])
    outbox = database.Outbox(tmp_path)
    result = outbox.replay(client, outbox.enqueue(client, [draft]))[0]
    assert result["state"] == "rejected" and "unchanged dates could not be checked" in result["error"]
    assert len(server.dates) == 1


def test_cli_repeat_returns_existing_revision_and_nothing_changed(connected, monkeypatch, capsys, tmp_path):
    from idtims_app import database_cli
    client, server = connected
    monkeypatch.setattr(database_cli, "connection", lambda: client)
    args = ["--sample", uid(2), "--accept-database-spike", "--confirm-no-oxide", "--make-current",
            "--settings", str(ROOT / "examples/synthetic_settings.json"), "--outbox", str(tmp_path)]
    assert database_cli.main(args) == 0
    original = json.loads(capsys.readouterr().out)["publication"][0]["revision"]["id"]
    assert database_cli.main(args) == 0
    repeated = json.loads(capsys.readouterr().out)["publication"][0]
    assert repeated["nothing_changed"] and repeated["message"] == "nothing changed"
    assert repeated["revision"]["id"] == original and len(server.dates) == 1


def test_database_row_mass_is_authoritative_and_full_precision(connected, tmp_path):
    client, server = connected
    record = server.ratios[uid(20)]
    row = json.loads(record["canonical_row"])
    row["Sample Weight (mg)"] = "0.012345678901234567"
    record.update(canonical_row=canonical(row), row_hash=sha256(canonical(row)))
    result = database.reduce_and_publish(client, sample_id=uid(2), settings=handoff_settings(),
        accept_database_spike=True, confirm_no_oxide=True, dry_run=True,
        fraction_inputs={"defaults": {"Sample Weight (mg)": 999}})
    field = result["preview"][0]["fraction_inputs"]["Sample Weight (mg)"]
    assert field == {"value": float(row["Sample Weight (mg)"]), "source": "database row"}
    assert json.loads(record["canonical_row"])["Sample Weight (mg)"] == "0.012345678901234567"
    session = database.load_current(client, sample_id=uid(2))
    with pytest.raises(ValueError, match="explicit per-fraction overrides block"):
        database.apply_fraction_inputs(session, {"z1": {"Sample Weight (mg)": 0.02}})


def test_explicit_mass_override_pins_both_values_and_survives_project(connected):
    client, server = connected
    session = database.load_current(client, sample_id=uid(2))
    original = json.loads(server.ratios[uid(20)]["canonical_row"])["Sample Weight (mg)"]
    database.apply_fraction_inputs(session, {uid(10): {"overrides": {"Sample Weight (mg)": 0.02}}})
    session.settings = handoff_settings()
    session.set_strict_covariance(False)
    session.confirm_all("unconfirmed_database_spike")
    session.confirm_all("missing_oxide")
    session.reduce()
    draft = database.previews(session, client)[0]
    expected = {"value": 0.02, "source": "user", "override": True, "database_row_value": original}
    assert draft["fraction_inputs"]["Sample Weight (mg)"] == expected
    settings = parse_canonical(draft["body"]["settings_canonical_json"])
    assert settings["fraction_inputs"]["Sample Weight (mg)"] == expected
    restored = project.restore(project.document(session))
    assert database.previews(restored, client) == [draft]
    assert restored.set_value(0, "Sample Weight (mg)", "0.03") is None
    restored.reduce()
    assert database.previews(restored, client)[0]["fraction_inputs"]["Sample Weight (mg)"]["database_row_value"] == original
    restored.set_value(0, "Sample Weight (mg)", original)
    restored.reduce()
    assert database.previews(restored, client)[0]["fraction_inputs"]["Sample Weight (mg)"]["source"] == "database row"
    assert not restored.database_reduction.get("input_overrides")


def test_mass_override_cannot_be_unrecorded_or_change_other_row_inputs(connected):
    client, server = connected
    session = reduced(client)
    session.table.frame.loc[0, "Sample Weight (mg)"] = 0.02
    session.reduce()
    with pytest.raises(ValueError, match="edited"):
        database.previews(session, client)
    for inputs in ({"defaults": {"overrides": {"Sample Weight (mg)": 0.02}}},
                   {"z1": {"overrides": {"Spike Weight (g)": 0.02}}}):
        with pytest.raises(ValueError, match="overrides must explicitly name"):
            database.apply_fraction_inputs(session, inputs)
    database.apply_fraction_inputs(session, {"z1": {"overrides": {"Sample Weight (mg)": 0.03}}})
    session.database_reduction["input_overrides"]["z1"]["Sample Weight (mg)"]["database_row_value"] = "forged"
    session.reduce()
    with pytest.raises(ValueError, match="explicit input override"):
        database.previews(session, client)


def test_bad_input_file_does_not_partially_record_overrides(connected):
    client, server = connected
    session = database.load_current(client, sample_id=uid(2))
    before = copy.deepcopy(session.database_reduction)
    with pytest.raises(ValueError):
        database.apply_fraction_inputs(session, {"z1": {"overrides": {"Sample Weight (mg)": "bad"}}})
    assert session.database_reduction == before
