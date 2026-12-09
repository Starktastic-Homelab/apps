"""The shared Postgres (bitnami, retained volume) must stop cleanly when its pod is deleted, e.g. by a node drain.

postgres is PID 1, so the pod's SIGTERM is a smart shutdown: it waits for every client to disconnect, and with ~80
clients it never finished inside the default 30 s grace. On the 2026-12-09 rebuild drain it was SIGKILLed and started
with "database system was not properly shut down; automatic recovery in progress". A preStop fast stop (disconnects
clients, writes the shutdown checkpoint) inside a longer grace fixes that. The grace must stay under the D41 drain's
--timeout=120s per node.
"""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
PRIMARY = yaml.safe_load((ROOT / 'infrastructure/controllers/databases/postgres/values.yaml').read_text())['primary']
DRAIN_TIMEOUT = 120
# Kubelet graceful node shutdown (configz on the workers): 1m30s total, 40s reserved for critical pods, so a
# non-critical pod such as this one gets 50 s on a host reboot or qmshutdown, whatever its own grace says.
NODE_SHUTDOWN_BUDGET = 90 - 40


class PostgresCleanStopTests(unittest.TestCase):
    def test_prestop_fast_stop(self):
        cmd = PRIMARY['lifecycleHooks']['preStop']['exec']['command']
        self.assertEqual(cmd[:2], ['/opt/bitnami/postgresql/bin/pg_ctl', 'stop'])
        self.assertEqual(cmd[cmd.index('-D') + 1], '/bitnami/postgresql/data')
        self.assertEqual(cmd[cmd.index('-m') + 1], 'fast')
        self.assertIn('-w', cmd)

    def test_grace_covers_the_stop_and_fits_the_drain(self):
        grace = PRIMARY['terminationGracePeriodSeconds']
        cmd = PRIMARY['lifecycleHooks']['preStop']['exec']['command']
        wait = int(cmd[cmd.index('-t') + 1])
        self.assertLess(wait, grace)
        self.assertLess(wait, NODE_SHUTDOWN_BUDGET)
        self.assertLess(grace, DRAIN_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
