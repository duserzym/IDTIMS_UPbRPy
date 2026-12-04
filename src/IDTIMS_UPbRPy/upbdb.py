"""Qt-free TIMS reduction API client. No calls occur until explicitly requested.

Canonical strings are transported verbatim. ``transport`` is injectable so tests
and notebooks need neither a listening server nor a GUI dependency.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

PREFIX = "/v1/tims/reduction"


def canonical(value):
    """Encode an object as upbdb-json/1 (Python binary64 spelling)."""
    if not isinstance(value, dict):
        raise ValueError("A canonical document must be an object.")
    def validate(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if not isinstance(k, str):
                    raise ValueError("JSON object keys must be strings.")
                validate(k)
                validate(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                validate(x)
        elif isinstance(v, str):
            v.encode("utf-8", errors="strict")
    validate(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def sha256(value):
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def parse_canonical(text, expected_hash=None):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    value = json.loads(text, object_pairs_hook=pairs)
    if canonical(value) != text:
        raise ValueError("The server returned noncanonical upbdb-json/1 text.")
    if expected_hash is not None and sha256(text) != expected_hash:
        raise ValueError("The downloaded content hash does not match; reload before reducing.")
    return value


DATE_CONTENT_FIELDS = ("ratio_revision_id", "row_hash", "spike_version_id", "spike_hash",
                       "constants_hash", "settings_hash", "engine_version",
                       "diagnostic_substitutions", "canonical_results")


def same_date_content(proposed, existing):
    """Scientific equality, independent of revision ancestry and attribution."""
    keys = ("lab_id", "fraction_id", *DATE_CONTENT_FIELDS)
    if not all(k in proposed and k in existing and proposed[k] == existing[k] for k in keys):
        return False
    return (canonical({"items": proposed["diagnostic_substitutions"]}) ==
            canonical({"items": existing["diagnostic_substitutions"]}))


def matching_date(proposed, candidates):
    """Prefer current over latest when both represent the same calculation."""
    return next((revision for revision in candidates
                 if revision is not None and same_date_content(proposed, revision)), None)


def uuid_text(value):
    return str(UUID(str(value)))


def revision_body(body):
    """Fill date defaults before hashing; exclude server-derived metadata."""
    body = dict(body)
    body.pop("revision_hash", None)
    body.setdefault("warnings", [])
    body.setdefault("diagnostic_substitutions", [])
    for key in ("lab_id", "fraction_id", "parent_id", "author_id",
                "ratio_revision_id", "spike_version_id"):
        if body.get(key) is not None:
            body[key] = uuid_text(body[key])
    return {**body, "revision_hash": sha256(canonical(body))}


def verify_spike_source(version, *, required=True):
    """Verify exact registry bytes independently of upbdb-json/1 encoding."""
    source = version.get("canonical_source")
    status = version.get("canonical_source_status")
    if status == "unavailable" and source is None:
        if not required:
            return False
        raise ValueError("The database spike source is unavailable for verification. Ask the lab to re-import the original registry, then reload before publishing.")
    if not isinstance(source, str) or status not in {"stored", "reconstructed"}:
        raise ValueError("The database spike source is missing. Reload verified database inputs before publishing.")
    if sha256(source) != version.get("content_sha256"):
        raise ValueError("The database spike source hash does not match. Reload the spike and ask the lab to check its registry before publishing.")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("The database spike source contains duplicate keys.")
            result[key] = value
        return result
    original = json.loads(source, object_pairs_hook=pairs)
    if (not isinstance(original, dict) or
            json.dumps(original, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True, allow_nan=False) != source or
            any(key in original for key in ("status", "notes"))):
        raise ValueError("The database spike source is not canonical registry text.")
    if any(original.get(k) != version.get(k) for k in ("subfraction", "version")):
        raise ValueError("The database spike identity differs from its verified source. Reload before publishing.")
    for group in ("concentrations", "ratios"):
        source_group = original.get(group, {})
        remote_group = version["composition"].get(group, {})
        if source_group.keys() != remote_group.keys():
            raise ValueError("The database spike composition differs from its verified source. Reload before publishing.")
        for key in source_group:
            for field in ("value", "unit", "uncertainty", "uncertainty_type"):
                default = "ratio" if field == "unit" else None
                if source_group[key].get(field, default) != remote_group[key].get(field, default):
                    raise ValueError("The database spike composition differs from its verified source. Reload before publishing.")
    return True


class APIError(RuntimeError):
    def __init__(self, status, body):
        self.status, self.body = status, body
        self.code = body.get("code", "http_error")
        message = {
            "stale_ratio": "The measured ratios have changed. Load the current ratios and calculate again before making this date current.",
            "current_conflict": "Someone changed the current date or its parent. Refresh and review the revisions before trying again.",
            "unauthenticated": "Sign in to upbdb again before publishing.",
            "forbidden": "This account does not have permission to publish in this lab.",
        }.get(self.code, f"upbdb: {body.get('detail', self.code)}")
        super().__init__(message)


class OfflineError(OSError):
    pass


@dataclass
class Response:
    status: int
    body: object
    headers: dict = field(default_factory=dict)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_transport(method, url, headers, data):
    request = Request(url, data=data, headers=headers, method=method)
    try:
        reply = build_opener(_NoRedirect()).open(request, timeout=30)
    except HTTPError as exc:
        reply = exc  # 308 upload progress is a response, never a redirect.
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise OfflineError("Cannot reach upbdb. Publication remains in the local outbox.") from exc
    try:
        with reply:
            content = reply.read()
            return Response(reply.code, json.loads(content) if content else None,
                            {k.lower(): v for k, v in reply.headers.items()})
    except (TimeoutError, ConnectionError, OSError) as exc:
        raise OfflineError("The upbdb response was interrupted. Resume the local outbox after reconnecting.") from exc


class Client:
    def __init__(self, base_url, token, *, lab_id, author_id, transport=None):
        url = urlsplit(base_url)
        if (url.scheme not in {"http", "https"} or not url.netloc or url.username
                or url.password or url.query or url.fragment):
            raise ValueError("The connection needs an http(s) server URL without credentials, query or fragment.")
        self.base_url = base_url.rstrip("/")
        self.lab_id, self.author_id = uuid_text(lab_id), uuid_text(author_id)
        self.token, self.transport = token, transport or http_transport

    @property
    def scope(self):
        return {"server": self.base_url, "lab_id": self.lab_id, "author_id": self.author_id}

    def request(self, method, path, body=None, *, params=None, headers=None, raw=None):
        url = self.base_url + path
        if params:
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        h = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        data = raw
        if body is not None:
            data = canonical(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        response = self.transport(method, url, h, data)
        if response.status not in {200, 201, 308}:
            raise APIError(response.status, response.body if isinstance(response.body, dict)
                           else {"detail": f"HTTP {response.status}"})
        return response

    def pages(self, path, **params):
        params = {**params, "limit": 500}
        seen = set()
        while True:
            response = self.request("GET", path, params=params)
            if not isinstance(response.body, list):
                raise ValueError("upbdb list response must be an array.")
            yield from response.body
            cursor = {k.lower(): v for k, v in response.headers.items()}.get("x-next-cursor")
            if not cursor:
                return
            if cursor in seen:
                raise ValueError("upbdb repeated a paging cursor.")
            seen.add(cursor)
            params["after"] = cursor

    def fractions(self, *, sample_id=None, batch_id=None, fraction_ids=None):
        if sum(v is not None for v in (sample_id, batch_id, fraction_ids)) != 1:
            raise ValueError("Choose exactly one sample, batch or fraction list.")
        if fraction_ids is not None:
            ids = list(dict.fromkeys(uuid_text(v) for v in fraction_ids))
            for start in range(0, len(ids), 500):
                yield from self.pages(PREFIX + "/fractions", fraction_ids=",".join(ids[start:start+500]))
        else:
            yield from self.pages(PREFIX + "/fractions",
                                  sample_id=uuid_text(sample_id) if sample_id else None,
                                  batch_id=uuid_text(batch_id) if batch_id else None)

    def pb_compositions(self, **filters):
        """Current immutable composition records, following contract B keyset pages."""
        if set(filters) - {"sample_id", "sample", "mineral", "material", "lab_id"}:
            raise ValueError("Unknown measured Pb composition filter.")
        params = {**filters, "limit": 100, "include_superseded": "false"}
        seen = set()
        while True:
            reply = self.request("GET", "/v1/tims/pb-compositions", params=params)
            if not isinstance(reply.body, list):
                raise ValueError("upbdb composition list must be an array.")
            yield from reply.body
            cursor = {k.lower(): v for k, v in reply.headers.items()}.get("x-next-cursor")
            if not cursor:
                return
            if cursor in seen:
                raise ValueError("upbdb repeated a composition paging cursor.")
            seen.add(cursor)
            params["after"] = cursor

    def pb_composition(self, revision_id):
        revision_id = uuid_text(revision_id)
        result = self.request("GET", "/v1/tims/pb-compositions/" + revision_id).body
        if not isinstance(result, dict) or result.get("revision_id") != revision_id:
            raise ValueError("upbdb returned a different measured Pb revision.")
        return result

    @staticmethod
    def _verify_detail(result, kind, revision_id):
        if result["id"] != revision_id:
            raise ValueError("Server returned a different revision.")
        if kind == "ratio":
            parse_canonical(result["canonical_row"], result["row_hash"])
        else:
            parse_canonical(result["canonical_results"])
            parse_canonical(result["settings_canonical_json"], result["settings_hash"])
        if "canonical_payload" in result:
            parse_canonical(result["canonical_payload"], result["revision_hash"])
        return result

    def _detail(self, kind, revision_id):
        revision_id = uuid_text(revision_id)
        result = self.request("GET", PREFIX + f"/{kind}-revisions/" + revision_id).body
        return self._verify_detail(result, kind, revision_id)

    def ratio_revision(self, revision_id):
        return self._detail("ratio", revision_id)

    def date_revision(self, revision_id):
        return self._detail("date", revision_id)

    def _bulk_details(self, kind, ids):
        """Bounded reads; omit missing IDs, retry only deferred IDs, in order.

        Individual GETs are reserved for the contract's oversized fallback.
        Missing IDs are left absent for callers to report explicitly.
        """
        ids = list(dict.fromkeys(uuid_text(v) for v in ids))
        found = {}
        def fetch(batch):
            try:
                reply = self.request("POST", PREFIX + f"/{kind}-revisions/details", {"ids": batch}).body
            except APIError as exc:
                if exc.status != 413 or exc.code != "too_large":
                    raise
                reply = exc.body
                if not all(k in reply for k in ("missing_ids", "remaining_ids", "too_large_ids")):
                    if len(batch) == 1:
                        found[batch[0]] = self._detail(kind, batch[0])
                    else:
                        middle = len(batch) // 2
                        fetch(batch[:middle])
                        fetch(batch[middle:])
                    return
            if (reply.get("max_response_bytes") != 16777216 or
                    len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 16777216):
                raise ValueError("upbdb returned an invalid bulk detail size bound.")
            items = reply.get("items", [])
            partitions = [[item["id"] for item in items]] + [reply[k] for k in
                ("missing_ids", "remaining_ids", "too_large_ids")]
            flat = [v for group in partitions for v in group]
            if (len(flat) != len(set(flat)) or set(flat) != set(batch) or
                    any(group != [v for v in batch if v in group] for group in partitions) or
                    reply.get("partial") != bool(any(partitions[1:]))):
                raise ValueError("upbdb returned an invalid bulk detail partition.")
            for item in items:
                found[item["id"]] = self._verify_detail(item, kind, item["id"])
            for revision_id in reply["too_large_ids"]:
                found[revision_id] = self._detail(kind, revision_id)
            remaining = reply["remaining_ids"]
            if remaining:
                if remaining == batch:
                    raise ValueError("upbdb bulk details made no progress. Retry after the server is checked.")
                fetch(remaining)
        for start in range(0, len(ids), 200):
            fetch(ids[start:start+200])
        return {revision_id: found[revision_id] for revision_id in ids if revision_id in found}

    def ratio_details(self, ids):
        return self._bulk_details("ratio", ids)

    def date_details(self, ids):
        return self._bulk_details("date", ids)

    def date_revisions(self, *, fraction_id=None):
        return self.pages(PREFIX + "/date-revisions", lab_id=self.lab_id,
                          fraction_id=uuid_text(fraction_id) if fraction_id else None)

    def unchanged_dates(self, proposals):
        """Refresh current/latest in batches and return scientifically equal dates.

        Results are keyed by the proposed revision hash, so multiple queued
        proposals for one fraction remain distinct. Missing/invisible candidates
        stop publication rather than permit a duplicate. This read does not rebase proposals or move any pointer.
        """
        proposals = list(proposals)
        if not proposals:
            return {}
        ids = list(dict.fromkeys(uuid_text(body["fraction_id"]) for body in proposals))
        overview = {f["fraction_id"]: f for f in self.fractions(fraction_ids=ids)}
        if any(fid not in overview for fid in ids):
            raise ValueError("A fraction is unavailable. Reload before publishing its date.")
        details = self.date_details([f[k]["id"] for fid, f in overview.items() if fid in ids
                                     for k in ("current_date", "latest_date") if f.get(k)])
        matches = {}
        for body in proposals:
            candidates = []
            for key in ("current_date", "latest_date"):
                summary = overview[body["fraction_id"]].get(key)
                if summary:
                    revision = details.get(summary["id"])
                    if revision is None:
                        raise ValueError("A current or latest date is unavailable. Reload before publishing; unchanged dates could not be checked.")
                    if revision["fraction_id"] != body["fraction_id"] or revision["lab_id"] != self.lab_id:
                        raise ValueError("The downloaded date belongs to a different fraction or lab.")
                    candidates.append(revision)
            match = matching_date(body, candidates)
            if match is not None:
                matches[body["revision_hash"]] = match
        return matches

    def spike_solutions(self):
        """Page all visible solutions, including inactive pinned calibrations."""
        return self.pages("/v1/tims/spikes")

    def spike_version(self, version_id):
        result = self.request("GET", "/v1/tims/spikes/versions/" + uuid_text(version_id)).body
        if result["id"] != uuid_text(version_id):
            raise ValueError("Server returned a different spike version.")
        digest = result.get("content_sha256", "")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Database spike version has no valid content_sha256.")
        verify_spike_source(result, required=False)
        return result

    def create_date(self, body):
        pinned = revision_body(body)
        if body.get("revision_hash") != pinned["revision_hash"]:
            raise ValueError("Date revision hash changed; rebuild and preview it.")
        result = self.request("POST", PREFIX + "/date-revisions", pinned).body
        if result["revision_hash"] != pinned["revision_hash"]:
            raise ValueError("The created date revision does not match the preview hash.")
        if "canonical_payload" in result:
            parse_canonical(result["canonical_payload"], result["revision_hash"])
        return result

    def set_current(self, fraction_id, revision, *, expected_current_id, idempotency_key=None):
        body = dict(kind="date", revision_id=revision["id"],
                    revision_hash=revision["revision_hash"], expected_current_id=expected_current_id,
                    expected_parent_id=revision["parent_id"])
        return self.request("POST", PREFIX + f"/fractions/{uuid_text(fraction_id)}/current", body,
                            headers={"Idempotency-Key": idempotency_key} if idempotency_key else None).body

    def upload(self, data, *, upload_id=None, chunk_size=8*1024*1024, session_created=None):
        """Upload exact bytes, or resume a persisted session; 308 is progress."""
        if not 1 <= chunk_size <= 8*1024*1024:
            raise ValueError("Chunks must be between 1 byte and 8 MiB.")
        digest, size = sha256(data), len(data)
        if upload_id:
            record = self.request("GET", PREFIX + "/uploads/" + uuid_text(upload_id)).body
            if record.get("state") == "expired":
                raise APIError(410, {"code": "upload_expired", "detail": "Start another upload session."})
        else:
            record = self.request("POST", PREFIX + "/uploads", dict(
                lab_id=self.lab_id, sha256=digest, size_bytes=size)).body
            if session_created is not None and not record.get("blob_id"):
                session_created(dict(record))  # persist the ID before any bytes
        if record["sha256"] != digest or record["size_bytes"] != size:
            raise ValueError("Upload session belongs to different bytes.")
        if record.get("blob_id"):
            return record
        start = record.get("received_bytes", 0)
        if not 0 <= start <= size:
            raise ValueError("Invalid server upload offset.")
        while start < size or size == 0:
            chunk = data[start:start+chunk_size]
            headers = {"Content-Type": "application/octet-stream"}
            if size:
                headers["Content-Range"] = f"bytes {start}-{start+len(chunk)-1}/{size}"
            record = self.request("PUT", PREFIX + f"/uploads/{record['id']}/bytes",
                                  raw=chunk, headers=headers).body
            if record.get("blob_id"):
                if record["sha256"] != digest or record["size_bytes"] != size:
                    raise ValueError("Uploaded bytes do not match their digest.")
                return record
            offset = record["received_bytes"]
            if offset <= start or offset > size:
                raise ValueError("Upload made no valid progress.")
            start = offset
        raise ValueError("Upload finished without a verified blob.")

    def pb_ratio_revisions(self, *, sample_id=None, fraction_id=None, current_only=True):
        """Bounded measured Pb summaries; current by default, never imply pairing."""
        if type(current_only) is not bool:
            raise ValueError("current_only must be boolean")
        return self.pages('/v1/tims/pb-ratio-revisions',
            sample_id=uuid_text(sample_id) if sample_id else None,
            fraction_id=uuid_text(fraction_id) if fraction_id else None,
            current_only=str(current_only).lower())

    def pb_ratio_revision(self, revision_id, *, content_hash=None):
        from .pbcomp.wire import ratio, parameters
        rid = uuid_text(revision_id)
        d = self.request('GET', '/v1/tims/pb-ratio-revisions/' + rid).body
        if not isinstance(d, dict) or d.get('revision_id') != rid or d.get('lab_id') != self.lab_id:
            raise ValueError('The measured Pb revision belongs to another identity or lab.')
        if content_hash is not None and content_hash != d.get('content_hash'):
            raise ValueError('The measured Pb revision hash changed.')
        row = d['canonical_row']
        ratio({**row, 'canonical_row': row, 'canonical_hash': d['content_hash']})
        if any(canonical({'v': d.get(k)}) != canonical({'v': v}) for k, v in row.items()):
            raise ValueError('Measured Pb detail differs from its canonical evidence.')
        parameters(d['parameters'])
        if d['parameters']['id'] != row['parameter_set_id']:
            raise ValueError('Measured Pb parameter identity differs.')
        return d

    def pb_composition_current(self, fraction_id):
        rows = list(self.pages('/v1/tims/pb-compositions', fraction_id=uuid_text(fraction_id),
                               lab_id=self.lab_id, include_superseded='false'))
        if len(rows) > 1:
            raise ValueError('More than one current Pb composition returned.')
        return rows[0] if rows else None

    def create_pb_composition(self, body):
        from .pbcomp.wire import composition
        body = composition(body)
        result = self.request('POST', PREFIX + '/pb-composition-revisions', body).body
        if result.get('content_hash') != body['canonical_hash'] or result.get('fraction_id') != body['fraction_id']:
            raise ValueError('Published Pb composition differs from its preview.')
        return result

    def set_pb_composition_current(self, fraction_id, revision, *, expected_current_id, idempotency_key):
        return self.request('POST', PREFIX + f'/fractions/{uuid_text(fraction_id)}/pb-composition-current',
            dict(revision_id=revision['revision_id'], canonical_hash=revision['content_hash'],
                 expected_current_id=expected_current_id, idempotency_key=idempotency_key)).body

    def pb_parameter_set(self, settings):
        """Idempotent immutable parameter POST using the real TIMS schema."""
        body = dict(lab_id=self.lab_id, schema_name='idtims.pb-composition', schema_version='1',
                    canonical_json=canonical(settings), sha256=sha256(canonical(settings)))
        return self.request('POST', PREFIX + '/parameter-sets', body).body
