# -*- coding: utf-8 -*-
"""
Unit tests for unified SQLite storage (antigravity.db), JSON migration,
cross-runtime Node/Python interoperability, dated log formatting, and memory pragmas.
"""

from datetime import datetime, timezone, timedelta
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "launcher"))

import launcher_db
import launcher_storage
import launcher_log_manager
import launcher_token_storage


class TestSqliteStorage(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.cfg_dir = os.path.join(self.tmp_dir, "config")
        os.makedirs(self.cfg_dir, exist_ok=True)
        self.db_path = os.path.join(self.cfg_dir, "antigravity.db")
        self.acc_file = os.path.join(self.cfg_dir, "accounts.json")
        self.prof_file = os.path.join(self.cfg_dir, "profiles.json")

    def tearDown(self):
        launcher_token_storage._AGG_CACHE.clear()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_pragmas_and_schema_created(self):
        with launcher_db.connect_db(db_path=self.db_path, config_dir=self.cfg_dir) as conn:
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            cs = conn.execute("PRAGMA cache_size").fetchone()[0]
            mm = conn.execute("PRAGMA mmap_size").fetchone()[0]
            av = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
            self.assertEqual(str(jm).lower(), "wal")
            self.assertEqual(int(cs), -2000)
            self.assertEqual(int(mm), 0)
            self.assertEqual(int(av), 2)

            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for expected in (
                "meta",
                "settings",
                "accounts",
                "profiles",
                "token_metrics_lifetime",
                "token_metrics_hourly",
                "rotator_state",
                "logs",
            ):
                self.assertIn(expected, tables)

    def test_one_time_json_migration_and_legacy_cleanup(self):
        tm_file = os.path.join(self.cfg_dir, "token_metrics.json")
        rs_file = os.path.join(self.cfg_dir, "rotator_state.json")
        proxy_log = os.path.join(self.cfg_dir, "proxy.log")

        with open(self.acc_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "accounts": [
                        {
                            "id": "acc1",
                            "email": "mig@test.com",
                            "name": "Mig User",
                            "accessToken": "tok-a",
                            "refreshToken": "tok-r",
                            "expiresAt": "2027-01-01T00:00:00Z",
                            "projectId": "p-123",
                        }
                    ]
                },
                f,
            )
        with open(self.prof_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "settings": {"language": "en", "requests_per_account": 3, "model_rules": [{"id": "r1", "pattern": "gemini"}]},
                    "profiles": [{"id": "acc1", "email": "mig@test.com", "order": 1, "enabled": True}],
                },
                f,
            )
        cur_hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")
        with open(tm_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "lifetime": {"sent": 500, "received": 250, "cached": 100, "total": 750, "requests": 2},
                    "hourly": {cur_hour: {"s": 500, "r": 250, "c": 100, "t": 750, "n": 2}},
                },
                f,
            )
        with open(rs_file, "w", encoding="utf-8") as f:
            json.dump({"rotation_paused": True, "pinned_account_email": "mig@test.com"}, f)
        with open(proxy_log, "w", encoding="utf-8") as f:
            f.write("[12:00:00] legacy txt line\n")

        with patch.object(launcher_storage, "CONFIG_DIR", self.cfg_dir), \
             patch.object(launcher_storage, "DB_FILE", self.db_path), \
             patch.object(launcher_storage, "ACCOUNTS_FILE", self.acc_file), \
             patch.object(launcher_storage, "PROFILES_FILE", self.prof_file):
            data = launcher_storage.load_data()
            accs = launcher_storage.load_accounts()
            agg = launcher_token_storage.get_aggregated_tokens("all")
            rot = launcher_db.load_rotator_state(db_path=self.db_path, config_dir=self.cfg_dir)

        self.assertEqual(data["settings"]["language"], "en")
        self.assertEqual(data["settings"]["requests_per_account"], 3)
        self.assertEqual(data["profiles"][0]["email"], "mig@test.com")
        self.assertEqual(accs[0]["refreshToken"], "tok-r")
        self.assertEqual(agg["sent"], 500)
        self.assertEqual(agg["cached"], 100)
        self.assertTrue(rot["rotation_paused"])
        self.assertEqual(rot["pinned_account_email"], "mig@test.com")

        self.assertFalse(os.path.exists(self.acc_file))
        self.assertFalse(os.path.exists(self.prof_file))
        self.assertFalse(os.path.exists(tm_file))
        self.assertFalse(os.path.exists(rs_file))
        self.assertFalse(os.path.exists(proxy_log))
        backup_dir = os.path.join(self.cfg_dir, "legacy_json_backup")
        self.assertTrue(os.path.exists(os.path.join(backup_dir, "accounts.json")))
        self.assertTrue(os.path.exists(os.path.join(backup_dir, "profiles.json")))

    def test_node_to_python_sqlite_interop_and_dated_ui(self):
        from PyQt6.QtWidgets import QApplication
        import launcher_view_logs
        from launcher_activity_widget import ActivityLogsPanel

        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])

        fixed_ms = 1797300000000
        script = f"""
        const {{ getDb, closeDb }} = require("./proxy/db");
        const {{ loadRotatorDiskState }} = require("./proxy/rotator_state_loader");
        const {{ recordTokens }} = require("./proxy/token_tracker");
        const db = getDb({json.dumps(self.db_path)}, {json.dumps(self.cfg_dir)});
        db.upsertAuthorizedAccount(
          {{ id: "n1", email: "node@test.com", name: "node@test.com", accessToken: "at1", refreshToken: "rt1", expiresAt: "2027-01-01T00:00:00Z", projectId: "p1" }},
          {{ id: "node_test_com", email: "node@test.com", name: "node@test.com", data_dir: "/tmp/p", created_at: "2026-12-15 07:00" }}
        );
        const logId = db.insertLog({{
          kind: "request",
          tag: "MAIN",
          reqNum: 7,
          action: "gemini-2.5-pro",
          model: "gemini-2.5-pro",
          accountEmail: "node@test.com",
          details: "POST /v1",
          createdAt: {fixed_ms}
        }});
        db.updateLogTokens(logId, {{ sent: 1200, received: 340, cached: 500 }});
        recordTokens({{ sent: 1200, received: 340, cached: 500, total: 1540 }}, {{ DB_FILE: {json.dumps(self.db_path)}, CONFIG_DIR: {json.dumps(self.cfg_dir)} }});
        db.saveRotatorState({{ rotation_paused: true, pinned_account_email: "node@test.com", total_requests: 7 }});
        const loaded = loadRotatorDiskState({{ DB_FILE: {json.dumps(self.db_path)}, CONFIG_DIR: {json.dumps(self.cfg_dir)} }});
        console.log(JSON.stringify({{ count: loaded.activeAccounts.length, logId }}));
        closeDb();
        """
        res = subprocess.run(["node", "-e", script], cwd=ROOT_DIR, capture_output=True, text=True, check=True)
        out = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(out["count"], 1)

        with patch.object(launcher_storage, "CONFIG_DIR", self.cfg_dir), \
             patch.object(launcher_storage, "DB_FILE", self.db_path), \
             patch.object(launcher_log_manager, "DB_FILE", self.db_path):
            expected_ts = launcher_log_manager.format_log_timestamp(fixed_ms)

            logs_view = launcher_view_logs.LogsView()
            self.assertFalse(hasattr(logs_view, "btn_open_file"))
            self.assertEqual(logs_view.table.rowCount(), 1)
            self.assertEqual(logs_view.table.item(0, 0).text(), expected_ts)
            self.assertEqual(logs_view.table.item(0, 1).text(), "gemini-2.5-pro")
            self.assertEqual(logs_view.table.item(0, 2).text(), "node@test.com")
            self.assertEqual(logs_view.table.item(0, 3).text(), "1,200 / 340 (+500)")

            panel = ActivityLogsPanel()
            panel._read_recent_logs()
            self.assertEqual(panel.table.rowCount(), 1)
            self.assertEqual(panel.table.item(0, 0).text(), "gemini-2.5-pro")
            self.assertEqual(panel.table.item(0, 1).text(), "1,200 / 340")
            self.assertEqual(panel.table.item(0, 2).text(), expected_ts)

            agg_all = launcher_token_storage.get_aggregated_tokens("all")
            self.assertEqual(agg_all["sent"], 1200)
            self.assertEqual(agg_all["received"], 340)
            self.assertEqual(agg_all["cached"], 500)

            launcher_log_manager.clear_log()
            self.assertEqual(launcher_log_manager.fetch_logs(), [])
            agg_after_clear = launcher_token_storage.get_aggregated_tokens("all")
            self.assertEqual(agg_after_clear["sent"], 1200)

    def test_prune_logs_enforces_retention_and_max_rows(self):
        with patch.object(launcher_storage, "CONFIG_DIR", self.cfg_dir), \
             patch.object(launcher_storage, "DB_FILE", self.db_path), \
             patch.object(launcher_log_manager, "DB_FILE", self.db_path):
            now_ms = int(time.time() * 1000)
            old_ms = now_ms - (40 * 86400 * 1000)
            launcher_log_manager.insert_log(kind="system", action="Old", details="old", created_at=old_ms)
            for i in range(15):
                launcher_log_manager.insert_log(kind="request", model=f"m{i}", account_email="u@test.com", created_at=now_ms + i)

            pruned = launcher_log_manager.prune_logs(retention_days=30, max_rows=10)
            self.assertEqual(pruned, 6)
            remaining = launcher_log_manager.fetch_logs(limit=100)
            self.assertEqual(len(remaining), 10)
            self.assertEqual(remaining[0]["model"], "m5")
            self.assertEqual(remaining[-1]["model"], "m14")

    def test_24h_cutoff_precision_partial_settings_and_proxy_devnull(self):
        import launcher_proxy

        with patch.object(launcher_storage, "CONFIG_DIR", self.cfg_dir), \
             patch.object(launcher_storage, "DB_FILE", self.db_path), \
             patch.object(launcher_log_manager, "DB_FILE", self.db_path):
            now_utc = datetime.now(timezone.utc)
            bucket_in = (now_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:00:00Z")
            # Bucket 25 hours ago falls strictly outside trailing 24h window
            bucket_old = (now_utc - timedelta(hours=25)).strftime("%Y-%m-%dT%H:00:00Z")
            with launcher_db.connect_db(db_path=self.db_path, config_dir=self.cfg_dir) as conn:
                conn.execute(
                    "INSERT INTO token_metrics_hourly (bucket_hour, sent, received, cached, total, requests) VALUES (?, 300, 60, 100, 360, 1)",
                    (bucket_in,),
                )
                conn.execute(
                    "INSERT INTO token_metrics_hourly (bucket_hour, sent, received, cached, total, requests) VALUES (?, 900, 180, 400, 1080, 1)",
                    (bucket_old,),
                )
            agg_24h = launcher_token_storage.get_aggregated_tokens("24h")
            self.assertEqual(agg_24h["sent"], 300)

            launcher_storage.save_data({
                "settings": {"language": "en", "requests_per_account": 4, "model_rules": [{"id": "r1", "pattern": "claude"}]},
                "profiles": [{"id": "p1", "email": "a@test.com", "order": 1, "enabled": True}],
            })
            launcher_storage.save_data({"settings": {"window_maximized": True}, "profiles": []})
            loaded = launcher_storage.load_data()
            self.assertEqual(loaded["settings"]["language"], "en")
            self.assertEqual(loaded["settings"]["requests_per_account"], 4)
            self.assertEqual(loaded["settings"]["window_maximized"], True)
            self.assertEqual(loaded["settings"]["model_rules"][0]["pattern"], "claude")

            fake_proc = type("Proc", (), {"pid": 99999})()
            with patch.object(launcher_proxy, "CONFIG_DIR", self.cfg_dir), \
                 patch.object(launcher_proxy, "PID_FILE", os.path.join(self.cfg_dir, "proxy.pid")), \
                 patch.object(launcher_proxy, "PROXY_SCRIPT", __file__), \
                 patch.object(launcher_proxy, "is_proxy_running", side_effect=[False, True]), \
                 patch.object(launcher_proxy.subprocess, "Popen", return_value=fake_proc) as mock_popen:
                launcher_proxy.ensure_proxy_running()
                mock_popen.assert_called_once()
                _, kwargs = mock_popen.call_args
                self.assertEqual(kwargs.get("stdout"), launcher_proxy.subprocess.DEVNULL)
                self.assertEqual(kwargs.get("stderr"), launcher_proxy.subprocess.DEVNULL)
            self.assertFalse(os.path.exists(os.path.join(self.cfg_dir, "proxy.log")))

    def test_concurrent_node_python_sqlite_and_oauth_config_rev(self):
        with launcher_db.connect_db(db_path=self.db_path, config_dir=self.cfg_dir):
            pass
        rev_before = launcher_db.get_meta("config_rev", "0", db_path=self.db_path, config_dir=self.cfg_dir)

        script = f"""
        const {{ getDb, closeDb }} = require("./proxy/db");
        const db = getDb({json.dumps(self.db_path)}, {json.dumps(self.cfg_dir)});
        for (let i = 0; i < 15; i++) {{
          db.insertLog({{ kind: "request", tag: "MAIN", model: "m-" + i, accountEmail: "node@test.com" }});
        }}
        db.upsertAuthorizedAccount(
          {{ email: "oauth_new@test.com", name: "New", accessToken: "at", refreshToken: "rt", expiresAt: "2027-01-01T00:00:00Z" }},
          {{ id: "oauth_new_test_com", email: "oauth_new@test.com", name: "oauth_new@test.com", data_dir: "/tmp/p", created_at: "2026-12-15 07:30" }}
        );
        closeDb();
        """
        proc = subprocess.Popen(["node", "-e", script], cwd=ROOT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for i in range(15):
            launcher_db.insert_log_entry(kind="system", action=f"py-{i}", db_path=self.db_path, config_dir=self.cfg_dir)
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, f"Node stderr: {err}")

        rev_after = launcher_db.get_meta("config_rev", "0", db_path=self.db_path, config_dir=self.cfg_dir)
        self.assertNotEqual(rev_before, rev_after)
        rows = launcher_db.query_logs(limit=100, db_path=self.db_path, config_dir=self.cfg_dir)
        self.assertEqual(len(rows), 30)


if __name__ == "__main__":
    unittest.main()
