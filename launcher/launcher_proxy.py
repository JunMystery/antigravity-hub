# -*- coding: utf-8 -*-
"""
Module quản lý tiến trình Micro-Proxy Round Robin và khởi chạy Antigravity IDE.
"""

import os
import sys
import time
import json
import socket
import signal
import subprocess
import urllib.request
try:
    from launcher.launcher_cert import ensure_combined_ca_bundle, is_root_ca_installed
except ImportError:
    from launcher_cert import ensure_combined_ca_bundle, is_root_ca_installed
from launcher_storage import (
    CONFIG_DIR, PROXY_PORT, PROXY_SCRIPT, PID_FILE,
    LAUNCHED_APPS_FILE, ROOT_CA, PROXY_PAC, APP_BINARY,
    get_app_binary, get_ide_binary, get_certificate_spki_fingerprint,
    load_data, resolve_storage_context
)

LAUNCHED_PIDS = []
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def send_proxy_control_action(query_string: str, port: int = PROXY_PORT, timeout: float = 0.25) -> bool:
    """Send a loopback control command directly, bypassing inherited proxy env vars."""
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/_proxy_action?{query_string}",
            method="GET",
            headers={"X-Antigravity-Control": "1"},
        )
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _try_graceful_proxy_shutdown(port=PROXY_PORT, timeout_sec=0.5) -> bool:
    if not is_proxy_running(port):
        return False
    if not send_proxy_control_action("cmd=shutdown", port=port, timeout=0.4):
        return False

    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    while time.monotonic() < deadline:
        if not is_proxy_running(port):
            return True
        time.sleep(0.05)
    return not is_proxy_running(port)


def _remove_pid_file():
    if os.path.exists(PID_FILE):
        try:
            os.remove(PID_FILE)
        except OSError:
            pass

def is_proxy_running(port=PROXY_PORT) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.08)
        return s.connect_ex(("127.0.0.1", port)) == 0

def stop_proxy():
    graceful_stopped = _try_graceful_proxy_shutdown(PROXY_PORT, timeout_sec=0.5)
    if graceful_stopped:
        _remove_pid_file()
    else:
        if os.path.exists(PID_FILE):
            try:
                with open(PID_FILE, "r") as f:
                    pid = int(f.read().strip())
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                else:
                    os.kill(pid, signal.SIGTERM)
                    time.sleep(0.1)
                    try:
                        os.kill(pid, 0)
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            except Exception:
                pass
            _remove_pid_file()

        if sys.platform == "win32":
            try:
                no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                cmd_out = subprocess.check_output(["netstat", "-ano", "-p", "tcp"], creationflags=no_win, text=True)
                for line in cmd_out.splitlines():
                    if f":{PROXY_PORT} " in line and "LISTENING" in line:
                        parts = line.strip().split()
                        if len(parts) >= 5 and parts[-1].isdigit():
                            subprocess.run(["taskkill", "/F", "/PID", parts[-1]], creationflags=no_win, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        else:
            try:
                subprocess.run(["fuser", "-k", f"{PROXY_PORT}/tcp"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
            try:
                subprocess.run(["pkill", "-f", "proxy/index.js"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

    status_file = os.path.join(CONFIG_DIR, "live_status.json")
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp_status = f"{status_file}.{os.getpid()}.tmp"
        with open(tmp_status, "w", encoding="utf-8") as f:
            json.dump({
                "active": False,
                "timestamp": int(time.time() * 1000),
                "account_email": "",
                "account_name": "",
                "current_req": 0,
                "requests_per_account": 1,
                "total_requests": 0,
                "endpoint": "",
                "method": "",
                "status": "stopped"
            }, f)
        os.replace(tmp_status, status_file)
    except Exception:
        pass

def _log_proxy_boot_failure(rc: int = None):
    detail = f"Proxy exited with code {rc}" if rc is not None else "Proxy did not start listening on port 20130"
    print(f"[ERROR] Micro-Proxy startup failed: {detail}", file=sys.stderr)
    try:
        cfg_dir, db_path, _ = resolve_storage_context()
        if os.path.exists(db_path):
            try:
                from launcher import launcher_db
            except ImportError:
                import launcher_db
            launcher_db.insert_log_entry(
                kind="system",
                tag="GENERAL",
                action="Proxy Start Failed",
                details=detail[:500],
                db_path=db_path,
                config_dir=cfg_dir,
            )
    except Exception:
        pass


def ensure_proxy_running() -> bool:
    if is_proxy_running():
        return True
    if not os.path.exists(PROXY_SCRIPT):
        return False

    kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs["creationflags"] = no_win | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    kwargs["env"] = os.environ.copy()

    try:
        proc = subprocess.Popen(["node", PROXY_SCRIPT], **kwargs)
    except (FileNotFoundError, OSError) as exc:
        print(f"[ERROR] Failed to start Micro-Proxy (node missing or invalid): {exc}", file=sys.stderr)
        return False

    try:
        with open(PID_FILE, "w") as f:
            f.write(str(proc.pid))
    except Exception:
        pass

    for _ in range(40):
        if callable(getattr(proc, "poll", None)) and proc.poll() is not None:
            break
        time.sleep(0.04)
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                app.processEvents()
        except Exception:
            pass
        if is_proxy_running():
            return True

    if is_proxy_running():
        return True
    rc = proc.poll() if callable(getattr(proc, "poll", None)) else None
    _log_proxy_boot_failure(rc)
    return False

def register_launched_pid(pid: int):
    global LAUNCHED_PIDS
    if pid not in LAUNCHED_PIDS:
        LAUNCHED_PIDS.append(pid)
    try:
        current = []
        if os.path.exists(LAUNCHED_APPS_FILE):
            with open(LAUNCHED_APPS_FILE, "r") as f:
                current = json.load(f)
        if pid not in current:
            current.append(pid)
        with open(LAUNCHED_APPS_FILE, "w") as f:
            json.dump(current, f)
    except Exception:
        pass

def stop_all_launched_apps():
    global LAUNCHED_PIDS
    pids_to_kill = set(LAUNCHED_PIDS)
    if os.path.exists(LAUNCHED_APPS_FILE):
        try:
            with open(LAUNCHED_APPS_FILE, "r") as f:
                saved = json.load(f)
                if isinstance(saved, list):
                    pids_to_kill.update(saved)
        except Exception:
            pass

    if sys.platform == "win32":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        for pid in pids_to_kill:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], creationflags=no_win, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
    else:
        for pid in pids_to_kill:
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass

        if pids_to_kill:
            time.sleep(0.2)

        for pid in pids_to_kill:
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        try:
            subprocess.run(
                ["pkill", "-f", "Antigravity-Profiles"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
        except Exception:
            pass

    LAUNCHED_PIDS = []
    try:
        if os.path.exists(LAUNCHED_APPS_FILE):
            os.remove(LAUNCHED_APPS_FILE)
    except OSError:
        pass

def launch_profile(data_dir: str, target: str = "app", use_proxy: bool = True, data: dict = None) -> bool:
    if isinstance(target, bool):
        use_proxy = target
        target = "app"

    if data is None:
        try:
            data = load_data()
        except Exception:
            data = None

    os.makedirs(data_dir, exist_ok=True)
    env = os.environ.copy()

    user_data = os.path.join(data_dir, "Antigravity")
    os.makedirs(user_data, exist_ok=True)
    if sys.platform != "win32":
        env["XDG_CONFIG_HOME"] = data_dir

    bin_path = get_ide_binary(data) if target == "ide" else get_app_binary(data)
    if not bin_path or not os.path.exists(bin_path):
        bin_path = APP_BINARY if target != "ide" else None
        if not bin_path or not os.path.exists(bin_path):
            print(f"Không tìm thấy binary cho target '{target}'", file=sys.stderr)
            return False

    cmd = [bin_path, f"--user-data-dir={user_data}"]
    if sys.platform != "win32":
        cmd.append("--password-store=basic")

    if use_proxy:
        if not ensure_proxy_running():
            print("[ERROR] Micro-Proxy failed to start; aborting proxied launch.", file=sys.stderr)
            return False
        bundle_path = ensure_combined_ca_bundle()
        if os.path.exists(ROOT_CA):
            env["NODE_EXTRA_CA_CERTS"] = ROOT_CA
            env["SSL_CERT_FILE"] = bundle_path
            env["REQUESTS_CA_BUNDLE"] = bundle_path

        proxy_url = f"http://127.0.0.1:{PROXY_PORT}"
        env["HTTPS_PROXY"] = proxy_url
        env["HTTP_PROXY"] = proxy_url
        env["https_proxy"] = proxy_url
        env["http_proxy"] = proxy_url
        env["ALL_PROXY"] = proxy_url
        env["all_proxy"] = proxy_url
        env["NO_PROXY"] = "localhost,127.0.0.1"
        env["no_proxy"] = "localhost,127.0.0.1"

        spki_pin = get_certificate_spki_fingerprint(ROOT_CA)
        if spki_pin:
            cmd.insert(1, f"--ignore-certificate-errors-spki-list={spki_pin}")
        elif not is_root_ca_installed():
            print("[SECURITY] Root CA SPKI fingerprint unavailable and CA is not installed in trust store; aborting proxy launch.", file=sys.stderr)
            return False
        cmd.insert(1, f"--proxy-pac-script={PROXY_PAC}")

    if sys.platform == "win32" and bin_path.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd.exe", "/c", bin_path, *cmd[1:]]

    try:
        kwargs = {"env": env, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if sys.platform == "win32":
            detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | detached
        else:
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **kwargs)
        register_launched_pid(proc.pid)
        return True
    except Exception as e:
        print(f"Lỗi khởi chạy: {e}", file=sys.stderr)
        return False
