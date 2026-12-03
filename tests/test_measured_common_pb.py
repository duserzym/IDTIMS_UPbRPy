"""Scientific, immutable-pin and exact legacy-output regression tests."""
import copy
import hashlib
import json
import math
from pathlib import Path
import warnings

import numpy as np
import pandas as pd
import pytest

from IDTIMS_UPbRPy import load_grains
from IDTIMS_UPbRPy.common_pb import combine_multivariate, pin_records, validate_pin
from IDTIMS_UPbRPy.settings import CommonPb, ReductionSettings
from common_pb_support import record

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("model", ["explicit", "stacey_kramers"])
def test_exact_prechange_settings_and_dates(model):
    baseline = json.loads((ROOT / "tests/data/measured_common_pb_legacy_baseline.json").read_text())[model]
    settings = ReductionSettings.from_dict(json.loads(baseline["settings_json"]))
    text = json.dumps(settings.to_dict(), sort_keys=True, separators=(",", ":"))
    assert text == baseline["settings_json"]
    assert hashlib.sha256(text.encode()).hexdigest() == baseline["settings_sha256"]
    assert settings.common_pb.rho_7484_c == 0.
    args, kw = settings.load_grains_arguments()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        grains = load_grains(pd.read_csv(ROOT / "examples/synthetic_zircon_CA-ID-TIMS.csv"), *args, **kw)
    assert len(grains) == 12
    for grain in grains:
        for key, expected in baseline["dates"][str(grain.id)].items():
            value = getattr(grain, key)
            assert value == expected or math.isnan(value) and math.isnan(expected), key


def test_measured_pin_roundtrip_and_all_correlations_with_extra():
    item = record()
    common = CommonPb.from_pin(pin_records([item], extra_rel_1s_pct=.3))
    settings = ReductionSettings(common_pb=common)
    encoded = json.dumps(settings.to_dict(), sort_keys=True)
    restored = ReductionSettings.from_dict(json.loads(encoded))
    assert json.dumps(restored.to_dict(), sort_keys=True) == encoded
    assert not restored.problems()
    item["r64"] = 100.  # records are copied, never shared with a mutable catalogue
    assert common.ratios() == (18., 15.5, 38.)
    pbc = restored.common_pb.as_dict()
    assert pbc == restored.common_pb.ratios(with_uncertainty=True)
    r = np.array(common.ratios())
    cov = np.array(common.resolved["cov"]) + np.diag((r * .003)**2)
    std = np.sqrt(np.diag(cov))
    np.testing.assert_allclose([pbc[k] for k in ("R64c_std_rel", "R74c_std_rel", "R84c_std_rel")], std/r*100)
    for i, j, name in [(0, 1, "rho_6474_c"), (0, 2, "rho_6484_c"), (1, 2, "rho_7484_c")]:
        assert pbc[name] == pytest.approx(cov[i, j]/std[i]/std[j])


@pytest.mark.parametrize("mutation", [
    lambda p: p["resolved"].update(cov=[[1, 2, 0], [0, 1, 0], [0, 0, 1]]),
    lambda p: p["records"][0].update(content_hash="bad"),
    lambda p: p.update(extra_rel_1s_pct=-1.),
    lambda p: p.update(extra_rel_1s_pct=1e308),
    lambda p: p.update(combine="weighted_mean"),
    lambda p: p["resolved"].update(n=2),
    lambda p: p["resolved"].update(r76=1.),
    lambda p: p["resolved"].update(r64=19.),
    lambda p: p["records"][0].update(revision_id="bad"),
    lambda p: p["resolved"].update(overdispersion_rel=float("nan")),
    lambda p: p["resolved"].update(mswd=1.),
])
def test_invalid_pins_are_readable_problems(mutation):
    common = CommonPb.from_pin(pin_records([record()]))
    pin = common.pinned()
    mutation(pin)
    common = CommonPb(model="measured", **pin)
    assert common.problems()


def test_single_and_identical_multivariate_means():
    item = record()
    x, cov = np.array([item[k] for k in ("r64", "r74", "r84")]), np.array(item["cov"])
    one = combine_multivariate([x], [cov])
    assert one["mean"] == x.tolist() and one["cov"] == cov.tolist()
    assert one["overdispersion_rel"] == 0 and one["mswd"] is None
    mean = combine_multivariate([x, x, x], [cov, cov, cov])
    np.testing.assert_allclose(mean["mean"], x, rtol=1e-14)
    np.testing.assert_allclose(mean["cov"], cov/3, rtol=1e-14)
    assert mean["overdispersion_rel"] == 0 and mean["mswd"] < 1e-20


@pytest.mark.parametrize("p", [1, 3])
def test_relative_overdispersion_has_analytic_homoscedastic_solution(p):
    mu = np.array([18., 15.5, 38.])[:p]
    x = mu * np.array([.9, 1., 1.1])[:, None]
    cov = np.diag((mu * .001)**2)
    result = combine_multivariate(x, [cov] * 3)
    expected_omega = np.sqrt(.02/3 - .001**2)
    np.testing.assert_allclose(result["mean"], mu, rtol=1e-12)
    assert result["overdispersion_rel"] == pytest.approx(expected_omega, rel=1e-6)
    np.testing.assert_allclose(result["cov"], np.diag(mu**2 * (.02/3) / 3), rtol=1e-6)
    assert result["mswd"] == pytest.approx(.02 / (2 * .001**2))


def test_fixed_effects_generalized_weights_and_permutation_invariance():
    x = np.array([[18., 15.5, 38.], [18.0001, 15.5001, 37.9999]])
    c1, c2 = np.array(record()["cov"]), np.array(record()["cov"]) * 2
    w1, w2 = np.linalg.inv(c1), np.linalg.inv(c2)
    covariance = np.linalg.inv(w1+w2)
    expected = covariance @ (w1 @ x[0] + w2 @ x[1])
    result = combine_multivariate(x, [c1, c2])
    reverse = combine_multivariate(x[::-1], [c2, c1])
    assert result["overdispersion_rel"] == 0
    np.testing.assert_allclose(result["mean"], expected, rtol=1e-13)
    np.testing.assert_allclose(result["cov"], covariance, rtol=1e-13)
    np.testing.assert_allclose(result["mean"], reverse["mean"], rtol=1e-13)


@pytest.mark.parametrize("cov", [[[1, 2], [0, 1]], [[1, 2], [2, 1]], [[1, 0], [0, float("nan")]]])
def test_invalid_multivariate_covariance(cov):
    with pytest.raises(ValueError):
        combine_multivariate([[1, 2]], [cov])


def reduce_measured(common, blank=1.):
    settings = ReductionSettings.from_dict(json.loads((ROOT / "examples/synthetic_settings.json").read_text()))
    settings.common_pb = common
    settings.lab_blanks.Pb_blank_total = blank
    settings.strict_covariance = False
    args, kw = settings.load_grains_arguments()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return load_grains(pd.read_csv(ROOT / "examples/synthetic_zircon_CA-ID-TIMS.csv").iloc[:1], *args, **kw)[0]


def test_full_covariance_transforms_into_joint_primitives_and_partition():
    common = CommonPb.from_pin(pin_records([record()]))
    grain = reduce_measured(common)
    assert grain.Pb204c > 0
    original = np.array(common.resolved["cov"])
    a, b, _ = common.ratios()
    jacobian = np.array([[1., 0., 0.], [-b/a**2, 1/a, 0.], [0., 0., 1.]])
    indices = [grain.input_covariance_names.index(k) for k in ("R64c", "R76c", "R84c")]
    np.testing.assert_allclose(grain.input_covariance[np.ix_(indices, indices)], jacobian @ original @ jacobian.T,
                               rtol=1e-13, atol=1e-20)
    other = reduce_measured(CommonPb.from_pin(pin_records([record(offset=1.)])))
    for isotope in (204, 206, 207, 208):
        assert getattr(grain, f"Pb{isotope}b") == getattr(other, f"Pb{isotope}b")
    for isotope, ratio in [(206, 18.), (207, 15.5), (208, 38.)]:
        assert getattr(grain, f"Pb{isotope}c") == pytest.approx(grain.Pb204c * ratio)
    # If all common Pb fits within the blank, measured composition has no effect.
    all_blank = reduce_measured(common, blank=10000.)
    changed = reduce_measured(CommonPb.from_pin(pin_records([record(offset=1.)])) , blank=10000.)
    assert all_blank.Pb204c == changed.Pb204c == 0
    assert all_blank.t68 == changed.t68
    assert all_blank.t68_std == changed.t68_std


def test_explicit_third_correlation_is_propagated_and_serialized():
    common = CommonPb(R64c=18., R74c=15.5, R84c=38., R64c_std_rel=.1,
                      R74c_std_rel=.1, R84c_std_rel=.1, rho_7484_c=.3)
    assert common.serialized()["rho_7484_c"] == .3
    grain = reduce_measured(common)
    i, j = [grain.input_covariance_names.index(k) for k in ("R76c", "R84c")]
    assert grain.input_covariance[i, j] == pytest.approx(.3 * grain.R74c_std * grain.R84c_std / grain.R64c)


def test_measured_zero_third_correlation_still_uses_complete_covariance():
    item = record()
    item["cov"][1][2] = item["cov"][2][1] = 0.
    common = CommonPb.from_pin(pin_records([item]))
    grain = reduce_measured(common)
    i, j = [grain.input_covariance_names.index(k) for k in ("R76c", "R84c")]
    expected = -grain.R74c * item["cov"][0][2] / grain.R64c**2
    assert grain.input_covariance[i, j] == pytest.approx(expected)


def test_weighted_pin_cannot_claim_a_different_resolved_mean():
    pin = pin_records([record(), record(2, offset=.2)])
    pin["resolved"]["r64"] += .1
    from IDTIMS_UPbRPy.common_pb import composition, derived
    r, cov = composition(pin["resolved"])
    pin["resolved"].update(derived(r, cov))
    with pytest.raises(ValueError, match="do not match"):
        validate_pin(pin)


def test_invalid_explicit_three_ratio_correlation_is_an_inline_problem():
    common = CommonPb(R64c=18., R74c=15.5, R84c=38., rho_6474_c=.9,
                      rho_6484_c=.9, rho_7484_c=-.9)
    assert any("positive semidefinite" in p for p in common.problems())
