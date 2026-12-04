#!/usr/bin/env bash
# System installer wrapper for Antigravity Hub (delegates core setup to setup.sh).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_BIN_DIR="${HOME}/.local/bin"

"${SCRIPT_DIR}/setup.sh"

echo ""
echo "[CLI] Initializing configuration directories and launcher symlink..."
mkdir -p "${HOME}/.config/antigravity-launcher"
mkdir -p "${HOME}/.config/Antigravity-Profiles"
mkdir -p "${TARGET_BIN_DIR}"

chmod +x "${SCRIPT_DIR}/bin/antigravity-launcher"
ln -sf "${SCRIPT_DIR}/bin/antigravity-launcher" "${TARGET_BIN_DIR}/antigravity-launcher"
echo "[OK] Installed CLI command: ${TARGET_BIN_DIR}/antigravity-launcher"

case ":${PATH}:" in
    *":${TARGET_BIN_DIR}:"*) ;;
    *)
        echo "[WARN] ${TARGET_BIN_DIR} is not in PATH. Add it to your shell profile to run 'antigravity-launcher' globally."
        ;;
esac

echo ""
echo "Available launch options:"
echo "  1. Desktop application shortcut: Antigravity Launcher"
echo "  2. Terminal command: antigravity-launcher"
echo "  3. Local launcher script: ./launch.sh"
