"""Pinned measured Pb compositions and the contract D.2 multivariate mean.

Only NumPy/SciPy are used: this engine has no dependency on UPbRPy or upbdb.
All covariance matrices are absolute 1-sigma, ordered (206/204, 207/204, 208/204).
"""
from __future__ import annotations

import copy
from functools import lru_cache
import json
import math
import re
from uuid import UUID

import numpy as np
from scipy.optimize import minimize_scalar


def composition(value):
    """Validate and return positive ratios and a symmetric positive definite cov."""
    try:
        raw = [value[k] for k in ("r64", "r74", "r84")]
        if any(isinstance(v, (bool, str)) for v in raw):
            raise ValueError
        r = np.asarray(raw, dtype=float)
        cov = np.asarray(value["cov"])
        if cov.dtype.kind not in "iuf":
            raise ValueError
        cov = cov.astype(float)
        if (r.shape != (3,) or not np.all(np.isfinite(r)) or np.any(r <= 0)
                or cov.shape != (3, 3) or not np.all(np.isfinite(cov))
                or not np.allclose(cov, cov.T, rtol=1e-12, atol=0)):
            raise ValueError
        np.linalg.cholesky(cov)
    except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
        raise ValueError("Measured Pb needs positive finite r64/r74/r84 and a symmetric positive definite 3 × 3 covariance.") from None
    return r, cov


def combine_multivariate(values, covariances):
    """Contract D.2 mean, absolute covariance, relative dispersion, and MSWD.

    At fixed omega the generalized weighted mean is iterated to self consistency
    in diag(mu). The Gaussian likelihood (including log determinants) is then
    minimized in one bounded dimension, explicitly considering omega = 0.
    MSWD always uses analytical covariances, with p*(n-1) degrees of freedom.
    Columns are scaled internally to avoid isotope-dependent conditioning.
    """
    x, cov = np.asarray(values, dtype=float), np.asarray(covariances, dtype=float)
    if (x.ndim != 2 or not x.size or cov.shape != (len(x), x.shape[1], x.shape[1])
            or not np.all(np.isfinite(x)) or np.any(x <= 0)
            or not np.all(np.isfinite(cov))
            or not np.allclose(cov, cov.transpose(0, 2, 1), rtol=1e-12, atol=0)):
        raise ValueError("Expected positive finite vectors and symmetric covariance matrices.")
    try:
        np.linalg.cholesky(cov)
    except np.linalg.LinAlgError:
        raise ValueError("Composition covariance must be positive definite.") from None
    n, p = x.shape
    if n == 1:
        return dict(mean=x[0].tolist(), cov=cov[0].tolist(), n=1,
                    mswd=None, overdispersion_rel=0.0)
    scale = x.mean(axis=0)
    y, matrices = x / scale, cov / np.outer(scale, scale)

    def at(omega):
        mu = y.mean(axis=0)
        for _ in range(1000):
            total = matrices + np.diag((omega * mu)**2)
            weights = np.linalg.inv(total)
            uncertainty = np.linalg.inv(weights.sum(axis=0))
            next_mu = uncertainty @ np.einsum("nij,nj->i", weights, y)
            if np.max(np.abs(next_mu - mu)) <= 1e-12 * max(1., np.max(np.abs(mu))):
                mu = next_mu
                break
            mu = next_mu
        else:
            raise ValueError("Measured Pb mean did not converge; review the selected compositions.")
        total = matrices + np.diag((omega * mu)**2)
        weights = np.linalg.inv(total)
        delta = y - mu
        chi = float(np.einsum("ni,nij,nj->", delta, weights, delta))
        likelihood = float(np.linalg.slogdet(total)[1].sum() + chi)
        return likelihood, mu, np.linalg.inv(weights.sum(axis=0)), chi

    zero = at(0.)
    upper = max(0.01, float(np.max(np.std(y, axis=0))) * 4.)
    while at(upper)[0] < at(upper / 2)[0]:
        upper *= 2
        if upper > 1e6:
            raise ValueError("Unable to bound measured Pb overdispersion.")
    optimum = minimize_scalar(lambda w: at(w)[0], bounds=(0., upper), method="bounded",
                              options={"xatol": 1e-12})
    if not optimum.success:
        raise ValueError("Unable to resolve measured Pb overdispersion.")
    omega = float(optimum.x) if optimum.fun < zero[0] - 1e-10 else 0.
    _, mu, uncertainty, _ = at(omega)
    return dict(mean=(mu * scale).tolist(), cov=(uncertainty * np.outer(scale, scale)).tolist(),
                n=n, mswd=zero[3] / (p * (n - 1)), overdispersion_rel=omega)


def derived(r, cov):
    """Derived ratios and absolute 1-sigma uncertainties, by linear propagation."""
    a, b, c = r
    g76, g68 = np.array([-b/a**2, 1/a, 0.]), np.array([1/c, 0., -a/c**2])
    return dict(r76=float(b/a), r76_1s=math.sqrt(float(g76 @ cov @ g76)),
                r68=float(a/c), r68_1s=math.sqrt(float(g68 @ cov @ g68)))


@lru_cache(maxsize=64)
def _combined(serialized):
    records = json.loads(serialized)
    arrays = [composition(record) for record in records]
    return combine_multivariate([r for r, c in arrays], [c for r, c in arrays])


def _record_mean(records):
    return copy.deepcopy(_combined(json.dumps(
        [{k: r[k] for k in ("r64", "r74", "r84", "cov")} for r in records],
        sort_keys=True, allow_nan=False)))


def pin_records(records, extra_rel_1s_pct=0.):
    """Copy immutable record snapshots and resolve a single or weighted mean pin."""
    if not records:
        raise ValueError("Select at least one measured Pb composition.")
    snapshots = [{k: copy.deepcopy(record[k]) for k in
                  ("revision_id", "content_hash", "label", "sample_id", "r64", "r74", "r84", "cov")}
                 for record in records]
    result = _record_mean(snapshots)
    r, cov = np.array(result.pop("mean")), np.array(result["cov"])
    resolved = dict(zip(("r64", "r74", "r84"), r.tolist()))
    resolved.update(result, **derived(r, cov),
                    overdispersion_76=float(math.sqrt(2) * r[1]/r[0] * result["overdispersion_rel"]))
    pin = dict(source="measured", records=snapshots,
               combine="single" if len(snapshots) == 1 else "weighted_mean",
               resolved=resolved, extra_rel_1s_pct=extra_rel_1s_pct)
    validate_pin(pin)
    return pin


def validate_pin(pin):
    """Reject incomplete or malformed pins without contacting any service."""
    if not isinstance(pin, dict) or pin.get("source") != "measured":
        raise ValueError("Measured Pb must contain a pinned measured composition.")
    records = pin.get("records")
    if not isinstance(records, list) or not records:
        raise ValueError("Select at least one measured Pb composition.")
    seen = set()
    for record in records:
        composition(record)
        try:
            UUID(record["revision_id"])
            UUID(record["sample_id"])
            if (not re.fullmatch(r"[0-9a-f]{64}", record["content_hash"])
                    or not isinstance(record["label"], str) or not record["label"].strip()
                    or record["revision_id"] in seen):
                raise ValueError
            seen.add(record["revision_id"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("Measured Pb records need unique revision UUIDs, sample UUIDs, SHA-256 hashes and labels.") from None
    if pin.get("combine") != ("single" if len(records) == 1 else "weighted_mean"):
        raise ValueError("Measured Pb combine must match the number of pinned records.")
    resolved = pin.get("resolved")
    r, cov = composition(resolved)
    if type(resolved.get("n")) is not int or resolved["n"] != len(records):
        raise ValueError("Measured Pb resolved count must match its records.")
    for key in ("overdispersion_rel", "overdispersion_76"):
        v = resolved.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f"Measured Pb {key} must be finite and nonnegative.")
    mswd = resolved.get("mswd")
    if (len(records) == 1 and (mswd is not None or resolved["overdispersion_rel"] != 0)
            or len(records) > 1 and (isinstance(mswd, bool) or not isinstance(mswd, (int, float))
                                    or not math.isfinite(mswd) or mswd < 0)):
        raise ValueError("Measured Pb MSWD must be null for one record, otherwise finite and nonnegative.")
    for key, expected in derived(r, cov).items():
        if not isinstance(resolved.get(key), (int, float)) or not math.isclose(resolved[key], expected, rel_tol=1e-9, abs_tol=1e-15):
            raise ValueError(f"Measured Pb resolved {key} is inconsistent with its covariance.")
    if len(records) == 1:
        rr, cc = composition(records[0])
        if not np.array_equal(r, rr) or not np.array_equal(cov, cc):
            raise ValueError("A single measured Pb pin must preserve the record's values and covariance.")
    else:
        expected = _record_mean(records)
        if (not np.allclose(r, expected["mean"], rtol=1e-9, atol=0)
                or not np.allclose(cov, expected["cov"], rtol=1e-8, atol=1e-20)
                or not math.isclose(resolved["overdispersion_rel"], expected["overdispersion_rel"], rel_tol=1e-8, abs_tol=1e-12)
                or not math.isclose(mswd, expected["mswd"], rel_tol=1e-8, abs_tol=1e-12)):
            raise ValueError("Measured Pb resolved values do not match its pinned records.")
    if not math.isclose(resolved["overdispersion_76"], math.sqrt(2) * r[1]/r[0] * resolved["overdispersion_rel"], rel_tol=1e-9, abs_tol=1e-15):
        raise ValueError("Measured Pb 207/206 overdispersion is inconsistent with its relative dispersion.")
    extra = pin.get("extra_rel_1s_pct", 0.)
    if isinstance(extra, bool) or not isinstance(extra, (int, float)) or not math.isfinite(extra) or extra < 0:
        raise ValueError("Extra measured Pb uncertainty (%) must be finite and nonnegative.")
    with np.errstate(over="ignore", invalid="ignore"):
        effective = cov + np.diag((r * (extra / 100))**2)
    if not np.all(np.isfinite(effective)):
        raise ValueError("Extra measured Pb uncertainty (%) is too large to propagate.")
