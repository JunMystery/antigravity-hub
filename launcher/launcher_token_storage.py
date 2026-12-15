# -*- coding: utf-8 -*-
"""
Module quản lý lưu trữ và tổng hợp dữ liệu Token Metrics (launcher_token_storage.py).
Lưu trữ độc lập với proxy.log, gom nhóm theo khung giờ (24h, 7D, 30D, All time).
"""

import os
import json
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional

try:
    from launcher_storage import resolve_storage_context
    import launcher_db
except ImportError:
    from launcher.launcher_storage import resolve_storage_context
    from launcher import launcher_db

_AGG_CACHE = {}


def _resolve_db() -> tuple[str, str]:
    cfg_dir, db_path, _ = resolve_storage_context()
    return cfg_dir, db_path


def get_token_metrics_path() -> str:
    """Return active SQLite database path storing token metrics."""
    _, db_path = _resolve_db()
    return db_path


def load_token_metrics(file_path: Optional[str] = None) -> Dict[str, Any]:
    """Load token metrics from SQLite (or explicit legacy JSON path if provided)."""
    if file_path and file_path.endswith(".json"):
        if os.path.exists(file_path):
            try:
                with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("lifetime", {"sent": 0, "received": 0, "cached": 0, "total": 0, "requests": 0})
                    data.setdefault("hourly", {})
                    return data
            except Exception:
                pass
        return {
            "lifetime": {"sent": 0, "received": 0, "cached": 0, "total": 0, "requests": 0},
            "hourly": {},
        }

    cfg_dir, default_db = _resolve_db()
    target_db = file_path or default_db
    target_dir = os.path.dirname(os.path.abspath(target_db)) if file_path else cfg_dir
    return launcher_db.load_raw_token_metrics(db_path=target_db, config_dir=target_dir)


def format_full_number(count: int) -> str:
    """Định dạng số token đầy đủ có dấu phẩy phân cách hàng nghìn (vd: 12,345,678,901,234)."""
    if not count or count <= 0:
        return "0"
    return f"{count:,}"

def format_token_count(count: int) -> str:
    """Định dạng số token rút gọn trực quan (vd: 1.25K, 45.8M, 1B, 1.5T, 1Q, 1Qi)."""
    if count <= 0:
        return "0"
    scales = [
        (1_000_000_000_000_000_000, "Qi"),
        (1_000_000_000_000_000, "Q"),
        (1_000_000_000_000, "T"),
        (1_000_000_000, "B"),
        (1_000_000, "M"),
        (1_000, "K"),
    ]
    for threshold, unit in scales:
        if count >= threshold:
            val = count / threshold
            formatted = f"{val:.3f}".rstrip("0").rstrip(".")
            return f"{formatted}{unit}"
    return str(count)


def get_aggregated_tokens(
    timeframe: str = "24h",
    metrics_data: Optional[Dict[str, Any]] = None,
    now_dt: Optional[datetime] = None
) -> Dict[str, Any]:
    """
    Aggregate token metrics by timeframe: '24h', '7d', '30d', 'all'.
    Uses SQL SUM queries with revision caching unless explicit metrics_data is supplied.
    """
    tf = (timeframe or "24h").lower()
    delta_map = {
        "24h": timedelta(hours=24),
        "7d": timedelta(days=7),
        "30d": timedelta(days=30),
    }

    if metrics_data is None and now_dt is None:
        cfg_dir, db_path = _resolve_db()
        rev = launcher_db.get_tokens_rev(db_path=db_path, config_dir=cfg_dir)
        minute_key = "all" if tf == "all" else int(time.time() // 60)
        cache_key = (db_path, tf, rev, minute_key)
        cached_agg = _AGG_CACHE.get((db_path, tf))
        if cached_agg and cached_agg[0] == cache_key:
            return dict(cached_agg[1])

        cutoff_iso = None
        if tf != "all":
            cutoff_dt = datetime.now(timezone.utc) - delta_map.get(tf, timedelta(hours=24))
            cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        res = launcher_db.query_token_metrics_agg(tf, cutoff_iso=cutoff_iso, db_path=db_path, config_dir=cfg_dir)
        _AGG_CACHE[(db_path, tf)] = (cache_key, res)
        return dict(res)

    data = metrics_data if metrics_data is not None else load_token_metrics()

    if tf == "all":
        life = data.get("lifetime", {})
        s = life.get("sent", 0)
        r = life.get("received", 0)
        c = life.get("cached", 0)
        t = life.get("total", s + r)
        n = life.get("requests", 0)
        ratio = round((c / (s + c) * 100), 1) if (s + c) > 0 else 0.0
        return {"sent": s, "received": r, "cached": c, "total": t, "requests": n, "cache_ratio": ratio}

    cutoff_delta = delta_map.get(tf, timedelta(hours=24))
    now = now_dt or datetime.now(timezone.utc)
    cutoff = now - cutoff_delta

    sent_total = 0
    recv_total = 0
    cached_total = 0
    total_tokens = 0
    req_count = 0

    hourly = data.get("hourly", {})
    for dt_str, bucket in hourly.items():
        try:
            # Chuẩn ISO: 2026-11-16T11:00:00Z
            clean_str = dt_str.replace("Z", "+00:00")
            b_dt = datetime.fromisoformat(clean_str)
            if b_dt.tzinfo is None:
                b_dt = b_dt.replace(tzinfo=timezone.utc)
            if b_dt >= cutoff:
                sent_total += bucket.get("s", 0)
                recv_total += bucket.get("r", 0)
                cached_total += bucket.get("c", 0)
                total_tokens += bucket.get("t", bucket.get("s", 0) + bucket.get("r", 0))
                req_count += bucket.get("n", 0)
        except Exception:
            continue

    ratio = round((cached_total / (sent_total + cached_total) * 100), 1) if (sent_total + cached_total) > 0 else 0.0
    return {
        "sent": sent_total, "received": recv_total, "cached": cached_total,
        "total": total_tokens, "requests": req_count, "cache_ratio": ratio
    }
