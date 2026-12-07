# Workflow icon source

The 11 SVGs `baseline`, `concentration`, `depth_profile`, `downhole`,
`finalize`, `import`, `normalization`, `ratios`, `selection`, `session` and
`submit` are copied byte for byte from UPbRPy Studio `GUI/assets/icons/workflow/`
at commit `a2b6812050fa99ebca8abf78195f1650f8d9b3b5` (reference checkout HEAD:
`ccbac3abd856ddcfd6c42b8a3276db99b3a019e2`). The SVG renderer in
`idtims_app/ui/icon.py` comes from the same source commit.

`tracer.svg`, `thorium.svg` and `isotope_dilution.svg` were drawn for ID-TIMS
on 2026-12-06: tracer addition to a flask, Th decay correction to a reference,
and mixing two isotope inputs. They follow Studio's 24 x 24 grid, 2-unit
currentColor strokes, round caps and joins, and approximately 3–21-unit
artwork bounds. Rounded bends use the stroke joins; there is no background tile.

The rail uses import, tracer, normalization, baseline, thorium,
isotope_dilution, ratios and finalize (through the existing export alias).
Other Studio glyph names remain supported by the shared icon builder.
All SVGs are local package data; no runtime access to Studio is required.
State tinting and 1x/2x rendering match Studio. Ready/current use accent,
complete uses success and locked uses muted. Every Qt icon mode retains that
tint, so selected/disabled modes do not introduce a platform palette override.
