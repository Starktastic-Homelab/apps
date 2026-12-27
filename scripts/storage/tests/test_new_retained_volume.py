"""Tests for scripts/new-retained-volume.py, on temp git repos with a local origin and a fixture inventory."""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_retained_guards as g  # noqa: E402

cmd = g.module('new_retained_volume', 'scripts/new-retained-volume.py')

# The last entry is typed by hand on one line: its bytes must survive.
ONE_LINE = ('{ "id": "bbb", "namespace": "media", "claim": "bbb-iscsi", "size": "1Gi", "class": "regenerable", '
            '"origin": "migrated" }')
FIXTURE = ('[\n' + textwrap.indent(json.dumps(g.entry('aaa', origin='migrated'), indent=2), '  ') + ',\n  '
           + ONE_LINE + '\n]\n')
DIR = 'services/media/myapp'
NEW = (DIR, {'name': 'myapp', 'namespace': 'media'})


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd, check=True,
                   capture_output=True)


def run(root, *args):
    """(exit status, stdout, stderr) of the command on the tree at root."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cmd.main([*args, '--root', str(root)])
    return rc, out.getvalue(), err.getvalue()


def texts(root):
    """The two files the command may change: (app.yaml or None, inventory)."""
    app = root / DIR / 'app.yaml'
    return app.read_text() if app.exists() else None, (root / g.inv.PATH).read_text()


class Repo(g.Base):
    def repo(self, new=NEW, live=(), inventory=FIXTURE, app_text=None) -> Path:
        """A work tree from g.tree() with a pushed origin/main; `new` stays uncommitted."""
        root = g.tree(self.dir, {rel: (app, g.flagged()[1][1]) for rel, app in (*live, new)})
        g.dump(root / g.inv.PATH, inventory)
        if app_text is not None:
            (root / new[0] / 'app.yaml').write_text(app_text)
        git(root, 'init', '-q', '-b', 'main')
        hidden = [] if new in live else [f':!{new[0]}']
        git(root, 'add', '--', '.', f':!{g.inv.PATH}', *hidden)
        git(root, 'commit', '-q', '-m', 'apps')
        git(root, 'add', g.inv.PATH)
        git(root, 'commit', '-q', '-m', 'inventory')
        git(root, 'init', '-q', '--bare', '-b', 'main', f'{root}.git')
        git(root, 'remote', 'add', 'origin', f'{root}.git')
        git(root, 'push', '-q', 'origin', 'main')
        return root


class WriteTest(Repo):
    def test_writes_flag_and_entry(self):
        root = self.repo()
        app, _ = texts(root)
        rc, out, err = run(root, DIR, 'retained')
        self.assertEqual((rc, err), (0, ''))
        new_app, inventory = texts(root)
        self.assertEqual(new_app, app + 'retained: "myapp"\n')
        entry = textwrap.indent(json.dumps(g.entry('myapp'), indent=2), '  ')
        self.assertEqual(inventory, FIXTURE.rstrip()[:-1].rstrip() + ',\n' + entry + '\n]\n')
        self.assertEqual(g.inv.validate(json.loads(inventory), 'head')[0], [])
        for words in (f'{DIR}/app.yaml', g.inv.PATH, 'capacity is checked by CI', 'commit both files', 'hourly',
                      'ContainerCreating'):
            self.assertIn(words, out)

    def test_options(self):
        root = self.repo()
        self.assertEqual(run(root, DIR, 'regenerable', '--size', '4Gi', '--id', 'my-data')[0], 0)
        app, inventory = texts(root)
        self.assertEqual(json.loads(inventory)[-1], g.entry('my-data', size='4Gi', **{'class': 'regenerable'}))
        self.assertTrue(app.endswith('retained: "my-data"\n'), app)

    def test_matching_flag_kept(self):
        text = 'name: myapp\nretained: myapp\nnamespace: media\n'
        root = self.repo(app_text=text)
        self.assertEqual(run(root, DIR, 'retained')[0], 0)
        app, inventory = texts(root)
        self.assertEqual(app, text)
        self.assertEqual(json.loads(inventory)[-1], g.entry('myapp'))

    def test_no_final_newline(self):
        text = 'name: myapp\nnamespace: media'
        root = self.repo(app_text=text)
        self.assertEqual(run(root, DIR, 'retained')[0], 0)
        self.assertEqual(texts(root)[0], text + '\nretained: "myapp"\n')

    def test_path_forms(self):
        for path in (f'{DIR}/', f'{DIR}/app.yaml'):
            with self.subTest(path):
                self.assertEqual(run(self.repo(), path, 'retained')[0], 0)

    def test_empty_inventory(self):
        root = self.repo(inventory='[]\n')
        self.assertEqual(run(root, DIR, 'retained')[0], 0)
        self.assertEqual(texts(root)[1], json.dumps([g.entry('myapp')], indent=2) + '\n')

    @unittest.skipUnless(shutil.which('helm'), 'needs helm')
    def test_output_passes_ci_check(self):
        root = self.repo()
        self.assertEqual(run(root, DIR, 'retained')[0], 0)
        entries = json.loads(texts(root)[1])
        self.assertEqual(g.chk.check(entries, root), [])
        self.assertEqual(g.inv.check_bindings(entries, root), [])


if __name__ == '__main__':
    unittest.main()
