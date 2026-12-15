# -*- coding: utf-8 -*-
"""
Full Activity Log dialog (launcher_full_log_dialog.py).
Provides instant debounced search, refresh, and copy across SQLite activity logs.
"""

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLineEdit, QPushButton,
    QPlainTextEdit, QLabel, QApplication
)
from PyQt6.QtGui import QFont
from PyQt6.QtCore import QTimer

from launcher_i18n import tr
from launcher_log_manager import (
    fetch_logs, count_logs, get_system_locale, format_log_timestamp, format_log_tokens
)


class FullLogDialog(QDialog):
    """Standalone modal dialog displaying recent SQLite activity logs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("dialog.full_log_title"))
        self.resize(800, 560)
        self.setMinimumSize(600, 400)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        self.txt_search = QLineEdit(self)
        self.txt_search.setPlaceholderText(tr("full_log.search_placeholder"))
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self.load_logs)
        self.txt_search.textChanged.connect(lambda _: self._search_timer.start())
        toolbar.addWidget(self.txt_search, stretch=1)

        self.btn_refresh = QPushButton("↻ " + tr("full_log.btn_refresh"), self)
        self.btn_refresh.clicked.connect(self.load_logs)
        toolbar.addWidget(self.btn_refresh)

        self._copy_default_text = tr("full_log.btn_copy")
        self.btn_copy = QPushButton(self._copy_default_text, self)
        self.btn_copy.clicked.connect(self._copy_all)
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(2000)
        self._copy_reset_timer.timeout.connect(lambda: self.btn_copy.setText(self._copy_default_text))
        toolbar.addWidget(self.btn_copy)

        layout.addLayout(toolbar)

        self.log_viewer = QPlainTextEdit(self)
        self.log_viewer.setReadOnly(True)
        mono_font = QFont("Monospace", 9)
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self.log_viewer.setFont(mono_font)
        layout.addWidget(self.log_viewer, stretch=1)

        footer = QHBoxLayout()
        self.lbl_status = QLabel("", self)
        self.lbl_status.setObjectName("lbl_muted")
        footer.addWidget(self.lbl_status)
        footer.addStretch()

        self.btn_close = QPushButton(tr("btn.close"), self)
        self.btn_close.clicked.connect(self.accept)
        footer.addWidget(self.btn_close)

        layout.addLayout(footer)

        self._all_lines = []
        self.load_logs()

    def load_logs(self, query_override: str = None):
        """Query up to 500 latest log rows from SQLite and display formatted timestamps."""
        raw_query = query_override if query_override is not None else (
            self.txt_search.text() if hasattr(self, "txt_search") else ""
        )
        query = (raw_query or "").strip()
        try:
            rows = fetch_logs(limit=500, search=query)
            total_rows, db_bytes = count_logs()
            if not rows and total_rows == 0:
                self.log_viewer.setPlainText(tr("full_log.empty"))
                self.lbl_status.setText(tr("full_log.status_zero"))
                return
            loc = get_system_locale()
            lines = []
            for row in rows:
                ts = format_log_timestamp(row.get("created_at"), locale=loc)
                tag = row.get("tag") or "GENERAL"
                subject = row.get("model") or row.get("action") or row.get("kind") or "Event"
                acc = row.get("account_email") or "--"
                is_req = row.get("kind") == "request" or row.get("tokens_sent") is not None
                tok = format_log_tokens(row.get("tokens_sent"), row.get("tokens_recv"), row.get("tokens_cached"), include_cached=True, is_request=is_req)
                lines.append(f"[{ts}] [{tag}] {subject} | {acc} | {tok}\n")
            self._all_lines = lines
            self.log_viewer.setPlainText("".join(lines))
            self.log_viewer.verticalScrollBar().setValue(self.log_viewer.verticalScrollBar().maximum())
            sz_kb = round(db_bytes / 1024, 1)
            self.lbl_status.setText(tr("full_log.status_fmt", shown=len(lines), total=total_rows, size_kb=sz_kb))
        except Exception as e:
            self.log_viewer.setPlainText(tr("full_log.read_error", error=str(e)))

    def _filter_logs(self, query: str = ""):
        if hasattr(self, "txt_search") and self.txt_search.text() != (query or ""):
            self.txt_search.blockSignals(True)
            self.txt_search.setText(query or "")
            self.txt_search.blockSignals(False)
        self.load_logs(query_override=query or "")

    def _copy_all(self):
        """Sao chép nội dung log đang hiển thị vào clipboard."""
        text = self.log_viewer.toPlainText()
        if text:
            QApplication.clipboard().setText(text)
            self.btn_copy.setText(tr("full_log.copied"))
            self._copy_reset_timer.start()
