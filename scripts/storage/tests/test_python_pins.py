"""Every python digest pin must be one Renovate's python group can move.

A pin outside the python regex manager's files (repo-root templates/ until 2026-12-10), or under a tests/ dir that
config:recommended's :ignoreModulesAndTests skips, stays on the old digest when the group bumps the rest: the group
PR then fails CI or leaves a guard and its completion gate on different images.
"""
import json
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
# :ignoreModulesAndTests (config:recommended) ignorePaths; renovate.json sets none of its own.
IGNORED_DIRS = {'node_modules', 'bower_components', 'vendor', 'examples', '__tests__', 'test', 'tests', '__fixtures__'}


def python_manager():
    config = json.loads((ROOT / 'renovate.json').read_text())
    return next(m for m in config['customManagers'] if m.get('depNameTemplate') == 'python')


def pattern(js):
    """Renovate regexes are JavaScript: /.../ around file patterns, (?<name>) groups."""
    assert '(?<=' not in js and '(?<!' not in js, js
    return re.compile(js.replace('(?<', '(?P<'))


def pinned_files(manager):
    strings = [pattern(s) for s in manager['matchStrings']]
    tracked = subprocess.run(['git', 'ls-files'], cwd=ROOT, check=True, capture_output=True, text=True).stdout.split()
    for rel in tracked:
        if rel.startswith('docs/') or rel.endswith('.md'):
            continue
        try:
            text = (ROOT / rel).read_text()
        except (UnicodeDecodeError, IsADirectoryError):
            continue
        if any(s.search(text) for s in strings):
            yield rel


class PythonPins(unittest.TestCase):
    def test_every_pin_is_in_a_managed_file(self):
        manager = python_manager()
        for p in manager['managerFilePatterns']:
            self.assertRegex(p, r'^/.*/$', 'a glob or a flagged regex: this test reads only plain /regex/')
        files = [pattern(p[1:-1]) for p in manager['managerFilePatterns']]
        pins = list(pinned_files(manager))
        self.assertGreater(len(pins), 10)
        unmanaged = [p for p in pins if not any(f.search(p) for f in files)]
        self.assertEqual(unmanaged, [], 'python pins Renovate never reads: add their path to managerFilePatterns')

    def test_no_pin_in_an_ignored_dir(self):
        ignored = [p for p in pinned_files(python_manager()) if IGNORED_DIRS & set(p.split('/')[:-1])]
        self.assertEqual(ignored, [], 'Renovate skips these dirs: read the digest from the source instead')


if __name__ == '__main__':
    unittest.main()
