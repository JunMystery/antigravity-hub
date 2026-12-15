# -*- coding: utf-8 -*-
"""
Activity Logs view (LogsView) for Antigravity Launcher.
Displays up to 100 latest structured records from SQLite using OS regional date/time format.
"""

from typing import List, Dict
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView,
    QMessageBox, QApplication
)
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor

from launcher_i18n import tr
from launcher_theme import get_palette
from launcher_log_manager import (
    clear_log, fetch_logs, get_logs_rev, get_system_locale,
    format_log_timestamp, format_log_tokens,
)
from launcher_token_delegate import TokenInOutDelegate

MAX_LOGS = 100


class LogsView(QWidget):
    """Lightweight table view displaying up to 100 latest SQLite activity logs."""

    def __init__(self, win=None, parent=None):
        super().__init__(parent)
        self.win = win
        self.setObjectName("logs_view")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAutoFillBackground(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        self.txt_search = QLineEdit(self)
        self.txt_search.setPlaceholderText(tr("logs.search_placeholder") or "Tìm kiếm theo từ khóa...")
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(lambda: self.load_logs(force=True))
        self.txt_search.textChanged.connect(self._on_search_changed)
        toolbar.addWidget(self.txt_search, stretch=1)

        self.btn_refresh = QPushButton("↻ " + (tr("full_log.btn_refresh") or "Làm mới"), self)
        self.btn_refresh.clicked.connect(lambda: self.load_logs(force=True))
        toolbar.addWidget(self.btn_refresh)

        self.btn_copy = QPushButton(tr("full_log.btn_copy") or "Sao chép", self)
        self.btn_copy.clicked.connect(self._copy_logs)
        toolbar.addWidget(self.btn_copy)

        self.btn_clear = QPushButton(tr("btn.clear_log") or "Xóa Log", self)
        self.btn_clear.setObjectName("btn_danger_outline")
        self.btn_clear.clicked.connect(self._on_clear_clicked)
        toolbar.addWidget(self.btn_clear)

        layout.addLayout(toolbar)

        self.table = QTableWidget(0, 4, self)
        self.table.setObjectName("logs_table")
        self._setup_table_headers()
        self.table.setItemDelegateForColumn(3, TokenInOutDelegate(self.table))
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(3, 280)
        hdr.setStretchLastSection(False)

        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setShowGrid(False)
        layout.addWidget(self.table, stretch=1)
        self._entries: List[Dict[str, str]] = []
        self._last_log_sig = None
        self.load_logs()

    def _setup_table_headers(self):
        labels = [
            (tr("col.time") or "Thời gian", Qt.AlignmentFlag.AlignLeft),
            (tr("col.model") or "Model", Qt.AlignmentFlag.AlignLeft),
            (tr("col.email") or "Tài khoản", Qt.AlignmentFlag.AlignLeft),
            (tr("col.tokens") or "Tokens", Qt.AlignmentFlag.AlignCenter)
        ]
        for col_idx, (text, align) in enumerate(labels):
            item = QTableWidgetItem(text)
            item.setTextAlignment(align | Qt.AlignmentFlag.AlignVCenter)
            self.table.setHorizontalHeaderItem(col_idx, item)

    def _on_search_changed(self, _text: str = ""):
        self._populate_table()
        self._search_timer.start()

    def load_logs(self, force: bool = False):
        """Query up to 100 latest structured log rows from SQLite."""
        query = self.txt_search.text().strip()
        try:
            rev = get_logs_rev()
        except Exception:
            return
        sig = (rev, query)
        if not force and sig == self._last_log_sig:
            return

        try:
            rows = fetch_logs(limit=MAX_LOGS, search=query)
        except Exception:
            return

        self._last_log_sig = sig
        loc = get_system_locale()
        entries: List[Dict[str, str]] = []
        for row in rows:
            is_req = row.get("kind") == "request" or row.get("tokens_sent") is not None
            entries.append({
                "time": format_log_timestamp(row.get("created_at"), locale=loc),
                "action": row.get("model") or row.get("action") or "Request",
                "acc": row.get("account_email") or "--",
                "tokens": format_log_tokens(
                    row.get("tokens_sent"),
                    row.get("tokens_recv"),
                    row.get("tokens_cached"),
                    include_cached=True,
                    is_request=is_req,
                ),
            })
        self._entries = entries
        self._populate_table()

    def _populate_table(self):
        p = get_palette()
        c_time, c_act, c_acc = QColor(p["text_sub"]), QColor(p["text"]), QColor(p["text_secondary"])
        c_tok_ok, c_tok_dim = QColor(p["green"]), QColor(p["text_muted"])
        query = self.txt_search.text().strip().lower()
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            for e in self._entries:
                if query and not any(query in v.lower() for v in (e["time"], e["action"], e["acc"], e["tokens"])):
                    continue
                r = self.table.rowCount()
                self.table.insertRow(r)

                it_time = QTableWidgetItem(e["time"])
                it_time.setForeground(c_time)

                it_act = QTableWidgetItem(e["action"])
                it_act.setForeground(c_act)

                it_acc = QTableWidgetItem(e["acc"])
                it_acc.setForeground(c_acc)

                it_tok = QTableWidgetItem(e["tokens"])
                it_tok.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                it_tok.setForeground(c_tok_ok if e["tokens"] not in ("-- / --", "--") else c_tok_dim)

                self.table.setItem(r, 0, it_time)
                self.table.setItem(r, 1, it_act)
                self.table.setItem(r, 2, it_acc)
                self.table.setItem(r, 3, it_tok)

            self.table.scrollToBottom()
        finally:
            self.table.setUpdatesEnabled(True)

    def _filter_table(self, query: str = ""):
        self.load_logs(force=True)

    def _copy_logs(self):
        sel_rows = sorted(set(idx.row() for idx in self.table.selectedIndexes()))
        rows_to_copy = sel_rows if sel_rows else range(self.table.rowCount())
        rows = []
        for r in rows_to_copy:
            row_text = "\t".join(self.table.item(r, c).text() if self.table.item(r, c) else "" for c in range(self.table.columnCount()))
            rows.append(row_text)
        QApplication.clipboard().setText("\n".join(rows))

    def _on_clear_clicked(self):
        msg = tr("logs.clear_confirm") or "Bạn có chắc chắn muốn xóa toàn bộ lịch sử log không?"
        res = QMessageBox.question(self, tr("btn.clear_log"), msg, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if res == QMessageBox.StandardButton.Yes:
            clear_log()
            self._last_log_sig = None
            self.load_logs(force=True)
            if self.win and hasattr(self.win, "view_dashboard"):
                panel = getattr(self.win.view_dashboard, "activity_panel", None)
                if panel:
                    panel._last_log_sig = None
                    panel._read_recent_logs()

    def refresh_theme(self):
        """Sync table text colors with active theme."""
        self._populate_table()
        self.table.viewport().update()

    def retranslate_ui(self):
        self.txt_search.setPlaceholderText(tr("logs.search_placeholder") or "Tìm kiếm theo từ khóa...")
        self.btn_refresh.setText("↻ " + (tr("full_log.btn_refresh") or "Làm mới"))
        self.btn_copy.setText(tr("full_log.btn_copy") or "Sao chép")
        self.btn_clear.setText(tr("btn.clear_log") or "Xóa Log")
        self._setup_table_headers()
