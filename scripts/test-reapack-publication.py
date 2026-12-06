#!/usr/bin/env python3
"""Offline exercise of production ReaPack generation, filtering and verification.

The indexer and HTTP responses use private fixtures. This never launches REAPER,
contacts the network, signs or publishes.
"""

from __future__ import annotations

import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PACKAGER = ROOT / "scripts" / "package-bridge.py"
FIXTURES = ROOT / "tests" / "fixtures" / "reapack-publication"
WORKFLOW = ROOT / ".github" / "workflows" / "packages.yml"
VERSION = "0.0.0-fixture"
COMMIT = "4fe027e4684a8f69fb13f256026edd06e7107f92"
AUTHOR = "Publication Fixture"
CATEGORY = "mcp-reaper"
TARGET = "aarch64-apple-darwin"
EXPECTED_LUA = (
    "mcp_reaper_bridge.lua",
    "mcp_reaper_module_a.lua",
    "mcp_reaper_module_b.lua",
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def load_packager():
    spec = importlib.util.spec_from_file_location("reapack_publication_packager", PACKAGER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_ci_validator():
    spec = importlib.util.spec_from_file_location("reapack_ci_validator", ROOT / "scripts/release-verification.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fail(message):
    raise AssertionError(message)


def inject_private_staging(repo, fixture_dir, scratch):
    """Add internals that must never reach the publication archive."""
    git_directory = repo / ".git"
    git_directory.mkdir()
    (git_directory / "config").write_bytes((fixture_dir / "git-config").read_bytes())
    (git_directory / "HEAD").write_text("ref: refs/heads/fixture\n", encoding="utf-8")
    (repo / "unknown-sentinel.bin").write_bytes(
        (fixture_dir / "unknown-sentinel.bin").read_bytes()
    )
    (repo / CATEGORY / "unknown-sentinel.lua").write_text(
        "return 'undeclared unknown Lua blob'\n", encoding="utf-8"
    )
    original_worker = scratch / "original-worker"
    original_worker.write_bytes(b"original worker executable bytes\n")
    os.symlink(original_worker, repo / CATEGORY / "artifact-worker-original")
    os.symlink(original_worker, repo / CATEGORY / "mcp_reaper_worker.lua")
    (repo / "index.xml").write_bytes((fixture_dir / "index.xml").read_bytes())

    # The injected staging internals must actually exist before filtering.
    for path in (
        repo / ".git" / "config",
        repo / ".mcp-reaper-generated",
        repo / "unknown-sentinel.bin",
        repo / CATEGORY / "unknown-sentinel.lua",
    ):
        if not path.is_file():
            fail(f"fixture staging file was not created: {path}")
    if not (repo / CATEGORY / "artifact-worker-original").is_symlink():
        fail("fixture worker-original symlink was not created")


def manifest_sources(repo):
    sources = []
    for name in EXPECTED_LUA:
        path = repo / CATEGORY / name
        data = path.read_bytes()
        sources.append({
            "path": f"{CATEGORY}/{name}",
            "bytes": len(data),
            "sha256": sha256(data),
        })
    return sources


def enumerate_archive(archive_path):
    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()
        files = {}
        links = []
        names = []
        for member in members:
            names.append(member.name)
            if member.issym() or member.islnk():
                links.append((member.name, member.linkname))
            elif member.isfile():
                handle = archive.extractfile(member)
                files[member.name] = b"" if handle is None else handle.read()
        return names, files, links


def check_publication_builder():
    packager = load_packager()
    bridge = FIXTURES / "bridge"
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-reapack-publication-") as temporary:
        scratch = Path(temporary)
        output = scratch / "output"
        output.mkdir()
        sources = packager.discover_bridge_files(bridge)
        repo, modules = packager._compose_source_tree(
            output,
            bridge_files=sources,
            version=VERSION,
            author=AUTHOR,
            bridge_dir=bridge,
            category_name=CATEGORY,
        )
        if sorted(modules) != sorted(EXPECTED_LUA[1:]):
            fail(f"generated module list changed: {modules!r}")
        inject_private_staging(repo, FIXTURES, scratch)

        publication = packager._prepare_publication_tree(repo, output, VERSION, repo / "index.xml")
        if publication is None:
            fail("publication tree was not generated")
        archive_path = output / "mcp-reaper-fixture.bridge-reapack.tar.gz"
        packager._archive_reapack(publication, archive_path)
        names, files, links = enumerate_archive(archive_path)
        if len(names) != len(set(names)):
            fail(f"publication archive contains duplicate members: {names!r}")

        expected = {"index.xml", *(f"{CATEGORY}/{name}" for name in EXPECTED_LUA)}
        if set(files) != expected:
            fail(
                "publication archive file members differ from index-declared sources: "
                f"extra={sorted(set(files) - expected)} missing={sorted(expected - set(files))}"
            )
        if links:
            fail(f"publication archive contains symlink/hardlink members: {links}")
        for name in names:
            if name.startswith("/") or ".." in Path(name).parts:
                fail(f"publication archive contains an unsafe member: {name}")
            parts = name.replace("\\", "/").split("/")
            if any(part in {".git", ".mcp-reaper-generated"} for part in parts):
                fail(f"publication archive contains internal staging: {name}")
            if any("unknown-sentinel" in part or "artifact-worker-original" in part
                   or "mcp_reaper_worker.lua" in part for part in parts):
                fail(f"publication archive contains an undeclared blob: {name}")

        # Every manifest source is present with exact bytes.
        manifest = {"version": VERSION, "category": CATEGORY, "sources": manifest_sources(repo)}
        for source in manifest["sources"]:
            path = source["path"]
            if path not in files:
                fail(f"manifest source was dropped from publication: {path}")
            if len(files[path]) != source["bytes"] or sha256(files[path]) != source["sha256"]:
                fail(f"manifest source bytes changed in publication: {path}")
        for name in EXPECTED_LUA[1:]:
            published = files[f"{CATEGORY}/{name}"]
            if published != (bridge / name).read_bytes():
                fail(f"support module bytes changed in publication: {name}")
        entry = files[f"{CATEGORY}/{EXPECTED_LUA[0]}"].decode("utf-8")
        if "-- @provides" not in entry or "[main=main]" not in entry:
            fail("published entry lost its generated ReaPack metadata")

        # Index references are exact and map to published bytes.
        index_root = ET.fromstring(files["index.xml"])
        refs = [source.get("file") for source in index_root.iter("source")]
        if any(not ref for ref in refs):
            fail(f"index contains a source without a file attribute: {refs!r}")
        expected_refs = [name for name in EXPECTED_LUA]
        if sorted(refs) != sorted(expected_refs):
            fail(f"index refs differ from declared Lua sources: {refs!r}")
        if len(refs) != len(set(refs)):
            fail(f"index contains duplicate refs: {refs!r}")
        for ref in refs:
            if f"{CATEGORY}/{ref}" not in files:
                fail(f"index ref does not map to a published member: {ref!r}")

        # The on-disk publication tree is also exactly the filtered set.
        disk_files = {
            path.relative_to(publication).as_posix()
            for path in publication.rglob("*") if path.is_file() or path.is_symlink()
        }
        if disk_files != expected:
            fail(f"publication tree contains unexpected entries: {sorted(disk_files ^ expected)}")
        if any(path.is_symlink() for path in publication.rglob("*")):
            fail("publication tree contains a symlink")
        marker = publication / ".mcp-reaper-generated"
        if marker.exists():
            fail("publication tree retained the managed marker")

        print(
            "PASS filtered publication archive: "
            f"{len(files)} files, {len(names)} members, no staging or undeclared blobs"
        )
        print(
            "PASS manifest sources preserved: "
            + ", ".join(source["path"] for source in manifest["sources"])
        )
        print("PASS index refs exact: " + ", ".join(refs))

        if publication.name != f"reapack-public-{VERSION}":
            fail(f"unexpected publication tree name: {publication.name!r}")
        if repo.name != f"reapack-{VERSION}":
            fail(f"unexpected staging tree name: {repo.name!r}")
        # The internal staging tree is retained for a rebuild; the archive
        # writer is only ever called on the clean publication tree.
        for internal in (repo / ".git" / "config", repo / ".mcp-reaper-generated"):
            if not internal.is_file():
                fail(f"rebuild staging input was removed: {internal}")
        print("PASS publication helper retains internal staging tree for rebuild")

        # Rebuild from a separately supplied index path.  A foreign file left
        # in the previous clean tree must not survive the rebuild.
        rebuild_index = scratch / "rebuild-index.xml"
        rebuild_index.write_bytes((FIXTURES / "index.xml").read_bytes())
        (publication / "foreign-after-publish.txt").write_bytes(
            b"must be removed by the rebuild\n"
        )
        rebuilt = packager._prepare_publication_tree(repo, output, VERSION, rebuild_index)
        if rebuilt is None:
            fail("publication tree was not rebuilt")
        disk_rebuilt = {
            path.relative_to(rebuilt).as_posix()
            for path in rebuilt.rglob("*") if path.is_file() or path.is_symlink()
        }
        if disk_rebuilt != expected:
            fail(f"rebuilt publication tree contains unexpected entries: {sorted(disk_rebuilt ^ expected)}")
        rebuilt_archive = output / "mcp-reaper-fixture-rebuilt.bridge-reapack.tar.gz"
        packager._archive_reapack(rebuilt, rebuilt_archive)
        rebuilt_names, rebuilt_files, rebuilt_links = enumerate_archive(rebuilt_archive)
        if set(rebuilt_files) != expected or rebuilt_links:
            fail(
                "rebuilt publication archive differs: "
                f"files={sorted(set(rebuilt_files) ^ expected)} links={rebuilt_links}"
            )
        if any(".git" in name.replace("\\", "/").split("/")
               or ".mcp-reaper-generated" in name for name in rebuilt_names):
            fail("rebuilt publication archive retained staging internals")
        print("PASS publication rebuild uses the supplied index path and excludes foreign files")


def inject_archive_member(source, destination, name, data):
    with tarfile.open(source, "r:gz") as original, tarfile.open(destination, "w:gz") as output:
        for member in original.getmembers():
            handle = original.extractfile(member) if member.isfile() else None
            output.addfile(member, handle)
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o600
        output.addfile(info, io.BytesIO(data))


def run_validator(packager, mode, path, template, *, error=None, public=True):
    args = [mode, str(path), "--source-commit", COMMIT, "--version", packager.package_version()]
    if template:
        args += ["--url-template", template]
    if public:
        args.append("--public")
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        code = packager.main(args)
    result = json.loads(stdout.getvalue())
    if error is not None:
        if code != 1 or error not in result.get("reason", ""):
            fail(f"{mode} expected {error!r}, returned {result}")
    elif code != 0 or result["state"] != "verified":
        fail(f"{mode} did not verify all staged files: {result}")
    return result


def run_ci_validator(ci, packages, template, *, downloaded=False, error=None):
    args = ["reapack", "--packages", str(packages), "--commit", COMMIT, "--target", TARGET, "--clean"]
    if downloaded:
        args.append("--downloaded")
    capture = io.StringIO()
    with patch.dict(os.environ, {"MCP_REAPER_REAPACK_URL_TEMPLATE": template or ""}), \
            redirect_stdout(capture), redirect_stderr(capture):
        result = ci.main(args)
    message = capture.getvalue()
    if error is not None:
        if result != 1 or error not in message:
            fail(f"CI verifier expected {error!r}, returned {result}: {message}")
    elif result != 0 or "verified hosted bytes" not in message:
        fail(f"CI verifier did not verify hosted sources: {message}")


def check_offline_report(report):
    if report["native_import"]["state"] != "untested" or report["native_import"]["qualified"]:
        fail(f"offline package claims a native import: {report['native_import']}")
    for field in ("cold_start", "worker_execution"):
        if report[field]["state"] != "untested":
            fail(f"offline package claims {field}: {report[field]}")
    if report["worker_verified"] or report["worker_enabled"] or report["signing"]["state"] != "not_checked":
        fail("offline package claims worker availability or signing")


class FixtureResponse(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def geturl(self):
        return self.url


def check_generated_indexes():
    ci = load_ci_validator()
    packager = ci.package_bridge
    version = packager.package_version()
    names = [source.name for source in packager.discover_bridge_files(ROOT / "bridge")]
    module = names[-1]
    tree_flag = "--verify-reapack-tree"
    archive_flag = "--verify-reapack-archive"
    with tempfile.TemporaryDirectory(prefix="mcp-reaper-reapack-verify-") as directory:
        root = Path(directory)
        indexer = root / ("reapack-index.py" if os.name == "nt" else "reapack-index")
        shutil.copyfile(FIXTURES / "fake-indexer.py", indexer)
        indexer.chmod(0o700)
        args = {
            "version": version,
            "source_commit_value": COMMIT,
            "server_target": TARGET,
            "indexer": indexer,
        }
        cases = (
            ("https://example.invalid/immutable/snapshot/$path",
             "https://example.invalid/immutable/snapshot/"),
            ("https://example.invalid/git/{source_commit}/$path",
             f"https://example.invalid/git/{COMMIT}/"),
            ("https://example.invalid/tag/v{version}/$path",
             f"https://example.invalid/tag/v{version}/"),
            ("https://example.invalid/git/{source_commit}/v{version}/$path",
             f"https://example.invalid/git/{COMMIT}/v{version}/"),
            ("https://example.invalid/git/{source_commit}/$version/$path",
             f"https://example.invalid/git/{COMMIT}/{version}/"),
        )
        suffix = "?format=raw&bridge=mcp-reaper/mcp_reaper_bridge.lua"
        hosted = {}
        response_urls = {}

        def fake_http_open(request, *, timeout):
            url = request.full_url
            if url not in hosted:
                raise urllib.error.HTTPError(url, 404, "fixture missing", None, None)
            source = hosted[url]
            data = source.read_bytes() if isinstance(source, Path) else source
            return FixtureResponse(data, response_urls.get(url, url))

        with patch.object(packager, "_git_staging_repo"), \
                patch.object(packager.urllib.request.OpenerDirector, "open", side_effect=fake_http_open) as http:
            for number, (template, base) in enumerate(cases):
                template += "?format=raw&bridge=$package"
                output = root / f"case-{number}"
                tree = output / f"reapack-{version}"
                hosted.clear()
                hosted.update({f"{base}{CATEGORY}/{name}{suffix}": tree / CATEGORY / name
                               for name in names})
                report = packager.build(output=output, url_template=template, public=True, **args)
                if report["indexer"].get("indexer_version") != "1.2.6" or report["public"]["state"] != "verified":
                    fail(f"packager did not exercise the pinned indexer fixture and byte checks: {report}")
                report_path = output / f"mcp-reaper-{TARGET}.bridge-companion.json"
                check_offline_report(json.loads(report_path.read_text(encoding="utf-8")))
                downloaded_dir = root / f"download-{number}"
                downloaded_dir.mkdir()
                downloaded = downloaded_dir / report["package"]["archive"]["path"]
                shutil.copyfile(output / downloaded.name, downloaded)
                ci_report = f"mcp-reaper-{TARGET}.bridge-package-report.json"
                (output / ci_report).write_text(json.dumps(report), encoding="utf-8")
                shutil.copyfile(output / ci_report, downloaded_dir / ci_report)
                http.reset_mock()
                for mode, path in ((tree_flag, tree), (archive_flag, downloaded)):
                    result = run_validator(packager, mode, path, template)
                    if result["hosted_bytes"] != "verified" or result["files"] != len(names):
                        fail(f"{mode} did not validate hosted bytes")
                run_ci_validator(ci, output, template)
                run_ci_validator(ci, downloaded_dir, template, downloaded=True)
                if http.call_count != 4 * len(names):
                    fail("both CI stages and packager validation modes must download every indexed source")

            paths = ((tree_flag, tree), (archive_flag, downloaded))
            for invalid, error in (
                ("https://example.invalid/{unresolved}/$path", "unsupported placeholder"),
                ("https://example.invalid/$missing/$path", "unsupported placeholder"),
                ("https://example.invalid/$commit/$path", "must not use $commit"),
                ("https://example.invalid/only-$package", "must contain $path"),
                ("file:///tmp/reapack/$path", "requires https://"),
                ("http://example.invalid/$path", "requires https://"),
                ("https://localhost./$path", "refuses local URL hosts"),
                ("https://127.1/$path", "private or non-routable"),
                ("https://[::1]/$path", "private or non-routable"),
                ("https://100.64.0.1/$path", "private or non-routable"),
                (None, "requires an immutable hosted --url-template"),
            ):
                for mode, path in paths:
                    http.reset_mock()
                    run_validator(packager, mode, path, invalid, error=error)
                    if http.called:
                        fail("invalid template reached the HTTP boundary")
                run_ci_validator(ci, output, invalid, error=error)
                run_ci_validator(ci, downloaded_dir, invalid, downloaded=True, error=error)

            url = f"{base}{CATEGORY}/{module}{suffix}"
            source = hosted.pop(url)
            for mode, path in paths:
                run_validator(packager, mode, path, template, error="HTTP Error 404")
            correct = source.read_bytes()
            for wrong in (correct + b"x", bytes([correct[0] ^ 1]) + correct[1:]):
                hosted[url] = wrong
                error = "does not match the exact generated bytes"
                for mode, path in paths:
                    run_validator(packager, mode, path, template, error=error)
                run_ci_validator(ci, output, template, error=error)
                run_ci_validator(ci, downloaded_dir, template, downloaded=True, error=error)
            hosted[url] = correct
            response_urls[url] = "https://127.0.0.1/redirected.lua"
            for mode, path in paths:
                run_validator(packager, mode, path, template, error="private or non-routable")
            response_urls.clear()

            index = tree / "index.xml"
            original = index.read_bytes()
            wrong_archive = root / "wrong-archive.tar.gz"
            clean = root / "clean"
            shutil.copytree(output / report["publication_tree"], clean)
            invalid_indexes = (
                ("file:///tmp/other.lua", "requires https://"),
                ("https://192.168.10.1/other.lua", "private or non-routable"),
                (f"{base}unrelated/{module}{suffix}", "does not match the configured template"),
                (f"{base}{CATEGORY}/{{unresolved}}/{module}{suffix}",
                 "does not match the configured template"),
                (None, "source list is incomplete"),
            )
            for wrong_url, error in invalid_indexes:
                xml = ET.fromstring(original)
                release = xml.find("./category/reapack/version")
                last = release.findall("source")[-1]
                if wrong_url is None:
                    release.remove(last)
                else:
                    last.text = wrong_url
                index.write_bytes(ET.tostring(xml))
                (clean / "index.xml").write_bytes(index.read_bytes())
                packager._archive_reapack(clean, wrong_archive)
                for mode, path in ((tree_flag, tree), (archive_flag, wrong_archive)):
                    http.reset_mock()
                    run_validator(packager, mode, path, template, error=error)
                    if http.called:
                        fail("invalid index reached the HTTP boundary")

            index.write_bytes(original)
            (clean / "index.xml").write_bytes(original)
            archived_module = clean / CATEGORY / module
            archived_module.write_bytes(bytes([correct[0] ^ 1]) + correct[1:])
            packager._archive_reapack(clean, wrong_archive)
            run_validator(packager, archive_flag, wrong_archive, template,
                          error="does not match the exact generated bytes")
            archived_module.unlink()
            packager._archive_reapack(clean, wrong_archive)
            run_validator(packager, archive_flag, wrong_archive, template, error="archive is missing files")
            (tree / CATEGORY / module).unlink()
            run_validator(packager, tree_flag, tree, template, error="staged source is missing")

            for member, error in (
                (".git/config", "Unexpected ReaPack archive member"),
                (".mcp-reaper-generated", "Unexpected ReaPack archive member"),
                (f"{CATEGORY}/{module}", "Duplicate ReaPack archive member"),
            ):
                inject_archive_member(downloaded, wrong_archive, member, b"private fixture")
                run_validator(packager, archive_flag, wrong_archive, template, error=error)
            run_ci_validator(ci, output, template, error="staged source is missing")

            http.reset_mock()
            scratch = packager.build(output=root / "scratch", **args)
            scratch_tree = root / "scratch" / scratch["staging_tree"]
            result = run_validator(packager, tree_flag, scratch_tree, None, public=False)
            if result["hosted_bytes"] != "not_requested" or http.called:
                fail("scratch tree verification claimed a public byte download")

        native_output = root / "reaperpkg"
        try:
            packager.build(output=native_output, package_format="ReaperPkg", strict=True, **args)
        except packager.PackageError as error:
            if "Native ReaperPkg import" not in str(error):
                fail(f"strict .ReaperPkg refused for the wrong reason: {error}")
        else:
            fail("strict .ReaperPkg succeeded without a native host")
        report_path = native_output / f"mcp-reaper-{TARGET}.bridge-companion.json"
        reaperpkg = json.loads(report_path.read_text(encoding="utf-8"))
        check_offline_report(reaperpkg)
        if reaperpkg["state"] != "unqualified":
            fail("offline .ReaperPkg lost its unqualified status")

    print("PASS generated indexes and downloaded archives share URL and exact-byte validation (offline HTTP fixture)")
    print("PASS both package reports distinguish packaging from native import, cold start, worker execution and signing")


def check_real_workflow():
    if not WORKFLOW.is_file():
        fail(f"CI workflow is missing: {WORKFLOW}")
    text = WORKFLOW.read_text(encoding="utf-8")
    upload = re.search(
        r"(?m)^\s+name: mcp-reaper-\$\{\{ matrix\.target \}\}\n(?:\s+#[^\n]*\n)?"
        r"\s+path: [^\n]*/mcp-reaper-\$\{\{ matrix\.target \}\}\.\*\n"
        r"\s+if-no-files-found: error$", text)
    if not upload:
        fail("CI does not require the filtered per-target bridge archive for upload")
    if not re.search(r"cp -- \S+\.bridge-reapack\.tar\.gz \S*mcp-reaper-reapack\.tar\.gz", text):
        fail("CI release does not copy the producer's filtered bridge-reapack archive")
    if text.count("scripts/release-verification.py reapack") != 2:
        fail("CI package and release must both invoke the ReaPack validator")
    print("PASS CI package and release validate the producer's filtered archive before publication")


def main():
    try:
        check_publication_builder()
        check_generated_indexes()
        check_real_workflow()
        return 0
    except AssertionError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
