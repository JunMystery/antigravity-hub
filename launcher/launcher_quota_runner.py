# -*- coding: utf-8 -*-
"""
Module điều phối các tác vụ quét Quota ngầm và đếm ngược Cooldown cho Launcher Window (PyQt6).
Sử dụng QuotaSignalBridge (pyqtSignal) đảm bảo truyền dữ liệu đa luồng an toàn sang GUI thread.
"""

import time
import threading
import concurrent.futures
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)
from PyQt6.QtCore import QObject, pyqtSignal, QTimer

from launcher_i18n import tr
from launcher_theme import set_semantic_text
from launcher_log_manager import format_system_time
from launcher_storage import MANUAL_COOLDOWN, load_accounts, save_data
from launcher_quota_fetcher import (
    fetch_account_model_slugs, fetch_single_account_quota, trigger_account_reset_countdown,
)

class QuotaSignalBridge(QObject):
    """Cầu nối tín hiệu Qt truyền kết quả từ Worker thread sang Main GUI thread."""
    all_done_signal = pyqtSignal(list, int)
    single_done_signal = pyqtSignal(str, int, str, bool, str, int, str, bool, str)
    trigger_done_signal = pyqtSignal(list, int, dict)
    error_signal = pyqtSignal()

def ensure_bridge(win) -> QuotaSignalBridge:
    """Khởi tạo và kết nối các Slot nhận tín hiệu trên Main Window."""
    if not hasattr(win, "quota_bridge") or win.quota_bridge is None:
        q_parent = win if isinstance(win, QObject) else None
        bridge = QuotaSignalBridge(q_parent)
        bridge.all_done_signal.connect(lambda results, now: handle_all_done(win, results, now))
        bridge.single_done_signal.connect(
            lambda pid, q5_v, q5_t, q5_ok, q5_r, qw_v, qw_t, qw_ok, qw_r:
            handle_single_done(win, pid, q5_v, q5_t, q5_ok, q5_r, qw_v, qw_t, qw_ok, qw_r)
        )
        bridge.trigger_done_signal.connect(lambda results, now, summary: handle_trigger_done(win, results, now, summary))
        bridge.error_signal.connect(lambda: handle_error(win))
        win.quota_bridge = bridge
    return win.quota_bridge

SPINNER_FRAMES = ["⠋", "⠙", "⠴", "⠦"]

def start_spinner_animation(win):
    """Khởi động QTimer chạy hiệu ứng xoay spinner Unicode Braille hình vuông."""
    if not hasattr(win, "spinner_timer") or win.spinner_timer is None:
        win.spinner_timer = QTimer(win)
        win.spinner_timer.timeout.connect(lambda: spinner_tick(win))
    win.spinner_frame_idx = 0
    if not win.spinner_timer.isActive():
        win.spinner_timer.start(120)

def stop_spinner_animation(win):
    """Dừng QTimer hiệu ứng xoay spinner."""
    if hasattr(win, "spinner_timer") and win.spinner_timer and win.spinner_timer.isActive():
        win.spinner_timer.stop()

def spinner_tick(win):
    """Mỗi tick chuyển frame spinner tiếp theo cho nút đang chạy và các hàng đang quét."""
    win.spinner_frame_idx = (getattr(win, "spinner_frame_idx", 0) + 1) % len(SPINNER_FRAMES)
    char = SPINNER_FRAMES[win.spinner_frame_idx]

    if getattr(win, "is_refreshing_quota", False) and hasattr(win, "btn_refresh_all"):
        win.btn_refresh_all.setText(char)
    if getattr(win, "is_triggering_reset", False) and hasattr(win, "btn_trigger_reset"):
        win.btn_trigger_reset.setText(char)

    from launcher_treeview import update_refreshing_spinners
    update_refreshing_spinners(win, char)


def _apply_profile_quota(win, pid: str, item_vals: tuple, now: int) -> str:
    """Cập nhật hàng bảng và bộ nhớ profile; trả về tên hiển thị của profile."""
    if len(item_vals) >= 8:
        q5_val, q5_text, q5_valid, q5_reset, qw_val, qw_text, qw_valid, qw_reset = item_vals[:8]
    else:
        q5_val, q5_text, q5_valid, qw_val, qw_text, qw_valid = item_vals[:6]
        q5_reset, qw_reset = "", ""

    win._update_row_quota(pid, q5_val, q5_text, q5_valid, qw_val, qw_text, qw_valid, q5_reset, qw_reset)
    prof_email = pid
    for p in win.data.get("profiles", []):
        if p.get("id") == pid:
            p["quota_5h_val"], p["quota_5h"], p["quota_5h_valid"], p["quota_5h_reset"] = q5_val, q5_text, q5_valid, q5_reset
            p["quota_weekly_val"], p["quota_weekly"], p["quota_weekly_valid"], p["quota_weekly_reset"] = qw_val, qw_text, qw_valid, qw_reset
            p["quota_timestamp"] = now
            prof_email = p.get("name") or p.get("email") or pid
            break
    return prof_email


def _build_acc_lookup(accs: list) -> dict:
    acc_map = {a["email"].lower(): a for a in accs if a.get("email")}
    acc_map.update({a["name"].lower(): a for a in accs if a.get("name")})
    return acc_map


def _match_profile_account(profile: dict, accs: list, acc_map: dict):
    acc = acc_map.get((profile.get("email") or "").lower()) or acc_map.get((profile.get("name") or "").lower())
    if not acc:
        acc = next((a for a in accs if a.get("id") == profile.get("id")), None)
    return acc


def handle_all_done(win, results, now):
    """Xử lý cập nhật toàn bộ Quota trên Main GUI Thread."""
    stop_spinner_animation(win)
    if hasattr(win, "refreshing_profile_ids"):
        win.refreshing_profile_ids.clear()

    for item in results:
        pid = item[0]
        _apply_profile_quota(win, pid, tuple(item[1:]), now)
    save_data(win.data)

    win.is_refreshing_quota = False
    if hasattr(win, "btn_trigger_reset") and getattr(win, "trigger_cooldown_remaining", 0) <= 0:
        win.btn_trigger_reset.setEnabled(True)
    if hasattr(win, "lbl_info"):
        msg = tr("quota.refresh_all_done", count=len(results), time=format_system_time())
        set_semantic_text(win.lbl_info, msg, "green", bold=True)

    start_refresh_cooldown(win, MANUAL_COOLDOWN)


def handle_single_done(win, pid, q5_val, q5_text, q5_valid, q5_reset, qw_val, qw_text, qw_valid, qw_reset):
    """Xử lý cập nhật riêng lẻ Quota của một tài khoản trên Main GUI Thread."""
    if hasattr(win, "refreshing_profile_ids"):
        win.refreshing_profile_ids.discard(pid)
        if not win.refreshing_profile_ids and not getattr(win, "is_refreshing_quota", False) and not getattr(win, "is_triggering_reset", False):
            stop_spinner_animation(win)

    prof_email = _apply_profile_quota(
        win, pid, (q5_val, q5_text, q5_valid, q5_reset, qw_val, qw_text, qw_valid, qw_reset), int(time.time())
    )
    save_data(win.data)
    if hasattr(win, "lbl_info"):
        msg = tr("quota.refresh_single_done", email=prof_email, time=format_system_time())
        set_semantic_text(win.lbl_info, msg, "green", bold=True)


def handle_trigger_done(win, results, now, summary):
    """Cập nhật bảng Quota và hiển thị tổng kết sau khi kích hoạt đếm ngược reset."""
    stop_spinner_animation(win)
    if hasattr(win, "refreshing_profile_ids"):
        win.refreshing_profile_ids.clear()

    for pid, _, quota_tuple in results:
        if quota_tuple:
            _apply_profile_quota(win, pid, tuple(quota_tuple), now)
    save_data(win.data)

    win.is_triggering_reset = False
    if hasattr(win, "btn_refresh_all") and getattr(win, "cooldown_remaining", 0) <= 0:
        win.btn_refresh_all.setEnabled(True)
    triggered = summary.get("triggered", 0)
    skipped = summary.get("skipped", 0)
    failed = summary.get("failed", 0)
    if hasattr(win, "lbl_info"):
        msg = tr(
            "reset_trigger.done",
            triggered=triggered,
            skipped=skipped,
            failed=failed,
            time=format_system_time(),
        )
        color = "yellow" if failed > 0 else "green"
        set_semantic_text(win.lbl_info, msg, color, bold=True)

    start_trigger_cooldown(win, MANUAL_COOLDOWN)


def handle_error(win):
    """Xử lý khôi phục giao diện khi quá trình quét hoặc kích hoạt ngầm gặp ngoại lệ."""
    stop_spinner_animation(win)
    if hasattr(win, "refreshing_profile_ids"):
        win.refreshing_profile_ids.clear()
    win.is_refreshing_quota = False
    win.is_triggering_reset = False
    if hasattr(win, "btn_refresh_all") and getattr(win, "cooldown_remaining", 0) <= 0:
        win.btn_refresh_all.setEnabled(True)
        win.btn_refresh_all.setText("⟳")
    if hasattr(win, "btn_trigger_reset") and getattr(win, "trigger_cooldown_remaining", 0) <= 0:
        win.btn_trigger_reset.setEnabled(True)
        win.btn_trigger_reset.setText(tr("btn.trigger_reset"))
    if hasattr(win, "lbl_info"):
        msg = tr("quota.refresh_error")
        set_semantic_text(win.lbl_info, msg, "red", bold=True)


def get_quota_btn_label(loading: bool = False) -> str:
    """Trả về nhãn cho nút làm mới Quota trong hàng."""
    return "..." if loading else "⟳"


def _schedule_timer_tick(win, timer_attr: str, callback):
    if isinstance(win, QObject):
        timer = getattr(win, timer_attr, None)
        if timer is None:
            timer = QTimer(win)
            timer.setSingleShot(True)
            timer.timeout.connect(callback)
            setattr(win, timer_attr, timer)
        timer.start(1000)
    else:
        QTimer.singleShot(1000, callback)


def _start_button_cooldown(win, btn_attr: str, rem_attr: str, timer_attr: str, tick_fn, seconds: int):
    stop_spinner_animation(win)
    setattr(win, rem_attr, seconds)
    btn = getattr(win, btn_attr, None)
    if btn is not None:
        btn.setEnabled(False)
        btn.setText(f"{seconds}s")
    _schedule_timer_tick(win, timer_attr, tick_fn)


def _tick_button_cooldown(win, btn_attr: str, rem_attr: str, timer_attr: str, tick_fn, restore_text_fn):
    rem = getattr(win, rem_attr, 0) - 1
    setattr(win, rem_attr, max(0, rem))
    btn = getattr(win, btn_attr, None)
    if rem <= 0:
        if btn is not None:
            btn.setText(restore_text_fn())
            btn.setEnabled(True)
        return
    if btn is not None:
        btn.setText(f"{rem}s")
    _schedule_timer_tick(win, timer_attr, tick_fn)


def start_refresh_cooldown(win, seconds=MANUAL_COOLDOWN):
    """Bắt đầu đếm ngược cooldown chống spam Google API."""
    _start_button_cooldown(
        win, "btn_refresh_all", "cooldown_remaining", "cooldown_timer",
        lambda: cooldown_tick(win), seconds,
    )


def cooldown_tick(win):
    """Mỗi giây giảm bộ đếm cooldown; mở lại nút làm mới khi hết thời gian chờ."""
    _tick_button_cooldown(
        win, "btn_refresh_all", "cooldown_remaining", "cooldown_timer",
        lambda: cooldown_tick(win), lambda: "⟳",
    )


def start_trigger_cooldown(win, seconds=MANUAL_COOLDOWN):
    """Bắt đầu đếm ngược cooldown cho nút kích hoạt reset."""
    _start_button_cooldown(
        win, "btn_trigger_reset", "trigger_cooldown_remaining", "trigger_cooldown_timer",
        lambda: trigger_cooldown_tick(win), seconds,
    )


def trigger_cooldown_tick(win):
    """Giảm bộ đếm cooldown của nút kích hoạt reset mỗi giây."""
    _tick_button_cooldown(
        win, "btn_trigger_reset", "trigger_cooldown_remaining", "trigger_cooldown_timer",
        lambda: trigger_cooldown_tick(win), lambda: tr("btn.trigger_reset"),
    )

def _normalize_quota_tuple(res, no_match_label: str) -> tuple:
    if not res:
        return 0, no_match_label, False, "", 0, no_match_label, False, ""
    if len(res) == 8:
        return tuple(res)
    q5_val, q5_text, q5_valid, qw_val, qw_text, qw_valid = res[:6]
    return q5_val, q5_text, q5_valid, "", qw_val, qw_text, qw_valid, ""


def refresh_single_row_quota(win, prof_id):
    """Quét Quota cho riêng một tài khoản được chọn."""
    if (
        getattr(win, "is_refreshing_quota", False)
        or getattr(win, "is_triggering_reset", False)
        or prof_id in getattr(win, "refreshing_profile_ids", set())
    ):
        return

    prof = next((p for p in win.data.get("profiles", []) if p.get("id") == prof_id), None)
    if not prof:
        return
    prof_snapshot = dict(prof)
    no_match_label = tr("quota.no_match")
    bridge = ensure_bridge(win)

    from launcher_treeview import mark_single_row_refreshing
    mark_single_row_refreshing(win, prof_id, SPINNER_FRAMES[0])
    start_spinner_animation(win)

    def worker():
        try:
            accs = load_accounts()
            matched_acc = _match_profile_account(prof_snapshot, accs, _build_acc_lookup(accs))
            res = fetch_single_account_quota(matched_acc, force=True, cached_info=prof_snapshot) if matched_acc else None
            q5_val, q5_text, q5_valid, q5_reset, qw_val, qw_text, qw_valid, qw_reset = _normalize_quota_tuple(res, no_match_label)
            try:
                bridge.single_done_signal.emit(prof_id, q5_val, q5_text, q5_valid, q5_reset, qw_val, qw_text, qw_valid, qw_reset)
            except (RuntimeError, Exception):
                pass
        except Exception:
            try:
                bridge.error_signal.emit()
            except (RuntimeError, Exception):
                pass

    threading.Thread(target=worker, daemon=True).start()


def _run_batch_account_task(win, busy_flag: str, cooldown_attr: str, btn_attr: str, status_msg_fn, item_fn, on_results_fn):
    """Điều phối tác vụ hàng loạt trên danh sách tài khoản với spinner và ThreadPool."""
    if (
        getattr(win, "is_refreshing_quota", False)
        or getattr(win, "is_triggering_reset", False)
        or getattr(win, cooldown_attr, 0) > 0
    ):
        return False

    profiles = win.data.get("profiles", [])
    if not profiles:
        return False
    profiles_snapshot = [dict(p) for p in profiles]
    no_match_label = tr("quota.no_match")

    setattr(win, busy_flag, True)
    bridge = ensure_bridge(win)
    btn = getattr(win, btn_attr, None)
    if btn is not None:
        btn.setEnabled(False)
        btn.setText(SPINNER_FRAMES[0])
    peer_attr = "btn_trigger_reset" if btn_attr == "btn_refresh_all" else "btn_refresh_all"
    peer_btn = getattr(win, peer_attr, None)
    if peer_btn is not None:
        peer_btn.setEnabled(False)

    from launcher_treeview import mark_all_rows_refreshing
    mark_all_rows_refreshing(win, SPINNER_FRAMES[0])
    start_spinner_animation(win)

    if hasattr(win, "lbl_info"):
        set_semantic_text(win.lbl_info, status_msg_fn(len(profiles_snapshot)), "accent", bold=True)

    def worker():
        try:
            accs = load_accounts()
            acc_map = _build_acc_lookup(accs)
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
                results = list(executor.map(lambda p: item_fn(p, accs, acc_map, no_match_label), profiles_snapshot))
            on_results_fn(bridge, results)
        except Exception:
            try:
                bridge.error_signal.emit()
            except (RuntimeError, Exception):
                pass

    threading.Thread(target=worker, daemon=True).start()
    return True


def refresh_all_quota(win, widget=None):
    """Quét Quota cho toàn bộ tài khoản bất đồng bộ với Multi-signal Visual Feedback."""
    def query_item(p, accs, acc_map, no_match_label):
        acc = _match_profile_account(p, accs, acc_map)
        res = fetch_single_account_quota(acc, force=True, cached_info=p) if acc else None
        return (p["id"],) + _normalize_quota_tuple(res, no_match_label)

    def emit_done(bridge, results):
        try:
            bridge.all_done_signal.emit(results, int(time.time()))
        except (RuntimeError, Exception):
            pass

    _run_batch_account_task(
        win, "is_refreshing_quota", "cooldown_remaining", "btn_refresh_all",
        lambda count: tr("quota.refreshing", count=count),
        query_item, emit_done,
    )


def _collect_trigger_model_choices(win) -> list[str]:
    """Thu thập các model hợp lệ đã lưu, từ nhật ký sử dụng gần đây và quy tắc Model."""
    settings = (win.data or {}).get("settings", {}) if hasattr(win, "data") else {}
    saved = str(settings.get("reset_trigger_model") or "").strip()

    raw_items = []
    try:
        from launcher_model_discovery import discover_models_from_logs, get_rule_patterns_py
        raw_items.extend(discover_models_from_logs(max_lines=500))
        for rule in settings.get("model_rules") or []:
            if isinstance(rule, dict) and str(rule.get("match_type") or "contains").lower() != "regex":
                raw_items.extend(get_rule_patterns_py(rule))
    except Exception:
        pass

    seen = set()
    choices = []
    if saved:
        seen.add(saved.lower())
        choices.append(saved)

    cleaned = []
    for item in raw_items:
        slug = str(item or "").strip()
        if (
            not slug
            or any(ch.isspace() for ch in slug)
            or any(ch in slug for ch in "*?[]()^$|\\")
            or slug.lower().startswith("tab_")
            or slug.lower() in seen
        ):
            continue
        seen.add(slug.lower())
        cleaned.append(slug)

    choices.extend(sorted(cleaned, key=str.lower))
    return choices


class _ResetTriggerDialog(QDialog):
    """Hộp thoại xác nhận kích hoạt đếm ngược kèm chọn model và tùy chọn gửi lại."""
    models_loaded = pyqtSignal(list)

    def __init__(self, win, count: int, parent=None):
        super().__init__(parent)
        self.win = win
        self._closed = False
        self.setWindowTitle(tr("reset_trigger.confirm_title"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        lbl_desc = QLabel(tr("reset_trigger.confirm_body", count=count), self)
        lbl_desc.setWordWrap(True)
        layout.addWidget(lbl_desc)

        model_row = QHBoxLayout()
        model_row.setSpacing(6)
        model_row.addWidget(QLabel(tr("reset_trigger.model_label"), self))

        self.combo_model = QComboBox(self)
        self.combo_model.setEditable(True)
        self.combo_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        if self.combo_model.lineEdit() is not None:
            self.combo_model.lineEdit().setPlaceholderText(tr("reset_trigger.model_placeholder"))
        for model_slug in _collect_trigger_model_choices(win):
            self.combo_model.addItem(model_slug)
        if self.combo_model.count() > 0:
            self.combo_model.setCurrentIndex(0)
        model_row.addWidget(self.combo_model, 1)

        self.btn_refresh_models = QPushButton("⟳", self)
        self.btn_refresh_models.setFixedSize(28, 28)
        self.btn_refresh_models.setToolTip(tr("reset_trigger.refresh_models_tip"))
        self.btn_refresh_models.clicked.connect(self._on_refresh_models)
        model_row.addWidget(self.btn_refresh_models)
        layout.addLayout(model_row)

        self.chk_force = QCheckBox(tr("reset_trigger.force_checkbox"), self)
        layout.addWidget(self.chk_force)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton(tr("btn.cancel"), self)
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        self.btn_start = QPushButton(tr("reset_trigger.btn_start"), self)
        self.btn_start.setDefault(True)
        self.btn_start.clicked.connect(self._on_accept)
        btn_row.addWidget(self.btn_start)
        layout.addLayout(btn_row)

        self.models_loaded.connect(self._merge_loaded_models)
        self.finished.connect(self._mark_closed)
        if self.combo_model.count() == 0:
            QTimer.singleShot(0, self._on_refresh_models)

    def _mark_closed(self):
        self._closed = True

    def _on_refresh_models(self):
        self.btn_refresh_models.setEnabled(False)
        self.btn_refresh_models.setText("...")

        def worker():
            slugs = []
            try:
                for acc in load_accounts()[:3]:
                    slugs = [s for s in fetch_account_model_slugs(acc) if not s.lower().startswith("tab_")]
                    if slugs:
                        break
            except Exception:
                slugs = []
            if not self._closed:
                try:
                    self.models_loaded.emit(slugs)
                except RuntimeError:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _merge_loaded_models(self, slugs: list):
        self.btn_refresh_models.setText("⟳")
        self.btn_refresh_models.setEnabled(True)
        if not slugs:
            return
        cur_text = self.combo_model.currentText().strip()
        existing = {self.combo_model.itemText(i).lower() for i in range(self.combo_model.count())}
        for slug in slugs:
            if slug.lower() not in existing:
                self.combo_model.addItem(slug)
                existing.add(slug.lower())
        if cur_text:
            self.combo_model.setCurrentText(cur_text)

    def _on_accept(self):
        if not self.combo_model.currentText().strip():
            QMessageBox.warning(self, tr("reset_trigger.confirm_title"), tr("reset_trigger.err_empty_model"))
            return
        self.accept()


def _show_reset_trigger_dialog(win, count: int) -> tuple[bool, str, bool]:
    """Hiển thị hộp thoại xác nhận và trả về (xác_nhận, model_đã_chọn, force_gửi_lại)."""
    parent = win if isinstance(win, QWidget) else None
    dlg = _ResetTriggerDialog(win, count, parent=parent)
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return False, "", False
    return True, dlg.combo_model.currentText().strip(), dlg.chk_force.isChecked()


def trigger_all_reset_countdown(win):
    """Xác nhận model và gửi 1 yêu cầu tối giản cho các tài khoản cần kích hoạt đếm ngược."""
    if (
        getattr(win, "is_refreshing_quota", False)
        or getattr(win, "is_triggering_reset", False)
        or getattr(win, "trigger_cooldown_remaining", 0) > 0
    ):
        return
    profiles = win.data.get("profiles", [])
    if not profiles:
        return

    confirmed, selected_model, force_send = _show_reset_trigger_dialog(win, len(profiles))
    if not confirmed or not selected_model:
        return

    win.data.setdefault("settings", {})["reset_trigger_model"] = selected_model
    save_data(win.data)

    def process_item(p, accs, acc_map, no_match_label):
        acc = _match_profile_account(p, accs, acc_map)
        if not acc:
            return p["id"], "error", _normalize_quota_tuple(None, no_match_label)
        outcome = trigger_account_reset_countdown(acc, model_id=selected_model, force=force_send)
        return p["id"], outcome.get("status", "error"), outcome.get("quota")

    def emit_done(bridge, results):
        summary = {
            "triggered": sum(1 for _, st, _ in results if st == "triggered"),
            "skipped": sum(1 for _, st, _ in results if st == "skipped"),
            "failed": sum(1 for _, st, _ in results if st not in ("triggered", "skipped")),
        }
        try:
            bridge.trigger_done_signal.emit(results, int(time.time()), summary)
        except (RuntimeError, Exception):
            pass

    _run_batch_account_task(
        win, "is_triggering_reset", "trigger_cooldown_remaining", "btn_trigger_reset",
        lambda count: tr("reset_trigger.running", count=count),
        process_item, emit_done,
    )


def auto_refresh_quota(win):
    """Tự động quét ngầm theo Cache TTL 3 phút (chỉ chạy khi không đang chỉnh sửa)."""
    if (
        getattr(win, "is_editing_order", False)
        or getattr(win, "is_refreshing_quota", False)
        or getattr(win, "is_triggering_reset", False)
    ):
        return
    refresh_all_quota(win)
