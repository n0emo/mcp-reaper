#!/usr/bin/env python3
"""Offline stand-in for the indexer process; never downloads its sources."""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


if sys.argv[1:] == ["--version"]:
    print("reapack-index 1.2.6")
    sys.exit(0)

args = sys.argv[1:]
repo = Path(args[-1])
category = "mcp-reaper"
entry = "mcp_reaper_bridge.lua"
header = (repo / category / entry).read_text(encoding="utf-8")
version = re.search(r"^-- @version (\S+)$", header, re.MULTILINE)[1]
modules = re.findall(r"^--   \[nomain\] (\S+)$", header, re.MULTILINE)
template = args[args.index("--url-template") + 1]

root = ET.Element("index", version="1", name="mcp-reaper")
group = ET.SubElement(root, "category", name=category)
package = ET.SubElement(group, "reapack", name=entry, type="script")
release = ET.SubElement(package, "version", name=version, author="Fixture")
for name in (entry, *modules):
    attributes = {"main": "main"} if name == entry else {"file": name}
    ET.SubElement(release, "source", attributes).text = (
        template.replace("$path", f"{category}/{name}")
        .replace("$package", f"{category}/{entry}")
        .replace("$version", version)
    )
ET.ElementTree(root).write(repo / args[args.index("--output") + 1], encoding="utf-8")
