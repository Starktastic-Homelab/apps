#!/usr/bin/env python3
"""Jellyfin plugin inventory: read production's plugins, keep plugins.yaml, check plugins against their catalogues.

Stdlib only at module level: the workflow's read job runs it on buildpack-deps:scm, which has no PyYAML.
"""

import json
import re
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
