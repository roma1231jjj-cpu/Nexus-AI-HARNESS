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
            # Stale backups: имена после новых бэкапов (z > 2), чтобы они пережили prune
            stale1 = root / "b-z000000T000000Z"
            stale1.mkdir()
            (stale1 / "keep.txt").write_text("x", encoding="utf-8")
            stale2 = root / "b-z000000T000001Z"
            stale2.mkdir()
            (stale2 / "keep.txt").write_text("y", encoding="utf-8")
            with mock.patch.object(update.config, "DATA", data):
                update.data_backup()
                update.data_backup()
                update.data_backup()
            names = sorted(p.name for p in root.iterdir())
            # 2 stale + 3 new = 5, BACKUP_KEEP=3 → prune 2 oldest (новые)
            self.assertEqual(len(names), 3, names)
            # stale (z00...) должны выжить, потому что сортируются ПОСЛЕ новых
            self.assertTrue((root / names[2] / "keep.txt").exists())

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

    def test_backup_list_and_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "config.local.json").write_text('{"v": 1}', encoding="utf-8")
            (data / "token").write_text("t1", encoding="utf-8")
            with mock.patch.object(update.config, "DATA", data):
                update.data_backup()
                (data / "config.local.json").write_text('{"v": 2}', encoding="utf-8")
                (data / "token").write_text("t2", encoding="utf-8")
                listing = update.backup_list()
                self.assertEqual(len(listing["backups"]), 1)
                name = listing["backups"][0]["name"]
                self.assertRegex(name, r"^b-\d{8}T\d{6}(?:\.\d+)?Z$")
                self.assertIn("token", listing["backups"][0]["files"])
                result = update.backup_restore(name)
            self.assertTrue(result["ok"])
            self.assertEqual(sorted(result["restored"]), ["config.local.json", "token"])
            self.assertEqual((data / "token").read_text(encoding="utf-8"), "t1")
            self.assertEqual(json.loads((data / "config.local.json").read_text(encoding="utf-8"))["v"], 1)

    def test_backup_restore_rejects_bad_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(update.config, "DATA", Path(tmp) / "data"):
                for bad in ("../evil", "b-99999999", "b-20260101T000000X", "", "x"):
                    result = update.backup_restore(bad)
                    self.assertFalse(result["ok"], bad)

    def test_backup_restore_ignores_foreign_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "token").write_text("t1", encoding="utf-8")
            with mock.patch.object(update.config, "DATA", data):
                update.data_backup()
                name = update.backup_list()["backups"][0]["name"]
                stranger = data / ".backup" / name / "dropper.exe"
                stranger.write_text("bad", encoding="utf-8")
                result = update.backup_restore(name)
            self.assertTrue(result["ok"])
            self.assertEqual(result["restored"], ["token"])
            self.assertFalse((data / "dropper.exe").exists())

    def test_backup_restore_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(update.config, "DATA", Path(tmp) / "data"):
                result = update.backup_restore("b-20260101T000000Z")
            self.assertFalse(result["ok"])

    def test_backup_without_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(update.config, "DATA", Path(tmp) / "missing"):
                result = update.data_backup()
            self.assertTrue(result["ok"])
            self.assertNotIn("backup", result)


if __name__ == "__main__":
    unittest.main()
