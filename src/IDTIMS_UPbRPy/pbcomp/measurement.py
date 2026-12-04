"""Immutable run means already filtered by filament, retaining original QC."""
from dataclasses import dataclass
import copy
from ._common import INPUT_RATIOS, vector, readonly


@dataclass(frozen=True)
class RunMeans:
    means: object
    se_pct: object
    evidence: dict

    @classmethod
    def from_dict(cls, data):
        means = vector([data["means"][r] for r in INPUT_RATIOS], 6, "run means")
        errors = vector([data["se_pct"][r] for r in INPUT_RATIOS], 6, "run percent SE", positive=False)
        if (errors < 0).any():
            raise ValueError("run percent SE must be nonnegative")
        return cls(readonly(means), readonly(errors), copy.deepcopy(data))

    def to_dict(self):
        return copy.deepcopy(self.evidence)
