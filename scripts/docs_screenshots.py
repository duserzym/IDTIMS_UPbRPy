"""Capture the current app from the synthetic ET2535 fixture, in both themes.

Run: env -u PYTHONPATH QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/docs_screenshots.py
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
from PySide6 import QtGui

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'docs/screenshots'


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='idtims-docs-') as scratch:
        for theme in ('light', 'dark'):
            for name, step in (('import', '1'), ('tracer', '2'), ('common-pb', '4'), ('review', '7')):
                png = Path(scratch) / f'{name}-{theme}.png'
                env = dict(os.environ, QT_QPA_PLATFORM='offscreen', QT_SCALE_FACTOR='1',
                           PYTHONPATH=str(ROOT / 'src'),
                           IDTIMS_APP_SETTINGS=str(Path(scratch) / f'{name}-{theme}.ini'),
                           IDTIMS_AUTOSAVE_DIR=str(Path(scratch) / 'autosave'))
                command = [sys.executable, '-m', 'idtims_app',
                           str(ROOT / 'tests/data/synthetic_template_2535_oxide.csv'),
                           '--settings', str(ROOT / 'tests/data/settings_BSU_template.json'),
                           '--theme', theme, '--size', '1440x900', '--step', step,
                           '--export', str(png)]
                if name == 'review':
                    command.append('--reduce')
                subprocess.run(command, cwd=ROOT, env=env, check=True)
                image = QtGui.QImage(str(png))
                assert (image.width(), image.height()) == (1440, 900)
                assert image.save(str(OUT / f'{name}-1440x900-{theme}.webp'), 'WEBP', 100)
    print('Captured 8 synthetic app screenshots at 1440x900.')


if __name__ == '__main__':
    main()
