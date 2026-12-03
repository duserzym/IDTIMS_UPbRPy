"""A wholly invented Pb double spike loads but never becomes an ID tracer."""
from io import StringIO
from pathlib import Path

import pandas as pd
import pytest

from IDTIMS_UPbRPy import UPbR, spike_registry
from IDTIMS_UPbRPy import _spike_registry_check as checker
from IDTIMS_UPbRPy.fractions import read_fractions
from IDTIMS_UPbRPy.settings import CommonPb, ReductionSettings
from test_spike_registry import public


@pytest.fixture
def ds74(public):
    path = public / "TEST.toml"
    path.write_text('''format_version = 1
[spike]
id = "TEST-DS74"
name = "Invented Pb double spike"
aliases = ["InventedDS74"]
spike_type = "74"
isotopes = ["204Pb", "206Pb", "207Pb", "208Pb"]
description = "Invented test data, never a calibration."
visibility = "public"
[[spike.subfractions]]
id = "master"
name = "Invented master"
[[spike.versions]]
subfraction = "master"
version = "v1"
status = "current"
source = "fixture"
locator = "Invented ratios"
[spike.versions.concentrations]
[spike.versions.ratios]
"206Pb/204Pb" = { value = 0.4, uncertainty = 0.01, uncertainty_type = "1sd_abs" }
"207Pb/204Pb" = { value = 1.7, uncertainty = 0.02, uncertainty_type = "1sd_abs" }
"208Pb/204Pb" = { value = 0.7, uncertainty = 0.01, uncertainty_type = "1sd_abs" }
"207Pb/206Pb" = { value = 4.25, uncertainty = 0.03, uncertainty_type = "1sd_abs" }
"208Pb/206Pb" = { value = 1.75, uncertainty = 0.02, uncertainty_type = "1sd_abs" }
"204Pb/206Pb" = { value = 2.5, uncertainty = 0.04, uncertainty_type = "1sd_abs" }
''')
    (public / "versions.lock.json").unlink()
    checker.check_registries(public, update_lock=True)
    return spike_registry.load_registry(public=public)


def test_ds74_loads_with_empty_concentrations_and_uncertain_ratios(ds74):
    spike = ds74.spikes["TEST-DS74"]
    assert spike.spike_type == "74"
    assert spike.isotopes == ["204Pb", "206Pb", "207Pb", "208Pb"]
    version = ds74.resolve("TEST-DS74")
    assert version.concentrations == {} and len(version.ratios) == 6
    assert all(m.uncertainty is not None for m in version.ratios.values())
    assert "TEST-DS74" in ds74.names
    assert "TEST-DS74" not in ds74.tracer_names
    with spike_registry.using_registry(ds74):
        assert "TEST-DS74" not in spike_registry.known_spike_names()
        assert "InventedDS74" not in spike_registry.known_spike_names()


@pytest.mark.parametrize("exact", [False, True])
def test_ds74_rejected_at_id_reduction_boundary(ds74, exact):
    with spike_registry.using_registry(ds74):
        with pytest.raises(ValueError, match="type 74"):
            UPbR.load_spike_data("TEST-DS74", spike_key="TEST-DS74/master/v1" if exact else None)
        data = pd.read_csv(Path(__file__).resolve().parents[1] / "examples/synthetic_zircon_CA-ID-TIMS.csv").iloc[:1]
        data["Spike"] = "TEST-DS74"
        data["Spike Type"] = 535  # a stale/malicious claimed ID type cannot bypass the guard
        settings = ReductionSettings(common_pb=CommonPb(R64c=18., R74c=15.5, R84c=38.))
        args, kwargs = settings.load_grains_arguments()
        with pytest.raises(ValueError, match="type 74"):
            UPbR.load_grains(data, *args, **kwargs)


def test_ds74_cannot_be_preselected_or_confirmed_as_database_id_tracer(ds74):
    table = read_fractions(StringIO("Contract,Fraction ID,Spike Solution,Spike Version UID\nidtims-fractions/1,Invented,TEST-DS74/master/v1,00000000-0000-0000-0000-000000000001\n"))
    table.database_registry = ds74
    table.enable_database_spikes()
    assert not table._row("Invented").get("Spike")
    issues = table.database_spike_issues("Invented")
    assert len(issues) == 1 and "cannot be used as an ID tracer" in issues[0].message
    with pytest.raises(ValueError):
        table.confirm_database_spike("Invented")
