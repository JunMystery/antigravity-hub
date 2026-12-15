# -*- coding: utf-8 -*-
"""
Shared WAL-mode SQLite storage layer for Antigravity Launcher.
Stores durable user data (accounts, profiles, settings, token metrics,
rotator state) and structured logs in antigravity.db.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import shutil
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from launcher_paths import CONFIG_DIR, DB_FILE, ACCOUNTS_FILE, PROFILES_FILE
except ImportError:
    from launcher.launcher_paths import CONFIG_DIR, DB_FILE, ACCOUNTS_FILE, PROFILES_FILE

SCHEMA_VERSION = "1"
MAX_LOG_ROWS = 10000

_UPSERT_ACCOUNT_SQL = """
    INSERT INTO accounts
        (id, email, name, access_token, refresh_token, expires_at, project_id, extra_json, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(email) DO UPDATE SET
        id = excluded.id,
        name = excluded.name,
        access_token = excluded.access_token,
        refresh_token = excluded.refresh_token,
        expires_at = excluded.expires_at,
        project_id = excluded.project_id,
        extra_json = excluded.extra_json,
        updated_at = excluded.updated_at
"""
_REPLACE_PROFILE_SQL = """
    INSERT OR REPLACE INTO profiles (
        id, email, name, sort_order, enabled, data_dir, created_at,
        quota_5h_val, quota_5h, quota_5h_valid, quota_5h_reset,
        quota_weekly_val, quota_weekly, quota_weekly_valid, quota_weekly_reset,
        quota_timestamp, extra_json, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_ACCOUNT_COLS = ("id", "email", "name", "accessToken", "refreshToken", "expiresAt", "projectId")
_PROFILE_COLS = (
    "id", "email", "name", "order", "enabled", "data_dir", "created_at",
    "quota_5h_val", "quota_5h", "quota_5h_valid", "quota_5h_reset",
    "quota_weekly_val", "quota_weekly", "quota_weekly_valid", "quota_weekly_reset",
    "quota_timestamp"
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load_json_with_fallback(primary_path: Optional[str]) -> Optional[dict]:
    if not primary_path:
        return None
    for candidate in (primary_path, f"{primary_path}.bak"):
        if os.path.exists(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    parsed = json.load(f)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    return None


def _ensure_schema(conn: sqlite3.Connection, is_fresh_db: bool) -> None:
    conn.execute("PRAGMA busy_timeout = 5000")
    if is_fresh_db:
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -2000")
    conn.execute("PRAGMA temp_store = FILE")
    conn.execute("PRAGMA mmap_size = 0")
    conn.execute("PRAGMA foreign_keys = ON")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS accounts (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            name TEXT NOT NULL DEFAULT '',
            access_token TEXT NOT NULL DEFAULT '',
            refresh_token TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT 'aicode-consumers',
            extra_json TEXT NOT NULL DEFAULT '{}',
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS profiles (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
            name TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            data_dir TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            quota_5h_val INTEGER NOT NULL DEFAULT 0,
            quota_5h TEXT NOT NULL DEFAULT '--',
            quota_5h_valid INTEGER NOT NULL DEFAULT 0,
            quota_5h_reset TEXT NOT NULL DEFAULT '',
            quota_weekly_val INTEGER NOT NULL DEFAULT 0,
            quota_weekly TEXT NOT NULL DEFAULT '--',
            quota_weekly_valid INTEGER NOT NULL DEFAULT 0,
            quota_weekly_reset TEXT NOT NULL DEFAULT '',
            quota_timestamp INTEGER NOT NULL DEFAULT 0,
            extra_json TEXT NOT NULL DEFAULT '{}',
            updated_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_profiles_order ON profiles(sort_order ASC, id ASC);

        CREATE TABLE IF NOT EXISTS token_metrics_lifetime (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            sent INTEGER NOT NULL DEFAULT 0,
            received INTEGER NOT NULL DEFAULT 0,
            cached INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0,
            requests INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        );

        INSERT OR IGNORE INTO token_metrics_lifetime
            (id, sent, received, cached, total, requests, updated_at)
        VALUES (1, 0, 0, 0, 0, 0, 0);

        CREATE TABLE IF NOT EXISTS token_metrics_hourly (
            bucket_hour TEXT PRIMARY KEY,
            sent INTEGER NOT NULL DEFAULT 0,
            received INTEGER NOT NULL DEFAULT 0,
            cached INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0,
            requests INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS rotator_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state_json TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'system',
            tag TEXT NOT NULL DEFAULT 'GENERAL',
            req_num INTEGER,
            action TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            account_email TEXT NOT NULL DEFAULT '',
            tokens_sent INTEGER,
            tokens_recv INTEGER,
            tokens_cached INTEGER,
            details TEXT NOT NULL DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_logs_created_at ON logs(created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_logs_kind_created ON logs(kind, created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_logs_model ON logs(model) WHERE model != '';
        """
    )


def _get_meta_conn(conn: sqlite3.Connection, key: str, default: str = "0") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row else default


def _set_meta_conn(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def _bump_rev_conn(conn: sqlite3.Connection, key: str) -> int:
    cur = _get_meta_conn(conn, key, "0")
    try:
        nxt = int(cur) + 1
    except ValueError:
        nxt = 1
    _set_meta_conn(conn, key, str(nxt))
    return nxt


def _account_row_from_dict(acc: dict, now_ms: int) -> Tuple[Any, ...]:
    email = str(acc.get("email") or acc.get("name") or "").strip()
    acc_id = str(acc.get("id") or email or f"acc_{now_ms}").strip()
    extra = {k: v for k, v in acc.items() if k not in _ACCOUNT_COLS}
    return (
        acc_id,
        email or acc_id,
        str(acc.get("name") or email or ""),
        str(acc.get("accessToken") or ""),
        str(acc.get("refreshToken") or ""),
        str(acc.get("expiresAt") or ""),
        str(acc.get("projectId") or "aicode-consumers"),
        json.dumps(extra, ensure_ascii=False),
        now_ms,
    )


def _account_dict_from_row(row: sqlite3.Row) -> dict:
    extra = {}
    if row["extra_json"]:
        try:
            loaded = json.loads(row["extra_json"])
            if isinstance(loaded, dict):
                extra = loaded
        except Exception:
            extra = {}
    out = dict(extra)
    out.update({
        "id": row["id"],
        "email": row["email"],
        "name": row["name"] or row["email"],
        "accessToken": row["access_token"],
        "refreshToken": row["refresh_token"],
        "expiresAt": row["expires_at"],
        "projectId": row["project_id"] or "aicode-consumers",
    })
    return out


def _profile_row_from_dict(prof: dict, idx: int, now_ms: int) -> Tuple[Any, ...]:
    email = str(prof.get("email") or prof.get("name") or "").strip()
    prof_id = str(prof.get("id") or email or f"prof_{idx + 1}").strip()
    extra = {k: v for k, v in prof.items() if k not in _PROFILE_COLS}
    raw_order = prof.get("order")
    sort_order = raw_order if isinstance(raw_order, int) else (idx + 1)
    return (
        prof_id,
        email,
        str(prof.get("name") or email or ""),
        int(sort_order),
        1 if prof.get("enabled", True) is not False else 0,
        str(prof.get("data_dir") or ""),
        str(prof.get("created_at") or ""),
        int(prof.get("quota_5h_val") or 0),
        str(prof.get("quota_5h") or "--"),
        1 if prof.get("quota_5h_valid") else 0,
        str(prof.get("quota_5h_reset") or ""),
        int(prof.get("quota_weekly_val") or 0),
        str(prof.get("quota_weekly") or "--"),
        1 if prof.get("quota_weekly_valid") else 0,
        str(prof.get("quota_weekly_reset") or ""),
        int(prof.get("quota_timestamp") or 0),
        json.dumps(extra, ensure_ascii=False),
        now_ms,
    )


def _profile_dict_from_row(row: sqlite3.Row) -> dict:
    extra = {}
    if row["extra_json"]:
        try:
            loaded = json.loads(row["extra_json"])
            if isinstance(loaded, dict):
                extra = loaded
        except Exception:
            extra = {}
    out = dict(extra)
    out.update({
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "order": row["sort_order"],
        "enabled": bool(row["enabled"]),
        "data_dir": row["data_dir"],
        "created_at": row["created_at"],
        "quota_5h_val": row["quota_5h_val"],
        "quota_5h": row["quota_5h"],
        "quota_5h_valid": bool(row["quota_5h_valid"]),
        "quota_5h_reset": row["quota_5h_reset"],
        "quota_weekly_val": row["quota_weekly_val"],
        "quota_weekly": row["quota_weekly"],
        "quota_weekly_valid": bool(row["quota_weekly_valid"]),
        "quota_weekly_reset": row["quota_weekly_reset"],
        "quota_timestamp": row["quota_timestamp"],
    })
    return out


def _archive_legacy_files(config_dir: str, legacy_paths: Dict[str, Optional[str]]) -> None:
    candidates = []
    for key in ("accounts", "profiles", "token_metrics", "rotator_state"):
        p = legacy_paths.get(key)
        if p:
            candidates.append(p)
            candidates.append(f"{p}.bak")
            candidates.append(f"{p}.tmp")
    backup_dir = os.path.join(config_dir, "legacy_json_backup")
    moved_any = False
    for src in candidates:
        if src and os.path.exists(src):
            try:
                if not moved_any:
                    os.makedirs(backup_dir, exist_ok=True)
                    moved_any = True
                dst = os.path.join(backup_dir, os.path.basename(src))
                if os.path.exists(dst):
                    dst = f"{dst}.{int(time.time())}"
                shutil.move(src, dst)
            except OSError:
                pass

    proxy_log = os.path.join(config_dir, "proxy.log")
    if os.path.exists(proxy_log):
        try:
            os.remove(proxy_log)
        except OSError:
            pass


def _migrate_accounts_rows(conn: sqlite3.Connection, acc_data: Optional[dict], now_ms: int) -> None:
    if not acc_data or not isinstance(acc_data.get("accounts"), list):
        return
    if conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] != 0:
        return
    for acc in acc_data["accounts"]:
        if isinstance(acc, dict) and (acc.get("email") or acc.get("name") or acc.get("id")):
            conn.execute(_UPSERT_ACCOUNT_SQL, _account_row_from_dict(acc, now_ms))


def _migrate_profiles_and_settings(conn: sqlite3.Connection, prof_data: Optional[dict], now_ms: int) -> None:
    if not prof_data:
        return
    raw_settings = prof_data.get("settings")
    if isinstance(raw_settings, dict) and conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0:
        for k, v in raw_settings.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                (str(k), json.dumps(v, ensure_ascii=False), now_ms),
            )
    raw_profiles = prof_data.get("profiles")
    if isinstance(raw_profiles, list) and conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 0:
        for idx, prof in enumerate(raw_profiles):
            if isinstance(prof, dict):
                conn.execute(_REPLACE_PROFILE_SQL, _profile_row_from_dict(prof, idx, now_ms))


def _migrate_metrics_and_state(
    conn: sqlite3.Connection,
    tm_data: Optional[dict],
    rs_data: Optional[dict],
    now_ms: int,
) -> None:
    if tm_data:
        life = tm_data.get("lifetime") or {}
        cur_life = conn.execute(
            "SELECT requests, total, sent FROM token_metrics_lifetime WHERE id = 1"
        ).fetchone()
        if cur_life and cur_life[0] == 0 and cur_life[1] == 0 and cur_life[2] == 0:
            conn.execute(
                """
                UPDATE token_metrics_lifetime
                SET sent = ?, received = ?, cached = ?, total = ?, requests = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    int(life.get("sent") or 0),
                    int(life.get("received") or 0),
                    int(life.get("cached") or 0),
                    int(life.get("total") or 0),
                    int(life.get("requests") or 0),
                    now_ms,
                ),
            )
        hourly = tm_data.get("hourly") or {}
        if isinstance(hourly, dict) and conn.execute("SELECT COUNT(*) FROM token_metrics_hourly").fetchone()[0] == 0:
            for bucket_hour, bucket in hourly.items():
                if isinstance(bucket, dict) and bucket_hour:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO token_metrics_hourly
                            (bucket_hour, sent, received, cached, total, requests)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(bucket_hour),
                            int(bucket.get("s") or 0),
                            int(bucket.get("r") or 0),
                            int(bucket.get("c") or 0),
                            int(bucket.get("t") or 0),
                            int(bucket.get("n") or 0),
                        ),
                    )
    if rs_data:
        conn.execute(
            "INSERT OR IGNORE INTO rotator_state (id, state_json, updated_at) VALUES (1, ?, ?)",
            (json.dumps(rs_data, ensure_ascii=False), now_ms),
        )


def _migrate_legacy_json(
    conn: sqlite3.Connection,
    config_dir: str,
    legacy_paths: Optional[Dict[str, Optional[str]]] = None,
) -> None:
    if _get_meta_conn(conn, "json_migrated", "0") == "1":
        return

    paths = {
        "accounts": os.path.join(config_dir, "accounts.json"),
        "profiles": os.path.join(config_dir, "profiles.json"),
        "token_metrics": os.path.join(config_dir, "token_metrics.json"),
        "rotator_state": os.path.join(config_dir, "rotator_state.json"),
    }
    if legacy_paths:
        for k, v in legacy_paths.items():
            if v:
                paths[k] = v

    acc_data = _load_json_with_fallback(paths["accounts"])
    prof_data = _load_json_with_fallback(paths["profiles"])
    tm_data = _load_json_with_fallback(paths["token_metrics"])
    rs_data = _load_json_with_fallback(paths["rotator_state"])

    now_ms = _now_ms()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _get_meta_conn(conn, "json_migrated", "0") == "1":
            conn.rollback()
            return

        _migrate_accounts_rows(conn, acc_data, now_ms)
        _migrate_profiles_and_settings(conn, prof_data, now_ms)
        _migrate_metrics_and_state(conn, tm_data, rs_data, now_ms)

        _set_meta_conn(conn, "schema_version", SCHEMA_VERSION)
        _set_meta_conn(conn, "json_migrated", "1")
        _set_meta_conn(conn, "logs_rev", "1")
        _set_meta_conn(conn, "config_rev", "1")
        _set_meta_conn(conn, "tokens_rev", "1")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    _archive_legacy_files(config_dir, paths)


_INITIALIZED_DBS: Dict[str, tuple] = {}
_INIT_LOCK = threading.Lock()


def _apply_runtime_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -2000")
    conn.execute("PRAGMA temp_store = FILE")
    conn.execute("PRAGMA mmap_size = 0")
    conn.execute("PRAGMA foreign_keys = ON")


@contextmanager
def connect_db(
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
    legacy_paths: Optional[Dict[str, Optional[str]]] = None,
):
    """Open a short-lived SQLite connection with low-RAM WAL pragmas and auto-migration."""
    target_db = db_path or DB_FILE
    abs_db = os.path.abspath(target_db)
    resolved_cfg_dir = config_dir or os.path.dirname(abs_db) or CONFIG_DIR
    os.makedirs(resolved_cfg_dir, exist_ok=True)
    is_fresh_db = not os.path.exists(abs_db) or os.path.getsize(abs_db) == 0
    file_id = None
    if not is_fresh_db:
        try:
            st = os.stat(abs_db)
            file_id = (st.st_dev, st.st_ino)
        except OSError:
            is_fresh_db = True

    with _INIT_LOCK:
        if is_fresh_db or _INITIALIZED_DBS.get(abs_db) != file_id:
            _INITIALIZED_DBS.pop(abs_db, None)
        needs_init = is_fresh_db or (abs_db not in _INITIALIZED_DBS)

    conn = sqlite3.connect(abs_db, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        if needs_init:
            _ensure_schema(conn, is_fresh_db)
            _migrate_legacy_json(conn, resolved_cfg_dir, legacy_paths=legacy_paths)
            try:
                st = os.stat(abs_db)
                if st.st_size > 0:
                    with _INIT_LOCK:
                        _INITIALIZED_DBS[abs_db] = (st.st_dev, st.st_ino)
            except OSError:
                pass
        else:
            _apply_runtime_pragmas(conn)
        yield conn
    except sqlite3.OperationalError:
        with _INIT_LOCK:
            _INITIALIZED_DBS.pop(abs_db, None)
        raise
    finally:
        conn.close()


def get_meta(key: str, default: str = "0", db_path: Optional[str] = None, config_dir: Optional[str] = None) -> str:
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        return _get_meta_conn(conn, key, default)


def load_settings(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> dict:
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        out = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value_json"])
            except Exception:
                continue
        return out


def load_app_data(
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
    legacy_paths: Optional[Dict[str, Optional[str]]] = None,
) -> dict:
    with connect_db(db_path=db_path, config_dir=config_dir, legacy_paths=legacy_paths) as conn:
        settings = {}
        for row in conn.execute("SELECT key, value_json FROM settings").fetchall():
            try:
                settings[row["key"]] = json.loads(row["value_json"])
            except Exception:
                continue
        prof_rows = conn.execute(
            "SELECT * FROM profiles ORDER BY sort_order ASC, id ASC"
        ).fetchall()
        profiles = [_profile_dict_from_row(r) for r in prof_rows]
        return {"settings": settings, "profiles": profiles}


def save_app_data(
    data: dict,
    allow_empty_profiles: bool = False,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
    legacy_paths: Optional[Dict[str, Optional[str]]] = None,
) -> None:
    if not isinstance(data, dict):
        return
    now_ms = _now_ms()
    incoming_settings = dict(data.get("settings") or {})
    incoming_profiles = data.get("profiles")

    with connect_db(db_path=db_path, config_dir=config_dir, legacy_paths=legacy_paths) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if "model_rules" not in incoming_settings:
                existing_rules_row = conn.execute(
                    "SELECT value_json FROM settings WHERE key = 'model_rules'"
                ).fetchone()
                if existing_rules_row:
                    try:
                        parsed_rules = json.loads(existing_rules_row["value_json"])
                        if parsed_rules:
                            incoming_settings["model_rules"] = parsed_rules
                    except Exception:
                        pass

            for k, v in incoming_settings.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (str(k), json.dumps(v, ensure_ascii=False), now_ms),
                )

            should_replace_profiles = isinstance(incoming_profiles, list) and (
                len(incoming_profiles) > 0 or allow_empty_profiles
            )
            if should_replace_profiles:
                conn.execute("DELETE FROM profiles")
                for idx, prof in enumerate(incoming_profiles):
                    if isinstance(prof, dict):
                        conn.execute(_REPLACE_PROFILE_SQL, _profile_row_from_dict(prof, idx, now_ms))

            _bump_rev_conn(conn, "config_rev")
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def update_settings_fields(
    updates: dict,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> None:
    if not updates:
        return
    now_ms = _now_ms()
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for k, v in updates.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (str(k), json.dumps(v, ensure_ascii=False), now_ms),
                )
            _bump_rev_conn(conn, "config_rev")
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def load_all_accounts(
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
    legacy_paths: Optional[Dict[str, Optional[str]]] = None,
) -> List[dict]:
    with connect_db(db_path=db_path, config_dir=config_dir, legacy_paths=legacy_paths) as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY rowid ASC").fetchall()
        return [_account_dict_from_row(r) for r in rows]


def save_all_accounts(
    accounts: list,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
    legacy_paths: Optional[Dict[str, Optional[str]]] = None,
) -> None:
    now_ms = _now_ms()
    with connect_db(db_path=db_path, config_dir=config_dir, legacy_paths=legacy_paths) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM accounts")
            for acc in (accounts or []):
                if isinstance(acc, dict) and (acc.get("email") or acc.get("name") or acc.get("id")):
                    conn.execute(_UPSERT_ACCOUNT_SQL, _account_row_from_dict(acc, now_ms))
            _bump_rev_conn(conn, "config_rev")
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def load_rotator_state(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> Optional[dict]:
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        row = conn.execute("SELECT state_json FROM rotator_state WHERE id = 1").fetchone()
        if not row:
            return None
        try:
            parsed = json.loads(row["state_json"])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None


def get_tokens_rev(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> str:
    return get_meta("tokens_rev", "0", db_path=db_path, config_dir=config_dir)


def load_raw_token_metrics(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> Dict[str, Any]:
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        life_row = conn.execute(
            "SELECT sent, received, cached, total, requests FROM token_metrics_lifetime WHERE id = 1"
        ).fetchone()
        lifetime = {
            "sent": int(life_row["sent"]) if life_row else 0,
            "received": int(life_row["received"]) if life_row else 0,
            "cached": int(life_row["cached"]) if life_row else 0,
            "total": int(life_row["total"]) if life_row else 0,
            "requests": int(life_row["requests"]) if life_row else 0,
        }
        hourly = {}
        for row in conn.execute(
            "SELECT bucket_hour, sent, received, cached, total, requests FROM token_metrics_hourly"
        ).fetchall():
            hourly[row["bucket_hour"]] = {
                "s": int(row["sent"]),
                "r": int(row["received"]),
                "c": int(row["cached"]),
                "t": int(row["total"]),
                "n": int(row["requests"]),
            }
        return {"lifetime": lifetime, "hourly": hourly}


def query_token_metrics_agg(
    timeframe: str = "24h",
    cutoff_iso: Optional[str] = None,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> Dict[str, Any]:
    tf = (timeframe or "24h").lower()
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        if tf == "all" or not cutoff_iso:
            row = conn.execute(
                "SELECT sent, received, cached, total, requests FROM token_metrics_lifetime WHERE id = 1"
            ).fetchone()
            s = int(row["sent"]) if row else 0
            r = int(row["received"]) if row else 0
            c = int(row["cached"]) if row else 0
            t = int(row["total"]) if row else 0
            n = int(row["requests"]) if row else 0
        else:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(sent), 0) AS sent,
                    COALESCE(SUM(received), 0) AS received,
                    COALESCE(SUM(cached), 0) AS cached,
                    COALESCE(SUM(total), 0) AS total,
                    COALESCE(SUM(requests), 0) AS requests
                FROM token_metrics_hourly
                WHERE bucket_hour >= ?
                """,
                (cutoff_iso,),
            ).fetchone()
            s = int(row["sent"])
            r = int(row["received"])
            c = int(row["cached"])
            t = int(row["total"])
            n = int(row["requests"])

        ratio = round((c / (s + c) * 100), 1) if (s + c) > 0 else 0.0
        return {"sent": s, "received": r, "cached": c, "total": t, "requests": n, "cache_ratio": ratio}


def get_logs_rev(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> str:
    return get_meta("logs_rev", "0", db_path=db_path, config_dir=config_dir)


def insert_log_entry(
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
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> int:
    ts = int(created_at) if created_at is not None else _now_ms()
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                INSERT INTO logs (
                    created_at, kind, tag, req_num, action, model, account_email,
                    tokens_sent, tokens_recv, tokens_cached, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    str(kind or "system"),
                    str(tag or "GENERAL"),
                    int(req_num) if req_num is not None else None,
                    str(action or ""),
                    str(model or ""),
                    str(account_email or ""),
                    int(tokens_sent) if tokens_sent is not None else None,
                    int(tokens_recv) if tokens_recv is not None else None,
                    int(tokens_cached) if tokens_cached is not None else None,
                    str(details or ""),
                ),
            )
            _bump_rev_conn(conn, "logs_rev")
            conn.commit()
            return int(cur.lastrowid)
        except Exception:
            conn.rollback()
            raise


def _row_to_log_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "kind": row["kind"],
        "tag": row["tag"],
        "req_num": row["req_num"],
        "action": row["action"],
        "model": row["model"],
        "account_email": row["account_email"],
        "tokens_sent": row["tokens_sent"],
        "tokens_recv": row["tokens_recv"],
        "tokens_cached": row["tokens_cached"],
        "details": row["details"],
    }


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def query_logs(
    limit: int = 100,
    search: str = "",
    kinds: Optional[Tuple[str, ...]] = None,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
    ts_formatter: Optional[Callable[[Optional[int]], str]] = None,
) -> List[Dict[str, Any]]:
    capped = max(1, min(int(limit or 100), 2000))
    clauses = []
    params: List[Any] = []

    if kinds:
        placeholders = ",".join("?" for _ in kinds)
        clauses.append(f"kind IN ({placeholders})")
        params.extend(kinds)

    q = (search or "").strip().lower()
    if q:
        like_pat = f"%{_escape_like(q)}%"
        ts_clauses = [
            "strftime('%Y-%m-%d %H:%M:%S', created_at / 1000, 'unixepoch', 'localtime') LIKE ? ESCAPE '\\'",
        ]
        search_params = [like_pat, like_pat, like_pat, like_pat, like_pat]
        if ts_formatter is not None:
            ts_clauses.append("LOWER(format_local_ts(created_at)) LIKE ? ESCAPE '\\'")
            search_params.append(like_pat)
        clauses.append(
            "("
            "LOWER(model) LIKE ? ESCAPE '\\' OR "
            "LOWER(action) LIKE ? ESCAPE '\\' OR "
            "LOWER(account_email) LIKE ? ESCAPE '\\' OR "
            "LOWER(details) LIKE ? ESCAPE '\\' OR "
            f"{' OR '.join(ts_clauses)}"
            ")"
        )
        params.extend(search_params)

    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    sql = f"SELECT * FROM logs {where_sql}ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(capped)

    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        if q and ts_formatter is not None:
            conn.create_function(
                "format_local_ts",
                1,
                lambda ms: (ts_formatter(ms) or "") if ms is not None else "",
                deterministic=True,
            )
        rows = conn.execute(sql, tuple(params)).fetchall()
    out = [_row_to_log_dict(r) for r in rows]
    out.reverse()
    return out


def query_distinct_models(limit: int = 200, db_path: Optional[str] = None, config_dir: Optional[str] = None) -> List[str]:
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        rows = conn.execute(
            """
            SELECT model FROM logs
            WHERE model != ''
            GROUP BY LOWER(model)
            ORDER BY MAX(id) DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return sorted([str(r["model"]).strip() for r in rows if r["model"]], key=str.lower)


def count_logs(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> Tuple[int, int]:
    target_db = db_path or DB_FILE
    with connect_db(db_path=target_db, config_dir=config_dir) as conn:
        cnt = int(conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0])
    size_bytes = os.path.getsize(target_db) if os.path.exists(target_db) else 0
    return cnt, size_bytes


def clear_all_logs(db_path: Optional[str] = None, config_dir: Optional[str] = None) -> bool:
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM logs")
            _bump_rev_conn(conn, "logs_rev")
            conn.commit()
        except Exception:
            conn.rollback()
            return False
        try:
            conn.execute("PRAGMA incremental_vacuum(200)")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
    return True


def prune_old_logs(
    retention_days: int = 30,
    max_rows: int = MAX_LOG_ROWS,
    db_path: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> int:
    cutoff_ms = _now_ms() - (max(1, int(retention_days)) * 86400 * 1000)
    pruned = 0
    with connect_db(db_path=db_path, config_dir=config_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur1 = conn.execute("DELETE FROM logs WHERE created_at < ?", (cutoff_ms,))
            pruned += max(0, cur1.rowcount or 0)
            if max_rows > 0:
                cur2 = conn.execute(
                    """
                    DELETE FROM logs WHERE id NOT IN (
                        SELECT id FROM logs ORDER BY created_at DESC, id DESC LIMIT ?
                    )
                    """,
                    (int(max_rows),),
                )
                pruned += max(0, cur2.rowcount or 0)
            if pruned > 0:
                _bump_rev_conn(conn, "logs_rev")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        if pruned > 0:
            try:
                conn.execute("PRAGMA incremental_vacuum(200)")
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except Exception:
                pass
    return pruned
