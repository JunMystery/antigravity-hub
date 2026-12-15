# -*- coding: utf-8 -*-
"""
Log management, retention pruning, formatting, and SQLite query helpers for Antigravity Launcher.
"""

from datetime import datetime
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from PyQt6.QtCore import QDateTime, QLocale
except ImportError:
    QDateTime = None
    QLocale = None

try:
    from launcher_storage import CONFIG_DIR, DB_FILE, load_data, save_data, resolve_storage_context
    import launcher_db
except ImportError:
    from launcher.launcher_storage import CONFIG_DIR, DB_FILE, load_data, save_data, resolve_storage_context
    from launcher import launcher_db

DEFAULT_RETENTION_DAYS = 30
MAX_LOG_ROWS = launcher_db.MAX_LOG_ROWS
LOG_FILE = DB_FILE
_DEFAULT_LOG_FILE = LOG_FILE
_DEFAULT_DB_FILE = DB_FILE
LOGS_DIR = os.path.join(CONFIG_DIR, "logs")

LOG_ENTRY_PATTERN = re.compile(
    r"(?:\[(?P<ts>[^\]]+)\]\s+)?\[ROUND-ROBIN #(?P<req>\d+)\]\s+(?P<tag>\[MAIN\]|\[SUBAGENT\])\s+(?P<details>.*)",
    re.IGNORECASE,
)


def _resolve_log_db() -> Tuple[str, str]:
    if DB_FILE != _DEFAULT_DB_FILE:
        return os.path.dirname(os.path.abspath(DB_FILE)) or CONFIG_DIR, DB_FILE
    if LOG_FILE != _DEFAULT_LOG_FILE:
        cfg_dir = os.path.dirname(os.path.abspath(LOG_FILE)) or CONFIG_DIR
        db_target = LOG_FILE if LOG_FILE.endswith(".db") else os.path.join(cfg_dir, "antigravity.db")
        return cfg_dir, db_target
    cfg_dir, db_target, _ = resolve_storage_context()
    return cfg_dir, db_target


def get_log_path() -> str:
    """Return the active SQLite database path storing structured logs."""
    _, db_target = _resolve_log_db()
    return db_target


_TZ_TOKEN_RE = re.compile(r"('(?:[^']|'')*')|t+")


def _strip_qt_tz_tokens(fmt: str) -> str:
    """Strip unquoted Qt timezone ('t') tokens while preserving quoted literals."""
    if not fmt:
        return ""
    stripped = _TZ_TOKEN_RE.sub(lambda m: m.group(1) or "", fmt)
    return re.sub(r"[ \t\u00a0\u202f]{2,}", " ", stripped).strip(" ,")


def _normalize_ws(text: str) -> str:
    """Normalize CLDR narrow/non-breaking spaces to regular ASCII spaces."""
    return text.replace("\u202f", " ").replace("\xa0", " ").strip()


def get_system_locale():
    """Return the current OS regional QLocale, or None when PyQt6 is unavailable."""
    return QLocale.system() if QLocale is not None else None


def _format_time_part(ms: float, locale=None) -> str:
    loc = locale if locale is not None else get_system_locale()
    qdt = QDateTime.fromMSecsSinceEpoch(int(round(ms))) if QDateTime is not None else None
    if loc is not None and qdt is not None:
        time_fmt = _strip_qt_tz_tokens(loc.timeFormat(QLocale.FormatType.LongFormat))
        if not time_fmt:
            time_fmt = _strip_qt_tz_tokens(loc.timeFormat(QLocale.FormatType.ShortFormat))
        rendered = loc.toString(qdt.time(), time_fmt) if time_fmt else loc.toString(qdt.time(), QLocale.FormatType.LongFormat)
        return _normalize_ws(rendered)
    return datetime.fromtimestamp(float(ms) / 1000.0).strftime("%X")


def format_system_time(ts_or_ms: Optional[float] = None, locale=None) -> str:
    """Format a timestamp (seconds or ms; defaults to now) in OS Long Time without timezone suffix."""
    try:
        if ts_or_ms is None:
            ms = time.time() * 1000.0
        else:
            val = float(ts_or_ms)
            ms = val * 1000.0 if abs(val) < 1e11 else val
        return _format_time_part(ms, locale=locale)
    except Exception:
        return "--:--:--"


def format_log_timestamp(
    created_at_ms: Optional[int],
    include_year: bool = True,
    locale=None,
) -> str:
    """Format UTC epoch milliseconds using OS Short Date + Long Time (timezone suffix stripped)."""
    if not created_at_ms:
        return "---- --:--:--" if include_year else "--:--:--"
    try:
        ms = float(created_at_ms)
        loc = locale if locale is not None else get_system_locale()
        qdt = QDateTime.fromMSecsSinceEpoch(int(round(ms))) if QDateTime is not None else None
        if loc is not None and qdt is not None:
            date_str = _normalize_ws(loc.toString(qdt.date(), QLocale.FormatType.ShortFormat))
            time_str = _format_time_part(ms, locale=loc)
            return f"{date_str} {time_str}".strip()
        return datetime.fromtimestamp(ms / 1000.0).strftime("%x %X")
    except Exception:
        return "---- --:--:--" if include_year else "--:--:--"


def format_log_tokens(
    sent: Optional[int],
    recv: Optional[int],
    cached: Optional[int] = 0,
    include_cached: bool = True,
    is_request: bool = True,
) -> str:
    """Format integer token metrics into 'In / Out (+Cached)' display text."""
    if sent is not None and recv is not None:
        base = f"{int(sent):,} / {int(recv):,}"
        if include_cached and cached and int(cached) > 0:
            base += f" (+{int(cached):,})"
        return base
    return "-- / --" if is_request else "--"


def get_logs_rev() -> str:
    cfg_dir, db_target = _resolve_log_db()
    return launcher_db.get_logs_rev(db_path=db_target, config_dir=cfg_dir)


def insert_log(
    kind: str = "system",
    tag: str = "GENERAL",
    req_num: Optional[int] = None,
    action: str = "",
    model: str = "",
    account_email: str = "",
    tokens_sent: Optional[int] = None,
    tokens_recv: Optional[int] = None,
    tokens_cached: Optional[int] = None,
    details: str = "",
    created_at: Optional[int] = None,
) -> int:
    cfg_dir, db_target = _resolve_log_db()
    return launcher_db.insert_log_entry(
        kind=kind,
        tag=tag,
        req_num=req_num,
        action=action,
        model=model,
        account_email=account_email,
        tokens_sent=tokens_sent,
        tokens_recv=tokens_recv,
        tokens_cached=tokens_cached,
        details=details,
        created_at=created_at,
        db_path=db_target,
        config_dir=cfg_dir,
    )


def fetch_logs(limit: int = 100, search: str = "", kinds: Optional[Tuple[str, ...]] = None) -> List[Dict[str, Any]]:
    cfg_dir, db_target = _resolve_log_db()
    ts_formatter = None
    if (search or "").strip():
        loc = get_system_locale()
        ts_formatter = lambda ms: format_log_timestamp(ms, locale=loc)
    return launcher_db.query_logs(
        limit=limit,
        search=search,
        kinds=kinds,
        db_path=db_target,
        config_dir=cfg_dir,
        ts_formatter=ts_formatter,
    )


def fetch_recent_requests(limit: int = 50) -> List[Dict[str, Any]]:
    cfg_dir, db_target = _resolve_log_db()
    return launcher_db.query_logs(limit=limit, kinds=("request",), db_path=db_target, config_dir=cfg_dir)


def fetch_distinct_models(limit: int = 200) -> List[str]:
    cfg_dir, db_target = _resolve_log_db()
    return launcher_db.query_distinct_models(limit=limit, db_path=db_target, config_dir=cfg_dir)


def count_logs() -> Tuple[int, int]:
    cfg_dir, db_target = _resolve_log_db()
    return launcher_db.count_logs(db_path=db_target, config_dir=cfg_dir)


def read_tail_lines(
    file_path: str,
    max_lines: int = 2000,
    max_bytes: int = 1024 * 1024,
    chunk_size: int = 16384,
) -> List[str]:
    """Read up to max_lines from the tail of a legacy text file."""
    if not file_path or max_lines <= 0 or not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            if pos <= 0:
                return []
            chunks = []
            bytes_read = 0
            newline_count = 0
            while pos > 0 and bytes_read < max_bytes and newline_count <= max_lines:
                step = min(chunk_size, pos, max_bytes - bytes_read)
                pos -= step
                f.seek(pos, os.SEEK_SET)
                buf = f.read(step)
                chunks.append(buf)
                bytes_read += len(buf)
                newline_count += buf.count(b"\n")
        raw = b"".join(reversed(chunks)).decode("utf-8", errors="ignore")
        return raw.splitlines()[-max_lines:]
    except Exception:
        return []


def clear_log() -> bool:
    """Clear all rows in the SQLite logs table and reclaim space via incremental vacuum."""
    try:
        cfg_dir, db_target = _resolve_log_db()
        return launcher_db.clear_all_logs(db_path=db_target, config_dir=cfg_dir)
    except Exception:
        return False


def get_retention_days() -> int:
    data = load_data()
    return int(data.get("settings", {}).get("log_retention_days", DEFAULT_RETENTION_DAYS))


def set_retention_days(days: int) -> None:
    data = load_data()
    data.setdefault("settings", {})["log_retention_days"] = int(days)
    save_data(data)


def prune_logs(retention_days: int = None, max_rows: int = MAX_LOG_ROWS) -> int:
    """Prune SQLite log rows older than retention_days or exceeding max_rows, plus any legacy files."""
    if retention_days is None:
        retention_days = get_retention_days()

    cfg_dir, db_target = _resolve_log_db()
    pruned_count = launcher_db.prune_old_logs(
        retention_days=retention_days,
        max_rows=max_rows,
        db_path=db_target,
        config_dir=cfg_dir,
    )

    cutoff_ts = time.time() - (retention_days * 86400)
    if os.path.isdir(LOGS_DIR):
        for entry in os.scandir(LOGS_DIR):
            if entry.is_file() and entry.name.startswith("proxy") and entry.name.endswith(".log"):
                try:
                    if entry.stat().st_mtime < cutoff_ts:
                        os.remove(entry.path)
                        pruned_count += 1
                except OSError:
                    pass

    return pruned_count


def parse_log_lines(lines: List[str]) -> List[Dict[str, Any]]:
    """Parse structured fields from legacy log lines."""
    parsed: List[Dict[str, Any]] = []
    for line in lines:
        cleaned = line.strip()
        if not cleaned:
            continue

        match = LOG_ENTRY_PATTERN.search(cleaned)
        if match:
            req_num = int(match.group("req")) if match.group("req") else None
            raw_tag = match.group("tag").upper()
            tag = "SUBAGENT" if "SUBAGENT" in raw_tag else "MAIN"
            details = match.group("details").strip()
            ts = match.group("ts") or time.strftime("%Y-%m-%d %H:%M:%S")
            parsed.append({"req": req_num, "tag": tag, "details": details, "timestamp": ts, "raw": cleaned})
        elif "[SUBAGENT]" in cleaned.upper():
            parsed.append({"req": None, "tag": "SUBAGENT", "details": cleaned, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "raw": cleaned})
        elif "[MAIN]" in cleaned.upper():
            parsed.append({"req": None, "tag": "MAIN", "details": cleaned, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "raw": cleaned})
        else:
            parsed.append({"req": None, "tag": "GENERAL", "details": cleaned, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "raw": cleaned})
    return parsed
