# -*- coding: utf-8 -*-
"""
Module quản lý lưu trữ cấu hình và dữ liệu profiles/accounts của Antigravity Launcher.
Tái xuất (re-export) các đường dẫn và hằng số từ launcher_paths để bảo đảm tính tương thích ngược.
"""

import os
import re
import json
import time
import shutil
import threading

# Re-export các đường dẫn, binary detector và hằng số cấu hình từ launcher_paths
from launcher_paths import (
    BASE_DIR, PROXY_DIR, ASSETS_DIR, ASSET_ICO, ASSET_PNG,
    CONFIG_DIR, DB_FILE, PROFILES_FILE, ACCOUNTS_FILE, PROFILES_BASE_DIR,
    APP_BINARY, IDE_BINARY, APP_ICON, ROOT_CA, PROXY_SCRIPT, PROXY_PORT,
    PID_FILE, LAUNCHED_APPS_FILE, CACHE_TTL, MANUAL_COOLDOWN,
    CLIENT_ID, CLIENT_SECRET, USER_AGENT, PROXY_PAC,
    get_config_dir, get_profiles_base_dir, find_app_binary, find_ide_binary,
    get_app_binary, get_ide_binary, find_app_icon, get_proxy_script_path,
    get_root_ca_path, get_certificate_spki_fingerprint
)
try:
    from launcher import launcher_db
except ImportError:
    import launcher_db

_DEFAULT_CONFIG_DIR = CONFIG_DIR
_DEFAULT_DB_FILE = DB_FILE
_DEFAULT_PROFILES_BASE_DIR = PROFILES_BASE_DIR


def _resolve_profiles_base_dir(cfg_dir: str) -> str:
    if PROFILES_BASE_DIR != _DEFAULT_PROFILES_BASE_DIR:
        return PROFILES_BASE_DIR
    if CONFIG_DIR != _DEFAULT_CONFIG_DIR or DB_FILE != _DEFAULT_DB_FILE:
        return os.path.join(cfg_dir, "profiles")
    return PROFILES_BASE_DIR


def resolve_storage_context() -> tuple[str, str, dict]:
    """Resolve active config directory, SQLite DB path, and legacy JSON paths (supporting test monkeypatching)."""
    cfg_dir = CONFIG_DIR
    if DB_FILE != _DEFAULT_DB_FILE:
        db_path = DB_FILE
        cfg_dir = os.path.dirname(os.path.abspath(db_path)) or cfg_dir
    elif CONFIG_DIR != _DEFAULT_CONFIG_DIR:
        db_path = os.path.join(CONFIG_DIR, "antigravity.db")
    else:
        db_path = _DEFAULT_DB_FILE
    legacy = {
        "accounts": ACCOUNTS_FILE,
        "profiles": PROFILES_FILE,
        "token_metrics": os.path.join(cfg_dir, "token_metrics.json"),
        "rotator_state": os.path.join(cfg_dir, "rotator_state.json"),
    }
    return cfg_dir, db_path, legacy

def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r'[\s_]+', '-', text)
    text = re.sub(r'[^\w\-]', '', text)
    return text or "account"

def _should_skip_bak_overwrite(cur_parsed: dict, bak_path: str) -> bool:
    """Không ghi đè .bak đã có dữ liệu tài khoản/profile bằng bản rỗng."""
    if not isinstance(cur_parsed, dict) or not os.path.exists(bak_path):
        return False
    try:
        with open(bak_path, "r", encoding="utf-8") as bf:
            bak_parsed = json.load(bf)
        if not isinstance(bak_parsed, dict):
            return False
        if len(bak_parsed.get("profiles") or []) > 0 and len(cur_parsed.get("profiles") or []) == 0:
            return True
        if len(bak_parsed.get("accounts") or []) > 0 and len(cur_parsed.get("accounts") or []) == 0:
            return True
    except Exception:
        return False
    return False


def _secure_write(path: str, content: dict) -> None:
    """Ghi JSON an toàn qua tệp tạm (atomic os.replace) và giữ bản dự phòng .bak."""
    parent_dir = os.path.dirname(os.path.abspath(path)) or CONFIG_DIR
    os.makedirs(parent_dir, exist_ok=True)
    payload = json.dumps(content, indent=2, ensure_ascii=False)
    if os.path.exists(path):
        try:
            if os.path.getsize(path) > 2:
                with open(path, "r", encoding="utf-8") as rf:
                    cur_parsed = json.load(rf)
                if not _should_skip_bak_overwrite(cur_parsed, f"{path}.bak"):
                    shutil.copy2(path, f"{path}.bak")
        except Exception:
            pass

    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    if os.name != "nt":
        try:
            os.chmod(tmp_path, 0o600)
        except Exception:
            pass
    os.replace(tmp_path, path)

def _read_json_with_backup(path: str):
    """Đọc tệp JSON; tự động khôi phục từ .bak nếu tệp chính bị hỏng hoặc thất lạc."""
    bak_path = f"{path}.bak"
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                parsed = json.load(f)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            try:
                shutil.copy2(path, f"{path}.corrupt.{int(time.time())}")
            except Exception:
                pass
    if os.path.exists(bak_path):
        try:
            with open(bak_path, "r", encoding="utf-8") as bf:
                bak_data = json.load(bf)
            if isinstance(bak_data, dict):
                _secure_write(path, bak_data)
                return bak_data
        except Exception:
            pass
    return None

def _default_profiles_data() -> dict:
    return {
        "settings": {
            "use_proxy": True,
            "round_robin_enabled": True,
            "requests_per_account": 1,
            "language": "vi",
            "log_retention_days": 30
        },
        "profiles": []
    }

def _resolve_profile_data_dir(email: str, profiles_base_dir: str = "") -> str:
    base = profiles_base_dir or PROFILES_BASE_DIR
    underscore_dir = os.path.join(base, re.sub(r"[^a-zA-Z0-9_-]", "_", email))
    if os.path.exists(underscore_dir):
        return underscore_dir
    return os.path.join(base, slugify(email))


def _rebuild_profiles_from_accounts(accounts: list, profiles_base_dir: str = "") -> list:
    """Khôi phục danh sách profile từ accounts.json khi profiles.json bị mất danh sách."""
    rebuilt = []
    seen = set()
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        email = str(acc.get("email") or acc.get("name") or "").strip()
        acc_id = str(acc.get("id") or "").strip()
        key = (acc_id.lower(), email.lower())
        if not (email or acc_id) or key in seen:
            continue
        seen.add(key)
        rebuilt.append({
            "id": acc_id or f"acc_{len(rebuilt) + 1}",
            "name": acc.get("name") or email or f"Account {len(rebuilt) + 1}",
            "email": email,
            "data_dir": _resolve_profile_data_dir(email or acc_id, profiles_base_dir=profiles_base_dir),
            "enabled": acc.get("enabled", True) is not False,
            "order": len(rebuilt) + 1
        })
    return rebuilt


def load_data() -> dict:
    cfg_dir, db_path, legacy = resolve_storage_context()
    profiles_base = _resolve_profiles_base_dir(cfg_dir)
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(profiles_base, exist_ok=True)
    data = launcher_db.load_app_data(db_path=db_path, config_dir=cfg_dir, legacy_paths=legacy)
    is_empty_settings = not data.get("settings")

    data.setdefault("settings", {})
    data["settings"].setdefault("use_proxy", True)
    data["settings"].setdefault("requests_per_account", 1)
    data["settings"].setdefault("round_robin_enabled", True)
    data["settings"].setdefault("language", "vi")
    data["settings"].setdefault("app_binary", APP_BINARY)
    data["settings"].setdefault("ide_binary", find_ide_binary())
    data["settings"].setdefault("log_retention_days", 30)

    profiles = data.get("profiles", [])
    dirty = is_empty_settings
    if not profiles:
        accs = load_accounts()
        if accs:
            profiles = _rebuild_profiles_from_accounts(accs, profiles_base_dir=profiles_base)
            data["profiles"] = profiles
            dirty = True

    for idx, p in enumerate(profiles):
        if "order" not in p or not isinstance(p["order"], int):
            p["order"] = idx + 1
    profiles.sort(key=lambda x: x.get("order", 99999))
    for idx, p in enumerate(profiles):
        p["order"] = idx + 1
    data["profiles"] = profiles
    if dirty:
        save_data(data, allow_empty_profiles=not bool(profiles))
    return data


def save_data(data: dict, allow_empty_profiles: bool = False) -> None:
    if not isinstance(data, dict):
        return
    cfg_dir, db_path, legacy = resolve_storage_context()
    payload = dict(data)
    payload["settings"] = dict(payload.get("settings") or {})
    launcher_db.save_app_data(
        payload,
        allow_empty_profiles=allow_empty_profiles,
        db_path=db_path,
        config_dir=cfg_dir,
        legacy_paths=legacy,
    )


def update_settings_fields(updates: dict) -> dict:
    """Selectively update specified settings keys directly in SQLite."""
    cfg_dir, db_path, _ = resolve_storage_context()
    launcher_db.update_settings_fields(updates or {}, db_path=db_path, config_dir=cfg_dir)
    return load_data()


def load_accounts() -> list:
    cfg_dir, db_path, legacy = resolve_storage_context()
    return launcher_db.load_all_accounts(db_path=db_path, config_dir=cfg_dir, legacy_paths=legacy)


def save_accounts(accounts: list) -> None:
    cfg_dir, db_path, legacy = resolve_storage_context()
    launcher_db.save_all_accounts(accounts, db_path=db_path, config_dir=cfg_dir, legacy_paths=legacy)

def delete_account_completely(profile: dict) -> dict:
    """Xóa triệt để profile, token và thư mục dữ liệu trên đĩa."""
    sel_id = profile.get("id")
    sel_email = (profile.get("email") or "").lower()
    data_dir = profile.get("data_dir")

    def _matches_target(item: dict) -> bool:
        item_id = item.get("id")
        item_email = (item.get("email") or "").lower()
        return (bool(sel_id) and item_id == sel_id) or (bool(sel_email) and item_email == sel_email)

    data = load_data()
    data["profiles"] = [p for p in data.get("profiles", []) if not _matches_target(p)]
    for idx, p in enumerate(data.get("profiles", [])):
        p["order"] = idx + 1
    save_data(data, allow_empty_profiles=True)

    all_accs = load_accounts()
    filtered_accs = [a for a in all_accs if not _matches_target(a)]
    save_accounts(filtered_accs)

    if data_dir and os.path.exists(data_dir) and os.path.isdir(data_dir):
        try:
            shutil.rmtree(data_dir, ignore_errors=True)
        except Exception:
            pass

    return data
