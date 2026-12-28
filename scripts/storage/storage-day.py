#!/usr/bin/env python3
"""The commands of a storage day, the rebuild of the storage VM (docs/runbooks/storage-vm-rebuild.md).

Runs on homelab-ws: kubectl for the cluster, `ssh pve` and the guest agent for the VMs.

  read [--disks]  print the identity of the data; `diff` of two reads must be empty. Read-only.
                  --disks: only what exists before the targets are exported (a fresh storage VM).
  gate            PASS, or every reason why the nodes must stay cordoned. Read-only.
  drain           cordon every node, drain the workers, wait until no volume is in use.
  uncordon        run gate; on PASS uncordon the workers, then the control plane.

It never reads the fencer token, a CHAP value or the content of the lock record, and never changes a VM or Proxmox.
Exit status: 0 done or PASS, 1 refused, failed or FAIL.
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[2]
INVENTORY = 'infrastructure/base-configs/files/retained-volumes.json'
STORAGE_VM, RUNNER_VM = 101, 300
DRIVER = 'org.democratic-csi.node-manual'
CONTROL_PLANE = 'node-role.kubernetes.io/control-plane'
DRAIN_FLAGS = ['--ignore-daemonsets', '--delete-emptydir-data', '--disable-eviction', '--timeout=120s']
WAIT = 600
SETTLED = 60
UNITS = ('rtslib-fb-targetctl', 'nftables', 'storage-fencer')

# Guest scripts go to bash on stdin, so nothing on the way expands or quotes them. ASCII only: another byte hangs the
# guest agent. A value is assigned before it is used: set -e does not see a failure inside an echo.
SHELL = 'bash -euo pipefail -s'
LOCK = 'cd /var/lib/homelab-maintenance\nif [ -e operation.json ]; then echo held; else echo free; fi\n'
VOLUMES = '''for v in retained regen; do
  lvs --devices /dev/disk/by-id/virtio-$v --readonly --noheadings --units b --nosuffix \\
    -o vg_name,lv_name,lv_uuid,lv_size,lv_tags $v
done
'''
GROUPS = '''for v in retained regen; do
  vgs --devices /dev/disk/by-id/virtio-$v --readonly --noheadings --units b --nosuffix \\
    -o vg_name,vg_uuid,vg_size,vg_tags $v
done
'''
FILESYSTEMS = '''for d in /dev/retained/* /dev/regen/*; do
  u=$(blkid -c /dev/null -o value -s UUID $d) || u=
  echo $d $u
done
'''
TARGETS = '''for t in /sys/kernel/config/target/iscsi/iqn*; do
  for x in $t/tpgt_*/lun/lun_0/*; do
    if [ -L $x ]; then b=$(readlink -f $x); p=$(cat $b/udev_path); echo ${t##*:} $p; fi
  done
  [ -d $t ]
done
'''
ACLS = 'find /sys/kernel/config/target/iscsi -maxdepth 4 -path "*/acls/*" -type d\n'
# As in ansible's lio.py: whatever does not say "No active" is a session, a broken one too.
SESSIONS = '''n=0
for f in /sys/kernel/config/target/iscsi/iqn*/tpgt_1/acls/*/info; do
  l=$(head -n 1 $f)
  case "$l" in "No active iSCSI Session"*) ;; *) n=$((n + 1)) ;; esac
done
d=$(cat /sys/kernel/config/target/iscsi/iqn*/tpgt_1/dynamic_sessions)
b=$(echo "$d" | grep -c .) || true
echo $((n + b))
'''
GAUGES = '''sed -n 's/^btime /boot /p' /proc/stat
cat /var/lib/prometheus/node-exporter/storage-reconcile.prom /var/lib/prometheus/node-exporter/storage-boot-check.prom
'''
# <unit> <state> <seconds since it became active>
SERVICES = f'''up=$(cut -d. -f1 /proc/uptime)
for u in {" ".join(UNITS)}; do
  s=$(systemctl is-active $u) || true
  t=$(systemctl show $u -p ActiveEnterTimestampMonotonic --value)
  echo $u $s $((up - t / 1000000))
done
'''
FENCED_SET = 'nft list set inet filter fenced\n'


class Failed(Exception):
    """A command failed or its answer cannot be trusted."""


def run(argv, stdin=None, timeout=60):
    try:
        p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Failed(f'{argv[0]}: {e}') from None
    if p.returncode:
        raise Failed(f'{argv[0]} exited {p.returncode}: {p.stderr.strip()[-300:]}')
    return p.stdout


def pve(command, stdin=None):
    return run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', 'pve', command], stdin, 90)


def guest(vmid, script):
    """The lines a script prints in a VM. Anything but a complete, successful, non-empty answer raises."""
    raw = pve(f'qm guest exec {vmid} --timeout 60 --pass-stdin 1 -- {SHELL}', script)
    try:
        d = json.loads(raw)
    except ValueError:
        raise Failed(f'VM {vmid}: no answer from the guest agent') from None
    if not d.get('exited') or d.get('exitcode') != 0 or d.get('out-truncated'):
        raise Failed(f"VM {vmid}: exit {d.get('exitcode')}: {d.get('err-data', '').strip()[-300:]}")
    lines = [' '.join(line.split()) for line in d.get('out-data', '').splitlines() if line.strip()]
    if not lines:
        raise Failed(f'VM {vmid}: an empty answer')
    return lines


def kubectl(*args, timeout=60):
    return run(['kubectl', *args], timeout=timeout)


def items(kind):
    try:
        return json.loads(kubectl('get', kind, '-o', 'json'))['items']
    except (ValueError, KeyError):
        raise Failed(f'kubectl get {kind}: unreadable answer') from None


def nodes():
    """(control-plane names, worker names, names that are not Ready)"""
    found = items('nodes')
    masters = [n['metadata']['name'] for n in found if CONTROL_PLANE in n['metadata']['labels']]
    workers = [n['metadata']['name'] for n in found if CONTROL_PLANE not in n['metadata']['labels']]
    if not masters or not workers:
        raise Failed(f'expected a control plane and workers, found {masters} and {workers}')
    ready = {n['metadata']['name'] for n in found for c in n['status']['conditions']
             if c['type'] == 'Ready' and c['status'] == 'True'}
    return masters, workers, [n for n in masters + workers if n not in ready]


def in_use():
    """(attached volumes, open iSCSI sessions)"""
    attached = sum(a['spec']['attacher'] == DRIVER for a in items('volumeattachments'))
    return attached, int(guest(STORAGE_VM, SESSIONS)[0])


def groups():
    lines = guest(STORAGE_VM, GROUPS)
    if sorted(line.split()[0] for line in lines) != ['regen', 'retained']:
        raise Failed('expected the volume groups retained and regen')
    return lines


def fenced_tags():
    return re.findall(r'\bfenced:[^, ]+', ' '.join(groups()))


def identity(disks_only):
    volumes = guest(STORAGE_VM, VOLUMES)
    devices = {'/dev/{}/{}'.format(*line.split()[:2]) for line in volumes}
    if backups := sorted(d for d in devices if d.endswith('_bk')):
        raise Failed(f'a backup is running, read again later: {" ".join(backups)}')
    disks = [line for line in pve(f'qm config {STORAGE_VM}').splitlines() if re.match(r'virtio[12]: ', line)]
    if len(disks) != 2:
        raise Failed(f'VM {STORAGE_VM} has {len(disks)} of its 2 data disks')
    parts = {'volume groups': groups(), 'volumes': volumes, 'data disks': disks}
    if not disks_only:
        filesystems = guest(STORAGE_VM, FILESYSTEMS)
        have = {line.split()[0] for line in filesystems if len(line.split()) == 2}
        if wrong := sorted(have ^ devices):
            raise Failed(f'no filesystem UUID, or no volume, for: {" ".join(wrong)}')
        parts |= {'filesystems': filesystems, 'targets': guest(STORAGE_VM, TARGETS),
                  'allowed workers': guest(STORAGE_VM, ACLS)}
    return '\n'.join(line for name, lines in parts.items() for line in (f'== {name}', *sorted(lines)))


def read(disks_only):
    try:
        print(identity(disks_only))
    except Failed as e:
        # The time makes two failed reads differ, so their diff is never empty.
        print(f'INCOMPLETE {time.time_ns()}: {e}')
        return 1
    return 0


def expected_ids():
    try:
        run(['git', '-C', str(ROOT), 'fetch', '-q', 'origin', 'main'], timeout=20)
    except Failed as e:  # GitHub must not keep the house down
        print(f'note: the last fetched inventory is used: {e}')
    try:
        ids = {v['id'] for v in json.loads(run(['git', '-C', str(ROOT), 'show', f'origin/main:{INVENTORY}']))}
    except (ValueError, KeyError, TypeError):
        ids = set()
    if not ids:
        raise Failed('the inventory on apps main is unreadable or empty')
    return ids


def check_gauges():
    gauges = dict(line.rsplit(' ', 1) for line in guest(STORAGE_VM, GAUGES) if not line.startswith('#'))
    targets = {m[1]: v for k, v in gauges.items() if (m := re.fullmatch(r'storage_target_missing\{id="(.+)"\}', k))}
    # Out of the inventory but in its quarantine: still exported, on purpose.
    pending = {m[1] for k in gauges if (m := re.match(r'storage_pending_delete\{id="([^"]+)"', k))}
    ids = expected_ids()
    if wrong := sorted((ids ^ targets.keys()) - (pending - ids) | {i for i, v in targets.items() if float(v) != 0}):
        yield f'targets missing, or not in the inventory: {" ".join(wrong)}'
    boot = float(gauges.get('boot', 'inf'))
    if boot == float('inf'):
        yield 'the boot time is unknown'
    if not float(gauges.get('storage_last_reconcile_success_timestamp_seconds', 0)) > boot:
        yield 'no good reconcile since the boot'
    if float(gauges.get('storage_boot_check_ok', 0)) != 1:
        yield 'the boot check is not ok'
    if not float(gauges.get('storage_boot_check_timestamp_seconds', 0)) > boot:
        yield 'no boot check since the boot'


def check_services():
    state = {unit: rest for unit, *rest in (line.split() for line in guest(STORAGE_VM, SERVICES))}
    for unit in UNITS:
        name, age = state.get(unit, ('unknown', 0))
        if name != 'active':
            yield f'{unit} is {name}'
        elif int(age) < SETTLED:  # systemd shows a unit in a crash loop as active for a moment
            yield f'{unit} started {age} s ago: run this again in a minute'


def check_fenced():
    if tags := fenced_tags():
        yield f'a worker is fenced: {" ".join(tags)}'
    if any('elements' in line for line in guest(STORAGE_VM, FENCED_SET)):
        yield 'the firewall set of fenced workers is not empty'


def gate():
    reasons = []
    for check in (check_gauges, check_services, check_fenced):
        try:
            reasons += check()
        except (Failed, ValueError) as e:
            reasons.append(f'{check.__name__}: {e}')
    print('\n'.join(f'FAIL: {r}' for r in reasons) or 'PASS')
    return 1 if reasons else 0


def drain():
    try:
        masters, workers, not_ready = nodes()
        attached, sessions = in_use()
        if guest(RUNNER_VM, LOCK) != ['free']:
            raise Failed('the maintenance lock is held')
        if not_ready:
            raise Failed(f'not Ready: {" ".join(not_ready)}')
        if tags := fenced_tags():
            raise Failed(f'a worker is fenced: {" ".join(tags)}')
    except (Failed, ValueError) as e:
        print(f'REFUSED: {e}. Nothing was changed.')
        return 1
    print(f'{time.strftime("%H:%M:%S")} before: {attached} volumes attached, {sessions} sessions', flush=True)
    try:
        print(kubectl('cordon', *masters, *workers), end='', flush=True)
    except Failed as e:
        print(f'FAILED: {e}. Nothing was drained; some nodes may be cordoned.')
        return 1
    for worker in workers:
        print(f'{time.strftime("%H:%M:%S")} draining {worker}', flush=True)
        try:
            kubectl('drain', worker, *DRAIN_FLAGS, timeout=180)
        except Failed as e:  # the wait below decides, not this
            print(f'drain {worker}: {e}', flush=True)
    end = monotonic() + WAIT
    while True:
        try:
            left = in_use()
            state = '{} volumes attached, {} sessions'.format(*left)
        except (Failed, ValueError) as e:
            left, state = None, f'unread: {e}'
        print(f'{time.strftime("%H:%M:%S")} {state}', flush=True)
        if left == (0, 0):
            print('DRAINED: no volume is in use. The nodes stay cordoned.')
            return 0
        if monotonic() >= end:
            print(f'STOP: volumes are still in use after {WAIT // 60} minutes. The nodes are still cordoned.')
            return 1
        sleep(10)


def uncordon():
    if gate():
        print('REFUSED: nothing was uncordoned.')
        return 1
    try:
        masters, workers, _ = nodes()
    except Failed as e:
        print(f'REFUSED: {e}. Nothing was uncordoned.')
        return 1
    failed = 0
    for node in workers + masters:
        try:
            print(f'{time.strftime("%H:%M:%S")}', kubectl('uncordon', node), end='', flush=True)
        except Failed as e:
            print(f'FAILED: {node}: {e}', flush=True)
            failed = 1
    return failed


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('read').add_argument('--disks', action='store_true')
    for name in ('gate', 'drain', 'uncordon'):
        sub.add_parser(name)
    args = p.parse_args(argv)
    if args.command == 'read':
        return read(args.disks)
    return {'gate': gate, 'drain': drain, 'uncordon': uncordon}[args.command]()


if __name__ == '__main__':
    sys.exit(main())
