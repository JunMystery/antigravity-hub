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

# Re-export các đường dẫn, binary detector và hằng số cấu hình từ launcher_paths
from launcher_paths import (
    BASE_DIR, PROXY_DIR, ASSETS_DIR, ASSET_ICO, ASSET_PNG,
    CONFIG_DIR, PROFILES_FILE, ACCOUNTS_FILE, PROFILES_BASE_DIR, BACKUPS_DIR,
    APP_BINARY, IDE_BINARY, APP_ICON, ROOT_CA, PROXY_SCRIPT, PROXY_PORT,
    PID_FILE, LAUNCHED_APPS_FILE, CACHE_TTL, MANUAL_COOLDOWN,
    CLIENT_ID, CLIENT_SECRET, USER_AGENT, PROXY_PAC,
    get_config_dir, get_profiles_base_dir, get_backups_dir,
    is_path_inside_project_root, sanitize_profile_data_dir,
    find_app_binary, find_ide_binary,
    get_app_binary, get_ide_binary, find_app_icon, get_proxy_script_path,
    get_root_ca_path, get_certificate_spki_fingerprint
)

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

    tmp_path = f"{path}.{os.getpid()}.tmp"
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

def _resolve_profile_data_dir(email: str) -> str:
    underscore_dir = os.path.join(PROFILES_BASE_DIR, re.sub(r"[^a-zA-Z0-9_-]", "_", email))
    if os.path.exists(underscore_dir):
        return underscore_dir
    return os.path.join(PROFILES_BASE_DIR, slugify(email))


def _rebuild_profiles_from_accounts(accounts: list) -> list:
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
            "data_dir": _resolve_profile_data_dir(email or acc_id),
            "enabled": acc.get("enabled", True) is not False,
            "order": len(rebuilt) + 1
        })
    return rebuilt


def load_data() -> dict:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    os.makedirs(PROFILES_BASE_DIR, exist_ok=True)
    data = _read_json_with_backup(PROFILES_FILE)
    if data is None:
        default_data = _default_profiles_data()
        accs = load_accounts()
        if accs:
            default_data["profiles"] = _rebuild_profiles_from_accounts(accs)
            _secure_write(PROFILES_FILE, default_data)
        elif not os.path.exists(PROFILES_FILE):
            _secure_write(PROFILES_FILE, default_data)
        return default_data

    data.setdefault("settings", {})
    data["settings"].setdefault("requests_per_account", 1)
    data["settings"].setdefault("round_robin_enabled", True)
    data["settings"].setdefault("language", "vi")
    data["settings"].setdefault("app_binary", APP_BINARY)
    data["settings"].setdefault("ide_binary", find_ide_binary())
    data["settings"].setdefault("log_retention_days", 30)
    profiles = data.get("profiles", [])
    if not profiles:
        accs = load_accounts()
        if accs:
            profiles = _rebuild_profiles_from_accounts(accs)
            data["profiles"] = profiles
            _secure_write(PROFILES_FILE, data)
    mutated = False
    for idx, p in enumerate(profiles):
        if "order" not in p or not isinstance(p["order"], int):
            p["order"] = idx + 1
        if isinstance(p, dict) and "data_dir" in p and isinstance(p.get("data_dir"), str):
            fallback_slug = slugify(p.get("email") or p.get("id") or "account")
            safe_dir, changed = sanitize_profile_data_dir(p.get("data_dir"), fallback_slug, PROFILES_BASE_DIR)
            if changed:
                p["data_dir"] = safe_dir
                mutated = True
    profiles.sort(key=lambda x: x.get("order", 99999))
    for idx, p in enumerate(profiles):
        p["order"] = idx + 1
    data["profiles"] = profiles
    if mutated:
        _secure_write(PROFILES_FILE, data)
    return data


def save_data(data: dict, allow_empty_profiles: bool = False) -> None:
    if not isinstance(data, dict):
        return
    payload = dict(data)
    settings = dict(payload.get("settings") or {})
    payload["settings"] = settings
    if not allow_empty_profiles and not payload.get("profiles"):
        existing = _read_json_with_backup(PROFILES_FILE)
        if isinstance(existing, dict):
            if existing.get("profiles"):
                payload["profiles"] = existing["profiles"]
            existing_rules = (existing.get("settings") or {}).get("model_rules")
            if "model_rules" not in settings and existing_rules:
                settings["model_rules"] = existing_rules
    _secure_write(PROFILES_FILE, payload)


def update_settings_fields(updates: dict) -> dict:
    """Cập nhật có chọn lọc các khóa trong settings dựa trên dữ liệu mới nhất trên đĩa."""
    data = load_data()
    data.setdefault("settings", {}).update(updates or {})
    save_data(data)
    return data

def load_accounts() -> list:
    parsed = _read_json_with_backup(ACCOUNTS_FILE)
    if not parsed:
        return []
    raw_accs = parsed.get("accounts", [])
    return [a for a in raw_accs if isinstance(a, dict)]

def save_accounts(accounts: list) -> None:
    _secure_write(ACCOUNTS_FILE, {"accounts": accounts})

def delete_account_completely(profile: dict) -> dict:
    """Xóa triệt để profile, token và thư mục dữ liệu trên đĩa."""
    sel_id = profile.get("id")
    sel_email = (profile.get("email") or "").lower()
    data_dir = profile.get("data_dir")

    data = load_data()
    data["profiles"] = [
        p for p in data.get("profiles", [])
        if p.get("id") != sel_id and (p.get("email") or "").lower() != sel_email
    ]
    for idx, p in enumerate(data.get("profiles", [])):
        p["order"] = idx + 1
    save_data(data, allow_empty_profiles=True)

    all_accs = load_accounts()
    filtered_accs = [
        a for a in all_accs
        if a.get("id") != sel_id and (a.get("email") or "").lower() != sel_email
    ]
    save_accounts(filtered_accs)

    if data_dir and os.path.exists(data_dir) and os.path.isdir(data_dir):
        try:
            shutil.rmtree(data_dir, ignore_errors=True)
        except Exception:
            pass

    return data
