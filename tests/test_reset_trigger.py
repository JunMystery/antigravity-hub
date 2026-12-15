# -*- coding: utf-8 -*-
"""
Unit tests for batch Reset Countdown Trigger button, minimal request logic, smart skipping, and cooldown.
"""

import json
import os
import io
import sys
import time
import tempfile
import unittest
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "launcher"))

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox, QWidget

import launcher_quota_fetcher as quota_fetcher
import launcher_quota_runner as quota_runner
import launcher_model_discovery
import launcher_storage
from launcher_i18n import tr
from launcher_view_accounts import AccountsView

app = QApplication.instance() or QApplication(["-platform", "offscreen"])


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _StubWin(QWidget):
    def __init__(self, profiles):
        super().__init__()
        self.data = {
            "settings": {"requests_per_account": 1, "language": "en", "theme": "dark"},
            "profiles": profiles,
        }
        self.auto_refresh_enabled = True
        self.cooldown_remaining = 0
        self.trigger_cooldown_remaining = 0
        self.is_refreshing_quota = False
        self.is_triggering_reset = False
        self.refreshing_profile_ids = set()
        self.updated_rows = []
        self.lbl_info = QLabel()

    def on_add_account(self):
        pass

    def on_delete_account(self):
        pass

    def on_toggle_auto_quota(self):
        pass

    def on_refresh_all_quota(self):
        pass

    def on_trigger_reset_countdown(self):
        quota_runner.trigger_all_reset_countdown(self)

    def on_spin_changed(self, _val):
        pass

    def on_account_toggled(self, _pid, _enabled):
        pass

    def _update_row_quota(self, pid, q5_val, q5_text, q5_valid, qw_val, qw_text, qw_valid, q5_reset="", qw_reset=""):
        self.updated_rows.append((pid, q5_val, q5_text, q5_valid, q5_reset))


class TestResetTriggerFetcher(unittest.TestCase):
    def _make_summary(self, frac_5h: float, reset_5h: str | None, frac_weekly: float = 1.0):
        bucket_5h = {"window": "5h", "bucketId": "g_5h", "remainingFraction": frac_5h}
        if reset_5h:
            bucket_5h["resetTime"] = reset_5h
        return {
            "groups": [{
                "displayName": "Gemini",
                "buckets": [
                    bucket_5h,
                    {"window": "weekly", "bucketId": "g_weekly", "remainingFraction": frac_weekly},
                ],
            }]
        }

    def test_skips_when_countdown_already_active(self):
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=3, minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        calls = []

        def fake_urlopen(req, context=None, timeout=7):
            calls.append(req.full_url)
            if "loadCodeAssist" in req.full_url:
                return _FakeHttpResponse({"cloudaicompanionProject": "proj-1"})
            if "retrieveUserQuotaSummary" in req.full_url:
                return _FakeHttpResponse(self._make_summary(0.95, future_iso))
            raise AssertionError(f"Unexpected request: {req.full_url}")

        acc = {"email": "active@example.com", "accessToken": "tok-1", "projectId": "proj-1"}
        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open:
            res = quota_fetcher.trigger_account_reset_countdown(acc)

        mock_open.assert_called()
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "active_countdown")
        self.assertTrue(any("retrieveUserQuotaSummary" in u for u in calls))
        self.assertFalse(any("generateContent" in u for u in calls))

    def test_skips_when_quota_exhausted(self):
        calls = []

        def fake_urlopen(req, context=None, timeout=7):
            calls.append(req.full_url)
            if "loadCodeAssist" in req.full_url:
                return _FakeHttpResponse({"cloudaicompanionProject": "proj-2"})
            if "retrieveUserQuotaSummary" in req.full_url:
                return _FakeHttpResponse(self._make_summary(0.0, None))
            raise AssertionError(f"Unexpected request: {req.full_url}")

        acc = {"email": "empty@example.com", "accessToken": "tok-2", "projectId": "proj-2"}
        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open:
            res = quota_fetcher.trigger_account_reset_countdown(acc)

        mock_open.assert_called()
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "exhausted")
        self.assertFalse(any("generateContent" in u for u in calls))

    def test_triggers_minimal_request_and_refreshes_countdown(self):
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=4, minutes=59, seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        summary_calls = 0
        captured_payloads = []

        def fake_urlopen(req, context=None, timeout=7):
            nonlocal summary_calls
            if "loadCodeAssist" in req.full_url:
                return _FakeHttpResponse({"cloudaicompanionProject": "proj-3"})
            if "retrieveUserQuotaSummary" in req.full_url:
                summary_calls += 1
                if summary_calls == 1:
                    return _FakeHttpResponse(self._make_summary(1.0, None))
                return _FakeHttpResponse(self._make_summary(0.99, future_iso))
            if "fetchAvailableModels" in req.full_url:
                return _FakeHttpResponse({"models": {"gemini-2.5-pro": {}, "gemini-2.5-flash": {}}})
            if "generateContent" in req.full_url:
                captured_payloads.append(json.loads(req.data.decode("utf-8")))
                return _FakeHttpResponse({"response": {"candidates": []}})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        acc = {"email": "idle@example.com", "accessToken": "tok-3", "projectId": "proj-3"}
        with (
            patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open,
            patch.object(quota_fetcher.time, "sleep") as mock_sleep,
        ):
            res = quota_fetcher.trigger_account_reset_countdown(acc)

        mock_open.assert_called()
        mock_sleep.assert_called_once()
        self.assertEqual(res["status"], "triggered")
        self.assertEqual(res["model"], "gemini-2.5-flash")
        self.assertEqual(len(captured_payloads), 1)
        sent = captured_payloads[0]
        self.assertEqual(sent["project"], "proj-3")
        self.assertEqual(sent["model"], "gemini-2.5-flash")
        self.assertEqual(sent["request"]["generationConfig"]["maxOutputTokens"], 1)
        self.assertEqual(res["quota"][3], "Reset in 04:59")

    def test_skips_when_weekly_exhausted_even_if_5h_nonzero(self):
        calls = []

        def fake_urlopen(req, context=None, timeout=7):
            calls.append(req.full_url)
            if "loadCodeAssist" in req.full_url:
                return _FakeHttpResponse({"cloudaicompanionProject": "proj-w"})
            if "retrieveUserQuotaSummary" in req.full_url:
                return _FakeHttpResponse(self._make_summary(1.0, None, frac_weekly=0.0))
            raise AssertionError(f"Unexpected request: {req.full_url}")

        acc = {"email": "weekly0@example.com", "accessToken": "tok-w", "projectId": "proj-w"}
        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open:
            res = quota_fetcher.trigger_account_reset_countdown(acc)

        mock_open.assert_called()
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "exhausted")
        self.assertFalse(any("generateContent" in u for u in calls))

    def test_smart_skip_window_thresholds_and_force(self):
        # 1. 5h account already active (< 4h55m): skipped unless force=True
        iso_5h_active = (datetime.now(timezone.utc) + timedelta(hours=4, minutes=50)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 2. 5h untouched full window (5h00m >= 4h55m): triggered even when force=False
        iso_5h_full = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=0, seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 3. Weekly-only active (< 6d23h): skipped unless force=True
        iso_w_active = (datetime.now(timezone.utc) + timedelta(days=6, hours=21)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 4. Weekly-only untouched full window (7d0h >= 6d23h): triggered even when force=False
        iso_w_full = (datetime.now(timezone.utc) + timedelta(days=7, seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def run_case(summary_payload, model_id="gemini-4-neon-low", force=False):
            calls = []

            def fake_urlopen(req, context=None, timeout=7):
                calls.append(req.full_url)
                if "loadCodeAssist" in req.full_url:
                    return _FakeHttpResponse({"cloudaicompanionProject": "proj-t"})
                if "retrieveUserQuotaSummary" in req.full_url:
                    return _FakeHttpResponse(summary_payload)
                if "generateContent" in req.full_url:
                    return _FakeHttpResponse({"response": {"candidates": []}})
                raise AssertionError(f"Unexpected URL: {req.full_url}")

            acc = {"email": "t@example.com", "accessToken": "tok-t", "projectId": "proj-t"}
            with (
                patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open,
                patch.object(quota_fetcher.time, "sleep"),
            ):
                res = quota_fetcher.trigger_account_reset_countdown(acc, model_id=model_id, force=force)
            mock_open.assert_called()
            return res, calls

        weekly_only_active = {"groups": [{"displayName": "Gemini", "buckets": [
            {"window": "weekly", "bucketId": "g_weekly", "remainingFraction": 1.0, "resetTime": iso_w_active}
        ]}]}
        weekly_only_full = {"groups": [{"displayName": "Gemini", "buckets": [
            {"window": "weekly", "bucketId": "g_weekly", "remainingFraction": 1.0, "resetTime": iso_w_full}
        ]}]}

        res, _ = run_case(self._make_summary(0.95, iso_5h_active), force=False)
        self.assertEqual(res["status"], "skipped")
        res, _ = run_case(self._make_summary(0.95, iso_5h_active), force=True)
        self.assertEqual(res["status"], "triggered")

        res, _ = run_case(self._make_summary(1.0, iso_5h_full), force=False)
        self.assertEqual(res["status"], "triggered")

        res, _ = run_case(weekly_only_active, force=False)
        self.assertEqual(res["status"], "skipped")
        res, _ = run_case(weekly_only_active, force=True)
        self.assertEqual(res["status"], "triggered")

        res, _ = run_case(weekly_only_full, force=False)
        self.assertEqual(res["status"], "triggered")

    def test_explicit_model_uses_sse_fallback_on_404(self):
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=4, minutes=59, seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        urls = []
        summary_calls = 0

        def fake_urlopen(req, context=None, timeout=7):
            nonlocal summary_calls
            urls.append(req.full_url)
            if "loadCodeAssist" in req.full_url:
                return _FakeHttpResponse({"cloudaicompanionProject": "proj-sse"})
            if "retrieveUserQuotaSummary" in req.full_url:
                summary_calls += 1
                return _FakeHttpResponse(self._make_summary(1.0, None) if summary_calls == 1 else self._make_summary(0.99, future_iso))
            if ":generateContent" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"not found"))
            if ":streamGenerateContent" in req.full_url:
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body["model"], "gemini-4-neon-low")
                return _FakeHttpResponse({"response": {"candidates": []}})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        acc = {"email": "sse@example.com", "accessToken": "tok-sse", "projectId": "proj-sse"}
        with (
            patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open,
            patch.object(quota_fetcher.time, "sleep") as mock_sleep,
        ):
            res = quota_fetcher.trigger_account_reset_countdown(acc, model_id="gemini-4-neon-low", force=False)

        mock_open.assert_called()
        mock_sleep.assert_called_once()
        self.assertEqual(res["status"], "triggered")
        self.assertEqual(res["model"], "gemini-4-neon-low")
        self.assertFalse(any("fetchAvailableModels" in u for u in urls))
        self.assertTrue(any(":streamGenerateContent?alt=sse" in u for u in urls))

    def test_ignores_group_display_names_with_spaces_and_falls_back_on_400(self):
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=4, minutes=59, seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        attempted_models = []
        summary_calls = 0

        def fake_urlopen(req, context=None, timeout=7):
            nonlocal summary_calls
            if "loadCodeAssist" in req.full_url:
                return _FakeHttpResponse({"cloudaicompanionProject": "proj-fb"})
            if "retrieveUserQuotaSummary" in req.full_url:
                summary_calls += 1
                if summary_calls == 1:
                    return _FakeHttpResponse(self._make_summary(1.0, None))
                return _FakeHttpResponse(self._make_summary(0.99, future_iso))
            if "fetchAvailableModels" in req.full_url:
                return _FakeHttpResponse({
                    "models": {"gemini-2.5-flash": {}, "gemini-3-flash": {}},
                    "groups": [{"displayName": "Gemini Flash Group", "buckets": []}],
                })
            if ":generateContent" in req.full_url:
                body = json.loads(req.data.decode("utf-8"))
                attempted_models.append(body["model"])
                self.assertNotIn(" ", body["model"])
                if body["model"] == "gemini-2.5-flash":
                    raise urllib.error.HTTPError(
                        req.full_url, 400, "Bad Request", {}, io.BytesIO(b"bad request")
                    )
                return _FakeHttpResponse({"response": {"candidates": []}})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        acc = {"email": "fb@example.com", "accessToken": "tok-fb", "projectId": "proj-fb"}
        with (
            patch.object(urllib.request, "urlopen", side_effect=fake_urlopen) as mock_open,
            patch.object(quota_fetcher.time, "sleep") as mock_sleep,
        ):
            res = quota_fetcher.trigger_account_reset_countdown(acc)

        mock_open.assert_called()
        mock_sleep.assert_called_once()
        self.assertEqual(attempted_models, ["gemini-2.5-flash", "gemini-3-flash"])
        self.assertEqual(res["status"], "triggered")
        self.assertEqual(res["model"], "gemini-3-flash")
        self.assertEqual(res["quota"][3], "Reset in 04:59")


class TestResetTriggerRunnerAndUi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_cfg = launcher_storage.CONFIG_DIR
        self._orig_db = launcher_storage.DB_FILE
        self._orig_prof = launcher_storage.PROFILES_FILE
        self._orig_acc = launcher_storage.ACCOUNTS_FILE
        launcher_storage.CONFIG_DIR = self._tmp.name
        launcher_storage.DB_FILE = os.path.join(self._tmp.name, "antigravity.db")
        launcher_storage.PROFILES_FILE = os.path.join(self._tmp.name, "profiles.json")
        launcher_storage.ACCOUNTS_FILE = os.path.join(self._tmp.name, "accounts.json")

    def tearDown(self):
        launcher_storage.CONFIG_DIR = self._orig_cfg
        launcher_storage.DB_FILE = self._orig_db
        launcher_storage.PROFILES_FILE = self._orig_prof
        launcher_storage.ACCOUNTS_FILE = self._orig_acc
        self._tmp.cleanup()

    def test_accounts_view_button_cancel_and_complete_targets_disabled(self):
        profiles = [
            {"id": "p_on", "email": "on@example.com", "enabled": True, "order": 1},
            {"id": "p_off", "email": "off@example.com", "enabled": False, "order": 2},
        ]
        win = _StubWin(profiles)
        view = AccountsView(win)
        self.assertTrue(hasattr(win, "btn_trigger_reset"))
        self.assertEqual(win.btn_trigger_reset.text(), tr("btn.trigger_reset"))

        with patch.object(quota_runner, "_show_reset_trigger_dialog", return_value=(False, "", False)) as mock_dlg_no:
            win.btn_trigger_reset.click()
        mock_dlg_no.assert_called_once()
        self.assertFalse(win.is_triggering_reset)

        called_args = []

        def fake_trigger(acc, model_id="", force=False):
            called_args.append((acc["email"], model_id, force))
            return {
                "status": "triggered" if acc["email"] == "off@example.com" else "skipped",
                "quota": (99, "99%", True, "Reset in 04:59", 100, "100%", True, "Reset in 6d 23h"),
            }

        launcher_storage.save_accounts([
            {"id": "p_on", "email": "on@example.com", "accessToken": "t1"},
            {"id": "p_off", "email": "off@example.com", "accessToken": "t2"},
        ])
        launcher_storage.save_data(win.data)

        with (
            patch.object(quota_runner, "_show_reset_trigger_dialog", return_value=(True, "gemini-4-neon-low", True)) as mock_dlg_yes,
            patch.object(quota_runner, "trigger_account_reset_countdown", side_effect=fake_trigger) as mock_trig,
        ):
            quota_runner.trigger_all_reset_countdown(win)
            deadline = time.monotonic() + 3.0
            while win.is_triggering_reset and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)

        mock_dlg_yes.assert_called_once()
        self.assertEqual(mock_trig.call_count, 2)
        self.assertEqual(win.data["settings"]["reset_trigger_model"], "gemini-4-neon-low")
        self.assertCountEqual(called_args, [
            ("on@example.com", "gemini-4-neon-low", True),
            ("off@example.com", "gemini-4-neon-low", True),
        ])
        self.assertFalse(win.is_triggering_reset)
        self.assertTrue(win.btn_refresh_all.isEnabled())
        self.assertGreater(win.trigger_cooldown_remaining, 0)
        self.assertFalse(win.btn_trigger_reset.isEnabled())
        self.assertTrue(win.btn_trigger_reset.text().endswith("s"))

        # Busy guard blocks single-row refresh while batch operation is running
        win.is_triggering_reset = True
        quota_runner.refresh_single_row_quota(win, "p_on")
        self.assertNotIn("p_on", win.refreshing_profile_ids)
        win.is_triggering_reset = False

        # Language switch during cooldown must preserve cooldown countdown text
        view.retranslate_ui()
        self.assertTrue(win.btn_trigger_reset.text().endswith("s"))

        # Timer cleanup before QApplication exits
        for t_attr in ("spinner_timer", "trigger_cooldown_timer", "cooldown_timer"):
            t = getattr(win, t_attr, None)
            if t is not None:
                t.stop()

    def test_reset_trigger_dialog_populates_and_filters_models(self):
        win = _StubWin([{"id": "p1", "email": "a@example.com", "enabled": True, "order": 1}])
        win.data["settings"]["reset_trigger_model"] = "gemini-4-neon-low"
        win.data["settings"]["model_rules"] = [
            {"patterns": ["gemini-4-hydrogen-low", "tab_jump_flash_lite_preview", "^bad.*regex$"], "match_type": "exact"},
            {"patterns": ["ignored_regex.*"], "match_type": "regex"},
        ]
        with patch.object(launcher_model_discovery, "discover_models_from_logs", return_value=["gemini-3.5-flash-lite", "Claude Group"]) as mock_disc:
            dlg = quota_runner._ResetTriggerDialog(win, count=1)

        mock_disc.assert_called_once()

        items = [dlg.combo_model.itemText(i) for i in range(dlg.combo_model.count())]
        self.assertEqual(dlg.combo_model.currentText(), "gemini-4-neon-low")
        self.assertIn("gemini-4-hydrogen-low", items)
        self.assertIn("gemini-3.5-flash-lite", items)
        self.assertNotIn("tab_jump_flash_lite_preview", items)
        self.assertNotIn("Claude Group", items)
        self.assertNotIn("ignored_regex.*", items)
        self.assertFalse(dlg.chk_force.isChecked())

        dlg._merge_loaded_models(["gemini-4-carbon-low", "gemini-4-neon-low"])
        merged = [dlg.combo_model.itemText(i) for i in range(dlg.combo_model.count())]
        self.assertEqual(merged.count("gemini-4-neon-low"), 1)
        self.assertIn("gemini-4-carbon-low", merged)

        # Fallback to next account when first account returns no model slugs
        launcher_storage.save_accounts([
            {"id": "a1", "email": "dead@example.com", "accessToken": "bad"},
            {"id": "a2", "email": "good@example.com", "accessToken": "ok"},
        ])
        with patch.object(
            quota_runner, "fetch_account_model_slugs",
            side_effect=[[], ["gemini-4-neon-xhigh", "tab_flash_lite_preview"]],
        ) as mock_slugs:
            dlg._on_refresh_models()
            deadline = time.monotonic() + 2.0
            while not dlg.btn_refresh_models.isEnabled() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
        self.assertEqual(mock_slugs.call_count, 2)
        refreshed = [dlg.combo_model.itemText(i) for i in range(dlg.combo_model.count())]
        self.assertIn("gemini-4-neon-xhigh", refreshed)
        self.assertNotIn("tab_flash_lite_preview", refreshed)
        dlg.close()

    def test_locales_have_trigger_keys(self):
        root = os.path.join(os.path.dirname(os.path.dirname(__file__)), "launcher", "locales")
        with open(os.path.join(root, "en.json"), "r", encoding="utf-8") as f:
            en_data = json.load(f)
        with open(os.path.join(root, "vi.json"), "r", encoding="utf-8") as f:
            vi_data = json.load(f)
        required = {
            "btn.trigger_reset",
            "tooltip.trigger_reset",
            "reset_trigger.confirm_title",
            "reset_trigger.confirm_body",
            "reset_trigger.model_label",
            "reset_trigger.model_placeholder",
            "reset_trigger.refresh_models_tip",
            "reset_trigger.force_checkbox",
            "reset_trigger.btn_start",
            "reset_trigger.err_empty_model",
            "reset_trigger.running",
            "reset_trigger.done",
        }
        self.assertTrue(required.issubset(en_data.keys()))
        self.assertTrue(required.issubset(vi_data.keys()))


if __name__ == "__main__":
    unittest.main()
