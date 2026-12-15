#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

LOG_FILE="$(mktemp "${TMPDIR:-/tmp}/antigravity-setup.XXXXXX.log")"
trap 'rm -f "${LOG_FILE}"' EXIT

export PYTHONPATH="${SCRIPT_DIR}/launcher${PYTHONPATH:+:${PYTHONPATH}}"

echo "============================================================"
echo "  Antigravity Hub - Linux/macOS Setup"
echo "============================================================"
echo ""

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] Python 3.8+ is required. Install python3 first."
    exit 1
fi

if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
    echo "[ERROR] Python 3.8 or newer is required (found: $(python3 --version 2>&1))."
    exit 1
fi

if ! python3 -m pip --version >/dev/null 2>&1; then
    echo "[ERROR] pip is not available for python3."
    exit 1
fi

if ! command -v node >/dev/null 2>&1; then
    echo "[ERROR] Node.js 22.5+ is required. Install Node.js LTS first."
    exit 1
fi

if ! node -e "const [maj,min]=process.versions.node.split('.').map(Number); process.exit((maj>22 || (maj===22 && min>=5))?0:1)" >/dev/null 2>&1; then
    echo "[ERROR] Node.js 22.5 or newer is required for built-in node:sqlite (found: $(node --version 2>&1))."
    exit 1
fi

if ! command -v npm >/dev/null 2>&1; then
    echo "[ERROR] npm is not available in PATH."
    exit 1
fi

echo "[1/5] Stopping active Micro-Proxy..."
python3 "${SCRIPT_DIR}/launcher/main.py" --stop-proxy >/dev/null 2>&1 || true
echo "[OK] Micro-Proxy stopped or not running."

echo ""
echo "[2/5] Installing Python dependencies..."
if ! python3 -m pip install --break-system-packages --disable-pip-version-check -r "${SCRIPT_DIR}/requirements.txt" >"${LOG_FILE}" 2>&1; then
    if ! python3 -m pip install --disable-pip-version-check -r "${SCRIPT_DIR}/requirements.txt" >"${LOG_FILE}" 2>&1; then
        echo "[ERROR] Failed to install Python dependencies. Log output:"
        cat "${LOG_FILE}"
        exit 1
    fi
fi
echo "[OK] Python dependencies installed."

echo ""
echo "[3/5] Installing Micro-Proxy Node.js dependencies..."
if ! (cd "${SCRIPT_DIR}/proxy" && npm install --no-audit --no-fund --loglevel=error >"${LOG_FILE}" 2>&1); then
    echo "[ERROR] Failed to install Node.js dependencies for proxy. Log output:"
    cat "${LOG_FILE}"
    exit 1
fi
chmod +x "${SCRIPT_DIR}/launch.sh" "${SCRIPT_DIR}/launcher/main.py" "${SCRIPT_DIR}/bin/antigravity-launcher" 2>/dev/null || true
echo "[OK] Micro-Proxy dependencies installed."

echo ""
echo "[4/5] Initializing and installing Root CA certificate..."
if ! python3 "${SCRIPT_DIR}/launcher/main.py" --install-cert; then
    echo "[WARN] System Root CA trust could not be configured; ca-bundle.crt fallback remains available."
fi

echo ""
echo "[5/5] Creating Desktop shortcut..."
if ! python3 "${SCRIPT_DIR}/launcher/main.py" --create-shortcut; then
    echo "[WARN] Could not create Desktop shortcut automatically."
fi

echo ""
echo "============================================================"
echo "  [OK] Setup completed successfully."
echo "  Launch via the Desktop shortcut or run: ./launch.sh"
echo "============================================================"
