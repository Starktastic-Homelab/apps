"""D23: the migration tool host's ServiceAccount (ADR 0017, Task 4.0 Step 7). Deleted with the tool in Task 5.9."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
MANIFESTS = ROOT / 'infrastructure/system/democratic-csi/manifests'
DOCS = list(yaml.safe_load_all((MANIFESTS / 'storage-cutover.yaml').read_text()))
BY = {(d['kind'], d['metadata']['name']): d for d in DOCS}
# The namespaced RoleBindings live in base-configs (not in the RollingSync): democratic-csi syncs in the 'controllers'
# step, before the 'services' apps create media, operations and home-automation (2026-12-09 rebuild deadlock).
BINDINGS_FILE = ROOT / 'infrastructure/base-configs/templates/storage-cutover-rolebindings.yaml'
BINDINGS = list(yaml.safe_load_all(BINDINGS_FILE.read_text()))
SA = [{'kind': 'ServiceAccount', 'name': 'storage-cutover', 'namespace': 'democratic-csi'}]
# The 4.W cutover namespaces (all 33 rows).
CUTOVER_NS = ['databases', 'home-automation', 'media', 'monitoring', 'operations']
RO = ['get', 'list']


def rules(name):
    role = BY['ClusterRole', name]
    return {(g, r): sorted(x['verbs']) for x in role['rules'] for g in x['apiGroups'] for r in x['resources']}


class CutoverRbacTests(unittest.TestCase):
    def test_cluster_rules(self):
        # Read what the tool lists (migrate_volume.py collect, collect_labelled) and what apply GETs; create only the
        # cluster-scoped kind it renders.
        self.assertEqual(rules('storage-cutover'), {
            ('', 'pods'): RO, ('', 'persistentvolumes'): ['create', 'get', 'list'],
            ('', 'persistentvolumeclaims'): RO, ('', 'configmaps'): RO, ('batch', 'jobs'): RO,
            ('batch', 'cronjobs'): RO, ('apps', 'deployments'): RO, ('apps', 'statefulsets'): RO,
            ('storage.k8s.io', 'volumeattachments'): RO})

    def test_namespaced_create_only_in_cutover_namespaces(self):
        self.assertEqual(rules('storage-cutover-create'), {
            ('', 'persistentvolumeclaims'): ['create'], ('', 'configmaps'): ['create'], ('batch', 'jobs'): ['create']})
        bindings = [d for d in BINDINGS if d['kind'] == 'RoleBinding']
        self.assertEqual(len(bindings), len(BINDINGS))
        self.assertEqual(sorted(b['metadata']['namespace'] for b in bindings), CUTOVER_NS)
        for b in bindings:
            self.assertEqual(b['metadata']['name'], 'storage-cutover-create')
            self.assertEqual(b['roleRef'], {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'ClusterRole',
                                            'name': 'storage-cutover-create'})
            self.assertEqual(b['subjects'], SA)

    def test_no_namespaced_binding_in_the_rollingsync_app(self):
        # A RoleBinding here would fail democratic-csi's sync on a fresh cluster and hold every 'services' app.
        self.assertFalse([d for d in DOCS if d['metadata'].get('namespace') not in (None, 'democratic-csi')])
        self.assertNotIn('{{', BINDINGS_FILE.read_text())  # plain YAML inside the base-configs chart

    def test_no_escalation(self):
        # No patch/update (an apply never changes a live object), no delete (teardowns are [K] admin steps),
        # no secrets, no wildcards.
        for name in ('storage-cutover', 'storage-cutover-create'):
            for x in BY['ClusterRole', name]['rules']:
                self.assertNotIn('*', x['verbs'] + x['resources'] + x['apiGroups'])
                self.assertFalse({'patch', 'update', 'delete', 'deletecollection', 'escalate', 'bind',
                                  'impersonate'} & set(x['verbs']))
                self.assertNotIn('secrets', x['resources'])

    def test_binding_and_no_token_secret(self):
        self.assertEqual(BY['ServiceAccount', 'storage-cutover']['metadata']['namespace'], 'democratic-csi')
        b = BY['ClusterRoleBinding', 'storage-cutover']
        self.assertEqual(b['roleRef'], {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'ClusterRole',
                                        'name': 'storage-cutover'})
        self.assertEqual(b['subjects'], SA)
        self.assertEqual([d for d in DOCS if d['kind'] == 'ClusterRoleBinding'], [b])
        # Ben mints a bound, expiring token (kubectl create token); no long-lived token Secret in git.
        self.assertFalse([d for d in DOCS if d['kind'] == 'Secret'])

    def test_kustomization_lists_it(self):
        k = yaml.safe_load((MANIFESTS / 'kustomization.yaml').read_text())
        self.assertIn('storage-cutover.yaml', k['resources'])


if __name__ == '__main__':
    unittest.main()
