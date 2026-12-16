"""Mathematical regression cases adapted from filament (MIT), synthetic only."""
import numpy as np
from numpy.testing import assert_allclose
from types import SimpleNamespace
import pytest
from pbcomp_support import forward, six, spike_dict
from IDTIMS_UPbRPy.pbcomp import load_spike, reduce_pair
from IDTIMS_UPbRPy.pbcomp._common import INPUT_RATIOS
from IDTIMS_UPbRPy.pbcomp.combine import combine
from IDTIMS_UPbRPy.pbcomp.inversion import invert, epsilon
from IDTIMS_UPbRPy.pbcomp.uncertainty import covariance_from_se, exponential_jacobians, propagate


def test_exponential_forward_inversion_and_quirks():
    T, M, U, N = forward()
    result = invert(T, M, U)
    assert_allclose(result.ratios[:3], N, rtol=1e-12)
    # The nonlinear solve amplifies BLAS roundoff (~1.5e-13 in beta).
    # This absolute floor is far below the precision of the synthetic inputs.
    assert_allclose([result.lambda_, result.alpha, result.beta], [.6, -.2, -.15], rtol=1e-12, atol=2e-13)
    # Check the seven exact normalized-abundance quotient forms.
    s = np.r_[1., result.N]/(1+sum(result.N))
    assert np.array_equal(result.ratios, [s[1]/s[0], s[2]/s[0], s[3]/s[0], s[0]/s[1], s[2]/s[1], s[3]/s[1], s[3]/s[2]])
    e = result.eU_linear
    expected = [*(U[:3]*(1+np.array([2, 3, 4])*e)), 1/U[0]*(1-2*e),
                1/U[5]*(1+e), 1/U[3]*(1+2*e), 1/U[4]*(1+e)]
    assert np.array_equal(result.linear_ratios, expected)
    legacy = invert(T, M, U, legacy_epsilon_mass=True)
    assert np.array_equal(result.ratios, legacy.ratios)
    assert legacy.eU == epsilon(result.alpha, legacy_epsilon_mass=True)
    assert legacy.eU != result.eU

def test_inversion_nonconvergence_and_lambda_errors():
    T, M, U, _ = forward()
    with pytest.raises(ValueError, match="did not converge"):
        invert(T, M, U, max_iterations=0)
    T, M, U, _ = forward(lam=-.2)
    with pytest.raises(ValueError, match="0 < lambda < 1"):
        invert(T, M, U)
    with pytest.raises(ValueError, match="inversion failed"):
        invert([1, 1, 1], [1, 1, 1], [1]*6)

def _uncertainty_case():
    T, M, U, N = forward()
    spike = load_spike(spike_dict())
    errors = np.array([.01, .01, .01, np.sqrt(2)*.01, np.sqrt(2)*.01, np.sqrt(2)*.01])
    solution = invert(T, M, U)
    return T, M, U, N, spike, errors, solution

def test_covariance_formula_and_schemes_agree():
    T, M, U, _, spike, errors, solution = _uncertainty_case()
    V = covariance_from_se(U[:3], errors)
    assert_allclose(V, np.diag((U[:3]*.0001)**2), atol=1e-20)
    result = propagate(T, M, U, spike.se_pct, errors, errors, solution)
    np.testing.assert_array_equal(result.Vu, result.Vu.T)
    np.testing.assert_array_equal(result.VN, result.VN.T)
    assert np.all(np.linalg.eigvalsh(result.Vu) > 0)
    assert_allclose(result.hamelin_sigma2, result.exponential_sigma2, rtol=.02)
    exponential = propagate(T, M, U, spike.se_pct, errors, errors, solution, scheme="rudge_exponential")
    assert np.array_equal(exponential.sigma2, exponential.exponential_sigma2)
    assert np.array_equal(result.sigma2, result.hamelin_sigma2)
    assert not np.array_equal(result.sigma2, exponential.sigma2)

def test_exponential_jacobians_finite_difference():
    T, M, U, _, _, _, solution = _uncertainty_case()
    analytic = exponential_jacobians(T, M, U[:3], solution)
    for which in range(3):
        numeric = np.zeros((3, 3))
        for column in range(3):
            args = [T.copy(), M.copy(), U[:3].copy()]
            # This scale balances the ill-conditioned alpha solution's rounding
            # against central-difference truncation; all ratios remain invented.
            step = args[which][column]*2e-5
            args[which][column] += step
            plus = invert(args[0], args[1], six(args[2])).N
            args[which][column] -= 2*step
            minus = invert(args[0], args[1], six(args[2])).N
            numeric[:, column] = (plus-minus)/(2*step)
        assert_allclose(analytic[which], numeric, rtol=1e-6, atol=1e-8)

def test_spike_missing_and_unknown_uncertainties():
    data = spike_dict()
    ratios = data["spike"]["versions"][0]["ratios"]
    del ratios[INPUT_RATIOS[-1]]
    with pytest.raises(ValueError, match="206Pb/207Pb"):
        load_spike(data)
    data = spike_dict()
    del data["spike"]["versions"][0]["ratios"][INPUT_RATIOS[0]]["uncertainty"]
    with pytest.raises(ValueError, match="uncertainty"):
        load_spike(data)
    data = spike_dict()
    data["spike"]["versions"][0]["ratios"][INPUT_RATIOS[0]]["uncertainty_type"] = "unknown"
    with pytest.raises(ValueError, match="unsupported"):
        load_spike(data)

def test_combine_identical_half_covariance_and_inflation():
    x, V = np.array([17.5, 15.5, 37.5]), np.diag([.01, .02, .03])
    result = SimpleNamespace(ratios=x, covariance=V)
    identical = combine([result, result])
    assert_allclose(identical.value, x, rtol=1e-15)
    assert_allclose(identical.covariance, V/2)
    assert identical.MSWD < 1e-20 and not identical.inflated
    second = SimpleNamespace(ratios=x+1, covariance=V)
    ordinary = combine([result, second], inflate=False)
    inflated = combine([result, second])
    assert inflated.inflated and inflated.MSWD > 1
    assert inflated.overdispersion_rel > 0
    assert np.all(np.diag(inflated.covariance) > np.diag(ordinary.covariance))
    assert not np.allclose(inflated.covariance, ordinary.covariance*inflated.MSWD)
    assert combine([result]).MSWD is None
    with pytest.raises(ValueError, match="empty"):
        combine([])
    with pytest.raises(ValueError, match="positive definite"):
        combine([SimpleNamespace(ratios=x, covariance=-V)])

def test_hamelin_independent_reference_equations():
    T, M, U, _, spike, errors, solution = _uncertainty_case()
    VT = covariance_from_se(T, spike.se_pct)
    VM, VU = covariance_from_se(M, errors), covariance_from_se(U[:3], errors)
    # Repeat the documented recipe directly, independent of the engine's helpers.
    A = np.array([[M[i]-T[i], (i+2)*M[i], -(i+2)*U[i]] for i in range(3)])
    q, r, e = np.linalg.solve(A, U[:3]-M)
    u = np.array([U[0]*(1+2*e), U[1]*(1+3*e), U[2]*(1+4*e), 1/U[0]*(1-2*e),
                  1/U[5]*(1+e), 1/U[3]*(1+2*e), 1/U[4]*(1+e)])
    d = np.array([2., 3., 4.])
    S = np.diag(1+e*d)
    R = np.diag(1+q+d*r)
    C = q*q*VT+S@VU@S+R@VM@R
    B = np.linalg.solve(A, C)@np.linalg.inv(A).T
    h = d*U[:3]
    G = np.linalg.inv(A)[2, :]*(1+e*d)
    b = S@VU@G
    V = S@VU@S+B[2, 2]*np.outer(h, h)+np.outer(b, h)+np.outer(b, h).T
    a, b, c = np.sqrt(np.diag(V))
    fourth = a/u[0]*u[3]
    fifth = np.sqrt((b/u[1])**2+(a/u[0])**2-2*V[0, 1]/(u[1]*u[0]))*u[4]
    sixth = np.sqrt((c/u[2])**2+(a/u[0])**2-2*V[0, 2]/(u[2]*u[0]))*u[5]
    seventh = np.sqrt((c/u[2])**2+(b/u[1])**2-2*V[1, 2]/(u[2]*u[1]))*u[6]
    sigmas = np.array([a, b, c, fourth, fifth, sixth, seventh])
    cov1 = u[5]*u[4]*((sixth/u[5])**2+(fifth/u[4])**2-(seventh/u[6])**2)/2
    cov2 = u[4]*u[3]*((fifth/u[4])**2+(fourth/u[3])**2-(b/u[1])**2)/2
    rhos = [V[1, 0]/(b*a), V[2, 0]/(c*a), cov1/(fifth*sixth), cov2/(fourth*fifth)]
    result = propagate(T, M, U, spike.se_pct, errors, errors, solution)
    assert_allclose(result.Vu, V, rtol=1e-14)
    assert_allclose(result.sigma2, 2*sigmas, rtol=1e-14)
    assert_allclose(result.rhos, rhos, rtol=1e-14)


def test_frozen_filament_vectors_no_runtime_filament_import():
    import json
    from pathlib import Path
    fixture = json.loads((Path(__file__).parent/'data/pbcomp_filament_frozen.json').read_text())
    for case in fixture['cases']:
        inv = invert(case['T'], case['M'], case['U'], legacy_epsilon_mass=case['legacy'])
        unc = propagate(case['T'],case['M'],case['U'],case['spike_se_pct'],case['run_errors'],case['run_errors'],inv,scheme=case['scheme'])
        for k, expected in case['expected'].items():
            if k == 'uncertainty':
                for name, values in expected.items():
                    # Scale covariance tolerances to their own units; do not apply
                    # the dimensionless inversion floor to tiny uncertainties.
                    atol = 32*np.finfo(float).eps*np.max(np.abs(values))
                    assert_allclose(getattr(unc,name),values,rtol=1e-12,atol=atol)
            else:
                # Near-zero linear-solve residuals vary by a few ulps across BLAS.
                assert_allclose(getattr(inv,k),expected,rtol=1e-12,atol=2e-13)
    x,V = np.array([17.5,15.5,37.5]),np.diag([.01,.02,.03])
    for case in fixture['combine']:
        got=combine([SimpleNamespace(ratios=x,covariance=V),SimpleNamespace(ratios=x+1,covariance=V)],inflate=case['inflate']).to_dict()
        for k,v in case['expected'].items():
            assert_allclose(got[k],v,rtol=1e-12,atol=0)


def test_manually_constructed_upb_tracer_cannot_bypass_ds74_guard():
    from dataclasses import replace
    from pbcomp_support import ratio_body
    r=ratio_body();spike=replace(load_spike(spike_dict()),spike_type='535')
    with pytest.raises(ValueError,match='type 74'):
        reduce_pair(r['ic'],r['ds'],spike)
