#!/usr/bin/env python3
"""Jellyfin plugin inventory: read production's plugins, keep plugins.yaml, check plugins against their catalogues.

Stdlib only at module level: the workflow's read job runs it on buildpack-deps:scm, which has no PyYAML.
"""

import argparse
import http.client
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

KEYS = ("name", "guid", "version", "autoUpdate", "catalogues")
HEADER = (
    "# Generated from production by .github/workflows/jellyfin-plugins.yaml: do not edit by hand.\n"
    "# One entry per plugin under /config/data/plugins (plugins bundled with the image are not listed).\n"
    "# scripts/check-jellyfin-compat.py reads it when a PR changes Jellyfin's version; see README.md.\n"
)


def parse_version(text):
    """'12.4' or '12.4.0.0' -> (12, 4, 0, 0); anything else raises ValueError."""
    if not isinstance(text, str) or not re.fullmatch(r"\d+(\.\d+){0,3}", text):
        raise ValueError(f"not a version: {text!r}")
    parts = [int(part) for part in text.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def fits(target_abi, server):
    """Jellyfin's own rule (targetAbi <= server) plus the same major version."""
    try:
        abi = parse_version(target_abi)
    except ValueError:
        return False
    return abi[0] == server[0] and abi <= server


def mappings(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from mappings(value)
    elif isinstance(node, list):
        for value in node:
            yield from mappings(value)


def image_version(values):
    """Jellyfin's version from the linuxserver tag(s) in values.yaml; every such tag must be the same."""
    tags = sorted({
        str(node.get("tag")) for node in mappings(values)
        if str(node.get("repository", "")).endswith("linuxserver/jellyfin")
    })
    if not tags:
        raise ValueError("no linuxserver/jellyfin image in values.yaml")
    if len(tags) > 1:
        raise ValueError(f"Jellyfin image tags differ: {', '.join(tags)}")
    match = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", tags[0])
    if not match:
        raise ValueError(f"no version at the start of Jellyfin tag {tags[0]!r}")
    return parse_version(".".join(part for part in match.groups() if part is not None))


def version_text(version, parts=3):
    return ".".join(str(part) for part in version[:parts])


def snapshot(meta_text, repos_xml):
    """Live data -> {"plugins": [...], "catalogues": [enabled URLs]}; one entry per GUID, the highest version."""
    decoder, index, found = json.JSONDecoder(), 0, {}
    while True:
        while index < len(meta_text) and meta_text[index].isspace():
            index += 1
        if index >= len(meta_text):
            break
        meta, index = decoder.raw_decode(meta_text, index)
        if meta.get("status") == "Deleted":
            continue
        plugin = {key: meta[key] for key in ("guid", "name", "version", "autoUpdate")}
        current = found.get(plugin["guid"])
        if current is None or parse_version(plugin["version"]) > parse_version(current["version"]):
            found[plugin["guid"]] = plugin
    catalogues = [
        repo.findtext("Url").strip() for repo in ET.fromstring(repos_xml.strip()).iter("RepositoryInfo")
        if (repo.findtext("Enabled") or "").strip().lower() == "true"
    ]
    return {"plugins": list(found.values()), "catalogues": catalogues}


def build_inventory(snap, catalogues):
    """Snapshot + fetched catalogues (URL -> list) -> sorted inventory entries."""
    entries = []
    for plugin in snap["plugins"]:
        listed_by = [
            url for url in snap["catalogues"]
            if any(isinstance(item, dict) and item.get("guid") == plugin["guid"] for item in catalogues.get(url, []))
        ]
        entries.append({
            "name": plugin["name"], "guid": plugin["guid"], "version": plugin["version"],
            "autoUpdate": plugin["autoUpdate"], "catalogues": listed_by,
        })
    return sorted(entries, key=lambda e: e["name"].casefold())


def dump_inventory(entries):
    # Double-quoted JSON strings are valid YAML and stay as they are under Prettier.
    def q(text):
        return json.dumps(text, ensure_ascii=False)

    lines = [HEADER.rstrip("\n")]
    for e in entries:
        lines += [
            f"- name: {q(e['name'])}",
            f"  guid: {q(e['guid'])}",
            f"  version: {q(e['version'])}",
            f"  autoUpdate: {'true' if e['autoUpdate'] else 'false'}",
        ]
        if e["catalogues"]:
            lines.append("  catalogues:")
            lines += [f"    - {q(url)}" for url in e["catalogues"]]
        else:
            lines.append("  catalogues: []")
    return "\n".join(lines) + "\n"


def load_inventory(text):
    import yaml  # only here: the read job has no PyYAML and never loads an inventory

    doc = yaml.safe_load(text)
    if not isinstance(doc, list):
        raise ValueError("plugins.yaml must be a list of plugins")
    problems, seen = [], set()
    for index, e in enumerate(doc):
        where = f"plugins.yaml entry {index + 1}"
        if not isinstance(e, dict) or set(e) != set(KEYS):
            problems.append(f"{where}: needs exactly the keys {', '.join(KEYS)}")
            continue
        if not all(isinstance(e[key], str) and e[key] for key in ("name", "guid", "version")):
            problems.append(f"{where}: name, guid and version must be non-empty strings")
        if not isinstance(e["autoUpdate"], bool):
            problems.append(f"{where}: autoUpdate must be true or false")
        if not isinstance(e["catalogues"], list) or not all(isinstance(url, str) for url in e["catalogues"]):
            problems.append(f"{where}: catalogues must be a list of URLs")
        if e["guid"] in seen:
            problems.append(f"{where}: duplicate guid {e['guid']}")
        seen.add(e["guid"])
    if problems:
        raise ValueError("\n".join(problems))
    return doc


def changes(old, new):
    """Human-readable differences between two inventories, sorted by plugin name."""
    old_by, new_by, found = {e["guid"]: e for e in old}, {e["guid"]: e for e in new}, []
    for guid, e in new_by.items():
        before = old_by.get(guid)
        if before is None:
            found.append((e["name"], 0, f"added: {e['name']} {e['version']}"))
            continue
        if before["version"] != e["version"]:
            found.append((e["name"], 1, f"{e['name']}: {before['version']} → {e['version']}"))
        if before["autoUpdate"] != e["autoUpdate"]:
            state = {True: "on", False: "off"}
            found.append((e["name"], 2, f"{e['name']}: auto-update {state[before['autoUpdate']]} → {state[e['autoUpdate']]}"))
        if before["catalogues"] != e["catalogues"]:
            found.append((e["name"], 3, f"{e['name']}: catalogues changed"))
    for guid, e in old_by.items():
        if guid not in new_by:
            found.append((e["name"], 0, f"removed: {e['name']} {e['version']}"))
    return [line for _name, _order, line in sorted(found, key=lambda item: (item[0].casefold(), item[1]))]


class CatalogueError(Exception):
    pass


def fetch_catalogue(url, server, timeout=30):
    """A plugin catalogue as Jellyfin <server> sees it: some catalogues pick their manifest by User-Agent."""
    request = urllib.request.Request(url, headers={"User-Agent": f"Jellyfin-Server/{version_text(server)}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body, final_url = response.read(), response.geturl()
    except urllib.error.HTTPError as error:
        error.close()
        raise CatalogueError(f"HTTP {error.code}") from None
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise CatalogueError(str(error) or type(error).__name__) from error
    try:
        data = json.loads(body)
    except ValueError:
        # some catalogues send a Jellyfin version they have no manifest for to an HTML page
        raise CatalogueError(f"not JSON (answered from {final_url})") from None
    if not isinstance(data, list):
        raise CatalogueError("not a list of plugins")
    return data


def cached(fetch, server):
    """Fetch each URL at most once; a failure is remembered and raised again."""
    results = {}

    def get(url):
        if url not in results:
            try:
                results[url] = fetch(url, server)
            except CatalogueError as error:
                results[url] = error
        if isinstance(results[url], CatalogueError):
            raise results[url]
        return results[url]

    return get


def listed_versions(catalogue, guid):
    """(version tuple, version, targetAbi) for each well-formed version of <guid>; None when the GUID is absent."""
    found = None
    for item in catalogue:
        if not isinstance(item, dict) or item.get("guid") != guid:
            continue
        found = found or []
        versions = item.get("versions")
        for version in versions if isinstance(versions, list) else []:
            if not isinstance(version, dict):
                continue
            try:
                found.append((parse_version(version.get("version")), version["version"], version.get("targetAbi")))
            except ValueError:
                pass
    return found


def check_bump(entries, server, fetch):
    """(failures, notes) for moving to Jellyfin <server>: every plugin needs a build that fits it."""
    get, failures, notes, broken = cached(fetch, server), [], [], set()
    for e in entries:
        if not e["catalogues"]:
            failures.append(f"{e['name']}: in no enabled catalogue")
            continue
        versions, unlisted, skip = [], [], False
        for url in e["catalogues"]:
            try:
                listed = listed_versions(get(url), e["guid"])
            except CatalogueError as error:
                if url not in broken:
                    broken.add(url)
                    failures.append(f"catalogue {url}: {error}")
                skip = True
                continue
            if listed is None:
                unlisted.append(url)
            else:
                versions += listed
        if skip:
            continue
        if len(unlisted) == len(e["catalogues"]):
            failures += [f"{e['name']}: not listed by {url}" for url in unlisted]
            continue
        fitting = [v for v in versions if fits(v[2], server)]
        if not fitting:
            newest = max(versions, key=lambda v: v[0])[2] if versions else "nothing"
            failures.append(f"{e['name']}: no build for Jellyfin {version_text(server)} (newest targets {newest})")
            continue
        if not e["autoUpdate"] and not any(v[1] == e["version"] for v in fitting):
            notes.append(f"update {e['name']} to {max(fitting, key=lambda v: v[0])[1]} by hand with this bump")
    return failures, notes


def available_updates(entries, server, fetch):
    """Hand-updated plugins with a newer build for <server>. A CatalogueError propagates."""
    get, lines = cached(fetch, server), []
    for e in entries:
        if e["autoUpdate"]:
            continue
        try:
            installed = parse_version(e["version"])
        except ValueError:
            continue
        fitting = [
            v for url in e["catalogues"] for v in (listed_versions(get(url), e["guid"]) or [])
            if fits(v[2], server) and v[0] > installed
        ]
        if fitting:
            newest = max(fitting, key=lambda v: v[0])
            lines.append(f"{e['name']} {e['version']} → {newest[1]} (targets {newest[2]})")
    return lines


def sync(snap, values, old_text, fetch):
    """(plugins.yaml text, PR body, update issue body or "") for a live snapshot. A CatalogueError propagates."""
    server = image_version(values)
    get = cached(fetch, server)
    catalogues = {}
    for url in snap["catalogues"]:
        try:
            catalogues[url] = get(url)
        except CatalogueError as error:
            raise CatalogueError(f"catalogue {url}: {error}") from None
    entries = build_inventory(snap, catalogues)
    updates = available_updates(entries, server, fetch=lambda url, _server: get(url))
    old = load_inventory(old_text) if old_text is not None else []
    body = (
        "Production's Jellyfin plugins differ from `services/media/jellyfin/plugins.yaml` on main. "
        "Merging records what already runs; it deploys nothing.\n\n"
        + "".join(f"- {line}\n" for line in changes(old, entries))
    )
    issue = ""
    if updates:
        issue = (
            f"These plugins have auto-update off and a newer build for the running Jellyfin {version_text(server)}:\n\n"
            + "".join(f"- {line}\n" for line in updates)
            + "\nUpdate them by hand as services/media/jellyfin/README.md describes; the next sync closes this issue.\n"
        )
    return dump_inventory(entries), body, issue


def check_pr(values_pr, values_main, inventory_text, inventory_main_text, fetch):
    """(failures, notes) for a PR: catalogues are fetched only when the PR changes Jellyfin's version."""
    try:
        entries = load_inventory(inventory_text)
        server = image_version(values_pr)
    except ValueError as error:
        return [str(error)], []
    try:
        main_server = image_version(values_main) if values_main is not None else None
    except ValueError:
        main_server = None
    if main_server != server:
        before = version_text(main_server) if main_server else "new"
        failures, notes = check_bump(entries, server, fetch)
        return failures, [
            f"Jellyfin {before} → {version_text(server)}: checked {len(entries)} plugins against their catalogues"
        ] + notes
    if inventory_text == inventory_main_text:
        return [], ["No Jellyfin version change: plugin catalogues not fetched"]
    return [], [
        f"plugins.yaml changed: {len(entries)} plugins, shape OK; catalogues not fetched (no Jellyfin version change)"
    ] + [f"{e['name']} {e['version']}: {', '.join(e['catalogues']) or 'no catalogue'}" for e in entries]

def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    snap_cmd = commands.add_parser("snapshot", help="live meta.json + PluginRepositories block -> one-line JSON")
    snap_cmd.add_argument("meta")
    snap_cmd.add_argument("repos")
    sync_cmd = commands.add_parser("sync", help="snapshot JSON -> plugins.yaml, PR body and update issue body")
    sync_cmd.add_argument("snapshot")
    for option in ("--values", "--inventory", "--body", "--updates"):
        sync_cmd.add_argument(option, required=True)
    args = parser.parse_args(argv)
    if args.command == "snapshot":
        print(json.dumps(snapshot(Path(args.meta).read_text(), Path(args.repos).read_text())))
        return 0
    import yaml  # sync runs on the GitHub-hosted job, which installs PyYAML

    inventory = Path(args.inventory)
    try:
        text, body, issue = sync(
            json.loads(Path(args.snapshot).read_text()), yaml.safe_load(Path(args.values).read_text()),
            inventory.read_text() if inventory.exists() else None, fetch_catalogue,
        )
    except CatalogueError as error:
        print(f"plugin sync stopped, nothing written: {error}", file=sys.stderr)
        return 1
    inventory.write_text(text)
    Path(args.body).write_text(body)
    Path(args.updates).write_text(issue)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
