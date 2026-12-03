# ID-TIMS Reduction manual

The existing static derivation (`index.html`, `chapters.js`, `app.js`, `style.css`)
is retained. `guide.html` adds installation, app workflow, current measured initial
common Pb, the 74–84 correlation and DS74 registry scope. The derivation remains
the 535 first-order model and uses source excerpts pinned to the current documented revision.

Build and validate with `python3 scripts/docs_site.py`. Output is ignored
`build/site/`; open `build/site/index.html` directly. Local KaTeX 0.16.11 and its
fonts keep the manual usable offline. Internal research notes are not published.

`.github/workflows/pages.yml` publishes the validated artifact via manual dispatch
only. The owner must first set **Settings → Pages → Source → GitHub Actions**.
No branch publishing or automatic push/tag trigger is used.

Refresh source excerpts only when publishing the matching committed code:
`python3 tools/build_derivation_sources.py`. Verify analytical rows with
`.venv/bin/python tools/verify_derivation.py`; source regeneration does not rewrite
the mathematical prose. The primary paper is linked rather than redistributed.

Refresh current app screenshots with:

```sh
env -u PYTHONPATH QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/docs_screenshots.py
```

Only `tests/data/synthetic_template_2535_oxide.csv` and its bundled settings are
used. The current source app renders 1440×900 light/dark WebP images with isolated
temporary settings and autosave paths. Existing screenshots still referenced by
other developer notes are retained.
