"""Offline collision checks for the embedded Linux launch and handoff helpers."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


MODULE = (Path(__file__).resolve().parents[1] / "bridge" / "mcp_reaper_analysis_worker.lua").read_text(
    encoding="utf-8"
)
FILES = MODULE.split("local launch_files_program = [==[", 1)[1].split("]==]", 1)[0]
SUPERVISOR = MODULE.split("local supervisor_program = [==[", 1)[1].split("sub run_job {", 1)[0]
PUBLISH = SUPERVISOR + """
($tag, $stage_id, my $kind) = @ARGV;
my $reply = $kind eq 'success' ? {token => 'a' x 64, kind => 'disk'}
    : {failure => {event => 'error', code => 'worker_unavailable'}};
publish_handoff('./pcm', $reply);
"""
TAG = "b" * 32


class LaunchCleanup(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        self.runner, self.stage, self.receipt = (
            self.root / ("pcm." + suffix) for suffix in ("sh", "part", "json")
        )

    def perl(self, script, *args, success=True):
        result = subprocess.run(
            ["perl", "-", *args], input=script, text=True, cwd=self.root,
            capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout.strip()

    def reserve(self, success=True):
        ids = self.perl(FILES, "reserve", "./pcm", "#!/bin/sh\nexec true", TAG, success=success)
        if success:
            self.runner_id, self.stage_id = ids.split()
            self.assertEqual(self.stage.read_bytes(), TAG.encode())

    def release(self, committed=False):
        self.perl(FILES, "release", "./pcm", self.runner_id, self.stage_id, str(int(committed)))

    def test_occupied_names_survive_reservation(self):
        for path in (self.runner, self.stage, self.receipt):
            with self.subTest(path=path):
                path.write_bytes(b"occupied")
                self.reserve(False)
                self.assertEqual(list(self.root.iterdir()), [path])
                self.assertEqual(path.read_bytes(), b"occupied")
                path.unlink()

    def test_no_overwrite_on_success_or_failure(self):
        for kind in ("success", "failure"):
            with self.subTest(kind=kind):
                self.reserve()
                self.receipt.write_bytes(b"late collision")
                self.perl(PUBLISH, TAG, self.stage_id, kind, success=False)
                self.assertFalse(self.stage.read_bytes().endswith(b"\n"))
                self.release()
                self.assertEqual(list(self.root.iterdir()), [self.receipt])
                self.assertEqual(self.receipt.read_bytes(), b"late collision")
                self.receipt.unlink()

    def test_replaced_stage_cannot_publish(self):
        self.reserve()
        self.stage.rename(self.root / "original")
        self.stage.write_bytes(TAG.encode())
        self.perl(PUBLISH, TAG, self.stage_id, "failure", success=False)
        self.release()
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.stage.read_bytes(), TAG.encode())

    def test_uncommitted_link_is_not_a_published_receipt(self):
        self.reserve()
        os.link(self.stage, self.receipt)
        self.perl(PUBLISH, TAG, self.stage_id, "failure", success=False)
        self.release()
        self.assertTrue(os.path.samefile(self.stage, self.receipt))
        self.assertEqual(self.receipt.read_bytes(), TAG.encode())

    def test_release_does_not_remove_reused_names(self):
        self.reserve()
        self.perl(PUBLISH, TAG, self.stage_id, "success")
        # Pin the retired inodes until after every name has been reused.
        original_runner = self.root / "old-runner"
        original_stage = self.root / "old-stage"
        self.runner.rename(original_runner)
        self.stage.rename(original_stage)
        self.receipt.unlink()
        for path in (self.runner, self.stage, self.receipt):
            path.write_bytes(b"reused")
        self.release(committed=True)
        for path in (self.runner, self.stage, self.receipt):
            self.assertEqual(path.read_bytes(), b"reused")

    def test_success_and_failure_cleanup_preserve_replacements(self):
        for kind in ("success", "failure"):
            for path in (self.runner, self.stage, self.receipt, None):
                with self.subTest(kind=kind, path=path):
                    self.reserve()
                    with self.runner.open("rb"), self.stage.open("rb") as pinned:
                        self.perl(PUBLISH, TAG, self.stage_id, kind)
                        self.assertTrue(pinned.read().endswith(b"\n"))
                        self.assertTrue(os.path.samefile(self.stage, self.receipt))
                    if path:
                        replacement = self.root / "replacement"
                        replacement.write_bytes(b"replacement")
                        replacement.replace(path)
                    self.release(committed=True)
                    if path:
                        self.assertEqual(path.read_bytes(), b"replacement")
                        path.unlink()
                    self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
