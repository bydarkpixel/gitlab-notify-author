#!/usr/bin/env python3
"""Put src/notify_author.py into the CI template, so that the job downloads nothing."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent
PLACEHOLDER = '      # src/notify_author.py\n'


def build():
    template = (ROOT / 'src/template.yml').read_text(encoding='utf-8')
    source = (ROOT / 'src/notify_author.py').read_text(encoding='utf-8')
    indented = ''.join('      ' + line if line.strip() else '\n' for line in source.splitlines(True))
    return template.replace(PLACEHOLDER, indented)


if __name__ == '__main__':
    (ROOT / 'templates/notify-author.yml').write_text(build(), encoding='utf-8')
