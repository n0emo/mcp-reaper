#!/usr/bin/env python3
"""Check that every published tool had a successful public MCP call in the native suites."""

import collections
import json
from pathlib import Path
import sys


root = Path(__file__).resolve().parents[1]
expected = {"get_project_name", "inspect_tracks", "create_midi_item", "create_midi_notes"}
for schema in sorted((root / "schemas").glob("*-tools.json")):
    expected.update(tool["name"] for tool in json.loads(schema.read_text(encoding="utf-8")))
counts = collections.Counter(json.loads(line)["tool"] for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines())
missing = expected - counts.keys()
print(f"Native MCP tool coverage: {len(expected - missing)}/{len(expected)} tools called successfully.")
if missing:
    raise SystemExit("Missing successful native tool calls: " + ", ".join(sorted(missing)))
