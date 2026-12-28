"""Tests for scripts/storage/storage-day.py: fake kubectl, ssh and git answers in the form of the 2026-12-27 rebuild."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_retained_guards as g  # noqa: E402

day = g.module('storage_day', 'scripts/storage/storage-day.py')
BOOT = 1798384000


def node(name, master=False, ready='True'):
    labels = {'node-role.kubernetes.io/control-plane': 'true'} if master else {}
    return {'metadata': {'name': name, 'labels': labels},
            'status': {'conditions': [{'type': 'Ready', 'status': ready}]}}


class World:
    """Answers every command the script may run; anything else fails the test."""

    def __init__(self):
        self.calls = []  # the kubectl commands that change something
        self.nodes = [node('master-01', master=True), node('worker-01'), node('worker-02')]
        self.attached, self.sessions, self.stuck = 2, 2, False
        self.drain_rc = self.uncordon_rc = self.cordon_rc = 0
        self.offline = False
        self.broken = {}  # guest script -> the raw answer of qm guest exec
        self.guest = {
            day.LOCK: 'free\n',
            day.VOLUMES: ('  retained bbb  uuid-b 1073741824 \n  retained aaa  uuid-a 1073741824 \n'
                          '  regen ccc  uuid-c 1073741824 \n'),
            day.GROUPS: ('  retained vg-1 249103908864 hold_fence,ledger:aaa:created,ledger:bbb:created\n'
                         '  regen vg-2 60125347840 ledger:ccc:created\n'),
            day.FILESYSTEMS: '/dev/retained/aaa fs-a\n/dev/retained/bbb fs-b\n/dev/regen/ccc fs-c\n',
            day.TARGETS: 'aaa /dev/retained/aaa\nbbb /dev/retained/bbb\nccc /dev/regen/ccc\n',
            day.ACLS: '/x/iqn:aaa/tpgt_1/acls/iqn:worker-01\n',
            day.GAUGES: '\n'.join([f'boot {BOOT}', '# HELP x y']
                                  + [f'storage_target_missing{{id="{i}"}} 0' for i in ('aaa', 'bbb', 'ccc')]
                                  + [f'storage_last_reconcile_success_timestamp_seconds {BOOT + 60}',
                                     'storage_boot_check_ok 1',
                                     f'storage_boot_check_timestamp_seconds {BOOT + 9}.25']) + '\n',
            day.SERVICES: 'rtslib-fb-targetctl active 500\nnftables active 500\nstorage-fencer active 500\n',
            day.FENCED_SET: 'table inet filter {\n\tset fenced {\n\t\ttype ipv4_addr\n\t}\n}\n',
        }
        self.config = ('ide0: local-zfs:vm-101-cloudinit,media=cdrom\nname: storage-01\n'
                       'virtio0: local-zfs:vm-101-disk-0,size=20G\n'
                       'virtio1: k3s-block:9998/vm-9998-disk-0.raw,serial=retained,size=232G\n'
                       'virtio2: k3s-block:9998/vm-9998-disk-1.raw,serial=regen,size=56G\n')
        self.inventory = json.dumps([{'id': 'aaa'}, {'id': 'bbb'}, {'id': 'ccc'}])

    def edit(self, script, old, new):
        assert old in self.guest[script], old
        self.guest[script] = self.guest[script].replace(old, new)

    def __call__(self, argv, stdin=None, timeout=60):
        if argv[0] == 'kubectl':
            return self.kubectl(argv[1:])
        if argv[0] == 'git':
            if 'fetch' in argv and self.offline:
                raise day.Failed('git: no network')
            return '' if 'fetch' in argv else self.inventory
        assert argv[0] == 'ssh', argv
        if argv[-1] == 'qm config 101':
            return self.config
        assert ('guest exec 300 ' in argv[-1]) == (stdin == day.LOCK), argv
        if stdin in self.broken:
            return self.broken[stdin]
        out = f'{self.sessions}\n' if stdin == day.SESSIONS else self.guest[stdin]
        return json.dumps({'exited': 1, 'exitcode': 0, 'out-data': out})

    def kubectl(self, args):
        if args[:2] == ['get', 'nodes']:
            return json.dumps({'items': self.nodes})
        if args[:2] == ['get', 'volumeattachments']:
            ours = [{'spec': {'attacher': day.DRIVER}}] * self.attached
            return json.dumps({'items': ours + [{'spec': {'attacher': 'other'}}]})
        self.calls.append(args)
        if args[0] == 'drain' and not self.stuck:
            self.attached = self.sessions = 0
        if getattr(self, args[0] + '_rc'):
            raise day.Failed(f'{args[0]} failed')
        return ''


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.clock = 0.0
        for name, value in (('run', self.w), ('sleep', self.sleep), ('monotonic', lambda: self.clock)):
            p = mock.patch.object(day, name, value)
            p.start()
            self.addCleanup(p.stop)

    def sleep(self, seconds):
        self.clock += seconds

    def main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = day.main(list(args))
        return rc, out.getvalue()


class Read(Base):
    def test_same_state_gives_the_same_bytes(self):
        first = self.main('read')
        self.w.guest[day.VOLUMES] = '\n'.join(reversed(self.w.guest[day.VOLUMES].splitlines())) + '\n'
        self.assertEqual(first, self.main('read'))
        self.assertEqual(first[0], 0)
        for text in ('uuid-a', 'vg-1', 'hold_fence', 'fs-c', 'aaa /dev/retained/aaa', 'acls/iqn:worker-01',
                     'virtio1: k3s-block:9998', 'virtio2: k3s-block:9998'):
            self.assertIn(text, first[1])
        self.assertNotIn('virtio0', first[1])  # a new root disk is the point of the rebuild

    def test_every_change_shows(self):
        before = self.main('read')[1]
        for script, old, new in ((day.VOLUMES, 'uuid-a', 'uuid-x'), (day.VOLUMES, 'uuid-a 1073741824', 'uuid-a 5'),
                                 (day.GROUPS, 'vg-1', 'vg-9'), (day.GROUPS, 'hold_fence,', ''),
                                 (day.FILESYSTEMS, 'fs-a', 'fs-x'), (day.TARGETS, 'ccc /dev/regen/ccc\n', ''),
                                 (day.ACLS, 'worker-01', 'worker-02')):
            with self.subTest(new=new, old=old):
                kept = self.w.guest[script]
                self.w.edit(script, old, new)
                rc, after = self.main('read')
                self.assertEqual(rc, 0)
                self.assertNotEqual(before, after)
                self.w.guest[script] = kept
        self.w.config = self.w.config.replace('size=232G', 'size=233G')
        self.assertNotEqual(before, self.main('read')[1])

    def test_disks_reads_nothing_that_needs_an_export(self):
        for script in (day.FILESYSTEMS, day.TARGETS, day.ACLS):
            del self.w.guest[script]  # asked for: KeyError
        rc, out = self.main('read', '--disks')
        self.assertEqual(rc, 0)
        for text in ('uuid-a', 'vg-1', 'virtio2: '):
            self.assertIn(text, out)

    def test_a_failed_part_prints_no_identity_and_never_compares_equal(self):
        answers = ('not json', json.dumps({'exited': 0, 'pid': 7}),
                   json.dumps({'exited': 1, 'exitcode': 5, 'out-data': 'x', 'err-data': 'boom'}),
                   json.dumps({'exited': 1, 'exitcode': 0, 'out-data': 'x', 'out-truncated': 1}),
                   json.dumps({'exited': 1, 'exitcode': 0}))
        for script in (day.VOLUMES, day.GROUPS, day.FILESYSTEMS, day.TARGETS, day.ACLS):
            for answer in answers:
                with self.subTest(script=script, answer=answer):
                    self.w.broken = {script: answer}
                    first, second = self.main('read'), self.main('read')
                    self.assertEqual((first[0], second[0]), (1, 1))
                    self.assertTrue(first[1].startswith('INCOMPLETE '))
                    self.assertNotIn('uuid-a', first[1])
                    self.assertNotEqual(first[1], second[1])  # two failed reads must not diff as equal

    def test_refuses_a_half_read(self):
        for script, old, new, why in (
                (day.FILESYSTEMS, 'fs-b', '', 'bbb'),  # no filesystem UUID
                (day.FILESYSTEMS, '/dev/retained/bbb fs-b\n', '', 'bbb'),
                (day.VOLUMES, 'ccc ', 'ccc_bk ', 'backup'),
                (day.GROUPS, '  regen vg-2 60125347840 ledger:ccc:created\n', '', 'regen')):
            with self.subTest(why=why, new=new):
                kept = self.w.guest[script]
                self.w.edit(script, old, new)
                rc, out = self.main('read')
                self.assertEqual(rc, 1)
                self.assertIn(why, out)
                self.w.guest[script] = kept
        self.w.config = self.w.config.replace('virtio2', 'unused0')
        self.assertEqual(self.main('read', '--disks')[0], 1)


class Drain(Base):
    def test_cordons_every_node_then_drains_the_workers(self):
        rc, out = self.main('drain')
        self.assertEqual(rc, 0, out)
        flags = ['--ignore-daemonsets', '--delete-emptydir-data', '--disable-eviction', '--timeout=120s']
        self.assertEqual(self.w.calls, [['cordon', 'master-01', 'worker-01', 'worker-02'],
                                        ['drain', 'worker-01', *flags], ['drain', 'worker-02', *flags]])

    def test_each_refusal_changes_nothing(self):
        def lock(w): w.guest[day.LOCK] = 'held\n'
        def lock_unread(w): w.broken = {day.LOCK: 'x'}
        def not_ready(w): w.nodes[2] = node('worker-02', ready='Unknown')
        def fenced(w): w.edit(day.GROUPS, 'hold_fence', 'fenced:worker-01:b00t')
        def groups_unread(w): w.broken = {day.GROUPS: 'x'}
        def sessions_unread(w): w.broken = {day.SESSIONS: 'x'}
        def no_worker(w): w.nodes = w.nodes[:1]
        def no_master(w): w.nodes = w.nodes[1:]
        for change in (lock, lock_unread, not_ready, fenced, groups_unread, sessions_unread, no_worker, no_master):
            with self.subTest(change.__name__):
                self.setUp()
                change(self.w)
                rc, out = self.main('drain')
                self.assertEqual((rc, self.w.calls), (1, []))
                self.assertIn('Nothing was changed', out)

    def test_a_failed_cordon_drains_nothing(self):
        self.w.cordon_rc = 1
        self.assertEqual(self.main('drain')[0], 1)
        self.assertEqual([c[0] for c in self.w.calls], ['cordon'])

    def test_a_failed_drain_command_is_not_the_gate(self):
        self.w.drain_rc = 1
        self.assertEqual(self.main('drain')[0], 0)
        self.assertEqual([c[0] for c in self.w.calls], ['cordon', 'drain', 'drain'])

    def test_a_timeout_or_an_unread_count_never_passes_and_never_uncordons(self):
        real = World.kubectl

        def lose_sessions(w, args):
            if args[0] == 'drain':
                w.broken = {day.SESSIONS: 'x'}
            return real(w, args)

        def only_sessions_left(w, args):
            out = real(w, args)
            if args[0] == 'drain':
                w.sessions = 1
            return out

        for name, patch in (('stuck', None), ('unread', lose_sessions), ('sessions', only_sessions_left)):
            with self.subTest(name):
                self.setUp()
                self.w.stuck = name == 'stuck'
                with mock.patch.object(World, 'kubectl', patch or real):
                    rc, out = self.main('drain')
                self.assertEqual(rc, 1)
                self.assertIn('still cordoned', out)
                self.assertGreaterEqual(self.clock, 600)
                self.assertNotIn('uncordon', [c[0] for c in self.w.calls])


class Gate(Base):
    def test_pass(self):
        self.assertEqual(self.main('gate'), (0, 'PASS\n'))

    def test_a_volume_that_waits_for_deletion_stays_exported(self):
        row = 'storage_target_missing{id="old"} %d\nstorage_pending_delete{id="old",since="1798481315"} 1\n'
        self.w.guest[day.GAUGES] += row % 0
        self.assertEqual(self.main('gate'), (0, 'PASS\n'))
        self.w.edit(day.GAUGES, '{id="old"} 0', '{id="old"} 1')
        self.assertEqual(self.main('gate')[0], 1)

    def test_without_github_it_uses_the_last_fetched_inventory_and_says_so(self):
        self.w.offline = True
        rc, out = self.main('gate')
        self.assertEqual(rc, 0)
        self.assertIn('last fetched inventory', out)

    def test_each_reason_alone(self):
        old = f'success_timestamp_seconds {BOOT + 60}'
        for script, was, now, why in (
                (day.GAUGES, 'storage_target_missing{id="bbb"} 0', 'storage_target_missing{id="bbb"} 1', 'bbb'),
                (day.GAUGES, 'storage_target_missing{id="bbb"} 0\n', '', 'bbb'),
                (day.GAUGES, 'id="bbb"', 'id="zzz"', 'zzz'),
                (day.GAUGES, old, f'success_timestamp_seconds {BOOT - 1}', 'reconcile'),
                (day.GAUGES, 'storage_last_reconcile_' + old + '\n', '', 'reconcile'),
                (day.GAUGES, old, 'success_timestamp_seconds NaN', 'reconcile'),
                (day.GAUGES, 'storage_boot_check_ok 1', 'storage_boot_check_ok 0', 'boot check'),
                (day.GAUGES, f'{BOOT + 9}.25', f'{BOOT - 9}.25', 'boot check'),
                (day.GAUGES, f'boot {BOOT}\n', '', 'boot'),
                (day.SERVICES, 'nftables active', 'nftables failed', 'nftables'),
                (day.SERVICES, 'storage-fencer active 500\n', '', 'storage-fencer'),
                (day.SERVICES, 'storage-fencer active 500', 'storage-fencer active 3', 'storage-fencer'),  # a crash loop
                (day.FENCED_SET, 'ipv4_addr\n', 'ipv4_addr\n\t\telements = { 10.9.7.11 }\n', 'fenced'),
                (day.GROUPS, 'hold_fence', 'fenced:worker-01:b00t', 'fenced')):
            with self.subTest(was=was, now=now):
                kept = self.w.guest[script]
                self.w.edit(script, was, now)
                rc, out = self.main('gate')
                self.assertEqual(rc, 1)
                self.assertNotIn('PASS', out)
                self.assertIn(why, out)
                self.w.guest[script] = kept

    def test_unreadable_or_empty_is_a_fail_and_the_other_reasons_still_show(self):
        for script in (day.GAUGES, day.SERVICES, day.FENCED_SET, day.GROUPS):
            with self.subTest(script=script):
                self.w.broken = {script: 'x'}
                self.assertEqual(self.main('gate')[0], 1)
        self.w.edit(day.SERVICES, 'nftables active', 'nftables failed')
        self.w.broken = {day.GAUGES: 'x'}
        self.assertIn('nftables', self.main('gate')[1])
        self.w = World()
        with mock.patch.object(day, 'run', self.w):
            for bad in ('[]', 'x', '{"message": "no"}'):
                self.w.inventory = bad
                self.assertEqual(self.main('gate')[0], 1, bad)


class Uncordon(Base):
    def test_the_workers_first_then_the_master(self):
        self.assertEqual(self.main('uncordon')[0], 0)
        self.assertEqual(self.w.calls, [['uncordon', 'worker-01'], ['uncordon', 'worker-02'],
                                        ['uncordon', 'master-01']])

    def test_a_failed_gate_changes_nothing(self):
        self.w.edit(day.GAUGES, 'storage_boot_check_ok 1', 'storage_boot_check_ok 0')
        rc, out = self.main('uncordon')
        self.assertEqual((rc, self.w.calls), (1, []))
        self.assertIn('boot check', out)

    def test_a_failed_uncordon_tries_the_others_and_fails(self):
        self.w.uncordon_rc = 1
        self.assertEqual(self.main('uncordon')[0], 1)
        self.assertEqual(len(self.w.calls), 3)


class GuestShell(unittest.TestCase):
    """The real shell text on a copy of the folder tree: the fakes above cannot catch a mistake in it."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)

    def sh(self, script):
        for path in ('/var/lib/homelab-maintenance', '/sys/kernel/config'):
            script = script.replace(path, f'{self.root}{path}')
        return subprocess.run(day.SHELL.split(), input=script, capture_output=True, text=True)

    def target(self, id, logged_in=True):
        tpg = self.root / f'sys/kernel/config/target/iscsi/iqn.2026-11.net.example.storage:{id}/tpgt_1'
        store = self.root / f'sys/kernel/config/target/core/iblock_0/{id}'
        for d in (tpg / 'acls/iqn.x:worker-01', tpg / 'acls/iqn.x:worker-02', tpg / 'lun/lun_0/statistics', store):
            d.mkdir(parents=True)
        (store / 'udev_path').write_text(f'/dev/retained/{id}')
        (tpg / 'lun/lun_0/abc').symlink_to(store)
        (tpg / 'lun/lun_0/alua_tg_pt_gp').write_text('')
        (tpg / 'dynamic_sessions').write_text('')
        (tpg / 'acls/iqn.x:worker-01/info').write_text(
            'Session State: TARG_SESS_STATE_LOGGED_IN\n' if logged_in else 'No active iSCSI Session\n')
        (tpg / 'acls/iqn.x:worker-02/info').write_text('No active iSCSI Session\n')
        return tpg

    def test_lock(self):
        self.assertNotEqual(self.sh(day.LOCK).returncode, 0)  # no state folder: unknown, not free
        state = self.root / 'var/lib/homelab-maintenance'
        state.mkdir(parents=True)
        self.assertEqual(self.sh(day.LOCK).stdout, 'free\n')
        (state / 'operation.json').write_text('{"nonce": "s3cret"}')
        self.assertEqual(self.sh(day.LOCK).stdout, 'held\n')

    def test_sessions(self):
        self.assertNotEqual(self.sh(day.SESSIONS).returncode, 0)  # no target at all: unknown, not zero
        self.target('aaa', logged_in=False)
        self.assertEqual(self.sh(day.SESSIONS).stdout, '0\n')
        tpg = self.target('bbb')
        self.assertEqual(self.sh(day.SESSIONS).stdout, '1\n')
        (tpg / 'acls/iqn.x:worker-02/info').write_text('Session State: TARG_SESS_STATE_FAILED\n')
        self.assertEqual(self.sh(day.SESSIONS).stdout, '2\n')  # a broken session is still a session
        (tpg / 'acls/iqn.x:worker-02/info').write_text('No active iSCSI Session\n')
        (tpg / 'dynamic_sessions').write_text('iqn.y:stranger\n')
        self.assertEqual(self.sh(day.SESSIONS).stdout, '2\n')

    def test_targets_and_acls(self):
        self.assertNotEqual(self.sh(day.TARGETS).returncode, 0)
        self.assertNotEqual(self.sh(day.ACLS).returncode, 0)
        self.target('bbb')
        self.target('aaa')
        self.assertEqual(self.sh(day.TARGETS).stdout, 'aaa /dev/retained/aaa\nbbb /dev/retained/bbb\n')
        self.assertEqual(len(self.sh(day.ACLS).stdout.splitlines()), 4)

    def test_ascii(self):
        for name, value in vars(day).items():
            if name.isupper() and isinstance(value, str):
                self.assertTrue(value.isascii(), name)  # a non-ASCII byte hangs the guest agent


if __name__ == '__main__':
    unittest.main()
