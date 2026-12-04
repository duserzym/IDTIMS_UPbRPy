"""GLS composition means retaining common calibration errors between runs."""
import numpy as np
from scipy.optimize import minimize_scalar
from .combine import CombinedComposition
from ._common import DM, readonly
from .uncertainty import covariance_from_se, exponential_jacobians


def shared_spike_covariance(results):
    """Full block covariance: independent run errors and one shared spike version.

    Call only for the same explicitly confirmed version. Hamelin uses the exact
    derivative of its linear solve; Rudge uses the implicit analytic Jacobian.
    Duplicate measured runs must be removed before combining.
    """
    results = list(results)
    blocks = np.zeros((3*len(results), 3*len(results)))
    derivatives = []
    for i, r in enumerate(results):
        if r.spike.to_dict() != results[0].spike.to_dict():
            raise ValueError('Shared-spike combination requires one spike version.')
        blocks[3*i:3*i+3, 3*i:3*i+3] = r.covariance
        if r.parameters['scheme'] == 'hamelin_linear_2025':
            derivatives.append(np.outer(DM*r.ic.means[:3], r.inversion.q*np.linalg.inv(r.inversion.A)[2]))
        else:
            derivatives.append(exponential_jacobians(r.spike.values[:3], r.ds.means[:3], r.ic.means[:3], r.inversion)[0])
    VT = covariance_from_se(results[0].spike.values[:3], results[0].spike.se_pct)
    for i in range(len(results)):
        for j in range(i):
            cross = derivatives[i]@VT@derivatives[j].T
            blocks[3*i:3*i+3, 3*j:3*j+3] = cross
            blocks[3*j:3*j+3, 3*i:3*i+3] = cross.T
    return (blocks+blocks.T)/2


def combine_shared(results, *, inflate=True):
    results = list(results)
    if not results:
        raise ValueError('Cannot combine an empty result list.')
    C = shared_spike_covariance(results)
    n = len(results)
    if n == 1:
        return CombinedComposition(readonly(results[0].ratios[:3]), readonly(C), None, 1, False)
    try:
        np.linalg.cholesky(C)
    except np.linalg.LinAlgError as exc:
        raise ValueError('Shared-input covariance must be positive definite.') from exc
    x = np.array([r.ratios[:3] for r in results])
    H = np.tile(np.eye(3), (n, 1))
    anchor = x[0]
    offsets = (x-anchor).reshape(-1)

    def fit(omega):
        mu = anchor.copy()
        for _ in range(1000):
            V = C + np.diag(np.tile((omega*mu)**2, n))
            WH = np.linalg.solve(V, H)
            cov = np.linalg.inv(H.T@WH)
            updated = anchor + cov@WH.T@offsets
            if np.max(np.abs((updated-mu)/mu)) < 1e-13:
                mu = updated
                break
            mu = (mu+updated)/2
        else:
            raise ValueError('Shared-input mean did not converge.')
        residual = x.reshape(-1)-H@mu
        chi = float(residual@np.linalg.solve(V, residual))
        return float(np.linalg.slogdet(V)[1]+chi), mu, (cov+cov.T)/2, chi
    base = fit(0.)
    mswd = base[3]/(3*(n-1))
    omega, chosen = 0., base
    if inflate:
        scale = max(float(np.max(np.std(x, axis=0)/base[1])),
                    float(np.max(np.sqrt(np.diag(C)).reshape(n,3)/base[1])), 1e-12)
        upper = scale
        for _ in range(64):
            if fit(upper*2)[0] >= fit(upper)[0]:
                upper *= 2
                break
            upper *= 2
        else:
            raise ValueError('Could not bracket shared-input overdispersion.')
        optimum = minimize_scalar(lambda z: fit(z*scale)[0], bounds=(0,upper/scale), method='bounded',
                                  options={'xatol':1e-13})
        candidate = fit(optimum.x*scale)
        if candidate[0] < base[0]:
            omega, chosen = float(optimum.x*scale), candidate
    return CombinedComposition(readonly(chosen[1]), readonly(chosen[2]), mswd, n, omega > 0, omega)


def reported_combination(result):
    """Seven abundance quotients with absolute 2σ and correlated errors."""
    from types import SimpleNamespace
    from ._common import OUTPUT_RATIOS
    from .uncertainty import _exponential_errors
    a, b, c = result.value
    ratios = np.array([a, b, c, 1/a, b/a, c/a, c/b])
    sigma, rhos = _exponential_errors(result.covariance, SimpleNamespace(N=result.value, ratios=ratios))
    return dict(ratios=dict(zip(OUTPUT_RATIOS, map(float, ratios))),
                sigma2_abs=dict(zip(OUTPUT_RATIOS, map(float, 2*sigma))),
                rhos=dict(zip(('rho64_74','rho64_84','rho76_86','rho46_76'), map(float, rhos))))
