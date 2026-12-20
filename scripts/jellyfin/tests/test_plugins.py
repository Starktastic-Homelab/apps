"""Tests for scripts/jellyfin/plugins.py; run from the repo root (some tests read services/media/jellyfin)."""
import json
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plugins  # noqa: E402

G1 = "11111111-1111-1111-1111-111111111111"
G2 = "22222222-2222-2222-2222-222222222222"
A = "https://a.example/manifest.json"
B = "https://b.example/manifest.json"
HEADER = (
    "# Generated from production by .github/workflows/jellyfin-plugins.yaml: do not edit by hand.\n"
    "# One entry per plugin under /config/data/plugins (plugins bundled with the image are not listed).\n"
    "# scripts/check-jellyfin-compat.py reads it when a PR changes Jellyfin's version; see README.md.\n"
)
REPOS_XML = """  <PluginRepositories>
    <RepositoryInfo><Name>A</Name><Url>https://a.example/manifest.json</Url><Enabled>true</Enabled></RepositoryInfo>
    <RepositoryInfo><Name>Off</Name><Url>https://off.example/manifest.json</Url><Enabled>false</Enabled></RepositoryInfo>
    <RepositoryInfo><Name>B</Name><Url>https://b.example/manifest.json</Url><Enabled>true</Enabled></RepositoryInfo>
  </PluginRepositories>
"""
LS = "lscr.io/linuxserver/jellyfin"


def meta(guid, name, version, auto, status="Active"):
    # every real meta.json key, so the parser must drop the extras
    return json.dumps({
        "category": "General", "changelog": "x\ny", "description": "", "guid": guid, "name": name,
        "overview": "", "owner": "o", "targetAbi": "12.0.0.0", "timestamp": "2026-01-01T00:00:00Z",
        "version": version, "status": status, "autoUpdate": auto, "imagePath": "/x", "assemblies": [],
    }, indent=2)


def entry(name, guid, version, auto, catalogues):
    return {"name": name, "guid": guid, "version": version, "autoUpdate": auto, "catalogues": catalogues}


def values(*tags):
    images = {f"c{i}": {"image": {"repository": LS, "tag": tag}} for i, tag in enumerate(tags)}
    return {"controllers": {"main": {"containers": images, "other": {"image": {"repository": "busybox", "tag": "1"}}}}}


class RuleTests(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(plugins.parse_version("12.4.0.0"), (12, 4, 0, 0))
        self.assertEqual(plugins.parse_version("12.4"), (12, 4, 0, 0))
        for bad in ("", "abc", "1.2.3.4.5", "12.4ubu"):
            with self.assertRaises(ValueError):
                plugins.parse_version(bad)

    def test_fits(self):
        s = (12, 4, 0, 0)
        self.assertTrue(plugins.fits("12.4.0.0", s))
        self.assertTrue(plugins.fits("12.1.0.0", s))
        self.assertFalse(plugins.fits("12.5.0.0", s))
        self.assertFalse(plugins.fits("10.11.0.0", s))
        self.assertTrue(plugins.fits("13.0.0.0", (13, 0, 0, 0)))
        self.assertFalse(plugins.fits(None, s))
        self.assertFalse(plugins.fits("junk", s))

    def test_image_version_reads_linuxserver_tags(self):
        tag = "12.4ubu2604-ls63@sha256:abc"
        self.assertEqual(plugins.image_version(values(tag, tag)), (12, 4, 0, 0))
        self.assertEqual(plugins.image_version(values("12.4.1ubu2604-ls70")), (12, 4, 1, 0))

    def test_image_version_rejects_mismatched_or_missing_tags(self):
        with self.assertRaises(ValueError) as caught:
            plugins.image_version(values("12.4ubu2604-ls63", "12.5ubu2604-ls1"))
        self.assertIn("12.4ubu2604-ls63", str(caught.exception))
        self.assertIn("12.5ubu2604-ls1", str(caught.exception))
        with self.assertRaises(ValueError):
            plugins.image_version({"image": {"repository": "busybox", "tag": "1"}})
        with self.assertRaises(ValueError):
            plugins.image_version(values("latest"))

    def test_image_version_reads_the_real_values_file(self):
        v = plugins.image_version(yaml.safe_load(Path("services/media/jellyfin/values.yaml").read_text()))
        self.assertEqual(len(v), 4)
        self.assertGreaterEqual(v[0], 12)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_reads_meta_and_enabled_catalogues(self):
        snap = plugins.snapshot(meta(G1, "One", "1.0.0.0", False) + "\n" + meta(G2, "Two", "2.0.0.0", True) + "\n", REPOS_XML)
        self.assertEqual(snap["catalogues"], [A, B])
        self.assertEqual(snap["plugins"], [
            {"guid": G1, "name": "One", "version": "1.0.0.0", "autoUpdate": False},
            {"guid": G2, "name": "Two", "version": "2.0.0.0", "autoUpdate": True},
        ])

    def test_snapshot_keeps_highest_version_per_guid_and_skips_deleted(self):
        text = "\n".join([
            meta(G1, "One", "1.2.0.0", False), meta(G1, "One", "1.10.0.0", True),
            meta(G1, "One", "1.9.0.0", False), meta(G2, "Two", "2.0.0.0", True, status="Deleted"),
        ])
        snap = plugins.snapshot(text, REPOS_XML)
        self.assertEqual(snap["plugins"], [{"guid": G1, "name": "One", "version": "1.10.0.0", "autoUpdate": True}])


class InventoryTests(unittest.TestCase):
    def test_dump_layout(self):
        self.assertEqual(plugins.dump_inventory([entry("One", G1, "1.0.0.0", False, [A])]), HEADER + (
            '- name: "One"\n'
            f'  guid: "{G1}"\n'
            '  version: "1.0.0.0"\n'
            "  autoUpdate: false\n"
            "  catalogues:\n"
            f'    - "{A}"\n'))
        self.assertTrue(plugins.dump_inventory([entry("One", G1, "1.0.0.0", True, [])]).endswith(
            "  autoUpdate: true\n  catalogues: []\n"))

    def test_dump_round_trips_awkward_strings(self):
        e = entry('Odd "name": #1 — ü\\', G1, "1.0.0.0", True, [])
        self.assertEqual(plugins.load_inventory(plugins.dump_inventory([e])), [e])

    def test_load_rejects_bad_shape(self):
        good = entry("One", G1, "1.0.0.0", True, [A])
        bad_docs = [
            {"plugins": [good]},
            [{k: v for k, v in good.items() if k != "version"}],
            [dict(good, autoUpdate="true")],
            [dict(good, catalogues=A)],
            [good, dict(good, name="Other")],
        ]
        for doc in bad_docs:
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                plugins.load_inventory(yaml.safe_dump(doc))

    def test_build_inventory(self):
        snap = {"plugins": [
            {"guid": G2, "name": "beta", "version": "2.0.0.0", "autoUpdate": True},
            {"guid": G1, "name": "Alpha", "version": "1.0.0.0", "autoUpdate": False},
        ], "catalogues": [A, B]}
        catalogues = {A: [{"guid": G1}], B: [{"guid": G1}, {"guid": "x"}]}
        self.assertEqual(plugins.build_inventory(snap, catalogues), [
            entry("Alpha", G1, "1.0.0.0", False, [A, B]),
            entry("beta", G2, "2.0.0.0", True, []),
        ])

    def test_changes(self):
        old = [entry("One", G1, "1.0.0.0", False, [A]), entry("Two", G2, "2.0.0.0", True, [A])]
        new = [entry("One", G1, "1.1.0.0", True, [B]), entry("Three", "g3", "3.0.0.0", True, [A])]
        self.assertEqual(plugins.changes(old, new), [
            "One: 1.0.0.0 → 1.1.0.0", "One: auto-update off → on", "One: catalogues changed",
            "added: Three 3.0.0.0", "removed: Two 2.0.0.0",
        ])


if __name__ == "__main__":
    unittest.main()
