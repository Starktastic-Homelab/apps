"""Tests for scripts/jellyfin/plugins.py; run from the repo root (some tests read services/media/jellyfin)."""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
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


CAT = {A: [
    {"guid": G1, "name": "One", "versions": [
        {"version": "2.0.0.0", "targetAbi": "12.4.0.0"}, {"version": "1.0.0.0", "targetAbi": "12.0.0.0"},
        {"version": "3.0.0.0", "targetAbi": "13.0.0.0"}]},
    {"guid": G2, "name": "Two", "versions": [{"version": "5.0.0.0", "targetAbi": "13.0.0.0"}]},
], B: [{"guid": G1, "name": "One", "versions": [{"version": "9.0.0.0", "targetAbi": "14.0.0.0"}]}]}


class Fake:
    """A fetch over a dict that records every (url, server) call."""

    def __init__(self, catalogues=CAT, down=()):
        self.catalogues, self.down, self.calls = catalogues, set(down), []

    def __call__(self, url, server):
        self.calls.append((url, server))
        if url in self.down:
            raise plugins.CatalogueError("down")
        return self.catalogues[url]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/manifest.json" and self.headers.get("User-Agent") == "Jellyfin-Server/12.4.0":
            self.send_response(302)
            self.send_header("Location", "/12/manifest.json")
            self.end_headers()
            return
        status, body = {
            "/manifest.json": (200, b"[]"), "/12/manifest.json": (200, b'[{"guid": "g"}]'),
            "/notjson": (200, b"not json"), "/object": (200, b'{"a": 1}'),
        }.get(self.path, (404, b"missing"))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class FetchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def test_fetch_sends_server_user_agent_and_follows_redirect(self):
        self.assertEqual(plugins.fetch_catalogue(f"{self.url}/manifest.json", (12, 4, 0, 0)), [{"guid": "g"}])
        self.assertEqual(plugins.fetch_catalogue(f"{self.url}/manifest.json", (12, 5, 0, 0)), [])

    def test_fetch_errors(self):
        for url in (f"{self.url}/missing", f"{self.url}/notjson", f"{self.url}/object", "http://127.0.0.1:1/x"):
            with self.subTest(url=url), self.assertRaises(plugins.CatalogueError):
                plugins.fetch_catalogue(url, (12, 4, 0, 0))

    def test_fetch_names_where_a_non_json_answer_came_from(self):
        with self.assertRaises(plugins.CatalogueError) as caught:
            plugins.fetch_catalogue(f"{self.url}/notjson", (12, 4, 0, 0))
        self.assertEqual(str(caught.exception), f"not JSON (answered from {self.url}/notjson)")


class BumpTests(unittest.TestCase):
    def test_bump_passes_when_every_plugin_has_a_fitting_build(self):
        entries = [entry("One", G1, "2.0.0.0", True, [A]), entry("One-hand", G1, "1.0.0.0", False, [A])]
        self.assertEqual(plugins.check_bump(entries, (12, 4, 0, 0), Fake()), ([], []))

    def test_bump_fails_when_no_build_fits(self):
        failures, _ = plugins.check_bump([entry("Two", G2, "5.0.0.0", True, [A])], (12, 4, 0, 0), Fake())
        self.assertEqual(failures, ["Two: no build for Jellyfin 12.4.0 (newest targets 13.0.0.0)"])

    def test_bump_notes_hand_updated_plugin_needing_update(self):
        failures, notes = plugins.check_bump([entry("One", G1, "2.0.0.0", False, [A])], (13, 0, 0, 0), Fake())
        self.assertEqual((failures, notes), ([], ["update One to 3.0.0.0 by hand with this bump"]))

    def test_bump_notes_when_installed_build_no_longer_listed(self):
        failures, notes = plugins.check_bump([entry("One", G1, "1.5.0.0", False, [A])], (12, 4, 0, 0), Fake())
        self.assertEqual((failures, notes), ([], ["update One to 2.0.0.0 by hand with this bump"]))

    def test_bump_fails_on_unreachable_catalogue_once(self):
        fake = Fake(down=[A])
        entries = [entry("One", G1, "2.0.0.0", True, [A]), entry("Two", G2, "5.0.0.0", True, [A])]
        self.assertEqual(plugins.check_bump(entries, (12, 4, 0, 0), fake)[0], [f"catalogue {A}: down"])
        self.assertEqual(len(fake.calls), 1)

    def test_bump_fails_without_catalogue(self):
        entries = [entry("One", G1, "2.0.0.0", True, []), entry("Nine", "g9", "1.0.0.0", True, [A])]
        self.assertEqual(plugins.check_bump(entries, (12, 4, 0, 0), Fake())[0], [
            "One: in no enabled catalogue", f"Nine: not listed by {A}"])

    def test_bump_tolerates_malformed_versions(self):
        odd = "https://odd.example/manifest.json"
        catalogue = {odd: [
            {"guid": "m1", "versions": "nope"}, {"guid": "m2", "versions": [{"version": "1.0.0.0"}]},
            {"guid": "m3", "versions": [{"targetAbi": "12.0.0.0"}]}, {"guid": "m4", "versions": ["text", None]},
            "not a plugin",
        ]}
        entries = [entry(f"M{i}", f"m{i}", "1.0.0.0", True, [odd]) for i in range(1, 5)]
        failures, _ = plugins.check_bump(entries, (12, 4, 0, 0), Fake(catalogue))
        self.assertEqual(len(failures), 4)
        self.assertTrue(all("no build for Jellyfin 12.4.0" in line for line in failures))

    def test_bump_unions_versions_across_catalogues(self):
        self.assertEqual(plugins.check_bump([entry("One", G1, "9.0.0.0", True, [A, B])], (14, 0, 0, 0), Fake())[0], [])
        self.assertEqual(len(plugins.check_bump([entry("One", G1, "9.0.0.0", True, [A])], (14, 0, 0, 0), Fake())[0]), 1)

    def test_updates_lists_newer_fitting_builds_for_hand_updated_only(self):
        self.assertEqual(plugins.available_updates(
            [entry("One", G1, "1.0.0.0", False, [A]), entry("One-auto", G1, "1.0.0.0", True, [A]),
             entry("Two", G2, "5.0.0.0", False, [A])], (12, 4, 0, 0), Fake()),
            ["One 1.0.0.0 → 2.0.0.0 (targets 12.4.0.0)"])


class SyncTests(unittest.TestCase):
    SNAP = {"plugins": [{"guid": G1, "name": "One", "version": "1.0.0.0", "autoUpdate": False}], "catalogues": [A]}

    def test_sync_builds_inventory_body_and_updates(self):
        fake = Fake()
        old = plugins.dump_inventory([entry("One", G1, "0.9.0.0", False, [A])])
        inventory, body, updates = plugins.sync(self.SNAP, values("12.4ubu2604-ls63"), old, fake)
        self.assertEqual(inventory, plugins.dump_inventory(plugins.build_inventory(self.SNAP, {A: CAT[A]})))
        self.assertTrue(body.startswith("Production's Jellyfin plugins differ from"))
        self.assertIn("- One: 0.9.0.0 → 1.0.0.0\n", body)
        self.assertIn("running Jellyfin 12.4.0:\n\n- One 1.0.0.0 → 2.0.0.0 (targets 12.4.0.0)\n", updates)
        self.assertEqual({server for _url, server in fake.calls}, {(12, 4, 0, 0)})

    def test_sync_body_when_old_missing(self):
        auto = {"plugins": [dict(self.SNAP["plugins"][0], autoUpdate=True)], "catalogues": [A]}
        _inventory, body, updates = plugins.sync(auto, values("12.4ubu2604-ls63"), None, Fake())
        self.assertIn("- added: One 1.0.0.0\n", body)
        self.assertEqual(updates, "")

    def test_cli_sync_writes_nothing_when_a_catalogue_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "snap.json").write_text(json.dumps(dict(self.SNAP, catalogues=["http://127.0.0.1:1/x"])))
            (tmp / "values.yaml").write_text(yaml.safe_dump(values("12.4ubu2604-ls63")))
            old = plugins.dump_inventory([entry("One", G1, "0.9.0.0", False, [A])])
            (tmp / "plugins.yaml").write_text(old)
            with contextlib.redirect_stderr(io.StringIO()):
                code = plugins.main([
                    "sync", str(tmp / "snap.json"), "--values", str(tmp / "values.yaml"),
                    "--inventory", str(tmp / "plugins.yaml"), "--body", str(tmp / "body.md"),
                    "--updates", str(tmp / "updates.md")])
            self.assertEqual(code, 1)
            self.assertEqual((tmp / "plugins.yaml").read_text(), old)
            self.assertFalse((tmp / "body.md").exists())
            self.assertFalse((tmp / "updates.md").exists())

    def test_cli_snapshot_prints_single_line_json(self):
        text = meta(G1, "One", "1.0.0.0", False) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "meta.txt").write_text(text)
            (Path(tmp) / "repos.xml").write_text(REPOS_XML)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = plugins.main(["snapshot", str(Path(tmp) / "meta.txt"), str(Path(tmp) / "repos.xml")])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().count("\n"), 1)
        self.assertEqual(json.loads(out.getvalue()), plugins.snapshot(text, REPOS_XML))


def explode(_url, _server):
    raise AssertionError("catalogue fetched")


class CheckPrTests(unittest.TestCase):
    V124 = values("12.4ubu2604-ls63")
    INV = plugins.dump_inventory([entry("One", G1, "2.0.0.0", True, [A])])

    def test_check_pr_skips_catalogues_without_version_change(self):
        self.assertEqual(plugins.check_pr(self.V124, self.V124, self.INV, self.INV, explode),
                         ([], ["No Jellyfin version change: plugin catalogues not fetched"]))

    def test_check_pr_rebuild_only_tag_bump_does_not_fetch(self):
        failures, _ = plugins.check_pr(values("12.4ubu2604-ls64"), self.V124, self.INV, self.INV, explode)
        self.assertEqual(failures, [])

    def test_check_pr_new_inventory_validates_shape_only(self):
        failures, notes = plugins.check_pr(self.V124, self.V124, self.INV, None, explode)
        self.assertEqual(failures, [])
        self.assertTrue(notes[0].startswith("plugins.yaml changed: 1 plugins"), notes)
        self.assertEqual(notes[1], f"One 2.0.0.0: {A}")

    def test_check_pr_checks_catalogues_on_version_change(self):
        fake = Fake()
        inventory = plugins.dump_inventory([entry("One", G1, "2.0.0.0", True, [A]), entry("Two", G2, "5.0.0.0", True, [A])])
        failures, notes = plugins.check_pr(values("12.5ubu2604-ls1"), self.V124, inventory, inventory, fake)
        self.assertEqual(failures, ["Two: no build for Jellyfin 12.5.0 (newest targets 13.0.0.0)"])
        self.assertEqual(notes[0], "Jellyfin 12.4.0 → 12.5.0: checked 2 plugins against their catalogues")
        self.assertEqual({server for _url, server in fake.calls}, {(12, 5, 0, 0)})

    def test_check_pr_missing_main_values_counts_as_change(self):
        fake = Fake()
        failures, notes = plugins.check_pr(self.V124, None, self.INV, self.INV, fake)
        self.assertEqual(failures, [])
        self.assertEqual(notes[0], "Jellyfin new → 12.4.0: checked 1 plugins against their catalogues")
        self.assertTrue(fake.calls)

    def test_check_pr_reports_shape_errors(self):
        failures, _ = plugins.check_pr(self.V124, self.V124, "- name: x\n", self.INV, explode)
        self.assertEqual(len(failures), 1)
        self.assertIn("needs exactly the keys", failures[0])


class FixPassTests(unittest.TestCase):
    def test_sync_names_the_catalogue_that_failed(self):
        snap = {"plugins": [{"guid": G1, "name": "One", "version": "1.0.0.0", "autoUpdate": False}], "catalogues": [A]}
        with self.assertRaises(plugins.CatalogueError) as caught:
            plugins.sync(snap, values("12.4ubu2604-ls63"), None, Fake(down=[A]))
        self.assertEqual(str(caught.exception), f"catalogue {A}: down")

    def test_scripts_name_no_plugin(self):
        """Ben's rule: plugin names, GUIDs and catalogue URLs live in plugins.yaml only, never in the code."""
        def norm(text):
            return re.sub(r"[^a-z0-9]", "", text.lower())

        entries = plugins.load_inventory(Path("services/media/jellyfin/plugins.yaml").read_text())
        needles = {norm(value) for e in entries for value in [e["name"], e["guid"], *e["catalogues"]]}
        for path in ("scripts/jellyfin/plugins.py", "scripts/check-jellyfin-compat.py",
                     ".github/workflows/jellyfin-plugins.yaml"):
            source = norm(Path(path).read_text())
            with self.subTest(path=path):
                self.assertEqual(sorted(n for n in needles if n in source), [])


if __name__ == "__main__":
    unittest.main()
