#!/usr/bin/env python3
"""Offline acceptance tests for EVD-01 and EVD-03.

The suite is dependency free and exercises the checked-in planned JSON
schemas, immutable profile identities, exact denominators, evidence file
references, duplicate/missing/substituted rows, reopening, target-level
blocked rows, shard boundaries and the 125,432-action membership check.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import qualification as q  # noqa: E402

spec = importlib.util.spec_from_file_location("build_coverage", ROOT / "scripts" / "build-coverage.py")
bc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bc)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def api_row(namespace: str, name: str, provider: str, *, source: str = "runtime") -> dict:
    return {
        "namespace": namespace,
        "name": name,
        "provider": provider,
        "signature": None,
        "provenance": {
            "source": source,
            "reaper_build": "7.86+fixture",
            "help_build": None,
            "digest": None,
            "help_path": None,
        },
        "available": True,
        "callable": True,
        "call_limitation": None,
        "arguments": None,
        "returns": None,
        "parameters": None,
        "results": None,
        "object": None,
        "operation": None,
        "contexts": [],
        "deprecated": None,
        "examples": [],
        "signature_discrepancies": [],
        "adapter": None,
    }


class Fixture:
    def __init__(self) -> None:
        # Some fixtures are also opened directly by the test and its subprocesses.
        prefix = "mre-" if os.name == "nt" else "mcp-reaper-evd-"
        self._temporary = tempfile.TemporaryDirectory(prefix=prefix)
        self.temp = Path(self._temporary.name)
        self.root = self.temp / "native-evidence"
        self.root.mkdir()
        (self.root / "fixtures").mkdir()
        (self.root / "inventories").mkdir()
        self.fixture = self.root / "fixtures" / "bundle.json"
        self.fixture.write_text('{"fixture":"synthetic offline bundle"}\n', encoding="utf-8")
        self.procedure = self.root / "fixtures" / "procedure.txt"
        self.procedure.write_text("Prepare the fixture project.\n", encoding="utf-8")
        self.log = self.root / "fixtures" / "observation.txt"
        self.log.write_text("Independently observed fixture value.\n", encoding="utf-8")
        self.contexts = self.root / "contexts.json"
        self.contexts.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "default_contexts": {kind: ["default"] for kind in q.KINDS},
                    "rules": [],
                    "overrides": [],
                }
            ),
            encoding="utf-8",
        )
        self.release = {
            "tools": ["call_api"],
            "preferences": [],
            "workflows": ["WF.PROJECT.01"],
            "composition": ["standalone-native-script"],
            "transports": [],
        }
        self.extra_apis: list[tuple[str, str, str]] = []
        self.include_sws = True
        self.include_actions = True
        self.revision = "fixture-r1"

    def close(self) -> None:
        self._temporary.cleanup()

    def reference(self, path: Path) -> dict:
        relative = path.relative_to(self.root).as_posix()
        data = path.read_bytes()
        return {"path": relative, "bytes": len(data), "sha256": sha(data)}

    def inventory(self) -> dict:
        apis = {
            "reaper.CountTracks": api_row("reaper", "CountTracks", "reaper"),
            "reaper.GetTrack": api_row("reaper", "GetTrack", "reaper"),
        }
        if self.include_sws:
            apis["sws.CF_GetSWSVersion"] = api_row("sws", "CF_GetSWSVersion", "sws")
        for namespace, name, provider in self.extra_apis:
            apis[f"{namespace}.{name}"] = api_row(namespace, name, provider)
        actions = {}
        if self.include_actions:
            actions = {
                "00000:0000040001": {
                    "section_id": 0,
                    "section_name": "Main",
                    "command_id": 40001,
                    "name": "Fixture main action",
                    "named_command": None,
                    "context": "main",
                },
                "32060:0000040001": {
                    "section_id": 32060,
                    "section_name": "MIDI Editor",
                    "command_id": 40001,
                    "name": "Fixture MIDI action",
                    "named_command": None,
                    "context": "midi-editor",
                },
                "00000:0000050000": {
                    "section_id": 0,
                    "section_name": "Main",
                    "command_id": 50000,
                    "name": "Fixture custom action",
                    "named_command": "_custom_fixture.lua",
                    "context": "main",
                },
            }
        extensions = {}
        providers = [
            {
                "id": "reaper",
                "name": "REAPER",
                "availability": "runtime_export",
                "version": "7.86+fixture",
                "evidence": [],
                "api_count": 2,
                "callable_api_count": 2,
                "qualification": "version_probe_passed",
            }
        ]
        if self.include_sws:
            extensions["sws"] = {
                "id": "sws",
                "name": "SWS",
                "installed": True,
                "available": True,
                "version": "2.14.0.7",
                "evidence": [],
                "api_count": 1,
            }
            providers.append(
                {
                    "id": "sws",
                    "name": "SWS",
                    "availability": "runtime_export",
                    "version": "2.14.0.7",
                    "evidence": [],
                    "api_count": 1,
                    "callable_api_count": 1,
                    "qualification": "version_probe_passed",
                }
            )
        counts = {"apis": len(apis), "actions": len(actions), "extensions": len(extensions)}
        return {
            "schema_version": 1,
            "inventory": {
                "revision": self.revision,
                "previous_revision": None,
                "captured_unix_ms": 1767268800000,
                "reaper_build": "7.86+fixture",
                "platform": "Linux fixture",
                "architecture": "x86_64",
                "lua_version": "Lua 5.4",
                "bridge_version": "0.1.5",
                "counts": counts,
            },
            "catalogs": {"apis": apis, "actions": actions, "extensions": extensions},
            "qualification": {
                "revision": self.revision,
                "reaper_build": "7.86+fixture",
                "platform": "Linux fixture",
                "architecture": "x86_64",
                "lua_version": "Lua 5.4",
                "bridge_version": "0.1.5",
                "counts": counts,
                "providers": providers,
                "manifests": [],
                "manifest_errors": [],
            },
            "help": None,
        }

    def write_inventory(self, inventory: dict | None = None) -> Path:
        path = self.root / "inventories" / "stock.json"
        path.write_text(json.dumps(inventory or self.inventory()), encoding="utf-8")
        return path

    def source(
        self,
        *,
        inventory_path: str = "inventories/stock.json",
        observations: list[str] | None = None,
        previous: str | None = None,
        target: str = "x86_64-unknown-linux-gnu",
        profile_kind: str = "stock",
        sws_fingerprint: str = "e" * 64,
        release: dict | None = None,
    ) -> dict:
        providers = [
            {
                "id": "reaper",
                "version": "7.86+fixture",
                "availability": "runtime_export",
                "fingerprint": "f" * 64,
            }
        ]
        if self.include_sws:
            providers.append(
                {
                    "id": "sws",
                    "version": "2.14.0.7",
                    "availability": "runtime_export",
                    "fingerprint": sws_fingerprint,
                }
            )
        source = {
            "schema_version": 1,
            "build_version": "0.1.5+fixture",
            "commit": "b" * 40,
            "generated_utc": "2026-01-01T12:00:00Z",
            "os_version": "Linux fixture 6.1",
            "reaper_build": "7.86+fixture",
            "lua_version": "Lua 5.4",
            "bridge_version": "0.1.5",
            "release": self.release if release is None else release,
            "variants": [
                {
                    "target": target,
                    "profile_kind": profile_kind,
                    "inventory": inventory_path,
                    "fixture_bundle": "fixtures/bundle.json",
                    "providers": providers,
                    "observations": observations or [],
                }
            ],
        }
        if previous is not None:
            source["previous"] = previous
        (self.root / "source.json").write_text(json.dumps(source), encoding="utf-8")
        return source

    def profile_and_expected(self) -> tuple[dict, list[dict]]:
        source = bc.load_source(self.root)
        commit = bc._commit(source, source["variants"])
        profile, inventory, _ = bc._variant_profile(
            source, source["variants"][0], self.root, commit=commit
        )
        contexts = q.load_required_contexts(self.contexts)
        release = dict(contexts.get("release") or {})
        release.update(source.get("release") or {})
        entries = q.discover_release_entries(ROOT, release)
        expected = q.build_denominator(profile, inventory, contexts, entries)
        return profile, expected

    def passed_rows(self, rows: list[dict]) -> list[dict]:
        result = []
        for row in rows:
            row = copy.deepcopy(row)
            row.update(
                {
                    "route": "generated_call" if row["kind"] == "api" else "domain_tool",
                    "status": "passed",
                    "reason": "Synthetic offline acceptance observation.",
                    "prerequisites": [],
                    "readbacks": [
                        {
                            "method": "host_probe",
                            "procedure": self.reference(self.procedure),
                            "expected": "fixture value",
                            "observed": "fixture value",
                            "log": self.reference(self.log),
                            "observed_utc": "2026-01-01T12:00:01Z",
                        }
                    ],
                }
            )
            result.append(row)
        return result

    def write_observations(self, rows: list[dict], name: str = "observations.json") -> str:
        path = self.root / name
        path.write_text(json.dumps(rows), encoding="utf-8")
        return name

    def build(self, output: str = "out", **kwargs) -> tuple[dict, dict]:
        return bc.assemble_bundle(
            self.root,
            self.temp / output,
            contexts_path=self.contexts,
            **kwargs,
        )


class SchemaContractTests(unittest.TestCase):
    def test_reused_validator_checks_every_instance_and_resolves_each_document(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, kind in (("a", "string"), ("b", "integer")):
                (root / f"{name}.json").write_text(json.dumps({
                    "$ref": "#/$defs/value", "$defs": {"value": {"type": kind}},
                }))
            schema = root / "root.json"
            schema.write_text(json.dumps({
                "type": "object",
                "properties": {"a": {"$ref": "a.json"}, "b": {"$ref": "b.json"}},
                "required": ["a", "b"],
            }))
            validator = q.SchemaValidator(schema)
            validator.validate({"a": "valid", "b": 1})
            for value in ({"a": 1, "b": 1}, {"a": "valid", "b": "invalid"}, {"a": "valid"}):
                with self.assertRaises(q.SchemaValidationError):
                    validator.validate(value)
            validator.validate({"a": "still valid", "b": 2})

    def test_validator_agrees_with_planned_evidence_examples(self):
        cases_path = ROOT / "tests" / "fixtures" / "planned" / "evidence" / "cases.json"
        cases = json.loads(cases_path.read_text(encoding="utf-8"))
        checked = 0
        owned = {
            "schemas/planned/evidence/profile.schema.json",
            "schemas/planned/evidence/capability.schema.json",
            "schemas/planned/evidence/coverage-manifest.schema.json",
            "schemas/planned/evidence/native-run.schema.json",
        }
        for index, case in enumerate(cases):
            if case["schema"] not in owned:
                continue
            validator = q.SchemaValidator(ROOT / case["schema"])
            if case["valid"]:
                validator.validate(case["value"])
            else:
                with self.assertRaises(q.SchemaValidationError, msg=f"case {index}"):
                    validator.validate(case["value"])
            checked += 1
        self.assertGreaterEqual(checked, 10)


class ProfileAndDenominatorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.write_inventory()
        self.fixture.source()

    def tearDown(self):
        self.fixture.close()

    def test_immutable_profile_identity_and_exact_catalog_keys(self):
        source = bc.load_source(self.fixture.root)
        commit = bc._commit(source, source["variants"])
        profile, inventory, _ = bc._variant_profile(
            source, source["variants"][0], self.fixture.root, commit=commit
        )
        self.assertEqual(profile["profile_id"], q.compute_profile_id(q.profile_seed(profile)))
        self.assertEqual(profile["providers"][0]["version"], "7.86+fixture")
        self.assertEqual(profile["inventory_revision"], "fixture-r1")
        self.assertEqual(sorted(inventory["catalogs"]["actions"])[0], "00000:0000040001")
        self.assertIn("32060:0000040001", inventory["catalogs"]["actions"])
        self.assertNotEqual("00000:0000040001", "32060:0000040001")
        # Same inputs are byte-for-byte deterministic.
        manifest, _ = self.fixture.build("out-a")
        profile_a = self.fixture.temp / "out-a" / "profiles" / profile["profile_id"] / "profile.json"
        first = profile_a.read_bytes()
        self.fixture.build("out-b")
        self.assertEqual(first, profile_a.read_bytes())
        # A byte change in the fixture bundle changes the canonical identity.
        self.fixture.fixture.write_text('{"fixture":"changed"}\n', encoding="utf-8")
        self.fixture.source()
        source = bc.load_source(self.fixture.root)
        changed, _, _ = bc._variant_profile(
            source, source["variants"][0], self.fixture.root, commit=commit
        )
        self.assertNotEqual(changed["profile_id"], profile["profile_id"])

    def test_denominator_covers_apis_actions_providers_tools_workflows_composition(self):
        profile, expected = self.fixture.profile_and_expected()
        identities = {(row["kind"], row["entry_key"]) for row in expected}
        self.assertIn(("api", "reaper.GetTrack"), identities)
        self.assertIn(("api", "sws.CF_GetSWSVersion"), identities)
        self.assertIn(("action", "00000:0000040001"), identities)
        self.assertIn(("action", "32060:0000040001"), identities)
        self.assertIn(("action", "00000:0000050000"), identities)
        self.assertIn(("provider", "sws"), identities)
        self.assertIn(("tool", "call_api"), identities)
        self.assertIn(("workflow", "WF.PROJECT.01"), identities)
        self.assertIn(("composition", "standalone-native-script"), identities)
        keys = [(row["kind"], row["entry_key"], row["context"]) for row in expected]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(row["status"] == "untested" for row in expected))
        self.assertTrue(all(row["dependencies_sha256"] for row in expected))

    def test_bundle_layout_manifest_and_target_level_blocked(self):
        source = self.fixture.source(
            release={**self.fixture.release},
        )
        source["targets"] = {
            "aarch64-unknown-linux-gnu": {
                "native_status": "blocked",
                "reason": "No ARM64 Linux host or hardware was available for this build.",
            }
        }
        (self.fixture.root / "source.json").write_text(json.dumps(source), encoding="utf-8")
        manifest, summary = self.fixture.build()
        out = self.fixture.temp / "out"
        self.assertTrue((out / "coverage.json").is_file())
        self.assertEqual(manifest["targets"]["aarch64-unknown-linux-gnu"]["native_status"], "blocked")
        self.assertEqual(manifest["targets"]["aarch64-unknown-linux-gnu"]["profiles"], [])
        self.assertEqual(
            manifest["targets"]["aarch64-unknown-linux-gnu"]["reason"],
            "No ARM64 Linux host or hardware was available for this build.",
        )
        for target in q.TARGETS:
            self.assertIn(target, manifest["targets"])
        measured = manifest["targets"]["x86_64-unknown-linux-gnu"]
        self.assertEqual(measured["native_status"], "measured")
        self.assertEqual(len(measured["profiles"]), 1)
        profile_summary = measured["profiles"][0]
        self.assertEqual(profile_summary["coverage"], "partial")
        self.assertGreaterEqual(len(profile_summary["shards"]), 1)
        for shard in profile_summary["shards"]:
            self.assertLessEqual(shard["records"], q.SHARD_ROWS_LIMIT)
        for log in profile_summary["logs"]:
            q.verify_file(out, log, "manifest log")
        verified = bc.verify_bundle(out)
        self.assertEqual(verified["profiles"], 1)
        self.assertEqual(verified["rows"], summary["total_expected_contexts"])
        self.assertEqual(summary["total_passed_contexts"], 0)

    def test_all_passed_rows_produce_verified_and_empty_denominator_has_no_ratio(self):
        _, expected = self.fixture.profile_and_expected()
        observations = self.fixture.write_observations(self.fixture.passed_rows(expected))
        self.fixture.source(observations=[observations])
        _, summary = self.fixture.build()
        report = summary["profiles"][0]
        self.assertEqual(report["coverage"], "verified")
        self.assertEqual(report["passed_ratio"], 1.0)
        self.assertEqual(report["counts"]["passed"], len(expected))
        self.assertTrue(report["inventory_checked"])
        self.assertTrue(report["complete_reachability"])
        bc.verify_bundle(self.fixture.temp / "out")

        # A checked-in schema fixture is not native evidence and an empty
        # denominator cannot produce a percentage.
        empty = q.profile_report(
            {"profile_id": "p", "inventory_revision": "r"}, [], [], inventory_checked=True
        )
        self.assertIsNone(empty["passed_ratio"])
        self.assertEqual(empty["coverage"], "partial")


class EvidenceReferenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.write_inventory()
        self.fixture.source()

    def tearDown(self):
        self.fixture.close()

    def _build_with_rows(self, rows: list[dict], name: str = "observations.json"):
        self.fixture.source(observations=[self.fixture.write_observations(rows, name)])
        return self.fixture.build("out-" + name.replace(".", "-"))

    def test_duplicate_unknown_wrong_profile_and_missing_rows(self):
        profile, expected = self.fixture.profile_and_expected()
        passed = self.fixture.passed_rows(expected)
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([passed[0], passed[0]], "duplicate.json")
        unknown = copy.deepcopy(passed[0])
        unknown["entry_key"] = "reaper.NotInInventory"
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([unknown], "unknown.json")
        inherited = copy.deepcopy(passed[0])
        inherited["profile_id"] = "f" * 64
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([inherited], "inherited.json")
        stale = copy.deepcopy(passed[0])
        stale["dependencies_sha256"] = "0" * 64
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([stale], "stale.json")
        # Omitting an expected context is not a duplicate; it stays untested.
        _, summary = self._build_with_rows([passed[0]], "missing.json")
        self.assertEqual(summary["profiles"][0]["counts"]["untested"], len(expected) - 1)
        self.assertEqual(summary["profiles"][0]["coverage"], "partial")

    def test_path_escape_symlink_length_and_digest_rejection(self):
        profile, expected = self.fixture.profile_and_expected()
        row = self.fixture.passed_rows(expected)[0]
        outside = self.fixture.temp / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        link = self.fixture.root / "fixtures" / "link.txt"
        link.symlink_to(outside)
        escaped = copy.deepcopy(row)
        escaped["readbacks"][0]["log"] = self.fixture.reference(link)
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([escaped], "symlink.json")
        traversal = copy.deepcopy(row)
        traversal["readbacks"][0]["log"] = {
            "path": "../outside.txt",
            "bytes": len("outside\n"),
            "sha256": sha(b"outside\n"),
        }
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([traversal], "traversal.json")
        wrong_length = copy.deepcopy(row)
        wrong_length["readbacks"][0]["log"]["bytes"] += 1
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([wrong_length], "length.json")
        wrong_digest = copy.deepcopy(row)
        wrong_digest["readbacks"][0]["log"]["sha256"] = "0" * 64
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([wrong_digest], "digest.json")
        missing = copy.deepcopy(row)
        missing["readbacks"][0]["log"]["path"] = "fixtures/missing.txt"
        with self.assertRaises(q.QualificationError):
            self._build_with_rows([missing], "missing-file.json")

    def test_passed_requires_route_readback_and_matching_observed_value(self):
        _, expected = self.fixture.profile_and_expected()
        row = self.fixture.passed_rows(expected)[0]
        no_route = copy.deepcopy(row)
        no_route["route"] = "none"
        self.fixture.source(observations=[self.fixture.write_observations([no_route], "no-route.json")])
        with self.assertRaises(q.QualificationError):
            self.fixture.build("out-no-route")
        no_readback = copy.deepcopy(row)
        no_readback["readbacks"] = []
        self.fixture.source(observations=[self.fixture.write_observations([no_readback], "no-readback.json")])
        with self.assertRaises(q.QualificationError):
            self.fixture.build("out-no-readback")
        mismatch = copy.deepcopy(row)
        mismatch["readbacks"][0]["observed"] = "different value"
        self.fixture.source(observations=[self.fixture.write_observations([mismatch], "mismatch.json")])
        with self.assertRaises(q.QualificationError):
            self.fixture.build("out-mismatch")

    def test_blocked_row_requires_missing_prerequisite_and_remains_denominator(self):
        _, expected = self.fixture.profile_and_expected()
        row = copy.deepcopy(expected[0])
        row.update(
            {
                "status": "blocked",
                "reason": "No loopback audio device was installed.",
                "prerequisites": [
                    {
                        "id": "loopback",
                        "kind": "audio_device",
                        "detail": "Fixture loopback",
                        "availability": "missing",
                    }
                ],
            }
        )
        self.fixture.source(observations=[self.fixture.write_observations([row], "blocked.json")])
        _, summary = self.fixture.build("out-blocked")
        report = summary["profiles"][0]
        self.assertEqual(report["counts"]["blocked"], 1)
        self.assertEqual(report["coverage"], "partial")
        self.assertGreaterEqual(report["expected_contexts"], 1)
        bad = copy.deepcopy(row)
        bad["prerequisites"][0]["availability"] = "present"
        self.fixture.source(observations=[self.fixture.write_observations([bad], "bad-blocked.json")])
        with self.assertRaises(q.QualificationError):
            self.fixture.build("out-bad-blocked")


class ReopeningAndPreviousBundleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.write_inventory()
        self.fixture.source()

    def tearDown(self):
        self.fixture.close()

    def test_changed_provider_reopens_exactly_affected_contexts(self):
        profile, expected = self.fixture.profile_and_expected()
        rows = []
        for row in expected:
            row = copy.deepcopy(row)
            if row["entry_key"] in ("reaper.GetTrack", "sws.CF_GetSWSVersion"):
                row.update(
                    {
                        "route": "generated_call",
                        "status": "passed",
                        "reason": "Synthetic pass.",
                        "readbacks": [
                            {
                                "method": "host_probe",
                                "procedure": self.fixture.reference(self.fixture.procedure),
                                "expected": "observed",
                                "observed": "observed",
                                "log": self.fixture.reference(self.fixture.log),
                                "observed_utc": "2026-01-01T12:00:01Z",
                            }
                        ],
                    }
                )
            elif row["kind"] == "action":
                row.update(
                    {
                        "route": "section_action",
                        "status": "failed",
                        "reason": "Retained failed attempt.",
                        "readbacks": [
                            {
                                "method": "host_probe",
                                "procedure": self.fixture.reference(self.fixture.procedure),
                                "expected": "expected action effect",
                                "observed": "different action effect",
                                "log": self.fixture.reference(self.fixture.log),
                                "observed_utc": "2026-01-01T12:00:01Z",
                            }
                        ],
                    }
                )
            rows.append(row)
        new_profile = copy.deepcopy(profile)
        for provider in new_profile["providers"]:
            if provider["id"] == "sws":
                provider["fingerprint"] = "d" * 64
        new_expected = q.build_denominator(
            new_profile,
            self.fixture.inventory(),
            q.load_required_contexts(self.fixture.contexts),
            q.discover_release_entries(ROOT, self.fixture.release),
        )
        merged = q.build_capability_rows(new_profile, new_expected, (), rows)
        previous_by_key = {
            (row["kind"], row["entry_key"], row["context"]): row for row in rows
        }
        by_key = {(row["kind"], row["entry_key"], row["context"]): row for row in merged}
        sws = by_key[("api", "sws.CF_GetSWSVersion", "default")]
        reaper = by_key[("api", "reaper.GetTrack", "default")]
        failed = by_key[("action", "00000:0000040001", "default")]
        self.assertEqual(sws["status"], "reopened")
        self.assertEqual(
            sws["supersedes_sha256"],
            q.row_digest(previous_by_key[("api", "sws.CF_GetSWSVersion", "default")]),
        )
        self.assertEqual(len(sws["supersedes_sha256"]), 64)
        self.assertEqual(reaper["status"], "passed")
        self.assertEqual(failed["status"], "failed")
        # Only the SWS API and SWS provider contexts were reopened; the
        # unrelated REAPER pass and retained failed action were preserved.
        reopened = [row for row in merged if row["status"] == "reopened"]
        self.assertTrue(reopened)
        self.assertTrue(
            all(row["entry_key"] == "sws" or row["entry_key"].startswith("sws.") for row in reopened)
        )
        # Added entries start untested; removed entries are reported.
        added_inventory = self.fixture.inventory()
        added_inventory["catalogs"]["apis"]["reaper.AddedAfterProfile"] = api_row(
            "reaper", "AddedAfterProfile", "reaper"
        )
        added_inventory["inventory"]["counts"]["apis"] += 1
        added_inventory["qualification"]["counts"]["apis"] += 1
        added_expected = q.build_denominator(
            new_profile,
            added_inventory,
            q.load_required_contexts(self.fixture.contexts),
            q.discover_release_entries(ROOT, self.fixture.release),
        )
        added_rows = q.build_capability_rows(new_profile, added_expected, (), merged)
        added = next(row for row in added_rows if row["entry_key"] == "reaper.AddedAfterProfile")
        self.assertEqual(added["status"], "untested")
        removed = q.removed_entries(
            [row for row in added_expected if row["kind"] != "action"],
            merged,
        )
        self.assertTrue(any(item["kind"] == "action" for item in removed))

    def test_source_commit_change_cannot_reuse_prior_passes(self):
        profile, expected = self.fixture.profile_and_expected()
        previous_rows = self.fixture.passed_rows(expected)
        changed = copy.deepcopy(profile)
        changed["commit"] = "c" * 40
        changed["profile_id"] = q.compute_profile_id(q.profile_seed(changed))
        changed_expected = q.build_denominator(
            changed,
            self.fixture.inventory(),
            q.load_required_contexts(self.fixture.contexts),
            q.discover_release_entries(ROOT, self.fixture.release),
        )
        merged = q.build_capability_rows(changed, changed_expected, (), previous_rows)
        self.assertFalse(any(row["status"] == "passed" for row in merged))
        self.assertTrue(any(row["status"] == "reopened" for row in merged))
        for row in merged:
            if row["status"] == "reopened":
                self.assertIn("supersedes_sha256", row)

    def test_second_inventory_passes_only_independent_entry_and_reopens_rest(self):
        first_manifest, _ = self.fixture.build("v1")
        self.fixture.revision = "fixture-r2"
        self.fixture.extra_apis.append(("reaper", "NewInSecondInventory", "reaper"))
        self.fixture.write_inventory()
        _, expected = self.fixture.profile_and_expected()
        new_row = next(row for row in expected if row["entry_key"] == "reaper.NewInSecondInventory")
        new_row = self.fixture.passed_rows([new_row])[0]
        observation = self.fixture.write_observations([new_row], "second.json")
        self.fixture.source(observations=[observation], previous="../v1")
        _, summary = self.fixture.build("v2")
        report = summary["profiles"][0]
        self.assertEqual(report["counts"]["passed"], 1)
        self.assertGreater(report["counts"]["reopened"], 0)
        self.assertEqual(report["coverage"], "partial")
        # The first immutable bundle was not rewritten.
        self.assertTrue((self.fixture.temp / "v1" / "coverage.json").is_file())
        first_profile = next((self.fixture.temp / "v1" / "profiles").iterdir())
        self.assertTrue(first_profile.is_dir())


class ManifestAndShardTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.write_inventory()
        self.fixture.source()

    def tearDown(self):
        self.fixture.close()

    def test_long_bundle_path_supports_assembly_and_verification(self):
        relative = Path("published") / ("workspace-" + "a" * 100) / ("release-" + "b" * 100)
        output = self.fixture.temp / relative
        self.assertGreater(len(str(output / "profiles" / ("c" * 64) / "profile.json")), 260)
        cleanup_root = bc._filesystem_path(self.fixture.temp / "published")
        try:
            _, summary = self.fixture.build(output=str(relative))
            result = bc.verify_bundle(output)
            self.assertEqual(result["profiles"], 1)
            self.assertEqual(result["rows"], summary["total_expected_contexts"])
        finally:
            if cleanup_root.exists():
                shutil.rmtree(cleanup_root)

    def test_manifest_tamper_missing_file_and_count_mismatch_fail_closed(self):
        manifest, _ = self.fixture.build()
        out = self.fixture.temp / "out"
        summary = manifest["targets"]["x86_64-unknown-linux-gnu"]["profiles"][0]

        def tamper(path: Path, mutate):
            original = path.read_bytes()
            value = json.loads(original)
            mutate(value)
            path.write_text(json.dumps(value), encoding="utf-8")
            try:
                with self.assertRaises((q.QualificationError, KeyError, TypeError, ValueError)):
                    bc.verify_bundle(out)
            finally:
                path.write_bytes(original)

        tamper(out / "coverage.json", lambda value: value["targets"]["x86_64-unknown-linux-gnu"]["profiles"][0].__setitem__("coverage", "verified"))
        tamper(out / "coverage.json", lambda value: value["targets"]["x86_64-unknown-linux-gnu"]["profiles"][0]["counts"].__setitem__("untested", 0))
        tamper(out / "coverage.json", lambda value: value["targets"].pop("aarch64-apple-darwin"))
        shard_path = out / summary["shards"][0]["file"]["path"]
        original = shard_path.read_bytes()
        shard_path.write_bytes(original + b"\n")
        with self.assertRaises(q.QualificationError):
            bc.verify_bundle(out)
        shard_path.write_bytes(original)
        shard_path.unlink()
        with self.assertRaises(q.QualificationError):
            bc.verify_bundle(out)

    def test_125432_action_inventory_crosses_shard_boundaries(self):
        actions = {}
        for index in range(125432):
            actions[f"00000:{index + 1:010d}"] = {
                "section_id": 0,
                "section_name": "Main",
                "command_id": index + 1,
                "name": f"Generated action {index}",
                "named_command": None,
                "context": "main",
            }
        inventory = self.fixture.inventory()
        inventory["catalogs"]["actions"] = actions
        inventory["inventory"]["counts"]["actions"] = len(actions)
        inventory["qualification"]["counts"]["actions"] = len(actions)
        self.fixture.write_inventory(inventory)
        self.fixture.source(release={"tools": [], "preferences": [], "workflows": [], "composition": [], "transports": []})
        manifest, summary = self.fixture.build("huge")
        profile = manifest["targets"]["x86_64-unknown-linux-gnu"]["profiles"][0]
        self.assertGreater(len(profile["shards"]), 1)
        self.assertEqual(sum(shard["records"] for shard in profile["shards"]), summary["total_expected_contexts"])
        self.assertGreaterEqual(summary["total_expected_contexts"], 125432)
        self.assertEqual(summary["total_passed_contexts"], 0)
        verified = bc.check_membership(self.fixture.temp / "huge")
        self.assertEqual(verified["rows"], summary["total_expected_contexts"])
        self.assertTrue(all(shard["records"] <= q.SHARD_ROWS_LIMIT for shard in profile["shards"]))
        self.assertLessEqual(len(profile["shards"]), q.SHARD_COUNT_LIMIT)


class WorkflowReadbackTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.write_inventory()
        self.fixture.source()

    def tearDown(self):
        self.fixture.close()

    def _readback_evidence(self, expected, observed, name="readback.json"):
        path = self.fixture.root / "fixtures" / name
        path.write_text(
            json.dumps(
                {
                    "expected": expected,
                    "observed": observed,
                    "source": "disposable native probe / external decoder",
                    "independent": True,
                    "matches": expected == observed,
                }
            ),
            encoding="utf-8",
        )
        return {
            "path": path.relative_to(self.fixture.root).as_posix(),
            "sha256": sha(path.read_bytes()),
            "description": "independent workflow oracle readback",
        }

    def _observation(self, profile, expected=None, observed=None):
        expected = {"marker_seconds": 12.0} if expected is None else expected
        observed = expected if observed is None else observed
        return {
            "version": 1,
            "case_id": "WF.PROJECT.01",
            "area": "projects_timeline",
            "profile_id": profile["profile_id"],
            "run_id": "fixture-workflow-run",
            "route": "domain",
            "status": "passed",
            "prerequisites": [
                {
                    "kind": "host",
                    "name": "fixture host",
                    "state": "observed",
                    "detail": "Disposable fixture host observed.",
                }
            ],
            "procedure": "Open the fixture project and independently read back the marker.",
            "cleanup": "verified",
            "reason": "Independent fixture readback matched.",
            "observations": ["The fixture looked normal."],
            "evidence": [self._readback_evidence(expected, observed)],
            "observed_unix_ms": 1767268801000,
        }

    def test_explicit_expected_observed_readback_becomes_capability_row(self):
        profile, expected = self.fixture.profile_and_expected()
        observation = self._observation(profile)
        row = q.workflow_observation_to_row(observation, profile, expected, self.fixture.root)
        expected_map = {(item["kind"], item["entry_key"], item["context"]): item for item in expected}
        q.validate_capability_row(row, profile, expected_map, self.fixture.root)
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["readbacks"][0]["expected"], '{"marker_seconds":12.0}')
        self.assertEqual(row["readbacks"][0]["observed"], '{"marker_seconds":12.0}')

    def test_narrative_self_attestation_and_mismatch_never_pass(self):
        profile, expected = self.fixture.profile_and_expected()
        observation = self._observation(profile)
        mismatch = self._observation(profile, observed={"marker_seconds": 13.0})
        with self.assertRaises(q.QualificationError):
            q.workflow_observation_to_row(mismatch, profile, expected, self.fixture.root)
        narrative_path = self.fixture.root / "fixtures" / "narrative.json"
        narrative_path.write_text(json.dumps({"note": "Everything looked fine."}), encoding="utf-8")
        narrative = copy.deepcopy(observation)
        narrative["evidence"] = [
            {
                "path": narrative_path.relative_to(self.fixture.root).as_posix(),
                "sha256": sha(narrative_path.read_bytes()),
                "description": "narrative only",
            }
        ]
        with self.assertRaises(q.QualificationError):
            q.workflow_observation_to_row(narrative, profile, expected, self.fixture.root)
        no_evidence = copy.deepcopy(observation)
        no_evidence["evidence"] = []
        with self.assertRaises(q.QualificationError):
            q.validate_planned(no_evidence, q.PLANNED / "workflows" / "observation.schema.json")

    def test_source_identity_is_optional_and_changes_reopen_rows(self):
        profile, _ = self.fixture.profile_and_expected()
        first_identity = {
            "kind": "git-worktree-sha256-v2",
            "sha256": "a" * 64,
            "base_commit": "b" * 40,
            "dirty": False,
            "binary_sha256": "c" * 64,
        }
        q.validate_source_identity(first_identity, target=profile["target"])
        first = copy.deepcopy(profile)
        first["source_identity"] = first_identity
        q.validate_profile(first)
        inventory = self.fixture.inventory()
        contexts = q.load_required_contexts(self.fixture.contexts)
        release = q.discover_release_entries(ROOT, self.fixture.release)
        first_expected = q.build_denominator(first, inventory, contexts, release)
        previous = self.fixture.passed_rows(first_expected)
        second_identity = dict(first_identity, sha256="d" * 64, binary_sha256="e" * 64)
        second = copy.deepcopy(profile)
        second["source_identity"] = second_identity
        second_expected = q.build_denominator(second, inventory, contexts, release)
        merged = q.build_capability_rows(second, second_expected, (), previous)
        self.assertFalse(any(row["status"] == "passed" for row in merged))
        self.assertTrue(any(row["status"] == "reopened" for row in merged))
        with self.assertRaises(q.QualificationError):
            q.validate_source_identity(dict(first_identity, kind="git"), target=profile["target"])
        with self.assertRaises(q.QualificationError):
            q.validate_source_identity(
                dict(first_identity, base_commit=None, dirty=False), target=profile["target"]
            )

    def test_download_validation_recomputes_dependency_fingerprint(self):
        profile, expected = self.fixture.profile_and_expected()
        row = copy.deepcopy(expected[0])
        expected_map = {(item["kind"], item["entry_key"], item["context"]): item for item in expected}
        row["dependencies_sha256"] = "0" * 64
        with self.assertRaises(q.QualificationError):
            q.validate_capability_row(row, profile, expected_map, None)

    def test_pinned_trust_rejects_bundle_self_trust(self):
        self.fixture.source()
        _, summary = self.fixture.build("trusted")
        out = self.fixture.temp / "trusted"
        trusted_release = self.fixture.root / "trusted-release.json"
        trusted_release.write_text(
            json.dumps({"entries": q.discover_release_entries(ROOT, self.fixture.release)}),
            encoding="utf-8",
        )
        result = bc.verify_bundle(
            out,
            contexts_path=self.fixture.contexts,
            trusted_release=trusted_release,
        )
        self.assertEqual(result["trust"], "pinned")

        contexts_path = out / "contexts.json"
        original_contexts = contexts_path.read_bytes()
        contexts = json.loads(original_contexts)
        contexts["default_contexts"]["api"] = ["default", "untrusted"]
        contexts_path.write_text(json.dumps(contexts), encoding="utf-8")
        with self.assertRaises(q.QualificationError):
            bc.verify_bundle(out, contexts_path=self.fixture.contexts, trusted_release=trusted_release)
        contexts_path.write_bytes(original_contexts)

        release_path = out / "release.json"
        original_release = release_path.read_bytes()
        release = json.loads(original_release)
        release["entries"] = release["entries"][:-1]
        release_path.write_text(json.dumps(release), encoding="utf-8")
        with self.assertRaises(q.QualificationError):
            bc.verify_bundle(out, contexts_path=self.fixture.contexts, trusted_release=trusted_release)
        release_path.write_bytes(original_release)


class ReleaseWorkflowContractTests(unittest.TestCase):
    def test_reapack_publish_archive_excludes_staging_internals(self):
        package_spec = importlib.util.spec_from_file_location(
            "package_bridge_contract", ROOT / "scripts" / "package-bridge.py"
        )
        package_bridge = importlib.util.module_from_spec(package_spec)
        package_spec.loader.exec_module(package_bridge)
        with tempfile.TemporaryDirectory(prefix="mcp-reaper-publish-tree-") as directory:
            root = Path(directory)
            repo = root / "reapack-0.1.5"
            (repo / ".git").mkdir(parents=True)
            (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (repo / ".mcp-reaper-generated").write_text("generated\n", encoding="utf-8")
            (repo / "mcp-reaper").mkdir()
            (repo / "mcp-reaper" / "mcp_reaper_bridge.lua").write_text("return {}\n", encoding="utf-8")
            (repo / "index.xml").write_text("<index version=\"1\"/>\n", encoding="utf-8")
            archive = package_bridge._archive_reapack(repo, root / "bridge-reapack.tar.gz")
            import tarfile

            with tarfile.open(archive, "r:gz") as bundle:
                names = bundle.getnames()
        self.assertFalse(any(name == ".git" or name.startswith(".git/") or "/.git/" in name for name in names))
        self.assertNotIn(".mcp-reaper-generated", names)
        self.assertIn("index.xml", names)
        self.assertIn("mcp-reaper/mcp_reaper_bridge.lua", names)
        workflow = (ROOT / ".github" / "workflows" / "packages.yml").read_text(encoding="utf-8")
        self.assertNotIn("dist/reapack-*/", workflow)

    def test_signature_verification_uses_explicit_six_server_archives(self):
        workflow = (ROOT / ".github" / "workflows" / "packages.yml").read_text(encoding="utf-8")
        self.assertNotIn("dist/mcp-reaper-*.tar.gz dist/mcp-reaper-*.zip", workflow)
        helper = ROOT / "scripts" / "release-verification.py"
        verifier = runpy.run_path(str(helper))
        names = {verifier["archive_path"](Path("packages"), target).name for target in verifier["TARGETS"]}
        self.assertEqual(names, {
            "mcp-reaper-x86_64-unknown-linux-gnu.tar.gz", "mcp-reaper-aarch64-unknown-linux-gnu.tar.gz",
            "mcp-reaper-x86_64-pc-windows-msvc.zip", "mcp-reaper-aarch64-pc-windows-msvc.zip",
            "mcp-reaper-aarch64-apple-darwin.tar.gz", "mcp-reaper-x86_64-apple-darwin.tar.gz",
        })
        self.assertIn("scripts/release-verification.py package-check", workflow)
        self.assertIn("scripts/release-verification.py reaperpkg", workflow)
        self.assertIn("scripts/release-verification.py release-assets", workflow)
        self.assertIn("--require-signature", helper.read_text(encoding="utf-8"))


class NativeEvidenceSupportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.write_inventory()
        self.fixture.source()

    def tearDown(self):
        self.fixture.close()

    def test_native_run_phase_and_cleanup_semantics(self):
        run = {
            "schema_version": 1,
            "run_id": "fixture-run",
            "target": "x86_64-unknown-linux-gnu",
            "host_build": "7.86+fixture",
            "started_utc": "2026-01-01T12:00:00Z",
            "state": "passed",
            "last_phase": "cleanup",
            "events": [
                {"phase": "prepare", "elapsed_ms": 0, "detail": "prepare"},
                {"phase": "spawn", "elapsed_ms": 10, "detail": "spawn"},
                {"phase": "cleanup", "elapsed_ms": 20, "detail": "cleanup"},
            ],
            "budgets": self.fixture.reference(self.fixture.procedure),
            "load_report": self.fixture.reference(self.fixture.log),
            "process_scope": "private_process_group",
            "cleanup": "confirmed",
            "log": self.fixture.reference(self.fixture.log),
            "reason": "Synthetic offline run.",
            "profile_id": "profile",
        }
        q.load_native_runs([], self.fixture.root)
        q._native_run_validate(run, self.fixture.root)
        backwards = copy.deepcopy(run)
        backwards["events"][2]["elapsed_ms"] = 5
        with self.assertRaises(q.QualificationError):
            q._native_run_validate(backwards, self.fixture.root)
        not_clean = copy.deepcopy(run)
        not_clean["cleanup"] = "failed"
        with self.assertRaises(q.QualificationError):
            q._native_run_validate(not_clean, self.fixture.root)
        wrong_last = copy.deepcopy(run)
        wrong_last["last_phase"] = "load"
        with self.assertRaises(q.QualificationError):
            q._native_run_validate(wrong_last, self.fixture.root)

    def test_tool_call_log_discovers_but_never_passes(self):
        _, expected = self.fixture.profile_and_expected()
        log = self.fixture.root / "calls.jsonl"
        log.write_text('{"tool":"call_api","status":"ok"}\n', encoding="utf-8")
        discovered = q.discovery_from_tool_log(expected, log)
        self.assertIn(("tool", "call_api"), discovered)
        _, summary = self.fixture.build("out-tool-log")
        self.assertEqual(summary["profiles"][0]["counts"]["passed"], 0)
        self.assertEqual(summary["profiles"][0]["coverage"], "partial")


class NativeCaptureJoinTests(unittest.TestCase):
    """Exercise production writers and CLI joins with disposable offline input only."""

    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.common = runpy.run_path(str(ROOT / "scripts" / "test-reaper.py"))
        self.matrix = self.fixture.temp / "matrix"
        self.matrix.mkdir()
        self.version = self.fixture.inventory()["inventory"]["bridge_version"]
        self.commit = "b" * 40
        environment = patch.dict(os.environ, {"MCP_REAPER_SOURCE_COMMIT": self.commit,
                                             "MCP_REAPER_RUN_ID": "offline-fixture"}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        self.release = {**self.fixture.release, "workflows": ["WF.FX.01", "WF.AUDIO.01", "WF.COMPOSE.01",
                                                            "WF.ITEM.01", "WF.UI.01"]}

    def run_script(self, script, *arguments, code=0):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / script), *map(str, arguments)],
            text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(completed.returncode, code, completed.stdout + completed.stderr)
        return completed

    def binary(self, target, *, alternate=False):
        record = {"schema_version": 1, "version": self.version, "target": target,
                  "source": {"kind": "git-worktree-sha256-v2", "sha256": "a" * 64,
                             "base_commit": self.commit, "dirty": False}}
        path = self.fixture.temp / f"text-fixture-{target}{'-other' if alternate else ''}"
        path.write_bytes(b"not an executable\nMCP_REAPER_BUILD_IDENTITY_V1\n"
                         + q.canonical_json_bytes(record) + b"\n" + (b"other" if alternate else b"original"))
        return path

    def capture(self, directory, binary, target, kind, *, legacy_card=False):
        """A read-only fixture mimics inventory history in an owned spool."""
        self.fixture.revision = f"{target}-{kind}"
        inventory = self.fixture.inventory()
        profile_path = self.fixture.temp / self.fixture.revision
        spool = profile_path / "bridge"
        (spool / "inventory").mkdir(parents=True)
        inventory_path = spool / "inventory" / "current.json"
        plugin = profile_path / "UserPlugins" / "reaper_sws.so"
        plugin_bytes = f"{target} offline provider bytes".encode()
        extension = inventory["catalogs"]["extensions"]["sws"]
        provider = inventory["qualification"]["providers"][1]
        if kind == "extensions":
            plugin.parent.mkdir()
            plugin.write_bytes(plugin_bytes)
            extension["evidence"] = provider["evidence"] = [f"file:{plugin}"]
        else:
            extension.update(installed=False, available=False, api_count=0, version=None)
            provider.update(availability="absent", version=None, api_count=0, callable_api_count=0,
                            qualification="unverified")
        for field in ("inventory", "qualification"):
            inventory[field]["architecture"] = q.TARGET_FAMILY[target][1]
            inventory[field]["reaper_build"] = f"{'7.86' if kind == 'extensions' else '7.85'}+{target}"
        inventory_path.write_bytes(q.pretty_json_bytes(inventory))
        revision = self.fixture.revision
        calls = []

        class ProfileReader:
            def tool(_, name, arguments):
                calls.append((name, arguments))
                if name == "get_api_qualification_profile":
                    return inventory["qualification"]
                if name == "list_api_inventory_history" and arguments["offset"] == 0:
                    return {"entries": [{"revision": "different-host"}], "next_offset": 50}
                if name == "list_api_inventory_history" and arguments["offset"] == 50:
                    return {"entries": [{"revision": revision, "artifact_path": str(inventory_path)}],
                            "next_offset": None}
                raise AssertionError((name, arguments))

        routed = {"instance_id": f"offline-{kind}"}
        if legacy_card:
            class FixtureProcess(self.common["OwnedProcess"]):
                args = [str(binary), "--bridge-dir", str(spool)]
                stdout = iter(())
                closed = False

                def __init__(self):
                    pass

                def poll(self):
                    return 0 if self.closed else None

            process = FixtureProcess()
            with patch.dict(os.environ, {"MCP_REAPER_EVIDENCE_DIR": str(directory)}):
                client = self.common["Mcp"](process)
                client.tool = ProfileReader().tool
                try:
                    card = self.card(directory, None, "WF.ITEM.01", "passed", "domain", subcase="edit")
                finally:
                    process.closed = True
            variant = q.load_json(directory / "variants" / f"{card['profile_id']}.json")
            profile, _, _ = bc._variant_profile({}, variant, directory, commit=self.commit)
            self.assertEqual(card["inventory_revision"], revision)
        else:
            profile = self.common["associate_qualification_profile"](
                ProfileReader(), binary, target=routed, spool=spool, evidence_dir=directory,
                fixture_paths=(self.fixture.fixture,), profile_directory=profile_path,
            )
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(arguments.get("target") == (None if legacy_card else routed) for _, arguments in calls))
        self.assertEqual(profile["profile_kind"], kind)
        files = profile["providers"][1].get("files", [])
        if kind == "extensions":
            self.assertEqual(profile["providers"][1]["fingerprint"], sha(plugin_bytes))
            self.assertEqual(q.verify_file(directory, files[0]), plugin_bytes)
        else:
            self.assertEqual(files, [])
            self.assertEqual(profile["providers"][1]["availability"], "absent")
        return profile

    def card(self, directory, profile, case, status, route, *, subcase):
        write = self.common["emit_workflow_card"]
        prerequisites = [self.common["prerequisite"](
            "plugin" if status == "blocked" else "host", "offline fixture",
            "missing" if status == "blocked" else "observed", "Offline wiring fixture only.")]
        rows = None
        narrative = ()
        if status in ("passed", "failed"):
            rows = {"independent": self.common["workflow_readback"](
                {"value": 7}, {"value": 7 if status == "passed" else 8}, source="offline independent fixture")}
            narrative = ("This is the single card's own narrative array.",)
        return write(case_id=case, area="fx_automation", route=route, status=status,
                     prerequisites=prerequisites, procedure="Run the independent offline fixture.",
                     observations=narrative, evidence_rows=rows, profile=profile, subcase=subcase,
                     evidence_dir=directory)

    def attempt(self, root, target, binary, *, run_id, attempt, profile=None, failed=False, previous=None):
        media = f"isolation/{run_id}"
        phases = [{"phase": "prepare", "elapsed_ms": 0, "detail": "offline fixture"},
                  {"phase": "spawn", "elapsed_ms": 5, "detail": "simulated child startup"}]
        if not failed:
            phases.extend([{"phase": "mcp_ready", "elapsed_ms": 10, "detail": "offline MCP fixture"},
                           {"phase": "load", "elapsed_ms": 10010, "detail": "offline measurement fixture"}])
        phases.append({"phase": "cleanup", "elapsed_ms": 90120 if failed else 10120,
                       "detail": "offline fixture confirmed cleanup"})
        write = self.common["write_evidence"]
        startup = write(root, f"{media}/startup.log", b"fixture startup bytes\r\n")
        phase = write(root, f"{media}/phases.json", phases)
        raw = write(root, f"{media}/idle.raw.json", {"samples": [], "offline_fixture": True})
        interruption = write(root, f"{media}/interruption.json", {"offline_fixture": True, "cleanup": "confirmed"})
        report = write(root, f"{media}/load-report.json", {
            "run_id": run_id, "profile_id": profile["profile_id"] if profile else None, "events": phases,
            "process_disposition": {"cleanup": "confirmed", "elapsed_ms": 120},
            "startup_diagnostics": startup, "phases": phase,
            "raw_samples": [raw["sha256"]], "interruptions": [{"evidence_id": interruption["sha256"]}],
        })
        return self.common["write_native_run"](
            root, run_id=run_id, phases=phases, target=target, host_build=profile["reaper_build"] if profile else None,
            state="failed" if failed else "passed", cleanup="confirmed",
            reason="Offline simulated startup timeout." if failed else "Offline fixture only.",
            build_identity=q.executable_build_record(binary), attempt=attempt, previous_run_id=previous,
            profile_id=profile["profile_id"] if profile else None, load_report=report,
        )

    def composition(self, root, profile):
        driver = runpy.run_path(str(ROOT / "scripts" / "test-workflow-composition-offline.py"))
        with patch.dict(driver["test_render"].__globals__, {"PROFILE": profile}):
            driver["test_render"](root)

        rt05 = driver["rt05"]
        reports = {route: {**driver["report"](route), "profile": profile} for route in rt05["ROUTES"]}
        expected = []

        def capture(scenario, observations):
            expected.extend(rt05["emit_composition"](scenario, observations, root, driver["SEED_INI"]))

        capture("normal", reports)
        mismatch = copy.deepcopy(reports)
        mismatch["managed_native"]["evidence"]["after"]["track"] = "different independent project effect"
        capture("normal", mismatch)
        unclean = copy.deepcopy(reports)
        unclean["managed_native"]["cleanup"] = "failed"
        capture("normal", unclean)
        cancelled = copy.deepcopy(reports)
        disconnected = copy.deepcopy(reports)
        reloaded = copy.deepcopy(reports)
        lost = copy.deepcopy(reports)
        for route in reports:
            cancelled[route]["state"] = "cancelled" if route == "cooperative_job" else "stopped"
            disconnected[route]["evidence"]["reconnected"] = disconnected[route]["evidence"]["during"]
            reloaded[route]["evidence"].update(original_session="old", new_session="new")
            reloaded[route]["evidence"]["after_reload"] = {
                **reloaded[route]["evidence"]["during"], "registered": route == "standalone",
            }
            lost[route].update(state="lost", cleanup="unknown")
        reloaded["managed_native"]["state"] = "stopped"
        reloaded["cooperative_job"]["state"] = "lost"
        for scenario, observations in (("cancel", cancelled), ("disconnect", disconnected),
                                       ("reload", reloaded), ("loss", lost), ("window", reports),
                                       ("provider", reports)):
            capture(scenario, observations)
        self.assertEqual(len(expected), 18)
        self.assertEqual({pair["comparison"] for pair in expected}, {"equivalent", "different", "blocked"})
        return expected, set(rt05["ROUTES"].values())

    def tool_observation(self, root, descriptor, profile, passed):
        inventory = q.load_inventory(root / profile["inventory"]["path"])
        release = q.discover_release_entries(ROOT, self.release)
        contexts = q.load_required_contexts(self.fixture.contexts)
        row = next(item for item in q.build_denominator(profile, inventory, contexts, release)
                   if item["kind"] == "tool" and item["entry_key"] == "call_api")
        path = root / f"observations-{profile['profile_kind']}.json"
        ref = self.common["write_evidence"](root, "tool-oracle.json", {"offline_fixture": True})
        file = q.artifact_reference(root, ref, "tool oracle")
        row.update(status="passed" if passed else "failed", route="domain_tool",
                   reason="Offline fixture for a target-specific tool result.",
                   readbacks=[{"method": "host_probe", "procedure": file, "log": file, "expected": "7",
                               "observed": "7" if passed else "8", "observed_utc": "2026-01-01T12:00:00Z"}])
        path.write_bytes(q.pretty_json_bytes([row]))
        for variant in descriptor["variants"]:
            if variant["profile_id"] == profile["profile_id"]:
                variant["observations"] = [path.name]

    def test_actual_writers_to_matrix_bundle_download_and_verification(self):
        # Each architecture writes to a separate root, with the same relative
        # names and different provider bytes, outcomes and executable hashes.
        profiles = {}
        composition_results = {}
        for index, target in enumerate(q.TARGETS[:2]):
            root = self.matrix / target
            binary = self.binary(target)
            stock = self.capture(root, binary, target, "stock", legacy_card=True)
            extensions = self.capture(root, binary, target, "extensions")
            profiles[target] = (stock, extensions)
            self.card(root, extensions, "WF.FX.01", "passed", "domain", subcase="chain")
            self.card(root, extensions, "WF.FX.01", "blocked", "manual", subcase="instrument")
            self.card(root, stock, "WF.ITEM.01", "failed", "domain", subcase="edit")
            self.card(root, stock, "WF.UI.01", "untested", "manual", subcase="floating")
            composition_results[target] = self.composition(root, extensions)
            if index:
                # Restart failure has no usable inventory despite discovery
                # profiles from other attempts on this same architecture.
                self.attempt(root, target, binary, run_id="isolation", attempt="main", failed=True)
                self.attempt(root, target, binary, run_id="isolation-restart", attempt="restart",
                             previous="isolation", failed=True)
            else:
                self.attempt(root, target, binary, run_id="isolation", attempt="main", profile=stock)
                self.attempt(root, target, binary, run_id="isolation-restart", attempt="restart",
                             previous="isolation", profile=stock)
            self.run_script("build-coverage.py", "--collect", "--input", root, "--binary", binary,
                            "--commit", self.commit, "--build-version", self.version)
            source = q.load_json(root / "source.json")
            self.assertEqual(len(source["variants"]), 2)
            self.assertEqual(sum(len(item["workflow_observations"]) for item in source["variants"]), 33)
            self.assertEqual(sum(len(item["composition_runs"]) for item in source["variants"]), 18)
            self.assertEqual(len(source["native_runs"]), 2 if index else 0)
            # A route log is not independent tool proof; supply a distinct fixture oracle.
            for profile in (stock, extensions):
                self.tool_observation(root, source, profile, passed=index == 0)
            (root / "source.json").write_bytes(q.pretty_json_bytes(source))

        (self.matrix / "source.json").write_bytes(q.pretty_json_bytes({
            "schema_version": 1, "commit": self.commit, "build_version": self.version,
            "sources": list(profiles), "release": self.release,
        }))
        bundle = self.fixture.temp / "bundle"
        args = ("--input", self.matrix, "--contexts", self.fixture.contexts)
        self.run_script("build-coverage.py", *args, "--output", bundle)
        downloaded = self.fixture.temp / "downloaded"
        shutil.copytree(bundle, downloaded)
        trusted = self.fixture.temp / "trusted-release.json"
        trusted.write_bytes(q.pretty_json_bytes({"entries": q.discover_release_entries(ROOT, self.release)}))
        check = ("--check", "--output", downloaded, "--trusted-contexts", self.fixture.contexts,
                 "--trusted-release", trusted)
        self.run_script("build-coverage.py", *check)
        verified = bc.verify_bundle(downloaded, contexts_path=self.fixture.contexts, trusted_release=trusted)
        slots = verified["manifest"]["targets"]
        matrix_rows = bc.load_bundle_rows(downloaded)[1]
        for index, (target, (stock, extensions)) in enumerate(profiles.items()):
            self.assertEqual(len(slots[target]["profiles"]), 2)
            for entry in slots[target]["profiles"]:
                public = q.load_json(downloaded / entry["profile"]["path"])
                self.assertIn(public["profile_id"], (stock["profile_id"], extensions["profile_id"]))
                self.assertEqual(public["source_identity"], stock["source_identity"])
                self.assertEqual(public["source_identity"]["binary_sha256"], sha(self.binary(target).read_bytes()))
                extension = public["profile_kind"] == "extensions"
                if extension:
                    self.assertEqual(public["providers"][1]["fingerprint"], sha(f"{target} offline provider bytes".encode()))
                    self.assertEqual(q.verify_file(downloaded, public["providers"][1]["files"][0]),
                                     f"{target} offline provider bytes".encode())
                    expected, _ = composition_results[target]
                    self.assertCountEqual(
                        [q.canonical_json_bytes(pair) for pair in verified["composition_runs"][public["profile_id"]]],
                        [q.canonical_json_bytes(pair) for pair in expected],
                    )
                else:
                    self.assertEqual(public["providers"][1]["availability"], "absent")
                    self.assertNotIn("files", public["providers"][1])
            cards = verified["workflow_observations"][extensions["profile_id"]]
            self.assertEqual({(item["route"], item["subcase"], item["status"]) for item in cards
                              if item["case_id"] == "WF.FX.01"},
                             {("domain", "chain", "passed"), ("manual", "instrument", "blocked")})
            rt05_cards = [item for item in cards if item["case_id"] == "WF.COMPOSE.01"]
            _, routes = composition_results[target]
            self.assertEqual(len(rt05_cards), 27)
            self.assertEqual({(item["route"], item["subcase"]) for item in rt05_cards},
                             {(route, subcase) for route in routes for subcase in
                              ("normal", "cancel", "disconnect", "reload", "loss", "window", "provider")})
            self.assertEqual({item["status"] for item in rt05_cards}, {"passed", "failed", "blocked"})
            self.assertTrue(all(item["status"] == "blocked" for item in rt05_cards
                                if item["subcase"] in {"loss", "window", "provider"}))
            render, = [item for item in cards if item["case_id"] == "WF.AUDIO.01"]
            self.assertEqual(render["status"], "passed")
            stock_cards = verified["workflow_observations"][stock["profile_id"]]
            self.assertEqual({item["status"] for item in stock_cards}, {"passed", "failed", "untested"})
            edit_attempts = [item for item in stock_cards if item.get("subcase") == "edit"]
            self.assertEqual(len({item["attempt_id"] for item in edit_attempts}), 2)
            attempts = {run["run_id"]: run for run in verified["native_runs"][target]}
            self.assertEqual(attempts["isolation-restart"]["previous_run_id"], "isolation")
            self.assertEqual(attempts["isolation"]["state"], "failed" if index else "passed")
            self.assertEqual(attempts["isolation"]["profile_id"], None if index else stock["profile_id"])
            kinds = {(row["profile_id"], row["entry_key"]): row["status"]
                     for _, rows in matrix_rows for row in rows if row["kind"] in ("workflow", "tool")}
            self.assertEqual(kinds[extensions["profile_id"], "WF.FX.01"], "blocked")
            self.assertEqual(kinds[extensions["profile_id"], "WF.COMPOSE.01"], "failed")
            self.assertEqual(kinds[extensions["profile_id"], "WF.AUDIO.01"], "passed")
            self.assertEqual(kinds[stock["profile_id"], "WF.ITEM.01"], "failed")
            self.assertEqual(kinds[stock["profile_id"], "WF.UI.01"], "untested")
            self.assertEqual(kinds[extensions["profile_id"], "call_api"], "failed" if index else "passed")
            output = self.run_script("tool-coverage.py", "--bundle", downloaded, "--target", target,
                                     "--json", code=1)
            self.assertEqual(json.loads(output.stdout)["covered"], 0 if index else 1)
            digest = next(entry["profile"]["sha256"] for entry in slots[target]["profiles"]
                          if extensions["profile_id"] in entry["profile"]["path"])
            output = self.run_script("tool-coverage.py", "--bundle", downloaded, "--target", target,
                                     "--profile-sha256", digest, "--json", code=1)
            self.assertEqual(json.loads(output.stdout)["covered"], 0 if index else 1)
            wrong_target = q.TARGETS[1 - index]
            output = self.run_script("tool-coverage.py", "--bundle", downloaded, "--target", wrong_target,
                                     "--profile-sha256", digest, "--json", code=1)
            self.assertEqual(json.loads(output.stdout)["covered"], 0)

        target = q.TARGETS[1]
        root = self.matrix / target
        raw = root / "isolation/isolation-restart/idle.raw.json"
        original = raw.read_bytes()
        raw.write_bytes(original.replace(b"true", b"null"))
        output = self.run_script("build-coverage.py", *args, "--output", self.fixture.temp / "bad-raw", code=1)
        self.assertIn("digest mismatch", output.stderr)
        raw.write_bytes(original)
        published = next(ref for group in slots[target]["native_runs"] for ref in group["artifacts"]
                         if ref["path"].endswith("isolation-restart/startup.log"))
        (downloaded / published["path"]).write_bytes(b"modified")
        output = self.run_script("build-coverage.py", *check, code=1)
        self.assertIn("published evidence", output.stderr)
        (downloaded / published["path"]).write_bytes(b"fixture startup bytes\r\n")
        composition_output = next(
            reference for profile in slots[target]["profiles"] for group in profile["composition_runs"]
            for reference in group["artifacts"] if reference["path"].endswith("normalized.json")
        )
        (downloaded / composition_output["path"]).write_bytes(b"changed RT-05 normalized bytes")
        output = self.run_script("build-coverage.py", *check, code=1)
        self.assertIn("published evidence", output.stderr)

        source = q.load_json(root / "source.json")
        extension = next(item for item in source["variants"] if item["profile_kind"] == "extensions")
        reference = extension["workflow_observations"][0]
        card = q.load_json(root / reference["path"])
        card["profile_id"] = profiles[target][0]["profile_id"]
        (root / reference["path"]).write_bytes(q.pretty_json_bytes(card))
        extension["workflow_observations"][0] = q.file_reference(root, reference["path"])
        (root / "source.json").write_bytes(q.pretty_json_bytes(source))
        output = self.run_script("build-coverage.py", *args, "--output", self.fixture.temp / "bad-card", code=1)
        self.assertIn("another profile", output.stderr)

    def test_failed_start_without_inventory_and_other_executable_rejected(self):
        root = self.fixture.temp / "failed-only"
        target = q.TARGETS[0]
        binary = self.binary(target)
        self.attempt(root, target, binary, run_id="startup", attempt="main", failed=True)
        self.attempt(root, target, binary, run_id="startup-restart", attempt="restart",
                     previous="startup", failed=True)
        args = ("--collect", "--input", root)
        self.run_script("build-coverage.py", *args, "--binary", binary)
        bundle = self.fixture.temp / "failed-bundle"
        manifest, _ = bc.assemble_bundle(root, bundle, contexts_path=self.fixture.contexts)
        self.assertEqual(manifest["targets"][target]["native_status"], "blocked")
        self.assertEqual(manifest["targets"][target]["profiles"], [])
        self.assertEqual({run["state"] for run in bc.verify_bundle(bundle)["native_runs"][target]}, {"failed"})
        output = self.run_script("build-coverage.py", *args, "--binary", self.binary(target, alternate=True), code=1)
        self.assertIn("another executable", output.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
