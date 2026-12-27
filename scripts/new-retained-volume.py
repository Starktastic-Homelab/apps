#!/usr/bin/env python3
"""Put a new app on a retained volume (ADR 0017): add `retained: "<id>"` to its app.yaml and its entry to
infrastructure/base-configs/files/retained-volumes.json. Run from the repo root, then commit both files:

  python3 scripts/new-retained-volume.py services/media/myapp retained

The class (retained or regenerable) never changes afterwards and decides off-site backup. See docs/runbooks/
storage-vm-growth.md to grow a volume and storage-vm-expiry.md to remove one.
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit('PyYAML is missing: pip install -r scripts/storage/requirements.txt')

HERE = Path(__file__).resolve().parent


class Refused(Exception):
    pass


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inv = module('check_retained_inventory', HERE / 'check-retained-inventory.py')
guard_py = module('retained_guard', HERE.parent / 'infrastructure/base-configs/files/retained-startup/guard.py')


def parse(load, source, name):
    """load(source); a file that does not parse refuses, and the message names it."""
    try:
        return load(source)
    except (ValueError, yaml.YAMLError) as exc:
        raise Refused(f'{name}: {exc}')


def git(root, *args, ok=(0,)):
    """The finished git command; an exit status not in ok refuses."""
    r = subprocess.run(['git', *args], cwd=root, capture_output=True, text=True)
    if r.returncode not in ok:
        raise Refused(f'cannot check origin/main: git {args[0]} failed: {r.stderr.strip()}')
    return r


def check_main(root, app_dir, name, rid):
    """Refuse a live app and an id that was ever used. CI passes both, so they are checked on a fresh origin/main."""
    git(root, 'fetch', '-q', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    if git(root, 'rev-parse', '--is-shallow-repository').stdout.strip() != 'false':
        raise Refused('this clone is shallow, so old ids are not visible: git fetch --unshallow')
    git(root, 'rev-parse', '-q', '--verify', 'origin/main^{commit}')
    live = subprocess.run(['git', 'cat-file', '-e', f'origin/main:{app_dir}/app.yaml'], cwd=root,
                          capture_output=True).returncode == 0
    names = git(root, 'grep', '--no-color', '--no-line-number', '-h', '-E', '^name:', 'origin/main', '--',
                ':(glob)**/app.yaml', ok=(0, 1)).stdout.splitlines()
    if live or name in [yaml.safe_load(line)['name'] for line in names]:
        raise Refused(f'{name} is already live, or its name is taken, on origin/main. This is for new apps only: a live '
                      "app's data would not move to the new volume")
    if git(root, 'log', '--format=%H', f'-S"id": "{rid}"', 'origin/main', '--', inv.PATH).stdout:
        raise Refused(f'id {rid} was used before on origin/main. A new app takes a new id (--id); to undo a removal, '
                      'revert the removal PR within 3 days')


def add_flag(text, app, rid):
    """app.yaml's text with the flag line at the end; unchanged when the flag is there already."""
    if app.get('retained') == rid:
        return text
    new = text + ('' if text.endswith('\n') else '\n') + f'retained: "{rid}"\n'
    try:
        same = yaml.safe_load(new) == {**app, 'retained': rid}
    except yaml.YAMLError:
        same = False
    if not same:
        raise Refused('app.yaml does not take a line at its end; add retained: by hand')
    return new


def add_entry(text, entries, entry):
    """The inventory's text with the entry spliced in before the closing bracket; no existing byte changes."""
    if not entries:
        return json.dumps([entry], indent=2) + '\n'
    new = (text.rstrip()[:-1].rstrip() + ',\n' + textwrap.indent(json.dumps(entry, indent=2), '  ') + '\n]\n')
    if json.loads(new) != entries + [entry]:
        raise Refused(f'{inv.PATH}: the spliced text does not parse to the old entries plus this one')
    return new


def write_volume(root, app_dir, volume_class, size, rid):
    app_dir = Path(os.path.normpath(app_dir))
    if app_dir.name == 'app.yaml':
        app_dir = app_dir.parent
    app_yaml, inventory = root / app_dir / 'app.yaml', root / inv.PATH
    service = app_dir.parts[:1] == ('services',) and app_yaml.is_file()
    app = parse(inv.load_yaml, app_yaml, f'{app_dir}/app.yaml') if service else None
    if not isinstance(app, dict) or not app.get('name') or not app.get('namespace'):
        raise Refused(f'no app.yaml with name and namespace at {app_dir}, under services/ of the repo root: the guard '
                      'layer covers app-template services only')
    if 'chart' in app:
        raise Refused(f'{app_dir}/app.yaml sets chart: wire the volume by hand')
    rid = rid or app['name']
    if 'retained' in app and app['retained'] != rid:
        raise Refused(f'{app_dir}/app.yaml already has retained: {app["retained"]!r}, not {rid!r}; an id never changes')
    inventory_text = inventory.read_text()
    entries = parse(json.loads, inventory_text, inv.PATH)
    if rid in [e['id'] for e in entries]:
        raise Refused(f'id {rid} is already in the inventory')
    entry = {'id': rid, 'namespace': app['namespace'], 'claim': f'{rid}-iscsi', 'size': size, 'class': volume_class,
             'origin': 'new'}
    errors, _ = inv.validate(entries + [entry], 'new')
    if errors:
        raise Refused('\n'.join(errors))
    if not re.fullmatch(guard_py.NAME, rid):
        raise Refused(f'guard.py refuses the id {rid!r}; pick another with --id')
    check_main(root, app_dir, app['name'], rid)

    app_text = app_yaml.read_text()
    new_app = add_flag(app_text, app, rid)
    new_inventory = add_entry(inventory_text, entries, entry)
    app_yaml.write_text(new_app)  # first: a rerun accepts a matching flag, not an entry that is already there
    inventory.write_text(new_inventory)
    print(f'{app_dir}/app.yaml: {"kept" if new_app == app_text else "written"}')
    print(f'{inv.PATH}: written')
    print('capacity is checked by CI')
    print('Check that values.yaml pins the pod to a worker; the master cannot attach the volume, so a pod there hangs:\n'
          '  controllers.main.pod.nodeSelector: {node-role.kubernetes.io/worker: "true"}')
    print("Next: commit both files in the app's PR. The storage run creates the volume within minutes of the merge\n"
          'when the maintenance lock is free, otherwise at the next hourly run; the pod waits in ContainerCreating\n'
          'until then.')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('app_dir', help='relative to --root, e.g. services/media/myapp')
    ap.add_argument('volume_class', metavar='class', help='retained or regenerable')
    ap.add_argument('--size', default='1Gi', help='default 1Gi; it grows online later')
    ap.add_argument('--id', help='default: name from app.yaml')
    ap.add_argument('--root', default='.')
    a = ap.parse_args(argv)
    try:
        write_volume(Path(a.root), a.app_dir, a.volume_class, a.size, a.id)
    except Refused as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
