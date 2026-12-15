# -*- coding: utf-8 -*-
"""
Unit tests for launcher_backup module (create_backup, restore_backup).
"""

import os
import sys
import json
import shutil
import tempfile
import zipfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "launcher"))

import launcher_storage
import launcher_backup
from launcher_backup import create_backup, restore_backup


class TestLauncherBackup(unittest.TestCase):
    """Test SQLite-backed zip backup creation and cross-OS restore."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.config_dir = os.path.join(self.test_dir, "config")
        self.profiles_base = os.path.join(self.test_dir, "profiles_base")
        os.makedirs(self.config_dir, exist_ok=True)
        os.makedirs(self.profiles_base, exist_ok=True)

        self.db_file = os.path.join(self.config_dir, "antigravity.db")
        self.accounts_file = os.path.join(self.config_dir, "accounts.json")
        self.profiles_file = os.path.join(self.config_dir, "profiles.json")

        self.sample_accounts = [
            {"id": "user1@example.com", "email": "user1@example.com", "accessToken": "token1", "refreshToken": "r1"},
            {"id": "user2@example.com", "email": "user2@example.com", "accessToken": "token2", "refreshToken": "r2"},
        ]
        self.sample_data = {
            "settings": {"language": "en", "requests_per_account": 2},
            "profiles": [
                {"id": "user1@example.com", "email": "user1@example.com", "order": 1, "data_dir": os.path.join(self.test_dir, "p1")},
                {"id": "user2@example.com", "email": "user2@example.com", "order": 2, "data_dir": os.path.join(self.test_dir, "p2")},
            ],
        }

        self._patches = [
            patch.object(launcher_storage, "CONFIG_DIR", self.config_dir),
            patch.object(launcher_storage, "DB_FILE", self.db_file),
            patch.object(launcher_storage, "ACCOUNTS_FILE", self.accounts_file),
            patch.object(launcher_storage, "PROFILES_FILE", self.profiles_file),
            patch.object(launcher_storage, "PROFILES_BASE_DIR", self.profiles_base),
            patch.object(launcher_backup, "CONFIG_DIR", self.config_dir),
            patch.object(launcher_backup, "ACCOUNTS_FILE", self.accounts_file),
            patch.object(launcher_backup, "PROFILES_FILE", self.profiles_file),
            patch.object(launcher_backup, "PROFILES_BASE_DIR", self.profiles_base),
        ]
        for p in self._patches:
            p.start()

        launcher_storage.save_accounts(self.sample_accounts)
        launcher_storage.save_data(self.sample_data)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_create_backup_success(self):
        zip_out = os.path.join(self.test_dir, "out_backup.zip")
        ok, path = create_backup(zip_out)

        self.assertTrue(ok)
        self.assertEqual(path, zip_out)
        self.assertTrue(os.path.exists(zip_out))
        self.assertTrue(zipfile.is_zipfile(zip_out))

        with zipfile.ZipFile(zip_out, "r") as zf:
            names = zf.namelist()
            self.assertIn("accounts.json", names)
            self.assertIn("profiles.json", names)
            self.assertIn("backup_manifest.json", names)
            manifest = json.loads(zf.read("backup_manifest.json").decode("utf-8"))
            self.assertEqual(manifest.get("app"), "antigravity-launcher")
            self.assertEqual(manifest.get("source"), "sqlite")

    def test_restore_backup_replace_and_merge(self):
        zip_out = os.path.join(self.test_dir, "test_bak.zip")
        ok, _ = create_backup(zip_out)
        self.assertTrue(ok)

        launcher_storage.save_accounts([{"id": "mod", "email": "modified@example.com"}])
        ok_rep, _ = restore_backup(zip_out, mode="replace")
        self.assertTrue(ok_rep)
        res_accs = launcher_storage.load_accounts()
        self.assertEqual(len(res_accs), 2)
        self.assertEqual(res_accs[0]["email"], "user1@example.com")

        launcher_storage.save_accounts([{"id": "newuser@example.com", "email": "newuser@example.com"}])
        launcher_storage.save_data({
            "settings": {},
            "profiles": [{"id": "newuser@example.com", "email": "newuser@example.com", "order": 1}],
        })
        ok_mrg, _ = restore_backup(zip_out, mode="merge")
        self.assertTrue(ok_mrg)
        self.assertEqual(len(launcher_storage.load_accounts()), 3)
        self.assertEqual(len(launcher_storage.load_data()["profiles"]), 3)

    def test_restore_invalid_zip(self):
        ok, _ = restore_backup("/path/does/not/exist.zip")
        self.assertFalse(ok)

        empty_zip = os.path.join(self.test_dir, "empty.zip")
        with zipfile.ZipFile(empty_zip, "w") as zf:
            zf.writestr("dummy.txt", "hello")
        ok2, _ = restore_backup(empty_zip)
        self.assertFalse(ok2)

    def test_restore_rejects_legacy_encrypted_tokens(self):
        legacy_zip = os.path.join(self.test_dir, "legacy_enc.zip")
        with zipfile.ZipFile(legacy_zip, "w") as zf:
            zf.writestr("accounts.json", json.dumps({
                "accounts": [{
                    "email": "old@example.com",
                    "accessToken": "enc:v2:iv:ct:tag",
                    "refreshToken": "enc:v2:iv:ct:tag"
                }]
            }))
        ok, msg = restore_backup(legacy_zip, mode="replace")
        self.assertFalse(ok)
        self.assertIn("enc:v1/enc:v2", msg)

    def test_restore_remaps_cross_os_paths_and_binaries(self):
        cross_zip = os.path.join(self.test_dir, "cross_os.zip")
        foreign_path = "/home/otheruser/.config/Antigravity-Profiles/user1_example_com" if os.name == "nt" else r"C:\Users\Other\AppData\Roaming\Antigravity-Profiles\user1_example_com"
        with zipfile.ZipFile(cross_zip, "w") as zf:
            zf.writestr("accounts.json", json.dumps({
                "accounts": [{
                    "email": "user1@example.com",
                    "accessToken": "ya29.plain_token",
                    "refreshToken": "1//plain_refresh"
                }]
            }))
            zf.writestr("profiles.json", json.dumps({
                "settings": {
                    "app_binary": "/nonexistent/other/os/antigravity",
                    "ide_binary": "/nonexistent/other/os/antigravity-ide"
                },
                "profiles": [{
                    "id": "user1_example_com",
                    "email": "user1@example.com",
                    "order": 1,
                    "data_dir": foreign_path
                }]
            }))

        ok, _ = restore_backup(cross_zip, mode="replace")
        self.assertTrue(ok)
        restored = launcher_storage.load_data()
        remapped = restored["profiles"][0]["data_dir"]
        self.assertEqual(os.path.normpath(remapped), os.path.normpath(os.path.join(self.profiles_base, "user1_example_com")))
        self.assertTrue(os.path.isdir(remapped))
        self.assertNotEqual(restored["settings"]["app_binary"], "/nonexistent/other/os/antigravity")

        accs = launcher_storage.load_accounts()
        self.assertEqual(accs[0]["accessToken"], "ya29.plain_token")
        self.assertEqual(accs[0]["refreshToken"], "1//plain_refresh")

    def test_restore_remaps_same_os_arbitrary_path_outside_profiles_base(self):
        evil_zip = os.path.join(self.test_dir, "traversal.zip")
        outside_path = os.path.join(self.test_dir, "escaped_outside_profiles")
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("accounts.json", json.dumps({
                "accounts": [{"email": "user3@example.com", "accessToken": "tok3", "refreshToken": "ref3"}]
            }))
            zf.writestr("profiles.json", json.dumps({
                "settings": {},
                "profiles": [{
                    "id": "user3_example_com",
                    "email": "user3@example.com",
                    "order": 1,
                    "data_dir": outside_path,
                }]
            }))

        ok, _ = restore_backup(evil_zip, mode="replace")
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(outside_path))
        restored_dir = launcher_storage.load_data()["profiles"][0]["data_dir"]
        self.assertEqual(
            os.path.normpath(restored_dir),
            os.path.normpath(os.path.join(self.profiles_base, "user3_example_com")),
        )


if __name__ == "__main__":
    unittest.main()
