"""Invented measured Pb records; no lab values or identities."""
from uuid import UUID

import numpy as np


def record(index=1, *, step=1, sample=100, mineral="apatite", offset=0.):
    std = np.array([.02, .015, .04])
    rho = np.array([[1., .25, -.15], [.25, 1., .35], [-.15, .35, 1.]])
    return dict(revision_id=str(UUID(int=index)), content_hash=f"{index:064x}",
                fraction_id=str(UUID(int=1000 + index)), sample_id=str(UUID(int=sample)),
                label=f"Invented-{sample} {mineral} leachate L{step} (TEST-DS74)",
                sample_name=f"Invented-{sample}", mineral=mineral, material="leachate",
                leach_step=f"L{step}", leach_step_ordinal=step,
                created_at=f"2026-01-{index % 28 + 1:02d}T12:00:00Z", is_current=True,
                superseded_by=None, r64=18. + offset, r74=15.5 + offset, r84=38. + offset,
                cov=(rho * np.outer(std, std)).tolist())
