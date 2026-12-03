"""Build the public static manual and reject broken local links/assets.

Run from any directory: python3 scripts/docs_site.py
No dependencies or application imports are required. Output: build/site/.
"""
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
import re
import shutil

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'build/site'


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get('id'):
            self.ids.add(values['id'])
        for attr in ('href', 'src', 'poster'):
            if values.get(attr):
                self.links.append(values[attr])
        if values.get('srcset'):
            self.links.extend(part.strip().split()[0] for part in values['srcset'].split(','))


def validate(folder):
    pages = {}
    for path in folder.rglob('*.html'):
        parser = Links()
        parser.feed(path.read_text())
        pages[path.resolve()] = parser
    # These IDs are created by the preserved derivation renderer at load time.
    dynamic_ids = set()
    chapters = folder / 'chapters.js'
    if chapters.exists():
        dynamic_ids.update(re.findall(r'"id":\s*"([^"\s]+)"', chapters.read_text()))
    errors = []
    count = 0
    for path, parser in pages.items():
        for link in parser.links:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                continue
            count += 1
            target = (path.parent / unquote(url.path)).resolve() if url.path else path
            if target.is_dir():
                target /= 'index.html'
            if not target.is_relative_to(folder.resolve()):
                errors.append(f'{path.name}: link escapes manual: {link}')
            elif not target.exists():
                errors.append(f'{path.name}: missing {link}')
            elif url.fragment and target in pages:
                fragment = unquote(url.fragment)
                ids = pages[target].ids | (dynamic_ids if target.name == 'index.html' else set())
                if fragment not in ids:
                    errors.append(f'{path.name}: missing anchor {link}')
    for path in folder.rglob('*.css'):
        for link in re.findall(r'url\([\'\"]?([^\)\'\"]+)', path.read_text()):
            if not urlsplit(link).scheme and not (path.parent / unquote(link.split('#')[0])).exists():
                errors.append(f'{path.name}: missing CSS asset {link}')
    if errors:
        raise SystemExit('\n'.join(errors))
    print(f'Validated {len(pages)} HTML pages, {count} local links and CSS assets.')


def main():
    # Fail rather than silently publish a manual labelled with an older app version.
    import json
    import tomllib
    if (ROOT / 'package.json').exists():
        version = json.loads((ROOT / 'package.json').read_text())['version']
        manual = (ROOT / 'site/index.html').read_text()
    else:
        version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
        manual = (ROOT / 'docs/guide.html').read_text()
    if version not in manual or version not in (ROOT / 'README.md').read_text():
        raise SystemExit(f'Update the manual and README for app version {version} before publishing.')
    if OUTPUT.exists():
        shutil.rmtree(OUTPUT)
    OUTPUT.mkdir(parents=True)
    if (ROOT / 'site/index.html').exists():
        shutil.copytree(ROOT / 'site', OUTPUT, dirs_exist_ok=True)
        shutil.copytree(ROOT / 'docs/images', OUTPUT / 'images', dirs_exist_ok=True)
        # The design screenshot remains referenced by the repository workflow notes.
        (OUTPUT / 'images').mkdir(exist_ok=True)
        shutil.copyfile(ROOT / 'docs/screenshots/wizard-1440-3-design.png', OUTPUT / 'images/design.png')
    else:
        # Explicit public asset allowlist: internal notes and unrelated screenshots
        # never enter the Pages artifact.
        for name in ('index.html', 'guide.html', 'app.js', 'chapters.js', 'source-map.js',
                     'style.css', 'manual.css', 'manual.js', 'favicon.svg'):
            shutil.copyfile(ROOT / 'docs' / name, OUTPUT / name)
        shutil.copytree(ROOT / 'docs/vendor', OUTPUT / 'vendor')
        (OUTPUT / 'screenshots').mkdir()
        for image in (ROOT / 'docs/screenshots').glob('*-1440x900-*.webp'):
            shutil.copyfile(image, OUTPUT / 'screenshots' / image.name)
    (OUTPUT / '.nojekyll').touch()
    validate(OUTPUT)
    print('Manual built in build/site/')


if __name__ == '__main__':
    main()
