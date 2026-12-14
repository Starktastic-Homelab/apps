"""The gate accepts every enrollment a Pod names, from one consistent read, and fails closed otherwise."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts' / 'postgres-enrollment'))
import prepare  # noqa: E402
import completion_gate as gate  # noqa: E402

MAIN = {'id': 'app-main', 'database': 'app_main', 'role': 'app_main'}
LOG = {'id': 'app-log', 'database': 'app_log', 'role': 'app_log'}


def cluster(*declared):
    """The two objects the gate reads, for an enrollment of `declared` whose full hook sync succeeded."""
    config = {'version': 1, 'expectedSystemIdentifier': '1',
              'entries': [{**e, 'mode': 'new', 'passwordKey': e['id'] + '-password'} for e in declared]}
    configmap = prepare.render_configmap(config, {'k': 'ciphertext'})
    configmap['metadata'].update(uid='u', resourceVersion='1')
    hook = {'group': 'batch', 'kind': 'Job', 'namespace': 'databases', 'hookType': 'Sync', 'hookPhase': 'Succeeded',
            'name': gate.hook_name(configmap['data']['acceptance-generation'])}
    application = {'metadata': {'name': 'postgres', 'namespace': 'argocd'},
                   'status': {'sync': {'status': 'Synced', 'revisions': ['r']}, 'health': {'status': 'Healthy'},
                              'operationState': {'phase': 'Succeeded', 'operation': {'sync': {}},
                                                 'syncResult': {'revisions': ['r'], 'resources': [hook]}}}}
    return {gate.CONFIG_PATH: configmap, gate.APPLICATION_PATH: application}.__getitem__


class Acceptance(unittest.TestCase):
    def test_every_named_enrollment_must_be_declared(self):
        self.assertTrue(gate.check_once(cluster(MAIN, LOG), [MAIN]))
        self.assertTrue(gate.check_once(cluster(MAIN, LOG), [MAIN, LOG]))
        self.assertFalse(gate.check_once(cluster(MAIN), [MAIN, LOG]))
        self.assertFalse(gate.check_once(cluster(MAIN, LOG), [MAIN, {**LOG, 'role': 'other'}]))

    def test_no_identity_is_never_accepted(self):
        self.assertFalse(gate.check_once(cluster(MAIN), []))

    def test_main_pairs_repeated_arguments_in_order(self):
        argv = ['gate', '--id', 'app-main', '--database', 'app_main', '--role', 'app_main',
                '--id', 'app-log', '--database', 'app_log', '--role', 'app_log']
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(gate, 'APIReader'), \
                mock.patch.object(gate, 'check_once', return_value=True) as check:
            self.assertEqual(gate.main(), 0)
        self.assertEqual(check.call_args.args[1], [MAIN, LOG])

    def test_main_rejects_unpaired_arguments(self):
        argv = ['gate', '--id', 'app-main', '--database', 'app_main', '--role', 'app_main', '--id', 'app-log']
        with mock.patch.object(sys, 'argv', argv), mock.patch('sys.stderr'), self.assertRaises(SystemExit) as exit:
            gate.main()
        self.assertEqual(exit.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
