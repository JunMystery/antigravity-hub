# -*- coding: utf-8 -*-
"""
Module truy vấn Quota Gemini qua Google Cloud Code API cho Antigravity Launcher (PyQt6).
Hỗ trợ cơ chế SSL linh hoạt chống lỗi SSLCertVerificationError trên Python 3.14 / Linux / Windows.
"""

import ssl
import time
import json
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone
from launcher_storage import CACHE_TTL, CLIENT_ID, CLIENT_SECRET, USER_AGENT
try:
    from launcher_i18n import tr
except ImportError:
    from launcher.launcher_i18n import tr

def _seconds_until_reset(iso_str: str):
    """Trả về số giây còn lại tới mốc reset UTC, hoặc None nếu không hợp lệ."""
    if not iso_str:
        return None
    try:
        clean_iso = iso_str.replace("Z", "+00:00")
        target_dt = datetime.fromisoformat(clean_iso)
        now_dt = datetime.now(timezone.utc)
        return int((target_dt - now_dt).total_seconds())
    except Exception:
        return None


def format_reset_time(iso_str: str) -> str:
    """
    Chuyển đổi timestamp ISO 8601 (UTC) thành chuỗi đếm ngược:
    - Nếu >= 24h: 'Reset in Xd Yh'
    - Nếu < 24h: 'Reset in HH:MM'
    - Nếu đã qua thời gian reset: 'Resetting...'
    """
    diff_sec = _seconds_until_reset(iso_str)
    if diff_sec is None:
        return ""
    if diff_sec <= 0:
        return "Resetting..."

    hours = diff_sec // 3600
    mins = (diff_sec % 3600) // 60
    if hours >= 24:
        return f"Reset in {hours // 24}d {hours % 24}h"
    return f"Reset in {hours:02d}:{mins:02d}"


def get_ssl_context():
    """Return a verified SSLContext using certifi's CA bundle when available."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _urlopen_direct(req, ssl_ctx, timeout: int):
    """Mở kết nối HTTPS trực tiếp, bỏ qua proxy loopback cục bộ nhưng vẫn tôn trọng test mock."""
    is_mocked = (
        getattr(urllib.request.urlopen, "__name__", "") != "urlopen"
        or getattr(urllib.request.urlopen, "__module__", "") != "urllib.request"
    )
    if is_mocked:
        return urllib.request.urlopen(req, context=ssl_ctx, timeout=timeout)
    proxies = urllib.request.getproxies()
    if any("127.0.0.1" in v or "localhost" in v.lower() for v in proxies.values()):
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl_ctx),
        )
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, context=ssl_ctx, timeout=timeout)

def _refresh_oauth_token(acc: dict, ssl_ctx) -> str:
    """Làm mới OAuth Access Token nếu tài khoản có Refresh Token."""
    token = acc.get("accessToken", "")
    ref_token = acc.get("refreshToken", "")
    if not ref_token:
        return token
    try:
        data = urllib.parse.urlencode({
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": ref_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
        with _urlopen_direct(req, ssl_ctx, timeout=7) as res:
            res_data = json.loads(res.read().decode())
            return res_data.get("access_token") or token
    except Exception:
        return token


def _build_api_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }


def _resolve_project_id(headers: dict, acc: dict, ssl_ctx) -> str:
    """Truy vấn cloudaicompanionProject qua loadCodeAssist với fallback về projectId đã lưu."""
    project_id = acc.get("projectId")
    try:
        body = json.dumps({"metadata": {"ideType": 9, "platform": 3, "pluginType": 2}, "mode": 1}).encode("utf-8")
        req = urllib.request.Request(
            "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
            data=body,
            headers=headers,
            method="POST",
        )
        with _urlopen_direct(req, ssl_ctx, timeout=7) as res:
            pdata = json.loads(res.read().decode())
            project_id = pdata.get("cloudaicompanionProject") or project_id
    except Exception:
        pass
    return project_id or ""


def _parse_quota_summary_with_raw(qdata: dict) -> tuple:
    """Trích xuất 8-tuple Quota cùng raw ISO resetTime 5h và Weekly."""
    frac_5h = None
    frac_weekly = None
    has_5h_bucket = False
    raw_reset_5h = None
    raw_reset_weekly = None

    for g in qdata.get("groups", []):
        if "gemini" in g.get("displayName", "").lower():
            for b in g.get("buckets", []):
                w = b.get("window", "").lower()
                bid = b.get("bucketId", "").lower()
                f = b.get("remainingFraction")
                rt = b.get("resetTime")
                if w == "5h" or "5h" in bid:
                    has_5h_bucket = True
                    frac_5h = f
                    if rt:
                        raw_reset_5h = rt
                elif w == "weekly" or "weekly" in bid:
                    frac_weekly = f
                    if rt:
                        raw_reset_weekly = rt

    q5_reset = format_reset_time(raw_reset_5h) if raw_reset_5h else ""
    qw_reset = format_reset_time(raw_reset_weekly) if raw_reset_weekly else ""

    if has_5h_bucket and frac_5h is not None:
        q5_val = max(0, min(100, round(frac_5h * 100)))
        q5_text = f"{q5_val}%"
        q5_valid = True
    else:
        q5_val, q5_text, q5_valid, q5_reset = 0, "--", False, ""

    if frac_weekly is not None:
        qw_val = max(0, min(100, round(frac_weekly * 100)))
        qw_text = f"{qw_val}%"
        qw_valid = True
    else:
        qw_val, qw_text, qw_valid, qw_reset = 0, "N/A", False, ""

    quota_tuple = (q5_val, q5_text, q5_valid, q5_reset, qw_val, qw_text, qw_valid, qw_reset)
    return quota_tuple, raw_reset_5h or "", raw_reset_weekly or ""


def _parse_quota_summary(qdata: dict) -> tuple:
    """Trích xuất Quota 5h và Weekly cùng thời gian reset từ phản hồi API."""
    return _parse_quota_summary_with_raw(qdata)[0]


def _fetch_quota_summary_raw(headers: dict, project_id: str, ssl_ctx) -> tuple[bool, tuple, str, str]:
    """Gọi retrieveUserQuotaSummary và trả về (thành công, 8-tuple Quota, raw_5h_iso, raw_weekly_iso)."""
    try:
        qheaders = dict(headers)
        qheaders["X-Client-Name"] = "antigravity"
        qheaders["X-Client-Version"] = "2.24.0"
        qbody = json.dumps({"project": project_id} if project_id else {}).encode("utf-8")
        qreq = urllib.request.Request(
            "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            data=qbody,
            headers=qheaders,
            method="POST",
        )
        with _urlopen_direct(qreq, ssl_ctx, timeout=7) as res:
            qdata = json.loads(res.read().decode())
        quota_tuple, raw_5h, raw_weekly = _parse_quota_summary_with_raw(qdata)
        return True, quota_tuple, raw_5h, raw_weekly
    except Exception:
        err_label = tr("quota.error")
        return False, (0, err_label, False, "", 0, err_label, False, ""), "", ""


def _fetch_quota_summary(headers: dict, project_id: str, ssl_ctx) -> tuple[bool, tuple]:
    """Gọi retrieveUserQuotaSummary và trả về (thành công, 8-tuple Quota)."""
    ok, quota_tuple, _, _ = _fetch_quota_summary_raw(headers, project_id, ssl_ctx)
    return ok, quota_tuple


def _fetch_available_slugs(headers: dict, project_id: str, ssl_ctx) -> list[str]:
    """Lấy danh sách mã model hợp lệ (không chứa khoảng trắng) từ fetchAvailableModels."""
    try:
        from launcher_model_discovery import _extract_model_ids_from_payload
    except ImportError:
        from launcher.launcher_model_discovery import _extract_model_ids_from_payload

    try:
        qheaders = dict(headers)
        qheaders["X-Client-Name"] = "antigravity"
        qheaders["X-Client-Version"] = "2.24.0"
        body = json.dumps({"project": project_id or "aicode-consumers"}).encode("utf-8")
        req = urllib.request.Request(
            "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
            data=body,
            headers=qheaders,
            method="POST",
        )
        with _urlopen_direct(req, ssl_ctx, timeout=7) as res:
            data = json.loads(res.read().decode())
        models = _extract_model_ids_from_payload(data)
    except Exception:
        return []
    return [m for m in models if not any(ch.isspace() for ch in m)]


def fetch_account_model_slugs(acc: dict) -> list[str]:
    """Truy vấn nhanh danh sách mã model khả dụng trực tiếp từ một tài khoản."""
    if not acc:
        return []
    ssl_ctx = get_ssl_context()
    token = _refresh_oauth_token(acc, ssl_ctx)
    if not token:
        return []
    headers = _build_api_headers(token)
    project_id = _resolve_project_id(headers, acc, ssl_ctx)
    return _fetch_available_slugs(headers, project_id, ssl_ctx)


def _select_gemini_candidates(headers: dict, project_id: str, ssl_ctx) -> list[str]:
    """Lấy danh sách model Gemini hợp lệ theo thứ tự ưu tiên từ nhẹ nhất đến dự phòng."""
    gemini_slugs = [
        m for m in _fetch_available_slugs(headers, project_id, ssl_ctx)
        if "gemini" in m.lower()
    ]
    ordered = []
    seen = set()

    def _push(candidate: str | None):
        if candidate and candidate.lower() not in seen:
            seen.add(candidate.lower())
            ordered.append(candidate)

    for preferred in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
        _push(next((m for m in gemini_slugs if m.lower() == preferred), None))
    for m in sorted((x for x in gemini_slugs if "flash" in x.lower()), key=len):
        _push(m)
    for m in gemini_slugs:
        _push(m)
    _push("gemini-2.5-flash")
    _push("gemini-2.5-flash-lite")
    return ordered[:2]


_FIVE_HOUR_SKIP_THRESHOLD = 4 * 3600 + 55 * 60
_WEEKLY_SKIP_THRESHOLD = 6 * 86400 + 23 * 3600


def _should_skip_trigger(quota_tuple: tuple, raw_5h: str, raw_weekly: str, force: bool = False) -> str | None:
    """Xác định lý do bỏ qua ('exhausted' hoặc 'active_countdown') hay None nếu cần gửi."""
    q5_val, _, q5_valid, _, qw_val, _, qw_valid, _ = quota_tuple
    if (q5_valid and q5_val <= 0) or (qw_valid and qw_val <= 0):
        return "exhausted"
    if force:
        return None
    if q5_valid:
        sec_5h = _seconds_until_reset(raw_5h)
        if sec_5h is not None and 0 < sec_5h < _FIVE_HOUR_SKIP_THRESHOLD:
            return "active_countdown"
        return None
    if qw_valid:
        sec_weekly = _seconds_until_reset(raw_weekly)
        if sec_weekly is not None and 0 < sec_weekly < _WEEKLY_SKIP_THRESHOLD:
            return "active_countdown"
    return None


def _send_minimal_generate(headers: dict, project_id: str, model_id: str, ssl_ctx) -> None:
    """Gửi đúng 1 yêu cầu tối giản (1 output token); tự thử SSE nếu :generateContent trả về 404/405."""
    gen_headers = dict(headers)
    gen_headers["X-Client-Name"] = "antigravity"
    gen_headers["X-Client-Version"] = "2.24.0"
    raw_body = json.dumps({
        "project": project_id or "aicode-consumers",
        "model": model_id,
        "request": {
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "generationConfig": {"maxOutputTokens": 1},
        },
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
            data=raw_body, headers=gen_headers, method="POST",
        )
        with _urlopen_direct(req, ssl_ctx, timeout=12) as res:
            res.read()
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        if code not in (404, 405):
            raise
        sse_req = urllib.request.Request(
            "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
            data=raw_body, headers=gen_headers, method="POST",
        )
        with _urlopen_direct(sse_req, ssl_ctx, timeout=12) as res:
            res.read()


def fetch_single_account_quota(acc: dict, force: bool = False, cached_info: dict = None) -> tuple:
    """
    Truy vấn Quota 5h và Quota Weekly của Gemini qua Google Cloud Code API.
    Áp dụng Cache TTL 3 phút (180s) để chống spam request.
    """
    now = time.time()
    if not force and cached_info:
        last_ts = cached_info.get("quota_timestamp", 0)
        if now - last_ts < CACHE_TTL:
            return (
                cached_info.get("quota_5h_val", 0),
                cached_info.get("quota_5h", "--"),
                cached_info.get("quota_5h_valid", False),
                cached_info.get("quota_5h_reset", ""),
                cached_info.get("quota_weekly_val", 0),
                cached_info.get("quota_weekly", "--"),
                cached_info.get("quota_weekly_valid", False),
                cached_info.get("quota_weekly_reset", "")
            )

    ssl_ctx = get_ssl_context()
    token = _refresh_oauth_token(acc, ssl_ctx)
    if not token:
        return 0, "N/A", False, "", 0, "N/A", False, ""

    headers = _build_api_headers(token)
    project_id = _resolve_project_id(headers, acc, ssl_ctx)
    _, quota_tuple = _fetch_quota_summary(headers, project_id, ssl_ctx)
    return quota_tuple


def trigger_account_reset_countdown(acc: dict, model_id: str = "", force: bool = False) -> dict:
    """
    Kiểm tra Quota trực tiếp và gửi đúng 1 yêu cầu tối giản cho model chỉ định.
    Tự động bỏ qua tài khoản hết Quota (0%), hoặc đang có đồng hồ đếm ngược hợp lệ (trừ khi force=True).
    """
    if not acc:
        return {"status": "error", "error": "Missing account", "quota": None}

    ssl_ctx = get_ssl_context()
    token = _refresh_oauth_token(acc, ssl_ctx)
    if not token:
        return {"status": "error", "error": "No token", "quota": (0, "N/A", False, "", 0, "N/A", False, "")}

    headers = _build_api_headers(token)
    project_id = _resolve_project_id(headers, acc, ssl_ctx)
    ok_before, quota_before, raw_5h, raw_weekly = _fetch_quota_summary_raw(headers, project_id, ssl_ctx)
    if not ok_before:
        return {"status": "error", "error": "Quota check failed", "quota": quota_before}

    skip_reason = _should_skip_trigger(quota_before, raw_5h, raw_weekly, force=force)
    if skip_reason:
        return {"status": "skipped", "reason": skip_reason, "quota": quota_before}

    explicit_model = (model_id or "").strip()
    candidates = [explicit_model] if explicit_model else _select_gemini_candidates(headers, project_id, ssl_ctx)
    chosen_model = candidates[0]
    last_error = ""
    succeeded = False
    for cand in candidates:
        chosen_model = cand
        try:
            _send_minimal_generate(headers, project_id, cand, ssl_ctx)
            succeeded = True
            break
        except urllib.error.HTTPError as exc:
            last_error = str(exc)
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code not in (400, 404):
                break
        except Exception as exc:
            last_error = str(exc)
            break

    if not succeeded:
        return {"status": "error", "error": last_error, "model": chosen_model, "quota": quota_before}

    time.sleep(0.6)
    ok_after, quota_after = _fetch_quota_summary(headers, project_id, ssl_ctx)
    return {
        "status": "triggered",
        "model": chosen_model,
        "quota": quota_after if ok_after else quota_before,
    }
