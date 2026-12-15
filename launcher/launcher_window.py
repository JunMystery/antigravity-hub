# -*- coding: utf-8 -*-
"""
Cửa sổ chính của Antigravity Profile Launcher (PyQt6).
Điều phối Sidebar navigation và QStackedWidget (Dashboard, Accounts, Settings).
"""

import os
import sys
import html
import signal
from PyQt6.QtWidgets import (
    QMainWindow, QApplication, QMessageBox, QWidget, QHBoxLayout, QStackedWidget
)
from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QIcon

from launcher_storage import (
    load_data, save_data, APP_ICON, delete_account_completely,
    PROFILES_BASE_DIR
)
from launcher_i18n import tr, set_language
from launcher_theme import (
    apply_launcher_style, apply_theme_to_window, bind_system_theme_listener,
    set_semantic_text
)
from launcher_treeview import (
    populate_treeview, get_selected_profile,
    update_row_quota_display, update_treeview_headers
)
from launcher_monitor import send_proxy_cmd
from launcher_proxy import (
    is_proxy_running, stop_proxy, ensure_proxy_running,
    launch_profile, stop_all_launched_apps
)
from launcher_quota_runner import (
    refresh_all_quota, auto_refresh_quota, stop_spinner_animation,
    trigger_all_reset_countdown
)
from launcher_oauth import start_google_oauth_flow
from launcher_shortcut import create_desktop_shortcut
from launcher_log_manager import prune_logs
from launcher_sidebar import SidebarNav
from launcher_view_dashboard import DashboardView
from launcher_view_accounts import AccountsView
from launcher_view_model_rules import ModelRulesView
from launcher_view_logs import LogsView
from launcher_view_settings import SettingsView
from launcher_tray import TrayManager, handle_hide_on_launch, handle_close_event, clean_exit
from launcher_prompt_dialog import show_about_prompt
from launcher_window_state import restore_window_state, restore_window_from_tray

class LauncherWindow(QMainWindow):
    """Cửa sổ điều phối chính Antigravity Launcher với Sidebar Navigation."""

    def __init__(self):
        super().__init__()
        self.data = load_data()
        self.cooldown_remaining = 0
        self.trigger_cooldown_remaining = 0
        self.auto_refresh_enabled = self.data.get("settings", {}).get("round_robin_enabled", True)

        set_language(self.data.get("settings", {}).get("language", "vi"))
        self.setWindowTitle(tr("app.title"))
        self.setMinimumSize(760, 480)
        restore_window_state(self)
        if APP_ICON and os.path.exists(APP_ICON):
            self.setWindowIcon(QIcon(APP_ICON))

        central = QWidget(self)
        self.setCentralWidget(central)
        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.sidebar = SidebarNav(self)
        root_layout.addWidget(self.sidebar)

        self.stack = QStackedWidget(self)
        self.view_dashboard = DashboardView(self)
        self.view_accounts = AccountsView(self)
        self.view_model_rules = ModelRulesView(self)
        self.view_logs = LogsView(self)
        self.view_settings = SettingsView(self)
        self.stack.addWidget(self.view_dashboard)
        self.stack.addWidget(self.view_accounts)
        self.stack.addWidget(self.view_model_rules)
        self.stack.addWidget(self.view_logs)
        self.stack.addWidget(self.view_settings)

        self.view_map = {
            "dashboard": self.view_dashboard,
            "accounts": self.view_accounts,
            "model_rules": self.view_model_rules,
            "logs": self.view_logs,
            "settings": self.view_settings
        }
        self.sidebar.view_changed.connect(self.switch_view)
        root_layout.addWidget(self.stack, 1)

        self.btn_launch_app = self.sidebar.btn_launch_app
        self.btn_launch_ide = self.sidebar.btn_launch_ide
        self.btn_launch = self.btn_launch_app
        self.btn_next = self.view_dashboard.btn_next
        self.btn_toggle_proxy = self.view_dashboard.btn_toggle_proxy
        self.combo_lang = self.sidebar.combo_lang
        self.combo_theme = self.sidebar.combo_theme
        self.tray = TrayManager(self)

        theme_mode = self.data.get("settings", {}).get("theme", "dark")
        apply_theme_to_window(self, theme_mode)
        bind_system_theme_listener(self)

        self._refresh_list()
        self.update_live_monitor()

        self.monitor_timer = QTimer(self)
        self.monitor_timer.timeout.connect(self._on_monitor_tick)
        self.monitor_timer.start(1000)
        self.auto_quota_timer = QTimer(self)
        self.auto_quota_timer.timeout.connect(self.on_auto_quota_tick)
        self.auto_quota_timer.start(5 * 60 * 1000)

        QTimer.singleShot(2000, self.on_refresh_all_quota)
        QTimer.singleShot(300, ensure_proxy_running)
        QTimer.singleShot(1000, prune_logs)

        if not self.data.get("settings", {}).get("shortcut_created", False):
            create_desktop_shortcut()
            self.data.setdefault("settings", {})["shortcut_created"] = True
            save_data(self.data)

    def switch_view(self, view_id: str):
        target = self.view_map.get(view_id)
        if target:
            if view_id == "dashboard":
                self.update_live_monitor()
            elif view_id == "logs" and hasattr(target, "load_logs"):
                target.load_logs()
            elif view_id == "model_rules" and hasattr(target, "refresh_view"):
                target.refresh_view()
            self.stack.setCurrentWidget(target)
            self.sidebar.set_active_view(view_id)

    def on_language_changed(self, idx):
        code = self.combo_lang.itemData(idx)
        if code and code != self.data.get("settings", {}).get("language"):
            set_language(code)
            self.data.setdefault("settings", {})["language"] = code
            save_data(self.data)
            self.retranslate_ui()

    def on_theme_changed(self, idx):
        mode = self.combo_theme.itemData(idx)
        if mode and mode != self.data.get("settings", {}).get("theme", "dark"):
            self.data.setdefault("settings", {})["theme"] = mode
            save_data(self.data)
            apply_theme_to_window(self, mode)
        elif mode:
            apply_theme_to_window(self, mode)

    def retranslate_ui(self):
        self.setWindowTitle(tr("app.title"))
        self.sidebar.retranslate_ui()
        self.view_accounts.retranslate_ui()
        if hasattr(self, "view_dashboard"):
            self.view_dashboard.retranslate_ui()
        if hasattr(self, "view_model_rules"):
            self.view_model_rules.retranslate_ui()
        if hasattr(self, "view_logs"):
            self.view_logs.retranslate_ui()
        if hasattr(self, "view_settings"):
            self.view_settings.retranslate_ui()
        if hasattr(self, "tray"):
            self.tray.retranslate_ui()
        self._refresh_list()

    def _refresh_list(self, select_id=None): populate_treeview(self, select_id=select_id)
    def _get_selected(self): return get_selected_profile(self)
    def _update_row_quota(self, profile_id, q5_val, q5_text, q5_valid, qw_val, qw_text, qw_valid, q5_reset="", qw_reset=""):
        update_row_quota_display(self, profile_id, q5_val, q5_text, q5_valid, qw_val, qw_text, qw_valid, q5_reset, qw_reset)

    def on_refresh_all_quota(self, widget=None): refresh_all_quota(self)
    def on_trigger_reset_countdown(self, widget=None): trigger_all_reset_countdown(self)
    def on_auto_quota_tick(self):
        if self.auto_refresh_enabled: auto_refresh_quota(self)

    def on_toggle_auto_quota(self):
        self.auto_refresh_enabled = not self.auto_refresh_enabled
        self.data.setdefault("settings", {})["round_robin_enabled"] = self.auto_refresh_enabled
        save_data(self.data)
        update_treeview_headers(self)

    def on_account_toggled(self, profile_id, enabled):
        for p in self.data.get("profiles", []):
            if p.get("id") == profile_id:
                p["enabled"] = enabled
                break
        save_data(self.data)
        if is_proxy_running():
            send_proxy_cmd(self, "reload")
        self._refresh_list(select_id=profile_id)

    def on_spin_changed(self, val):
        self.data.setdefault("settings", {})["requests_per_account"] = val
        save_data(self.data)
        if is_proxy_running():
            send_proxy_cmd(self, "reload")
        self._refresh_list()

    def on_manual_next_account(self):
        send_proxy_cmd(self, "next")
        self.update_live_monitor()

    def on_toggle_proxy_btn(self):
        send_proxy_cmd(self, "toggle_pause") if is_proxy_running() else ensure_proxy_running()
        self.update_live_monitor()

    def on_pin_account_selected(self, account_key: str):
        if account_key == "AUTO":
            send_proxy_cmd(self, "unpin_account")
        else:
            send_proxy_cmd(self, "pin_account", {"email": account_key, "id": account_key})
        self.update_live_monitor()

    def _on_monitor_tick(self):
        if self.isHidden() or self.isMinimized():
            return
        cur = self.stack.currentWidget()
        if cur is self.view_dashboard:
            self.update_live_monitor()
        elif cur is self.view_logs and hasattr(self.view_logs, "load_logs"):
            self.view_logs.load_logs()

    def update_live_monitor(self):
        if hasattr(self, "view_dashboard"): self.view_dashboard.update_dashboard()

    def on_add_account(self): start_google_oauth_flow(self)
    def on_delete_account(self):
        sel = self._get_selected()
        if not sel: return
        label = sel.get("email") or sel.get("name") or "Account"
        ans = QMessageBox.question(
            self, tr("dialog.delete_title", label=label), tr("dialog.delete_warning"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.data = delete_account_completely(sel)
            if is_proxy_running():
                send_proxy_cmd(self, "reload")
            self._refresh_list()
            set_semantic_text(self.lbl_info, html.escape(tr("msg.deleted_account", label=label)), "red", bold=True)

    def activate_window(self):
        restore_window_from_tray(self)
        if self.stack.currentWidget() is self.view_dashboard:
            self.update_live_monitor()

    def on_settings_clicked(self): self.switch_view("settings")
    def on_launch_app_clicked(self): self._launch_target("app", getattr(self, "btn_launch_app", None), tr("btn.launch_app"))
    def on_launch_ide_clicked(self): self._launch_target("ide", getattr(self, "btn_launch_ide", None), tr("btn.launch_ide"))
    def on_launch_clicked(self): self.on_launch_app_clicked()

    def _launch_target(self, target: str, button, default_text: str):
        sel = self._get_selected()
        profiles = self.data.get("profiles", [])
        data_dir = sel.get("data_dir") if sel and sel.get("data_dir") else (profiles[0].get("data_dir") if profiles and profiles[0].get("data_dir") else os.path.join(PROFILES_BASE_DIR, "default"))
        preserve_label = bool(button.property("icon_only") or button.property("keep_short_label")) if button else False
        if button:
            button.setEnabled(False)
            if preserve_label:
                button.setToolTip(tr("msg.launching"))
            else:
                button.setText(tr("msg.launching"))
        def restore_btn():
            if button:
                button.setEnabled(True)
                if preserve_label:
                    button.setToolTip(default_text)
                else:
                    button.setText(default_text)
        if launch_profile(data_dir, target=target, use_proxy=True):
            QTimer.singleShot(1500, restore_btn)
            QTimer.singleShot(50, lambda: handle_hide_on_launch(self))
        else:
            restore_btn()
            label = "Antigravity App (2.0)" if target == "app" else "Antigravity IDE"
            QMessageBox.critical(self, tr("msg.launch_error_title"), tr("msg.launch_error_desc", target=label))

    def closeEvent(self, event): handle_close_event(self, event)
    def exit_app(self): clean_exit(self)
    def show_about(self): show_about_prompt(self)

def run_gui():
    from launcher_single_instance import check_single_instance, setup_single_instance_listener
    app = QApplication(sys.argv)
    app.setApplicationName("antigravity-launcher")
    app.setDesktopFileName("antigravity-launcher")
    is_primary, server = check_single_instance()
    if not is_primary:
        sys.exit(0)
    apply_launcher_style(app)
    if APP_ICON and os.path.exists(APP_ICON):
        app.setWindowIcon(QIcon(APP_ICON))
    win = LauncherWindow()
    if server:
        setup_single_instance_listener(server, win.activate_window)
    if getattr(win, "_was_maximized", False):
        win.showMaximized()
    else:
        win.show()
    win._cleanup_done = False

    def cleanup_once():
        if not getattr(win, "_cleanup_done", False):
            win._cleanup_done = True
            stop_all_launched_apps()
            stop_proxy()

    def handle_signal(sig, frame):
        QTimer.singleShot(0, app.quit)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        ret = app.exec()
    finally:
        cleanup_once()
    sys.exit(ret)

if __name__ == "__main__":
    run_gui()
