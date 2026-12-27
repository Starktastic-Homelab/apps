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
    app = inv.load_yaml(app_yaml)
    rid = rid or app['name']
    inventory_text = inventory.read_text()
    entries = json.loads(inventory_text)
    entry = {'id': rid, 'namespace': app['namespace'], 'claim': f'{rid}-iscsi', 'size': size, 'class': volume_class,
             'origin': 'new'}
    errors, _ = inv.validate(entries + [entry], 'new')
    if errors:
        raise Refused('\n'.join(errors))

    app_text = app_yaml.read_text()
    new_app = add_flag(app_text, app, rid)
    new_inventory = add_entry(inventory_text, entries, entry)
    app_yaml.write_text(new_app)  # first: a rerun accepts a matching flag, not an entry that is already there
    inventory.write_text(new_inventory)
    print(f'{app_dir}/app.yaml: {"kept" if new_app == app_text else "written"}')
    print(f'{inv.PATH}: written')
    print('capacity is checked by CI')
    print("Next: commit both files in the app's PR. The storage run creates the volume within minutes of the merge when\n"
          'the maintenance lock is free, otherwise at the next hourly run; the pod waits in ContainerCreating until then.')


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
