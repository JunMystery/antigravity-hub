# -*- coding: utf-8 -*-
"""
Unit tests for Log Manager: truncation, retention, pruning, and tag parsing.
"""

import os
import sys
import time
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, "launcher")

import launcher_log_manager as lm

class TestLogManager(unittest.TestCase):
    """Kiểm tra toàn bộ chức năng quản lý log và lưu trữ."""

    def test_get_log_path(self):
        """Confirm get_log_path returns the SQLite antigravity.db path."""
        p = lm.get_log_path()
        self.assertTrue(p.endswith("antigravity.db"))

    def test_clear_log(self):
        """Confirm clear_log empties SQLite logs table."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "antigravity.db")
            with patch.object(lm, "DB_FILE", db_path):
                lm.insert_log(kind="request", model="gemini-2.5-flash", account_email="a@test.com", details="req 1")
                lm.insert_log(kind="system", action="Startup", details="line 2")
                self.assertEqual(len(lm.fetch_logs()), 2)
                ok = lm.clear_log()
                self.assertTrue(ok)
                self.assertEqual(lm.fetch_logs(), [])

    def test_retention_days_get_and_set(self):
        """Xác nhận đọc/ghi cấu hình retention days."""
        mock_data = {"settings": {}}
        with patch("launcher_log_manager.load_data", return_value=mock_data), \
             patch("launcher_log_manager.save_data") as mock_save:
            lm.set_retention_days(7)
            self.assertEqual(mock_data["settings"]["log_retention_days"], 7)
            mock_save.assert_called_once_with(mock_data)

            self.assertEqual(lm.get_retention_days(), 7)

    def test_prune_logs(self):
        """Xác nhận prune_logs xóa file cũ quá hạn và giữ file mới."""
        with tempfile.TemporaryDirectory() as tmpdir:
            now = time.time()
            old_file = os.path.join(tmpdir, "proxy-old.log")
            new_file = os.path.join(tmpdir, "proxy-new.log")

            with open(old_file, "w") as f: f.write("old log")
            with open(new_file, "w") as f: f.write("new log")

            # Đặt mtime cho old_file là 40 ngày trước
            old_mtime = now - (40 * 86400)
            os.utime(old_file, (old_mtime, old_mtime))
            # new_file giữ nguyên mtime hiện tại
            os.utime(new_file, (now, now))

            with patch.object(lm, "LOGS_DIR", tmpdir):
                pruned = lm.prune_logs(retention_days=30)
                self.assertEqual(pruned, 1)
                self.assertFalse(os.path.exists(old_file))
                self.assertTrue(os.path.exists(new_file))

    def test_parse_log_lines(self):
        """Xác nhận bóc tách chính xác [MAIN] vs [SUBAGENT] từ các dòng log."""
        lines = [
            "[ROUND-ROBIN #1] [MAIN] GET /v1/models -> [ACC: user1@gmail.com] (1/1 req)",
            "[ROUND-ROBIN #2] [SUBAGENT] [STICKY] POST /v1/chat -> [ACC: user2@gmail.com] (1/1 req)",
            "Non-round-robin proxy listening on port 20130"
        ]
        parsed = lm.parse_log_lines(lines)
        self.assertEqual(len(parsed), 3)

        # Item 0: MAIN
        self.assertEqual(parsed[0]["req"], 1)
        self.assertEqual(parsed[0]["tag"], "MAIN")
        self.assertIn("GET /v1/models", parsed[0]["details"])

        # Item 1: SUBAGENT
        self.assertEqual(parsed[1]["req"], 2)
        self.assertEqual(parsed[1]["tag"], "SUBAGENT")
        self.assertIn("[STICKY]", parsed[1]["details"])

        # Item 2: GENERAL
        self.assertIsNone(parsed[2]["req"])
        self.assertEqual(parsed[2]["tag"], "GENERAL")

    def test_read_tail_lines_large_file(self):
        """Xác nhận read_tail_lines đọc đúng N dòng cuối mà không cần nạp toàn bộ tệp."""
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            for i in range(3000):
                tf.write(f"[12:00:00] [NOISE #{i}] sample proxy log payload line {i:04d}\n")
            temp_path = tf.name
        try:
            tail = lm.read_tail_lines(temp_path, max_lines=100)
            self.assertEqual(len(tail), 100)
            self.assertIn("2900", tail[0])
            self.assertIn("2999", tail[-1])
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_logs_view_indexes_full_100_records_with_noise(self):
        """Confirm LogsView queries and formats 100 latest records using OS regional timestamp format."""
        from PyQt6.QtWidgets import QApplication
        import launcher_view_logs
        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "antigravity.db")
            base_ms = 1797300000000
            with patch.object(lm, "DB_FILE", db_path):
                for i in range(1, 121):
                    lm.insert_log(
                        kind="request",
                        tag="MAIN",
                        req_num=i,
                        action="gemini-2.5-flash",
                        model="gemini-2.5-flash",
                        account_email=f"u{i}@test.com",
                        tokens_sent=100 + i,
                        tokens_recv=20 + i,
                        tokens_cached=i,
                        created_at=base_ms + (i * 1000),
                    )
                view = launcher_view_logs.LogsView()
                self.assertFalse(hasattr(view, "btn_open_file"))
                self.assertEqual(view.table.rowCount(), 100)
                expected_first_ts = lm.format_log_timestamp(base_ms + 21000)
                self.assertEqual(view.table.item(0, 0).text(), expected_first_ts)
                self.assertEqual(view.table.item(0, 2).text(), "u21@test.com")
                self.assertEqual(view.table.item(99, 2).text(), "u120@test.com")
                self.assertIn("220 / 140 (+120)", view.table.item(99, 3).text())

    def test_strip_qt_tz_tokens_and_locale_formats(self):
        """Confirm Qt timezone tokens are stripped while preserving quoted literals and multi-locale formats."""
        from PyQt6.QtCore import QDateTime, QLocale

        self.assertEqual(lm._strip_qt_tz_tokens("HH:mm:ss tttt"), "HH:mm:ss")
        self.assertEqual(lm._strip_qt_tz_tokens("h:mm:ss 'o''clock' tttt"), "h:mm:ss 'o''clock'")
        self.assertEqual(lm._strip_qt_tz_tokens("HH:mm 'at' ss t"), "HH:mm 'at' ss")

        fixed_ms = 1797300000000
        qdt = QDateTime.fromMSecsSinceEpoch(fixed_ms)

        for loc_name in ("en_001", "en_US", "de_DE"):
            loc = QLocale(loc_name)
            ts = lm.format_log_timestamp(fixed_ms, locale=loc)
            sys_t = lm.format_system_time(fixed_ms / 1000.0, locale=loc)
            expected_date = lm._normalize_ws(loc.toString(qdt.date(), QLocale.FormatType.ShortFormat))
            self.assertTrue(ts.startswith(expected_date + " "), f"{loc_name}: {ts}")
            self.assertEqual(ts, f"{expected_date} {sys_t}")
            self.assertNotIn("Indochina", ts)
            self.assertNotIn("\u202f", ts)

        us_ts = lm.format_log_timestamp(fixed_ms, locale=QLocale("en_US"))
        self.assertRegex(us_ts, r"\b(?:AM|PM)\b")
        de_ts = lm.format_log_timestamp(fixed_ms, locale=QLocale("de_DE"))
        self.assertIn(".", de_ts.split(" ")[0])

    def test_fetch_logs_search_matches_os_locale_date(self):
        """Confirm fetch_logs search matches both OS-formatted timestamps and ISO dates."""
        from datetime import datetime
        from PyQt6.QtCore import QDateTime, QLocale

        fixed_ms = 1797300000000
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "antigravity.db")
            de_loc = QLocale("de_DE")
            de_date = lm._normalize_ws(de_loc.toString(QDateTime.fromMSecsSinceEpoch(fixed_ms).date(), QLocale.FormatType.ShortFormat))
            iso_date = datetime.fromtimestamp(fixed_ms / 1000.0).strftime("%Y-%m-%d")

            with patch.object(lm, "DB_FILE", db_path), \
                 patch.object(lm, "get_system_locale", return_value=de_loc):
                lm.insert_log(kind="request", model="gemini-2.5-flash", account_email="u@test.com", created_at=fixed_ms)
                by_locale = lm.fetch_logs(search=de_date)
                by_iso = lm.fetch_logs(search=iso_date)
                no_match = lm.fetch_logs(search="99.99.9999")
                self.assertEqual(len(by_locale), 1)
                self.assertEqual(len(by_iso), 1)
                self.assertEqual(no_match, [])

    def test_quota_runner_uses_format_system_time(self):
        """Confirm quota refresh status labels use format_system_time instead of hardcoded HH:MM:SS."""
        from PyQt6.QtWidgets import QApplication, QLabel
        import launcher_quota_runner

        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])

        class _DummyWin:
            def __init__(self):
                self.data = {"profiles": [{"id": "p1", "email": "u@test.com", "name": "u@test.com"}]}
                self.is_refreshing_quota = True
                self.refreshing_profile_ids = {"p1"}
                self.lbl_info = QLabel()
            def _update_row_quota(self, *args, **kwargs):
                pass

        win = _DummyWin()
        with patch.object(launcher_quota_runner, "save_data"), \
             patch.object(launcher_quota_runner, "stop_spinner_animation"), \
             patch.object(launcher_quota_runner, "start_refresh_cooldown"), \
             patch.object(launcher_quota_runner, "format_system_time", return_value="10:24:08 AM") as mock_fmt:
            launcher_quota_runner.handle_all_done(win, [("p1", 90, "90%", True, "", 95, "95%", True, "")], 123456)
            self.assertIn("10:24:08 AM", win.lbl_info.text())
            launcher_quota_runner.handle_single_done(win, "p1", 90, "90%", True, "", 95, "95%", True, "")
            self.assertIn("10:24:08 AM", win.lbl_info.text())
            self.assertEqual(mock_fmt.call_count, 2)

    def test_compact_status_bar_skips_redundant_style_reapply(self):
        """Xác nhận CompactStatusBar bỏ qua cập nhật lặp lại khi trạng thái không đổi."""
        from PyQt6.QtWidgets import QApplication
        from launcher_widget import CompactStatusBar
        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])

        bar = CompactStatusBar()
        with patch.object(bar.lbl_status, "setStyleSheet", wraps=bar.lbl_status.setStyleSheet) as spy:
            bar.set_state("● STANDBY", "#89b4fa", "20130", "u1@test.com", "1/5")
            bar.set_state("● STANDBY", "#89b4fa", "20130", "u1@test.com", "1/5")
            self.assertEqual(spy.call_count, 1)

    def test_monitor_tick_skips_when_hidden(self):
        """Xác nhận _on_monitor_tick bỏ qua poll Dashboard khi cửa sổ đang ẩn."""
        import launcher_window
        calls = []

        class _Dummy:
            stack = type("S", (), {"currentWidget": lambda self: "dash"})()
            view_dashboard = "dash"
            def isHidden(self): return True
            def isMinimized(self): return False
            def update_live_monitor(self): calls.append(1)

        launcher_window.LauncherWindow._on_monitor_tick(_Dummy())
        self.assertEqual(calls, [])

    def test_full_log_dialog_debounced_search_and_localization(self):
        """Verify FullLogDialog uses localized empty state, Close label, and 150ms search debounce."""
        from PyQt6.QtWidgets import QApplication
        import launcher_full_log_dialog
        from launcher_i18n import set_language, get_current_language

        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])
        prev_lang = get_current_language()
        try:
            set_language("en")
            with patch.object(launcher_full_log_dialog, "fetch_logs", return_value=[]), \
                 patch.object(launcher_full_log_dialog, "count_logs", return_value=(0, 0)):
                dlg = launcher_full_log_dialog.FullLogDialog()
                self.assertEqual(dlg.btn_close.text(), "Close")
                self.assertIn("No activity logs yet", dlg.log_viewer.toPlainText())
                self.assertEqual(dlg.lbl_status.text(), "0 entries (0 KB)")
                self.assertTrue(dlg._search_timer.isSingleShot())
                self.assertEqual(dlg._search_timer.interval(), 150)
                dlg.close()
        finally:
            set_language(prev_lang)


if __name__ == "__main__":
    unittest.main()
