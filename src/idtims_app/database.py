"""Database load, provenance, preview and durable publication; no Qt imports.

The numerical engine and notebook entry points are used without alteration.
An outbox item pins the exact preview, account, server and expected pointer.
"""
from __future__ import annotations

import csv
import copy
from dataclasses import replace
import io
import json
import math
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

from IDTIMS_UPbRPy import __version__, spike_registry
from IDTIMS_UPbRPy.export import bsu_table, full_table
from IDTIMS_UPbRPy.fractions import (read_fractions, PB_RATIOS, U_RATIOS, MEAN,
                                    ERROR, BLOCKING, OXIDE, OXIDE_FORMULA)
from IDTIMS_UPbRPy.upbdb import (Client, APIError, OfflineError, canonical,
                                parse_canonical, revision_body, sha256, uuid_text, verify_spike_source, matching_date)

REQUIRED_RESULTS = ("Th/U", "206Pb* (x10-13 mol)", "Pbc (pg)", "Pb*/Pbc",
                    "corr. coef. 7/5-6/8", *(
                        r + suffix for r in ("206Pb/238U", "207Pb/235U", "207Pb/206Pb")
                        for suffix in ("", " % err", " date", " date ±")))


def parse_link(value):
    url = urlsplit(value)
    if (url.scheme != "idtims" or url.netloc not in {"fraction", "sample", "batch"}
            or url.query or url.fragment or url.username or url.password):
        raise ValueError("Use idtims://fraction/<uuid>, idtims://sample/<uuid> or idtims://batch/<uuid>.")
    uid = uuid_text(url.path.removeprefix("/"))
    return {"fraction_ids": [uid]} if url.netloc == "fraction" else {url.netloc + "_id": uid}


def clean(value):
    """JSON-safe engine outputs; missing/nonfinite outputs become JSON null."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [clean(v) for v in value]
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def row_snapshot(session, fid):
    return clean(session.table._row(fid))


# These may be supplied only when absent from the immutable measured row.
# Spike weight/identity and measured ratios remain pinned database inputs.
USER_INPUT_COLUMNS = ("Sample Weight (mg)", "Collector", OXIDE, OXIDE_FORMULA)


def _blank(value):
    return value is None or value == "" or (isinstance(value, float) and math.isnan(value))


def _database_row(pin, scope):
    """Resolve only database-owned setup; never infer a tracer from ratios."""
    row = parse_canonical(pin["ratio"]["canonical_row"], pin["ratio"]["row_hash"])
    solution = pin.get("solution")
    version = pin["spike"]
    if (not solution or solution["id"] != version["solution_id"] or
            solution["registry_id"] != version["registry_id"] or
            solution.get("lab_id") not in (None, scope["lab_id"])):
        raise ValueError("The pinned database spike solution is missing or belongs to another lab. Reload before calculating or publishing.")
    spike_type = str(solution["spike_type"])
    if spike_type not in {"535", "2535"}:
        raise ValueError(f"The database spike solution uses unsupported Spike Type {spike_type!r}; only 535 and 2535 can be reduced.")
    given = row.get("Spike Type")
    if not _blank(given):
        try:
            agrees = float(given) == int(spike_type)
        except (TypeError, ValueError):
            agrees = False
        if not agrees:
            raise ValueError(f"{row['Fraction ID']}: the row's Spike Type {given!r} disagrees with the confirmed database spike solution ({spike_type}). Correct the ratio revision before calculating.")
    row["Spike Type"] = spike_type
    if _blank(row.get("Spike")):
        row["Spike"] = solution["registry_id"]
    elif row["Spike"] not in {solution["registry_id"], solution["name"], *solution.get("aliases", [])}:
        raise ValueError(f"{row['Fraction ID']}: Spike disagrees with the pinned database spike solution. Reload the correct ratio revision.")
    row.update({"Fraction UID": pin["ratio"]["fraction_id"], "Database Server": scope["server"]})
    return row


def record_input_override(session, fid, column, value):
    """An explicit table edit records both values without changing the ratio pin."""
    if column != "Sample Weight (mg)" or not session.database_reduction:
        return
    pin = session.database_reduction["pins"].get(fid)
    if not pin:
        return
    original = parse_canonical(pin["ratio"]["canonical_row"], pin["ratio"]["row_hash"]).get(column)
    if _blank(original):
        return
    overrides = session.database_reduction.setdefault("input_overrides", {})
    fields = overrides.setdefault(fid, {})
    if value is not None and float(original) == value:
        fields.pop(column, None)
    else:
        fields[column] = {"value": clean(value), "database_row_value": original, "explicit": True}
    if not fields:
        overrides.pop(fid, None)
    if not overrides:
        session.database_reduction.pop("input_overrides", None)


def apply_fraction_inputs(session, fraction_inputs=None):
    """Apply explicit supplementary values: defaults < name < UUID.

    Unknown/ambiguous targets and changes to pinned row/database fields fail
    before making any changes to the session. Values use existing table parsing.
    """
    if fraction_inputs is None:
        return
    if not isinstance(fraction_inputs, dict):
        raise ValueError("Fraction inputs must be a JSON object with a defaults block and fraction UUID/name blocks.")
    pins = session.database_reduction["pins"]
    targets = {}
    for name, pin in pins.items():
        for key in (name, pin["ratio"]["fraction_id"]):
            if key in targets and targets[key] != name:
                raise ValueError(f"Ambiguous fraction input target {key!r}; use fraction UUIDs.")
            targets[key] = name
    # Skipped fractions can appear in an all-fractions inputs file but never reduce.
    skipped = {v[k] for v in session.database_reduction["skipped"] for k in ("name", "fraction_id")}
    for key, block in fraction_inputs.items():
        if key != "defaults" and key not in targets and key not in skipped:
            raise ValueError(f"Fraction inputs name an unknown fraction: {key!r}.")
        if not isinstance(block, dict) or set(block) - {*USER_INPUT_COLUMNS, "overrides"}:
            raise ValueError(f"{key}: supplementary inputs may contain only {', '.join(USER_INPUT_COLUMNS)}. Measured ratios, spike weight and spike identity must come from the pinned database row.")
        overrides = block.get("overrides", {})
        if (not isinstance(overrides, dict) or set(overrides) - {"Sample Weight (mg)"} or
                (key == "defaults" and overrides)):
            raise ValueError(f"{key}: overrides must explicitly name Sample Weight (mg) for an individual fraction.")
        if any(isinstance(v, (dict, list, bool)) for k, v in block.items() if k != "overrides") or any(
                isinstance(v, (dict, list, bool)) for v in overrides.values()):
            raise ValueError(f"{key}: each fraction input must be a number, text or null.")
    changes = []
    for index, name in enumerate(session.table.fraction_ids if session.table else []):
        pin = pins[name]
        row = parse_canonical(pin["ratio"]["canonical_row"], pin["ratio"]["row_hash"])
        values = {**fraction_inputs.get("defaults", {}), **fraction_inputs.get(name, {}),
                  **fraction_inputs.get(pin["ratio"]["fraction_id"], {})}
        overrides = {**fraction_inputs.get(name, {}).get("overrides", {}),
                     **fraction_inputs.get(pin["ratio"]["fraction_id"], {}).get("overrides", {})}
        values.pop("overrides", None)
        for column, value in {**values, **overrides}.items():
            if not _blank(row.get(column)):
                # Defaults fill gaps; they never overwrite an immutable row value.
                explicit = column in fraction_inputs.get(name, {}) or column in fraction_inputs.get(pin["ratio"]["fraction_id"], {})
                if column in overrides:
                    changes.append((index, column, value))
                    continue
                if explicit:
                    raise ValueError(f"{name}: {column} is already pinned by the ratio row. For sample mass use an explicit per-fraction overrides block; other fields require a corrected ratio revision.")
                continue
            changes.append((index, column, value))
    # Parse into a private copy first to avoid partially applying a bad input file.
    candidate = copy.copy(session)
    candidate.table = copy.deepcopy(session.table)
    candidate.database_reduction = copy.deepcopy(session.database_reduction)
    for index, column, value in changes:
        error = candidate.set_value(index, column, value)
        if error:
            raise ValueError(error)
    for index, column, value in changes:
        session.set_value(index, column, value)


def input_problems(session, *, confirmations=True):
    """Return every missing/invalid required field before any publication."""
    if session.table is None:
        return []
    problems, seen = [], set()
    for fid in session.table.fraction_ids:
        if not session.is_included(fid):
            continue
        for issue in session.table.issues(fid):
            if issue.kind not in BLOCKING | {"missing_oxide", "oxide_formula"}:
                continue
            if not confirmations and issue.kind.startswith("unconfirmed_"):
                continue
            for column in issue.columns or ("fraction",):
                key = (fid, column, issue.kind)
                if key not in seen:
                    seen.add(key)
                    problems.append({"name": fid,
                        "fraction_id": session.database_reduction["pins"][fid]["ratio"]["fraction_id"],
                        "field": column, "reason": issue.message})
        row = session.table._row(fid)
        for column in ("Sample Weight (mg)", "Spike Weight (g)"):
            value = row.get(column)
            if not _blank(value) and (not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0):
                problems.append({"name": fid,
                    "fraction_id": session.database_reduction["pins"][fid]["ratio"]["fraction_id"],
                    "field": column, "reason": f"{fid}: {column} must be a positive finite number."})
    return problems


def format_input_problems(problems):
    return "Required fraction inputs must be completed before publishing:\n" + "\n".join(
        f"{p['name']}: {p['field']}: {p['reason']}" for p in problems)


def _verify_spike(row, version, registry=None):
    """Check the composition the unchanged engine will actually resolve.

    A server hash identifies the registry version (including extra metadata),
    not just its composition. Never substitute a similarly named calibration.
    """
    key = f"{version['registry_id']}/{version['subfraction']}/{version['version']}"
    if row.get("Spike Solution") != key:
        raise ValueError("The row's database spike key does not match its version UUID.")
    local = (registry or spike_registry.get_registry()).by_key(key)
    for group in ("concentrations", "ratios"):
        remote = version["composition"].get(group, {})
        local_group = getattr(local, group)
        if remote.keys() != local_group.keys():
            raise ValueError(f"Database spike {key} differs from the installed calibration ({group}).")
        for label, item in remote.items():
            measurement = local_group[label]
            for field in ("value", "unit", "uncertainty", "uncertainty_type"):
                remote_value = item.get(field, "ratio" if field == "unit" else None)
                if remote_value != getattr(measurement, field):
                    raise ValueError(f"Database spike {key} differs from the installed calibration ({label}, {field}).")
    return key


def document_registry(pins):
    """A private snapshot of database calibrations; never mutates discovery.

    Reuse identical installed measurements to preserve historical decimal
    parsing exactly. New database compositions use their full-precision values.
    """
    registry = copy.deepcopy(spike_registry.get_registry())
    seen = {}
    for pin in pins.values():
        row = parse_canonical(pin["ratio"]["canonical_row"], pin["ratio"]["row_hash"])
        version = pin["spike"]
        solution = pin["solution"]
        if str(solution["spike_type"]) == "74":
            raise ValueError("Pb double spike type 74 cannot be used as an ID tracer.")
        if version["solution_id"] != solution["id"] or version["registry_id"] != solution["registry_id"]:
            raise ValueError("The database spike solution does not match its pinned version.")
        sid, sub, number = version["registry_id"], version["subfraction"], version["version"]
        key = f"{sid}/{sub}/{number}"
        if row.get("Spike Solution") != key:
            raise ValueError("The row's database spike key does not match its version UUID.")
        if key in seen and seen[key] != version["content_sha256"]:
            raise ValueError(f"Database returned conflicting calibrations for {key}.")
        seen[key] = version["content_sha256"]
        try:
            _verify_spike(row, version, registry)
            existing = registry.by_key(key)
            spike = registry.spikes[sid]
            spike.spike_type = str(solution["spike_type"])
            selected = replace(existing, status=version["status"],
                source=version.get("source", existing.source),
                notes=version.get("notes", existing.notes),
                locator=version.get("locator", existing.locator))
            spike.versions = [v for v in spike.versions if v.key != key] + [selected]
            continue
        except (ValueError, KeyError):
            pass
        groups = {}
        for group in ("concentrations", "ratios"):
            groups[group] = {}
            for label, item in version["composition"].get(group, {}).items():
                value = float(item["value"])
                uncertainty = item.get("uncertainty")
                uncertainty_type = item.get("uncertainty_type")
                if (not math.isfinite(value) or value < 0 or
                        (uncertainty is not None and (not math.isfinite(float(uncertainty)) or float(uncertainty) < 0))
                        or (uncertainty is None) != (uncertainty_type is None)
                        or (uncertainty_type is not None and uncertainty_type not in
                            {"1sd_rel_pct", "2sd_rel_pct", "1sd_abs", "2sd_abs"})
                        or (group == "concentrations" and item.get("unit") != "mol/g")):
                    raise ValueError(f"Invalid database calibration measurement: {key}, {label}.")
                groups[group][label] = spike_registry.Measurement(value=value,
                    unit=item.get("unit", "ratio"), uncertainty=float(uncertainty) if uncertainty is not None else None,
                    uncertainty_type=uncertainty_type, value_text=str(item["value"]),
                    uncertainty_text=str(uncertainty) if uncertainty is not None else None)
        selected = spike_registry.Version(spike_id=sid, subfraction=sub, version=number,
            status=version["status"], visibility="database", source=version.get("source", "upbdb"),
            citation={"display": version.get("source_display", "Database calibration")},
            locator=version.get("locator", ""), notes=version.get("notes", ""), **groups)
        if sid not in registry.spikes:
            registry.spikes[sid] = spike_registry.Spike(id=sid, name=version.get("solution_name", sid),
                aliases=[], spike_type=str(solution["spike_type"]), isotopes=[],
                description="Pinned database calibration", visibility="database")
        spike = registry.spikes[sid]
        spike.spike_type = str(solution["spike_type"])
        # A row may use an app's legacy spelling; it must still refer to the
        # database registry ID. An unrelated installed name cannot be aliased.
        if row.get("Spike") and row["Spike"] not in registry.names:
            spike.aliases.append(row["Spike"])
        spike.versions = [v for v in spike.versions if v.key != key] + [selected]
    return registry


def revision_state(summary):
    """Live overview metadata, kept outside immutable scientific payloads."""
    if not summary:
        return {"state": "none"}
    return {**summary, "state": "current" if summary["is_current"] else
            "previously approved" if summary["ever_approved"] else "draft"}


def overview_state(fraction):
    return {"fraction_id": fraction["fraction_id"], "name": fraction["name"],
            **{k: fraction[k] for k in ("sample_id", "sample_name", "mineral") if k in fraction},
            **{k: revision_state(fraction.get(k)) for k in
               ("current_ratio", "latest_ratio", "current_date", "latest_date")},
            **{k: fraction.get(k) for k in
               ("ratio_revision_count", "date_revision_count", "date_stale")}}


def load_current(client, **selector):
    """Return a new Session and visible exclusion reasons, without reducing.

    Failure is atomic: the caller's existing document is never modified.
    """
    from idtims_app.services import Session
    overview = list(client.fractions(**selector))
    ratios = client.ratio_details([f["current_ratio"]["id"] for f in overview if f.get("current_ratio")])
    parents = client.date_details([f[key]["id"] for f in overview
                                  for key in ("current_date", "latest_date") if f.get(key)])
    rows, skipped, pins, versions, labels = [], [], {}, {}, set()
    solutions = None
    for fraction in overview:
        label = fraction["name"]
        ratio = ratios.get((fraction.get("current_ratio") or {}).get("id"))
        reason = None
        if not ratio:
            reason = ("The current measured ratio revision is missing or unavailable; reload before reducing."
                      if fraction.get("current_ratio") else "No current measured ratio revision.")
        else:
            row = parse_canonical(ratio["canonical_row"], ratio["row_hash"])
            if (ratio["fraction_id"] != fraction["fraction_id"] or ratio["lab_id"] != client.lab_id
                    or row.get("Contract") != "idtims-fractions/1" or row.get("Fraction ID") != label
                    or row.get("Fraction UID", fraction["fraction_id"]) != fraction["fraction_id"]):
                raise ValueError("The downloaded ratio belongs to a different fraction or lab.")
            for block, names in (("U", U_RATIOS), ("Pb", PB_RATIOS)):
                if not all(row.get(r + s) not in (None, "") for r in names for s in (MEAN, ERROR)):
                    reason = f"No complete {block} ratio block; this fraction cannot be dated."
                    break
            if label in labels:
                raise ValueError(f"More than one fraction is named {label!r}. Open a sample or individual fraction to avoid merging names.")
            labels.add(label)
            if not reason and (not row.get("Spike Solution") or not row.get("Spike Version UID")):
                reason = "No pinned database spike version in the measured row."
        parent_id = (fraction.get("current_date") or {}).get("id")
        if not reason and parent_id and parent_id not in parents:
            reason = "The current parent date is missing or unavailable; reload before reducing."
        latest_id = (fraction.get("latest_date") or {}).get("id")
        if not reason and latest_id and latest_id not in parents:
            reason = "The latest date is missing or unavailable; reload before reducing."
        if reason:
            skipped.append({"fraction_id": fraction["fraction_id"], "name": label, "reason": reason})
            continue
        version_id = row["Spike Version UID"]
        if version_id not in versions:
            versions[version_id] = client.spike_version(version_id)
        if solutions is None:
            solutions = {solution["id"]: solution for solution in client.spike_solutions()}
        solution_id = versions[version_id]["solution_id"]
        if solution_id not in solutions:
            raise ValueError(f"{label}: the pinned database spike solution is unavailable. Check lab access and reload.")
        parent_id = (fraction.get("current_date") or {}).get("id")
        parent = parents.get(parent_id)
        if parent and (parent["fraction_id"] != fraction["fraction_id"] or parent["lab_id"] != client.lab_id):
            raise ValueError("The downloaded parent date belongs to a different fraction or lab.")
        latest = parents.get(latest_id)
        if latest and (latest["fraction_id"] != fraction["fraction_id"] or latest["lab_id"] != client.lab_id):
            raise ValueError("The downloaded latest date belongs to a different fraction or lab.")
        pins[label] = {"ratio": ratio, "spike": versions[version_id],
                       "parent_id": parent_id, "parent": parent, "latest": latest, "solution": solutions[solution_id],
                       "revision_state": overview_state(fraction)}
        rows.append(_database_row(pins[label], client.scope))
    session = Session()
    if rows:
        columns = list(dict.fromkeys(k for row in rows for k in row))
        stream = io.StringIO()
        writer = csv.DictWriter(stream, columns)
        writer.writeheader()
        writer.writerows(rows)
        session.table = read_fractions(io.StringIO(stream.getvalue()))
        session.table.database_registry = document_registry(pins)
        session._ensure_columns()
    session.database_reduction = {"scope": client.scope, "selector": selector,
                                  "pins": pins, "skipped": skipped,
                                  "overview": [overview_state(f) for f in overview]}
    session._changed()
    return session


def validate_provenance(value):
    """Validate saved pins without contacting a server or following any URL."""
    if not isinstance(value, dict) or not isinstance(value.get("pins"), dict):
        raise ValueError("Invalid saved database reduction provenance.")
    scope = value.get("scope", {})
    if not isinstance(scope, dict) or set(scope) != {"server", "lab_id", "author_id"}:
        raise ValueError("Invalid saved database connection scope.")
    for key in ("lab_id", "author_id"):
        uuid_text(scope[key])
    for fid, pin in value["pins"].items():
        if not isinstance(pin, dict) or not isinstance(pin.get("ratio"), dict):
            raise ValueError("Invalid saved ratio revision pin.")
        if not isinstance(pin.get("solution"), dict):
            raise ValueError("This saved database project has no authoritative spike solution snapshot. Reload its ratios from the database before publishing.")
        ratio = pin["ratio"]
        row = parse_canonical(ratio["canonical_row"], ratio["row_hash"])
        if (row.get("Fraction ID") != fid or ratio["lab_id"] != scope["lab_id"]
                or row.get("Spike Version UID") != pin["spike"]["id"]
                or pin["parent_id"] != (pin.get("parent") or {}).get("id")):
            raise ValueError("Saved database provenance does not match its fraction or parent.")
        if pin.get("parent"):
            parse_canonical(pin["parent"]["canonical_results"])


def _verify_inputs(session, fid, pin, scope):
    """Rebuild the normalized input from immutable canonical text on each preview.

    A manually edited project cannot change the CSV and its cached snapshot
    together while continuing to claim the original ratio row hash.
    """
    from idtims_app.services import Session
    original = parse_canonical(pin["ratio"]["canonical_row"], pin["ratio"]["row_hash"])
    row = _database_row(pin, scope)
    columns = list(row)
    stream = io.StringIO()
    writer = csv.DictWriter(stream, columns)
    writer.writeheader()
    writer.writerow(row)
    expected = Session()
    expected.table = read_fractions(io.StringIO(stream.getvalue()))
    expected.table.database_registry = session.table.database_registry
    expected._ensure_columns()
    actual = row_snapshot(session, fid)
    used = clean(session.reduction.inputs_used.get(fid, {}))
    if actual != used:
        raise ValueError(f"{fid}: fraction inputs changed after calculation. Calculate again before publishing.")
    baseline = row_snapshot(expected, fid)
    # Columns carried by other fractions are empty in this row.
    editable = {k for k in USER_INPUT_COLUMNS if _blank(original.get(k))}
    overrides = session.database_reduction.get("input_overrides", {}).get(fid, {})
    for column, record in overrides.items():
        if (column != "Sample Weight (mg)" or record.get("explicit") is not True or
                record.get("database_row_value") != original.get(column) or
                record.get("value") != actual.get(column)):
            raise ValueError(f"{fid}: the explicit input override does not match this ratio row. Review the sample weight again.")
        editable.add(column)
    if any(actual.get(k) != baseline.get(k) for k in (actual.keys() | baseline.keys()) - editable):
        raise ValueError(f"{fid}: database inputs were edited. Reload the pinned ratio before publishing a date.")
    derived = {"Spike Type", "Fraction UID", "Database Server"}
    if _blank(original.get("Spike")):
        derived.add("Spike")
    return {k: {"value": value, "source": "database" if k in derived else
                "user" if k in editable else "database row" if k == "Sample Weight (mg)" else "row",
                **({"override": True, "database_row_value": overrides[k]["database_row_value"]}
                   if k in overrides else {})}
            for k, value in actual.items() if value is not None}


def previews(session, client):
    """Build complete immutable date drafts plus exact differences to parents."""
    provenance = session.database_reduction
    if not provenance or provenance["scope"] != client.scope:
        raise ValueError("Load measured ratios with this upbdb connection before publishing.")
    problems = input_problems(session)
    if problems:
        raise ValueError(format_input_problems(problems))
    if not session.reduction_current:
        raise ValueError("Calculate the current inputs and settings before publishing.")
    validate_provenance(provenance)
    settings = {**session.reduction.settings,
                "strict_covariance": session.reduction.strict,
                "th_corrected_dates": session.reduction.th_kind is not None,
                "th_corrected_ratios": session.review_th_shown()}
    import numpy
    import scipy
    from idtims_app.project import engine_fingerprint
    fingerprint = engine_fingerprint()
    engine_version = f"IDTIMS_UPbRPy/{__version__};numpy/{numpy.__version__};scipy/{scipy.__version__};source/{fingerprint}"
    drafts = []
    for result in session.reduction.results:
        fid = result.fraction_id
        if not result.reduced or not session.is_included(fid):
            continue
        pin = provenance["pins"].get(fid)
        if not pin:
            raise ValueError(f"{fid}: database inputs were edited. Reload the pinned ratio before publishing a date.")
        verify_spike_source(pin["spike"])
        fraction_inputs = _verify_inputs(session, fid, pin, provenance["scope"])
        if not session.table.database_spike_confirmed(fid):
            raise ValueError(f"{fid}: confirm the database spike on the Tracer step first.")
        settings_text = canonical({**settings, "database_spike_confirmed": True,
            "no_oxide_correction_confirmed": fid in session.table.no_oxide_confirmed,
            "fraction_inputs": fraction_inputs,
            "database_spike_solution": {k: pin["solution"][k] for k in ("id", "registry_id", "spike_type")}})
        _verify_spike(session.table._row(fid), pin["spike"], session.table.database_registry)
        grain = result.grain
        constants_used = {**session.reduction.constants_used,
            "grain_bindings": {k: clean(v) for k, v in vars(grain).items()
                               if k.startswith("lambda_") or k == "common_U238_U235"}}
        if grain.spike_key != session.table._row(fid)["Spike Solution"]:
            raise ValueError(f"{fid}: the reduction did not use the pinned database spike.")
        values = {**{k: None for k in REQUIRED_RESULTS},
                  **clean(full_table([grain]).iloc[0].to_dict()),
                  **clean(bsu_table([grain], th_corrected_dates=settings["th_corrected_dates"],
                                   th_corrected_ratios=settings["th_corrected_ratios"]).iloc[0].to_dict())}
        warnings = list(dict.fromkeys([*pin["ratio"].get("warnings", []), *result.quality,
                                      *getattr(grain, "uncertainty_assumptions", [])]))
        if pin["spike"]["status"] != "current":
            warnings.append(f"The pinned database spike version is {pin['spike']['status']}.")
        body = revision_body(dict(lab_id=client.lab_id, fraction_id=pin["ratio"]["fraction_id"],
            parent_id=pin["parent_id"], author_id=client.author_id,
            engine_version=engine_version, warnings=warnings,
            ratio_revision_id=pin["ratio"]["id"], row_hash=pin["ratio"]["row_hash"],
            spike_version_id=pin["spike"]["id"], spike_hash=pin["spike"]["content_sha256"],
            constants_version=f"IDTIMS_UPbRPy/{__version__}/constants",
            constants_hash=sha256(canonical(constants_used)), settings_canonical_json=settings_text,
            settings_hash=sha256(settings_text),
            diagnostic_substitutions=[{"message": s} for s in result.substitutions],
            canonical_results=canonical(values)))
        old = parse_canonical(pin["parent"]["canonical_results"]) if pin["parent"] else {}
        changes = {k: {"parent": old.get(k), "new": values.get(k),
                       "difference": values[k]-old[k] if isinstance(values.get(k), (int, float))
                           and isinstance(old.get(k), (int, float)) else None}
                   for k in sorted(old.keys() | values.keys()) if old.get(k) != values.get(k)}
        unchanged = matching_date(body, (pin.get("parent"), pin.get("latest")))
        drafts.append({"name": fid, "body": body, "changes": changes,
                       "unchanged_revision": copy.deepcopy(unchanged),
                       "message": "nothing changed" if unchanged else "Ready to publish",
                       "fraction_inputs": fraction_inputs,
                       "expected_current_id": pin["parent_id"],
                       "spike_verification": copy.deepcopy(pin["spike"]),
                       "revision_state": pin.get("revision_state", {})})
    return drafts


def atomic_write(path, value, *, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass  # another process already persisted this revision/intent
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Outbox:
    """One atomically written item per revision and publication intent.

    Tokens are never stored. Finished items stay as local receipts. An account
    can only replay its own scope. Conflicts remain visible until re-reviewed.
    """
    def __init__(self, directory):
        self.directory = Path(directory)

    def enqueue(self, client, drafts, *, make_current=False):
        paths = []
        scope = self.directory / sha256(canonical(client.scope))
        for draft in drafts:
            body = draft["body"]
            suffix = "current" if make_current else "draft"
            path = scope / f"{body['revision_hash']}-{suffix}.json"
            if not path.exists():
                atomic_write(path, {"scope": client.scope, "draft": draft,
                    "make_current": make_current, "pointer_key": str(uuid4()),
                    "state": "pending", "revision": None, "error": None}, exclusive=True)
            paths.append(path)
        return paths

    def replay(self, client, paths=None):
        scope = self.directory / sha256(canonical(client.scope))
        paths = list(paths) if paths is not None else sorted(scope.glob("*.json"))
        items = [(Path(path), json.loads(Path(path).read_text(encoding="utf-8"))) for path in paths]
        if any(item["scope"] != client.scope for path, item in items):
            raise ValueError("Outbox item belongs to another server or account.")
        pending = [item["draft"]["body"] for path, item in items
                   if item["state"] not in {"done", "conflict", "rejected"} and not item["revision"]]
        unchanged, lookup_error = {}, None
        try:
            unchanged = client.unchanged_dates(pending)
        except (OfflineError, APIError, ValueError) as exc:
            lookup_error = exc
        outcomes, created = [], {}
        for path, item in items:
            if item["state"] in {"done", "conflict", "rejected"}:
                if item["state"] == "done":
                    item.update(nothing_changed=True, message="nothing changed")
                outcomes.append(item)
                continue
            try:
                proof = item["draft"].get("spike_verification", {})
                verify_spike_source(proof)
                body = item["draft"]["body"]
                if revision_body(body)["revision_hash"] != body.get("revision_hash"):
                    raise ValueError("Date revision hash changed; rebuild and preview it.")
                if proof.get("id") != body["spike_version_id"] or proof.get("content_sha256") != body["spike_hash"]:
                    raise ValueError("The queued date does not match its verified spike. Reload and preview before publishing.")
                settings = parse_canonical(body["settings_canonical_json"], body["settings_hash"])
                inputs = settings.get("fraction_inputs")
                solution = settings.get("database_spike_solution", {})
                if (not isinstance(inputs, dict) or not inputs or
                        inputs != item["draft"].get("fraction_inputs") or
                        solution.get("id") != proof.get("solution_id") or
                        inputs.get("Spike Type") != {"value": solution.get("spike_type"), "source": "database"}):
                    raise ValueError("This queued date has no verified fraction-input record. Reload the database inputs and preview again before publishing.")
                if not item["revision"]:
                    if lookup_error is not None:
                        raise lookup_error
                    existing = unchanged.get(body["revision_hash"]) or matching_date(body, created.get(body["fraction_id"], []))
                    if existing is not None:
                        item.update(state="done", revision=existing, nothing_changed=True,
                                    message="nothing changed", error=None)
                        atomic_write(path, item)
                        outcomes.append(item)
                        continue  # a no-op never moves current, including a matching latest draft
                    item["revision"] = client.create_date(item["draft"]["body"])
                    created.setdefault(body["fraction_id"], []).append(item["revision"])
                    item["state"] = "draft"
                    atomic_write(path, item)
                if item["make_current"]:
                    client.set_current(item["draft"]["body"]["fraction_id"], item["revision"],
                        expected_current_id=item["draft"]["expected_current_id"],
                        idempotency_key=item["pointer_key"])
                item.update(state="done", error=None)
            except OfflineError as exc:
                item["error"] = str(exc)
                atomic_write(path, item)
                outcomes.append(item)
                break  # stop the batch, keeping the remainder pending
            except ValueError as exc:
                item.update(state="rejected", error=str(exc))
            except APIError as exc:
                item.update(state="conflict" if exc.status == 409 else "rejected", error=str(exc))
                if exc.status >= 500 or exc.status in {401, 403, 429}:
                    item["state"] = "pending" if not item["revision"] else "draft"
            atomic_write(path, item)
            outcomes.append(item)
        return outcomes


def reduce_and_publish(client, *, sample_id=None, batch_id=None,
                       accept_database_spike=False, dry_run=False, make_current=False,
                       settings=None, confirm_no_oxide=False, outbox=None, fraction_inputs=None):
    """Supervisor/notebook entry point. Dry-run performs no server writes."""
    if not accept_database_spike:
        raise ValueError("Pass --accept-database-spike to explicitly confirm the database calibration.")
    session = load_current(client, **{k: v for k, v in dict(sample_id=sample_id, batch_id=batch_id).items() if v})
    if settings is not None:
        session.settings = settings
        session.set_strict_covariance(settings.strict_covariance)
        session.settings_edited()
        if session.table is not None:
            session.table.enable_database_spikes(session.settings.spike_version)
    apply_fraction_inputs(session, fraction_inputs)
    if session.table is not None:
        session.confirm_all("unconfirmed_database_spike")
        if confirm_no_oxide:
            session.confirm_all("missing_oxide")
        problems = input_problems(session)
        if problems:
            return {"preview": [], "skipped": session.database_reduction["skipped"],
                    "missing_inputs": problems, "not_reduced": [],
                    "dry_run": dry_run, "publication": []}
        session.reduce()
    drafts = previews(session, client) if session.table is not None else []
    result = {"preview": drafts, "missing_inputs": [], "skipped": session.database_reduction["skipped"],
              "not_reduced": [{"name": r.fraction_id, "reason": r.reason}
                              for r in session.reduction.results if not r.reduced] if session.reduction else [],
              "dry_run": dry_run, "publication": []}
    if not dry_run:
        if outbox is None:
            raise ValueError("Choose a durable outbox directory before publishing.")
        paths = outbox.enqueue(client, drafts, make_current=make_current)
        result["publication"] = outbox.replay(client, paths)
    return result
