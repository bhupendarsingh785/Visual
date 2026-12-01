import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import release_engine
from autonomous_development_engine import create_task, workspace_fingerprint, write_artifact


class ReleaseEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.task = create_task("Package demo", "Build and verify a release", "build", self.home)
        self.task_id = self.task["id"]
        self.workspace = Path(self.task["workspace"])
        write_artifact(self.task_id, "src/main.py", "print('hello release')\n", self.home)
        write_artifact(self.task_id, "README.md", "# Demo\n", self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def _reviewed(self):
        return {"status": "awaiting_owner_approval",
                "workspace_sha256": workspace_fingerprint(self.task_id, self.home)}

    def test_requires_completed_review_gates(self):
        with patch.object(release_engine, "orchestration_current", return_value={"status": "running"}):
            with self.assertRaises(PermissionError):
                release_engine.build_release(self.task_id, self.home)

    def test_builds_and_verifies_deterministic_release(self):
        with patch.object(release_engine, "orchestration_current", side_effect=lambda *_: self._reviewed()):
            first = release_engine.build_release(self.task_id, self.home)
            first_bytes = Path(first["archive"]).read_bytes()
            second = release_engine.build_release(self.task_id, self.home)
        self.assertEqual(first["status"], "verified_candidate")
        self.assertTrue(first["verification"]["ok"])
        self.assertEqual(first_bytes, Path(second["archive"]).read_bytes())
        self.assertEqual(len(first["package_sha256"]), 64)
        with zipfile.ZipFile(first["archive"]) as zf:
            self.assertIn("RELEASE-MANIFEST.json", zf.namelist())
            manifest = json.loads(zf.read("RELEASE-MANIFEST.json"))
        self.assertEqual(manifest["file_count"], 2)

    def test_workspace_change_invalidates_review(self):
        with patch.object(release_engine, "orchestration_current", side_effect=lambda *_: self._reviewed()):
            release_engine.build_release(self.task_id, self.home)
            write_artifact(self.task_id, "src/main.py", "print('changed')\n", self.home)
            with self.assertRaisesRegex(ValueError, "workspace changed"):
                release_engine.build_release(self.task_id, self.home)

    def test_secret_filename_and_secret_content_are_blocked(self):
        (self.workspace / ".env").write_text("API_KEY=example", encoding="utf-8")
        with patch.object(release_engine, "orchestration_current", side_effect=lambda *_: self._reviewed()):
            with self.assertRaisesRegex(ValueError, "filename blocked"):
                release_engine.build_release(self.task_id, self.home)
        (self.workspace / ".env").unlink()
        (self.workspace / "credential.txt").write_text("token=ghp_" + "A" * 36, encoding="utf-8")
        with patch.object(release_engine, "orchestration_current", side_effect=lambda *_: self._reviewed()):
            with self.assertRaisesRegex(ValueError, "credential material"):
                release_engine.build_release(self.task_id, self.home)

    def test_symlink_is_blocked(self):
        target = self.workspace / "outside.txt"
        target.write_text("outside", encoding="utf-8")
        link = self.workspace / "linked.txt"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")
        with patch.object(release_engine, "orchestration_current", side_effect=lambda *_: self._reviewed()):
            with self.assertRaisesRegex(ValueError, "symlink"):
                release_engine.build_release(self.task_id, self.home)

    def test_archive_tampering_fails_checksum_verification(self):
        with patch.object(release_engine, "orchestration_current", side_effect=lambda *_: self._reviewed()):
            result = release_engine.build_release(self.task_id, self.home)
        archive = Path(result["archive"])
        archive.write_bytes(archive.read_bytes() + b"tamper")
        checked = release_engine.verify_release(self.task_id, self.home)
        self.assertFalse(checked["ok"])
        self.assertTrue(any("SHA-256" in item for item in checked["errors"]))


if __name__ == "__main__":
    unittest.main()
