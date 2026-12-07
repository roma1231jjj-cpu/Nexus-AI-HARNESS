import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nexus import update


class DataBackupTests(unittest.TestCase):
    def test_backup_copies_critical_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "config.local.json").write_text(json.dumps({"mode": "act"}), encoding="utf-8")
            (data / "token").write_text("abc", encoding="utf-8")
            with mock.patch.object(update.config, "DATA", data):
                result = update.data_backup()
            self.assertTrue(result["ok"])
            backup = Path(result["backup"])
            self.assertEqual(
                json.loads((backup / "config.local.json").read_text(encoding="utf-8"))["mode"], "act"
            )
            self.assertEqual(sorted(result["files"]), ["config.local.json", "token"])
            self.assertTrue((backup / "manifest.json").exists())

    def test_backup_keeps_three_and_prunes_old(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "config.local.json").write_text("{}", encoding="utf-8")
            root = data / ".backup"
            root.mkdir()
            for i in range(2):
                stale = root / f"b-{i}"
                stale.mkdir()
                (stale / "keep.txt").write_text("x", encoding="utf-8")
            with mock.patch.object(update.config, "DATA", data):
                result = update.data_backup()
                for _ in range(2):
                    update.data_backup()
            names = sorted(p.name for p in root.iterdir())
            self.assertEqual(len(names), 3, names)
            self.assertFalse(names[-1] in {"b-0", "b-1"})
            self.assertTrue((root / names[0] / "keep.txt").exists())

    def test_backup_preserves_file_mode(self) -> None:
        """M1: бэкап token с 0600 не становится 0644 — права копируются с оригинала."""
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            token = data / "token"
            token.write_text("secret", encoding="utf-8")
            try:
                os.chmod(token, 0o600)
            except OSError:
                self.skipTest("chmod недоступен на этой ОС")
            with mock.patch.object(update.config, "DATA", data):
                result = update.data_backup()
            self.assertTrue(result["ok"])
            copy = Path(result["backup"]) / "token"
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode),
                             stat.S_IMODE(token.stat().st_mode))

    def test_backup_without_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(update.config, "DATA", Path(tmp) / "missing"):
                result = update.data_backup()
            self.assertTrue(result["ok"])
            self.assertNotIn("backup", result)


if __name__ == "__main__":
    unittest.main()
