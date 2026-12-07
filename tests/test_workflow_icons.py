"""Studio SVG styling, local packaging and rail integration, offscreen."""
import ast
import fnmatch
import os
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
from PySide6 import QtCore, QtGui, QtWidgets

from idtims_app.steps import STEPS
from idtims_app.ui import icon
from idtims_app.ui.theme import THEMES

ROOT = Path(__file__).resolve().parents[1]
STAGES = sorted(icon.WORKFLOW_SVG_STAGES)
COLORS = dict(accent="#c43d72", muted="#657b91", success="#258b46")


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def pixels(image):
    return [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())]


def test_every_step_resolves_to_packaged_svg():
    import tomllib

    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    patterns = config["tool"]["setuptools"]["package-data"]["idtims_app.ui"]
    spec = ast.parse((ROOT / "packaging/IDTIMSReduction.spec").read_text())
    data_files = next(node.value for node in spec.body if isinstance(node, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "data_files" for t in node.targets))
    # Evaluate only literal package-data tuples, without importing/running a build.
    frozen_entries = [eval(compile(ast.Expression(entry), "<data entry>", "eval"),
                           {"SOURCE": ROOT / "src", "str": str})
                      for entry in data_files.elts if "idtims_app/ui/assets/icons" in ast.unparse(entry)]
    assert [s.icon for s in STEPS] == ["import", "tracer", "normalization", "baseline",
                                      "thorium", "isotope_dilution", "ratios", "export"]
    assert {"finalize" if s.icon == "export" else s.icon for s in STEPS} <= set(STAGES)
    assert {p.stem for p in icon.WORKFLOW_ICON_DIR.glob("*.svg")} == set(STAGES)
    for asset in [*(icon.WORKFLOW_ICON_DIR / f"{s}.svg" for s in STAGES),
                  icon.WORKFLOW_ICON_DIR / "SOURCE.md"]:
        relative = asset.relative_to(ROOT / "src/idtims_app/ui").as_posix()
        assert asset.is_file()
        assert any(fnmatch.fnmatchcase(relative, p) for p in patterns), relative
        assert any(Path(source).is_dir() and asset.is_relative_to(source)
                   and Path(dest) / asset.relative_to(source) == asset.relative_to(ROOT / "src")
                   for source, dest in frozen_entries), relative
        if asset.suffix == ".svg":
            svg = ET.parse(asset).getroot()
            assert svg.attrib == dict(viewBox="0 0 24 24", fill="none", stroke="currentColor",
                                      **{"stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round"})


@pytest.mark.parametrize("stage", STAGES + ["export"])
@pytest.mark.parametrize("state", ["ready", "current", "complete", "locked"])
def test_svg_size_tint_and_modes(app, stage, state):
    artwork = icon.build_workflow_stage_icon(stage, state=state, **COLORS)
    expected = QtGui.QColor(COLORS["success" if state == "complete" else "muted" if state == "locked" else "accent"])
    for size in (20, 24, 28):  # compact rail, expanded rail, builder default
        for ratio in (1, 2):
            normal = artwork.pixmap(QtCore.QSize(size, size), ratio).toImage()
            for mode in QtGui.QIcon.Mode:
                pixmap = artwork.pixmap(QtCore.QSize(size, size), ratio, mode)
                assert pixmap.size() == QtCore.QSize(size * ratio, size * ratio)
                assert pixmap.devicePixelRatio() == ratio
                image = pixmap.toImage()
                assert image == normal  # selected/disabled keep the workflow tint
                opaque = [c for c in pixels(image) if c.alpha() >= 200]
                assert opaque, (stage, state, size, ratio, mode)
                assert all(max(abs(a-b) for a, b in zip(c.getRgb()[:3], expected.getRgb()[:3])) <= 3
                           for c in opaque)
                assert all(image.pixelColor(x, y).alpha() == 0 for x, y in
                           ((0, 0), (size*ratio//2, 0), (0, size*ratio//2)))


@pytest.mark.parametrize("stage", STAGES)
def test_theme_and_state_tints_follow_studio(app, stage):
    renders = {}
    for name, theme in THEMES.items():
        colors = dict(accent=theme.accent, muted=theme.muted, success=theme.success)
        renders[name] = {state: icon.build_workflow_stage_icon(stage, state=state, **colors)
                        .pixmap(24, 24).toImage() for state in ("ready", "current", "locked", "complete")}
        assert renders[name]["current"] == renders[name]["ready"]
        assert renders[name]["locked"] != renders[name]["ready"] != renders[name]["complete"]
    for state in renders["light"]:
        assert renders["light"][state] != renders["dark"][state]


def test_svg_opacity_is_preserved(app, tmp_path, monkeypatch):
    (tmp_path / "baseline.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<path d="M2 6H22" stroke="currentColor" stroke-width="2" stroke-opacity="0.4"/>'
        '<circle cx="12" cy="18" r="3" fill="currentColor" fill-opacity="0.25"/></svg>')
    monkeypatch.setattr(icon, "WORKFLOW_ICON_DIR", tmp_path)
    image = icon.build_workflow_stage_icon("baseline", size=24, **COLORS).pixmap(QtCore.QSize(24, 24), 1).toImage()
    assert image.pixelColor(12, 6).alpha() == pytest.approx(102, abs=1)
    assert image.pixelColor(12, 18).alpha() == pytest.approx(64, abs=1)


@pytest.mark.parametrize("broken", ["missing", "invalid", "unreadable"])
@pytest.mark.parametrize("stage", ["baseline", "tracer", "thorium", "isotope_dilution"])
def test_broken_asset_keeps_nonempty_fallback(app, tmp_path, monkeypatch, broken, stage):
    normal = icon.build_workflow_stage_icon(stage).pixmap(28, 28).toImage()
    if broken == "invalid":
        (tmp_path / f"{stage}.svg").write_bytes(b"not an SVG")
    elif broken == "unreadable":
        (tmp_path / f"{stage}.svg").mkdir()
    monkeypatch.setattr(icon, "WORKFLOW_ICON_DIR", tmp_path)
    fallback = icon.build_workflow_stage_icon(stage).pixmap(28, 28).toImage()
    assert any(c.alpha() for c in pixels(fallback))
    assert fallback != normal


def test_alias_legacy_names_and_custom_sizes(app):
    render = lambda stage, **kw: icon.build_workflow_stage_icon(stage, **kw).pixmap(24, 24).toImage()
    assert render("export") == render("finalize")
    assert render("submit") != render("finalize")
    for stage in ("spot_means", "unknown"):
        assert any(c.alpha() for c in pixels(render(stage)))
    for size in (8, 16, 32, 55):
        for ratio in (1, 2):
            requested = max(16, size)
            pixmap = icon.build_workflow_stage_icon("tracer", size=size).pixmap(QtCore.QSize(requested, requested), ratio)
            assert pixmap.size() == QtCore.QSize(requested*ratio, requested*ratio)
    assert render("baseline", state="attention") == render("baseline", state="ready")


def test_rail_uses_step_svgs_without_changing_labels(app, monkeypatch, tmp_path):
    from idtims_app import window as window_module
    from idtims_app.ui.theme import apply_theme

    monkeypatch.setenv("IDTIMS_APP_SETTINGS", str(tmp_path / "app.ini"))
    monkeypatch.setenv("IDTIMS_AUTOSAVE_DIR", str(tmp_path / "autosave"))
    calls = []
    builder = icon.build_workflow_stage_icon
    monkeypatch.setattr(window_module, "build_workflow_stage_icon",
                        lambda stage, **kw: calls.append((stage, kw)) or builder(stage, **kw))
    window = window_module.MainWindow(confirm_close=False)
    try:
        def named_controls():
            # Qt may create/reorder internal scrollbars while restyling.
            return sorted((w.objectName(), w.accessibleName(), w.toolTip())
                          for w in window.findChildren(QtWidgets.QWidget)
                          if w.objectName() and not w.objectName().startswith("qt_"))

        identity = named_controls()
        for theme_name, theme in THEMES.items():
            apply_theme(app, theme_name)
            calls.clear()
            window.sync_steps()
            assert [stage for stage, _ in calls] == [s.icon for s in STEPS]
            assert calls[0][1]["state"] == "current"
            assert {kw["state"] for _, kw in calls[1:]} == {"locked"}
            for index, (step, (_, kw)) in enumerate(zip(STEPS, calls)):
                item = window.workflow_list.item(index)
                assert item.text() == f"{index + 1}  {step.title}"
                note = "" if index == 0 else " (locked until the previous step is complete)"
                assert item.toolTip() == f"{index + 1}  {step.title}: {step.summary}{note}"
                assert kw["accent"] == theme.accent
                assert kw["muted"] == theme.muted
                for size in (20, 24):
                    assert item.icon().pixmap(size, size).toImage() == builder(step.icon, **kw).pixmap(size, size).toImage()
            assert named_controls() == identity
    finally:
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        apply_theme(app, "light")
