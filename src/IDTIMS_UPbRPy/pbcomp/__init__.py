"""Measured Pb composition reduction (no raw-file processing or U–Pb dates).

Numerical modules copied from filament's MIT rawtims.pbcomp engine, pbcomp-1.
"""
from .combine import combine, CombinedComposition
from .inversion import invert, InversionResult
from .spike import DoubleSpike, load_spike
from .result import PbCompositionResult
from .uncertainty import SCHEMES, propagate
from .measurement import RunMeans


def reduce_pair(ic, ds, spike, *, scheme="hamelin_linear_2025", legacy_epsilon_mass=False):
    """Reduce two measured six-ratio means; errors are relative 1σ percent SE."""
    if not isinstance(ic, RunMeans):
        ic = RunMeans.from_dict(ic)
    if not isinstance(ds, RunMeans):
        ds = RunMeans.from_dict(ds)
    if not isinstance(spike, DoubleSpike):
        spike = load_spike(spike)
    if spike.spike_type != '74':
        raise ValueError('Pb composition requires spike_type 74')
    if type(legacy_epsilon_mass) is not bool:
        raise ValueError("legacy_epsilon_mass must be boolean")
    solution = invert(spike.values[:3], ds.means[:3], ic.means,
                      legacy_epsilon_mass=legacy_epsilon_mass)
    uncertainty = propagate(spike.values[:3], ds.means[:3], ic.means, spike.se_pct,
                            ds.se_pct, ic.se_pct, solution, scheme=scheme)
    return PbCompositionResult(solution, uncertainty, ic, ds, {}, {}, spike,
        {"scheme": scheme, "legacy_epsilon_mass": legacy_epsilon_mass})
